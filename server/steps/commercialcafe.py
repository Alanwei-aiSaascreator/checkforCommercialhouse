"""步骤1（数据源）：CommercialCafe 出租房源采集（列表页 + 详情页）。

实测结构（Louisville, KY，2026-11）：
  * 列表页 /commercial-real-estate/us/<st>/<city>/?listingType=lease
    （带 for-lease 路径的 /commercial-real-estate/.../for-lease/ 会被 Cloudflare 拦）
  * 首次访问常拿到 "Just a moment..." 挑战页，等 5~15s 会自动放行（cookie 存 profile）
  * 卡片（详情链接 a[href*='/commercial-property/'] 的祖先容器）文案：
        One Oxmoor Place
        101 Bullitt Lane, Oxmoor, Louisville, KY
        Space Type | Office
        For Lease | $26.00/SF/YR
        3 spaces available / 2,933 - 4,836 SF
  * 详情页套间块：
        Suite 107 / Space Type / Office / Lease Rate / $26.00/SF/YR / Total Space / 4,836 SF
  * 经纪人：仅使用当前房源公开的联系人信息，只有询价表单时不填电话或邮箱。
"""
import re
from urllib.parse import unquote, urlsplit

from .. import browser
from .crexi import _plausible_rate
from .loopnet import monthly_price

_BASE = "https://www.commercialcafe.com"
DETAIL_IS_PRICE_SOURCE = True
# search_candidates 会上报 page_ok（请求页码是否等于页面上的当前页标记），
# pipeline 据此二分探测真实末页——越界页会被站点静默回落成第 1 页。
PAGE_OK_SIGNAL = True
# 列表页上「共 N 条」的估值不可信（实测报 1323 条≈44 页，实际只能翻到 16 页），
# 所以 pipeline 会二分探测真实末页再遍历。
PAGES_ESTIMATE_UNRELIABLE = True
_PROFILE = "chrome_profile_feeds"

_BLOCK_KEYWORDS = ("access denied", "are you a robot", "unusual traffic", "captcha",
                   "verify you are human", "too many requests", "security verification",
                   "performing security verification")

_CARDS_JS = r"""
() => {
    const out = [];
    const seen = new Set();
    for (const a of document.querySelectorAll("a[href*='/commercial-property/']")) {
        const href = a.href.split("?")[0];
        if (seen.has(href)) continue;
        seen.add(href);
        let el = a, best = "";
        for (let i = 0; i < 6 && el; i++) {
            el = el.parentElement;
            if (!el || [...el.querySelectorAll("a[href*='/commercial-property/']")]
                    .some(other => other.href.split("?")[0] !== href)) break;
            const t = el ? (el.innerText || "") : "";
            if (t.length > best.length && t.length < 700) best = t;
        }
        out.push({url: href, text: best.slice(0, 500)});
    }
    return out;
}
"""

_DETAIL_JS = r"""
() => {
    const root = document.querySelector("main") || document.body;
    const contacts = [];
    // 保持每位经纪人的姓名、公司、电话和邮箱在同一张卡内。
    const selector = '[itemtype$="/Person"], .broker, .agent, .contact-card, ' +
        '[class*="broker-card"], [class*="agent-card"], [class*="contact-person"], ' +
        '[class*="broker-info"], [class*="broker-contact"], [class*="contact-card"]';
    for (const card of root.querySelectorAll(selector)) {
        if (!card.getClientRects().length || card.closest('footer, nav, [class*="related"], [class*="similar"], [class*="nearby"]')) continue;
        const names = card.querySelectorAll('[itemprop="name"], .contact-name, .agent-name, .broker-name, [class$="__name"]');
        if (names.length !== 1) continue;
        const links = [...card.querySelectorAll('a[href^="mailto:" i],a[href^="tel:" i]')]
            .filter(a => a.getClientRects().length && !/[*•]|support|customer service/i.test(a.innerText))
            .map(a => a.getAttribute("href"));
        if (links.length) contacts.push({name: names[0].innerText, links});
    }
    return {body: root.innerText || "", contacts};
}
"""


def _city_path(city: str, state: str, base: str = "") -> str:
    c = re.sub(r"[^a-z0-9]+", "-", city.strip().lower()).strip("-")
    return f"{base or _BASE}/commercial-real-estate/us/{state.strip().lower()}/{c}/"


