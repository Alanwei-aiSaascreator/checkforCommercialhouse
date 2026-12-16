"""步骤1（数据源）：OfficeSpace.com 办公空间出租采集。

实测结构（Louisville, KY）：
  * 列表页 /<state>/<city>，例如 /ky/louisville（页头显示 "9 Results"）
  * 详情链接：/<state>/<city>/<数字ID>-<slug>
      例 /ky/louisville/2339802-10200-linn-station-rd-2nd-floor
  * 卡片文案含 "1 Space, 1 ppl"、面积 SF、价格（$/MO 为主）
  * 站内筛选项本身就用 $X/MO 表达价格 → 卡片价格多为「每月总价」
"""
import re
from urllib.parse import urlsplit

from .. import browser, store
from . import commercialcafe, paginate
from .loopnet import monthly_price

_BASE = "https://www.officespace.com"
DETAIL_IS_PRICE_SOURCE = True
# 无页码标记时，按相邻页实际返回的挂牌 ID 判重，不缓存推算的末页。
SEQUENTIAL_PAGES = True
_PROFILE = "chrome_profile_feeds"
# 兼容旧记录。新采集的空字段保持为空。
OFFICIAL_CONTACT = "请联系该官网工作人员"

_BLOCK_KEYWORDS = ("access denied", "are you a robot", "captcha", "verify you are human",
                   "unusual traffic", "too many requests", "security verification")

_CARDS_JS = r"""
() => {
    const out = [];
    const listing = a => a.origin === location.origin &&
        /^\/[a-z]{2}\/[a-z0-9-]+\/\d{3,}-/i.test(a.pathname);
    for (const a of document.querySelectorAll("a[href]")) {
        if (!listing(a) || a.closest("footer,nav")) continue;
        let el = a, best = a.innerText || "";
        for (let i = 0; i < 6 && el; i++) {
            el = el.parentElement;
            // 列表剩两条时，共同父节点的文本也可能很短。不能串到相邻卡片。
            if (!el || [...el.querySelectorAll("a[href]")].some(b =>
                    listing(b) && b.pathname !== a.pathname)) break;
            const t = el.innerText || "";
            if (t.length > best.length && t.length < 800) best = t;
        }
        out.push({url: a.origin + a.pathname, text: best});
    }
    return out;
}
"""

_SCROLL_JS = r"""
() => {
    const panels = new Set();
    for (const a of document.querySelectorAll("a[href]")) {
        if (!/^\/[a-z]{2}\/[a-z0-9-]+\/\d{3,}-/i.test(a.pathname)) continue;
        for (let el = a.parentElement; el && el !== document.body; el = el.parentElement) {
            if (el.clientHeight && el.scrollHeight > el.clientHeight &&
                /auto|scroll|overlay/.test(getComputedStyle(el).overflowY)) {
                panels.add(el);
                break;
            }
        }
    }
    if (!panels.size && document.scrollingElement) panels.add(document.scrollingElement);
    let moved = false;
    for (const el of panels) {
        const before = el.scrollTop;
        el.scrollTop += Math.max(1, Math.floor(el.clientHeight * 0.85));
        moved = moved || el.scrollTop > before;
    }
    return moved;
}
"""

_PAGES_JS = r"""
() => {
    const nums = [...document.querySelectorAll("a[href*='page=']")]
        .map(a => { const m = /page=(\d+)/.exec(a.getAttribute("href") || ""); return m ? +m[1] : 0; })
        .filter(n => n > 0);
    const body = document.body.innerText || "";
    const m = /([\d,]+)\s*results?/i.exec(body);
    return {maxPage: nums.length ? Math.max(...nums) : 0,
            total: m ? +m[1].replace(/,/g, "") : 0};
}
"""

_MULTIPLE = re.compile(r"\b(?:[2-9]|\d{2,})\s+spaces?\b", re.I)
_ROOM = re.compile(
    r"^(?:(?:suite|ste\.?|unit|space)(?:\s+|#|(?=\d))#?\s*"
    r"(?!(?:available|details|size|types?|use|rate|number|for|rental)\b)[\w-]+|"
    r"#\w+|\d+(?:st|nd|rd|th)\s+floor|floor\s+\d+|(?:ground|lower|upper)\s+floor)\b", re.I)
_STOP = re.compile(r"^(?:description|property (?:overview|details)|amenities|contact (?:an? |the )?"
                   r"(?:expert|broker|agent)|location|map|nearby listings|similar listings)\b", re.I)
