"""Item 29 in a real browser: sharing a session and a tag, as the owner and as
the person it is shared with.

Its own throwaway tmux + serai (auth ON) + Chromium, the test_account pattern.
Two invented non-admin users: dana owns the sessions; kai has storefront shared
to use and dana's tag `web` shared to view. Never touches the user's tmux
server, config or user store.
"""

from __future__ import annotations

import asyncio
import json
import urllib.request

import pytest

from .cdp import CDP
from .test_account import Stack, pytestmark  # noqa: F401  (the same skips)
from serai import auth

PW = "sharing-long-pw"


@pytest.fixture
def stack(tmp_path, monkeypatch):
    s = Stack(str(tmp_path))
    monkeypatch.setenv("SERAI_CONFIG_DIR", s.cfg)
    auth.add_user("dana", PW)
    auth.add_user("kai", PW)
    for name, owner, tag in (("cc-storefront", "dana", "web"), ("shell-build-logs", "dana", "web"),
                             ("shell-scratch", "dana", ""), ("shell-kai-sandbox", "kai", "")):
        s.tmux("new-session", "-d", "-s", name, "-x", "110", "-y", "32")
        s.tmux("set-option", "-t", f"={name}:", "@serai_owner", owner)
        if tag:
            s.tmux("set-option", "-t", f"={name}:", "@serai_tags", tag)
    try:
        s.start(str(tmp_path))
        yield s
    finally:
        print(s.log_tails())
        s.stop()


