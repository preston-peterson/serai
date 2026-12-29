"""/ws/attach end to end: the real endpoint, a real tmux server on a throwaway
socket dir (TMUX_TMPDIR) with no user config, and the control-mode bridge in
between. Never touches the user's tmux server."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time

import pytest
from fastapi.testclient import TestClient

from serai import sessions, tmuxctl
from serai.main import app
from serai.ws import attach as ws_attach

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")


@pytest.fixture
def tmux(monkeypatch, tmp_path):
    sock = tempfile.mkdtemp(prefix="serai-ws-", dir="/tmp")    # short: sockets are length-capped
    monkeypatch.setenv("TMUX_TMPDIR", sock)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))                      # no ~/.tmux.conf
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setenv("ENV", "")
    monkeypatch.setenv("SERAI_AUTH", "off")
    monkeypatch.setenv("SERAI_CONFIG_DIR", str(tmp_path / "cfg"))
    # Pings guarantee a frame at least this often, so no receive() blocks long.
    monkeypatch.setattr(ws_attach, "WS_PING_INTERVAL", 0.1)

    def run(*args):
        return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=10)
    yield run
    run("kill-server")
    shutil.rmtree(sock, ignore_errors=True)


class Conn:
    """Collects frames from a websocket, with deadlines instead of hangs."""

    def __init__(self, ws):
        self.ws = ws
        self.data = b""
        self.texts: list[dict] = []
        self.close_code = None

    def pump(self, until, timeout=8.0):
        end = time.time() + timeout
        while time.time() < end and self.close_code is None:
            m = self.ws.receive()
            if m["type"] == "websocket.close":
                self.close_code = m.get("code")
                break
            if m.get("bytes") is not None:
                self.data += m["bytes"]
            elif m.get("text") is not None:
                try:
                    self.texts.append(json.loads(m["text"]))
                except ValueError:
                    self.texts.append({"raw": m["text"]})
            if until(self):
                return True
        return until(self)


def _seeded(c):
    return {"seed": "end"} in c.texts


def test_attach_creates_seeds_and_round_trips_input(tmux):
    with TestClient(app).websocket_connect(
            "/ws/attach?host=local&kind=shell&label=wsdemo&cols=100&rows=30") as ws:
        c = Conn(ws)
        assert c.pump(_seeded)
        begin = next(t for t in c.texts if t.get("seed") == "begin")
        assert (begin["cols"], begin["rows"]) == (100, 30)   # created at the browser's size
        ws.send_bytes(b"echo ws-$((6*7))\r")
        assert c.pump(lambda c: b"ws-42" in c.data)
    assert tmux("has-session", "-t", "=shell-wsdemo").returncode == 0, \
        "closing the socket must leave the session running (invariant #4)"


def test_attach_never_touches_the_users_tmux_options(tmux):
    with TestClient(app).websocket_connect("/ws/attach?host=local&kind=shell&label=opts") as ws:
        assert Conn(ws).pump(_seeded)
    assert tmux("show-options", "-t", "shell-opts", "mouse").stdout.strip() in ("", "mouse off")
    assert "manual" not in tmux("show-options", "-w", "-t", "shell-opts", "window-size").stdout


def test_resize_frame_sizes_the_window(tmux):
    with TestClient(app).websocket_connect("/ws/attach?host=local&kind=shell&label=rsz") as ws:
        c = Conn(ws)
        assert c.pump(_seeded)
        ws.send_text(json.dumps({"resize": {"cols": 101, "rows": 31}}))

        def sized(_):
            r = tmux("display-message", "-p", "-t", "shell-rsz", "#{window_width}x#{window_height}")
            return r.stdout.strip() == "101x31"
        assert c.pump(sized)


def test_browser_ping_never_reaches_the_pane_and_server_pings(tmux):
    with TestClient(app).websocket_connect("/ws/attach?host=local&kind=shell&label=png") as ws:
        c = Conn(ws)
        assert c.pump(_seeded)
        ws.send_text(json.dumps({"ping": 1}))
        ws.send_bytes(b"echo after-ping\r")
        assert c.pump(lambda c: b"after-ping\r\n" in c.data)
        assert c.pump(lambda c: {"ping": 1} in c.texts)
    assert '{"ping"' not in tmux("capture-pane", "-p", "-t", "shell-png").stdout


def test_close_4410_when_the_session_is_killed(tmux):
    with TestClient(app).websocket_connect("/ws/attach?host=local&kind=shell&label=gone") as ws:
        c = Conn(ws)
        assert c.pump(_seeded)
        tmux("kill-session", "-t", "=shell-gone")
        assert c.pump(lambda c: c.close_code is not None)
        assert c.close_code == 4410, "a gone session must not be auto-recreated"


def test_close_4410_when_the_program_exits(tmux):
    with TestClient(app).websocket_connect("/ws/attach?host=local&kind=shell&label=bye") as ws:
        c = Conn(ws)
        assert c.pump(_seeded)
        ws.send_bytes(b"exit\r")
        assert c.pump(lambda c: c.close_code is not None)
        assert c.close_code == 4410


def test_unattachable_but_alive_is_retryable(tmux, monkeypatch):
    tmux("new-session", "-d", "-s", "shell-stuck")
    monkeypatch.setattr(tmuxctl, "control_argv", lambda host, name, pause_after=3: ["false"])
    with TestClient(app).websocket_connect("/ws/attach?host=local&kind=shell&label=stuck") as ws:
        c = Conn(ws)
        assert c.pump(lambda c: c.close_code is not None)
        assert c.close_code == 1011
        assert any("error" in t for t in c.texts)


def test_failed_create_is_final(tmux, monkeypatch):
    monkeypatch.setattr(sessions, "create_session", lambda argv: False)
    with TestClient(app).websocket_connect("/ws/attach?host=local&kind=shell&label=nope") as ws:
        c = Conn(ws)
        assert c.pump(lambda c: c.close_code is not None)
        assert c.close_code == 4410


def test_new_session_gets_its_dir_and_args_in_the_create(tmux, tmp_path, monkeypatch):
    """They ride the create command: a separate set-option raced it and failed
    on a session that didn't exist yet."""
    # A stand-in agent kind whose command is `true`: never launch a real agent
    # CLI from a test (it would start with this test's HOME and network access).
    monkeypatch.setitem(sessions._AGENTS, "fakeagent",
                        {"cmd": "true", "prefix": "fa-", "chip": "fa", "glyph": "x", "resume": {}})
    proj = tmp_path / "proj"
    proj.mkdir()
    url = f"/ws/attach?host=local&kind=fakeagent&label=dirargs&path={proj}&args=--demo-flag"
    with TestClient(app).websocket_connect(url) as ws:
        assert Conn(ws).pump(_seeded)
    show = lambda opt: tmux("show-options", "-v", "-t", "fa-dirargs", opt).stdout.strip()
    assert show("@serai_dir") == str(proj)
    assert show("@serai_args") == "--demo-flag"


