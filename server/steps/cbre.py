"""步骤1（数据源）：CBRE 官方挂牌（Properties for Lease）。

实测结构（2026-11）：
  * 列表页 https://www.cbre.com/properties/properties-for-lease/commercial-space
    是 React SPA，首屏渲染慢（要等 8~12s）；筛选参数用 ?location=<City>, <ST>
  * 卡片文案（一行一条，非常规整）：
        Medical For Lease
        San Martin Medical Arts Pavilion
        8285 West Arby Avenue
        Las Vegas, NV 89113
        455 - 3,685 sqft
        $2.15/sqft/mo
        Ryan Martin
        Tonya Gottesman
    即：类型 → 楼名 → 街址 → 城市州邮编 → 面积 → 单价 → 经纪人(1~2 人)
  * 价格多为 $X.XX/sqft/mo（每尺每月），也有 $/sqft/yr

注意：CBRE 的城市筛选偶尔不生效（会退回默认城市）。所以这里**强制校验**
地址里的州/城市与请求一致，不匹配的卡片直接丢弃，避免把外州房源混进任务。
"""
import re
from urllib.parse import quote, urlsplit

from .. import browser
from ..addrutil import CITY_STATE_ZIP as _CITY_STATE, matches_location
from . import commercialcafe
from .loopnet import monthly_price

_BASE = "https://www.cbre.com"
# 详情页是唯一可信的价格口径：列表卡片只给「区域/楼栋级」的 $/sqft/mo，
# 真正的可租面积与套间在详情页的 Spaces Available 表里（实测 21976）。
DETAIL_IS_PRICE_SOURCE = True
SEQUENTIAL_PAGES = True
_PROFILE = "chrome_profile_feeds"

_BLOCK_KEYWORDS = ("access denied", "are you a robot", "captcha", "verify you are human",
                   "unusual traffic", "too many requests", "page not found")

# 卡片链接：CBRE 用 Coveo 列表，每张卡是 <a class="cbre-c-pl-property-card-link">，
# href 形如 /properties/properties-for-lease/commercial-space/details/US-SMPL-217104/...
# 注意别写成 "properties/details"（中间隔着 properties-for-lease/commercial-space，
# 实测这条相邻匹配恒为 0，导致记录里一直没有房源网址）。
_CARDS_JS = r"""
() => {
    const out = [];
    const seen = new Set();
    const add = (url, text) => {
        if (!url || seen.has(url)) return;
        seen.add(url);
        out.push({url, text: (text || "").slice(0, 400)});
    };
    for (const a of document.querySelectorAll(
            "a.cbre-c-pl-property-card-link, a[href*='/commercial-space/details/'],"
            + " a[href*='/properties-for-lease/'][href*='/details/']")) {
        const href = a.getAttribute("href") || "";
        if (!/details\//i.test(href) || a.origin !== location.origin) continue;
        let card = a.closest("[class*='CoveoResult']") || a.parentElement || a;
        // CoveoResultList 也会匹配上述选择器，不能把相邻物业的字段拼进来。
        while (card !== a && [...card.querySelectorAll("a[href*='/details/']")]
               .some(other => other.pathname !== a.pathname)) {
            let child = a;
            while (child.parentElement !== card) child = child.parentElement;
            card = child;
        }
        add(a.origin + a.pathname, card.innerText);
    }
    if (out.length) return out;
    // 兜底：没有卡片链接时退回纯文本（新配置/降级页面可能只剩文本）
    for (const el of document.querySelectorAll("article, li, div")) {
        const t = el.innerText || "";
        if (t.length < 40 || t.length > 400) continue;
        if (!/\bsqft\b|\bSF\b/i.test(t) || !/\$/.test(t)) continue;
        if (!/[A-Z]{2}\s*\d{5}/.test(t)) continue;
        const key = t.slice(0, 80);
        if (seen.has(key)) continue;
        seen.add(key);
        out.push({url: "", text: t.slice(0, 400)});
    }
    return out;
}
"""