# 联合办公房源页面根本不写平方英尺，只写「1 Space, 6 - 20 ppl」。
# 既然月租已经直接给了，就不需要面积去乘单价——面积列照实写人数。
# 结尾不能加 \b：拼接文案里是 "6 - 20 pplContact us" / "1 pplFrom $1,000"，ppl 后面直接跟字母
_PPL_RE = re.compile(r"(\d{1,3})\s*(?:-\s*(\d{1,3}))?\s*ppl", re.I)


def _ppl_of(text: str) -> int:
    """卡片/详情页上的可容纳人数（取区间上限）。"""
    m = _PPL_RE.search(text or "")
    if not m:
        return 0
    try:
        ppl = int(m.group(2) or m.group(1) or 0)
    except ValueError:
        return 0
    return ppl if 0 < ppl <= 200 else 0


def _ppl_label(ppl: int) -> str:
    """面积列的写法：「20 PPL」。"""
    return f"{ppl} PPL" if ppl else ""


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")


def _list_url(city: str, state: str, page: int) -> str:
    url = f"{_BASE}/{_slug(state)}/{_slug(city)}"
    return f"{url}?page={page}" if page > 1 else url


_STREET_SUFFIX = (r"Street|St|Avenue|Ave|Drive|Dr|Road|Rd|Boulevard|Blvd|Parkway|Pkwy|"
                  r"Highway|Hwy|Lane|Ln|Place|Pl|Court|Ct|Circle|Cir|Pike|Trail|Trl|Way")
# 地址在拼接文案里的两种形态：「209, 10th Avenue South」（门牌后带逗号，最可信）
# 和「501 Union Street」（无逗号）。带逗号的优先，否则会把楼名一起吞进来
# （实测 "560 Flex by Cummins Station209, 10th Avenue"）。
_ADDR_COMMA_RE = re.compile(
    rf"(\d{{1,6}},\s+[A-Za-z0-9][A-Za-z0-9 .,'\-]{{1,45}}?\s(?:{_STREET_SUFFIX})(?![A-Za-z]))",
    re.I)
_ADDR_RE = re.compile(
    rf"(\d{{1,6}},?\s+[A-Za-z0-9][A-Za-z0-9 .,'\-]{{1,45}}?\s(?:{_STREET_SUFFIX})(?![A-Za-z]))",
    re.I)

_STREET_RX = re.compile(r"\b(st|street|ave|avenue|rd|road|blvd|boulevard|dr|drive|pkwy|"
                        r"ln|lane|hwy|highway|pl|place|ct|court|cir|circle|pike|trail|tr)\b", re.I)


def _addr_from_url(url: str) -> str:
    """卡片文案常被楼名/价格挤成一团，URL slug 反而是最干净的地址来源：
    /ky/louisville/2339802-10200-linn-station-road-2nd-floor → 10200 Linn Station Road 2nd Floor"""
    m = re.search(r"/[a-z]{2}/[a-z0-9\-]+/\d+-([^/?#]+)", url or "")
    if not m:
        return ""
    words = m.group(1).replace("-", " ").split()
    return " ".join(w if w.isdigit() else w.capitalize() for w in words).strip()


# 「3rd Floor / Floor 2 / 2nd Fl」不是通信地址的一部分：留在街址里会让 Smarty
# 把它当街道后缀解析（实测报「街道后缀发生变化（Floor → St）」，把 500 Church
# Street 这种真实写字楼误判为无效地址）。
_FLOOR_RE = re.compile(
    r",?\s*(?:\d{1,2}(?:st|nd|rd|th)\s+(?:floor|fl)\.?|floor\s+\d{1,2})\b", re.I)


def _strip_floor(addr: str) -> str:
    return re.sub(r"\s{2,}", " ", _FLOOR_RE.sub("", addr or "")).strip(" ,")