def test_create_argv_puts_the_dir_option_last():
    # tmux reads an argument ending in ';' as a separator; a dir may end in one,
    # so it must be the final argument, where it can only end its own command.
    argv = sessions.create_argv("local", "cc-x", "claude", "/p", args="--a",
                                owner="bob", tags="t", start_dir="/p;")
    assert argv[-2:] == ["@serai_dir", "/p;"]
    assert argv.index("@serai_args") < argv.index("@serai_dir")


def test_session_state_tells_absent_from_unreachable(monkeypatch):
    rc = {}

    def fake_run(argv, **kw):
        if rc["v"] == "timeout":
            raise subprocess.TimeoutExpired(argv, 6)
        return subprocess.CompletedProcess(argv, rc["v"])
    monkeypatch.setattr(sessions.subprocess, "run", fake_run)
    for value, want in ((0, True), (1, False), (255, None), (127, None), ("timeout", None)):
        rc["v"] = value
        assert sessions.session_state("local", "x") is want, value
    rc["v"] = 255
    assert sessions.session_exists("local", "x") is False


def test_unreachable_host_neither_creates_nor_skips_the_owner_check(tmux, monkeypatch):
    created = []
    monkeypatch.setattr(sessions, "session_state", lambda host, name: None)
    monkeypatch.setattr(sessions, "create_session", lambda argv: created.append(argv) or True)
    with TestClient(app).websocket_connect("/ws/attach?host=local&kind=shell&label=down") as ws:
        c = Conn(ws)
        assert c.pump(lambda c: c.close_code is not None)
    assert c.close_code == 1011, "unknown is retryable, never a final 4410"
    assert created == []


