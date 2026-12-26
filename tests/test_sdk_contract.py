import asyncio
import copy
import inspect

import pytest
from surfsky import AsyncSurfsky, Browser, Page, Session
from surfsky.browser.actions import Keyboard
from surfsky.browser.cdp import CDPClient
from surfsky.resources.profiles import AsyncProfiles

from surfsky_mcp import sessions
from surfsky_mcp.actionability import CHECK_TARGET, CLICK_MISSED
from surfsky_mcp.popups import FIND_BANNER
from surfsky_mcp.tools import DIGEST
from tests.conftest import (
    HTML,
    WALK,
    FakeBrowser,
    FakeCDP,
    FakeClient,
    FakeKeyboard,
    FakePage,
    FakeProfiles,
    text_of,
)

pytestmark = pytest.mark.anyio

SESSION = Session(internal_uuid="S1", ws_url="wss://api.test/proxy/S1")

RECORDER_TEST_ONLY = {"calls", "called"}
PAGE_TEST_ONLY = RECORDER_TEST_ONLY | {
    "banners",
    "targets",
    "walk",
    "evaluate_result",
    "counts",
    "after_click_url",
    "captcha",
    "solve_seconds",
    "commit_delay",
    "commit",
    "fill_gate",
    "field",
    "focus_steals",
    "focus_misses",
    "ignores_inserted",
    "typed",
    "challenge",
    "check_error",
}
BROWSER_TEST_ONLY = PAGE_TEST_ONLY | {
    "kwargs",
    "connect_error",
    "connect_gate",
    "stopped",
}
CLIENT_TEST_ONLY = {
    "closed",
    "opened_browsers",
    "scrapes",
    "challenge",
    "proxy",
    "status",
    "content_type",
}
PROFILES_TEST_ONLY = {"active", "started", "stopped", "fail_stop", "stop_gate"}


def kind(obj, name):
    member = inspect.getattr_static(obj, name)
    if inspect.iscoroutinefunction(member):
        return "a coroutine function"
    return "a plain function" if inspect.isfunction(member) else "data"


def mismatches(fake, real, test_only):
    """The fake's members that the SDK object lacks or holds as another kind."""
    where, found = f"{type(fake).__name__}.", []
    for name in (name for name in dir(fake) if not name.startswith("_")):
        try:
            theirs = kind(real, name)
        except AttributeError:
            if name not in test_only:
                found.append(f"{where}{name} is not on {type(real).__name__}")
            continue
        if (ours := kind(fake, name)) != theirs:
            found.append(f"{where}{name} is {ours}, {theirs} in the SDK")
    return found


def test_fakes_hold_only_what_the_sdk_classes_hold():
    browser = Browser(SESSION)
    client = AsyncSurfsky("token", base_url="https://api.test")
    page = FakePage()
    pairs = [
        (page, Page(browser, "T1", "sess-T1"), PAGE_TEST_ONLY),
        (FakeBrowser(SESSION), browser, BROWSER_TEST_ONLY),
        (FakeKeyboard(page), Keyboard(browser.send), RECORDER_TEST_ONLY),
        (FakeCDP(), CDPClient(SESSION.ws_url), {"handlers", "emit"}),
        (FakeClient(), client, CLIENT_TEST_ONLY),
        (FakeProfiles(), AsyncProfiles(client), PROFILES_TEST_ONLY),
    ]
    assert [found for pair in pairs for found in mismatches(*pair)] == []


def test_a_fake_member_of_another_kind_is_reported():
    page = FakePage()
    page.status = 200  # an attribute in the SDK before 0.0.27, a coroutine since
    real = Page(Browser(SESSION), "T1", "sess-T1")
    assert mismatches(page, real, PAGE_TEST_ONLY) == [
        "FakePage.status is data, a coroutine function in the SDK"
    ]


def test_recorder_answers_only_for_its_sdk_class():
    browser = FakeBrowser(SESSION)
    assert inspect.iscoroutinefunction(browser.wait_for_page)
    refused = [
        (FakePage(), "wait_for_page"),  # Browser's
        (browser, "press"),  # Keyboard's
        (browser.keyboard, "click"),
        (browser.mouse, "press"),
        (browser, "retire"),  # a plain function there, not a coroutine
    ]
    for recorder, name in refused:
        with pytest.raises(AttributeError):
            getattr(recorder, name)