# 卡片/详情页就绪判定（用于「纯文字页面」自愈：资源被拦时 reload 一次即正常）
_EMPTY = re.compile(r"\b(?:no matching results|no (?:results|properties) found|"
                    r"there are no results which match your criteria)\b|^\s*(?:no|0) results\s*$", re.I | re.M)


def _list_ready_js(state: str) -> str:
    """就绪 = 「目标州的卡片已出现」且「Lease 筛选已生效」。

    只判「有卡片」会踩两个坑：
    1) Coveo 先渲染默认城市的结果，location 筛选后到 → 抓到外州房源被全部丢弃；
    2) transactiontype 筛选后到 → 先渲染的是 All Transaction Types，
       会把 For Sale 的房源一起抓进来（实测 LA 先 24 条含在售，筛选生效后 18 条）。
    """
    st = re.sub(r"[^A-Za-z]", "", state or "")
    return ("() => {"
            "if (/No matching results|No results found|No properties found|^(?:No|0) results$/im.test(document.body.innerText)) return true;"
            "const lease = document.querySelector('#pl-facet-select-transactiontype-isLetting');"
            "if (lease && !lease.checked) return false;"
            "return [...document.querySelectorAll(\"a.cbre-c-pl-property-card-link\")]"
            ".some(a => new RegExp(',\\\\s*" + st + "\\\\s*\\\\d{5}')"
            ".test(((a.closest(\"[class*='CoveoResult']\") || a).innerText || '')));"
            "}")
_DETAIL_READY = ("() => document.querySelectorAll(\"button[class*='brokerContactLink']\").length > 0"
                 " || (document.body.innerText || '').includes('Spaces Available')")


def _open(pg, url: str, ready: str, tries: int = 3, wait: int = 7000,
          retry_wait: int = 5000) -> bool:
    """打开页面并确认真的渲染出来了；没渲染就 reload（CBRE 首次访问会拦 CSS/JS）。

    实测：首次 goto 时 mediaassets.cbre.com 的 pre-optimized-min.css/js 被
    ERR_BLOCKED_BY_RESPONSE.NotSameOrigin 拦掉 → 页面只剩纯文字、0 张卡片；
    reload 一次就完全正常（样表 9 → 18）。所以这里必须有自愈重试。
    """
    for i in range(tries):
        try:
            if i == 0:
                pg.goto(url, timeout=60000, wait_until="domcontentloaded")
            else:
                pg.reload(wait_until="domcontentloaded")
        except Exception:
            pass
        delay = wait if i == 0 else retry_wait
        try:
            pg.wait_for_function(ready, timeout=delay, polling=500)
        except Exception:
            pass
        try:
            if pg.evaluate(ready) or (ready != _DETAIL_READY and _EMPTY.search(
                    pg.evaluate("() => document.body.innerText") or "")):
                return True
        except Exception:
            pass
    return False

def _listing_id(url: str) -> str:
    p = urlsplit(url or "")
    if p.scheme not in {"http", "https"} or p.hostname not in {"www.cbre.com", "cbre.com"}:
        return ""
    m = re.search(r"/details/([\w-]+)(?:/|$)", p.path, re.I)
    return m[1].casefold() if m else ""


def _address_at(lines: list, i: int) -> str:
    match = _CITY_STATE.search(lines[i])
    if not match:
        return ""
    street = lines[i][:match.start()].strip(" ,") or (lines[i - 1] if i else "")
    # 保留多个门牌和明确的房号，不把楼名或邮编单独当成街道。
    if not re.match(r"^\d+\S*\s+\S+", street) or re.search(r"\$|\b(?:sf|sqft)\b", street, re.I):
        return ""
    return f"{street}, {match[1].strip()}, {match[2].upper()} {match[3] or ''}".rstrip()


