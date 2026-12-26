import random
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any, NamedTuple

import anyio
from surfsky import Page

from .actionability import DOM_HELPERS, turn_wheel

HELPERS = (
    DOM_HELPERS
    + r"""
  const CLOSE_WORDS = 'close|dismiss|schließen|fermer|cerrar|chiudi|sluiten|zamknij|zavřít|bezárás|fechar|закрыть|[x×✕✖╳⨯]';
  // "Close cookie notice", not "Close position"
  const CLOSABLE = 'cookies?|consent|privacy|preferences|settings|dialog|modal|pop[ -]?up|window|overlay|banner|message|notice|notification|panel';
  const closePattern = things => `${CLOSE_WORDS}|(?:close|dismiss) (?!and |& )(?:.{0,30} )?(?:${things})`;
  const CLOSE = new RegExp(`^(?:${closePattern(CLOSABLE)})$`, 'i');
  const COOKIES = /cookie|kakor|informasjonskaps|eväste|piškot|ciastecz|sütik|куки/i;
  const BUTTONS = ':is(button, a, [role=button], input[type=button], input[type=submit])'
    + ':not(:disabled, [role=switch], [role=checkbox], [role=tab], [aria-expanded])';
  const roots = [document];
  for (const root of roots) for (const el of root.querySelectorAll('*')) if (el.shadowRoot) roots.push(el.shadowRoot);
  const queryAll = css => roots.flatMap(root => [...root.querySelectorAll(css)]);
  const visible = el => {
    const box = el.getBoundingClientRect(), style = getComputedStyle(el);
    return box.width > 0 && box.height > 0 && style.visibility !== 'hidden' && style.opacity !== '0';
  };
  const centre = el => centreOf(el.getBoundingClientRect());
  const selfAndAncestors = (el, test) => {
    const found = [];
    for (; el && el !== document.body && el !== html; el = parent(el)) if (test(el)) found.push(el);
    return found;
  };
  const layerOf = el => selfAndAncestors(el, isFloating).at(-1);
  const oneLine = words => (words || '').replace(/\s+/g, ' ').trim();
  const slottedText = el => {
    const {host} = el.getRootNode();
    return host?.shadowRoot.querySelectorAll('button, a').length === 1 ? host.innerText : '';
  };
  const visibleText = el => oneLine(matches(el, 'input') ? el.value : el.innerText || (el.ariaLabel || el.title ? '' : slottedText(el))), labelOf = el => oneLine(el.getAttribute('aria-label') || el.title);
  const textOf = box => roots.slice(1).filter(root => within(root.host, box))
    .flatMap(root => [...root.children]).concat(box).map(el => el.innerText || '').join(' ');
  const textWithoutLinks = box => queryAll('a[href]').filter(link => link.innerText && within(link, box))
    .reduce((words, link) => words.replaceAll(link.innerText, ''), textOf(box));
  const mentionsCookies = box => COOKIES.test(textOf(box)) && COOKIES.test(textWithoutLinks(box));

  const targetEl = overTarget && globalThis.__surfskyTarget, targetLayers = selfAndAncestors(targetEl, isFloating);
  const layerAt = point => {
    const top = elementAt(point), box = layerOf(top);
    return targetLayers.includes(box) ? selfAndAncestors(top, one => isDialog(one) && !targetLayers.includes(one)).at(-1) : box;
  };
  const layersOver = el => {
    const {clientWidth: width, clientHeight: height} = scroller;
    const [x, y] = centre(el), inView = [Math.min(Math.max(x, 1), width - 2), Math.min(Math.max(y, 1), height - 2)];
    const cover = layerAt(inView);
    if (!cover) return [];
    const box = cover.getBoundingClientRect();
    const fillsWindow = matches(cover, ':modal, [aria-modal=true]') || (box.width > width - 20 && box.height > height - 20);  // less a scrollbar
    if (!fillsWindow) return x === inView[0] && y === inView[1] ? [cover] : [];
    const middle = layerAt([width / 2, height / 2]);
    if (middle && middle !== cover) return [cover, middle];
    return visibleText(cover) ? [cover] : [cover, ...queryAll(DIALOGS).filter(one => !targetLayers.includes(one))];
  };
  const coveringLayers = targetEl ? layersOver(targetEl) : [], coversTarget = el => coveringLayers.some(box => within(el, box));
  const describe = (el, action, engine) => {
    const [x, y] = centre(el), {width, height} = el.getBoundingClientRect();
    globalThis.__surfskyBanner = selfAndAncestors(el, isFloating)[0] ?? el;
    return {action, engine, x, y, width, height, wheel: wheelFor(el), covers: coversTarget(el)};
  };
"""
)