def _list_url(city: str, state: str, page: int, base: str = "",
              price_max: int = 0) -> str:
    """分页参数是 **Page（大写 P）**：?listingType=lease&Page=2。
    小写 page 无效，会永远返回第 1 页（实测翻页后内容完全一样）。

    站点自带的筛选条件可以直接拼进 URL（实测页面筛选栏会正确回显）：
      PropertyType=Office  → 筛选栏显示 "Office, Coworking"
      PriceMin/PriceMax + priceOption=FlatAmount → 筛选栏显示 "$0 - $2000"
    先用站点筛选把范围收窄，比抓全量回来再自己过滤干净得多。
    """
    url = _city_path(city, state, base)
    q = "?listingType=lease&PropertyType=Office"
    if price_max and int(price_max) > 0:
        q += f"&PriceMin=0&PriceMax={int(price_max)}&priceOption=FlatAmount"
    if page > 1:
        q += f"&Page={page}"
    return url + q


_PAGES_JS = r"""
() => {
    const nums = [...document.querySelectorAll("a[href]")]
        .map(a => a.getAttribute("href") || "")
        .map(h => { const m = /[?&]page=(\d+)/i.exec(h); return m ? +m[1] : 0; })
        .filter(n => n > 0);
    const body = document.body.innerText || "";
    let total = 0;
    // "1-30 of 459" 形式最准
    const rng = /([\d,]+)\s*[-–]\s*([\d,]+)\s*of\s*([\d,]+)/i.exec(body);
    if (rng) total = +rng[3].replace(/,/g, "");
    if (!total) {
        // "365 listings" / "459 Properties" / "128 results"：
        // 页面上可能同时有「30 results（本页条数）」和「459 listings（总数）」→ 取最大
        const all = [...body.matchAll(/([\d,]+)\s*(?:listings?|properties|results)\b/gi)]
            .map(m => +m[1].replace(/,/g, "")).filter(n => n > 0);
        if (all.length) total = Math.max(...all);
    }
    // 当前页标记：页码超出末页时站点会静默回落到第 1 页，
    // 只能靠它发现「请求第 26 页、实际给了第 1 页」。
    let current = 0;
    for (const sel of ['[aria-current=page]', '.pagination .active', '.page-item.active a']) {
        const el = document.querySelector(sel);
        if (!el) continue;
        const m = /(\d+)/.exec(el.innerText || "");
        if (m) { current = +m[1]; break; }
    }
    return {maxPage: nums.length ? Math.max(...nums) : 0, totalListings: total, current: current};
}
"""


_ADDR_RE = re.compile(r"^\d[\w.-]*\s+.+?,\s*[A-Za-z .’'-]+,\s*[A-Z]{2}(?:\s+\d{5}(?:-\d{4})?)?$", re.I)
_NUM = r"(?:\d{1,3}(?:,\d{3})+|\d+)"
_SF = r"(?:SF|sq\.?\s*ft\.?|square\s*(?:feet|foot))"
_PRICE_RE = re.compile(
    rf"\$\s*({_NUM}(?:\.\d+)?)\s*/\s*(?:({_SF})\s*/\s*)?"
    r"(YR|MO|YEAR|MONTH|MONTHLY|ANNUAL)\b(?!\s*/)", re.I)
_SIZE_RE = re.compile(rf"(?<![\d.,$])({_NUM})\s*{_SF}\b", re.I)
_RANGE = re.compile(r"(?:\d|SF|YR|MO)\s*(?:[-–—]|\bto\b)\s*\$?\d|\b(?:from|up to|starting at)\s+\$?\d", re.I)
_NEGATIVE = re.compile(rf"[-−]\s*(?:\$|{_NUM}\s*{_SF}\b)", re.I)
_BY_SEAT = re.compile(r"(?:\bper\b|/)\s*(?:person|desk|seat|work\s*station|member|user)s?\b", re.I)
_NON_RENT = re.compile(
    r"\b(?:CAM|common area maintenance|parking|operating (?:costs?|expenses?)|"
    r"security deposit|taxes|insurance|service fees?|additional rent|electricity|utilities|"
    r"supplemental rent|janitorial)\b", re.I)