def _parse_card(text: str, city: str, state: str) -> dict:
    lines = _detail_lines(text)
    head = " ".join(lines[:2]).lower()
    if re.search(r"\bfor sale\b", head) and "lease" not in head:
        return {}
    positions = [i for i, line in enumerate(lines) if _CITY_STATE.search(line)]
    if len(positions) != 1:
        return {}
    i = positions[0]
    addr = _address_at(lines, i)
    if not matches_location(addr, city, state):
        return {}
    # 卡片只有楼栋级面积、宣传起价。即便字段完整也要由同一挂牌的详情确认。
    fields = lines[i + 1:]
    price, area, ambiguous = commercialcafe._terms("\n".join(fields))
    agent = next((s for s in fields if _person_like(s)), "")
    return {"address": re.sub(r"\s+", " ", addr), "price": "" if ambiguous else price,
            "area": area, "agent": agent, "undisclosed": not price, "price_uncertain": True}


def search_candidates(city: str, state: str, price_min: int, price_max: int,
                      limit: int | None = 40, tag: str = "search", page: int = 1) -> dict:
    page_no = max(int(page or 1), 1)
    # transactiontype=isLetting 是 CBRE 的「Lease」筛选项；不带这个参数时
    # 页面默认 transactiontype=allTypes，会把「For Sale」的房源一起返回
    # （实测 Nashville 第 1 页混进 Industrial For Sale）。
    url = (f"{_BASE}/properties/properties-for-lease/commercial-space"
           f"?location={quote(city + ', ' + state, safe='')}&transactiontype=isLetting")
    if page_no > 1:
        url += f"&page={page_no}"
    shot = ""
    texts: list = []
    pg = browser.new_page_in(_PROFILE)
    try:
        # 首次访问 CBRE 常只拿到「纯文字」骨架（CSS/JS 被跨源拦截），_open 会 reload 自愈；
        # 就绪条件用「目标州的卡片已出现」，避免抓到筛选生效前的默认城市结果
        # 列表首屏实测要 12s 左右（Nashville t=4s 0 张、t=8s 0 张、t=12s 25 张），
        # 等待时间给不够就会误判成「本页没有房源」
        _open(pg, url, _list_ready_js(state), tries=3, wait=13000, retry_wait=9000)
        # 筛选打完会重渲染列表，稳一下再抓（否则可能抓到过渡态）
        pg.wait_for_timeout(1500)
        texts = pg.evaluate(_CARDS_JS) or []
        shot = browser.shot(pg, f"{tag}_cbre")
        try:
            low = (pg.evaluate("() => document.body.innerText") or "").lower()
        except Exception:
            low = ""
        if not texts and any(k in low for k in _BLOCK_KEYWORDS):
            return {"status": "fail",
                    "message": "CBRE 页面异常（404/拦截），请检查城市名或稍后重试",
                    "candidates": [], "screenshot": shot, "total_pages": 0}
    except Exception as e:
        return {"status": "fail", "message": f"CBRE 访问失败: {str(e)[:80]}",
                "candidates": [], "screenshot": shot, "total_pages": 0}
    finally:
        browser.safe_close(pg)

    candidates, seen, page_ids = [], set(), set()
    outside = 0
    for card in texts:
        text = card.get("text", "") if isinstance(card, dict) else str(card)
        link = card.get("url", "") if isinstance(card, dict) else ""
        ident = _listing_id(link)
        if link and not ident:
            continue
        page_ids.add(ident or " ".join(text.split()).casefold())
        locality = next((s for s in _detail_lines(text) if _CITY_STATE.search(s)), "")
        if locality and not matches_location(locality, city, state):
            outside += 1
            continue
        p = _parse_card(text, city, state)
        if not p:
            continue
        key = re.sub(r"[^a-z0-9]+", "", p["address"].lower())
        if key in seen:
            continue
        seen.add(key)
        candidates.append({**p, "phone": "", "email": "", "listing_url": link, "spaces": []})
        if limit and len(candidates) >= limit:
            break

    # 有原始卡片但全是周边物业时，下一页仍可能有目标城市的房源。
    if not texts:
        empty = bool(_EMPTY.search(low))
        msg = "已确认没有匹配结果" if empty else "未读取到房源，页面是否加载完成无法确认"
        return {"status": "warn" if empty else "fail", "message": f"CBRE 第 {page_no} 页{msg}",
                "candidates": [], "screenshot": shot, "total_pages": 0, "not_found": empty}
    msg = f"CBRE 第 {page_no} 页采集到 {len(candidates)} 个 {city}, {state} 房源，排除 {outside} 个异地挂牌"
    return {"status": "pass" if candidates else "warn", "message": msg, "candidates": candidates,
            "screenshot": shot, "total_pages": 0, "page_ids": sorted(page_ids), "outside_city": outside}


