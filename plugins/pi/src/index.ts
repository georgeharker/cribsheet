// Pi extension: run the `crib` (cribsheet) memory + code-index MCP server via the
// `sharedserver` CLI, inject the reach-for-crib directive into the system prompt, and
// ship the `/crib` recall command.
//
// It is the Pi counterpart of cribsheet's Claude Code and OpenCode plugins, and mirrors
// their behaviour:
//
//   1. Stand-down switch — if a combiner already serves crib (global MCP_COMBINER, or
//      the per-backend MCP_COMBINER_SERVES_CRIBSHEET override, which wins), do NOT
//      launch a standalone backend. The combiner owns crib's lifecycle. Only the launch
//      is gated — the directive and /crib command apply either way, since crib's tools
//      are present via the combiner too.
//   2. Process — on `session_start`, drive `sharedserver use … -- crib --mcp --http …`
//      so one warm crib is running and refcounted (shared across clients). Released on
//      `session_shutdown` when `reason === "quit"` (reload/resume/fork keep the process
//      and re-attach).
//   3. Directive — append the reach-for-crib text to the system prompt via
//      `before_agent_start` (analogue of Claude Code's SessionStart additionalContext
//      and OpenCode's system.transform).
//   4. /crib command — a Pi command mirroring commands/crib.md: shells out to the crib
//      CLI (`note apropos` + `code lookup`) and steers the model to summarise.
//
// MCP registration itself (pointing pi-mcp-adapter at crib) is a single mcp.json entry
// — see mcp.json.example and the README; static, and unnecessary when combiner-served.
// The sharedserver resolution is ported faithfully from plugins/opencode/src/index.ts.

import { spawn, spawnSync } from "node:child_process"
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs"
import { homedir } from "node:os"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"
import type {
    AutocompleteItem,
    ExtensionAPI,
    ExtensionCommandContext,
    ExtensionContext,
    SessionShutdownEvent,
} from "./pi.js"
import { installCribPlanSource } from "./plan-source.js"
import { resolveSharedserver } from "./sharedserver-resolve.js"

const DEFAULT_PORT = 7732
// The cribsheet PyPI release this plugin runs when no crib is on PATH
// (`uvx --from cribsheet@<v> crib`): the plugin's own version, kept in step by
// scripts/bump-version.sh (sync_pin), so the server and the crib-memory skill
// match the plugin, as the Claude plugin's bin/crib already does.
const CRIBSHEET_TOOL_VERSION = "0.29.1"
const DEFAULT_HOST = "127.0.0.1"
const DEFAULT_NAME = "cribsheet"
const DEFAULT_GRACE = "1h"
// Floor-only against sharedserver's latest release: cribsheet consumes sharedserver
// rather than shipping it. Kept equal to the sibling plugins' value.
const SHAREDSERVER_MIN_VERSION = "0.6.7"

type LogFn = (level: "info" | "warn" | "error", message: string) => void

// ── the reach-for-crib directive ───────────────────────────────────
// Appended to the system prompt so the agent reaches for crib's tools. Canonical
// source: DIRECTIVE.md at the repo root; a release-time `prepack` copies it to this
// package's root as instructions.txt (see package.json). A dev/unbuilt run without the
// copy falls back to empty and simply injects nothing.
const CRIB_DIRECTIVE: string = (() => {
    try {
        const here = dirname(fileURLToPath(import.meta.url))
        return readFileSync(join(here, "..", "instructions.txt"), "utf8")
    } catch {
        return ""
    }
})()
const DIRECTIVE_MARKER = CRIB_DIRECTIVE.split("\n", 1)[0] ?? ""
// The section name Pi files the directive under (must match /^[a-z][a-z0-9_-]*$/).
const PROMPT_SECTION = "cribsheet"

// ── env configuration ──────────────────────────────────────────────
// The PI_CRIBSHEET_* namespace mirrors the OpenCode plugin's OPENCODE_CRIBSHEET_* and
// the CC hook's CRIBSHEET_* set — one namespace per client.