_NON_SPACE = re.compile(r"\b(?:property|building|lot|land) size\b", re.I)
_SUITE = re.compile(
    r"^(?:(?:suite|ste\.?|unit|space)(?:\s+|#|(?=\d))#?\s*"
    r"(?!(?:types?|available|size|use|details|number|rental|rate|status|plan)\b)[\w-]+|"
    r"#\w+|\d+(?:st|nd|rd|th) floor|floor\s+\d+|(?:ground|lower|upper)\s+floor)\b", re.I)
_UNAVAILABLE = re.compile(
    r"(?im)^\s*(?:status\s*:?\s*)?(?:leased|unavailable|not available|occupied|withdrawn)\b")
_END = re.compile(
    r"^(?:property (?:information|details|size|overview)|location|contacts\b|contact listing broker|"
    r"nearby (?:listings|properties)|similar (?:listings|properties)|frequently asked questions)\b", re.I)


def _terms(text: str) -> tuple[str, str, bool]:
    """只有唯一且单位明确的报价和面积才可用于换算，区间端点不拼成一套房。"""
    prices, sizes = set(), set()
    uncertain = bool(re.search(r"\$[^\n]*(?:\+|\band up\b|\bor more\b|\bstarting\b)", text, re.I)
                     or _UNAVAILABLE.search(text))
    # 站点会把字段名和值拆成相邻两行，也可能在同一行显示。
    skip_value = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if skip_value:
            skip, skip_value = skip_value, None
            if skip.match(line):
                continue
        if _NON_SPACE.search(line):
            skip_value = None if _SIZE_RE.search(line) else _SIZE_RE
            continue
        if _NON_RENT.search(line):
            skip_value = None if "$" in line else _PRICE_RE
            continue
        if _NEGATIVE.search(line) or _BY_SEAT.search(line):
            uncertain = True
            continue
        if (_RANGE.search(line) and ("$" in line or _SIZE_RE.search(line))) or re.search(
                r"\b(?:[2-9]|\d{2,})\s+spaces?\s+available\b", line, re.I):
            uncertain = True
            continue
        quotes = list(_PRICE_RE.finditer(line))
        if line.count("$") > len(quotes):
            uncertain = True
        for m in quotes:
            amount, sf, period = m.groups()
            if float(amount.replace(",", "")) > 0:
                unit = "MO" if period.upper().startswith("MO") else "YR"
                prices.add("$" + amount + ("/SF/" if sf else "/") + unit)
            else:
                uncertain = True
        for raw in _SIZE_RE.findall(line):
            size = raw.replace(",", "")
            if int(size) > 0:
                sizes.add(size)
    price = next(iter(prices)) if len(prices) == 1 else ""
    area = next(iter(sizes)) if len(sizes) == 1 else ""
    suspect_rate = ("/SF/" in price and not _plausible_rate(price)) or bool(
        price and re.search(r"\b(?:contact for pricing|upon request|call for price)\b", text, re.I))
    return price, area, uncertain or suspect_rate or len(prices) > 1 or len(sizes) > 1


def _address(text: str) -> str:
    prev = ""
    for ln in text.splitlines():
        addr = re.sub(r",\s*USA$", "", re.sub(r"\s+", " ", ln).strip(" |,"), flags=re.I)
        if prev and re.fullmatch(r"[A-Za-z .’'-]+,\s*[A-Z]{2}(?:\s+\d{5}(?:-\d{4})?)?", addr, re.I):
            if _ADDR_RE.fullmatch(f"{prev}, {addr}") and not re.search(r"\$|\b(?:SF|spaces?|sqft)\b", prev, re.I):
                return f"{prev}, {addr}"
        if _ADDR_RE.fullmatch(addr):
            return addr
        if addr:
            prev = addr
    return ""


def _parse_card(text: str) -> dict:
    text = text or ""
    price, area, uncertain = _terms(text)
    undisclosed = "contact for pricing" in (text or "").lower() or not price
    return {"address": _address(text), "price": price, "area": area,
            "price_uncertain": uncertain or undisclosed or not area,
            "undisclosed": undisclosed}