def test_listing_flags_an_agent_session_parked_at_its_shell(tmux, monkeypatch):
    """at_prompt drives the v3 relaunch strip: an agent kind whose harness has
    exited to the _EXIT_SHELL prompt. A shell session is never "at prompt"."""
    monkeypatch.setitem(sessions._AGENTS, "fakeagent",
                        {"cmd": "true", "prefix": "fa-", "chip": "fa", "glyph": "x", "resume": {}})
    monkeypatch.setattr(sessions, "AGENT_KINDS", sessions.AGENT_KINDS | {"fakeagent"})
    assert sessions.create_session(sessions.create_argv("local", "fa-parked", "fakeagent"))
    assert sessions.create_session(sessions.create_argv("local", "shell-plain", "shell"))
    deadline = time.time() + 5
    while time.time() < deadline:
        by = {s.name: s for s in sessions.list_sessions("local")}
        if "fa-parked" in by and by["fa-parked"].at_prompt:
            break
        time.sleep(0.2)
    assert by["fa-parked"].at_prompt is True
    assert by["shell-plain"].at_prompt is False
    assert by["fa-parked"].as_dict()["at_prompt"] is True


def _fake_agent(monkeypatch, cmd):
    monkeypatch.setitem(sessions._AGENTS, "fakeagent",
                        {"cmd": cmd, "prefix": "fa-", "chip": "fa", "glyph": "x",
                         "resume": {"continue": " --continue", "resume": " --resume"}})
    monkeypatch.setattr(sessions, "AGENT_KINDS", sessions.AGENT_KINDS | {"fakeagent"})


def _wait_parked(name):
    deadline = time.time() + 5
    while time.time() < deadline:
        sessions.clear_cache("local")
        s = next((x for x in sessions.list_sessions("local") if x.name == name), None)
        if s and s.at_prompt:
            return s
        time.sleep(0.2)
    return None


def test_relaunch_types_the_launch_rule_into_a_parked_agent(tmux, monkeypatch):
    _fake_agent(monkeypatch, "echo relaunched-ok")
    assert sessions.create_session(sessions.create_argv("local", "fa-rl", "fakeagent"))
    assert _wait_parked("fa-rl")
    c = TestClient(app)
    # no profile yet -> an agent's default rule is resume
    r = c.post("/api/sessions/relaunch", json={"host": "local", "name": "fa-rl"})
    assert r.status_code == 200 and r.json()["command"] == "echo relaunched-ok --resume"
    assert _wait_parked("fa-rl")
    # a one-off "new" (the start-fresh button) adds no flag
    r = c.post("/api/sessions/relaunch", json={"host": "local", "name": "fa-rl", "launch": "new"})
    assert r.json()["command"] == "echo relaunched-ok"
    ok = lambda: tmux("capture-pane", "-p", "-t", "fa-rl").stdout.count("relaunched-ok") >= 3
    deadline = time.time() + 5
    while time.time() < deadline and not ok():
        time.sleep(0.1)
    assert ok(), "the create ran it once and each relaunch typed it again"
    assert c.post("/api/sessions/relaunch",
                  json={"host": "local", "name": "fa-rl", "launch": "; rm"}).status_code == 400


def test_relaunch_refuses_a_running_agent_and_a_shell(tmux, monkeypatch):
    _fake_agent(monkeypatch, "sleep 30")
    assert sessions.create_session(sessions.create_argv("local", "fa-busy", "fakeagent"))
    assert sessions.create_session(sessions.create_argv("local", "shell-rl", "shell"))
    time.sleep(0.5)
    c = TestClient(app)
    r = c.post("/api/sessions/relaunch", json={"host": "local", "name": "fa-busy"})
    assert r.status_code == 409, "typing into a running agent would be input, not a relaunch"
    assert c.post("/api/sessions/relaunch", json={"host": "local", "name": "shell-rl"}).status_code == 400
    assert c.post("/api/sessions/relaunch", json={"host": "local", "name": "fa-nope"}).status_code == 404


