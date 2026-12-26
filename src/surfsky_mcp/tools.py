import base64
import functools
import inspect
import json
import math
import random
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, suppress
from functools import partial
from typing import Annotated, Any, Literal, NamedTuple, cast

import anyio
import click
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field
from surfsky import BrowserTimeoutError, Page, SurfskyError
from surfsky.types import ScreenshotOptions
from surfsky_cli import html, snapshot
from surfsky_cli import session as cli
from surfsky_cli.commands.scrape import build, with_scheme
from surfsky_cli.commands.status import cloud_status
from surfsky_cli.config import Settings
from surfsky_cli.out import NotFound
from surfsky_cli.snapshot import wait_for_load, watch

from . import __version__, actionability, popups
from .output import (
    DEFAULT_MAX_CHARS,
    MAX_CHARS,
    UsageError,
    error_result,
    result,
    truncate,
)
from .sessions import (
    DEFAULT_IDLE_TIMEOUT,
    FREE_CAPTCHAS,
    BrowserSession,
    Hosted,
    SessionRegistry,
    auto_solve,
    join_notes,
)

ACTION_LIMIT = 80
EVALUATE_MAX_CHARS = 30_000
MAX_IMAGE_SIDE = 8_000  # the Claude API refuses a larger image
CAPTURE_TIMEOUT = 40.0
MAX_STEPS = 20
STEPS_TIMEOUT = 45.0
MAX_TYPED = 50
INSERT_WAIT = 1.0
ELEMENT_TIMEOUT = 10.0
MAX_ELEMENT_TIMEOUT = 30.0
NAV_TIMEOUT = 30.0
NAVIGATE_BUDGET = 50.0
POPUP_TIMEOUT = 10.0
REPLY_MARGIN = 8.0
MIN_CHALLENGE_TIMEOUT = 5.0
REFOCUS_WAIT = 0.5
READY_POLL = 0.2
UNCHANGED_WAIT = 0.3
FIRST_CHANGE_WAIT = 0.6
SETTLE_TIMEOUT = 1.2
SESSION_ID_PATTERN = "^[A-Za-z0-9_-]+$"

READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)
ACTING = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=True,
)
DESTRUCTIVE_IDEMPOTENT = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=True,
)


SessionId = Annotated[
    str | None,
    Field(description="Id surfsky_session_start returned: wait for it first."),
]
Target = Annotated[
    str | None,
    Field(
        description="CSS selector, @N from a snapshot of this page, or text=words (the visible "
        "element named so, else the first whose name contains them). No XPath."
    ),
]
ProfileUuid = Annotated[
    str | None,
    Field(
        description="Saved profile to load: its cookies and logins come with it and are saved back on a "
        "normal stop. Only a uuid the user gave you. Not with os, os_version or arch."
    ),
]
Proxy = Annotated[
    str | None,
    Field(
        description="Omit for the account default. 'residential' or 'mobile': billed by traffic; "
        "'datacenter': free, tests only; or your own proxy URL (user:pass@host:port), then without "
        "country, region and city."
    ),
]
Country = Annotated[
    str | None, Field(description="Proxy exit country code, for example US.")
]
Region = Annotated[
    str | None, Field(description="Proxy exit state or region, with country.")
]
City = Annotated[str | None, Field(description="Proxy exit city, with country.")]
OS = Annotated[
    Literal["win", "mac", "android"] | None,
    Field(description="Fingerprint operating system. Not with profile_uuid."),
]
OSVersion = Annotated[str | None, Field(description="Fingerprint OS version, with os.")]
Arch = Annotated[
    Literal["x86", "arm"] | None,
    Field(description="Fingerprint CPU architecture, with os."),
]
Blocked = Annotated[
    list[Literal["image", "font", "media", "stylesheet"]] | None,
    Field(
        description="Resource types not downloaded: faster and less proxy traffic, but screenshots and "
        "layout lose them."
    ),
]
WaitUntil = Annotated[
    Literal["domcontentloaded", "load", "networkidle", "commit"],
    Field(
        description="Load state that ends the navigation: 'load' (default); 'domcontentloaded' (faster on heavy "
        "pages; then surfsky_wait for what you need); 'commit' (first response); 'networkidle' (busy pages "
        "never reach it and time out)."
    ),
]
ScrapeWaitUntil = Annotated[
    Literal["domcontentloaded", "load", "networkidle", "commit"] | None,
    Field(
        description="Load state to wait for. Omit it: the Scraping API then waits for the page to "
        "settle, where 'load' can time out on a page that keeps asking for a blocked image."
    ),
]
NavTimeout = Annotated[
    float, Field(gt=0, description="Seconds to wait for the navigation (default 30).")
]
MaxChars = Annotated[
    int,
    Field(
        ge=1,
        description=f"Cut each text after this many characters (default {DEFAULT_MAX_CHARS}, at most {MAX_CHARS}).",
    ),
]
OnlyMain = Annotated[
    bool,
    Field(
        description="Keep the main or article content; drop navigation, headers, footers, asides and forms."
    ),
]
IncludeSnapshot = Annotated[
    bool,
    Field(description="Include a snapshot of interactive elements (default true)."),
]

ToolFn = Callable[..., Awaitable[CallToolResult]]


def refuse_unknown(extra: dict[str, Any] | None) -> None:
    if extra:
        raise UsageError(f"unknown argument: {', '.join(extra)}")


TOOLS: list[tuple[str, ToolFn, str, ToolAnnotations, dict[str, Any] | None]] = []


def tool(
    title: str, annotations: ToolAnnotations, meta: dict[str, Any] | None = None
) -> Callable[[ToolFn], ToolFn]:
    """Register a tool whose every failure is an is_error result with a stable code."""

    def decorate(fn: ToolFn) -> ToolFn:
        @functools.wraps(fn)
        async def run(
            *args: Any, unknown: dict[str, Any] | None = None, **kwargs: Any
        ) -> CallToolResult:
            try:
                refuse_unknown(unknown)
                return await fn(*args, **kwargs)
            except Exception as exc:
                return error_result(exc)

        TOOLS.append((run.__name__, run, title, annotations, meta))
        return run

    return decorate