class ScriptedCDP:
    """Chrome as far as the tools talk to it: tabs that hold a URL and one document."""

    def __init__(self):
        self.connected = True
        self.commands = []
        self.handlers = {}
        self.tabs = {"T1": "about:blank"}

    def on(self, event, handler):
        self.handlers[event] = handler

    async def start(self):
        return None

    async def stop(self):
        self.connected = False

    async def post(self, method, params=None, session_id=None):
        reply = asyncio.get_running_loop().create_future()
        reply.set_result(await self.send(method, params, session_id))
        return 0, reply

    def load(self, target_id, url):
        self.tabs[target_id] = url
        for name in ("init", "commit", "DOMContentLoaded", "load"):
            event = {"frameId": target_id, "loaderId": url, "name": name}
            self.handlers["Page.lifecycleEvent"](event, f"sess-{target_id}")

    async def send(self, method, params=None, session_id=None):
        self.commands.append((method, params, session_id))
        target_id = (session_id or "").removeprefix("sess-")
        match method:
            case "Target.setAutoAttach":
                for target_id, url in self.tabs.items():
                    info = {"type": "page", "targetId": target_id, "url": url}
                    attached = {"sessionId": f"sess-{target_id}", "targetInfo": info}
                    self.handlers["Target.attachedToTarget"](attached, None)
            case "Target.getTargetInfo":
                url = self.tabs[params["targetId"]]
                return {"targetInfo": {"url": url, "title": f"Title of {url}"}}
            case "Page.navigate":
                self.load(target_id, params["url"])
                return {"loaderId": params["url"]}
            case "Human.click":  # on the link the walk lists
                started = {"frameId": target_id}
                self.handlers["Page.frameStartedLoading"](started, session_id)
                self.load(target_id, WALK["items"][0]["href"])
                self.handlers["Page.frameStoppedLoading"](started, session_id)
            case "DOM.getDocument":
                return {"root": {"nodeId": 1}}
            case "DOM.querySelectorAll":
                return {"nodeIds": [2]}
            case "DOM.getOuterHTML":
                return {"outerHTML": HTML}
            case "Captcha.solve":
                return {"challenge": "none", "status": "not_detected"}
            case "Page.createIsolatedWorld":
                return {"executionContextId": 1}
            case "Runtime.evaluate" if FIND_BANNER in params["expression"]:
                return {"result": {"value": None}}
            case "Runtime.evaluate" if CHECK_TARGET in params["expression"]:
                return {"result": {"value": {"state": "ready"}}}
            case "Runtime.evaluate" if CLICK_MISSED in params["expression"]:
                return {"result": {}}
            case "Runtime.evaluate" if DIGEST in params["expression"]:
                return {"result": {"value": [0, 0]}}
            case "Runtime.evaluate":
                status = "responseStatus" in params["expression"]
                return {"result": {"value": 200 if status else copy.deepcopy(WALK)}}
        return {}


@pytest.fixture
def cdp(fakes, monkeypatch):
    """The SDK's own Browser back in place of FakeBrowser, on a scripted socket."""
    scripted = ScriptedCDP()
    monkeypatch.setattr(sessions, "Browser", Browser)
    monkeypatch.setattr("surfsky.browser.browser.CDPClient", lambda *_, **__: scripted)
    return scripted


async def test_navigate_returns_the_page_the_sdk_browser_loaded(client, cdp):
    result = await client.call_tool("surfsky_navigate", {"url": "e.test"})
    assert ("Page.navigate", {"url": "https://e.test"}, "sess-T1") in cdp.commands
    head, fenced = text_of(result).split("<untrusted-page-content", 1)
    assert "session_id: S1\nurl: https://e.test\n" in head
    assert "status: 200" in head and "navigated: true" in head
    assert "title: Title of https://e.test\n" in fenced and '[@1] link "x"' in fenced


async def test_act_clicks_a_ref_through_the_sdk_browser(client, cdp):
    await client.call_tool("surfsky_navigate", {"url": "https://e.test/"})
    result = await client.call_tool("surfsky_act", {"action": "click", "target": "@1"})
    clicks = [sent for method, sent, _ in cdp.commands if method == "Human.click"]
    assert [sent["selector"] for sent in clicks] == ["a.first"]
    text = text_of(result)
    assert "url: https://e.test/x\n" in text and "navigated: true" in text
    assert "changed: true" in text and '[@1] link "x"' in text


async def test_read_converts_the_document_of_the_sdk_browser(client, cdp):
    result = await client.call_tool("surfsky_read", {})
    assert ("DOM.getOuterHTML", {"nodeId": 1}, "sess-T1") in cdp.commands
    fenced = text_of(result).split("<untrusted-page-content", 1)[1]
    assert "title: Title of about:blank\n\n# Hi\n\nText [x](/x)" in fenced


async def test_tab_lists_the_pages_of_the_sdk_browser(client, cdp):
    cdp.tabs["T2"] = "https://e.test/two"
    result = await client.call_tool("surfsky_tab", {"action": "list"})
    head, fenced = text_of(result).split("<untrusted-page-content", 1)
    assert "session_id: S1\ncount: 2" in head
    assert "index: 0\nid: T1\nactive: true\nurl: about:blank\n" in fenced
    assert "index: 1\nid: T2\nactive: false\nurl: https://e.test/two\n" in fenced