# Selectors as in the rules of DuckDuckGo autoconsent
FIND_BANNER = (
    r"""(inFrame, overTarget) => {"""
    + HELPERS
    + r"""
  // refuse, close, settings, save
  const ENGINES = [
    ['onetrust', '#onetrust-reject-all-handler, .ot-pc-refuse-all-handler, #onetrust-banner-sdk .js-reject-cookies', '#onetrust-banner-sdk .onetrust-close-btn-handler', '#onetrust-pc-btn-handler', '.save-preference-btn-handler'],
    ['google', '.fc-cta-do-not-consent', '.fc-consent-root .fc-close', '.fc-cta-manage-options', '.fc-confirm-choices'],
    ['consentmanager', '.cmpboxbtnno', '#cmpbox .cmpclose a', '.cmpboxbtncustom', '.cmpboxbtnyescustomchoices, .cmpboxbtnsave'],
    ['cookiebot', '#CybotCookiebotDialogBodyLevelButtonLevelOptinDeclineAll, #CybotCookiebotDialogBodyButtonDecline', '#CybotCookiebotBannerCloseButtonE2E, .CybotCookiebotBannerCloseButton', null, '#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowallSelection'],
    ['didomi', '#didomi-notice-disagree-button, .didomi-continue-without-agreeing', '#didomi-notice .didomi-dismiss-button'],
    ['sourcepoint', '.sp_choice_type_13, .sp_choice_type_REJECT_ALL', '.sp_choice_type_15, .message-close-button', '.sp_choice_type_12', '.sp_choice_type_SAVE_AND_EXIT'],
    ['usercentrics', '[data-testid=uc-deny-all-button], [data-action-type=deny]', null, null, '[data-testid=uc-ccpa-button], [data-action=consent][data-action-type=save]'],
    ['quantcast', '#disagree-btn:not([disabled])', '.qc-cmp2-close-icon', '.qc-cmp2-summary-buttons button[mode=secondary]'],
    ['cookieyes', '[data-cky-tag=reject-button], #cky-btn-reject', '[data-cky-tag=close-button]', '[data-cky-tag=settings-button]', '[data-cky-tag=detail-save-button]'],
    ['osano', '.osano-cm-denyAll, .osano-cm-deny', '.osano-cm-dialog__close'],
    ['civic', '.ccc-reject-button, #ccc-notify-reject', '#ccc-close'],
    ['trustarc', '#truste-consent-required, .truste_popframe a.required'],
    ['cookie-script', '#cookiescript_reject', '#cookiescript_close'],
    ['cookieconsent', '.cm__btn[data-role=necessary], .cc-window .cc-deny', '.cc-window .cc-close, .cc-type-info .cc-dismiss'],
    ['complianz', '.cmplz-cookiebanner .cmplz-deny', '.cmplz-cookiebanner .cmplz-close'],
    ['iubenda', '.iubenda-cs-reject-btn', '.iubenda-cs-close-btn'],
    ['borlabs', '.brlbs-btn-accept-only-essential, a[data-cookie-refuse]'],
    ['shopify', '#shopify-pc__banner__btn-decline'],
    ['ccm19', '#ccm-widget .ccm--decline-cookies'],
    ['klaro', '.klaro .cn-decline'],
    ['termly', '[data-tid=banner-decline]', '#termly-code-snippet-support [class*=closeButton]'],
    ['hubspot', '#hs-eu-decline-button'],
    ['cookiefirst', 'button[data-cookiefirst-action=reject]'],
  ];
  const REFUSE = new RegExp('^(?:' + [
    '(?:no,? )?(?:i )?(?:reject|decline|refuse|deny|disagree)(?: all| everything)?(?: (?:optional|additional|unnecessary|non-?essential|analytics|tracking|other))?',
    '(?:do not|don.t) (?:accept|consent|agree|allow)', 'continue without (?:accepting|agreeing|consent(?:ing)?)',
    '(?:use |accept |allow )?(?:only )?(?:strictly )?(?:necessary|essential|required)(?: cookies)?(?: only)?',
    '(?:alles? |alle cookies |optionale )?(?:cookies )?ablehnen', '(?:weiter|fortfahren) ohne (?:einwilligung|zustimmung|zu akzeptieren)',
    'nur (?:technisch )?(?:notwendige|erforderliche|essenzielle)[a-z]*(?: cookies)?(?: (?:zulassen|akzeptieren|erlauben|verwenden))?',
    '(?:tout |je )?refuse[rz]?(?: tout| tous)?', 'continuer sans accepter', 'je n.accepte (?:rien|pas)',
    'rechazar(?: tod[oa]s?)?', '(?:solo|sólo) (?:necesarias|esenciales)',
    'rifiuta(?: tutt[oi])?', 'continua senza accettare',
    '(?:alles )?weigeren', 'weiger(?: alles?)?', '(?:alleen )?noodzakelijke', 'rejeitar(?: tudo| todos)?',
    'odrzuć(?: wszystkie| wszystko)?', 'odmítnout(?: vše| všechny)?', 'zavrni(?: vse)?', 'ne strinjam se',
    '(?:az összes |mindet |összes )?elutasít(?:ása|om)?', 'nem fogadom el', 'отклонить(?: все)?', 'только необходимые',
    'respinge(?: tot| toate)?', 'refuz[ăa]?(?: tot| toate)?', 'απόρριψη(?: όλων)?', 'μόνο (?:τα )?απαραίτητα',
    'odbij(?: sve)?', 'odmietnuť(?: všetk[oy])?', 'отхвърл(?:яне|и)(?: на)?(?: всички)?', 'atmesti(?: visus)?', 'noraidīt(?: vis[ua]s)?', 'keeldu(?: kõigist)?',
    '(?:neka|avvisa|avböj|afvis|avvis|avslå)(?: alla| alle)?', 'hylkää(?: kaikki)?', '(?:hyväksy |salli )?vain välttämättömät',
    '(?:tillåt |acceptera |godkänn |tillad |accepter |godta |tillat )?(?:endast |bara |enbart |kun |bare )?(?:nödvändiga|nødvendige)',
  ].join('|') + `)(?: (?:the |les |las |los |os |i |alle )?(?:cookies?|pliki cookie|kakor|informasjonskapsler|evästeet))?(?: (?:and|und|et|y|e|en|i|a|és|и) (?:${CLOSE_WORDS}))?[ .!→>]*$`, 'i');
  const wordPattern = list => new RegExp(`(?<!\\p{L})(?:${list.join('|')})`, 'iu');
  const ACCEPT = wordPattern([
    'accept', 'agree(?!ment)', 'allow', 'enable all', 'yes(?!\\p{L})', '(?<=^|^i )consent(?=$| to | and | all)',
    'akzept', 'zustimm', 'stimme zu', 'erlaub', 'zulass', 'einverstanden', 'annehm', 'autoris', 'acept', 'permit',
    'accett', 'acconsent', 'toestaan', 'akkoord', 'akcept', 'zaakcept', 'zgadzam', 'zezw', 'přij', 'souhlas', 'povol',
    'elfogad', 'engedély', 'aceit', 'concord', 'sprejm', 'strinjam', 'dovol', 'tillåt', 'godkän', 'godkend', 'tillad', 'tillat', 'godta', 'hyväksy', 'salli', 'приня', 'приним', 'соглас', 'разреш',
  ]);
  const LIMIT = wordPattern([
    '(?:not|don.t|only|without|nur|nicht|ohne|sans|solo|sólo|sin|senza|alleen|niet|zonder|tylko|nie|bez|jen|csak|endast|bara|bare|enbart|kun|vain|rien|pas|só|sem|samo|ne|nem|не|только|без)(?!\\p{L})',
    'cho(?:ice|ose|sen)', 'selec', 'sélec', 'seleç', 'selez', 'auswahl', 'ausgew', 'wybran', 'vybran', 'výběr', 'kivál', 'kijel', 'выбран',
    'neces', 'nécess', 'essen', 'esen', 'required', 'notwend', 'erforder', 'noodzak', 'nödv', 'nødv', 'välttäm', 'niezb', 'nezbyt', 'nujn', 'необход',
  ]);
  const PAID = /abbonat|abonn|\babo\b|subscri|suscr|\bpay\b|pagar|bezahl|premium/i;
  const captionOf = el => visibleText(el) || labelOf(el);
  const isCloseButton = el => !opensLink(el) && (CLOSE.test(captionOf(el)) || CLOSE.test(labelOf(el)));
  const CATEGORY = /^(?:strictly |strikt |technisch )?(?:necessary|essential|required|notwendige|erforderliche|essenzielle|noodzakelijke|nödvändiga|nødvendige)(?: cookies| kakor)?$/i;
  const isAcceptButton = el => {
    const caption = visibleText(el).length > 1 ? visibleText(el) : captionOf(el) + ' ' + labelOf(el);
    return ACCEPT.test(caption) && !LIMIT.test(caption) && !REFUSE.test(caption);
  };

  const isReachable = el => {
    const top = elementAt(centre(el));
    return !top || within(top, el) || within(el, top) || !!wheelFor(el);
  };
  const canPress = el => !PAID.test(captionOf(el)) && !isAcceptButton(el) && isReachable(el)
    && !(targetLayers.length && [isFloating, isDialog].some(test => targetLayers.includes(selfAndAncestors(el, test)[0])));
  const buttons = queryAll(BUTTONS).filter(visible), pressable = buttons.filter(canPress);
  const PRIVACY = /privacy|privatsph|datenschutz|vie privée|confidentialit|privacidad|prywatno|soukrom|integritet/i;
  const mentionsPrivacy = box => COOKIES.test(textOf(box)) && PRIVACY.test(textWithoutLinks(box))
    && buttons.some(el => within(el, box) && isAcceptButton(el));
  // in an app that only mentions cookies "Decline" can belong to something else
  const bannerOf = el => {
    const outer = layerOf(el) ?? (inFrame ? document.body : null);
    if (!outer || COOKIES.test(captionOf(el))) return outer;
    const box = selfAndAncestors(parent(el), one => within(one, outer)).concat(outer).find(one => mentionsCookies(one) || mentionsPrivacy(one));
    if (!box || box.querySelector('main, nav, [role=main], [role=navigation]')) return null;
    return buttons.filter(one => !matches(one, 'a') && within(one, box)).length > 10 ? null : box;
  };
  const chooseButton = (box, engine) => {
    const candidates = pressable.filter(el => (REFUSE.test(captionOf(el)) || isCloseButton(el)) && (box ? within(el, box) : bannerOf(el)));
    const refusals = candidates.filter(el => REFUSE.test(captionOf(el))), close = candidates.find(isCloseButton);
    const refuse = refusals.find(el => !CATEGORY.test(captionOf(el))) ?? refusals[0];
    return refuse ? describe(refuse, 'refuse', engine) : close ? describe(close, 'close', engine) : null;
  };
  const COMMON = '[data-action-type], #disagree-btn, .message-close-button';
  let settings = null;
  for (const [engine, ...columns] of ENGINES) {
    const [refuse, close, more, save] = columns.map(css => css && queryAll(css).find(el => visible(el) && canPress(el)
      && (inFrame || !matches(el, COMMON) || layerOf(el))));
    if (refuse) return describe(refuse, 'refuse', engine);
    if (save) return describe(save, 'save', engine);
    if (close) return chooseButton(layerOf(close), engine) ?? describe(close, 'close', engine);
    if (more) settings ??= describe(more, 'settings', engine);
  }
  const paid = buttons.find(el => PAID.test(captionOf(el))
    && (REFUSE.test(captionOf(el).split(/ (?:and|e|et|und|y|&) /i)[0]) || /\bpur\b/i.test(captionOf(el)))
    && (inFrame || (layerOf(el) && mentionsCookies(layerOf(el)))));
  if (paid) return {action: null, engine: null, covers: coversTarget(paid)};
  const found = chooseButton(null, null) ?? settings;
  if (found || inFrame) return found;
  const frames = [...document.querySelectorAll('iframe')].filter(el => visible(el) && layerOf(el) && isReachable(el)).map(el => {
    const box = el.getBoundingClientRect();
    return {src: el.src, x: box.x + el.clientLeft, y: box.y + el.clientTop, width: box.width, height: box.height, covers: coversTarget(el)};
  }).filter(frame => frame.width > 200 && frame.height > 80);
  if (!frames.length) return null;
  globalThis.__surfskyBanner = null;
  return {frames};
}"""
)

