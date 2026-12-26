import asyncio
import inspect
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from surfsky import (
    Browser,
    CDPError,
    Inspector,
    NotFoundError,
    Page,
    ServerError,
    Session,
)
from surfsky.browser.actions import Keyboard, Mouse
from surfsky.types import ChallengeResult, ScrapeResult

from surfsky_mcp import tools
from surfsky_mcp.actionability import CHECK_TARGET, CLICK_MISSED, COUNT_MATCHES
from surfsky_mcp.popups import FIND_BANNER, FIND_POPUP

HTML = '<html><body><h1>Hi</h1><p>Text <a href="/x">x</a></p></body></html>'
WALK = {
    "items": [
        {
            "ref": 1,
            "role": "link",
            "name": "x",
            "selector": "a.first",
            "href": "https://e.test/x",
        }
    ],
    "total": 1,
    "unreachable": [],
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Recorder:
    """Records a call to any coroutine method of its SDK class."""

    def __init__(self, sdk_class):
        self.calls = []
        self._sdk_class = sdk_class

    def __getattr__(self, name):
        if name.startswith("_") or not inspect.iscoroutinefunction(
            getattr(self._sdk_class, name, None)
        ):
            raise AttributeError(name)

        async def method(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return None

        return method

    def called(self, name):
        return [call for call in self.calls if call[0] == name]


class FakeCDP:
    def __init__(self):
        self.handlers = {}

    def on(self, event, handler):
        self.handlers[event] = handler

    def emit(self, event, params):
        if handler := self.handlers.get(event):
            handler(params, None)


class FakeKeyboard(Recorder):
    def __init__(self, page):
        super().__init__(Keyboard)
        self._page = page

    async def type(self, text):
        self.calls.append(("type", (text,), {}))
        self._page.typed(text)


class FakePage(Recorder):
    def __init__(self, target_id="T1", url="about:blank", title="", sdk_class=Page):
        super().__init__(sdk_class)
        self.target_id = target_id
        self.closed = False
        self._url = url
        self._title = title
        self.walk = dict(WALK)
        self.evaluate_result = "ok"
        self.counts = {}
        self.after_click_url = None
        self.captcha = None
        self.solve_seconds = 0
        self.commit_delay = None
        self.cdp = FakeCDP()
        self.keyboard = FakeKeyboard(self)
        self.mouse = Recorder(Mouse)
        self.fill_gate = None
        self.field = {"editable": True, "value": "", "focused": True}
        self.focus_steals = 0
        self.focus_misses = 0
        self.ignores_inserted = False
        self.challenge = ChallengeResult(status="none")
        self.check_error = None
        self.banners = []
        self.targets = []

    async def status(self):
        return 200

    async def url(self):
        return self._url

    async def title(self):
        return self._title

    async def content(self):
        return HTML

    async def goto(self, url, **kwargs):
        self.calls.append(("goto", (url,), kwargs))
        self._url = url
        self._title = "Page " + url

    async def reload(self, **kwargs):
        self.calls.append(("reload", (), kwargs))

    async def wait_for_load_state(self, state="load", *, timeout=30.0):
        self.calls.append(("wait_for_load_state", (state,), {"timeout": timeout}))

    async def click(self, selector, **kwargs):
        self.calls.append(("click", (selector,), kwargs))
        if self.after_click_url and self.commit_delay is None:
            self._url = self.after_click_url
        elif self.after_click_url:
            self.cdp.emit("Page.frameStartedLoading", {"frameId": self.target_id})
            asyncio.get_running_loop().call_later(self.commit_delay, self.commit)

    def commit(self):
        self._url = self.after_click_url
        frame = {"id": self.target_id, "url": self._url}
        self.cdp.emit("Page.frameNavigated", {"frame": frame})
        self.cdp.emit("Page.frameStoppedLoading", {"frameId": self.target_id})

    def typed(self, text, replace=False):
        if self.field is None or self.field["value"] is None:
            return
        if self.focus_steals:
            self.focus_steals -= 1
            self.field["focused"] = False
            return
        self.field["focused"] = True
        self.field["value"] = text if replace else self.field["value"] + text

    async def fill(self, selector, text):
        if self.fill_gate is not None:
            await self.fill_gate.wait()
        self.calls.append(("fill", (selector, text), {}))
        if self.focus_misses:
            self.focus_misses -= 1
            raise ValueError(f"{selector!r} did not take focus")
        self.typed(text, replace=True)

    async def type(self, selector, text):
        self.calls.append(("type", (selector, text), {}))
        if self.focus_misses:
            self.focus_misses -= 1
            raise ValueError(f"{selector!r} did not take focus")
        self.typed(text)

    async def evaluate(self, expression, *args, **kwargs):
        if expression == tools.DIGEST:
            return [0, 0]
        self.calls.append(("evaluate", (expression, *args), kwargs))
        if expression.startswith("(limit, interactive, find)"):
            return self.walk
        if expression == CHECK_TARGET:
            return self.targets.pop(0) if self.targets else {"state": "ready"}
        if expression in (FIND_POPUP, CLICK_MISSED):
            return None
        if expression == COUNT_MATCHES:
            return 1
        if expression == FIND_BANNER:
            found = self.banners.pop(0) if self.banners else None
            if isinstance(found, Exception):
                raise found
            return found
        if expression == tools.READ_FIELD:
            if self.check_error and not args[0]:
                raise self.check_error
            return self.field and dict(self.field)
        return self.evaluate_result

    async def screenshot(self, **kwargs):
        self.calls.append(("screenshot", (), kwargs))
        return b"\x89PNG-fake"

    async def inner_text(self, selector):
        return f"text of {selector}" if await self.count(selector) else None

    async def outer_html(self, selector):
        return f"<div>{selector}</div>" if await self.count(selector) else None

    async def count(self, selector):
        return self.counts.get(selector, 1)

    async def go_back(self, **kwargs):
        self._url = "https://e.test/prev"
        return self._url

    async def go_forward(self, **kwargs):
        return None

    async def select_option(self, selector, value=None, *, label=None):
        self.calls.append(("select_option", (selector, value), {"label": label}))
        return value or label

    async def send(self, method, params=None):
        self.calls.append(("send", (method, params), {}))
        if method == "Input.insertText" and not self.ignores_inserted:
            self.typed(params["text"])
        if method == "Page.getLayoutMetrics":
            return {"cssVisualViewport": {"clientHeight": 1000}}
        if method == "Captcha.solve":
            if params["type"] != self.captcha:
                raise CDPError("Captcha.solve: No captcha detected on the page")
            await asyncio.sleep(self.solve_seconds)
            return {"status": "success", "type": self.captcha}
        if method == "Target.getTargetInfo":
            return {"targetInfo": {"url": await self.url(), "title": await self.title()}}
        return {}

    async def pass_challenge(self, *, timeout=None, solve=True):
        self.calls.append(("pass_challenge", (), {"timeout": timeout, "solve": solve}))
        if isinstance(self.challenge, Exception):
            raise self.challenge
        return self.challenge

    async def close(self):
        self.closed = True


class FakeBrowser(FakePage):
    def __init__(self, session, **kwargs):
        super().__init__(target_id="T1", sdk_class=Browser)
        self.session = session
        self.kwargs = kwargs
        self.pages = [self]
        self.connected = False
        self.on_dialog = None
        self.connect_error = None
        self.connect_gate = None
        self.stopped = False

    async def connect(self):
        if self.connect_gate is not None:
            await self.connect_gate.wait()
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True

    async def close(self):
        self.connected = False

    async def new_page(self):
        page = FakePage(target_id=f"T{len(self.pages) + 1}")
        page.cdp = self.cdp
        self.pages.append(page)
        return page


class FakeProfiles:
    def __init__(self):
        self.active = []
        self.started = []
        self.stopped = []
        self.fail_stop = None
        self.stop_gate = None

    def _session(self, uuid, profile_uuid=None):
        self.active.append(
            SimpleNamespace(
                internal_uuid=uuid,
                profile_uuid=profile_uuid,
                one_time=profile_uuid is None,
                started_at="2026-09-09T10:00:00Z",
                active_seconds=5,
            )
        )
        return Session(
            internal_uuid=uuid,
            ws_url=f"wss://api.test/proxy/{uuid}",
            inspector=Inspector.model_validate(
                {
                    "list": f"https://api.test/{uuid}/inspector",
                    "pages": [
                        {
                            "devtools_url": f"https://api.test/proxy/{uuid}/devtools/inspector.html?wss=x"
                        }
                    ],
                    "screencast": f"wss://api.test/sc/{uuid}?t=x",
                }
            ),
        )

    async def start_one_time(self, **options):
        self.started.append(options)
        return self._session(f"S{len(self.started)}")

    async def start(self, uuid, **options):
        self.started.append({"profile_uuid": uuid, **options})
        return self._session(f"S{len(self.started)}", profile_uuid=uuid)

    async def list_active(self):
        return list(self.active)

    async def stop(self, uuid):
        if self.stop_gate is not None:
            await self.stop_gate.wait()
        if self.fail_stop is not None:
            raise self.fail_stop
        if not any(item.internal_uuid == uuid for item in self.active):
            raise NotFoundError("no such session", status_code=404)
        self.active = [item for item in self.active if item.internal_uuid != uuid]
        self.stopped.append(uuid)


class FakeClient:
    def __init__(self):
        self.profiles = FakeProfiles()
        self.base_url = "https://api.test"
        self.closed = False
        self.opened_browsers = []
        self.scrapes = []
        self.challenge = None
        self.proxy = None
        self.status = 200
        self.content_type = "text/html"

    def with_options(self, **_):
        return self

    async def aclose(self):
        self.closed = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.aclose()

    async def scrape(self, url, **kwargs):
        self.scrapes.append((url, kwargs))
        formats = kwargs.get("formats") or ()
        session = None
        if kwargs.get("keep_browser") and self.status < 400:
            self.profiles.started.append(kwargs)
            session = self.profiles._session(f"S{len(self.profiles.started)}")
        return ScrapeResult(
            url=url,
            final_url=url,
            status=self.status,
            title="Hi",
            content_type=self.content_type,
            session=session,
            markdown="# Hi\n\nText [x](/x)" if "markdown" in formats else None,
            links=["https://e.test/x"] if "links" in formats else None,
            screenshot="/9j/" if "screenshot" in formats else None,
            challenge=self.challenge,
            proxy=self.proxy,
        )

    @asynccontextmanager
    async def browser(self, **kwargs):
        browser = FakeBrowser(None, **kwargs)
        browser.connected = True
        self.opened_browsers.append(browser)
        yield browser
        browser.stopped = True


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SURFSKY_HOME", str(tmp_path))
    monkeypatch.setenv("SURFSKY_API_TOKEN", "test-token")
    monkeypatch.setenv("SURFSKY_API_BASE_URL", "https://api.test")
    return tmp_path


@pytest.fixture
def fakes(env, monkeypatch):
    from surfsky_mcp import sessions

    client = FakeClient()
    made = []

    def make_browser(session, **kwargs):
        browser = FakeBrowser(session, **kwargs)
        made.append(browser)
        return browser

    monkeypatch.setattr(sessions, "Browser", make_browser)
    return SimpleNamespace(client=client, browsers=made)


def server_error():
    return ServerError("boom", status_code=500)


@pytest.fixture
def no_settling(monkeypatch):
    """The pages of most tests react at once: a result need not wait for it."""
    monkeypatch.setattr(tools, "FIRST_CHANGE_WAIT", 0)
    monkeypatch.setattr(tools, "UNCHANGED_WAIT", 0)


@pytest.fixture
async def client(fakes, no_settling, monkeypatch):
    from mcp.client import Client

    from surfsky_mcp import server

    monkeypatch.setattr(server, "AsyncSurfsky", lambda: fakes.client)
    async with Client(server.mcp) as mcp_client:
        yield mcp_client


def text_of(result):
    return result.content[0].text


def header_of(result):
    """The `key: value` lines above the fence, for a result that is text only."""
    assert result.structured_content is None
    head = text_of(result).split("\n\n")[0]
    return dict(line.split(": ", 1) for line in head.splitlines())


def error_of(result):
    assert result.is_error, text_of(result)
    if result.structured_content:
        return result.structured_content["error"]
    code, message, hint = re.match(
        r"error \[(\w+)\][^:]*: (.*)(?:\nhint: (.*))?", text_of(result)
    ).groups()
    return {"code": code, "message": message, "hint": hint}