function env(name: string): string | undefined {
    const v = process.env[name]
    return v !== undefined && v !== "" ? v : undefined
}

function splitArgs(value: string | undefined): string[] {
    if (!value) return []
    return value.split(/\s+/).filter((s) => s.length > 0)
}

// ── stand-down switch (mirrors the CC hook's combiner_serves) ──────

function truthy(v: string | undefined): boolean {
    if (v == null) return false
    return !["", "0", "false", "no", "off"].includes(v.trim().toLowerCase())
}

/** Does a combiner serve `name`? The per-backend `MCP_COMBINER_SERVES_<NAME>` override
 *  wins over the global `MCP_COMBINER` switch (presence, even empty, counts). These are
 *  the cross-tool switches shared with the CC/OpenCode plugins — NOT PI_-namespaced. */
function combinerServes(name: string): boolean {
    const key = "MCP_COMBINER_SERVES_" + name.toUpperCase().replace(/[-\s]/g, "_")
    if (key in process.env) return truthy(process.env[key])
    return truthy(process.env.MCP_COMBINER)
}

// ── crib command resolution (mirrors the OpenCode plugin) ──────────

type Command = { cmd: string; args: string[]; uvx?: boolean }

function onPath(cmd: string): boolean {
    return spawnSync(cmd, ["--version"], { stdio: "ignore", env: process.env, timeout: 5_000 }).status === 0
}

/** The uvx route as one command: run the pinned release, or, if it can't be
 *  fetched, the latest with a warning on stderr. The decision happens in the
 *  launched process (as the Claude plugin's bin/crib does), so the plugin never
 *  blocks on uvx, and a slow fetch is just slow, never mistaken for a failure. */
const UVX_LAUNCH =
    'pin="$1"; shift; ' +
    'if uvx --from "cribsheet@$pin" crib --version >/dev/null 2>&1; then ' +
    'exec uvx --from "cribsheet@$pin" crib "$@"; fi; ' +
    'echo "cribsheet: cribsheet@$pin could not be fetched; trying the latest release" >&2; ' +
    'exec uvx --from cribsheet crib "$@"'

/** In the background, without blocking: say so when the pinned release can't
 *  be fetched (the launched command then tries the latest). Only worth asking
 *  when this plugin is starting the server, not attaching to a running one. */
function warnIfPinUnfetchable(env: NodeJS.ProcessEnv, warn: (msg: string) => void): void {
    const child = spawn("uvx", ["--from", `cribsheet@${CRIBSHEET_TOOL_VERSION}`, "crib", "--version"],
        { stdio: "ignore", env, timeout: 120_000 })  // a stalled uvx never outlives the host
    child.on("error", () => {})
    child.on("exit", (code, signal) => {
        if (code !== 0 && signal === null) {
            warn(`cribsheet@${CRIBSHEET_TOOL_VERSION} could not be fetched; trying the latest release`)
        }
    })
    child.unref()
}

/** The dotted-numeric prefix of a version, at most three parts
 *  (0.28.0-dev9 -> [0, 28, 0]). The same code as svg-mcp's plugins: keep them in sync. */
function numericPrefix(version: string): number[] {
    const head = version.match(/^[0-9.]*/)?.[0] ?? ""
    return head.split(".").slice(0, 3).map((part) => Number.parseInt(part, 10) || 0)
}

/** True when `have`'s dotted-numeric prefix is >= `want`'s. */
function versionGe(have: string, want: string): boolean {
    const a = numericPrefix(have)
    const b = numericPrefix(want)
    for (let i = 0; i < 3; i++) {
        const x = a[i] ?? 0
        const y = b[i] ?? 0
        if (x !== y) return x > y
    }
    return true
}

/** True when a `crib` on PATH reports at least `want` (any version when `want` is empty);
 *  a crib that doesn't answer within 5 s doesn't count. */