FIND_POPUP = (
    r"""overTarget => {"""
    + HELPERS
    + r"""
  // "Close this window", not "Close account"
  const POPUPS = 'dialog|modal|pop[ -]?up|window|overlay|banner|ad', ICONS = `${POPUPS}|message|notice|notification|form|panel|newsletter|sign[ -]?in|sign[ -]?up|login`;
  const CLOSE_POPUP = new RegExp(`^(?:${closePattern(POPUPS)})$`, 'i'), CLOSE_ICON = new RegExp(`^(?:${closePattern(ICONS)}|dismiss (?!and |& ).{0,40})$`, 'i');
  const isClickable = el => matches(el, BUTTONS) ? !opensLink(el)
    : !el.childElementCount && getComputedStyle(el).cursor === 'pointer' && !selfAndAncestors(el, one => matches(one, BUTTONS)).length;
  const closesPopup = el => {
    const words = visibleText(el).replace(/^[×✕✖╳⨯] ?| ?[×✕✖╳⨯]$/g, '');
    return words.length > 1 ? CLOSE_POPUP.test(words) : CLOSE_ICON.test(labelOf(el) || visibleText(el));
  };
  for (const box of coveringLayers.filter(one => !mentionsCookies(one))) {
    const candidates = queryAll('*').filter(el => within(el, box) && visible(el) && isClickable(el) && closesPopup(el)
      && within(elementAt(centre(el)), el));
    // one × of several may take an item off a list
    const button = candidates.find(el => labelOf(el) || visibleText(el).length > 1) ?? (candidates.length === 1 ? candidates[0] : null);
    if (!button) continue;
    const again = button === globalThis.__surfskyClose;
    globalThis.__surfskyClose = button;
    return {...describe(button, 'close', null), again};
  }
  return null;
}"""
)
BANNER_SHOWN = (
    "(x, y) => {"
    + DOM_HELPERS
    + """
  const banner = globalThis.__surfskyBanner, top = elementAt([x, y]);
  if (!top) return false;
  return banner ? banner.isConnected && within(top, banner) : matches(top, FRAMES);
}"""
)
MAX_PRESSES = 5