async def page(stack, user, phone=False) -> CDP:
    c = await CDP.connect(stack.dbg)
    for d in ("Page", "Runtime", "Network"):
        await c.send(f"{d}.enable")
    if phone:
        await c.send("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=2, mobile=True)
    else:
        await c.send("Emulation.setDeviceMetricsOverride", width=1300, height=820, deviceScaleFactor=1, mobile=False)
    await c.send("Network.clearBrowserCookies")
    await c.send("Page.navigate", url=f"http://127.0.0.1:{stack.port}/api/auth/status")
    await asyncio.sleep(0.5)
    await c.eval(f"fetch('/api/login',{{method:'POST',headers:{{'Content-Type':'application/json'}},"
                 f"body:JSON.stringify({{username:'{user}',password:'{PW}'}})}}).then(r=>r.status)")
    await c.send("Page.navigate", url=f"http://127.0.0.1:{stack.port}/")
    return c


async def api(c, path, body=None):
    opts = "" if body is None else (f",{{method:'POST',headers:{{'Content-Type':'application/json'}},"
                                    f"body:JSON.stringify({json.dumps(body)})}}")
    return json.loads(await c.eval(f"fetch('{path}'{opts}).then(r=>r.text())"))


ROW = "[...document.querySelectorAll('.rail .row')].find(r => r.querySelector('.name').textContent === '{}')"
MENU = "[...document.querySelectorAll('.menu .item, .menu .hint')].map(i => i.textContent)"


async def share_as_dana(stack):
    c = await page(stack, "dana")
    await c.wait("document.querySelectorAll('.rail .row').length >= 3", 20)
    assert (await api(c, "/api/share", {"host": "local", "name": "cc-storefront", "user": "kai", "level": "use"}))["ok"]
    assert (await api(c, "/api/share-tag", {"tag": "web", "user": "kai", "level": "view"}))["ok"]
    await c.close()


def test_shared_with_you_view_only(stack):
    async def run():
        await share_as_dana(stack)
        c = await page(stack, "kai")
        await c.wait("document.querySelectorAll('.rail .row').length === 3", 20)
        groups = await c.eval("[...document.querySelectorAll('.rail .gname')].map(g => g.textContent)")
        assert groups == ["shared · dana", "untagged"], groups
        assert await c.eval(f"(() => {{ const ch = {ROW.format('build-logs')}.querySelector('.chip.share');"
                            " return !ch.hidden && ch.textContent === 'view'; })()")
        assert await c.eval(f"{ROW.format('storefront')}.querySelector('.chip.share').hidden"), \
            "use: no chip, the group says whose it is"

        # dana's tag is not kai's workspace
        await c.eval("document.querySelector('.topbar .tagpick').click()")
        await asyncio.sleep(0.3)
        items = await c.eval(MENU)
        assert not any("web" in i or "Share a tag" in i for i in items), items
        await c.key("Escape", "Escape", vk=27)

        # the cut-down menu
        await c.eval(f"{ROW.format('build-logs')}.querySelector('.more').click()")
        await asyncio.sleep(0.3)
        items = await c.eval(MENU)
        assert items[0] == "shared by dana · view only"
        assert [i for i in items[1:]] and all("Open in second pane" in i for i in items[1:]), items
        await c.key("Escape", "Escape", vk=27)

        # open it: view-only line, and nothing typed reaches tmux or resizes it
        await c.eval(f"{ROW.format('build-logs')}.click()")
        await c.wait("(() => { const n = document.querySelector('.pane .viewonly');"
                     " return n && !n.hidden && n.textContent.includes('view only'); })()", 15)
        assert "shared by dana" in await c.eval("document.querySelector('.pane .pane-head .sub').textContent")
        await c.eval("document.querySelector('.pane .xterm-helper-textarea').focus()")
        await c.send("Input.insertText", text="echo typed-by-kai")
        await c.key("Enter", "Enter", text="\r", vk=13)
        await asyncio.sleep(1.0)
        assert "typed-by-kai" not in stack.tmux("capture-pane", "-p", "-t", "=shell-build-logs:").stdout
        size = stack.tmux("display", "-p", "-t", "=shell-build-logs:", "#{window_width}x#{window_height}")
        assert size.stdout.strip() == "110x32", "a viewer must not reflow dana's pane"

        # the board marks whose it is
        await c.eval("document.querySelector('.topbar .btn.icon[title=\"Board overview\"]').click()")
        await c.wait("document.querySelectorAll('.board .card').length === 3", 10)
        card = "[...document.querySelectorAll('.board .card')].find(x => x.querySelector('.name').textContent === 'build-logs')"
        assert await c.eval(f"(() => {{ const k = {card}; return !k.querySelector('.chip.share.by').hidden"
                            " && k.querySelector('.chip.share.by').textContent === 'dana'"
                            " && !k.querySelector('.chip.share.view').hidden; })()")
        await c.close()

        # a phone gets no key bar on a view-only session
        c = await page(stack, "kai", phone=True)
        await c.wait("document.querySelectorAll('.plist .pcard').length === 3", 20)
        await c.eval("[...document.querySelectorAll('.plist .pcard')].find(x => x.querySelector('.name').textContent === 'build-logs').click()")
        await c.wait("document.querySelector('.keybar').hidden === true", 10)
        await c.close()
    asyncio.run(run())


def test_owner_shares_from_the_edit_form_the_tag_picker_and_account(stack):
    async def run():
        await share_as_dana(stack)
        c = await page(stack, "dana")
        await c.wait("document.querySelectorAll('.rail .row').length === 3", 20)
        await c.wait(f"!{ROW.format('storefront')}.querySelector('.chip.share').hidden", 10)
        assert "kai (use)" in await c.eval(f"{ROW.format('storefront')}.querySelector('.chip.share').title")

        # Edit session → Shared with: kai from use to view, then Save
        await c.eval(f"{ROW.format('storefront')}.querySelector('.more').click()")
        await asyncio.sleep(0.3)
        await c.eval("[...document.querySelectorAll('.menu .item')].find(i => i.textContent.includes('Edit session')).click()")
        field = "[...document.querySelectorAll('.dialog .field')].find(f => f.querySelector('label').textContent === 'Shared with')"
        await c.wait(f"{field} && {field}.querySelectorAll('.sharerow').length === 1", 10)
        assert "through the tag web" in await c.eval(f"{field}.querySelector('.help').textContent")
        await c.eval(f"[...{field}.querySelectorAll('.sharerow .seg button')].find(b => b.textContent === 'view').click()")
        await c.eval("[...document.querySelectorAll('.dialog-foot button')].find(b => b.textContent === 'Save').click()")
        await c.wait("!document.querySelector('.dialog')", 10)
        rows = {r["name"]: r for r in await api(c, "/api/sessions")}
        assert rows["cc-storefront"]["shared"] == {"kai": "view"}

        # Share a tag…: stop sharing web with kai
        await c.eval("document.querySelector('.topbar .tagpick').click()")
        await asyncio.sleep(0.3)
        await c.eval("[...document.querySelectorAll('.menu .item')].find(i => i.textContent.includes('Share a tag')).click()")
        await c.wait("!!document.querySelector('.dialog .sharerow')", 10)
        assert await c.eval("document.querySelector('.dialog .seg button.on').textContent") == "web"
        await c.eval("document.querySelector('.dialog .sharerow .x').click()")
        await c.eval("[...document.querySelectorAll('.dialog-foot button')].find(b => b.textContent === 'Save').click()")
        await c.wait("!document.querySelector('.dialog')", 10)
        assert (await api(c, "/api/shares"))["tags"] == []

        # Account → Sharing lists what's left, and Stop ends it
        await c.eval("document.querySelector('.topbar button.avatar').click()")
        await asyncio.sleep(0.3)
        await c.eval("[...document.querySelectorAll('.menu .item')].find(i => i.textContent.includes('Account')).click()")
        await c.wait("[...document.querySelectorAll('.dialog .tab')].some(t => t.textContent === 'Sharing')", 10)
        await c.eval("[...document.querySelectorAll('.dialog .tab')].find(t => t.textContent === 'Sharing').click()")
        await c.wait("document.querySelectorAll('.dialog .table tbody tr').length === 1", 10)
        await c.eval("[...document.querySelectorAll('.dialog .table button')].find(b => b.textContent === 'Stop').click()")
        await c.wait("document.querySelectorAll('.dialog .table').length === 0", 10)
        assert (await api(c, "/api/shares")) == {"sessions": [], "tags": []}
        await c.close()
    asyncio.run(run())


def post_as(stack, user, path, body):
    """The owner acting from another browser, while kai's page stays open."""
    base = f"http://127.0.0.1:{stack.port}"
    def req(p, b, cookie=""):
        return urllib.request.urlopen(urllib.request.Request(
            base + p, json.dumps(b).encode(), {"Content-Type": "application/json", "Cookie": cookie}), timeout=10)
    cookie = req("/api/login", {"username": user, "password": PW}).headers["Set-Cookie"].split(";")[0]
    return json.loads(req(path, body, cookie).read())


SCREEN = "document.querySelector('.pane .xterm-rows').textContent"


def test_a_change_reaches_a_terminal_that_is_already_open(stack):
    async def run():
        def share(level):
            assert post_as(stack, "dana", "/api/share",
                           {"host": "local", "name": "cc-storefront", "user": "kai", "level": level})["ok"]

        async def type_line(text):
            await c.eval("document.querySelector('.pane .xterm-helper-textarea').focus()")
            await c.send("Input.insertText", text=text)
            await c.key("Enter", "Enter", text="\r", vk=13)
            await asyncio.sleep(0.6)
            return stack.tmux("capture-pane", "-p", "-t", "=cc-storefront:").stdout

        await share_as_dana(stack)
        assert post_as(stack, "dana", "/api/share-tag", {"tag": "web", "user": "kai", "level": ""})["ok"]
        c = await page(stack, "kai")
        await c.wait(f"!!{ROW.format('storefront')}", 20)
        await c.eval(f"{ROW.format('storefront')}.click()")
        await c.wait("!!document.querySelector('.pane .xterm-rows')", 10)
        await asyncio.sleep(1.0)
        assert "kai-can-type" in await type_line("echo kai-can-type")

        # use -> view: the pane turns read-only by itself, without a "disconnected" notice
        share("view")
        await c.wait("!document.querySelector('.pane .viewonly').hidden", 5)
        assert "kai-now-watches" not in await type_line("echo kai-now-watches")
        assert "disconnected" not in await c.eval(SCREEN)

        # view -> use: it takes typing again, and the view-only line goes
        share("use")
        await c.wait("document.querySelector('.pane .viewonly').hidden", 5)
        await asyncio.sleep(0.5)
        assert "kai-is-back" in await type_line("echo kai-is-back")

        # Stop: cut off, told why, out of the rail, and it doesn't try to come back
        share("")
        await c.wait(f"{SCREEN}.includes('no longer shared with you')", 3)
        await c.wait(f"!{ROW.format('storefront')}", 5)
        assert "kai-was-stopped" not in await type_line("echo kai-was-stopped")
        await asyncio.sleep(1.5)
        assert "reattaching" not in await c.eval(SCREEN)
        assert await c.eval("document.querySelector('.pane .viewonly').hidden")
        await c.close()
    asyncio.run(run())