function installedNewEnough(want: string): boolean {
    const r = spawnSync("crib", ["--version"], { stdio: "pipe", timeout: 5000, env: process.env, encoding: "utf8" })
    if (r.error || r.status !== 0) return false
    const have = (r.stdout ?? "").trim().split(/\s+/).pop() ?? ""
    return !want || (have !== "" && versionGe(have, want))
}

// ── this machine's declared facets ────────────────────────────────
// The directive above describes crib's own facets; a DECLARED facet (the user's
// facets file) exists only on the machines that declare it, so its guidance is
// generated where it runs: `crib facets instructions` (registry only, no store
// opened; empty without any). Asked at most once per process, and only when a
// facets file exists (no file: no crib spawned at all); quietly: no crib, an
// older crib without the subcommand, or a slow one just means no section.
function facetsFile(env: NodeJS.ProcessEnv): string {
    if (env.CRIB_FACETS_FILE) return env.CRIB_FACETS_FILE
    if (env.CRIB_CONFIG_DIR) return join(env.CRIB_CONFIG_DIR, "facets.toml")
    return join(env.XDG_CONFIG_HOME || join(homedir(), ".config"), "crib", "facets.toml")
}

let declaredFacets: string | undefined
function declaredFacetsSection(
    resolve: () => Command | undefined,
    env: NodeJS.ProcessEnv,
): string {
    if (declaredFacets !== undefined) return declaredFacets
    declaredFacets = ""
    if (!existsSync(facetsFile(env))) return declaredFacets
    const cmd = resolve()
    if (!cmd) return declaredFacets
    const r = spawnSync(cmd.cmd, [...cmd.args, "facets", "instructions"], {
        env,
        encoding: "utf8",
        timeout: 5000,
    })
    if (r.status === 0 && typeof r.stdout === "string") declaredFacets = r.stdout.trim()
    return declaredFacets
}

/** Resolve how to invoke crib, by the rule every plugin in cribsheet,
 *  svg-mcp and mcp-combiner follows: an explicit override (env command,
 *  then a checkout) → a `crib` on PATH ONLY if its --version is at least this
 *  plugin's pin → (with `fetch`) the pinned `uvx --from cribsheet@<pin> crib`.
 *  The same rule as the Claude plugin's bin/crib. Returns the base command;
 *  callers append their own args. */
function resolveCrib(fetch = true): Command | undefined {
    const command = env("PI_CRIBSHEET_COMMAND")
    if (command) return { cmd: command, args: splitArgs(env("PI_CRIBSHEET_ARGS")) }
    const checkout = env("PI_CRIBSHEET_CHECKOUT")
    if (checkout && existsSync(checkout) && onPath("uv")) {
        return { cmd: "uv", args: ["run", "--project", checkout, "crib"] }
    }
    // An installed crib older than the plugin is skipped, even here when nothing
    // else may run (fetch = false): an old crib would lag the plugin's server,
    // skill and facets.
    if (installedNewEnough(CRIBSHEET_TOOL_VERSION)) return { cmd: "crib", args: [] }
    // Nothing installed: the pinned release through uvx, or the latest if
    // that release can't be fetched (a failed PyPI publish, say), decided by
    // the launched command itself (UVX_LAUNCH). Never for a helper that must
    // not wait on a download (`fetch = false`).
    if (fetch && onPath("uvx")) {
        return { cmd: "sh", args: ["-c", UVX_LAUNCH, "crib-launcher", CRIBSHEET_TOOL_VERSION], uvx: true }
    }
    return undefined
}

// ── sharedserver lifecycle ─────────────────────────────────────────

type Attachment = { binary: string; name: string }
let attachment: Attachment | null = null

/** Process-global guard — jiti loads extensions with moduleCache:false, so every
 *  session bind (parent + each subagent child) re-instantiates this module with
 *  fresh state; a module-level flag resets and stacks another handler per bind.
 *  Symbol.for survives the isolation, installing the handlers once per process. */
const CLEANUP_GUARD = Symbol.for("pi-cribsheet:cleanup-installed")