def _parse_card(text: str, url: str = "", city: str = "", state: str = "") -> dict:
    """解析列表卡片。

    卡片文案是**拼接**出来的（无分隔符），例如：
        "Strive Nashville501, Union Street Suite 4003 Spaces, 1 - 6 ppl|
         (up to 3,188 SF)Coworking from $180/MO..."
    所以地址优先取 URL slug（/…/2236088-4235-hillsboro-pike-suite-300 →
    "4235 Hillsboro Pike Suite 300"，最干净且带 Suite），slug 只有门牌号时
    （/…/2387843-501 → "501"）再退回正文正则。
    城市/州在卡片上根本不显示，必须由调用方补上（否则 Smarty 必然查不到）。
    """
    text = text or ""
    if url and city and state and not urlsplit(url).path.casefold().startswith(f"/{_slug(state)}/{_slug(city)}/"):
        return {"address": "", "price": "", "area": "", "area_ppl": 0,
                "undisclosed": True, "price_uncertain": True}
    addr = ""
    slug_addr = _addr_from_url(url)
    if slug_addr and _STREET_RX.search(slug_addr) and re.match(r"^\d", slug_addr):
        addr = slug_addr
    if not addr:
        m_addr = _ADDR_COMMA_RE.search(text) or _ADDR_RE.search(text)
        if m_addr:
            addr = re.sub(r"\s+", " ", m_addr.group(1)).strip(" ,")
            addr = _ADDR_FIX.sub(r"\1 ", addr)
    # 卡片常把人数、面积区间和起租价写在同一行。仅保留清晰的面积供展示；
    # 价格必须由同一挂牌详情确认，绝不能用区间的一端计算月租。
    price, area, _ = _terms(text)
    addr = _strip_floor(addr)
    ppl = _ppl_of(text)
    if addr and state and not re.search(rf",\s*{re.escape(state)}\b", addr, re.I):
        addr = f"{addr}, {city}, {state}" if city else f"{addr}, {state}"
    return {"address": addr, "price": price, "area": area or _ppl_label(ppl),
            "area_ppl": ppl, "undisclosed": not price, "price_uncertain": True}


def _listing_id(url: str) -> str:
    parts = urlsplit(url or "")
    if parts.scheme not in {"http", "https"} or parts.hostname not in {"officespace.com", "www.officespace.com"}:
        return ""
    match = re.match(r"^/[a-z]{2}/[a-z0-9-]+/(\d{3,})(?:-|/|$)", parts.path, re.I)
    return match[1] if match else ""


def _collect_cards(pg, limit: int | None) -> dict:
    """虚拟列表会回收滚出视窗的节点。每次移动前合并一屏，以挂牌号去重。"""
    found = {}
    idle = 0
    for _ in range(120):
        before = len(found)
        for card in pg.evaluate(_CARDS_JS) or []:
            key = _listing_id(card.get("url"))
            if key and (key not in found or len(card.get("text") or "") > len(found[key].get("text") or "")):
                found[key] = card
        if limit and len(found) >= limit:
            break
        moved = pg.evaluate(_SCROLL_JS)
        idle = 0 if moved or len(found) > before else idle + 1
        if idle >= (2 if found else 6):
            break
        pg.wait_for_timeout(350 if moved else 900)
    return found


def search_candidates(city: str, state: str, price_min: int, price_max: int,
                      limit: int | None = 40, tag: str = "search", page: int = 1) -> dict:
    page_no = max(int(page or 1), 1)
    url = _list_url(city, state, page_no)
    shot = ""
    pages = 0
    cards: list = []
    pg = browser.new_page_in(_PROFILE)
    try:
        browser.goto_retry(pg, url, timeout=60000, wait=2500)
        found = _collect_cards(pg, limit)
        cards = list(found.values())
        shot = browser.shot(pg, f"{tag}_officespace")
        try:
            low = (pg.evaluate("() => document.body.innerText") or "").lower()
        except Exception:
            low = ""
        try:
            pgn = pg.evaluate(_PAGES_JS) or {}
        except Exception:
            pgn = {}
        total = int(pgn.get("total") or 0)
        pages = int(pgn.get("maxPage") or 0)
        info = paginate.check(pg, page_no)
        if page_no > 1 and info["page_ok"] is False:
            r = paginate.out_of_range(page_no, info["actual"])
            r["screenshot"] = shot
            return r
        if not cards and any(k in low for k in _BLOCK_KEYWORDS):
            return {"status": "fail", "message": "OfficeSpace 被拦截（验证码/限流）",
                    "candidates": [], "screenshot": shot, "total_pages": 0}
        if not cards:
            nf = "page not found" in low or "404" in low
            return {"status": "warn",
                    "message": f"OfficeSpace 第 {page_no} 页无候选（{city}, {state}）",
                    "candidates": [], "screenshot": shot, "total_pages": pages,
                    "not_found": nf or page_no > 1, "page_ok": True}
    except Exception as e:
        return {"status": "fail", "message": f"OfficeSpace 访问失败: {str(e)[:80]}",
                "candidates": [], "screenshot": shot, "total_pages": 0}
    finally:
        browser.safe_close(pg)

    candidates, seen = [], set()
    for c in cards:
        p = _parse_card(c.get("text", ""), c.get("url", ""), city, state)
        addr = p["address"]
        if not addr or not re.search(r"\d", addr):
            continue
        # 用楼栋级归一化地址 + 规范链接去重：同一栋楼的裸房号/后缀写法差异
        # （... Ave 102 / ... Avenue Suite 102）不能漏成两条候选。
        key = (store.normalize(addr), store.canonical_listing_url(c.get("url", "")))
        if key in seen:
            continue
        seen.add(key)
        candidates.append({**p, "agent": "", "phone": "", "email": "",
                           "listing_url": c.get("url", ""), "spaces": []})
        if limit and len(candidates) >= limit:
            break

    msg = (f"OfficeSpace 第 {page_no}/{pages or '?'} 页采集到 {len(candidates)} 个候选"
           if candidates else f"OfficeSpace 第 {page_no} 页未解析到候选")
    return {"status": "pass" if candidates else "warn", "message": msg,
            "candidates": candidates, "screenshot": shot, "total_pages": pages,
            "page_ok": info["page_ok"], "page_ids": ([_listing_id(c["listing_url"]) for c in candidates]
                                                      if limit else list(found)),
            "last_page": bool(page_no == 1 and 0 < total <= len(found) and pages <= 1)}