def test_a_pre_v3_wrapper_running_its_agent_is_not_at_prompt(tmux, monkeypatch):
    """Sessions created before job control was added keep running across the
    upgrade. Their wrapper shell owns the foreground, so only the child process
    shows the agent is still working -- relaunch must not type into it."""
    _fake_agent(monkeypatch, "sleep 30")
    old_style = "sleep 30" + sessions._EXIT_SHELL                  # no _JOB_CONTROL
    tmux("new-session", "-d", "-s", "fa-legacy", old_style)
    time.sleep(0.5)
    assert tmux("display-message", "-p", "-t", "fa-legacy",
                "#{pane_current_command}").stdout.strip() in sessions._SHELL_CMDS
    sessions.clear_cache("local")
    s = next(x for x in sessions.list_sessions("local") if x.name == "fa-legacy")
    assert s.at_prompt is False
    r = TestClient(app).post("/api/sessions/relaunch", json={"host": "local", "name": "fa-legacy"})
    assert r.status_code == 409
    assert sessions.pane_has_children("local", sessions.pane_pid("local", "fa-legacy")) is True


# -- item 29: shares --------------------------------------------------------------

def _as_user(monkeypatch, username, admin=False):
    monkeypatch.setattr("serai.ws.attach.auth.auth_enabled", lambda: True)
    monkeypatch.setattr("serai.ws.attach.auth.verify_token",
                        lambda tok: {"username": username, "admin": admin})


def _shared_session(tmux, level, label="shr"):
    """A live shell owned by alice, saved, and shared with bob at `level`."""
    from serai import store
    name = f"shell-{label}"
    tmux("new-session", "-d", "-s", name, "-x", "90", "-y", "25")
    tmux("set-option", "-t", f"={name}:", "@serai_owner", "alice")
    store.upsert([{"host": "local", "name": name, "kind": "shell", "label": label,
                   "path": "", "tags": [], "args": "", "owner": "alice"}])
    if level:
        store.set_shared("local", name, "bob", level)
    return name


def test_a_viewer_watches_but_cannot_type_or_resize(tmux, monkeypatch):
    name = _shared_session(tmux, "view")
    _as_user(monkeypatch, "bob")
    with TestClient(app).websocket_connect(f"/ws/attach?host=local&kind=shell&label=shr&cols=60&rows=15") as ws:
        c = Conn(ws)
        assert c.pump(_seeded)
        assert {"readonly": True} in c.texts
        begin = next(t for t in c.texts if t.get("seed") == "begin")
        assert (begin["cols"], begin["rows"]) == (90, 25), "the viewer adopts the pane's size"
        ws.send_bytes(b"echo viewer-$((6*7))\r")
        ws.send_text(json.dumps({"resize": {"cols": 50, "rows": 12}}))
        c.pump(lambda c: False, timeout=1.0)
    assert "viewer-42" not in tmux("capture-pane", "-p", "-t", f"={name}:").stdout
    size = tmux("display-message", "-p", "-t", f"={name}:", "#{window_width}x#{window_height}")
    assert size.stdout.strip() == "90x25", "a viewer must not reflow the owner's pane"


def test_a_use_share_attaches_and_types(tmux, monkeypatch):
    _shared_session(tmux, "use")
    _as_user(monkeypatch, "bob")
    with TestClient(app).websocket_connect("/ws/attach?host=local&kind=shell&label=shr") as ws:
        c = Conn(ws)
        assert c.pump(_seeded)
        assert {"readonly": True} not in c.texts
        ws.send_bytes(b"echo user-$((6*7))\r")
        assert c.pump(lambda c: b"user-42" in c.data)


def test_no_share_no_attach(tmux, monkeypatch):
    _shared_session(tmux, "")
    _as_user(monkeypatch, "bob")
    with TestClient(app).websocket_connect("/ws/attach?host=local&kind=shell&label=shr") as ws:
        c = Conn(ws)
        assert c.pump(lambda c: c.close_code is not None)
        assert c.close_code == 4403


