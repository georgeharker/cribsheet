---
description: Install, update, remove or check cribsheet's crib-memory skill for Claude Code
argument-hint: "[install|uninstall|status] [--target claude|agents|all]"
allowed-tools: Bash(${CLAUDE_PLUGIN_ROOT}/bin/crib:*)
---

Run this and report its output to the user in one or two sentences:

!`"${CLAUDE_PLUGIN_ROOT}/bin/crib" skills --target claude $ARGUMENTS`

The skill is crib's full guidance (the verb tables, how decision deps and taint
work, the plan facet, importing a doc, learnings). The short always-on directive
names the cues; the skill is the detail behind them. It is installed into
`$CLAUDE_CONFIG_DIR/skills` (else `~/.claude/skills`) with a `.installed-by`
marker. A copy managed by mcp-combiner, or one cribsheet didn't install, is left
alone. A new skill is picked up when the next session starts.
