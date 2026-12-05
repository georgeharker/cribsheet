// OpenCode plugin: run the `crib` (cribsheet) memory + code-index MCP server via
// the `sharedserver` CLI, register its HTTP endpoint with OpenCode, inject the
// reach-for-crib directive, and ship the `/crib` recall command.
//
// This is the OpenCode counterpart of cribsheet's Claude Code plugin (a
// SessionStart shell hook + additionalContext + a /crib command). It mirrors that
// plugin's behaviour:
//
//   1. Stand-down switch — if a combiner already serves crib (global MCP_COMBINER,
//      or the per-backend MCP_COMBINER_SERVES_CRIBSHEET override, which wins), do
//      NOT register a standalone entry and do NOT launch a backend. The combiner
//      owns crib's lifecycle. (Only the MCP registration + launch are gated — the
//      directive and /crib command are injected either way, since crib's tools are
//      present via the combiner too.)
//   2. Registration — inject a `type: "remote"` entry into OpenCode's `mcp` config
//      via the `config` hook.
//   3. Process — drive `sharedserver use … -- crib --mcp --http …` so one warm crib
//      is running and refcounted (shared across clients). `unuse` on exit.
//   4. Directive — append the reach-for-crib text to the system prompt each session
//      via `experimental.chat.system.transform` (the analogue of Claude Code's
//      SessionStart additionalContext).
//   5. /crib command — register an OpenCode command mirroring commands/crib.md.

import { spawn, spawnSync } from "node:child_process"
import { existsSync, readFileSync } from "node:fs"
import { homedir } from "node:os"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"
import type { Plugin } from "@opencode-ai/plugin"
import { resolveSharedserver } from "./sharedserver-resolve.js"

type Options = {
    // ── Registration ──────────────────────────────────────────────
    /** Key under OpenCode's `mcp` config. Default `"cribsheet"`. */
    mcpName?: string
    /** Explicit MCP URL to register. Default `http://127.0.0.1:<port>/mcp`. */
    url?: string
    /** Register the MCP endpoint with OpenCode. Default `true`. */
    register?: boolean
    /** Inject the reach-for-crib directive into the system prompt. Default `true`. */
    instructions?: boolean
    /** Register the `/crib` command. Default `true`. */
    command?: boolean

    // ── Process management ────────────────────────────────────────
    /** Launch/attach crib via sharedserver. Default `true`. */
    manage?: boolean
    /** Explicit path to the `sharedserver` binary. */
    binary?: string
    /** Override SHAREDSERVER_LOCKDIR for child invocations. */
    lockdir?: string
    /** sharedserver instance name. Default `"cribsheet"`. */
    name?: string
    /** sharedserver grace period, e.g. "30m", "1h". Default `"1h"`. */
    gracePeriod?: string
    /** Capture crib's stdout/stderr to this path (sharedserver `--log-file`). */
    logFile?: string

    // ── crib invocation ───────────────────────────────────────────
    /** Override the crib command (else `crib` on PATH, or a checkout). */
    crib?: string
    /** Extra args passed to crib before the serve args. */
    args?: string[]
    /** Path to a cribsheet checkout for `uv run --project <checkout> crib`. */
    checkout?: string
    /** HTTP port crib serves on. Default `7732`. */
    port?: number
    /** HTTP host crib binds. Default `127.0.0.1`. */
    host?: string

    /** Show TUI toasts for attach/health outcomes. Default `true`. */
    notify?: boolean
}

type LogFn = (level: "info" | "warn" | "error", message: string) => void
type ToastFn = (variant: "success" | "warning" | "error", message: string) => void
type OcClient = Parameters<Plugin>[0]["client"]

const DEFAULT_PORT = 7732
// The cribsheet PyPI release this plugin runs when no crib is on PATH
// (`uvx --from cribsheet@<v> crib`): the plugin's own version, kept in step by
// scripts/bump-version.sh (sync_pin), so the server matches the plugin, as
// the Claude plugin's bin/crib already does. (The /crib command template
// still runs a `crib` on PATH.)
const CRIBSHEET_TOOL_VERSION = "0.29.2"
const DEFAULT_HOST = "127.0.0.1"
const DEFAULT_NAME = "cribsheet"
const DEFAULT_GRACE = "1h"