# ---------- 详情页解析 ----------
# 实测（2026-11，US-SMPL-21976 Lakeview II）正文结构：
#   Lakeview II                     ← 楼名
#   15 Century Boulevard            ← 街址
#   Nashville, TN 37214             ← 城市 州 邮编
#   For Lease
#   10,746 - 40,000 sqft
#   Lease Price | $24.50            ← 未给计价周期，不能据此推算月租
#   ...
#   Sizes and Measurements
#   Minimum Space Available | 10,746 sqft
#   Total Space Available | 40,000 sqft
#   Spaces Available | Show Space Details
#   Suite 104 | 3,689 sqft | Status | Available | Lease Type | Direct
#   Suite 202 | 2,240 sqft | ...
#   Pricing Information | Lease Type | Direct | Lease Rate | $24.50
#   Get in touch | Frank Thomasson | Phone | Email | Ryan Coulter | ...

_DETAIL_JS = r"""
() => {
    const t = document.body.innerText || "";
    const imgs = [...document.querySelectorAll("img")]
        .map(i => i.currentSrc || i.src || "")
        .filter(s => s.startsWith("http") && s.includes("mediaassets.cbre.com")
                     && !/\/global\/|sustainability|insights|careers/i.test(s));
    return {text: t, imgs: imgs.slice(0, 10)};
}
"""

_SUITE_LINE = re.compile(
    r"^(?:building\s+[\w-]+,\s*(?:suite|unit)\s*#?[\w-]+|"
    r"(?:first|second|third|fourth|fifth|ground|\d+(?:st|nd|rd|th))\s+floor\s+suite(?:\s+#?[\w-]+)?|"
    r"(?:suite|ste\.?|unit|floor|building|space)(?:\s+|#|(?=\d))#?\s*(?!(?:type|available|size|status|details|area|plan)\b)"
    r"[\w-]+|#\w+|(?:\d+(?:st|nd|rd|th)|ground|lower|upper)\s+floor)\b", re.I)
_PERSON = re.compile(r"^[A-Z][a-zA-Z.'-]+(?:\s+[A-Z][a-zA-Z.'-]+){1,3}$")
# 经纪人卡片偶尔把楼名/公司名放在姓名位置（"Manhattan Beach Towers"、"The Torrance"），
# 这类词不可能是人名，混进来会让「中介」字段和电话邮箱对不上
_ORG_WORDS = re.compile(
    r"\b(towers?|buildings?|plaza|cent(?:er|re)|group|compan(?:y|ies)|partners?|"
    r"realty|propert(?:y|ies)|associates|brokers?|brokerage|capital|holdings|"
    r"investments?|management|llc|inc|ltd|corp|trust)\b", re.I)


def _person_like(name: str) -> bool:
    return (bool(name) and bool(_PERSON.fullmatch(name))
            and not _ORG_WORDS.search(name)
            and not re.search(r"\b(phone|email|fax|call|pricing|undisclosed|contact|available|lease|sale|sqft|price|"
                              r"rate|negotiable|upon request|details|spaces?|schedule|tour|ask|request)\b",
                              name, re.I))