# 详情页：只取 <main>，并在 Nearby Listings 处截断。
# 为什么不能全文扫 $：详情页底部 Nearby Listings 会列出 3~5 个无关房源
# （实测 2352980-810 抓到 $55-$500/MO、$89-$235/MO、$300-$675/MO 全是别人的），
# 全文正则会把这些价格当成目标房源，直接算错预算判定。
_DETAIL_JS = r"""
() => {
    const root = document.querySelector("main") || document.body;
    let t = root.innerText || "";
    const cut = t.search(/Nearby Listings|Similar Listings|Nearest Districts|People also viewed/i);
    if (cut >= 0) t = t.slice(0, cut);
    const contacts = [];
    for (const card of root.querySelectorAll('[itemtype$="/Person"],.agent,.broker,.contact-card,[class*="broker-card"],[class*="agent-card"]')) {
        if (card.closest('footer,nav,[class*="related"],[class*="nearby"]')) continue;
        const names = card.querySelectorAll('[itemprop="name"],.agent-name,.broker-name,.contact-name');
        if (names.length !== 1 || !names[0].getClientRects().length) continue;
        const links = [...card.querySelectorAll('a[href^="tel:" i],a[href^="mailto:" i]')]
            .filter(a => a.getClientRects().length && getComputedStyle(a).visibility === "visible" &&
                         !/[*•]|support|customer service/i.test(a.innerText))
            .map(a => a.getAttribute("href"));
        if (links.length) contacts.push({name: names[0].innerText.trim(), links});
    }
    const imgs = [...document.querySelectorAll("main img")]
        .map(i => i.currentSrc || i.src || "")
        .filter(s => s.startsWith("http"));
    return {text: t, imgs: imgs.slice(0, 10), contacts};
}
"""

# "810, Dominican Drive, Nashville, TN 37228" → "810 Dominican Drive, Nashville, TN 37228"
_ADDR_FIX = re.compile(r"^(\d{1,6})\s*,\s*")
# 站点把面积写成 "11 SF"（1 人套间被算成 11 平方英尺）——低于此值视为脏数据
_MIN_SANE_AREA = 50


def _terms(text: str) -> tuple[str, str, bool]:
    """只在一个房源或套间块内配对明确报价与面积。容量范围不等于面积范围。"""
    text = _PPL_RE.sub(" ", text)
    # 同行的 From 只修饰租金，仍应识别前面准确写出的 2,250 SF。
    text = re.sub(r"(?i)(?<=sf)\s*\)?\s*(?=(?:from|starting at|starts at|\$))", "\n", text)
    price, size, uncertain = commercialcafe._terms(text)
    # 空格、大小写及千位分隔符由报价解析器统一处理；11 SF 等站点占位值不入库。
    if size and int(size) < _MIN_SANE_AREA:
        size = ""
    if _MULTIPLE.search(text) or re.search(r"\b(?:from|starts? at|up to|as low as)\s*[\d$]", text, re.I):
        uncertain = True
    if re.search(r"\$[^\n]*(?:\+|\band up\b|\bor more\b|\bstarting\b)", text, re.I):
        uncertain = True
    if any(len(re.findall(rf"(?im)^{label}\s*(?:$|:)", text)) > 1 for label in ("price", "size")):
        uncertain = True  # 重复的匿名套间字段不能互相借用。
    if re.search(r"\b(?:up to|maximum|minimum)\s*[\d,]+\s*(?:sq\.?\s*ft|sf)\b", text, re.I):
        size = ""
    return price, size, uncertain