// ── the reach-for-crib directive ───────────────────────────────────
// Appended to the system prompt so the agent reaches for crib's tools (the analogue
// of the Claude Code plugin's SessionStart additionalContext). Canonical source:
// DIRECTIVE.md at the repo root (each plugin ships a real copy, instructions.txt). A
// release-time `prepack` copies that file to this package's root as instructions.txt
// (see package.json `prepack`/`files`); we read the copy ONCE here so the published
// npm package is self-contained without duplicating the text in source. A dev/unbuilt
// run (no copy present) falls back to an empty string and simply injects nothing.
const CRIB_DIRECTIVE: string = (() => {
    try {
        // dist/index.js lives in dist/; the packed copy ships at the package root.
        const here = dirname(fileURLToPath(import.meta.url))
        return readFileSync(join(here, "..", "instructions.txt"), "utf8")
    } catch {
        return ""
    }
})()

// ── the /crib command template (mirrors commands/crib.md) ──────────
const CRIB_COMMAND_TEMPLATE = `Consult crib first — recall memory + the code index for "$ARGUMENTS" before reasoning from scratch.

If "$ARGUMENTS" is empty, ask the user what to recall and stop.

Memory — semantic recall, full matched sections:

!\`crib note apropos "$ARGUMENTS"\`

Code index — symbols by concept or name (skip if the topic is clearly not about code; a "project not indexed" reply just means there's nothing to add here):

!\`crib code lookup "$ARGUMENTS"\`

Then summarize what crib already knows about "$ARGUMENTS": lead with the notes' answer, fold in any relevant code symbols, and cite note/symbol names so the user can \`crib note read\` / \`crib code dossier\` to go deeper. If nothing relevant came back, say so plainly rather than guessing — that's a signal the knowledge isn't captured yet.`

// ── stand-down switch (mirrors the CC hook's combiner_serves) ──────

function truthy(v: string | undefined): boolean {
    if (v == null) return false
    return !["", "0", "false", "no", "off"].includes(v.trim().toLowerCase())
}

/** Does a combiner serve `name`? The per-backend `MCP_COMBINER_SERVES_<NAME>`
 *  override wins over the global `MCP_COMBINER` switch (presence, even empty,
 *  counts as an override — matching the CC hook's `+set` test). */
function combinerServes(name: string, env: NodeJS.ProcessEnv): boolean {
    const key = "MCP_COMBINER_SERVES_" + name.toUpperCase().replace(/[-\s]/g, "_")
    if (key in env) return truthy(env[key])
    return truthy(env.MCP_COMBINER)
}

// ── sharedserver binary resolution (ported) ────────────────────────

// Resolution lives in a module vendored byte-identical from georgeharker/sharedserver
// (scripts/sync-vendored.sh), so the Claude hook's bin/sharedserver and this plugin
// answer "which sharedserver, and why" identically. Floor-only against the latest
// release: cribsheet consumes sharedserver rather than shipping it, so version lockstep
// between them would be meaningless.
const SHAREDSERVER_MIN_VERSION = "0.6.7"

function resolveBinary(
    override: string | undefined,
    env: NodeJS.ProcessEnv,
    log?: LogFn,
    toast?: ToastFn,
): string | undefined {
    return resolveSharedserver(
        {
            label: "cribsheet",
            minVersion: SHAREDSERVER_MIN_VERSION,
            installerUrl:
                "https://github.com/georgeharker/sharedserver/releases/latest/download/sharedserver-installer.sh",
        },
        override,
        env,
        log,
        toast,
    )
}