function installProcessCleanup() {
    const g = globalThis as Record<symbol, boolean | undefined>
    if (g[CLEANUP_GUARD]) return
    g[CLEANUP_GUARD] = true
    process.on("exit", () => detach())
    for (const sig of ["SIGINT", "SIGTERM", "SIGHUP"] as NodeJS.Signals[]) {
        const handler = () => {
            detach()
            // Remove our listener before re-raising: re-killing with the handler
            // still installed re-delivers the signal to it forever (loop verified —
            // ctrl+c wedged pi instead of exiting). Gone, the re-raise falls
            // through to the default disposition and terminates.
            process.removeListener(sig, handler)
            process.kill(process.pid, sig)
        }
        process.on(sig, handler)
    }
}

function detach() {
    if (!attachment) return
    const { binary, name } = attachment
    attachment = null
    spawnSync(binary, ["unuse", name, "--pid", String(process.pid)], {
        stdio: "ignore",
        env: process.env,
    })
}

// ── the extension ──────────────────────────────────────────────────

export default function cribsheet(pi: ExtensionAPI): void {
    const notify = env("PI_CRIBSHEET_NOTIFY") !== "false"
    const wantInstructions = env("PI_CRIBSHEET_INSTRUCTIONS") !== "false"
    const wantCommand = env("PI_CRIBSHEET_COMMAND_ENABLE") !== "false"
    const manage = env("PI_CRIBSHEET_MANAGE") !== "false"
    const name = env("PI_CRIBSHEET_NAME") ?? DEFAULT_NAME
    const served = combinerServes(name)

    // ── directive: a named prompt section every turn ──
    pi.on("before_agent_start", (event) => {
        if (!wantInstructions || !CRIB_DIRECTIVE) return
        const extra = declaredFacetsSection(() => resolveCrib(false), process.env)
        const directive = extra ? `${CRIB_DIRECTIVE}\n\n${extra}` : CRIB_DIRECTIVE
        // A section where Pi supports it: it doesn't freeze the prompt (a returned
        // systemPrompt becomes a fixed forced text, so changes later handlers make,
        // such as mcp-combiner's live skills, would be dropped) and Pi diffs it per
        // turn. Same approach as pi-mcp-combiner.
        const opts = event.systemPromptOptions
        if (opts && opts.forceSystemPrompt === undefined) {
            opts.sections = { ...(opts.sections ?? {}), [PROMPT_SECTION]: directive }
            return
        }
        // Old Pi, or another extension already forced the prompt: append, without
        // stacking duplicates across turns (the chained prompt carries forward).
        if (DIRECTIVE_MARKER && event.systemPrompt.includes(DIRECTIVE_MARKER)) return
        return { systemPrompt: `${event.systemPrompt}\n\n${directive}` }
    })

    // ── /crib command: recall memory + code index, then steer the model ──
    if (wantCommand) {
        pi.registerCommand("crib", {
            description:
                "Consult crib (recall memory + code index); verbs: system-prompt (show the directive), install-config [path] (write mcp.json), skill [install|uninstall|status] (the crib-memory skill in ~/.agents/skills)",
            getArgumentCompletions: (prefix) => completeVerbs(prefix),
            handler: async (args, ctx) => {
                const arg = args.trim()
                if (arg === "system-prompt") {
                    showDirective(ctx, "cribsheet", CRIB_DIRECTIVE, wantInstructions)
                    return
                }
                if (arg === "skill" || arg.startsWith("skill ")) {
                    await runSkills(ctx, arg.slice("skill".length).trim() || "install")
                    return
                }
                if (arg === "install-config" || arg.startsWith("install-config ")) {
                    installConfig(ctx, arg.slice("install-config".length).trim() || undefined)
                    return
                }
                const topic = arg
                if (!topic) {
                    ctx.ui?.notify?.("crib: give me a topic (e.g. /crib auth flow), or /crib system-prompt", "warn")
                    return
                }
                const crib = resolveCrib()
                if (!crib) {
                    ctx.ui?.notify?.("crib: CLI not found; install cribsheet or set $PI_CRIBSHEET_COMMAND", "error")
                    return
                }
                const run = async (sub: string[]) => {
                    try {
                        const r = await pi.exec(crib.cmd, [...crib.args, ...sub, topic], {
                            signal: ctx.signal,
                            timeout: 30_000,
                        })
                        return r.stdout.trim() || r.stderr.trim()
                    } catch (e) {
                        return `(crib ${sub.join(" ")} failed: ${e instanceof Error ? e.message : String(e)})`
                    }
                }
                const [memory, code] = await Promise.all([run(["note", "apropos"]), run(["code", "lookup"])])
                const content =
                    `Consult crib first for "${topic}" — recalled below. Summarise what crib already knows: ` +
                    "lead with the notes' answer, fold in any relevant code symbols, and cite note/symbol names " +
                    "so the user can `crib note read` / `crib code dossier` to go deeper. If nothing relevant came " +
                    "back, say so plainly rather than guessing.\n\n" +
                    `Memory — semantic recall (crib note apropos):\n${memory}\n\n` +
                    `Code index — symbols by concept or name (crib code lookup):\n${code}`
                pi.sendMessage(
                    {
                        customType: "crib-recall",
                        content,
                        display: true,
                        details: { topic },
                    },
                    { triggerTurn: true, deliverAs: "steer" },
                )
            },
        })
    }

    // The crib PLAN SOURCE emits `plan:snapshot` events for a plan sidebar. Independent of
    // server management (it reads via the crib CLI over the in-process bus), so it runs
    // whether or not this plugin launches the backend — register it before the early return.
    installCribPlanSource(pi, { resolveCrib })

    // Combiner-served or manage=false: nothing to launch (crib runs elsewhere). The
    // directive + command above still apply.
    if (served || !manage) return

    // ── process: launch on session_start, release on session_shutdown("quit") ──
    pi.on("session_start", (_event, ctx) => {
        if (attachment) return

        const log = makeLog(ctx, notify)
        const binary = resolveSharedserver(
            {
                label: "cribsheet",
                minVersion: SHAREDSERVER_MIN_VERSION,
                installerUrl:
                    "https://github.com/georgeharker/sharedserver/releases/latest/download/sharedserver-installer.sh",
            },
            env("SHAREDSERVER_BIN"),
            process.env,
            log,
        )
        if (!binary) {
            log("error", "sharedserver binary not found; set $SHAREDSERVER_BIN, or PI_CRIBSHEET_MANAGE=false")
            return
        }

        const crib = resolveCrib()
        if (!crib) {
            log(
                "error",
                "crib command not found; install cribsheet (so `crib` is on PATH), or set " +
                    "$PI_CRIBSHEET_COMMAND / $PI_CRIBSHEET_CHECKOUT",
            )
            return
        }

        const port = env("PI_CRIBSHEET_PORT") ?? String(DEFAULT_PORT)
        const host = env("PI_CRIBSHEET_HOST") ?? DEFAULT_HOST
        const grace = env("PI_CRIBSHEET_GRACE") ?? DEFAULT_GRACE

        // Assemble: crib [extra] --mcp --http --host <host> --port <port>
        const serve = ["--mcp", "--http", "--host", host, "--port", port]
        const useArgs = [
            "use",
            name,
            "--pid",
            String(process.pid),
            "--grace-period",
            grace,
            "--metadata",
            `pi-${process.pid}`,
        ]
        const logFile = env("PI_CRIBSHEET_LOG")
        if (logFile && logFile !== "none") useArgs.push("--log-file", logFile)
        useArgs.push("--", crib.cmd, ...crib.args, ...serve)

        // Starting it (not attaching to a running one) through uvx: check the pin
        // in the background, so a fallback to the latest is said, not silent.
        if (crib.uvx) {
            const running = [0, 1].includes(spawnSync(binary, ["check", name], { stdio: "ignore", timeout: 5_000 }).status ?? -1)
            if (!running) warnIfPinUnfetchable(process.env, (m) => log("warn", m))
        }

        installProcessCleanup()
        const result = spawnSync(binary, useArgs, {
            stdio: "pipe",
            env: process.env,
        })
        if (result.error) {
            log("error", `${name}: failed to spawn sharedserver (${result.error.message})`)
            return
        }
        if (result.status !== 0) {
            const stderr = result.stderr?.toString().trim()
            log("error", `${name}: sharedserver use exited ${result.status}${stderr ? ` (${stderr})` : ""}`)
            return
        }

        attachment = { binary, name }
        log("info", `crib "${name}" attached on ${host}:${port} (${crib.cmd} ${crib.args.join(" ")})`)
    })

    pi.on("session_shutdown", (event: SessionShutdownEvent) => {
        if (event.reason === "quit") detach()
    })
}

