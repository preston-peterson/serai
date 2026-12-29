"""Item 29: sharing a session, or every session with a tag, with another user.

The rules: a share grants `view` or `use` on a running session and nothing
else -- every change stays with the owner and admins (`_owns`). It is stored
store-side, so a poll can never wipe it, and a tag share follows the tag.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from serai import auth, config, sessions, shares, store
from serai.api.common import _access
from serai.main import app

ALICE = {"username": "alice", "admin": False}
BOB = {"username": "bob", "admin": False}
ROOT = {"username": "root-admin", "admin": True}


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("SERAI_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(config, "parse_ssh_config", lambda *a, **k: [])
    return tmp_path


def _as(monkeypatch, who):
    monkeypatch.setattr("serai.main.auth.auth_enabled", lambda: True)
    monkeypatch.setattr("serai.main.auth.verify_token", lambda tok: dict(who))


def _profile(name="shell-demo", owner="alice", tags=()):
    store.upsert([{"host": "local", "name": name, "kind": "shell", "label": name[6:],
                   "path": "", "tags": list(tags), "args": "", "owner": owner}])


def _live(name="shell-demo", owner="alice", tags=()):
    return sessions.Session(host="local", name=name, kind="shell", label=name[6:],
                            state="idle", attached=False, owner=owner, tags=list(tags))


# -- the access rule ----------------------------------------------------------

def test_access_rules(cfg):
    assert _access(ALICE, "alice") == "owner"
    assert _access(ROOT, "alice") == "owner", "an admin still sees everything"
    assert _access(ROOT, "") == "owner"
    assert _access(BOB, "alice") == "", "not shared: hidden"
    assert _access(None, "alice") == ""
    assert _access(BOB, "alice", shared={"bob": "view"}) == "view"
    assert _access(BOB, "alice", shared={"bob": "use"}) == "use"
    assert _access(BOB, "alice", shared={"carol": "use"}) == ""
    assert _access(BOB, "", shared={"bob": "use"}) == "", "unowned can't be shared"

    shares.set_tag("alice", "work", "bob", "view")
    assert _access(BOB, "alice", tags=["work"]) == "view"
    assert _access(BOB, "alice", tags=["home"]) == "", "untagged: the share stops covering it"
    assert _access(BOB, "carol", tags=["work"]) == "", "tags are per owner"
    assert _access(BOB, "alice", tags=["work"], shared={"bob": "use"}) == "use", "the higher wins"
    shares.set_tag("alice", "ops", "bob", "use")
    assert _access(BOB, "alice", tags=["work", "ops"]) == "use"


# -- the store ----------------------------------------------------------------

def test_a_poll_never_wipes_a_share(cfg):
    _profile()
    assert store.set_shared("local", "shell-demo", "bob", "use") == {"bob": "use"}
    # a live row has no `shared`; one claiming a value is not believed either
    _profile()
    store.upsert([{"host": "local", "name": "shell-demo", "kind": "shell",
                   "owner": "alice", "shared": {"mallory": "use"}}])
    assert store.get("local", "shell-demo")["shared"] == {"bob": "use"}


def test_set_shared_revokes_and_validates(cfg):
    assert store.set_shared("local", "shell-nope", "bob", "use") is None, "no profile, no share"
    _profile()
    store.set_shared("local", "shell-demo", "bob", "view")
    store.set_shared("local", "shell-demo", "carol", "use")
    assert store.set_shared("local", "shell-demo", "bob", "") == {"carol": "use"}
    with pytest.raises(ValueError):
        store.set_shared("local", "shell-demo", "bob", "admin")


def test_rename_carries_the_profile_across(cfg):
    _profile()
    store.set_shared("local", "shell-demo", "bob", "use")
    store.set_favorite("local", "shell-demo", True)
    store.rename("local", "shell-demo", "shell-renamed")
    assert store.get("local", "shell-demo") is None, "no ghost profile under the old name"
    rec = store.get("local", "shell-renamed")
    assert rec["shared"] == {"bob": "use"} and rec["favorite"] and rec["name"] == "shell-renamed"


def test_removing_an_account_forgets_its_shares(cfg):
    _profile()
    store.set_shared("local", "shell-demo", "bob", "use")
    shares.set_tag("alice", "work", "bob", "view")
    shares.set_tag("bob", "own", "alice", "use")
    store.forget_user("bob")
    shares.forget_user("bob")
    assert store.get("local", "shell-demo")["shared"] == {}
    assert shares.load() == {}


def test_tag_shares_drop_empty_entries(cfg):
    assert shares.set_tag("alice", "work", "bob", "use") == {"bob": "use"}
    assert shares.of_owner("alice") == {"work": {"bob": "use"}}
    shares.set_tag("alice", "work", "bob", "")
    assert shares.load() == {}
    with pytest.raises(ValueError):
        shares.set_tag("alice", "work", "bob", "owner")


# -- the API ------------------------------------------------------------------

def _users(*names):
    for n in names:
        auth.add_user(n, "correct-horse-battery", admin=(n == "root-admin"))


def test_shared_rows_appear_with_their_access(cfg, monkeypatch):
    rows = [_live("shell-demo", tags=["work"]), _live("shell-other"), _live("shell-mine", "bob")]
    monkeypatch.setattr("serai.main.sessions.list_sessions",
                        lambda t: rows if t == "local" else [])
    monkeypatch.setattr("serai.main.sessions.run_send", lambda argv: True)
    _as(monkeypatch, ALICE)
    TestClient(app).get("/api/sessions")             # first poll saves the profiles
    store.set_shared("local", "shell-demo", "bob", "view")
    store.set_favorite("local", "shell-demo", True)

    _as(monkeypatch, BOB)
    got = {r["name"]: r for r in TestClient(app).get("/api/sessions").json()}
    assert set(got) == {"shell-demo", "shell-mine"}, "shell-other isn't shared"
    assert got["shell-demo"]["access"] == "view" and got["shell-mine"]["access"] == "owner"
    assert "shared" not in got["shell-demo"], "who else it's shared with is the owner's business"
    assert got["shell-demo"]["favorite"] is False, "the star is the owner's"

    _as(monkeypatch, ALICE)
    mine = {r["name"]: r for r in TestClient(app).get("/api/sessions").json()}
    assert mine["shell-demo"]["shared"] == {"bob": "view"}
    assert mine["shell-demo"]["favorite"] is True

    # a tag share follows the tag
    shares.set_tag("alice", "work", "bob", "use")
    _as(monkeypatch, BOB)
    got = {r["name"]: r for r in TestClient(app).get("/api/sessions").json()}
    assert got["shell-demo"]["access"] == "use"
    assert "sharing" not in got["shell-demo"]

    # the owner's row lists everyone it reaches, and how
    _as(monkeypatch, ALICE)
    mine = {r["name"]: r for r in TestClient(app).get("/api/sessions").json()}
    assert mine["shell-demo"]["sharing"] == [{"user": "bob", "level": "view", "via": ""},
                                             {"user": "bob", "level": "use", "via": "work"}]
    assert mine["shell-other"]["sharing"] == []


def test_only_the_owner_or_an_admin_can_share(cfg, monkeypatch):
    _users("alice", "bob", "carol", "root-admin")
    _profile()
    monkeypatch.setattr("serai.main.sessions.session_exists", lambda h, n: True)
    monkeypatch.setattr("serai.main.sessions.get_owner", lambda h, n: "alice")
    c = TestClient(app)
    body = {"host": "local", "name": "shell-demo", "user": "carol", "level": "use"}

    _as(monkeypatch, BOB)
    assert c.post("/api/share", json=body).status_code == 403, "not bob's to share"
    store.set_shared("local", "shell-demo", "bob", "use")
    assert c.post("/api/share", json=body).status_code == 403, "a share can't be passed on"

    _as(monkeypatch, ALICE)
    r = c.post("/api/share", json=body)
    assert r.status_code == 200 and r.json()["shared"] == {"bob": "use", "carol": "use"}
    assert c.post("/api/share", json={**body, "user": "nobody"}).status_code == 400
    assert c.post("/api/share", json={**body, "level": "admin"}).status_code == 400
    assert c.post("/api/share", json={**body, "user": "alice"}).status_code == 400
    r = c.post("/api/share", json={**body, "level": ""})
    assert r.json()["shared"] == {"bob": "use"}

    _as(monkeypatch, ROOT)
    r = c.post("/api/share", json={**body, "user": "carol", "level": "view"})
    assert r.status_code == 200 and r.json()["shared"]["carol"] == "view"


def test_a_share_never_lets_the_other_user_change_the_session(cfg, monkeypatch):
    _profile()
    store.set_shared("local", "shell-demo", "bob", "use")
    monkeypatch.setattr("serai.main.sessions.session_exists", lambda h, n: True)
    monkeypatch.setattr("serai.main.sessions.get_owner", lambda h, n: "alice")
    monkeypatch.setattr("serai.main.sessions.run_send", lambda argv: True)
    _as(monkeypatch, BOB)
    c = TestClient(app)
    body = {"host": "local", "name": "shell-demo"}
    for path, extra in [("/api/kill", {}), ("/api/sessions/restart", {}),
                        ("/api/sessions/relaunch", {}), ("/api/args", {"args": "--x"}),
                        ("/api/tags", {"tags": ["x"]}), ("/api/dir", {"path": "/tmp"}),
                        ("/api/favorite", {"favorite": True}), ("/api/launch", {"launch": "new"}),
                        ("/api/profiles/forget", {}),
                        ("/api/rename", {"kind": "shell", "label": "mine-now"})]:
        assert c.post(path, json={**body, **extra}).status_code == 403, path


def test_share_tag_and_listing(cfg, monkeypatch):
    _users("alice", "bob", "carol")
    _profile(tags=["work"])
    store.set_shared("local", "shell-demo", "carol", "view")
    _as(monkeypatch, ALICE)
    c = TestClient(app)
    r = c.post("/api/share-tag", json={"tag": " work ", "user": "bob", "level": "use"})
    assert r.status_code == 200 and r.json() == {"ok": True, "tag": "work", "users": {"bob": "use"}}
    assert c.post("/api/share-tag", json={"tag": "work", "user": "alice", "level": "use"}).status_code == 400
    assert c.post("/api/share-tag", json={"tag": "", "user": "bob", "level": "use"}).status_code == 400
    assert c.post("/api/share-tag", json={"tag": "work", "user": "nobody", "level": "use"}).status_code == 400

    listing = c.get("/api/shares").json()
    assert listing["tags"] == [{"tag": "work", "user": "bob", "level": "use"}]
    assert [(s["name"], s["user"], s["level"]) for s in listing["sessions"]] == \
        [("shell-demo", "carol", "view")]
    assert c.get("/api/usernames").json() == {"users": ["bob", "carol"]}

    _as(monkeypatch, BOB)
    assert c.get("/api/shares").json() == {"sessions": [], "tags": []}, "only what I shared"


def test_sharing_needs_logins(cfg, monkeypatch):
    # SERAI_AUTH=off: everyone is an anonymous admin, so there is no one to share with
    monkeypatch.setenv("SERAI_AUTH", "off")
    c = TestClient(app)
    assert c.post("/api/share-tag", json={"tag": "w", "user": "bob", "level": "use"}).status_code == 400
    assert c.get("/api/usernames").status_code == 400


def test_removing_a_user_through_the_api_forgets_their_shares(cfg, monkeypatch):
    _users("alice", "bob", "root-admin")
    _profile()
    store.set_shared("local", "shell-demo", "bob", "use")
    shares.set_tag("alice", "work", "bob", "view")
    _as(monkeypatch, ROOT)
    assert TestClient(app).delete("/api/users/bob").status_code == 200
    assert store.get("local", "shell-demo")["shared"] == {}
    assert shares.load() == {}