def test_a_shared_attach_cannot_rewrite_the_owners_dir_or_args(tmux, tmp_path, monkeypatch):
    name = _shared_session(tmux, "use")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    show = lambda opt: tmux("show-options", "-v", "-t", f"={name}:", opt).stdout.strip()
    url = f"/ws/attach?host=local&kind=shell&label=shr&path={elsewhere}&args=--sneaky"
    _as_user(monkeypatch, "bob")
    with TestClient(app).websocket_connect(url) as ws:
        c = Conn(ws)
        assert c.pump(_seeded)
        c.pump(lambda c: False, timeout=0.5)
    assert show("@serai_dir") == "" and show("@serai_args") == ""
    # the owner's own attach still sets them (so the guard is what stopped bob)
    _as_user(monkeypatch, "alice")
    with TestClient(app).websocket_connect(url) as ws:
        c = Conn(ws)
        assert c.pump(_seeded)
        assert c.pump(lambda c: show("@serai_dir") == str(elsewhere), timeout=3.0)


def test_restoring_a_stopped_profile_stays_with_its_owner(tmux, monkeypatch):
    """A stopped session is a create. Before item 29 whoever created it claimed
    it -- an admin restoring someone's profile, or a guessed name, took it over."""
    from serai import store
    store.upsert([{"host": "local", "name": "shell-stopped", "kind": "shell", "label": "stopped",
                   "path": "", "tags": [], "args": "", "owner": "alice"}])
    store.set_shared("local", "shell-stopped", "bob", "use")
    url = "/ws/attach?host=local&kind=shell&label=stopped"
    _as_user(monkeypatch, "bob")
    with TestClient(app).websocket_connect(url) as ws:
        c = Conn(ws)
        assert c.pump(lambda c: c.close_code is not None)
        assert c.close_code == 4403, "a share covers the running session, not restarting it"
    assert tmux("has-session", "-t", "=shell-stopped").returncode != 0
    _as_user(monkeypatch, "root-admin", admin=True)
    with TestClient(app).websocket_connect(url) as ws:
        assert Conn(ws).pump(_seeded)
    owner = tmux("show-options", "-v", "-t", "=shell-stopped:", "@serai_owner").stdout.strip()
    assert owner == "alice", "restored for its owner, not for the admin who clicked"


# -- item 29: a share that ends or changes while its terminal is open -------------

@pytest.fixture
def people(tmux, monkeypatch):
    """One running app, with alice (the owner), bob and an admin told apart by
    their cookie. Entered as a context manager so http and websockets share one
    event loop, as they do in the real server."""
    from serai import auth, config
    monkeypatch.setattr(config, "parse_ssh_config", lambda *a, **k: [])
    for who in ("alice", "bob"):
        auth.add_user(who, "a-long-test-pw")
    auth.add_user("root-admin", "a-long-test-pw", admin=True)
    monkeypatch.setattr("serai.ws.attach.auth.auth_enabled", lambda: True)
    monkeypatch.setattr("serai.ws.attach.auth.verify_token",
                        lambda tok: {"username": tok, "admin": tok == "root-admin"} if tok else None)

    def cookie(who):
        return {"cookie": f"{auth.COOKIE}={who}"}

    with TestClient(app) as client:
        class People:
            @staticmethod
            def attach(who, label="shr"):
                return client.websocket_connect(f"/ws/attach?host=local&kind=shell&label={label}",
                                                headers=cookie(who))

            @staticmethod
            def post(who, path, **body):
                r = client.post(path, json=body, headers=cookie(who))
                assert r.status_code == 200, r.text
                return r.json()

            @staticmethod
            def delete(who, path):
                r = client.delete(path, headers=cookie(who))
                assert r.status_code == 200, r.text
        yield People
    from serai.api import live
    assert not live._live, "a closed terminal must not stay listed"


def _closed(c):
    return c.close_code is not None


def test_stop_cuts_off_an_open_terminal_but_not_the_owners(tmux, people):
    name = _shared_session(tmux, "use")
    with people.attach("alice") as own, people.attach("bob") as ws:
        a, c = Conn(own), Conn(ws)
        assert a.pump(_seeded) and c.pump(_seeded)
        ws.send_bytes(b"echo before-$((6*7))\r")
        assert c.pump(lambda c: b"before-42" in c.data)

        people.post("alice", "/api/share", host="local", name=name, user="bob", level="")
        t0 = time.time()
        assert c.pump(_closed, timeout=3.0) and c.close_code == 4403
        assert time.time() - t0 < 1.0, "right away, not at the next poll or reconnect"

        own.send_bytes(b"echo still-$((6*7))\r")
        assert a.pump(lambda a: b"still-42" in a.data), "the owner's terminal is untouched"
    with people.attach("bob") as ws:
        c = Conn(ws)
        assert c.pump(_closed) and c.close_code == 4403, "and there is no way back in"