class PopupResult(NamedTuple):
    closed: bool
    note: str
    covers: bool = False


async def find_banner(page: Page, over_target: bool = False) -> dict[str, Any] | None:
    found = await page.evaluate(FIND_BANNER, False, over_target)
    if not found or "frames" not in found:
        return found
    frames = [(await page.send("Page.getFrameTree"))["frameTree"]]
    for node in frames:
        frames.extend(node.get("childFrames") or [])
    for frame in found["frames"]:
        for node in frames[1:]:
            if node["frame"]["url"].split("#")[0] != frame["src"].split("#")[0]:
                continue
            world = await page.send(
                "Page.createIsolatedWorld", {"frameId": node["frame"]["id"]}
            )
            reply = await page.send(
                "Runtime.evaluate",
                {
                    "expression": f"({FIND_BANNER})(true)",
                    "returnByValue": True,
                    "contextId": world["executionContextId"],
                },
            )
            if inner := reply["result"].get("value"):
                inner["covers"] = frame["covers"]
                if inner["action"]:
                    inner["x"] += frame["x"]
                    inner["y"] += frame["y"]
                    if not inner["wheel"] and not await page.evaluate(
                        BANNER_SHOWN, inner["x"], inner["y"]
                    ):
                        continue
                    if wheel := inner["wheel"]:
                        x, y = wheel["mouse"]
                        wheel["mouse"] = [x + frame["x"], y + frame["y"]]
                return inner
    return None