def _spaces_from_body(body: str) -> list:
    """套间块：Suite 107 / Lease Rate / $26.00/SF/YR / Total Space / 4,836 SF"""
    out = []
    lines = [ln.strip() for ln in (body or "").splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        if not _SUITE.match(ln):
            continue
        block = [ln]
        for j in range(i + 1, len(lines)):
            nxt = lines[j]
            if _SUITE.match(nxt) or _END.match(nxt):
                break
            block.append(nxt)
        terms = "\n".join(block)
        if _UNAVAILABLE.search(terms):
            continue
        rate, size, uncertain = _terms(terms)
        if not (rate or size or uncertain):
            continue
        monthly = monthly_price(rate, size) if rate and not uncertain else None
        out.append({"name": ln, "size": size, "rate": rate, "monthly": monthly,
                    "price_uncertain": uncertain})
    return out


def _agent_from_body(body: str) -> str:
    """Contacts 区块取姓名 + 公司；跳过 Location / POI / Property 这些标签行
    （实测直接取 i+1/i+2 会得到「Location（POI）」这种脏结果）。"""
    junk = re.compile(r"^(?:location|poi|property|contacts?|for lease|spaces?|suite|see details|"
                      r"ebrochure|first name|last name|email|phone|view|show|call|send|"
                      r"request|message|support|customer service|commercialcafe|commercialsearch)\b", re.I)
    lines = [ln.strip() for ln in (body or "").splitlines() if ln.strip()]
    # "Contact Listing Broker" 区块最可靠（后面紧跟姓名 + 公司）；
    # 退回 "Contacts"（列表页详情里也有一处）
    for anchor in ("contact listing broker", "contacts"):
        for i, ln in enumerate(lines):
            if ln.lower().strip(":") != anchor:
                continue
            if i + 1 >= len(lines):
                continue
            name = lines[i + 1]
            if junk.match(name) or not _person(name):
                continue
            company = lines[i + 2] if i + 2 < len(lines) else ""
            if junk.match(company) or re.search(r"[@$*]|\d{3}|https?://", company):
                company = ""
            return f"{name}（{company}）" if company else name
    return ""


def _person(name: str) -> bool:
    return bool(re.fullmatch(r"[^\W\d_][^\d_@*$:\n]{1,70}", name) and
                not re.search(r"\b(?:support|customer service|help desk|commercialcafe|commercialsearch|contact us|leasing office)\b", name, re.I))


def _broker_fields(body: str, contacts: list) -> dict:
    """只接受同一姓名卡片中的可见链接。拒绝掩码、平台邮箱及多值歧义。"""
    agent = _agent_from_body(body)
    if "（" in agent:
        name, company = agent[:-1].split("（", 1)
        if any((c.get("name") or "").strip().casefold() == company.casefold() for c in contacts):
            agent = name  # 两位经纪人相邻时，第二个人名不是第一人的公司。
    fields = {"agent": agent, "phone": "", "email": ""}
    for card in contacts:
        name = (card.get("name") or "").strip()
        if not _person(name) or (agent and name.casefold() != agent.split("（")[0].casefold()):
            continue
        phones, emails = set(), set()
        for href in card.get("links") or []:
            scheme, _, value = href.partition(":")
            value = unquote(value.split("?")[0]).strip()
            if scheme.lower() == "tel" and re.fullmatch(r"[+()\d. -]+", value):
                digits = re.sub(r"\D", "", value)
                if re.fullmatch(r"1?[2-9]\d{2}[2-9]\d{6}", digits) and len(set(digits[-10:])) > 1:
                    phones.add(value)
            if scheme.lower() == "mailto" and re.fullmatch(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}", value, re.I):
                if not re.search(r"^(?:support|noreply|no-reply|help|customerservice)@|@(?:[\w.-]+\.)?(?:commercialcafe|commercialsearch|yardi)\.com$", value, re.I):
                    emails.add(value)
        fields["agent"] = agent or name
        if len(phones) == 1:
            fields["phone"] = phones.pop()
        if len(emails) == 1:
            fields["email"] = emails.pop()
        break
    return fields


def _detail_fields(data: dict) -> dict:
    # 相关推荐、页脚里的其他房源不能补当前地址、租金、套间或联系人。
    raw = data.get("body") or ""
    body = re.split(r"(?im)^\s*(?:nearby (?:listings|properties)|similar (?:listings|properties)|"
                    r"other properties|you may also like)\b", raw, maxsplit=1)[0]
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    contacts = data.get("contacts") or []
    if body != raw:
        # DOM 可能也把推荐房源的卡片交给解析器，姓名必须出现在截断前。
        contacts = [c for c in contacts if (c.get("name") or "").strip() in lines]
    first = next((i for i, ln in enumerate(lines) if _SUITE.match(ln)), len(lines))
    header = "\n".join(lines[:first])
    # Property Size 属于整栋楼。只从明确的出租字段获取报价和可租面积。
    fields = re.findall(r"(?im)^(?:for lease|lease rate|rental rate|total space|available space|space available)"
                        r"\b[ \t:|]*(?:\n)?([^\n]+)", header)
    price, area, uncertain = _terms("\n".join(fields))
    spaces = _spaces_from_body(body)
    multiple = re.search(r"\b(?:[2-9]|\d{2,})\s+spaces?\s+available\b", header, re.I)
    uncertain = bool(uncertain or multiple or _BY_SEAT.search(header) or _UNAVAILABLE.search(header)
                     or first < len(lines) or not (price and area))
    if not uncertain:
        spaces = [{"name": "整租", "size": area, "rate": price, "monthly": monthly_price(price, area)}]
    return {"address": _address(header), "price": price, "area": area,
            "price_uncertain": uncertain, "spaces": spaces,
            **_broker_fields(body, contacts)}


def _wait_challenge(pg, tries: int = 10) -> None:
    """Cloudflare 挑战页会自己放行，等标题恢复正常即可。"""
    for _ in range(tries):
        try:
            if "just a moment" not in (pg.title() or "").lower():
                return
        except Exception:
            pass
        pg.wait_for_timeout(1500)


def search_candidates(city: str, state: str, price_min: int, price_max: int,
                      limit: int = 30, tag: str = "search", page: int = 1,
                      base: str = "") -> dict:
    page_no = max(int(page or 1), 1)
    url = _list_url(city, state, page_no, base, price_max=price_max)
    # 同一套解析被 commercialsearch 复用，日志里别把它写成 CommercialCafe
    site = "CommercialSearch" if "commercialsearch" in (base or "").lower() else "CommercialCafe"
    shot = ""
    pages = 0
    cards: list = []
    pg = browser.new_page_in(_PROFILE)
    try:
        # Cloudflare 会随机给挑战页（同一 URL 第二次打开就正常）→ 最多重试 2 次
        for attempt in range(2):
            browser.goto_retry(pg, url, timeout=60000, wait=2000)
            _wait_challenge(pg)
            for _ in range(6):
                try:
                    cards = pg.evaluate(_CARDS_JS) or []
                except Exception:
                    cards = []
                if cards:
                    break
                pg.wait_for_timeout(2000)
            if cards:
                break
            pg.wait_for_timeout(3000)
        shot = browser.shot(pg, f"{tag}_{site.lower()}")
        try:
            low = (pg.evaluate("() => document.body.innerText") or "").lower()
        except Exception:
            low = ""
        # 城市名拼错/不存在时，站点不报错而是把 URL 重定向到**州级**列表
        # （实测 "salt lack city" → /office/us/ut/ "Utah Office Space for Rent"）。
        # 这时抓到的其实是全州房源，而且每页都回落成第 1 页、末页探测会得出"只有 1 页"。
        # 必须当场失败，否则会把整州数据当成本市跑完一整轮。
        final_url = (pg.url or "").lower()
        if re.search(r"/(?:commercial-real-estate|office)/us/[a-z]{2}/?(?:[?#]|$)", final_url):
            return {"status": "fail", "bad_city": True,
                    "message": (f"{site} 找不到城市 “{city}, {state}”：站点已回落到州级列表 "
                                f"{pg.url} —— 请检查城市拼写（要填具体城市，如 Salt Lake City）"),
                    "candidates": [], "screenshot": shot, "total_pages": 0}
        # 总页数：优先用「365 listings / 每页 30」算，退回分页条最大页码
        try:
            pgn = pg.evaluate(_PAGES_JS) or {}
        except Exception:
            pgn = {}
        _total_listings = int(pgn.get("totalListings") or 0)
        pages = ((_total_listings + 29) // 30) if _total_listings else int(pgn.get("maxPage") or 0)
        # 页码超界时站点不报错，而是静默把第 1 页的内容再发一遍（实测 Chicago 第 17 页起
        # 全部回落成第 1 页）。不识别这个，翻页循环就会反复"换页"却永远是同一批房源。
        cur_page = int(pgn.get("current") or 0)
        if page_no > 1 and cur_page and cur_page != page_no:
            return {"status": "warn", "not_found": True, "page_ok": False,
                    "message": (f"{site} 第 {page_no} 页超出末页"
                                f"（站点回落到第 {cur_page} 页），真实末页更靠前"),
                    "candidates": [], "screenshot": shot, "total_pages": 0}
        if not cards and any(k in low for k in _BLOCK_KEYWORDS):
            return {"status": "fail",
                    "message": f"{site} 被 Cloudflare 拦截：稍后重试（挑战页需等 10~15s）",
                    "candidates": [], "screenshot": shot, "total_pages": 0}
        if not cards:
            return {"status": "warn",
                    "message": f"{site} 第 {page_no} 页无候选（{city}, {state}）",
                    "candidates": [], "screenshot": shot, "total_pages": pages,
                    "not_found": page_no > 1, "page_ok": True}
    except Exception as e:
        return {"status": "fail", "message": f"{site} 访问失败: {str(e)[:80]}",
                "candidates": [], "screenshot": shot, "total_pages": 0}
    finally:
        browser.safe_close(pg)

    candidates, seen = [], set()
    for c in cards:
        parsed = _parse_card(c.get("text", ""))
        addr = parsed["address"]
        if not addr or not re.search(r"\d", addr):
            continue
        key = re.sub(r"[^a-z0-9]+", "", addr.lower())
        if key in seen:
            continue
        seen.add(key)
        candidates.append({
            **parsed, "agent": "", "phone": "", "email": "",
            "listing_url": c.get("url", ""), "spaces": [],
        })
        if len(candidates) >= limit:
            break

    msg = (f"{site} 第 {page_no}/{pages or '?'} 页采集到 {len(candidates)} 个候选"
           if candidates else f"{site} 第 {page_no} 页未解析到候选")
    return {"status": "pass" if candidates else "warn", "message": msg,
            "candidates": candidates, "screenshot": shot, "total_pages": pages,
            "page_ok": True}


def fetch_broker_info(listing_url: str, *, parse_detail=None) -> dict:
    info = {"price": "", "agent": "", "phone": "", "email": "", "area": "",
            "spaces": [], "photo_urls": []}
    if not listing_url:
        return info
    pg = browser.new_page_in(_PROFILE)
    try:
        browser.goto_retry(pg, listing_url, timeout=60000, wait=1500)
        _wait_challenge(pg)
        path = urlsplit(listing_url).path.rstrip("/")
        if isinstance(pg.url, str) and (
            urlsplit(pg.url).path.rstrip("/") != path or
            (urlsplit(pg.url).hostname or "").removeprefix("www.") !=
            (urlsplit(listing_url).hostname or "").removeprefix("www.")
        ):
            info["gone"] = True
            return info
        for _ in range(6):
            data = pg.evaluate(_DETAIL_JS) or {}
            body = data.get("body") or ""
            if parse_detail:
                expected = re.search(r"(?im)^\s*Space Available For Lease\s+(\d+)\s*$", body)
                if expected and len(re.findall(r"(?im)^\s*Total Space Available\s*$", body)) >= int(expected[1]):
                    break
            elif "spaces available" in body.lower() or "for lease" in body.lower():
                break
            pg.wait_for_timeout(1500)
        if not body.strip() or any(k in body.lower() for k in _BLOCK_KEYWORDS):
            return {**info, "blocked": True}
        info.update((parse_detail or _detail_fields)(data))
        try:
            info["photo_urls"] = pg.evaluate(
                "() => [...new Set([...document.querySelectorAll('img')].map(i=>i.currentSrc||i.src)"
                ".filter(s=>s.startsWith('http') && !/logo|icon|sprite/i.test(s)))].slice(0,8)") or []
        except Exception:
            pass
    except Exception:
        info["status"] = "fail"
    finally:
        browser.safe_close(pg)
    return info


def candidates_from_urls(urls: list, *, fetch=None) -> dict:
    out = []
    for u in urls or []:
        u = (u or "").strip()
        if not u:
            continue
        info = (fetch or fetch_broker_info)(u)
        if not info.get("address"):
            continue
        disclosed = info.get("price") or any(s.get("monthly") for s in info.get("spaces", []))
        out.append({**info, "undisclosed": not disclosed, "listing_url": u})
    return {"status": "pass" if out else "warn",
            "message": f"手动链接解析出 {len(out)} 个候选", "candidates": out, "screenshot": ""}