def _table_spaces(lines: list) -> list:
    """实站按房号、Size、Can fit、Price 排列。只读取同一行的租赁字段。"""
    result = []
    for i, name in enumerate(lines):
        if name.startswith("*OfficeSpace.com") or _STOP.match(name):
            break
        if not (name == "整租" or _ROOM.fullmatch(name) or re.fullmatch(r"\d{1,6}[A-Za-z]?", name)):
            continue
        if i + 3 >= len(lines) or lines[i + 1].casefold() != "size":
            continue
        size = lines[i + 2]
        j = i + 3
        if lines[j].rstrip("*").casefold() == "can fit":
            if j + 1 >= len(lines) or not _PPL_RE.fullmatch(lines[j + 1]):
                continue
            j += 2
        if j + 1 >= len(lines) or lines[j].casefold() != "price":
            continue
        # 人数折算说明、商场总面积及其他房间的报价都不属于当前行。
        quote = lines[j + 1]
        rate, area, ambiguous = _terms(size + "\n" + quote)
        if not commercialcafe._SIZE_RE.fullmatch(size):
            area = ""
        ambiguous = ambiguous or not commercialcafe._PRICE_RE.fullmatch(quote) or not area or not rate
        if j + 2 < len(lines) and not re.match(
                r"(?i)^(?:show (?:more|less)|description|private office|workspace|coworking|"
                r"property details|\*OfficeSpace\.com|last updated|lease type)\b", lines[j + 2]):
            # 分行的起租价、工位单位或状态等未知限定不能被忽略。
            if not (_ROOM.fullmatch(lines[j + 2]) or lines[j + 2].isdigit()):
                ambiguous = True
        for extra in lines[j + 2:]:
            if _ROOM.fullmatch(extra) or extra.isdigit() or _STOP.match(extra) or extra.startswith("*OfficeSpace.com"):
                break
            if (commercialcafe._UNAVAILABLE.search(extra) or commercialcafe._BY_SEAT.search(extra)
                    or re.match(r"(?i)^(?:and up\b|\+|starting at\b)", extra)):
                ambiguous = True
                break
        monthly = monthly_price(rate, area) if not ambiguous else None
        if name[0].isdigit() and " " not in name:
            name = "Suite " + name
        result.append({"name": name, "size": area, "rate": rate,
                       "monthly": round(monthly, 2) if monthly else None,
                       "price_uncertain": ambiguous})
    return result


def _detail_fields(data: dict) -> dict:
    text = re.split(r"(?i)nearby listings|similar listings|nearest districts|people also viewed",
                    data.get("text") or "", maxsplit=1)[0]
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    addr = next((_strip_floor(_ADDR_FIX.sub(r"\1 ", ln)) for ln in lines[:12]
                 if re.fullmatch(r"\d{1,6}.*,\s*[A-Z]{2}(?:\s+\d{5}(?:-\d{4})?)?", ln)), "")
    table = next((i for i, line in enumerate(lines)
                  if re.fullmatch(r"\d+ spaces? available", line, re.I)), None)
    if table is not None:
        count = int(lines[table].split()[0])
        rows = lines[table + 1:]
        unnamed = count == 1 and rows and rows[0].casefold() == "size"
        spaces = _table_spaces(["整租", *rows] if unnamed else rows) if count else []
        # 旧页没有列标签时保留明确的套间行，不能把残缺的表格当成整租。
        if count and not spaces and not any(s.casefold() in {"size", "price"} for s in rows):
            start = next((i for i, line in enumerate(rows) if _ROOM.match(line)), None)
            if start is not None and not any(_STOP.match(s) for s in rows[:start]):
                spaces = _freeform_terms(rows[start:], addr)[-1]
        if len(spaces) > count:
            spaces = []
        size = spaces[0]["size"] if count == 1 and len(spaces) == 1 else ""
        price, ppl, uncertain = "", 0, True
    else:
        price, size, ppl, uncertain, spaces = _freeform_terms(lines, addr)
    contacts = [c for c in data.get("contacts") or [] if str(c.get("name") or "").strip() in lines]
    broker_text = re.sub(r"(?im)^contact an? (?:expert|broker|agent)$", "Contact Listing Broker", text)
    broker = commercialcafe._broker_fields(broker_text, contacts)
    if re.search(r"@(?:[\w.-]+\.)?officespace\.com$", broker["email"], re.I):
        broker["email"] = ""
    return {"address": addr, "area": size or _ppl_label(ppl), "area_ppl": ppl,
            "price": price, "price_uncertain": uncertain or not size or not price,
            "spaces": spaces, **broker}


