"""Per-call projects across REAL streamable-HTTP calls, on both protocol eras.

There is no per-connection current project (design: "Retire use_project and
implicit anchoring (all eras)"): every call names its project, or is ASKED for
it, and the answer is for that call only. How crib asks depends on the era:

  1. HANDSHAKE (offered under protocol "auto" and "stateful"): a server-initiated
     `elicitation/create` on the same connection; a client without an
     elicitation handler gets the actionable refusal.
  2. 2026-07-28 (offered under "auto" and "stateless"; under "stateful" a
     client that speaks it directly is still served): the ask is RETURNED as an `InputRequiredResult` and
     the client retries with the answer (crib/server.py `_ask_per_call`), for
     the unanchored read and the destructive confirm alike.

Only an e2e round-trip over HTTP shows both: the in-memory transport has neither
the per-request era header nor a real retry.
"""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from typing import Any

import pytest

from crib.app import Crib
from crib.config import Config
from crib.paths import Paths
from crib.server import build_server
from crib.store import InMemoryStore


def asyncio_run(coro):

    return asyncio.run(coro)


@pytest.fixture()
def crib(tmp_path, monkeypatch):
    monkeypatch.setenv("CRIB_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("CRIB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CRIB_INDEX_DIR", str(tmp_path / "index"))
    return Crib(Paths.resolve().ensure(), Config(), InMemoryStore())


@pytest.fixture()
def protocol():
    """`[daemon] protocol` for the served daemon; override with
    `@pytest.mark.parametrize("protocol", [...])`."""
    return "auto"


@pytest.fixture()
def http_url(crib, protocol):
    """A REAL daemon: the FastMCP app on streamable HTTP via uvicorn, on an
    ephemeral port, prepared the PRODUCTION way (_prepare_http_serve — the same
    function _serve_async's http branch calls) so the era/idle behavior under
    test is the daemon's actual behavior. The in-memory transport reuses one
    session object, so the ServerSession-per-request failure mode cannot
    reproduce there — the failure is only visible over a real client session
    spanning several calls."""
    import uvicorn

    from crib.server import _prepare_http_serve

    mcp = build_server(crib)
    mw = _prepare_http_serve(mcp, protocol)
    app = mcp.http_app(transport="streamable-http", middleware=mw)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.monotonic() + 20.0
    while not server.started:
        if time.monotonic() > deadline or not t.is_alive():
            server.should_exit = True
            t.join(timeout=5)
            raise RuntimeError("uvicorn did not start for the HTTP session test")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    t.join(timeout=5)


def _data(res: Any) -> Any:
    return getattr(res, "data", res)


def _counting(answer):
    asked: list[str] = []

    async def handler(message, response_type, params, ctx):  # noqa: ANN001
        asked.append(message)
        return answer

    return handler, asked


def test_handshake_asks_per_call_and_nothing_sticks(crib, http_url):
    """A read naming no project is ASKED (sync and async tools alike), the
    answer runs that call, and the NEXT selector-less call is asked again."""
    from fastmcp import Client

    asyncio.run(crib.project_create("alpha"))
    assert "alpha" in crib.projects(), "precondition failed: project_create didn't land"
    handler, asked = _counting("alpha")

    async def session():
        async with Client(http_url, mode="legacy", elicitation_handler=handler) as c:
            one = await c.call_tool("note_lookup", {"query": "anything"})  # sync
            two = await c.call_tool("note_reindex", {})                    # async
            three = await c.call_tool("note_lookup", {"query": "again"})
            return one, two, three

    asyncio_run(session())
    assert len(asked) == 3  # every selector-less call asked; nothing carried over
    assert all("named no project" in m for m in asked)


def test_handshake_refuses_without_a_handler(crib, http_url):
    from fastmcp import Client

    async def session():
        async with Client(http_url, mode="legacy") as c:  # no elicitation handler
            return await c.call_tool("note_lookup", {"query": "anything"})

    with pytest.raises(Exception, match="named no project") as exc:
        asyncio_run(session())
    assert "project=<name>" in str(exc.value)


def test_project_use_and_current_are_gone(crib, http_url):
    from fastmcp import Client

    async def session():
        async with Client(http_url, mode="legacy") as c:
            return {t.name for t in await c.list_tools()}

    names = asyncio_run(session())
    assert not names & {"project_use", "project_current"}
    assert "note_lookup" in names


def _connect(url, mode, project="alpha"):
    """Open a client with `mode`, call one read; (negotiated revision, data)."""
    from fastmcp import Client

    async def session():
        async with Client(url, mode=mode) as c:
            out = await c.call_tool("note_lookup", {"project": project, "query": "x"})
            return getattr(c, "protocol_version", None), out

    return asyncio_run(session())


def _discover(url):
    """POST server/discover as a 2026 client would; the result dict."""
    import httpx

    r = httpx.post(
        url,
        json={"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {
            "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                      "io.modelcontextprotocol/clientCapabilities": {}}}},
        headers={"accept": "application/json, text/event-stream",
                 "content-type": "application/json",
                 "mcp-protocol-version": "2026-07-28",
                 "mcp-method": "server/discover"},
        timeout=10,
    )
    body = r.text
    if body.lstrip().startswith("event:") or "data:" in body:
        import json as _json

        body = next(line[5:] for line in body.splitlines() if line.startswith("data:"))
        return _json.loads(body)["result"]
    return r.json()["result"]


def test_auto_offers_both_revisions(crib, http_url):
    """The default: discover lists 2026-07-28 (with what the combiner records:
    capabilities, instructions, serverInfo), so a probing client gets 2026,
    and a handshake client is still served."""
    asyncio.run(crib.project_create("alpha"))
    found = _discover(http_url)
    versions = found.get("supportedVersions") or found.get("supported_versions")
    assert "2026-07-28" in versions
    assert found.get("capabilities", {}).get("tools") is not None
    assert found.get("instructions")
    meta = found.get("_meta", {})
    from crib import __version__

    info = meta.get("io.modelcontextprotocol/serverInfo", {})
    assert info.get("name") == "cribsheet" and info.get("version") == __version__
    era, out = _connect(http_url, "auto")
    assert era == "2026-07-28" and out is not None
    era, out = _connect(http_url, "legacy")
    assert era != "2026-07-28" and out is not None


@pytest.mark.parametrize("protocol", ["stateful"])
def test_handshake_offers_only_the_handshake(crib, http_url):
    """protocol = "stateful": discover lists nothing, so a probing client
    falls back to the stateful handshake."""
    asyncio.run(crib.project_create("alpha"))
    found = _discover(http_url)
    assert not (found.get("supportedVersions") or found.get("supported_versions"))
    era, out = _connect(http_url, "auto")
    assert era is not None and era != "2026-07-28" and out is not None


@pytest.mark.parametrize("protocol", ["stateless"])
def test_2026_only_refuses_the_handshake(crib, http_url):
    """protocol = "stateless": 2026-07-28 is served, initialize is refused with the
    setting named, and a probing client lands on 2026."""
    asyncio.run(crib.project_create("alpha"))
    era, out = _connect(http_url, "auto")
    assert era == "2026-07-28" and out is not None
    with pytest.raises(Exception, match="2026-07-28 only"):
        _connect(http_url, "legacy")


def _post(url, method, version=None, session=None, notify=False):
    """One raw JSON-RPC POST; the httpx response."""
    import httpx

    headers = {"accept": "application/json, text/event-stream",
               "content-type": "application/json"}
    if version:
        headers["mcp-protocol-version"] = version
    if session:
        headers["mcp-session-id"] = session
    msg = {"jsonrpc": "2.0", "method": method, "params": {}}
    if method == "initialize":
        msg["params"] = {"protocolVersion": "2025-11-25", "capabilities": {},
                         "clientInfo": {"name": "t", "version": "0"}}
    if not notify:
        msg["id"] = 1
    return httpx.post(url, json=msg, headers=headers, timeout=10)


@pytest.mark.parametrize("protocol", ["stateless"])
def test_2026_only_never_opens_a_handshake_session(crib, http_url):
    """The review's bypass: initialize refused, then notifications/initialized
    and a tool call on the session it handed out. At the HTTP gate no session
    id is handed out and every handshake-era request is a 400."""
    r = _post(http_url, "initialize")
    assert r.status_code == 400 and "mcp-session-id" not in r.headers
    assert "2026-07-28 only" in r.text
    # a second version header must not smuggle a handshake past the gate
    # (mcp 2 reads the first of repeated headers), in either order
    import httpx

    for pair in (("2025-11-25", "2026-07-28"), ("2026-07-28", "2025-11-25")):
        r = httpx.post(
            http_url,
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                             "clientInfo": {"name": "t", "version": "0"}}},
            headers=[("accept", "application/json, text/event-stream"),
                     ("content-type", "application/json"),
                     ("mcp-protocol-version", pair[0]),
                     ("mcp-protocol-version", pair[1])],
            timeout=10,
        )
        assert r.status_code == 400 and "mcp-session-id" not in r.headers
    for method, notify in (("notifications/initialized", True), ("tools/list", False)):
        r = _post(http_url, method, version="2025-11-25", session="anything",
                  notify=notify)
        assert r.status_code == 400