// ── helpers ────────────────────────────────────────────────────────

// Slash-command verbs. `system-prompt` shows the directive this extension injects — the
// show-command pattern from pi-custom-system-prompt, since `before_agent_start`
// injections are per-turn and never appear in Pi's own `/system-prompt` (base only).
const COMMAND_VERBS = ["system-prompt", "install-config", "skill"]

// ── /crib skill [install|uninstall|status]: the crib-memory skill on disk ──
// Pi reads ~/.agents/skills (the skills-distribution contract's `agents` target).
// Runs the crib CLI's own installer (`crib skills <action> --target agents`),
// resolved like every other /crib verb.
const SKILL_ACTIONS = ["install", "uninstall", "status"]

async function runSkills(ctx: ExtensionCommandContext, action: string): Promise<void> {
    const notify = (msg: string, level: "info" | "warn" | "error") => ctx.ui?.notify?.(msg, level)
    if (!SKILL_ACTIONS.includes(action)) {
        notify(`crib skill: unknown action "${action}". Try: ${SKILL_ACTIONS.join(", ")}`, "warn")
        return
    }
    const crib = resolveCrib()
    if (!crib) {
        notify("crib skill: CLI not found; install cribsheet or set $PI_CRIBSHEET_COMMAND", "error")
        return
    }
    const r = spawnSync(crib.cmd, [...crib.args, "skills", action, "--target", "agents"], {
        stdio: "pipe",
        env: process.env,
        encoding: "utf8",
    })
    const out = `${r.stdout ?? ""}${r.stderr ?? ""}`.trim()
    if (r.error) notify(`crib skill: ${r.error.message}`, "error")
    else notify(out || `crib skill ${action}: done`, r.status === 0 ? "info" : "warn")
}
function completeVerbs(prefix: string): AutocompleteItem[] | null {
    const p = prefix.trim()
    const matches = COMMAND_VERBS.filter((v) => v.startsWith(p))
    return matches.length ? matches.map((v) => ({ value: v, label: v })) : null
}