def with_engine(note: str, button: dict[str, Any]) -> str:
    return f"{note} ({button['engine']})" if button["engine"] else note


def is_same_button(one: dict[str, Any], other: dict[str, Any] | None) -> bool:
    return other is not None and all(one[k] == other[k] for k in ("action", "engine"))


async def find_when_still(
    page: Page, find: Callable[[], Awaitable[dict[str, Any] | None]]
) -> dict[str, Any] | None:
    """The button once it stops moving."""
    found = await find()
    for _ in range(15):
        if not found or not found["action"]:
            return found
        if wheel := found["wheel"]:
            await turn_wheel(page, wheel, again=True)
        await anyio.sleep(0.15)
        now = await find()
        if (
            now
            and is_same_button(found, now)
            and not now["wheel"]
            and abs(now["x"] - found["x"]) + abs(now["y"] - found["y"]) < 1
        ):
            return now
        found = now
    return None if found and found.get("wheel") else found


async def press(page: Page, button: dict[str, Any]) -> None:
    """Click off the centre, with the spread of Human.click on a selector."""
    point = [
        middle + max(-0.3, min(0.3, random.gauss(0, min(0.15, 20 / size)))) * size
        for middle, size in (
            (button["x"], button["width"]),
            (button["y"], button["height"]),
        )
    ]
    await page.mouse.click(*point)


