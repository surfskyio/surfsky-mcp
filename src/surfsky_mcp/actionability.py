import random
from contextlib import suppress
from typing import Any, Literal

import anyio
from surfsky import CDPError, Page, SurfskyError

from .output import UsageError

COUNT_MATCHES = "css => document.querySelectorAll(css).length"
PARSE_SELECTOR = "css => { document.createDocumentFragment().querySelector(css); }"
CLICK_MISSED = """() => {
  const missed = globalThis.__surfskyMissed?.();
  globalThis.__surfskyStopWatching?.();
  return missed;
}"""
# Chrome holds a script while a navigation waits for its response
EVALUATE_TIMEOUT = 0.5

DOM_HELPERS = r"""
  const DIALOGS = 'dialog[open], [role=dialog], [role=alertdialog], [aria-modal=true]';
  const FRAMES = 'iframe, frame, embed, object';
  const html = document.documentElement, scroller = document.scrollingElement ?? html;
  // a form's control named matches hides the form's own method
  const matches = (el, css) => Element.prototype.matches.call(el, css);
  const parent = el => el.assignedSlot || el.parentElement || el.getRootNode().host || null;
  const closest = (el, test) => { while (el && !test(el)) el = parent(el); return el; };
  const within = (el, box) => !!closest(el, one => one === box);
  const isDialog = el => matches(el, DIALOGS);
  const opensLink = el => !/^(?:#|javascript:|$)/i.test(el.getAttribute('href') ?? '');
  const isFloating = el => isDialog(el) || /fixed|sticky/.test(getComputedStyle(el).position);
  const centreOf = box => [box.x + box.width / 2, box.y + box.height / 2];
  const elementAt = ([x, y]) => {
    let el = document.elementFromPoint(x, y), inner;
    while ((inner = el?.shadowRoot?.elementFromPoint(x, y)) && inner !== el) el = inner;
    return el;
  };
  const intersect = (one, other) => {
    const x = Math.max(one.x, other.x), y = Math.max(one.y, other.y);
    const width = Math.min(one.x + one.width, other.x + other.width) - x;
    const height = Math.min(one.y + one.height, other.y + other.height) - y;
    return width > 0 && height > 0 ? {x, y, width, height} : null;
  };

  // the window scrolls as its html, or as the body when the html has no overflow of its own
  const root = getComputedStyle(html).overflowY === 'visible' && document.body ? document.body : html;
  const canScroll = (el, axis) => {
    if (el === document.body && el === root) return false;
    const overflow = getComputedStyle(el === html ? root : el)['overflow' + axis], box = el === html ? scroller : el;
    if (el === html ? /hidden|clip/.test(overflow) : !/auto|scroll/.test(overflow)) return false;
    return axis === 'X' ? box.scrollWidth > box.clientWidth : box.scrollHeight > box.clientHeight;
  };
  const scrollContainersOf = el => {
    const found = [];
    let {position} = getComputedStyle(el);
    for (let box = parent(el); box && position !== 'fixed'; box = parent(box)) {
      const own = getComputedStyle(box).position;
      if (position === 'absolute' && own === 'static' && box !== html) continue;
      position = own;
      if (canScroll(box, 'X') || canScroll(box, 'Y')) found.push(box);
    }
    return found;
  };
  const viewportOf = el => {
    if (el === html) return {x: 0, y: 0, width: scroller.clientWidth, height: scroller.clientHeight};
    const box = el.getBoundingClientRect();
    return {x: box.x + el.clientLeft, y: box.y + el.clientTop, width: el.clientWidth, height: el.clientHeight};
  };
  const wheelScrolls = (top, box, axis) =>
    !matches(top, FRAMES) && ([top, ...scrollContainersOf(top)].find(one => canScroll(one, axis)) ?? html) === box;
  const wheelFor = (el, whole, cover) => {
    let wanted = el;
    for (const box of scrollContainersOf(el)) {
      const view = viewportOf(box), at = wanted.getBoundingClientRect();
      const delta = (axis, start, size, from, length) => {
        const off = start + size / 2 - from - length / 2;
        if (cover) return Math.abs(off) > length / 4 && canScroll(box, axis) ? off : 0;
        const isShown = whole && size <= length ? start >= from - 1 && start + size <= from + length + 1
          : Math.abs(off) < length / 2;
        return isShown || !canScroll(box, axis) ? 0 : off;
      };
      const x = delta('X', at.x, at.width, view.x, view.width), y = delta('Y', at.y, at.height, view.y, view.height);
      if (!x && !y) continue;
      const usable = top => !!top && !(cover && within(top, cover)) && (!x || wheelScrolls(top, box, 'X')) && (!y || wheelScrolls(top, box, 'Y'));
      const area = intersect(view, viewportOf(html));
      for (let tries = 0; area && tries < 100; tries++) {
        const mouse = [area.x + area.width * (0.1 + 0.8 * Math.random()), area.y + area.height * (0.1 + 0.8 * Math.random())];
        if (!usable(elementAt(mouse))) continue;
        const hovered = [...document.querySelectorAll(':hover')].at(-1);
        return {x, y, mouse, inPlace: usable(hovered)};
      }
      wanted = box;
    }
    return null;
  };
"""