// ── /crib install-config: write the pi-mcp-adapter mcp.json entry ──
// A USER-INVOKED write — merge the cribsheet entry into pi-mcp-adapter's mcp.json,
// wired for crib's optional inbound bearer auth:
//
//   { "url": "…/mcp", "auth": "bearer", "bearerTokenEnv": "CRIBSHEET_AUTH_TOKEN" }
//
// - auth:"bearer" → the adapter attaches `Authorization: Bearer <token>` (it gates the
//   header on `auth === "bearer"`, NOT on bearerTokenEnv alone), AND makes
//   supportsOAuth() false so a wrong/missing token surfaces as an honest 401 rather
//   than a Dynamic-Client-Registration 404.
// - bearerTokenEnv → names the env var the token is read from at connect (nothing
//   written to disk). The backend enforces only when CRIBSHEET_AUTH_TOKEN is set on ITS
//   side; unset ⇒ open, the env var is unset here too so no header is sent. The one
//   shape is correct whether or not auth is enabled. Ported from mcp-companion's
//   /mcp-combiner install-config.

function expandHome(p: string): string {
    if (p === "~") return homedir()
    if (p.startsWith("~/")) return join(homedir(), p.slice(2))
    return p
}

/** The URL the adapter should reach cribsheet at — 127.0.0.1:<port>/mcp with the same
 *  port defaults the backend serves on ($PI_CRIBSHEET_PORT, else 7732). */