async def is_still_shown(page: Page, button: dict[str, Any]) -> bool:
    """Whether the banner is still there a second after the press."""
    for _ in range(5):
        if not await page.evaluate(BANNER_SHOWN, button["x"], button["y"]):
            return False
        await anyio.sleep(0.2)
    return True


async def refuse_cookies(
    page: Page, deadline: float, over_target: bool = False
) -> PopupResult | None:
    find = partial(find_banner, page, over_target)
    pressed: list[dict[str, Any]] = []
    with anyio.CancelScope(deadline=deadline):
        while found := await find_when_still(page, find):
            if not found["action"]:
                reason = "not closed: refusing it needs a paid subscription"
                return PopupResult(False, reason, found["covers"])
            tries = sum(is_same_button(found, one) for one in pressed)
            if tries == 2 or len(pressed) == MAX_PRESSES:
                return PopupResult(
                    False, with_engine("not closed", found), found["covers"]
                )
            pressed.append(found)
            await press(page, found)
            opened = found["action"] == "settings"
            for _ in range(25 if opened else 10):
                await anyio.sleep(0.2)
                now = await find()
                if not is_same_button(found, now) and (now or not opened):
                    break
        if not pressed:
            return None
        last = pressed[-1]
        if last["action"] == "settings" or await is_still_shown(page, last):
            return PopupResult(False, with_engine("not closed", last))
        actions = [one["action"] for one in pressed]
        note = (
            "refused"
            if "refuse" in actions
            else "closed with its default choices"
            if "save" in actions
            else "closed"
        )
        return PopupResult(True, with_engine(note, pressed[0]))
    if not pressed:
        return None
    return PopupResult(
        False, with_engine("not closed", pressed[-1]), pressed[-1]["covers"]
    )


async def close_popup(page: Page, deadline: float) -> PopupResult | None:
    find = partial(page.evaluate, FIND_POPUP, True)
    found = None
    with anyio.CancelScope(deadline=deadline):
        if not (found := await find_when_still(page, find)):
            return None
        await press(page, found)
        for _ in range(10):
            await anyio.sleep(0.2)
            now = await find()
            if not now or not now["again"]:
                return PopupResult(True, "closed")
    return PopupResult(False, "not closed") if found else None