def _detail_lines(body: str) -> list:
    body = re.split(r"(?im)^\s*(?:other properties|similar properties|nearby properties|"
                    r"related properties|you may also like)\b", body or "", maxsplit=1)[0]
    # 周期有时单独显示在金额的下一行。只连接明确的单位，不为裸金额猜测周期。
    body = re.sub(r"(?i)(?<=\d)\s+(?=(?:per\s+|/\s*)(?:sf|sq(?:uare)?\.?\s*f|month|year|mo\b|yr\b))",
                  " ", body)
    body = re.sub(r"(?i)\s+per\s+(?=(?:sf|sq(?:uare)?\.?\s*f|month|year|mo\b|yr\b))", "/", body)
    return [ln.strip() for ln in re.split(r"[\n|]", body) if ln.strip()]


_ADDR_TAIL = re.compile(
    r"(\d{1,6}\s+[A-Za-z0-9][A-Za-z0-9 .,'#-]*?"
    r"(?:Street|St|Avenue|Ave|Boulevard|Blvd|Road|Rd|Drive|Dr|Parkway|Pkwy|"
    r"Highway|Hwy|Lane|Ln|Place|Pl|Court|Ct|Circle|Cir|Pike|Trail|Trl|Way))", re.I)


def _clean_street(line: str) -> str:
    """从一行里取最靠后的完整街址。

    详情页标题会把楼名和街址粘成一行：CBRE 的 "5514 Satsuma 5514 Satsuma Avenue"
    —— 直接整行当地址会变成 "5514 Satsuma 5514 Satsuma Avenue, Los Angeles, CA"，
    Smarty 查不到。从每个「门牌号」起点试匹配，取最靠右（最短）的那个。
    """
    best = ""
    for m in re.finditer(r"(?<!\d)\d{1,6}\s+", line or ""):
        tail = (line or "")[m.start():].strip()
        mm = _ADDR_TAIL.fullmatch(tail)
        if mm:
            best = mm.group(1).strip(" ,")
    return best


_NAV_WORDS = re.compile(r"search results|skip to|properties for|for lease|about cbre|"
                        r"^\s*(?:office|retail|industrial|medical)\b", re.I)


def _detail_address(lines: list) -> tuple:
    """返回 (楼名, 地址)，保留房号，忽略错误页面中的其他物业。"""
    for i, ln in enumerate(lines):
        if re.match(r"^(?:spaces available|get in touch|pricing information)$", ln, re.I):
            break
        match = _CITY_STATE.search(ln)
        if not match:
            continue
        addr = _address_at(lines, i)
        if not addr and i:
            street = _clean_street(lines[i - 1])
            addr = f"{street}, {ln}" if street else ""
        if not addr:
            continue
        name = ""
        if i >= 2:
            cand = lines[i - 2]
            if len(cand) < 60 and not re.search(r"\d{3,}", cand) and not _NAV_WORDS.search(cand):
                name = cand
        return name, addr
    return "", ""


_RENT = re.compile(r"^(?:lease (?:rate|price)|rent(?:al rate)?|base rent|asking rent)\b(?!\s+type\b)\s*:?\s*(.*)$", re.I)
_PRICING = re.compile(r"^(?:pricing information|get in touch|about\b|location\b|contact us\b)", re.I)
_AVAILABLE = re.compile(r"^spaces available\b", re.I)
_AREA_LINE = re.compile(r"^(?:size\s*:?\s*)?(\d{1,3}(?:,\d{3})+|\d+)\s*(?:sq\.?\s*ft|sf)$", re.I)
_NOT_RENT = re.compile(r"\b(?:upon request|contact (?:a )?broker|contact for|undisclosed|negotiable)\b", re.I)
_EXTRAS = re.compile(r"\b(?:additional rent|electricity|utilities|supplemental rent|maintenance|"
                     r"janitorial|operating expenses|taxes|parking|insurance|CAM|deposit|fees?)\b", re.I)


