"""The CLI as an MCP client of the warm `crib` daemon (DESIGN §10.2).

`crib <verb>` does not pay the cold-start cost (store connection + embedder
weights) on every call. Instead it attaches — via sharedserver — to the one
long-lived `crib --mcp --http` process (the same one Claude talks to over MCP),
speaks the MCP tool surface over TCP, and detaches. sharedserver's refcount +
grace keep that process warm between invocations; dead-client detection reaps
our refcount if the CLI crashes mid-call.

Requires the `sharedserver` binary on PATH; without it use `--no-daemon` (or
set `[daemon].enabled = false`) to fall back to in-process `Crib.open()`.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable
from typing import Any, Protocol

from . import sharedserver
from .config import DaemonConfig


class ProgressHandler(Protocol):
    """The progress-callback shape fastmcp's `call_tool` accepts (its `ProgressFnT`,
    structural). Declared here so this module's public types carry no fastmcp
    import and OUR boundary stays concretely typed rather than Any."""

    async def __call__(
        self, progress: float, total: float | None, message: str | None
    ) -> None: ...  # pragma: no cover


class DaemonError(RuntimeError):
    pass


def _data(res: Any) -> Any:
    """Unwrap a CallToolResult to plain Python.

    Prefer ``structured_content`` (the faithful JSON dict the daemon emitted) over
    ``.data``: FastMCP's client-side typed reconstruction of ``.data`` collapses a
    list-of-objects return into empty, field-less models — e.g. ``lookup`` came
    back as ``[Root(), Root()]``, serializing to ``[{}, {}]`` and rendering as
    ``Root()`` — because it can't rebuild the item type from the output schema.
    ``.data`` stays correct for scalar/string returns, so it remains the fallback.
    Every crib tool's structured output is the ``{"result": <value>}`` envelope
    FastMCP wraps non-object returns in; unwrap it. Dict-returning tools (writes)
    surface their dict directly (keys != {"result"}), so pass those through as-is."""
    sc = getattr(res, "structured_content", None)
    if isinstance(sc, dict):
        return sc["result"] if set(sc) == {"result"} else sc
    data = getattr(res, "data", None)
    if data is not None:
        return data
    blocks = getattr(res, "content", None) or []
    return "".join(getattr(b, "text", "") for b in blocks)


def _elicitation(answer: Callable[[str], str | None] | None) -> dict[str, Any]:
    """fastmcp Client kwargs answering elicitations with `answer` (none: the
    client declares no elicitation support, as before)."""
    if answer is None:
        return {}
    from fastmcp.client.elicitation import ElicitResult

    async def handler(message: str, _type: Any, _params: Any, _ctx: Any) -> Any:
        reply = answer(message)
        return reply if reply is not None else ElicitResult(action="decline")

    return {"elicitation_handler": handler}


class DaemonClient:
    """Attach to the warm daemon for the duration of a `with` block.

    `__enter__` increments the sharedserver refcount (starting the daemon if no
    one else has it up); `__exit__` decrements it, leaving the grace period to
    keep it warm for the next call.
    """

    def __init__(self, cfg: DaemonConfig, ready_timeout: float = 30.0) -> None:
        self.cfg = cfg
        self.url = f"http://{cfg.host}:{cfg.port}/mcp"
        self.ready_timeout = ready_timeout

    @property
    def _command(self) -> list[str]:
        # Must match the sharedServer registration so `use` attaches to the same
        # process rather than racing a second one onto the port.
        return [
            "crib",
            "--mcp",
            "--http",
            "--host",
            self.cfg.host,
            "--port",
            str(self.cfg.port),
        ]

    def __enter__(self) -> "DaemonClient":
        sharedserver.use(self.cfg.name, self._command, self.cfg.grace_period)
        return self

    def __exit__(self, exc_type: object, exc_value: object, exc_tb: object) -> None:
        sharedserver.unuse(self.cfg.name)

    def call(
        self,
        tool: str,
        arguments: dict[str, Any],
        progress_handler: ProgressHandler | None = None,
        answer: Callable[[str], str | None] | None = None,
    ) -> Any:
        """Call one MCP tool and return its result as plain Python.

        `progress_handler`, when given, receives the tool's progress notifications
        as they stream in (rendered by the CLI's sweep ticker). `answer`, when
        given, answers the tool's elicitations: called with each question's
        text, its reply is the answer (None declines). The CLI passes one only
        for a question the human has already answered in the terminal."""
        args = {k: v for k, v in arguments.items() if v is not None}
        return asyncio.run(self._call(tool, args, progress_handler, answer))

    def _make_client(
        self,
        answer: Callable[[str], str | None] | None = None,
        mode: str | None = None,
    ) -> Any:
        """A fastmcp Client for the daemon, presenting the inbound bearer when the
        daemon is locked down (CRIBSHEET_AUTH_TOKEN). This is the direct CLI ↔
        daemon path; the combiner reaches the same daemon over its own
        (separately-configured via servers.json) authenticated connection."""
        from fastmcp import Client  # lazy: keeps the package importable without it

        tok = (os.environ.get("CRIBSHEET_AUTH_TOKEN") or "").strip()
        if tok:
            from fastmcp.client.transports.http import StreamableHttpTransport

            return Client(
                StreamableHttpTransport(
                    self.url, headers={"Authorization": f"Bearer {tok}"}
                ),
                mode=mode or self._mode,
                **_elicitation(answer),
            )
        return Client(self.url, mode=mode or self._mode, **_elicitation(answer))

    @property
    def _mode(self) -> str:
        """The protocol revision the CLI speaks to its daemon: the stateful
        handshake ("legacy"), unless the daemon offers only 2026-07-28 ([daemon]
        protocol = "stateless"), where it refuses initialize. Both serve the same
        tools and answer the same asks (a server-initiated elicitation on the
        handshake, a returned question on 2026, both through `answer`); the
        handshake is kept as the default because it is the long-tested path."""
        from crib.config import protocol_choice

        stateless = protocol_choice(self.cfg.protocol) == "stateless"
        return "2026-07-28" if stateless else "legacy"

    async def _call(
        self,
        tool: str,
        args: dict[str, Any],
        progress_handler: ProgressHandler | None = None,
        answer: Callable[[str], str | None] | None = None,
    ) -> Any:
        await self._wait_ready()
        async with self._make_client(answer) as client:
            return _data(
                await client.call_tool(tool, args, progress_handler=progress_handler)
            )

    async def _wait_ready(self) -> None:
        """Poll until the daemon answers — it may still be starting if we (not
        Claude's MCP host) just launched it."""
        deadline = time.monotonic() + self.ready_timeout
        last: Exception | None = None
        while time.monotonic() < deadline:
            try:
                if self._mode == "legacy":
                    async with self._make_client() as client:
                        await client.ping()
                else:
                    # 2026-07-28 has no ping, and a client pinned to it opens no
                    # connection on entry; an auto client sends server/discover
                    # as it connects, which is the round-trip that proves the
                    # daemon answers.
                    async with self._make_client(mode="auto"):
                        pass
                return
            except Exception as e:  # noqa: BLE001 — any error means not-ready-yet
                last = e
                await asyncio.sleep(0.3)
        raise DaemonError(
            f"crib daemon at {self.url} did not become ready in "
            f"{self.ready_timeout:.0f}s: {last}"
        )