function onPath(cmd: string, env: NodeJS.ProcessEnv): boolean {
    return spawnSync(cmd, ["--version"], { stdio: "ignore", env, timeout: 5_000 }).status === 0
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
function installedNewEnough(want: string, env: NodeJS.ProcessEnv): boolean {
    const r = spawnSync("crib", ["--version"], { stdio: "pipe", timeout: 5000, env: env, encoding: "utf8" })
    if (r.error || r.status !== 0) return false
    const have = (r.stdout ?? "").trim().split(/\s+/).pop() ?? ""
    return !want || (have !== "" && versionGe(have, want))
}

// ── crib command resolution (mirrors the CC hook: `crib` on PATH) ──

type Command = { cmd: string; args: string[]; uvx?: boolean }

function splitArgs(value: string | undefined): string[] {
    if (!value) return []
    return value.split(/\s+/).filter((s) => s.length > 0)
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
 *  svg-mcp and mcp-combiner follows: an explicit override (the `crib`
 *  option, the env command, then a checkout) → a `crib` on PATH ONLY if its
 *  --version is at least this plugin's pin → (with `fetch`) the pinned
 *  `uvx --from cribsheet@<pin> crib`. The same rule as the Claude plugin's
 *  bin/crib. */
function resolveCrib(opts: Options, env: NodeJS.ProcessEnv, fetch = true): Command | undefined {
    const extra = opts.args ?? []
    if (opts.crib) return { cmd: opts.crib, args: extra }
    if (env.OPENCODE_CRIBSHEET_COMMAND) {
        return {
            cmd: env.OPENCODE_CRIBSHEET_COMMAND,
            args: [...splitArgs(env.OPENCODE_CRIBSHEET_ARGS), ...extra],
        }
    }
    const checkout = opts.checkout ?? env.OPENCODE_CRIBSHEET_CHECKOUT
    if (checkout && existsSync(checkout) && onPath("uv", env)) {
        return { cmd: "uv", args: ["run", "--project", checkout, "crib", ...extra] }
    }
    // An installed crib older than the plugin is skipped, even when nothing else
    // may run (fetch = false): an old crib would lag the plugin's server and facets.
    if (installedNewEnough(CRIBSHEET_TOOL_VERSION, env)) return { cmd: "crib", args: extra }
    // Nothing installed: the pinned release through uvx, or the latest if
    // that release can't be fetched (a failed PyPI publish, say), decided by
    // the launched command itself (UVX_LAUNCH). Never for a helper that must
    // not wait on a download (`fetch = false`).
    if (fetch && onPath("uvx", env)) {
        return { cmd: "sh", args: ["-c", UVX_LAUNCH, "crib-launcher", CRIBSHEET_TOOL_VERSION, ...extra], uvx: true }
    }
    return undefined
}

// ── sharedserver lifecycle (ported) ────────────────────────────────

type PreState = "active" | "grace" | "stopped" | "unknown"

function preCheck(binary: string, name: string, env: NodeJS.ProcessEnv): PreState {
    const result = spawnSync(binary, ["check", name], { stdio: "ignore", env, timeout: 5_000 })
    switch (result.status) {
        case 0: return "active"
        case 1: return "grace"
        case 2: return "stopped"
        default: return "unknown"
    }
}

type ServerInfo = { pid?: number; state?: string }

function readServerInfo(binary: string, name: string, env: NodeJS.ProcessEnv): ServerInfo | undefined {
    const result = spawnSync(binary, ["info", name, "--json"], { env })
    if (result.status !== 0) return undefined
    try {
        return JSON.parse(result.stdout.toString()) as ServerInfo
    } catch {
        return undefined
    }
}

function isPidAlive(pid: number): boolean {
    try {
        process.kill(pid, 0)
        return true
    } catch {
        return false
    }
}

type Attached = { binary: string; name: string; env: NodeJS.ProcessEnv }

const attached: Attached[] = []
let cleanupInstalled = false

function installCleanup() {
    if (cleanupInstalled) return
    cleanupInstalled = true

    const drain = () => {
        while (attached.length) {
            const s = attached.pop()!
            spawnSync(s.binary, ["unuse", s.name, "--pid", String(process.pid)], {
                stdio: "ignore",
                env: s.env,
            })
        }
    }

    process.on("exit", drain)
    for (const sig of ["SIGINT", "SIGTERM", "SIGHUP"] as NodeJS.Signals[]) {
        process.on(sig, () => {
            drain()
            process.kill(process.pid, sig)
        })
    }
}

// ── health checks (ported) ─────────────────────────────────────────

function scheduleProcessHealthCheck(
    binary: string, name: string, env: NodeJS.ProcessEnv,
    log: LogFn, toast: ToastFn, delayMs: number,
) {
    setTimeout(() => {
        const info = readServerInfo(binary, name, env)
        if (!info) {
            log("warn", `${name}: process health check returned no data`)
            return
        }
        if (info.state && info.state !== "active") {
            const msg = `${name}: not active after start (state: ${info.state})`
            log("error", msg); toast("error", msg); return
        }
        if (info.pid && !isPidAlive(info.pid)) {
            const msg = `${name}: PID ${info.pid} died shortly after start`
            log("error", msg); toast("error", msg); return
        }
        log("info", `${name}: process healthy (pid=${info.pid}, state=${info.state})`)
    }, delayMs).unref()
}

/** How long the MCP health check keeps re-checking before it reports a problem: a first run
 *  fetches cribsheet through uvx, which can take ~10 s cold, so a single check at 5 s would
 *  report a server that is merely still starting as failed. */
const MCP_HEALTH_GIVE_UP_MS = 30_000
const MCP_HEALTH_RETRY_MS = 5_000

function scheduleMcpHealthCheck(
    client: OcClient, mcpName: string, log: LogFn, toast: ToastFn, delayMs: number,
    waitedMs = 0,
) {
    setTimeout(() => {
        const waited = waitedMs + delayMs
        const retry = () => {
            if (waited >= MCP_HEALTH_GIVE_UP_MS) return false
            scheduleMcpHealthCheck(client, mcpName, log, toast, MCP_HEALTH_RETRY_MS, waited)
            return true
        }
        client.mcp
            .status()
            .then((res) => {
                const st = res.data?.[mcpName]
                if (!st) {
                    if (!retry()) log("warn", `${mcpName}: not present in OpenCode mcp status yet`)
                    return
                }
                switch (st.status) {
                    case "connected":
                        log("info", `${mcpName}: connected`)
                        toast("success", `${mcpName}: connected`)
                        break
                    case "failed":
                        // Possibly still starting (a cold uvx fetch): re-check before reporting.
                        if (!retry()) toast("error", `${mcpName}: failed — ${st.error ?? "unknown error"}`)
                        break
                    case "needs_auth":
                    case "needs_client_registration":
                        toast("warning", `${mcpName}: ${st.status}`)
                        break
                    default:
                        if (!retry()) log("info", `${mcpName}: status ${st.status}`)
                }
            })
            .catch((err: unknown) => {
                log("warn", `${mcpName}: mcp status check failed: ${err instanceof Error ? err.message : String(err)}`)
            })
    }, delayMs).unref()
}

// ── plugin ─────────────────────────────────────────────────────────

const CribsheetPlugin: Plugin = async ({ client }, options) => {
    const opts = (options ?? {}) as Options
    const notify = opts.notify !== false

    const log: LogFn = (level, message) => {
        client.app.log({ body: { service: "cribsheet", level, message } }).catch(() => {})
    }
    const toast: ToastFn = (variant, message) => {
        if (!notify) return
        setTimeout(() => {
            client.tui.showToast({ body: { title: "cribsheet", message, variant } }).catch(() => {})
        }, 1500).unref()
    }

    const env: NodeJS.ProcessEnv = { ...process.env }
    if (opts.lockdir) env.SHAREDSERVER_LOCKDIR = opts.lockdir

    const port = opts.port ?? DEFAULT_PORT
    const host = opts.host ?? DEFAULT_HOST
    const mcpName = opts.mcpName ?? DEFAULT_NAME
    const name = opts.name ?? DEFAULT_NAME
    const register = opts.register !== false
    const wantInstructions = opts.instructions !== false
    const wantCommand = opts.command !== false
    const url = opts.url ?? `http://127.0.0.1:${port}/mcp`

    const served = combinerServes(mcpName, env)

    // The config hook: MCP registration (gated by the stand-down switch) plus the
    // /crib command (always — crib's tools are present via the combiner too).
    const configHook = async (cfg: {
        mcp?: Record<string, unknown>
        command?: Record<string, unknown>
    }) => {
        if (register) {
            cfg.mcp ??= {}
            if (cfg.mcp[mcpName]) {
                log("info", `mcp "${mcpName}" already configured by the user; leaving as-is`)
            } else if (served) {
                log("info", `a combiner serves "${mcpName}"; not registering a standalone entry`)
            } else {
                // Present the inbound-auth bearer when CRIBSHEET_AUTH_TOKEN is set —
                // the backend (server.py) enforces the same token. This hook runs
                // in-process, so unlike a Claude Code headersHelper it reads the token
                // from the env directly. Unset ⇒ no header, open exactly as before.
                const authToken = env.CRIBSHEET_AUTH_TOKEN?.trim()
                const headers = authToken ? { Authorization: `Bearer ${authToken}` } : undefined
                cfg.mcp[mcpName] = { type: "remote", url, enabled: true, ...(headers ? { headers } : {}) }
                log("info", `registered mcp "${mcpName}" → ${url}${headers ? " (bearer auth)" : ""}`)
            }
        }
        if (wantCommand) {
            cfg.command ??= {}
            if (cfg.command.crib) {
                log("info", `command "/crib" already configured by the user; leaving as-is`)
            } else {
                cfg.command.crib = {
                    template: CRIB_COMMAND_TEMPLATE,
                    description: "Consult crib first — recall memory + the code index for a topic",
                }
            }
        }
    }

    // The directive: appended to the system prompt each session (analogue of the CC
    // plugin's SessionStart additionalContext). Injected regardless of `served`.
    const systemHook = async (_input: unknown, output: { system: string[] }) => {
        if (!wantInstructions || !CRIB_DIRECTIVE) return
        // the serve args (opts.args) are the backend's, not the CLI's
        const extra = declaredFacetsSection(() => resolveCrib({ ...opts, args: [] }, env, false), env)
        output.system.push(extra ? `${CRIB_DIRECTIVE}\n\n${extra}` : CRIB_DIRECTIVE)
    }

    const hooks = {
        config: configHook,
        "experimental.chat.system.transform": systemHook,
    }

    // The process half — skipped when combiner-served or manage=false.
    if (served) {
        log("info", `a combiner serves "${mcpName}"; not launching a standalone backend`)
        return hooks
    }
    const manage = opts.manage !== false
    if (!manage) {
        log("info", `manage=false; registering ${url} only (assuming crib is started elsewhere)`)
        scheduleMcpHealthCheck(client, mcpName, log, toast, 5000)
        return hooks
    }

    const binary = resolveBinary(opts.binary, env, log, toast)
    if (!binary) {
        const msg = "sharedserver binary not found; set `binary`/`$SHAREDSERVER_BIN`, or use manage:false"
        log("error", msg); toast("error", msg); return hooks
    }
    const crib = resolveCrib(opts, env)
    if (!crib) {
        const msg =
            "crib command not found; install cribsheet (so `crib` is on PATH), set " +
            "`crib`/`checkout`, or $OPENCODE_CRIBSHEET_COMMAND / $OPENCODE_CRIBSHEET_CHECKOUT"
        log("error", msg); toast("error", msg); return hooks
    }

    // Assemble: crib [extra args] --mcp --http --host <host> --port <port>
    const serve = ["--mcp", "--http", "--host", host, "--port", String(port)]
    const wrapped: Command = { cmd: crib.cmd, args: [...crib.args, ...serve] }

    const useArgs = [
        "use", name,
        "--pid", String(process.pid),
        "--grace-period", opts.gracePeriod ?? DEFAULT_GRACE,
        "--metadata", `opencode-${process.pid}`,
    ]
    if (opts.logFile) useArgs.push("--log-file", opts.logFile)
    useArgs.push("--", wrapped.cmd, ...wrapped.args)

    installCleanup()
    const pre = preCheck(binary, name, env)
    // Starting it (not attaching to a running one) through uvx: check the pin in
    // the background, so a fallback to the latest is said, not silent.
    if (crib.uvx && (pre === "stopped" || pre === "unknown")) {
        warnIfPinUnfetchable(env, (m) => { log("warn", m); toast("warning", m) })
    }
    const result = spawnSync(binary, useArgs, { stdio: "pipe", env })

    if (result.error) {
        const msg = `${name}: failed to spawn sharedserver (${result.error.message})`
        log("error", msg); toast("error", msg); return hooks
    }
    if (result.status !== 0) {
        const stderr = result.stderr?.toString().trim()
        const msg = `${name}: sharedserver use exited ${result.status}${stderr ? ` (${stderr})` : ""}`
        log("error", msg); toast("error", msg); return hooks
    }

    attached.push({ binary, name, env })
    if (pre === "stopped" || pre === "unknown") {
        log("info", `started crib "${name}" (${wrapped.cmd} ${wrapped.args.join(" ")})`)
    } else {
        log("info", `attached to running crib "${name}" (was ${pre})`)
    }

    scheduleProcessHealthCheck(binary, name, env, log, toast, 2500)
    scheduleMcpHealthCheck(client, mcpName, log, toast, 5000)
    return hooks
}

export default CribsheetPlugin