def _rate_fields(lines: list) -> list:
    """只取租金标签自己的值，不在后续套间或停车费用里寻找第一个美元数。"""
    values = []
    for i, line in enumerate(lines):
        match = _RENT.match(line)
        if not match:
            continue
        value = match[1] or (lines[i + 1] if i + 1 < len(lines) else "")
        after = i + (1 if match[1] else 2)
        if after < len(lines) and re.match(r"(?i)^(?:and up\b|\+|starting at\b|per (?:seat|desk)\b)", lines[after]):
            value += " " + lines[after]
        values.append(value)
    return values


def _overview(lines: list) -> list:
    result = []
    in_table = False
    # 页头导航也有 About Us。只在当前挂牌地址之后识别详情分区。
    start = next((i + 1 for i, line in enumerate(lines)
                  if _CITY_STATE.search(line) and _address_at(lines, i)), 0)
    for line in lines[start:]:
        if line.casefold() == "location description":
            continue
        if _AVAILABLE.match(line):
            in_table = True
        if _PRICING.match(line):
            if not line.lower().startswith("pricing information"):
                break
            in_table = False
        if not in_table:
            result.append(line)
    return result


def _detail_rate(lines: list) -> str:
    summary = _overview(lines)
    values = _rate_fields(summary)
    if not values or any(_NOT_RENT.search(v) or _EXTRAS.search(v) for v in values):
        return ""
    if commercialcafe._BY_SEAT.search("\n".join(summary)):
        return ""
    rate, _, uncertain = commercialcafe._terms("\n".join(values))
    return "" if uncertain or any(re.search(r"\+|\band up\b", v, re.I) for v in values) else rate


def _detail_spaces(lines: list, rate: str) -> list:
    """套间单独核价。整栋单价可用于未另标价的套间，整栋总价不能复制到每一间。"""
    blocks = []
    in_table = False
    for ln in lines:
        if _AVAILABLE.match(ln):
            in_table = True
            continue
        if not in_table:
            continue
        if _PRICING.match(ln):
            break
        label = _SUITE_LINE.match(ln)
        if label:
            blocks.append([label[0], ln[label.end():].strip()])
        elif blocks:
            blocks[-1].append(ln)
    out = []
    unknown_period = not rate and any("$" in s for s in _rate_fields(_overview(lines)))
    for name, *values in blocks:
        text = "\n".join(values)
        if re.search(r"(?im)^\s*(?:status\s*:?\s*)?(?:leased|unavailable|not available|occupied|withdrawn)\b", text):
            continue
        # 明确单列的费用及其紧随的金额不属于基础租金。
        rent_lines = [v for i, v in enumerate(values) if not _EXTRAS.search(v)
                      and not (i and _EXTRAS.search(values[i - 1]) and v.startswith("$"))]
        rent_text = "\n".join(rent_lines)
        # 单套间有时只标 $23/sqft。只有本挂牌明确的同额每平方英尺
        # 报价才能补足周期，不能把裸金额、不同费率或其他套间的单价套过来。
        if len(blocks) == 1 and "/SF/" in rate and rent_text.count("$") == 1:
            partial = re.search(r"(?im)^\$([\d,]+(?:\.\d+)?)\s*/\s*(?:sf|sqft)$", rent_text)
            tail = rent_text[partial.end():].strip() if partial else ""
            if (partial and partial[1] == rate[1:].split("/")[0]
                    and (not tail or re.match(r"(?i)^(?:status|lease type)\b", tail))):
                rent_text = rent_text[:partial.start()] + rate + rent_text[partial.end():]
        local, size, uncertain = commercialcafe._terms(rent_text)
        own_rate = bool(_rate_fields(rent_lines) or _NOT_RENT.search(rent_text) or "$" in rent_text)
        if not own_rate and ("/SF/" in rate or len(blocks) == 1):
            local = rate
        uncertain = bool(uncertain or not size or (not own_rate and unknown_period)
                         or re.search(r"(?im)^(?:and up\b|\+|starting at\b|/\s*(?:mo|yr)\b)", rent_text)
                         or re.search(r"\$[^\n]*(?:\+|\band up\b)", rent_text, re.I)
                         or (local and _NOT_RENT.search(rent_text)))
        monthly = monthly_price(local, size) if local and not uncertain else None
        out.append({"name": name, "size": size, "rate": local,
                    "monthly": round(monthly, 2) if monthly else None,
                    "price_uncertain": uncertain})
    return out