CHECK_TARGET = (
    r"""async (selector, action, again) => {"""
    + DOM_HELPERS
    + r"""
  const findInShadow = root => {
    for (const host of root.querySelectorAll('*')) {
      if (!host.shadowRoot) continue;
      const found = host.shadowRoot.querySelector(selector) ?? findInShadow(host.shadowRoot);
      if (found) return found;
    }
    return null;
  };
  const selected = document.querySelector(selector);
  const el = again ? globalThis.__surfskyTarget : selected ?? findInShadow(document);
  globalThis.__surfskyTarget = el;
  if (!el?.isConnected) return {state: 'absent'};
  if (action === 'select' && !matches(el, 'select')) return {state: 'no select'};
  if (['fill', 'type', 'select'].includes(action) && el.getRootNode() !== document) return {state: 'shadow'};
  if (action === 'select' && selected !== el) return {state: 'absent'};

  const CONTROLS = 'a, button, summary, [role=button]';
  const FIELDS = 'input:not([type=hidden]), select, textarea';
  const ANY_CONTROL = `${FIELDS}, ${CONTROLS}`;
  const before = el.getBoundingClientRect();
  if (!before.width || !before.height || getComputedStyle(el).visibility !== 'visible') return {state: 'hidden'};
  // a hidden tab draws no frames
  const nextFrame = start => new Promise(done => { start(done); setTimeout(done, 250); });
  const intersection = await nextFrame(done => new IntersectionObserver(([entry], observer) => {
    observer.disconnect();
    done(entry);
  }).observe(el));
  await nextFrame(done => setTimeout(requestAnimationFrame, 50, done));  // timers move elements in steps of 10 to 50 ms
  if (!el.isConnected) return {state: 'absent'};
  const box = el.getBoundingClientRect(), centre = centreOf(box);
  if (['x', 'y', 'width', 'height'].some(side => box[side] !== before[side])) {
    const endless = closest(el, one => one.getAnimations().some(a => a.effect?.getComputedTiming().endTime === Infinity));
    const [x, y] = centreOf(before);
    if (!endless || Math.hypot(centre[0] - x, centre[1] - y) >= 1) return {state: 'moving'};
  }

  const position = [box.x, box.y], wheel = wheelFor(el, action === 'scroll' || action === 'select');
  const visibleRect = intersect(box, intersection?.intersectionRect ?? viewportOf(html));
  if (action === 'scroll') return {state: visibleRect && !wheel ? 'ready' : 'outside', shown: !!visibleRect, position, wheel};
  const top = elementAt(centre), size = top?.getBoundingClientRect();
  const backdrop = top && size.width > scroller.clientWidth - 20 && size.height > scroller.clientHeight - 20  // less a scrollbar
    && [...document.querySelectorAll(DIALOGS)].some(one => one.getClientRects().length);
  const isInDialog = top => !!top && !within(el, top) && !!(backdrop || closest(top, one => isDialog(one) && !within(el, one)));
  const disabled = matches(el, ':disabled') || closest(el, one => matches(one, '[aria-disabled=true]'));
  const clicksThrough = getComputedStyle(el).pointerEvents === 'none';
  const inert = closest(el, one => matches(one, '[inert]')) || (matches(el, 'a, button, [role=button]') && clicksThrough);
  if ((disabled || (inert && top && !isInDialog(top))) && action !== 'hover') return {state: 'disabled', position, wheel};

  const labels = [...(el.labels ?? [])];
  const isFieldDecoration = top => {
    const fits = ({width, height}) => width <= 2 * Math.max(box.width, 300) && height <= 2 * Math.max(box.height, 30);
    const wrapper = matches(el, FIELDS) && closest(el, one => within(top, one));
    if (!wrapper || wrapper === html || wrapper === document.body) return false;
    for (let one = top; one !== wrapper; one = parent(one)) {
      if (isFloating(one) || matches(one, FRAMES) || !fits(one.getBoundingClientRect())) return false;
    }
    return (top !== wrapper || fits(top.getBoundingClientRect()))
      && wrapper.querySelectorAll(ANY_CONTROL).length === 1;
  };
  const inOtherLayer = one => !!closest(one, up => isFloating(up) && !within(el, up));
  const isAriaHiddenOverlay = control => {
    const own = control.getBoundingClientRect();
    return matches(control, '[aria-hidden=true]') && (matches(control, FIELDS) || !matches(el, CONTROLS)) && !inOtherLayer(control)
      && ['left', 'right', 'top', 'bottom'].every(side => Math.abs(own[side] - box[side]) <= 5);
  };
  const identity = one => JSON.stringify([one.tagName, one.id, one.innerText?.trim(), one.getAttribute('href'), {...one.dataset}]);
  const isSameButton = control => matches(control, CONTROLS) && identity(control) === identity(el)
    && (Object.keys(el.dataset).length > 0 || opensLink(el)) && !inOtherLayer(control);
  const isHit = (top, own) => {
    if (!top) return false;
    const control = closest(top, one => one === el || labels.includes(one) || matches(one, ANY_CONTROL));
    return control === el || labels.includes(control) || (!own && within(top, el))
      || (clicksThrough && within(el, top)) || isFieldDecoration(top) || (!!control && (isSameButton(control) || isAriaHiddenOverlay(control)));
  };
  const isHitAt = (point, own) => isHit(elementAt(point), own);
  const controlOf = one => closest(one, up => matches(up, ANY_CONTROL)), elControl = controlOf(parent(el)), elBox = box;
  const isHoverContent = top => {
    const box = parent(el);
    if (matches(el, CONTROLS) || !box || box === document.body || box === html || !within(top, box)) return false;
    if (controlOf(top) !== controlOf(box) || inOtherLayer(top)) return false;
    const sibling = closest(top, one => parent(one) === box), kind = one => `${one?.tagName} ${one?.getAttribute('role')}`;
    const now = el.getBoundingClientRect();
    return !!controlOf(box) || kind(sibling) !== kind(el) || !now.width || (now.x === elBox.x && now.y === elBox.y);
  };
  const caption = one => `${one.tagName} ${one.innerText?.trim() || one.ariaLabel}`, elCaption = caption(el);
  const isRedrawn = top => !!closest(top, one => caption(one) === elCaption);
  const isMissed = top => !isHit(top) && !(elControl?.isConnected && controlOf(top) === elControl)
    && !(el.isConnected ? isHoverContent(top) : isRedrawn(top));
  const block = event => {
    if (!event.isTrusted) return;
    event.preventDefault();
    event.stopImmediatePropagation();
  };
  const blockClick = press => {
    const types = ['pointerdown', 'mousedown', 'touchstart', 'pointerup', 'mouseup', 'touchend', 'click', 'dblclick'];
    const blocker = globalThis.__surfskyBlocker = new AbortController();
    setTimeout(() => blocker.abort(), 1000);
    for (const type of types) addEventListener(type, block, {capture: true, passive: false, signal: blocker.signal});
    block(press);
  };
  const watchClick = () => {
    const watch = globalThis.__surfskyWatch = new AbortController();
    const released = globalThis.__surfskyReleased = new AbortController();
    // a press into a frame sends no event here
    globalThis.__surfskyMissed = () => {
      const top = elementAt(centreOf(el.getBoundingClientRect()));
      return !watch.signal.aborted && el.isConnected && !!top && matches(top, FRAMES) && !isHit(top) && 'frame';
    };
    addEventListener('pointerdown', event => {
      if (!event.isTrusted) return;
      watch.abort();
      const missed = isMissed(event.composedPath()[0]);
      globalThis.__surfskyMissed = () => missed;
      if (missed) return blockClick(event);
      // a release over another element sends the click to a common ancestor
      addEventListener('click', click => {
        const [top] = click.composedPath();
        if (!click.isTrusted || !el.isConnected || !isMissed(top) || (within(el, top) && !matches(el, CONTROLS))) return;
        globalThis.__surfskyMissed = () => 'released';
        block(click);
      }, {capture: true, once: true, signal: released.signal});
    }, {capture: true, signal: watch.signal});
  };
  const stopWatching = () => {
    globalThis.__surfskyWatch?.abort();
    globalThis.__surfskyBlocker?.abort();
    globalThis.__surfskyReleased?.abort();
    globalThis.__surfskyMissed = null;
  };
  globalThis.__surfskyStopWatching = stopWatching;
  const CLICK_OFFSET = 2.1;  // px a press can land off its point
  const grid = ({x, y, width, height}) => {
    const pointsAlong = (start, length) => {
      const steps = Math.min(Math.max(Math.ceil(length / 8), 2), 32);
      return Array.from({length: steps + 1}, (_, step) => start + length * step / steps);
    };
    return pointsAlong(x, width).flatMap(px => pointsAlong(y, height).map(py => [px, py]));
  };
  // Human.click lands in the middle 80% of a box and hardly in its corners, selectOption in the middle 40%
  const clickRange = side => action === 'select' ? side * 0.4 + 2 * CLICK_OFFSET : Math.max(side * 0.8, 3);
  const width = clickRange(box.width), height = clickRange(box.height);
  const clickPoints = grid({x: centre[0] - width / 2, y: centre[1] - height / 2, width, height})
    .filter(([x, y]) => Math.hypot((x - centre[0]) / width, (y - centre[1]) / height) < 0.63);
  const corners = [[0, 0], [-1, -1], [1, -1], [-1, 1], [1, 1]].map(([x, y]) => [x * CLICK_OFFSET, y * CLICK_OFFSET]);
  const freePoint = (area, own) => {
    const [width, height] = [area.width, area.height].map(side => side - 2 * CLICK_OFFSET - 0.1);
    const inner = {x: area.x + CLICK_OFFSET, y: area.y + CLICK_OFFSET, width, height};
    if (width < 0 || height < 0) return null;
    const freePoints = grid(inner).filter(([x, y]) => corners.every(([dx, dy]) => isHitAt([x + dx, y + dy], own)));
    const [midX, midY] = [0, 1].map(axis => freePoints.reduce((sum, point) => sum + point[axis], 0) / freePoints.length);
    const off = ([x, y]) => Math.hypot(x - midX, y - midY);
    freePoints.sort((one, other) => off(one) - off(other));
    return freePoints[Math.floor(Math.random() * freePoints.length / 3)] ?? null;
  };
  const visibleParts = (rects, view) => rects.map(rect => view && intersect(rect, view)).filter(Boolean)
    .sort((one, other) => other.width * other.height - one.width * one.height);
  const areas = [...visibleParts([...el.getClientRects()], visibleRect),
    ...visibleParts(labels.flatMap(label => [...label.getClientRects()]), viewportOf(html))];
  stopWatching();
  if (/click/.test(action) && !matches(el, FRAMES)) watchClick();
  for (const own of matches(el, CONTROLS) ? [true, false] : [false]) {
    if (selected === el && clickPoints.every(point => isHitAt(point, own))) return {state: 'ready', position};
    if (action === 'select') continue;
    for (const area of areas) {
      const point = freePoint(area, own);
      if (point) return {state: 'ready', point, position};
    }
  }
  stopWatching();
  if (wheel || !top) return {state: 'outside', position, wheel};
  const [x, y] = centre;
  const inPlace = matches(el, 'input') || (visibleRect && x >= visibleRect.x && x < visibleRect.x + visibleRect.width && y >= visibleRect.y && y < visibleRect.y + visibleRect.height);
  if (top !== el && within(el, top)) return {state: inPlace ? 'ready' : 'outside', point: selected === el ? null : centre, position};

  const cover = elementAt([centre, ...clickPoints].find(point => !isHitAt(point) && elementAt(point)) ?? centre);
  const by = isInDialog(cover) ? 'a dialog' : matches(cover, FRAMES) ? 'a frame' : 'another element';
  const floating = closest(cover, one => /fixed|sticky/.test(getComputedStyle(one).position) && !within(el, one));
  return {state: 'covered', by, position, wheel: floating && wheelFor(el, false, floating)};
}"""
)