function defaultCribUrl(): string {
    let port = DEFAULT_PORT
    const raw = env("PI_CRIBSHEET_PORT")
    if (raw !== undefined) {
        const n = Number(raw)
        if (Number.isInteger(n) && n > 0) port = n
    }
    return `http://127.0.0.1:${port}/mcp`
}

function installConfig(ctx: ExtensionCommandContext, pathArg?: string): void {
    const target = pathArg ? expandHome(pathArg) : join(homedir(), ".config", "mcp", "mcp.json")
    const key = DEFAULT_NAME

    // Read + parse existing (tolerate absence; refuse to clobber non-JSON).
    let doc: Record<string, unknown> = {}
    if (existsSync(target)) {
        try {
            const parsed = JSON.parse(readFileSync(target, "utf8"))
            if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
                ctx.ui?.notify?.(`cribsheet: ${target} is not a JSON object; not overwriting`, "error")
                return
            }
            doc = parsed as Record<string, unknown>
        } catch (e) {
            ctx.ui?.notify?.(`cribsheet: ${target} is not valid JSON; not overwriting (${e})`, "error")
            return
        }
    }

    const servers = (doc.mcpServers ??= {}) as Record<string, Record<string, unknown>>
    const prev = (servers[key] ?? {}) as Record<string, unknown>
    const before = JSON.stringify(prev)
    // Preserve any existing url and other fields; only ensure the auth-wiring keys.
    servers[key] = {
        ...prev,
        url: typeof prev.url === "string" && prev.url ? prev.url : defaultCribUrl(),
        auth: "bearer",
        bearerTokenEnv: "CRIBSHEET_AUTH_TOKEN",
    }
    const existed = before !== "{}" && Object.keys(prev).length > 0
    const changed = before !== JSON.stringify(servers[key])

    try {
        mkdirSync(dirname(target), { recursive: true })
        writeFileSync(target, `${JSON.stringify(doc, null, 2)}\n`, "utf8")
    } catch (e) {
        ctx.ui?.notify?.(`cribsheet: failed to write ${target} (${e})`, "error")
        return
    }

    const what = existed ? (changed ? "updated" : "already configured") : "added"
    ctx.ui?.notify?.(
        `cribsheet: ${what} "${key}" in ${target}\n` +
            `Sends "Authorization: Bearer $CRIBSHEET_AUTH_TOKEN" when that env var is set ` +
            `(auth:"bearer" both sends the token and suppresses OAuth probing). ` +
            `Run /reload so pi-mcp-adapter re-reads mcp.json.`,
        "info",
    )
}

const SHOW_LIMIT = 1600
function showDirective(ctx: ExtensionCommandContext, label: string, directive: string, enabled: boolean): void {
    if (!directive) {
        ctx.ui?.notify?.(`${label}: no directive bundled (instructions.txt missing)`, "warn")
        return
    }
    const head = enabled
        ? `${label} directive — injected into the system prompt on every turn (before_agent_start):`
        : `${label} directive — injection is DISABLED this session; it would be:`
    const body =
        directive.length > SHOW_LIMIT
            ? `${directive.slice(0, SHOW_LIMIT)}\n\n… (${directive.length} chars total)`
            : directive
    ctx.ui?.notify?.(`${head}\n\n${body}`, "info")
}

function makeLog(ctx: ExtensionContext, notify: boolean): LogFn {
    return (level, message) => {
        const line = `cribsheet: ${message}`
        if (notify && ctx.hasUI && ctx.ui?.notify) {
            ctx.ui.notify(line, level === "error" ? "error" : level === "warn" ? "warn" : "info")
        } else if (level === "error" || level === "warn") {
            process.stderr.write(`${line}\n`)
        }
    }
}