@pytest.mark.parametrize("protocol", ["stateless"])
def test_the_cli_speaks_2026_to_a_2026_only_daemon(crib, http_url):
    """The CLI's client follows [daemon] protocol: on "stateless" it connects with
    2026-07-28 and still answers the delete confirmation (a returned ask)."""
    from urllib.parse import urlparse

    from crib import cli
    from crib.client import DaemonClient
    from crib.config import DaemonConfig

    asyncio.run(crib.project_create("doomed"))
    u = urlparse(http_url)
    client = DaemonClient(DaemonConfig(host=u.hostname, port=u.port, protocol="stateless"))
    assert client._mode == "2026-07-28"
    asyncio.run(client._call("project_delete", {"project": "doomed"}, None,
                             cli._delete_confirmation("doomed")))
    assert "doomed" not in crib.projects()


def test_the_cli_keeps_the_handshake_otherwise():
    from crib.client import DaemonClient
    from crib.config import DaemonConfig

    for p in ("auto", "stateful"):
        assert DaemonClient(DaemonConfig(protocol=p))._mode == "legacy"


def test_the_protocol_setting_is_checked_when_the_config_loads(tmp_path, capsys):
    """The version string, quoted or as a bare TOML date, reads as
    "stateless"; an unknown value (the pre-release "2026" and "handshake"
    included) warns, names the file, and falls back to "auto"."""
    from crib.client import DaemonClient
    from crib.config import Config

    f = tmp_path / "config.toml"
    for given in ('"2026-07-28"', "2026-07-28", '"stateless"'):
        f.write_text(f"[daemon]\nprotocol = {given}\n")
        cfg = Config.load(f)
        assert cfg.daemon.protocol == "stateless", given
        assert DaemonClient(cfg.daemon)._mode == "2026-07-28"
    for given in ('"modern"', '"2026"', "2026", '"handshake"'):
        f.write_text(f"[daemon]\nprotocol = {given}\n")
        cfg = Config.load(f)
        assert cfg.daemon.protocol == "auto", given
        err = capsys.readouterr().err
        assert "protocol" in err and str(f) in err