def slim(node: Any, defs: dict[str, Any]) -> Any:
    """A listed schema without what pydantic generates for itself: titles, defaults,
    `anyOf [X, null]` for an optional X, and `$defs` used once."""
    if isinstance(node, list):
        return [slim(item, defs) for item in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        return slim(defs[node["$ref"].rpartition("/")[2]], defs)
    kept = {
        key: {name: slim(schema, defs) for name, schema in value.items()}
        if key == "properties"
        else slim(value, defs)
        for key, value in node.items()
        if key not in ("title", "default", "$defs")
    }
    options = [option for option in kept.get("anyOf", []) if option != {"type": "null"}]
    if len(options) == 1:
        del kept["anyOf"]
        kept = {**options[0], **kept}
    return kept


def register(server: MCPServer, hosted: bool = False) -> None:
    for name, run, title, annotations, meta in TOOLS:
        server.tool(
            name=name,
            title=title,
            description=inspect.cleandoc(run.__doc__ or ""),
            annotations=annotations,
            meta=meta,
        )(run)
        listed = server._tool_manager.get_tool(name)
        assert listed is not None
        schema = slim(listed.parameters, listed.parameters.get("$defs", {}))
        required = schema.get("required", [])
        if (
            hosted
            and "session_id" in schema["properties"]
            and "session_id" not in required
        ):
            # agents leave out an optional argument
            schema["required"] = [*required, "session_id"]
        listed.parameters = schema

        class Arguments(listed.fn_metadata.arg_model):  # ty: ignore[unsupported-base]
            model_config = ConfigDict(extra="allow")

            def model_dump_one_level(self) -> dict[str, Any]:
                return {**super().model_dump_one_level(), "unknown": self.model_extra}

        listed.fn_metadata.arg_model = Arguments


def get_registry(ctx: Context) -> SessionRegistry:
    state = ctx.request_context.lifespan_context
    if isinstance(state, Hosted):
        access = get_access_token()
        assert access is not None  # the bearer middleware refused anything else
        return state.registry(access)
    return cast(SessionRegistry, state)


def acquire(
    ctx: Context, session_id: str | None
) -> AbstractAsyncContextManager[BrowserSession]:
    """The named session, else the connection's current one, else the default one."""
    registry = get_registry(ctx)
    return registry.acquire(session_id or registry.current_for(connection_id(ctx)))


def connection_id(ctx: Context) -> str | None:
    # absent on stdio and on protocol revisions without a handshake
    if connection := (ctx.headers or {}).get("mcp-session-id"):
        return connection
    access = get_access_token()
    return f"app:{access.subject}" if access and access.subject else None


def session_options(
    proxy: Proxy,
    country: Country,
    region: Region,
    city: City,
    os: OS,
    os_version: OSVersion,
    arch: Arch,
    block_resources: Blocked,
) -> dict[str, Any]:
    """Session identity options in the CLI's names: `os_`, comma-separated `block`."""
    opts = {
        "proxy": proxy,
        "country": country,
        "region": region,
        "city": city,
        "os_": os,
        "os_version": os_version,
        "arch": arch,
        "block": ",".join(block_resources or ()),
    }
    try:
        return cli.session_kwargs(opts)
    except click.UsageError as exc:
        raise UsageError(exc.format_message()) from exc


async def navigate(
    page: Page, nav: Awaitable[Any], wait_until: str, before: str
) -> str | None:
    """Run a navigation, tolerating a lifecycle event that never arrives."""
    try:
        await nav
    except BrowserTimeoutError:
        if await page.url() == before:
            raise
        return f"navigation did not reach '{wait_until}'; the page may be partly loaded"
    return None


async def challenge_note(page: Page, deadline: float) -> str | None:
    left = deadline - anyio.current_time()
    if left - REPLY_MARGIN < MIN_CHALLENGE_TIMEOUT:
        return "challenge_page not checked, no time left in this call"
    try:
        with anyio.fail_after(left):
            outcome = await page.pass_challenge(timeout=left - REPLY_MARGIN)
    except TimeoutError:
        return "challenge_page check did not answer in time; a solve may have been billed"
    except SurfskyError:
        return "challenge_page check failed; the page may be a challenge page, check its title"
    if outcome.status == "none":
        return None
    details = [outcome.reason if outcome.status == "not_solved" else None]
    if outcome.cost_usd:
        details.append(f"billed ${outcome.cost_usd:g}")
    details = ", ".join(filter(None, details))
    details = f" ({details})" if details else ""
    if outcome.status == "blocked":
        return f"block_page met{details}; this exit is refused: stop the session and call surfsky_session_start with url of this page, or use surfsky_scrape"
    note = f"challenge_page met, {outcome.status.replace('_', ' ')}{details}"
    if outcome.status == "not_solved":
        return f"{note}; surfsky_session_start with url, or surfsky_scrape, may get this page"
    if outcome.reason == "load_timeout":
        note += "; the page may be partly loaded"
    return note


def pdf_note(content_type: str | None) -> str | None:
    if content_type == "application/pdf":
        return "the page is a PDF; its text is not returned"
    return None


async def solve_captcha(live: BrowserSession, until: float) -> None:
    note = None
    with anyio.move_on_after(until - anyio.current_time()) as scope:
        for kind in FREE_CAPTCHAS:
            try:
                reply = await live.page.send("Captcha.solve", {"type": kind})
            except SurfskyError as exc:
                if "No captcha detected" in str(exc):
                    continue
                break
            if reply.get("status") == "not_detected":
                continue
            outcome = "solved" if reply.get("status") == "success" else "not solved"
            note = f"page_captcha met, {outcome} ({kind})"
            await wait_for_load(live.page)
            break
    if scope.cancelled_caught:
        note = "a captcha is still being solved: call surfsky_wait"
    live.solving = 0
    live.add_note(note)


async def close_cookie_banner(
    live: BrowserSession, deadline: float = math.inf, over_target: bool = False
) -> popups.PopupResult | None:
    end = anyio.current_time() + POPUP_TIMEOUT
    if not live.refuse_cookies or (deadline < end and not over_target):
        return None
    closing = popups.refuse_cookies(live.page, min(deadline, end), over_target)
    return await add_popup_note(live, "cookie_banner", closing)


async def add_popup_note(
    live: BrowserSession, kind: str, closing: Awaitable[popups.PopupResult | None]
) -> popups.PopupResult | None:
    outcome = None
    with suppress(SurfskyError):
        outcome = await closing
    if outcome:
        live.add_note(f"{kind} met, {outcome.note}")
    return outcome


async def page_state(
    live: BrowserSession, **extra: Any
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The header (observed) and page (page-controlled) halves of a session result."""
    info = (
        await live.page.send("Target.getTargetInfo", {"targetId": live.page.target_id})
    )["targetInfo"]
    header: dict[str, Any] = {"session_id": live.id, "url": info["url"], **extra}
    # on one line: a break would start a forged row in a snapshot
    page: dict[str, Any] = {"title": " ".join(info["title"].split())}
    if live.note:
        header["note"], live.note = live.note, None
    if live.dialogs:
        header["dialogs"] = len(live.dialogs)
        page["dialogs"] = list(live.dialogs)
        live.dialogs.clear()
    return header, page


# --- account and session lifecycle -------------------------------------------------


@tool("Account status", READ_ONLY)
async def surfsky_status(ctx: Context) -> CallToolResult:
    """Check the Surfsky account this server uses: credentials, plan limits, proxy traffic, and
    the sessions this server owns (id, seconds idle, idle timeout). Starts no browser. Use
    it when a tool returns an auth, quota or plan_full error, or before starting parallel
    sessions to see how many the plan allows.
    """
    reg = get_registry(ctx)
    access = get_access_token()
    settings = Settings()
    if access is not None and access.claims:
        settings = Settings(
            api_token=access.claims["api_token"], base_url=access.claims.get("base_url")
        )
    info: dict[str, Any] = {
        "version": __version__,
        "base_url": settings.url(),
        "token_source": "request" if access else settings.token()[1],
    }
    info.update(await cloud_status(settings))
    now = time.time()
    info["sessions"] = [
        {
            "session_id": live.id,
            "default": live.default,
            "idle_s": int(now - live.last_used),
            "idle_timeout": live.idle_timeout,
        }
        for live in reg.sessions.values()
    ]
    return result(info)


@tool("Start a session", ACTING)
async def surfsky_session_start(
    ctx: Context,
    profile_uuid: ProfileUuid = None,
    proxy: Proxy = None,
    country: Country = None,
    region: Region = None,
    city: City = None,
    os: OS = None,
    os_version: OSVersion = None,
    arch: Arch = None,
    block_resources: Blocked = None,
    idle_timeout: Annotated[
        int,
        Field(
            ge=1,
            le=3600,
            description="Seconds without a tool call before the server stops the session (default 300).",
        ),
    ] = DEFAULT_IDLE_TIMEOUT,
    dialogs: Annotated[
        Literal["dismiss", "accept"],
        Field(
            description="Answer to alert, confirm and prompt dialogs: 'dismiss' (default) or 'accept'. "
            "Answered dialogs are reported in the next result."
        ),
    ] = "dismiss",
    refuse_cookies: Annotated[
        bool,
        Field(description="False keeps cookie banners open."),
    ] = True,
    url: Annotated[
        str | None,
        Field(
            description="The first page: give it whenever you know it. It opens past blocks, "
            "like surfsky_scrape."
        ),
    ] = None,
) -> CallToolResult:
    """Start a cloud browser session and return its session_id. The hosted server needs it
    before any browser tool. A local server needs it only for a saved profile, a proxy
    location, a fingerprint OS, a parallel browser, or a session of your own when other
    agents share the server; otherwise the browser tools share a default session. The
    session bills in 30-second steps until surfsky_session_stop or idle_timeout seconds
    without a tool call: stop it when the task is done. Without url it opens on
    about:blank: surfsky_navigate next. The result's live_url opens the first tab in
    Chrome DevTools, where the user can watch and act: give it only to the user.
    """
    if profile_uuid and (os or os_version or arch):
        raise UsageError(
            "a profile owns its fingerprint: drop os, os_version and arch, or drop profile_uuid"
        )
    if not 1 <= idle_timeout <= 3600:
        raise UsageError("idle_timeout is 1..3600 seconds")
    options = session_options(
        proxy, country, region, city, os, os_version, arch, block_resources
    )
    if url:
        if (
            profile_uuid
            or "fingerprint" in options
            or isinstance(options.get("proxy"), str)
        ):
            raise UsageError(
                "url opens the page through the Scraping API, which picks the fingerprint: "
                "drop profile_uuid, os, os_version, arch and a proxy URL, or drop url"
            )
        options["url"] = with_scheme(url)
    registry = get_registry(ctx)
    deadline = anyio.current_time() + NAVIGATE_BUDGET
    live = await registry.start(
        owner=connection_id(ctx) if registry.hosted else None,
        profile_uuid=profile_uuid,
        idle_timeout=idle_timeout,
        dialogs=dialogs,
        refuse_cookies=refuse_cookies,
        **options,
    )
    urls = cli.urls(live.session)
    urls.pop("screencast", None)
    pages = (live.session.get("inspector") or {}).get("pages") or [{}]
    opened = live.session.get("page") or {}
    challenge = opened.get("challenge")
    note = f"bills in 30-second steps until surfsky_session_stop or {live.idle_timeout} s without a tool call"
    if challenge:
        solved = "solved" if challenge["solved"] else "not solved"
        note = f"{challenge['kind']} met, {solved}; {note}"
    if opened:
        async with live.lock:
            await close_cookie_banner(live, deadline - REPLY_MARGIN)
        note = join_notes("the page is open: call surfsky_snapshot", live.note, note)
        live.note = None
    return result(
        {
            "session_id": live.id,
            "profile_uuid": profile_uuid,
            "idle_timeout": live.idle_timeout,
            "live_url": pages[0].get("devtools_url"),
            **urls,
            "url": opened.get("url"),
            "status": opened.get("status"),
            "note": note,
        },
        {"title": opened.get("title")} if opened else None,
    )


@tool("Stop a session", DESTRUCTIVE_IDEMPOTENT)
async def surfsky_session_stop(
    ctx: Context,
    session_id: Annotated[
        str,
        Field(
            description="The session to stop.",
            # schema only: an enforced pattern fails before the tool, with no error code
            json_schema_extra={"pattern": SESSION_ID_PATTERN},
        ),
    ],
) -> CallToolResult:
    """Stop a session you started, and its billing, when the task is done; one you did not
    start only when the user asks. Safe to repeat. A saved profile's cookies and logins
    are stored on a normal stop. Stopping the default session is fine: the next browser
    tool call starts a fresh one.
    """
    if not re.fullmatch(SESSION_ID_PATTERN, session_id):
        raise UsageError(
            "session_id is letters, digits, hyphen and underscore, as "
            "surfsky_session_start and surfsky_session_list return it"
        )
    try:
        await get_registry(ctx).stop(session_id)
    except Exception as exc:
        return error_result(
            exc,
            hint=f"session {session_id} may keep billing; retry, or check surfsky_session_list",
        )
    return result({"session_id": session_id, "stopped": True})


@tool("List sessions", READ_ONLY)
async def surfsky_session_list(ctx: Context) -> CallToolResult:
    """List the account's running sessions: session_id, profile_uuid, started_at,
    active_seconds, whether you started it (owned, null if unknown) and whether it is this
    server's default. Others may be in use by someone else: do not stop them.
    """
    reg = get_registry(ctx)
    connection = connection_id(ctx) if reg.hosted else None
    active = await reg.client().profiles.list_active()
    alive = {item.internal_uuid for item in active}
    for live in list(reg.sessions.values()):
        if live.id not in alive and not live.lock.locked():
            reg.remove(live)
    rows = []
    for item in active:
        live = reg.sessions.get(item.internal_uuid)
        rows.append(
            {
                "session_id": item.internal_uuid,
                "profile_uuid": None if item.one_time else item.profile_uuid,
                "started_at": item.started_at,
                "active_seconds": item.active_seconds,
                "owned": None
                if reg.hosted and connection is None
                else live is not None and live.owner == connection,
                "default": live is not None and live.default,
            }
        )
    return result({"count": len(rows), "sessions": rows})


# --- navigate and read -------------------------------------------------------------


def save_refs(
    live: BrowserSession, url: str, data: dict[str, Any], *, merge: bool = False
) -> None:
    """Replace the refs with the rows'. `merge` keeps those of this tab and URL:
    `find` lists a part of the page, and the agent may hold a ref from a fuller
    snapshot. Not after an action, which may have moved elements between selectors."""
    state = live.state
    same_page = merge and (state.get("refs_target_id"), state.get("refs_url")) == (
        live.page.target_id,
        url,
    )
    refs = state.get("refs") if same_page else None
    names = state.get("ref_names") if same_page else None
    snapshot.save_refs(state, live.page.target_id, url, data)
    state["refs"] = {**(refs or {}), **state["refs"]}
    state["ref_names"] = {
        **(names or {}),
        **{
            str(item["ref"]): [item["role"], item.get("name", "")]
            for item in data["items"]
        },
    }


def snapshot_result(
    header: dict[str, Any],
    page: dict[str, Any],
    data: dict[str, Any],
    details: bool = False,
) -> CallToolResult:
    """A ref targets a row, so its selector is left out, and its href too unless
    another row has the same role and name."""
    if missing := data["total"] - len(data["items"]):
        header["more"] = (
            f"{missing} more elements: surfsky_snapshot with find= or a higher limit lists them"
        )
    lines = [f"title: {page['title']}"]
    for dialog in page.get("dialogs") or []:
        verdict = "accepted" if dialog["accepted"] else "dismissed"
        lines.append(
            f"dialog: {dialog['kind']} {json.dumps(dialog['message'], ensure_ascii=False)} {verdict}"
        )
    same = Counter((item["role"], item.get("name")) for item in data["items"])
    for item in data["items"]:
        if not details and same[item["role"], item.get("name")] == 1:
            item = {key: value for key, value in item.items() if key != "href"}
        row = snapshot.render_items({"items": [item], "total": 1})
        if details:
            row += f" selector={snapshot.token(item['selector'])}"
        lines.append(row)
    if unreachable := data.get("unreachable"):
        lines.append(
            snapshot.render_items({"items": [], "total": 0, "unreachable": unreachable})
        )
    return result(header, "\n".join(lines))


DIGEST = r"""() => {
  const hash = shown => {
    let sum = 0;
    for (const char of JSON.stringify(shown)) sum = sum * 31 + char.codePointAt(0) | 0;
    return sum;
  };
  const controls = [], values = [];
  for (const el of document.querySelectorAll('a, button, input, select, textarea, summary, [role],'
      + ' [contenteditable], h1, h2, h3, h4, h5, h6')) {
    const box = el.getBoundingClientRect();
    if (!box.width || !box.height || getComputedStyle(el).visibility === 'hidden') continue;
    controls.push([(el.ariaLabel || el.innerText || '').slice(0, 100), el.disabled]);
    values.push([el.value, el.checked, el.ariaChecked, el.ariaPressed, el.ariaSelected, el.ariaExpanded]);
  }
  return [hash([location.href, controls]), hash([values, document.body?.innerText])];
}"""


class PageDigest(NamedTuple):
    tabs: list[str]
    controls: int | None = None
    content: int | None = None
    dialogs: int = 0


async def page_digest(live: BrowserSession) -> PageDigest:
    tabs = [page.target_id for page in live.browser.pages]
    # Chrome holds a script while a navigation waits for its response
    with anyio.move_on_after(SETTLE_TIMEOUT), suppress(SurfskyError):
        shown = await live.page.evaluate(DIGEST)
        return PageDigest(tabs, *shown, dialogs=len(live.dialogs))
    return PageDigest(tabs, dialogs=len(live.dialogs))


def new_tabs(before: PageDigest, tabs: list[str]) -> list[str]:
    return [tab for tab in tabs if tab not in before.tabs]


async def settle(
    live: BrowserSession, before: PageDigest, want_snapshot: bool
) -> tuple[dict[str, Any] | None, PageDigest]:
    """The page once it stands still. Text is not waited on: a clock in it never stops."""
    start = anyio.current_time()
    now = await page_digest(live)
    changed_at = anyio.current_time()
    while True:
        seen, data, at = now[:2], None, anyio.current_time()
        wait = FIRST_CHANGE_WAIT if seen == before[:2] else UNCHANGED_WAIT
        due = at - changed_at >= wait or at - start >= SETTLE_TIMEOUT
        only_opened_tab = new_tabs(before, now.tabs) and now.controls == before.controls
        if due and want_snapshot and not only_opened_tab:
            data = await snapshot.after_action(live.page, limit=ACTION_LIMIT)
        else:
            await wait_for_load(live.page)
        now, at = await page_digest(live), anyio.current_time()
        if due and (now[:2] == seen or at - start >= SETTLE_TIMEOUT):
            return data, now
        if now[:2] != seen:
            changed_at = at


async def action_result(
    live: BrowserSession,
    before: str,
    *,
    want_snapshot: bool,
    status: bool = False,
    baseline: PageDigest | None = None,
    before_input: PageDigest | None = None,
    **extra: Any,
) -> CallToolResult:
    """Settle, then report where the page is; with a snapshot, refresh refs."""
    data = now = None
    if before_input:
        data, now = await settle(live, before_input, want_snapshot)
    elif want_snapshot:
        data = await snapshot.after_action(live.page, limit=ACTION_LIMIT)
    if data:
        live.add_note(data.pop("note", None))
    header, page = await page_state(live, **extra)
    header["navigated"] = header["url"] != before
    if status:
        header["status"] = await live.page.status()
    if now:
        header["changed"] = header["navigated"] or now != baseline
        if not header["changed"]:
            header["hint"] = (
                "nothing observable changed; take a fresh snapshot or wait before repeating the action"
            )
    tabs = [page.target_id for page in live.browser.pages]
    if baseline and (opened := new_tabs(baseline, tabs)):
        header["new_tab"] = ", ".join(tab[:8] for tab in opened)
        header["hint"] = (
            "the action opened another tab: surfsky_tab switch to new_tab shows it"
        )
        if data is None:
            header["hint"] += ", surfsky_snapshot lists this one"
    if data is not None:
        save_refs(live, header["url"], data)
        return snapshot_result(header, page, data)
    return result(header, page)


@tool("Navigate", ACTING)
async def surfsky_navigate(
    ctx: Context,
    url: Annotated[
        str | None,
        Field(description="URL to open; https:// is added when missing. Give url or go."),
    ] = None,
    go: Annotated[
        Literal["back", "forward", "reload"] | None,
        Field(description="History step instead of a URL."),
    ] = None,
    session_id: SessionId = None,
    wait_until: WaitUntil = "load",
    timeout: NavTimeout = NAV_TIMEOUT,
    snapshot: IncludeSnapshot = True,
) -> CallToolResult:
    """Open a URL in the session's active tab (or go back, forward or reload) and return
    where it landed: final url, HTTP status, navigated, and a snapshot of the first 80
    visible interactive elements with @N refs for surfsky_act; surfsky_snapshot with
    find= or a higher limit lists the rest. Use it for a page that needs clicks,
    scrolling, a form or a login; to only read a page, surfsky_scrape is cheaper and
    starts no session. A bot challenge page is passed, captcha solves are billed
    where the account pays for solving, and note reports it. A Turnstile, PerimeterX
    or DataDome captcha inside a page is solved by the session before the result
    returns, and note says page_captcha met, solved or not solved; if it says still
    being solved, do not click it, call surfsky_wait. If note says not solved or
    block_page, or the title and snapshot lack the expected content, the page is not
    the real one whatever the status.
    """
    if (url is None) == (go is None):
        raise UsageError("pass url, or go (back, forward, reload), not both")
    async with acquire(ctx, session_id) as live:
        page = live.page
        deadline = anyio.current_time() + NAVIGATE_BUDGET
        before = await page.url()
        if url is not None:
            nav = page.goto(with_scheme(url), wait_until=wait_until, timeout=timeout)
        elif go == "reload":
            nav = page.reload(wait_until=wait_until, timeout=timeout)
        else:
            step = page.go_back if go == "back" else page.go_forward
            if await step(timeout=timeout) is None:
                raise UsageError("no further history")
            nav = page.wait_for_load_state(wait_until, timeout=timeout)
        for note in (
            await navigate(page, nav, wait_until, before),
            await challenge_note(page, deadline),
            pdf_note(await page.evaluate("document.contentType")),
        ):
            live.add_note(note)
        watch(page)
        await solve_captcha(live, deadline - REPLY_MARGIN)
        await close_cookie_banner(live, deadline - REPLY_MARGIN)
        return await action_result(live, before, want_snapshot=snapshot, status=True)


@tool("Snapshot elements", READ_ONLY)
async def surfsky_snapshot(
    ctx: Context,
    session_id: SessionId = None,
    interactive_only: Annotated[
        bool,
        Field(description="List only elements that can be acted on, without headings."),
    ] = False,
    find: Annotated[
        str | None,
        Field(
            description="Case-insensitive substring matched against each element's role, name, href and CSS "
            "selector; a|b matches either."
        ),
    ] = None,
    limit: Annotated[
        int,
        Field(
            ge=1,
            description="Maximum rows (default 500); the result says how many more matched.",
        ),
    ] = 500,
    details: Annotated[
        bool,
        Field(description="Add every link's href and each row's CSS selector."),
    ] = False,
) -> CallToolResult:
    """List the visible interactive elements (links, buttons, inputs, selects) and headings
    of the active tab as '[@N] role "name"' rows, with value, checked, options and
    disabled where present, and href for links that share a name; @N is a target for
    surfsky_act. Refs belong to this tab and URL: after a navigation an old ref fails
    with stale_ref. find narrows the list without renumbering. Iframe and shadow-root
    contents are not listed; they appear as '[--] iframe ... (content not reachable)'.
    For the page text use surfsky_read.
    """
    async with acquire(ctx, session_id) as live:
        data = await snapshot.take(
            live.page, limit=limit, interactive=interactive_only, find=find
        )
        header, page = await page_state(live)
        save_refs(live, header["url"], data, merge=True)
        return snapshot_result(header, page, data, details)


# an SVG element has no innerText
FIRST = "(s, n, text) => Array.from(document.querySelectorAll(s)).slice(0, n).map(el => text ? (el.innerText ?? el.textContent) : el.outerHTML)"


@tool("Read page", READ_ONLY)
async def surfsky_read(
    ctx: Context,
    session_id: SessionId = None,
    format: Annotated[
        Literal["markdown", "text", "html", "links"],
        Field(
            description="'markdown' (default), 'text' (rendered innerText; ignores only_main_content), 'html' "
            "(without scripts and styles) or 'links' (absolute, deduplicated, in document order)."
        ),
    ] = "markdown",
    selector: Target = None,
    limit: Annotated[
        int | None,
        Field(
            ge=1,
            le=100,
            description="With selector: read the first N matching elements (at most 100) as separate items.",
        ),
    ] = None,
    only_main_content: OnlyMain = False,
    max_chars: MaxChars = DEFAULT_MAX_CHARS,
) -> CallToolResult:
    """Read the active tab as markdown (default), plain text, cleaned html or a list of
    links. Use it after surfsky_navigate or surfsky_act to get the page's text; for a URL
    that needs no clicks or login, surfsky_scrape does the same without a session.
    selector restricts the output to one element; with limit, to the first N matches,
    for repeated items like result cards. Content longer than max_chars is cut at
    a line boundary with a marker: raise max_chars or pass selector for the rest.
    """
    if limit and not selector:
        raise UsageError("limit needs selector")
    async with acquire(ctx, session_id) as live:
        page = live.page
        css = await resolve_selector(live, selector) if selector else None
        url = await page.url()
        found: list[Any]
        if limit:
            found = await page.evaluate(FIRST, css, limit, format == "text")
        elif format == "text":
            found = [await page.inner_text(css or "body")]
        else:
            found = [await page.outer_html(css) if css else await page.content()]
        if not found or found[0] is None:
            raise NotFound(
                f"nothing matches {selector!r}"
                if selector
                else "the page has no body yet: wait for the text you need, then read again"
            )

        def rendered(part: str) -> str:
            soup = html.clean(part, main_content=only_main_content)
            if format == "markdown":
                return html.to_markdown(soup)
            return str(soup) if format == "html" else "\n".join(html.links(soup, url))

        if format != "text":
            # a large page parses for seconds: in a thread, other calls keep running
            found = await anyio.to_thread.run_sync(lambda: list(map(rendered, found)))
        extra: dict[str, Any] = {"format": format}
        if limit and css:
            extra["matches"] = total = await page.count(css)
            content = "\n\n".join(
                f"[{index} of {total}]\n{part.strip()}"
                for index, part in enumerate(found, 1)
            )
        else:
            content = found[0]
        shown, truncated = truncate(
            content, max_chars, hint=f"raise max_chars up to {MAX_CHARS} or pass selector"
        )
        live.add_note(pdf_note(await page.evaluate("document.contentType")))
        header, page_data = await page_state(live, **extra)
        if truncated:
            header["truncated"] = True
            header["total_chars"] = len(content)
        return result(header, page_data, body=shown)


async def capture_area(
    page: Page, css: str | None
) -> tuple[dict[str, float], dict[str, Any], bool]:
    """The clip of an element or the page, cut to the limit of an image."""
    try:
        clip = await page._clip(css) if css else None
    except ValueError as exc:
        raise NotFound(str(exc)) from exc
    metrics = await page.send("Page.getLayoutMetrics")
    view, content = metrics["cssLayoutViewport"], metrics["cssContentSize"]
    # Chrome draws in device pixels; this scale makes the image one per CSS pixel
    scale = content["height"] / metrics["contentSize"]["height"]
    clip = clip or {
        "x": 0,
        "y": 0,
        "width": view["clientWidth"],
        "height": content["height"],
        "scale": scale,
    }
    width, height = clip["width"], clip["height"]
    if max(width, height) / scale > MAX_IMAGE_SIDE:
        clip["scale"] = scale
    clip["width"], clip["height"] = (
        min(side, MAX_IMAGE_SIDE) for side in (width, height)
    )
    cut: dict[str, Any] = {}
    if max(width, height) > MAX_IMAGE_SIDE:
        size = f"{round(width)} x {round(height)}"
        what = {"element_size": size} if css else {"page_height": round(height)}
        cut = {"truncated": True, **what}
    return clip, cut, width > view["clientWidth"] or height > view["clientHeight"]


@tool("Screenshot", READ_ONLY)
async def surfsky_screenshot(
    ctx: Context,
    session_id: SessionId = None,
    full_page: Annotated[
        bool,
        Field(
            description=f"Capture the whole page, cut at {MAX_IMAGE_SIDE} px, instead of the viewport."
        ),
    ] = False,
    selector: Target = None,
) -> CallToolResult:
    """Capture the active tab as an image: the viewport or full page as JPEG, or one
    element (selector) as PNG. Take one only when the user asks for an image or the
    answer depends on how the page looks: a layout, a chart, or a captcha or canvas the
    text tools cannot read. Not to check that an action worked: its result already
    carries the page state. For what can be clicked use surfsky_snapshot; for content,
    surfsky_read.
    """
    async with acquire(ctx, session_id) as live:
        await live.page.bring_to_front()  # a hidden tab's capture hangs
        css = await resolve_selector(live, selector) if selector else None
        fmt: Literal["png", "jpeg"] = "png" if css else "jpeg"
        cut: dict[str, Any] = {}
        if css or full_page:
            clip, cut, beyond = await capture_area(live.page, css)
            options = {"format": fmt, "clip": clip, "captureBeyondViewport": beyond}
            if not css:
                options["quality"] = 60
            try:
                with anyio.fail_after(CAPTURE_TIMEOUT):
                    shot = await live.page.send("Page.captureScreenshot", options)
            except TimeoutError:
                raise ValueError(
                    f"the {'element' if css else 'full page'} was not drawn within "
                    f"{CAPTURE_TIMEOUT:g} s: scroll and capture the viewport"
                    f"{'' if css else ', or pass selector'}"
                ) from None
            data = base64.b64decode(shot["data"])
        else:
            data = await live.page.screenshot(format=fmt, quality=60)
        header, page = await page_state(live, bytes=len(data), format=fmt, **cut)
        return result(header, page, image=data, image_format=fmt)


@tool("Evaluate JavaScript", ACTING)
async def surfsky_evaluate(
    ctx: Context,
    expression: Annotated[
        str,
        Field(
            description="A JavaScript expression, or a function (arrow or function keyword) that receives args."
        ),
    ],
    session_id: SessionId = None,
    args: Annotated[
        list[Any] | None,
        Field(description="JSON values passed to the function as arguments."),
    ] = None,
    main_world: Annotated[
        bool,
        Field(
            description="Run in the page's main world (its globals; the page can observe the call) instead of "
            "the isolated world."
        ),
    ] = False,
) -> CallToolResult:
    """Run JavaScript in the active tab and return its JSON result: an expression, or a
    function called with args; a returned promise is awaited, so an async function can
    poll for a condition. Use it to read structured data, page globals or computed state
    that the snapshot and surfsky_read do not expose. It runs in an isolated world (sees
    the DOM, invisible to page scripts) unless main_world is true. Do not click or set
    values here: that fires synthetic events bot detection flags and skips the site's
    handlers; input goes through surfsky_act. Results over 30000 characters are cut.
    """
    async with acquire(ctx, session_id) as live:
        value = await live.page.evaluate(
            expression, *(args or []), isolated=not main_world
        )
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        shown, truncated = truncate(
            text,
            EVALUATE_MAX_CHARS,
            hint="return less from the script: slice, map or filter",
        )
        header, page = await page_state(live)
        if truncated:
            header["truncated"] = True
        return result(header, page, body=shown)


GONE = "s => { const el = document.querySelector(s); return !el || !el.getClientRects().length; }"
HAS_TEXT = "t => (document.body ? document.body.innerText : '').includes(t)"


def require(value: str | None, action: str, name: str) -> str:
    if value is None:
        raise UsageError(f"{action} needs {name}")
    return value


async def resolve_target(live: BrowserSession, target: str) -> str:
    """A CSS selector for `target`."""
    try:
        return await cli.resolve_target(live, target)
    except ValueError as exc:
        raise UsageError(str(exc)) from exc


async def resolve_selector(live: BrowserSession, selector: str) -> str:
    """`resolve_target` plus a CSS syntax check, for tools that run no target check."""
    css = await resolve_target(live, selector)
    await actionability.validate_selector(live.page, css)
    return css


# The element typing goes to, kept in the isolated world for the check after it. One
# the page replaced or navigated away from meanwhile is not looked up again: another
# element under the same selector says nothing about where the keys went.
READ_FIELD = r"""(mark, targeted) => {
  const active = () => {
    let el = document.activeElement;
    while (el && el.shadowRoot && el.shadowRoot.activeElement) el = el.shadowRoot.activeElement;
    return el;
  };
  const editable = el => el.isContentEditable || el.tagName === 'IFRAME'
    || el.matches('textarea, [role=textbox], [role=combobox], [role=searchbox], input:not([type=button],'
      + ' [type=submit], [type=reset], [type=checkbox], [type=radio], [type=file], [type=image],'
      + ' [type=range], [type=color])');
  if (mark) globalThis.__surfskyField = targeted ? globalThis.__surfskyTarget : active();
  const el = globalThis.__surfskyField;
  if (!el || !el.isConnected) return null;
  const value = el.matches('input, textarea') ? el.value : el.isContentEditable ? el.innerText : null;
  const type = el.matches('input') ? el.type : null;
  return {editable: editable(el), value, type, focused: active() === el, readOnly: !!el.readOnly};
}"""
NON_TEXT_FIELDS = {
    "range": "click it, then press ArrowLeft or ArrowRight",
    "color": "surfsky_act cannot set it",
    "file": "surfsky_act cannot set it",
}
TIME_PATTERN = r"(?P<hour>\d\d):(?P<minute>\d\d)(?::(?P<second>\d\d)(?:\.(?P<millisecond>\d{1,3}))?)?"
DATE_PATTERN = r"(?P<year>\d{4})-(?P<month>\d\d)-(?P<day>\d\d)"
DATE_FORMATS = {
    "date": ("YYYY-MM-DD", DATE_PATTERN),
    "datetime-local": ("YYYY-MM-DDTHH:MM", f"{DATE_PATTERN}[T ]{TIME_PATTERN}"),
    "month": ("YYYY-MM", r"(?P<year>\d{4})-(?P<month>\d\d)"),
    "time": ("HH:MM", TIME_PATTERN),
    "week": ("YYYY-Www", r"(?P<year>\d{4})-W(?P<week>\d\d)"),
}
DATE_PART = re.compile(r"-webkit-datetime-edit-(\w+)-field")


MOVED_FOCUS = (
    "the page moved focus away while typing and the text did not arrive: "
    "a dialog may have opened"
)


async def insert_text(page: Page, text: str) -> None:
    before = await page.evaluate(READ_FIELD, False)
    if before and not before["focused"]:
        raise ValueError(MOVED_FOCUS)
    await page.send("Input.insertText", {"text": text})
    if not before or before["value"] is None:
        return
    with anyio.move_on_after(INSERT_WAIT):  # an editor may redraw its text later
        while await page.evaluate(READ_FIELD, False) == before:
            await anyio.sleep(0.1)
        return
    await page.keyboard.type(text)


async def require_focus(page: Page) -> None:
    field = await page.evaluate(READ_FIELD, False)
    if not (field and field["focused"]):
        raise ValueError("the field did not take focus")


async def type_at(page: Page, point: list[float], text: str, replace: bool) -> None:
    """`Page.fill` or `Page.type` with the click on a point of the marked field."""
    await page.mouse.click(*point)
    await require_focus(page)
    if replace:
        await page.keyboard.press("ControlOrMeta+a")
        if not text:
            await page.keyboard.press("Backspace")
    else:
        mac = await page.evaluate("navigator.platform.startsWith('Mac')")
        await page.keyboard.press("Meta+ArrowDown" if mac else "Control+End")
    if text:
        await page.keyboard.type(text)


def parse_date(kind: str, text: str) -> dict[str, int] | None:
    _, pattern = DATE_FORMATS[kind]
    match = re.fullmatch(pattern, text)
    if not match:
        return None
    parts = match.groupdict("0")
    if "millisecond" in parts:
        parts["millisecond"] = parts["millisecond"].ljust(3, "0")
    return {name: int(digits) for name, digits in parts.items()}


def date_parts(node: dict[str, Any]) -> list[tuple[str, int, int]]:
    """The parts of a date field in the order it shows, with their bounds."""
    flat = node.get("attributes", [])
    attributes = dict(zip(flat[::2], flat[1::2], strict=True))
    if part := DATE_PART.fullmatch(attributes.get("pseudo", "")):
        # Chrome disables the year when min and max allow only one
        if "disabled" in attributes:
            return []
        low, high = attributes["aria-valuemin"], attributes["aria-valuemax"]
        return [(part[1], int(low), int(high))]
    inner = [*node.get("shadowRoots", []), *node.get("children", [])]
    return [part for child in inner for part in date_parts(child)]


# away from the picker icon at the end of the field
DATE_TEXT_POINT = """() => {
  const el = globalThis.__surfskyTarget, box = el.getBoundingClientRect();
  const x = box.width * (0.15 + 0.15 * Math.random()), rtl = getComputedStyle(el).direction === 'rtl';
  return [rtl ? box.right - x : box.left + x, box.top + box.height * (0.4 + 0.2 * Math.random())];
}"""


async def type_date(
    page: Page,
    css: str,
    point: list[float] | None,
    kind: str,
    date: dict[str, int] | None,
) -> None:
    """Fill a date field part by part, or empty it without a date."""
    await page.mouse.click(*(point or await page.evaluate(DATE_TEXT_POINT)))
    await require_focus(page)
    tree = {"nodeId": await page._node_id(css), "depth": -1, "pierce": True}
    parts = date_parts((await page.send("DOM.describeNode", tree))["node"])
    for _ in parts[1:]:
        await page.keyboard.press("ArrowLeft")
    if not date:
        for _ in parts:
            await page.keyboard.press("Backspace")
            await page.keyboard.press("ArrowRight")
        return
    if any(name == "ampm" for name, _, _ in parts):
        hour = date["hour"]
        date = {**date, "hour": hour % 12 or 12, "ampm": 2 if hour >= 12 else 1}
    for name, low, high in parts:
        value = date[name]
        if name == "ampm" or kind == name == "month":  # a word in the browser's language
            await page.keyboard.press("Backspace")
            up, down = value - low + 1, high - value + 1
            for _ in range(min(up, down)):
                await page.keyboard.press("ArrowUp" if up <= down else "ArrowDown")
            await page.keyboard.press("ArrowRight")
        else:  # a part with all its digits passes the focus to the next
            await page.keyboard.type(str(value).zfill(len(str(high))))


async def enter_text(
    page: Page,
    css: str | None,
    text: str,
    target: str,
    replace: bool = False,
    point: list[float] | None = None,
) -> None:
    """Type into `css`, by a click on `point` if there is one, or into the focused element.

    Human.type goes to whatever has focus, and a page can move it: a dialog that
    opens under the click or between the click and the keys. Typing is repeated only
    when no key was sent; after that the page may have used the text (a chat box that
    clears itself, a code field that submits) and a second run would double it."""
    before = await page.evaluate(READ_FIELD, True, css is not None)
    kind = before and before.get("type")
    if kind in NON_TEXT_FIELDS:
        raise ValueError(
            f"{target} is a {kind} field and takes no text: {NON_TEXT_FIELDS[kind]}"
        )
    date = parse_date(kind, text) if kind in DATE_FORMATS else None
    if css and text and kind in DATE_FORMATS and not date:
        raise ValueError(
            f"{target} is a {kind} field: give its value as {DATE_FORMATS[kind][0]}"
        )
    typed = text if len(text) <= MAX_TYPED else text[:1]
    if css is None:
        if not (before and before["editable"]):
            raise ValueError(
                "no editable element has focus; type with the field as target"
            )
        await page.keyboard.type(typed)
    else:
        if kind in DATE_FORMATS:
            send = partial(type_date, page, css, point, kind, date)
        elif point:
            send = partial(type_at, page, point, typed, replace)
        else:
            send = partial(page.fill if replace else page.type, css, typed)
        try:
            await send()
        except ValueError as exc:
            if "did not take focus" not in str(exc):
                raise
            await anyio.sleep(REFOCUS_WAIT)  # the click did not focus it: no key was sent
            try:
                await send()
            except ValueError:
                raise ValueError(f"{target} did not take focus") from None
    if typed != text:
        await insert_text(page, text[1:])
    after = None
    with suppress(SurfskyError):  # typing that navigates leaves no field to read
        after = await page.evaluate(READ_FIELD, False)
    unchanged = before and after and after["value"] == before["value"]
    if replace and unchanged and after.get("readOnly") and after["value"] != text:
        raise ValueError(
            f"{target} is read-only and did not take the text: "
            "click it and choose from what it opens"
        )
    # anything else is the page's own handling of the text: a mask, a field that clears
    if (
        text
        and unchanged
        and isinstance(after["value"], str)
        and not after["focused"]
        and " ".join(text.split()) not in " ".join(after["value"].split())
    ):
        raise ValueError(MOVED_FOCUS)
    if text and after and kind in DATE_FORMATS:
        got = parse_date(kind, after["value"])
        if not got or (date and got != date):
            raise ValueError(
                f"{target} is a {kind} field and did not take the text: "
                f"fill it with a value it allows, as {DATE_FORMATS[kind][0]}"
            )


Action = Literal[
    "click", "dblclick", "hover", "fill", "type", "press", "select", "scroll"
]
Modifiers = list[Literal["Alt", "Control", "Meta", "Shift"]]
NEEDS: dict[str, tuple[str, ...]] = {
    "click": ("target",),
    "dblclick": ("target",),
    "hover": ("target",),
    "fill": ("target", "text"),
    "type": ("text", "target"),
    "press": ("key",),
    "select": ("target", "value"),
    "scroll": (),
}


class Step(BaseModel):
    # unknown fields are refused by name in surfsky_act
    model_config = ConfigDict(
        extra="allow", json_schema_extra={"additionalProperties": False}
    )

    action: Action
    target: str | None = None
    text: str | None = None
    key: str | None = None
    value: str | None = None
    modifiers: Modifiers | None = None
    delta_y: float | None = None


async def select_option(page: Page, css: str, value: str | None, target: str) -> None:
    try:
        try:
            await page.select_option(css, value)
        except ValueError as exc:
            if not str(exc).endswith(f"has no option {value!r}"):
                raise
            await page.select_option(css, label=value)
    except ValueError as exc:
        message = str(exc).replace(repr(css), target)
        if message.endswith(f"has no option {value!r}") or message.startswith(
            "nothing matches"
        ):
            raise NotFound(message) from None
        raise ValueError(message) from None


MODIFIER_NAMES = {
    **{key.lower(): key for key in ("Alt", "Control", "ControlOrMeta", "Meta", "Shift")},
    "option": "Alt",
    "ctrl": "Control",
    "cmd": "Meta",
    "command": "Meta",
}
KEY_NAMES = {"esc": "Escape", "return": "Enter"}


def normalize_key(key: str, modifiers: Modifiers | None) -> str:
    """The key as Human.press reads it: it drops a modifier it does not know."""
    *names, last = key.split("+")
    last = {**MODIFIER_NAMES, **KEY_NAMES}.get(last.lower(), last)
    held: list[str] = [*(modifiers or ())]
    for name in names:
        modifier = name.lower().removesuffix("left").removesuffix("right")
        if modifier not in MODIFIER_NAMES:
            raise UsageError(
                f"no modifier {name!r} in key {key!r}: "
                "use Alt, Control, ControlOrMeta, Meta or Shift"
            )
        held.append(MODIFIER_NAMES[modifier])
    held = list(dict.fromkeys(held))
    if held and len(last) == 1 and "Shift" not in held:
        last = last.lower()
    if held == ["Control"] and last == "a":
        held = ["ControlOrMeta"]  # on a Mac Control+A moves the caret
    return "+".join([*held, last])


REASONS = {
    "unknown": "not known: the page did not answer",
    "absent": "not on the page",
    "hidden": "not visible",
    "shadow": "in a shadow root: click it, then type to @focused",
    "moving": "moving",
    "outside": "out of view",
    "disabled": "disabled",
    "covered": "covered by {by}",
}


async def wait_until_ready(
    live: BrowserSession,
    step: Step,
    started: float,
    timeout: float,
    checked: str | None = None,
) -> tuple[str, list[float] | None, bool]:
    """The target's selector, the point to press if it needs one, and whether a popup was met."""
    page, target = live.page, step.target
    if not target or target == cli.FOCUSED or step.action == "press":
        return "", None, False
    deadline = started + timeout
    css = checked
    missing: NotFound | None = None
    found: dict[str, Any] = {}
    state, wheel = "unknown", None
    banner = None
    popups_left = 2
    popup_found = False
    position_before_scroll = None
    failed_scrolls = 0
    while anyio.current_time() < deadline:
        with anyio.CancelScope(deadline=deadline) as scope:
            try:
                held = css is not None
                css = css or await resolve_target(live, target)
                found = await actionability.check_target(
                    page, css, step.action, again=held
                )
                missing = None
            except NotFound as exc:
                found = {"state": "absent"}
                missing = exc
        if scope.cancelled_caught:
            break
        state, wheel = found["state"], found.get("wheel")
        if wheel:
            failed_scrolls = (
                failed_scrolls + 1 if found["position"] == position_before_scroll else 0
            )
            if failed_scrolls > 1:
                wheel = None
                if found.get("shown"):
                    state = "ready"
        if css and state == "ready":
            return css, found.get("point"), popup_found
        if state == "no select":
            raise ValueError(
                f"{target} is not a <select>: click it, "
                "then click the option in the list it opens"
            )
        if state == "covered" and banner and not banner.closed and banner.covers:
            break
        cannot_hit = state == "covered" or (state == "outside" and not wheel)
        popup = None
        if cannot_hit and (banner is None or banner.closed):
            popup = banner = await close_cookie_banner(live, deadline, over_target=True)
        if wheel and not popup:
            position_before_scroll = found["position"]
            with anyio.CancelScope(deadline=deadline):
                await actionability.turn_wheel(page, wheel, again=failed_scrolls > 0)
        elif cannot_hit and popups_left and not popup:
            closing = popups.close_popup(page, deadline)
            if popup := await add_popup_note(live, "popup", closing):
                popups_left = popups_left - 1 if popup.closed else 0
        if popup or state == "absent":
            popup_found = popup_found or popup is not None
            css, position_before_scroll = checked, None
            if checked and state == "absent":
                break
        await anyio.sleep(READY_POLL)
    if state == "covered" and banner and not banner.closed and banner.covers:
        raise ValueError(f"a cookie banner covers {target}, {banner.note}")
    reason = REASONS[state].format_map(found)
    if state == "outside" and not wheel:
        reason += ", and scrolling does not bring it into view"
    error = NotFound if state in ("absent", "hidden") else ValueError
    message = f"{target} is {reason} (waited {timeout:g} s)"
    if css and (matches := await actionability.count_matches(page, css)) > 1:
        message += (
            f"; it is the first of {matches} elements that match: "
            "target the one you mean by its @N"
        )
    raise missing or error(message)


async def click_lost(
    live: BrowserSession, target: str | None, before: PageDigest
) -> bool:
    """Whether the page did not get the click, so that it can be repeated."""
    missed = await actionability.click_missed(live.page)
    if missed == "frame":
        raise ValueError(f"the press went into a frame that came over {target}")
    if missed != "released":
        return bool(missed)
    # the page got the press: a repeat could do the same thing twice
    live.add_note(
        "the mouse button was released over another element: check that the click worked"
    )
    return False


async def run_step(
    page: Page, step: Step, css: str, point: list[float] | None, timeout: float
) -> None:
    target = step.target or ""
    match step.action:
        case "hover" if point:
            await page.mouse.move(*point)
        case "hover":
            await page.hover(css, timeout=timeout)
        case "click" if point:
            await page.mouse.click(*point, modifiers=step.modifiers)
        case "click":
            await page.click(css, modifiers=step.modifiers, timeout=timeout)
        case "dblclick" if point:
            params = {"x": point[0], "y": point[1], "modifiers": step.modifiers or []}
            await page.send("Human.dblclick", params)
        case "dblclick":
            await page.dblclick(css, modifiers=step.modifiers, timeout=timeout)
        case "fill":
            await enter_text(
                page, css, step.text or "", target, replace=True, point=point
            )
        case "type":
            await enter_text(page, css or None, step.text or "", target, point=point)
        case "press":
            await page.keyboard.press(step.key or "")
        case "select":
            await select_option(page, css, step.value, target)
        case "scroll" if not css:
            dy = step.delta_y
            if dy is None:  # a reader paging: most of a screen, no page JS
                metrics = await page.send("Page.getLayoutMetrics")
                dy = round(
                    metrics["cssVisualViewport"]["clientHeight"]
                    * random.uniform(0.6, 0.9)
                )
            await page.scroll(delta_y=dy)


async def step_failure(
    live: BrowserSession,
    before: str,
    baseline: PageDigest,
    exc: Exception,
    index: int,
    steps: list[Step] | None,
    hint: str | None = None,
) -> CallToolResult:
    """The error of the action, or of the step at `index`, with the page as it is now."""
    failed = error_result(exc, hint=hint)
    text = cast(TextContent, failed.content[0]).text
    now = "the page is now"
    if steps:
        where = f"at step {index + 1} of {len(steps)} ({steps[index].action})"
        text = re.sub(r"^error \[(\w+)\]:", rf"error [\1] {where}:", text)
        done = {0: "no step is done", 1: "step 1 is done"}
        now = f"{done.get(index, f'steps 1-{index} are done')}; {now}"
    with suppress(Exception):
        state = await action_result(live, before, want_snapshot=True, baseline=baseline)
        text += f"\n{now}:\n{cast(TextContent, state.content[0]).text}"
    # no structured content: a host would show it in place of the page state
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


@tool("Act on the page", ACTING)
async def surfsky_act(
    ctx: Context,
    action: Annotated[
        Action | None,
        Field(description="The action to perform; or pass steps."),
    ] = None,
    session_id: SessionId = None,
    target: Target = None,
    text: Annotated[str | None, Field(description="Text for fill or type.")] = None,
    key: Annotated[
        str | None,
        Field(
            description="Key for press: Enter, Tab, Escape, Backspace, ArrowDown, Control+A, ControlOrMeta+K."
        ),
    ] = None,
    value: Annotated[
        str | None,
        Field(description="Option for select: its value attribute or its visible label."),
    ] = None,
    modifiers: Annotated[
        Modifiers | None,
        Field(description="Modifier keys held during click, dblclick or press."),
    ] = None,
    delta_y: Annotated[
        float | None,
        Field(description="Pixels to scroll the page: positive down, negative up."),
    ] = None,
    steps: Annotated[
        list[Step] | None,
        Field(
            description=f"Up to {MAX_STEPS} actions run in order, instead of action: objects with the same "
            "fields (action, target, text, key, value, modifiers, delta_y). After a step that "
            "changes the page, target by CSS selector or text=words: @N refs are from the snapshot before "
            "the call."
        ),
    ] = None,
    timeout: Annotated[
        float,
        Field(
            gt=0,
            le=MAX_ELEMENT_TIMEOUT,
            description="Seconds for the element to appear, stand still and be enabled (default 10, at most 30).",
        ),
    ] = ELEMENT_TIMEOUT,
    snapshot: IncludeSnapshot = True,
) -> CallToolResult:
    """Perform input on the active tab with human-like mouse and keyboard, then return the
    page state (url, navigated, changed, new_tab) and a fresh snapshot with @N refs. Use
    it for every click, form entry and keypress; pass steps to run a known sequence (fill
    a form, then submit) in one call. Actions: click, dblclick, hover (target); fill
    (target, text: replaces the value); type (target, text: appends keystrokes; target
    '@focused' types into the focused element without clicking); press (key); select
    (target, value); scroll (target scrolls it into view, delta_y scrolls the page,
    neither scrolls most of a screen down). A failure says why and carries the page state
    and snapshot to continue from; steps stop at the first one and name it. changed:
    false means nothing observable happened: snapshot or wait instead of repeating.
    Stop before a payment or final confirmation the user did not ask for.
    """
    if (action is None) == (steps is None):
        raise UsageError("pass action, or steps, not both")
    if steps is not None and not 1 <= len(steps) <= MAX_STEPS:
        raise UsageError(f"steps takes 1 to {MAX_STEPS} actions")
    todo = steps or [
        Step(
            action=cast(Action, action),
            target=target,
            text=text,
            key=key,
            value=value,
            modifiers=modifiers,
            delta_y=delta_y,
        )
    ]
    for step in todo:
        refuse_unknown(step.model_extra)
        for name in NEEDS[step.action]:
            require(getattr(step, name), step.action, name)
        if step.target == cli.FOCUSED and step.action not in ("type", "press"):
            raise UsageError(f"@focused is a target for type, not for {step.action}")
        if step.action == "press":
            step.key = normalize_key(step.key or "", step.modifiers)
    async with acquire(ctx, session_id) as live:
        before = await live.page.url()
        started = anyio.current_time()
        deadline = started + STEPS_TIMEOUT
        baseline = await page_digest(live)
        watch(live.page)
        fail = partial(step_failure, live, before, baseline)
        for index, step in enumerate(todo):
            try:
                if index:
                    with anyio.CancelScope(deadline=deadline):
                        await wait_for_load(live.page)
                    if anyio.current_time() >= deadline:
                        exc = TimeoutError(
                            f"the call reached {STEPS_TIMEOUT:.0f} s, the limit of one "
                            "call, before this step started"
                        )
                        hint = "see what the page shows below, then send what is left in another call"
                        return await fail(exc, index, steps, hint)
                    started = anyio.current_time()
                now = await page_digest(live) if index else baseline
                limit = min(timeout, round(deadline - started, 1))
                css, point, popup_found = await wait_until_ready(
                    live, step, started, limit
                )
                left = max(1.0, started + limit - anyio.current_time())
                last = await page_digest(live)
                if popup_found and now == baseline:
                    baseline = last._replace(tabs=baseline.tabs)
                await run_step(live.page, step, css, point, left)
                if "click" in step.action and await click_lost(live, step.target, last):
                    left = max(1.0, round(started + limit - anyio.current_time(), 1))
                    css, point, _ = await wait_until_ready(
                        live, step, anyio.current_time(), left, css
                    )
                    await run_step(live.page, step, css, point, left)
                    if await click_lost(live, step.target, last):
                        raise ValueError(
                            f"another element came over {step.target} twice as the mouse "
                            "moved, it was not clicked: see what the page shows"
                        )
            except Exception as exc:
                return await fail(exc, index, steps)
        extra = {"steps": len(todo)} if steps else {}
        if live.solving:
            await solve_captcha(live, deadline)
        return await action_result(
            live,
            before,
            want_snapshot=snapshot,
            baseline=baseline,
            before_input=last,
            **extra,
        )


@tool("Wait for the page", READ_ONLY)
async def surfsky_wait(
    ctx: Context,
    session_id: SessionId = None,
    selector: Annotated[
        str | None,
        Field(
            description="Element to wait for: a CSS selector (also for elements that do not exist yet), or @N "
            "or text=words, which must resolve now."
        ),
    ] = None,
    gone: Annotated[
        bool,
        Field(description="With selector: wait until it is absent or has no layout box."),
    ] = False,
    url_contains: Annotated[
        str | None, Field(description="Substring the page URL must contain.")
    ] = None,
    text: Annotated[
        str | None, Field(description="String the page's visible text must contain.")
    ] = None,
    seconds: Annotated[
        float | None,
        Field(gt=0, description="Fixed sleep in seconds, after the other conditions."),
    ] = None,
    timeout: Annotated[
        float, Field(gt=0, description="Seconds allowed per condition (default 30).")
    ] = NAV_TIMEOUT,
) -> CallToolResult:
    """Wait until the active tab meets a condition, then return its url and title. Use it
    for content that loads after an action or after a domcontentloaded navigation;
    actions settle on their own, so do not wait after every step. Several conditions
    are waited one after another, each with the full timeout; one not met in time fails
    with a timeout error and leaves the page as it is. For a condition only script can
    check, use surfsky_evaluate with an async function that polls.
    """
    if not any([selector, url_contains, text, seconds]):
        raise UsageError("pass selector, url_contains, text or seconds")
    async with acquire(ctx, session_id) as live:
        page = live.page
        missing = ""
        try:
            if selector:
                missing = f"{selector!r} was not {'gone' if gone else 'visible'}"
                css = await resolve_selector(live, selector)
                if gone:
                    await page.wait_for_function(GONE, css, timeout=timeout)
                else:
                    await page.wait_for_selector(css, timeout=timeout)
            if url_contains:
                missing = f"the address did not contain {url_contains!r}"
                await page.wait_for_url(url_contains, timeout=timeout)
            if text:
                missing = f"the page did not show {text!r}"
                await page.wait_for_function(HAS_TEXT, text, timeout=timeout)
        except BrowserTimeoutError:
            raise TimeoutError(f"{missing} within {timeout:g} s") from None
        if seconds:
            await anyio.sleep(seconds)
        header, page_data = await page_state(live)
        return result(header, page_data)


def find_tab(live: BrowserSession, which: str) -> Page:
    """A number from the last `list`, or a target id prefix from the live tabs."""
    pages = live.browser.pages
    if which.isdigit() and len(which) <= 2:
        order = live.state.get("tabs") or [page.target_id for page in pages]
        index = int(which)
        if index < len(order):
            for page in pages:
                if page.target_id == order[index]:
                    return page
        raise UsageError(f"no tab {which}; call surfsky_tab list")
    for page in pages:
        if page.target_id.startswith(which):
            return page
    raise UsageError(f"no tab {which!r}; call surfsky_tab list")


@tool("Manage tabs", ACTING)
async def surfsky_tab(
    ctx: Context,
    action: Annotated[
        Literal["list", "new", "switch", "close"],
        Field(
            description="list; new (optionally at url); switch (tab); close (tab, default the active one)."
        ),
    ],
    session_id: SessionId = None,
    tab: Annotated[
        str | None,
        Field(
            description="Tab for switch or close: its index from the last list, or its id (a prefix is enough)."
        ),
    ] = None,
    url: Annotated[
        str | None,
        Field(description="For new: URL to open in the new tab."),
    ] = None,
) -> CallToolResult:
    """Manage the tabs of a session: list (index, id, url, title, active), new (opens a tab
    and makes it active), switch, close. Switch to the new_tab an action's result names: a
    popup or a target=_blank link. Refs belong to a tab: take surfsky_snapshot after
    switching. The session's first tab cannot be closed; navigate it instead. The cloud
    allows five tabs per session.
    """
    async with acquire(ctx, session_id) as live:
        browser = live.browser
        if action == "list":
            rows = []
            for index, page in enumerate(browser.pages):
                rows.append(
                    {
                        "index": index,
                        "id": page.target_id[:8],
                        "active": page is live.page,
                        "url": await page.url(),
                        "title": await page.title(),
                    }
                )
            live.state["tabs"] = [page.target_id for page in browser.pages]
            return result({"session_id": live.id, "count": len(rows)}, rows)
        if action == "new":
            page = await browser.new_page()
            await auto_solve(page)
            if url:
                await page.goto(with_scheme(url))
            live.page, live.state["target_id"] = page, page.target_id
            if url:
                await close_cookie_banner(live)
            header, page_data = await page_state(live, tab=page.target_id[:8])
            return result(header, page_data)
        if action == "switch":
            page = find_tab(live, require(tab, action, "tab"))
            await page.bring_to_front()  # a hidden tab's screenshot hangs
            await auto_solve(page)
            live.page, live.state["target_id"] = page, page.target_id
            header, page_data = await page_state(live, tab=page.target_id[:8])
            return result(header, page_data)
        page = find_tab(live, tab) if tab else live.page
        if page.target_id == browser.target_id:
            raise UsageError(
                "the session's first tab stays open; navigate it, or close the other tabs"
            )
        await page.close()
        if live.page is page:
            live.page, live.state["target_id"] = browser, None
        return result({"session_id": live.id, "closed": page.target_id[:8]})


# the one-call path is worth its definition in every conversation; the rest load on demand
@tool("Scrape a URL", READ_ONLY, meta={"anthropic/alwaysLoad": True})
async def surfsky_scrape(
    ctx: Context,
    url: Annotated[
        str,
        Field(description="URL to fetch; https:// is added when missing."),
    ],
    formats: Annotated[
        list[Literal["markdown", "html", "links", "screenshot"]] | None,
        Field(
            description="Any of markdown, html, links, screenshot. Default: markdown; add screenshot only "
            "when the user asks for an image (viewport JPEG)."
        ),
    ] = None,
    only_main_content: OnlyMain = False,
    wait_for: Annotated[
        str | None,
        Field(
            description="CSS selector to wait for before reading, for content that appears after load."
        ),
    ] = None,
    wait_until: ScrapeWaitUntil = None,
    timeout: NavTimeout = NAV_TIMEOUT,
    max_chars: MaxChars = DEFAULT_MAX_CHARS,
    profile_uuid: ProfileUuid = None,
    proxy: Proxy = None,
    country: Country = None,
    region: Region = None,
    city: City = None,
    os: OS = None,
    block_resources: Blocked = None,
) -> CallToolResult:
    """Fetch one URL and return it as markdown (default), cleaned html or links, with the
    final url, HTTP status and title. Use it whenever you
    only need to read a page: the Scraping API serves it from a browser started for the
    request or shared with your other scrapes, picks the proxy, passes challenge pages and
    captchas, and leaves no session to stop. A proxy kind, country, region or city set
    that proxy. profile_uuid, os or a proxy URL start a throwaway browser for this call
    instead: slower, so pass them only when needed. For a page that needs clicks, a
    form or an interactive login, use surfsky_navigate and surfsky_act. A 200 with a
    short page may be a challenge page: read the content before trusting it. Text
    longer than max_chars is cut with a marker. Each call is billed.
    """
    if profile_uuid and os:
        raise UsageError("a profile owns its fingerprint: drop os, or drop profile_uuid")
    wanted = list(formats or ["markdown"])
    options = session_options(
        proxy, country, region, city, os, None, None, block_resources
    )
    client = get_registry(ctx).client()
    text_formats = [name for name in wanted if name != "screenshot"]
    api_proxy = options.get("proxy")
    own_browser = (
        profile_uuid
        or isinstance(api_proxy, str)
        or options.keys() - {"block_resources", "proxy"}
    )
    if not own_browser:
        scraped = await client.scrape(
            with_scheme(url),
            formats=cast(Any, wanted),
            only_main_content=only_main_content,
            screenshot_options=ScreenshotOptions(
                full_page=False, format="jpeg", quality=60
            ),
            wait_until=wait_until,
            wait_for=wait_for,
            timeout=int(timeout * 1000),
            block_resources=block_resources,
            proxy=api_proxy,
        )
        built: dict[str, Any] = {
            "url": scraped.final_url or scraped.url,
            "status": scraped.status,
            "title": scraped.title,
            "markdown": scraped.markdown,
            "html": scraped.content,
            "links": scraped.links,
        }
        built = {name: value for name, value in built.items() if value is not None}
        image = base64.b64decode(scraped.screenshot) if scraped.screenshot else None
        served = scraped.proxy
        served_by = served and " ".join(
            filter(None, (served.type, served.country, served.region, served.city))
        )
        challenge = scraped.challenge
        note = None
        if challenge:
            note = (
                f"{challenge.kind} met, {'solved' if challenge.solved else 'not solved'}"
            )
        content_type = scraped.content_type
    else:
        # The SDK stops the session on exit and shields that stop from cancellation.
        async with client.browser(profile_uuid=profile_uuid, **options) as browser:
            before = await browser.url()
            state = wait_until or "load"
            nav = browser.goto(with_scheme(url), wait_until=state, timeout=timeout)
            note = await navigate(browser, nav, state, before)
            if wait_for:
                await browser.wait_for_selector(wait_for, timeout=timeout)
            data: dict[str, Any] = {
                "url": await browser.url(),
                "status": await browser.status(),
                "title": await browser.title(),
                "raw_html": await browser.content(),
            }
            content_type = await browser.evaluate("document.contentType")
            image = (
                await browser.screenshot(format="jpeg", quality=60)
                if "screenshot" in wanted
                else None
            )
        built = await anyio.to_thread.run_sync(
            lambda: build(data, text_formats, main_content=only_main_content)
        )
        served_by = None
    pdf = pdf_note(content_type)
    header: dict[str, Any] = {
        "url": built.get("url"),
        "status": built.get("status"),
        "proxy": served_by,
        "note": join_notes(note, pdf),
    }
    page: dict[str, Any] = {"title": built.get("title")}
    parts: list[str] = []
    cut: list[str] = []
    for name in ("markdown", "html", "links"):
        if name not in built:
            continue
        content = "\n".join(built[name]) if name == "links" else built[name]
        shown, truncated = truncate(content, max_chars)
        if truncated:
            cut.append(name)
        parts.append(shown if len(text_formats) == 1 else f"## {name}\n{shown}")
    if cut:
        header["truncated"] = cut
    body = "\n\n".join(parts)
    return result(header, page, body=body, image=image, image_format="jpeg")