def test_a_changed_level_reattaches_at_the_new_one(tmux, people):
    name = _shared_session(tmux, "use")
    for level in ("view", "use"):
        with people.attach("bob") as ws:
            c = Conn(ws)
            assert c.pump(_seeded)
            assert ({"readonly": True} in c.texts) == (level == "use"), "what bob had before the change"
            people.post("alice", "/api/share", host="local", name=name, user="bob", level=level)
            assert c.pump(_closed, timeout=3.0) and c.close_code == 4409


def test_saving_the_same_level_leaves_the_terminal_open(tmux, people):
    name = _shared_session(tmux, "use")
    with people.attach("bob") as ws:
        c = Conn(ws)
        assert c.pump(_seeded)
        people.post("alice", "/api/share", host="local", name=name, user="bob", level="use")
        people.post("alice", "/api/tags", host="local", name=name, tags=["web"])
        ws.send_bytes(b"echo kept-$((6*7))\r")
        assert c.pump(lambda c: b"kept-42" in c.data) and c.close_code is None


def test_ending_a_tag_share_cuts_off_too(tmux, people):
    name = _shared_session(tmux, "")
    tag = lambda *tags: people.post("alice", "/api/tags", host="local", name=name, tags=list(tags))
    share = lambda level: people.post("alice", "/api/share-tag", tag="web", user="bob", level=level)
    for end in (lambda: share(""), lambda: tag()):          # Stop, then untagging
        tag("web")
        share("use")
        with people.attach("bob") as ws:
            c = Conn(ws)
            assert c.pump(_seeded)
            end()
            assert c.pump(_closed, timeout=3.0) and c.close_code == 4403


def test_stopping_one_of_two_shares_leaves_what_the_other_gives(tmux, people):
    name = _shared_session(tmux, "use")
    people.post("alice", "/api/tags", host="local", name=name, tags=["web"])
    people.post("alice", "/api/share-tag", tag="web", user="bob", level="view")
    with people.attach("bob") as ws:
        c = Conn(ws)
        assert c.pump(_seeded) and {"readonly": True} not in c.texts
        people.post("alice", "/api/share", host="local", name=name, user="bob", level="")
        assert c.pump(_closed, timeout=3.0) and c.close_code == 4409
    with people.attach("bob") as ws:
        c = Conn(ws)
        assert c.pump(_seeded) and {"readonly": True} in c.texts


def test_a_rename_keeps_the_terminal_and_stop_still_finds_it(tmux, people):
    name = _shared_session(tmux, "use")
    with people.attach("bob") as ws:
        c = Conn(ws)
        assert c.pump(_seeded)
        new = people.post("alice", "/api/rename", host="local", name=name, kind="shell", label="moved")["name"]
        ws.send_bytes(b"echo moved-$((6*7))\r")
        assert c.pump(lambda c: b"moved-42" in c.data) and c.close_code is None
        people.post("alice", "/api/share", host="local", name=new, user="bob", level="")
        assert c.pump(_closed, timeout=3.0) and c.close_code == 4403


@pytest.mark.parametrize("end", ["forget", "remove-user"])
def test_forgetting_the_profile_or_the_person_cuts_off(tmux, people, end):
    name = _shared_session(tmux, "use")
    with people.attach("bob") as ws:
        c = Conn(ws)
        assert c.pump(_seeded)
        if end == "forget":
            people.post("alice", "/api/profiles/forget", host="local", name=name)
        else:
            people.delete("root-admin", "/api/users/bob")
        assert c.pump(_closed, timeout=3.0) and c.close_code == 4403


def test_a_stop_while_the_terminal_is_still_opening(tmux, people, monkeypatch):
    """Access is read before the control client starts (seconds, over ssh)."""
    from serai import store
    name = _shared_session(tmux, "use")
    start = ws_attach._start_control

    async def stopped_meanwhile(host, client):
        await start(host, client)
        store.set_shared("local", name, "bob", "")
    monkeypatch.setattr(ws_attach, "_start_control", stopped_meanwhile)
    with people.attach("bob") as ws:
        c = Conn(ws)
        assert c.pump(_closed, timeout=3.0) and c.close_code == 4403