def raise_if_invalid(selector: str, exc: CDPError) -> None:
    if "SyntaxError" in str(exc):
        raise UsageError(
            f"{selector!r} is not a CSS selector: "
            "pass CSS, @N from surfsky_snapshot or text=words"
        ) from None


async def validate_selector(page: Page, css: str) -> None:
    with anyio.move_on_after(EVALUATE_TIMEOUT):
        try:
            await page.evaluate(PARSE_SELECTOR, css)
        except CDPError as exc:
            raise_if_invalid(css, exc)


async def count_matches(page: Page, css: str) -> int:
    with anyio.move_on_after(EVALUATE_TIMEOUT), suppress(SurfskyError):
        return await page.evaluate(COUNT_MATCHES, css)
    return 0


async def check_target(
    page: Page, css: str, action: str, again: bool = False
) -> dict[str, Any]:
    try:
        return await page.evaluate(CHECK_TARGET, css, action, again)
    except CDPError as exc:
        raise_if_invalid(css, exc)
        if "evaluate failed" in str(exc):
            raise
        return {"state": "absent"}  # the page is navigating


async def click_missed(page: Page) -> bool | Literal["released", "frame"]:
    """Whether the click missed, was "released" over another element or went into a "frame"."""
    with anyio.move_on_after(EVALUATE_TIMEOUT), suppress(SurfskyError):
        return await page.evaluate(CLICK_MISSED) or False
    return False


async def turn_wheel(page: Page, wheel: dict[str, Any], again: bool) -> None:
    if again or not wheel["inPlace"]:
        await page.mouse.move(*wheel["mouse"])
    await page.scroll(
        delta_x=wheel["x"], delta_y=wheel["y"], duration=random.uniform(0.5, 1)
    )
