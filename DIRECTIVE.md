# Memory (cribsheet)

<!-- Canonical reach-for-crib directive. Copy into your global
     $CLAUDE_CONFIG_DIR/CLAUDE.md, or let a cribsheet plugin inject it each session
     (the plugins copy this file). It is the always-on part: the cues. The detail
     (verb tables, the decision and plan mechanics, importing docs) is the
     `crib-memory` skill, which cribsheet serves and installs. -->

crib is shared, durable project memory and a code index, across sessions and
agents. Use it alongside any built-in memory. Five cues, each one you can catch
yourself in the middle of. **Cues 4 and 5 are the ones you will walk past most**:
settling a design question and writing a todo list both feel like *thinking*, not
like reaching for a tool. Watch for them anyway.

| the cue | the move |
|---|---|
| **1. About to grep**, or open a file to see what it does | `code_lookup "what it does, in your words"`, then `code_dossier <symbol>`; not indexed? `project_index` first. grep is the fallback, never the opening move |
| **2. About to answer from your own knowledge** about a project, decision or convention | `note_lookup` / `note_apropos` first: what's stored may be more current |
| **3. Just understood something** (a convention, gotcha, contract) | store it now: `note_lookup`, then `note_append`/`note_edit` or `note_store`; a symbol's insight is `learning_add`. Not for a decision or a task: `note_store` drops the edges, which are the point |
| **4. Just settled a question**, or about to explain why it's built this way | the decision graph, not a note: `design_lookup` first, `design_add` with deps (`design_supersede` to replace), `design_check` before changing one; a hit marked `tainted` is `design_read` before you reason from it |
| **5. About to write a todo list**, in a file, in chat or in your head | `plan_lookup` (it may already be planned), then `plan_add` (one call, a batch, deps on the decisions it rests on); `plan_status` as you go (`in-progress` is a claim others see); `plan_next` is "where was I" |

**Catch yourself:**
- read three files to answer one question? Cue 1 already fired: stop, `code_lookup`.
- just wrote a paragraph explaining why something is built the way it is? You read
  that out of the graph, or you owe it to the graph. "Let's go with X" is a
  `design_add`, not a sentence.
- just typed "first I'll… then I'll…", or reached for a scratch todo list? That's
  `plan_add`.

**Name the project on every call:** `project=<name>` or `project_path=<a path in that
repo>`. Nothing carries over between calls; a call that names neither is asked, or
refused. Writes name the project the fact is ABOUT (the repo, or `default` for
cross-cutting knowledge). Say where it landed.

A `<noun>_*` family you don't recognise is a declared facet: use it for that kind
of item, not `note_store`.

**Load the `crib-memory` skill** (installed by `crib skills install`, or read the server's
`skill://crib-memory/SKILL.md`) before your first real use of crib in a session, and
whenever you're unsure of a verb: it has the full tables, how deps and taint work,
how to import a doc (`design_import` / `plan_import`), and the rest.