def test_an_unknown_protocol_setting_is_refused():
    from crib.config import DaemonConfig

    with pytest.raises(ValueError, match="auto, stateful or stateless"):
        DaemonConfig(protocol="legacy").resolved_protocol()
    assert DaemonConfig().resolved_protocol() == "auto"
    assert DaemonConfig(protocol="2026-07-28").resolved_protocol() == "stateless"


# ── 2026-07-28: the ask is RETURNED and answered on the retry ────────────────


@pytest.mark.parametrize("protocol", ["auto", "stateless"])
def test_2026_an_explicit_project_needs_no_ask(crib, http_url):
    from fastmcp import Client

    asyncio.run(crib.project_create("alpha"))
    handler, asked = _counting("alpha")

    async def session():
        async with Client(http_url, mode="2026-07-28",
                          elicitation_handler=handler) as c:
            return await c.call_tool("note_lookup", {"project": "alpha", "query": "x"})

    assert asyncio_run(session()) is not None
    assert asked == []


@pytest.mark.parametrize("protocol", ["auto", "stateless"])
def test_2026_asks_per_call_by_returning_the_question(crib, http_url):
    """A selector-less read on 2026: crib returns an InputRequiredResult, the
    client asks its human and retries with the answer, the call runs. Every
    such call asks again."""
    from fastmcp import Client

    asyncio.run(crib.project_create("alpha"))
    handler, asked = _counting("alpha")

    async def session():
        async with Client(http_url, mode="2026-07-28",
                          elicitation_handler=handler) as c:
            one = await c.call_tool("note_lookup", {"query": "anything"})
            two = await c.call_tool("note_lookup", {"query": "again"})
            return one, two

    one, two = asyncio_run(session())
    assert one is not None and two is not None
    assert len(asked) == 2