def _detail_area(lines: list, spaces: list) -> str:
    if spaces:
        return spaces[0]["size"] if len(spaces) == 1 else ""
    if any(_AVAILABLE.match(ln) for ln in lines):
        return ""  # 有套间表但解析失败或均已出租，不能套用楼栋面积。
    # 不采用最小面积或范围端点。只有可租总面积明确且无分租冲突才可计算。
    sizes = set()
    for i, line in enumerate(lines):
        match = re.match(r"^(?:(?:total|minimum|maximum) space available|available space|space available)\b\s*:?\s*(.*)$", line, re.I)
        if match:
            value = match[1] or (lines[i + 1] if i + 1 < len(lines) else "")
            area = _AREA_LINE.fullmatch(value)
            if not area or int(area[1].replace(",", "")) == 0:
                return ""
            sizes.add(area[1].replace(",", ""))
    if not any(re.match(r"^(?:total space available|available space|space available)\b", ln, re.I) for ln in lines):
        return ""
    return sizes.pop() if len(sizes) == 1 else ""


def _detail_agents(lines: list, limit: int = 2) -> str:
    if "Get in touch" not in lines:
        return ""
    start = lines.index("Get in touch") + 1
    names = []
    for ln in lines[start:start + 14]:
        if ln.startswith(("Search Results", "Contact For Details", "Other properties")):
            break
        if _person_like(ln):
            names.append(ln)
        if len(names) >= limit:
            break
    return " / ".join(names)


def _reveal_contacts(pg) -> list:
    """逐个展开经纪人卡片的电话/邮箱。

    实测（US-SMPL-217104）：电话/信封是 <button class="...brokerContactLink">，
    里面只有 svg 图标、没有文字，而且 `vis=false`（offsetWidth=0），
    普通 click 必然 TimeoutError；必须先 dispatchEvent('click') 才会把
    `<a href="tel:...">` / `<a href="mailto:...">` 填上真实值。
    同一时刻页面上只保留「刚刚展开的那一个」经纪人的链接，所以必须点一个读一个。
    """
    out, seen = [], set()
    try:
        brokers = pg.query_selector_all("[class*='brokerCard__broker']")
    except Exception:
        return out
    for el in brokers:
        try:
            cls = el.get_attribute("class") or ""
            if "__brokers" in cls or "__brokerInfo" in cls:
                continue
            lines = [x.strip() for x in (el.inner_text() or "").splitlines() if x.strip()]
            if not lines:
                continue
            name = lines[0]
            # 嵌套节点会把 "Phone  Email" 当成一行姓名一起抓进来，必须排除
            if not _person_like(name):
                continue
            if name in seen:
                continue
            btn = el.query_selector("button[class*='brokerContactLink']")
            if btn is not None:
                btn.dispatch_event("click")
                pg.wait_for_timeout(700)
            # 网页页脚客服或另一位经纪人的链接不能归到当前姓名。
            links = el.evaluate("""card => [...card.querySelectorAll('a[href^="tel:" i],a[href^="mailto:" i]')]
                .filter(a => a.getClientRects().length && getComputedStyle(a).visibility === "visible")
                .map(a => a.getAttribute("href"))""")
            fields = commercialcafe._broker_fields("", [{"name": name, "links": links}])
            tel, mail = fields["phone"], fields["email"]
            if tel or mail:
                seen.add(name)
                out.append({"name": name, "phone": tel, "email": mail})
        except Exception:
            continue
    return out