def _freeform_terms(lines: list, addr: str) -> tuple:
    # 只从可租部分读报价。每个明确房号是一个边界，不能隔着下一间找价格。
    blocks = []
    summary = []
    for line in lines:
        if _STOP.match(line) or line.startswith("*OfficeSpace.com"):
            break
        room = _ROOM.match(line)
        if room:
            blocks.append([room[0], line[room.end():]])
        elif blocks:
            blocks[-1].append(line)
        else:
            summary.append(line)
    header = "\n".join(summary)
    ppl = _ppl_of(header)
    price, size, uncertain = _terms(header)
    if blocks:
        price, size, uncertain = "", "", True
    else:
        unit = re.search(r"\b(?:suite|ste\.?|unit)\s*#?\s*[\w-]+", addr, re.I)
        blocks = [[unit[0] if unit else "整租", *summary]]
    spaces = []
    for block in blocks:
        terms = "\n".join(block[1:])
        rate, area, ambiguous = _terms(terms)
        if not (rate or area or ambiguous):
            continue
        monthly = monthly_price(rate, area) if rate and not ambiguous else None
        spaces.append({"name": block[0], "size": area, "rate": rate,
                       "monthly": round(monthly, 2) if monthly else None,
                       "price_uncertain": ambiguous})
    return price, size, ppl, uncertain, spaces


def fetch_broker_info(listing_url: str) -> dict:
    info = {"price": "", "agent": "", "phone": "", "email": "", "area": "",
            "area_ppl": 0, "spaces": [], "photo_urls": [], "address": "",
            "area_raw": ""}
    if not _listing_id(listing_url):
        return info
    pg = browser.new_page_in(_PROFILE)
    try:
        browser.goto_retry(pg, listing_url, timeout=60000, wait=2000)
        data, text = {}, ""
        for _ in range(6):
            data = pg.evaluate(_DETAIL_JS) or {}
            text = data.get("text") or ""
            if re.search(r"(?im)^\s*price\s*\n\s*\$", text) or (
                    "$" in text and not re.search(r"\d+ spaces? available", text, re.I)
                    and re.search(r"\b(?:size|sf|sqft|ppl)\b", text, re.I)):
                break
            pg.wait_for_timeout(1500)
        # 只允许同一站点且同一挂牌 ID。跳回搜索或别的挂牌时丢弃整页。
        low = text.lower()
        if (not _listing_id(listing_url) or _listing_id(listing_url) != _listing_id(pg.url)
                or any(k in low for k in ("start a new search below", "no longer available", "listing not found"))):
            info["gone"] = True
            return info
        if not low.strip() or any(k in low for k in _BLOCK_KEYWORDS):
            info["blocked"] = True
            return info
        info.update(_detail_fields(data))
        info["photo_urls"] = [u for u in (data.get("imgs") or [])
                              if "logo" not in u.lower() and "icon" not in u.lower()]
    except Exception:
        info["status"] = "fail"
    finally:
        browser.safe_close(pg)
    return info


def candidates_from_urls(urls: list) -> dict:
    out, problems = [], []
    for u in urls or []:
        u = (u or "").strip()
        if not u:
            continue
        info = fetch_broker_info(u)
        if not info.get("address") or not (info.get("price") or info.get("spaces")):
            problems.append(u)
            continue
        out.append({**info, "listing_url": u,
                    "undisclosed": not (info.get("price") or any(
                        s.get("monthly") for s in info.get("spaces", [])))})
    if not out:
        return {"status": "fail", "screenshot": "",
                "message": f"OfficeSpace 链接未解析出地址/价格（{len(problems)} 条），"
                           f"请确认是 officespace.com/<州>/<城市>/<id> 详情页链接",
                "candidates": []}
    msg = f"手动链接解析出 {len(out)} 个 OfficeSpace 候选"
    if problems:
        msg += f"（{len(problems)} 条未解析出地址或价格，已跳过）"
    return {"status": "pass", "message": msg, "candidates": out, "screenshot": ""}