@pytest.mark.parametrize("protocol", ["auto", "stateless"])
def test_2026_a_declined_ask_refuses_actionably(crib, http_url):
    from fastmcp import Client
    from fastmcp.client.elicitation import ElicitResult

    async def decline(message, response_type, params, ctx):  # noqa: ANN001
        return ElicitResult(action="decline")

    async def session():
        async with Client(http_url, mode="2026-07-28",
                          elicitation_handler=decline) as c:
            return await c.call_tool("note_lookup", {"query": "anything"})

    with pytest.raises(Exception, match="named no project"):
        asyncio_run(session())


@pytest.mark.parametrize("protocol", ["auto", "stateless"])
def test_2026_destructive_confirm_is_asked_per_call(crib, http_url):
    """project_delete confirms by asking; on 2026 the confirmation round-trips
    as a returned ask, sealed to this call, and a wrong echo aborts."""
    from fastmcp import Client

    asyncio.run(crib.project_create("doomed"))
    asyncio.run(crib.project_create("kept"))
    wrong, _ = _counting("not-it")
    right, asked = _counting("doomed")

    async def delete(project, handler):
        async with Client(http_url, mode="2026-07-28",
                          elicitation_handler=handler) as c:
            return await c.call_tool("project_delete", {"project": project})

    with pytest.raises(Exception, match="did not echo"):
        asyncio_run(delete("kept", wrong))
    assert "kept" in crib.projects()
    asyncio_run(delete("doomed", right))
    assert len(asked) == 1 and "doomed" not in crib.projects()


@pytest.mark.parametrize("protocol", ["auto", "stateless"])
def test_2026_a_write_with_no_project_asks_for_its_target(crib, http_url):
    """The served schema requires project or project_path on writes (so a
    validating client or proxy never omits both); a client that does omit
    both is asked on 2026, per call, and the note lands where it answered."""
    from fastmcp import Client

    asyncio.run(crib.project_create("alpha"))
    handler, asked = _counting("alpha")

    async def session():
        async with Client(http_url, mode="2026-07-28",
                          elicitation_handler=handler) as c:
            return await c.call_tool(
                "note_store", {"title": "asked", "content": "where does this go"})

    out = _data(asyncio_run(session()))
    assert len(asked) == 1
    assert out["project"] == "alpha"


# ── the CLI's delete, run BY the daemon (its warm state goes with it) ────────


def test_the_cli_client_answers_the_delete_confirmation(crib, http_url):
    """`crib project delete` with a daemon up: the human confirmed in the
    terminal, so the CLI's client answers the daemon's confirmation (echo the
    name) and the daemon deletes the project itself; any other question is
    declined."""
    from urllib.parse import urlparse

    from crib import cli
    from crib.client import DaemonClient
    from crib.config import DaemonConfig

    asyncio.run(crib.project_create("doomed"))
    asyncio.run(crib.project_create("kept"))
    u = urlparse(http_url)
    client = DaemonClient(DaemonConfig(host=u.hostname, port=u.port))
    asyncio.run(client._call("project_delete", {"project": "doomed"}, None,
                             cli._delete_confirmation("doomed")))
    assert "doomed" not in crib.projects()
    # answering for a different project echoes nothing: the delete is refused
    with pytest.raises(Exception, match="did not echo|aborted|confirmation"):
        asyncio.run(client._call("project_delete", {"project": "kept"}, None,
                                 cli._delete_confirmation("doomed")))
    assert "kept" in crib.projects()


def test_the_delete_confirmation_answers_only_its_own_question():
    from crib import cli

    ans = cli._delete_confirmation("p")
    assert ans("Confirm: DELETE crib project 'p' ... Type the project name 'p'") == "p"
    assert ans("Which crib project should this fact be stored in?") is None
    assert ans("Type the project name 'other'") is None