def fetch_broker_info(listing_url: str) -> dict:
    """打开 CBRE 详情页，解析套间表/单价/面积/经纪人 + 点击展开电话邮箱。"""
    info = {"price": "", "agent": "", "phone": "", "email": "", "area": "",
            "spaces": [], "photo_urls": [], "address": "", "building": "",
            "contacts": []}
    if not _listing_id(listing_url):
        return info
    pg = browser.new_page_in(_PROFILE)
    try:
        _open(pg, listing_url, _DETAIL_READY, tries=3, wait=8000)
        if _listing_id(pg.url) != _listing_id(listing_url):
            info["gone"] = True
            return info
        # 联系按钮和租金标题早于套间表出现。等同一挂牌的报价及表格稳定。
        body, previous = "", None
        for attempt in range(9):
            body = pg.evaluate("() => document.body.innerText") or ""
            snapshot = _detail_lines(body)
            rate = _detail_rate(snapshot)
            table = _detail_spaces(snapshot, rate)
            address = _detail_address(snapshot)[1]
            current = (address, rate, table, _detail_area(snapshot, table))
            if address and current == previous and (
                    (rate and table and any(s["monthly"] for s in table))
                    or (attempt >= 4 and rate and current[-1])
                    or (attempt >= 4 and _NOT_RENT.search(body))):
                break
            previous = current
            if attempt < 8:
                pg.wait_for_timeout(1000)
        try:
            extra = pg.evaluate(_DETAIL_JS) or {}
        except Exception:
            extra = {}
        lines = _detail_lines(body or extra.get("text", ""))
        if _listing_id(pg.url) != _listing_id(listing_url):
            info["gone"] = True
            return info
        if not lines:
            return {**info, "status": "fail"}
        if re.search(r"\bfor sale\b", " ".join(lines[:8]), re.I) and not re.search(
                r"\blease\b", " ".join(lines[:8]), re.I):
            info["gone"] = True
            return info
        info["building"], info["address"] = _detail_address(lines)
        if not info["address"]:
            info["unverified_address"] = True
            return info
        rate = _detail_rate(lines)
        spaces = _detail_spaces(lines, rate)
        info["price"] = rate
        info["spaces"] = spaces
        info["area"] = _detail_area(lines, spaces)
        info["price_uncertain"] = bool(spaces or not rate or not info["area"])
        info["photo_urls"] = list(extra.get("imgs") or [])
        # 面议房源（Contact Broker For Pricing）：pipeline 会直接判不通过，
        # 没必要再逐个点电话/邮箱（每次点击 +0.7s，纯浪费）
        if not rate and not any(s.get("monthly") is not None for s in spaces):
            info["agent"] = _detail_agents(lines, limit=1)
            return info

        contacts = _reveal_contacts(pg)[:4]
        if contacts:
            info["contacts"] = contacts
            best = max(contacts, key=lambda c: 2 * bool(c["phone"]) + bool(c["email"]))
            info.update(agent=best["name"], phone=best["phone"], email=best["email"])
        else:
            info["agent"] = _detail_agents(lines, limit=1)
    except Exception:
        info["status"] = "fail"
    finally:
        browser.safe_close(pg)
    return info


def candidates_from_urls(urls: list) -> dict:
    """手动贴 CBRE 详情页链接：解析出地址/单价/套间表/电话/邮箱后交给 pipeline。

    注意：手动链接不经过列表页，所以价格与联系方式全都从详情页取。
    """
    out, problems = [], []
    for u in urls or []:
        u = (u or "").strip()
        if not u:
            continue
        info = fetch_broker_info(u)
        if not info.get("address") or not (info.get("price") or info.get("spaces")):
            problems.append(u)
            continue
        out.append({**info, "undisclosed": False, "listing_url": u})
    if not out:
        return {"status": "fail", "screenshot": "",
                "message": f"CBRE 链接未解析出价格/套间（{len(problems)} 条），"
                           f"请确认是 cbre.com/properties/details 详情页链接",
                "candidates": []}
    msg = f"手动链接解析出 {len(out)} 个 CBRE 候选"
    if problems:
        msg += f"（{len(problems)} 条未解析到价格/套间，已跳过）"
    return {"status": "pass", "message": msg, "candidates": out, "screenshot": ""}
