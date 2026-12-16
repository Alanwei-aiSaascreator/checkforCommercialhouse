"""步骤1：LoopNet 商业地产房源采集（搜索页 + 详情页）。

返回候选结构（pipeline 约定）：
  candidates: [{address, price, agent, phone, email, area, listing_url}]
自动任务读取搜索卡片，手动链接直接读取详情页。
"""
import json
import math
import random
import re
import threading
import time

from .. import browser, config
from . import listing_access, paginate

_BASE = "https://www.loopnet.com"
# 分页条明写 "Page 4 of 19"（真值，不需要二分探测），只在越界时用它兜第二道底：
# LoopNet 越界通常返回 404 页，但偶发也会把第 1 页再发一遍。
PAGE_OK_SIGNAL = True

_LIKING_JS = """
() => {
    const out = [];
    const seen = new Set();
    // 列表卡片 → 详情页链接
    for (const a of document.querySelectorAll("a[href*='/Listing/']")) {
        const href = a.href.split("?")[0];
        if (!/^https:\\/\\/www\\.loopnet\\.com\\/Listing\\/.+\\/\\d+\\/$/.test(href)) continue;
        if (seen.has(href)) continue;
        seen.add(href);
        // 沿 DOM 向上找卡片容器，取其中的地址与价格文本
        let card = a.closest("div[class*='listing'], article, li") || a.parentElement;
        let text = card ? card.innerText : "";
        out.push({url: href, text: (text || "").slice(0, 600)});
        if (out.length >= 40) break;
    }
    return out;
}
"""


def _slug(city: str, state: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", f"{city} {state}").strip("-").lower()
    return s


_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_AREA_UNIT = r"(?:rentable\s+)?(?:sq\.?\s*ft\.?|sf|square\s*(?:feet|foot))"
_QUOTE = re.compile(
    rf"\$\s*({_NUMBER})\s*(?:USD\s*)?"
    rf"(?:(?:/|per\s+)?\s*({_AREA_UNIT})\s*)?"
    r"(?:/|per\s+)\s*(mo(?:nth(?:ly)?)?|yr|year(?:ly)?|月)", re.I)
_RENT_LABEL = re.compile(
    r"^(?:rental rate|lease rate|asking rate|rate|rent|for lease)(?:\s+-\s+|\s*[:|]?\s*)", re.I)
# 报价可能分行；保留范围两端和起价限定词，不可单独截取其中一端。
_QUALIFIER = re.compile(
    r"(?:\b(?:from|starting(?:\s+at)?|up to|as low as|minimum|to|per (?:person|seat|desk))"
    r"\s*:?|(?<!-)[-–—−+])\s*$", re.I)
_TRAILING = re.compile(
    r"^[([]?\s*(?:[-–—−+](?!-)|to\b|(?:and|or)\s+(?:up|above|more|higher)\b|"
    r"starting(?:\s+at)?\b|from\b|(?:per\s+|/)\s*\w+)", re.I)
_FEE_LABEL = re.compile(r"(?:parking|cam|maintenance|additional rent|fee|deposit|taxes)\s*:?$", re.I)


def _parse_price(text: str) -> str:
    """保留完整报价。多个金额、单位不清或有附加条件时，留给核价环节判为未知。"""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    quotes = []
    for i, line in enumerate(lines):
        if not re.search(r"\$\s*\d", line):
            continue
        if re.search(r"\$\s*[\d,.]+\s*(?:billion|million|thousand|[mbk]|per hour)\b", line, re.I):
            continue
        quote = _RENT_LABEL.sub("", line)
        if i and (_QUALIFIER.search(lines[i - 1]) or _FEE_LABEL.search(lines[i - 1])):
            quote = lines[i - 1] + " " + quote
        if i + 1 < len(lines) and _TRAILING.match(lines[i + 1]):
            quote += " " + lines[i + 1]
        if quote not in quotes:
            quotes.append(quote)
    return " | ".join(quotes)


def monthly_price(price_text: str, area: str = "") -> float | None:
    """只换算完整单一报价。按平方英尺报价还需唯一面积，不能推测周期或取区间端点。"""
    # 结果导出时流水线会在原报价末尾注明所选套间。
    price = re.sub(r"（[^（）]*\d+ SF）$", "", str(price_text or "").strip())
    quote = _QUOTE.fullmatch(price)
    if not quote:
        return None
    amount = float(quote[1].replace(",", ""))
    if quote[2]:
        size = re.fullmatch(rf"\s*({_NUMBER})\s*(?:{_AREA_UNIT})?\s*", str(area or ""), re.I)
        if not size:
            return None
        amount *= float(size[1].replace(",", ""))
    if quote[3].lower().startswith("y"):
        amount /= 12
    return amount if math.isfinite(amount) and amount > 0 else None


def _parse_address(text: str, city: str, state: str) -> str:
    # 地址行：数字开头的行，且最好包含方位后缀（St/Ave/Rd/Blvd/Dr/Wy/Hwy/Pkwy/Ln/Ct/Way）
    for line in text.splitlines():
        line = line.strip()
        if re.match(r"^\d{1,6}\s+\w", line) and re.search(
                r"\b(st|street|ave|avenue|rd|road|blvd|boulevard|dr|drive|wy|way|"
                r"hwy|highway|pkwy|pky|parkway|ln|lane|ct|court|cir|circle|pl|place|ter)\b",
                line, re.I):
            if state.lower() in line.lower() or city.lower() in line.lower() or "," in line:
                return line
    return ""


_AREA_RE = re.compile(rf"({_NUMBER})\s*(k?)\s*{_AREA_UNIT}\b", re.I)
_AVAILABLE_AREA = re.compile(
    r"^(?:available (?:space|sf)|space available|rentable (?:area|space)|size|1 space)"
    r"(?:\s+-\s+|\s*[:|•]?\s*)", re.I)
_OFFICE_SUFFIX = re.compile(r"\s+(?:of\s+)?office space(?: available| for lease)?$", re.I)


def _parse_area(text: str, *, labeled_only: bool = False) -> str:
    """面积必须唯一。整栋面积、区间及价格中的 SF 均不能用作套间面积。"""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    sizes = set()
    for i, line in enumerate(lines):
        if "$" in line or not _AREA_RE.search(line):
            continue
        prev = lines[i - 1] if i else ""
        if re.search(r"(?:building|property|lot) size|max contiguous", line, re.I) or re.fullmatch(
                r"(?:(?:total )?(?:building|property|lot) size|max contiguous)\s*:?", prev, re.I):
            continue
        if labeled_only and not (_AVAILABLE_AREA.match(line) or _AVAILABLE_AREA.fullmatch(prev)):
            continue
        if _QUALIFIER.search(prev) or (i + 1 < len(lines) and _TRAILING.match(lines[i + 1])):
            return ""
        match = _AREA_RE.fullmatch(_OFFICE_SUFFIX.sub("", _AVAILABLE_AREA.sub("", line)))
        if not match:
            return ""
        value = float(match[1].replace(",", "")) * (1000 if match[2] else 1)
        if not value.is_integer() or value <= 0:
            return ""
        sizes.add(str(int(value)))
    return sizes.pop() if len(sizes) == 1 else ""


def _parse_phone(text: str) -> str:
    m = re.search(r"(\(\d{3}\)\s?\d{3}[- ]\d{4}|\d{3}-\d{3}-\d{4})", text)
    return m.group(1) if m else ""


def _parse_broker(text: str) -> str:
    m = re.search(r"(?:Broker|Brokered by|Listed by|Contact)\s*[:\-]?\s*([A-Z][A-Za-z .'-]{3,40})", text)
    return m.group(1).strip() if m else ""


def _detail_candidate(page, url: str, city: str = "", state: str = "") -> dict:
    """从已打开的详情页提取候选（地址/价格/经纪人/电话）。"""
    try:
        text = page.evaluate("() => document.body.innerText.slice(0, 6000)")
    except Exception:
        text = ""
    title = ""
    try:
        t = page.locator("h1").first
        if t.count():
            title = t.inner_text(timeout=3000).strip()
    except Exception:
        pass
    og = ""
    try:
        og = page.evaluate(
            "() => { const m = document.querySelector(\"meta[property='og:title']\");"
            " return m ? m.content : ''; }")
    except Exception:
        pass
    addr = _parse_address(text, city, state) or title or og
    addr = re.sub(r"\s+", " ", addr).strip(" |")
    # 同理：真地址一定含门牌号，标题/og 兜底常拿到站点名，不含数字就不采用
    if not re.search(r"\d", addr):
        addr = ""
    price = _parse_price(text)
    return {
        "address": addr,
        "price": price,
        "agent": _parse_broker(text),
        "phone": _parse_phone(text),
        "email": "",
        "area": _parse_area(text),
        # 页面明确写 "Undisclosed"/"Contact for pricing" → 没有数字价格可抓
        "undisclosed": (not price) and ("undisclosed" in (text or "").lower()
                                        or "contact for pricing" in (text or "").lower()),
        "listing_url": url,
    }


# cross_lookup 仍使用原有共享配置。本站列表和手动详情单独打开。
_PROFILE = "chrome_profile_feeds"

# 保留原有的跨任务请求间隔和本地统计。
_MIN_GAP = 12.0       # 相邻两次请求的最小间隔（秒）
_JITTER = 4.0         # 随机抖动，避免固定间隔本身成为机器特征
_BURST = 3            # 连续请求达到该次数后插入一次长冷却
_COOL = 90.0          # 长冷却时长（秒）
# 自动流程只抓搜索页，详情字段由流水线的现有交叉查询补充。
NO_DETAIL_PAGE = True
_STATE = config.DATA_DIR / "loopnet_state.json"
_throttle_lock = threading.Lock()
_last_req = {"t": 0.0, "n": 0}


def _load_state() -> dict:
    today = time.strftime("%Y-%m-%d")
    try:
        d = json.loads(_STATE.read_text(encoding="utf-8"))
        if isinstance(d, dict) and d.get("date") == today:
            return d
    except Exception:
        pass
    return {"date": today, "reqs": 0, "blocks": 0}


def _save_state(d: dict) -> None:
    try:
        _STATE.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _throttle() -> None:
    """串行限制请求，记录拒绝次数以延长后续间隔。"""
    with _throttle_lock:
        st = _load_state()
        factor = 1 + min(int(st.get("blocks", 0)), 3) * 0.6      # 最多放慢到 2.8 倍
        gap = _MIN_GAP * factor + random.uniform(0, _JITTER * factor)
        wait = _last_req["t"] + gap - time.time()
        if wait > 0:
            browser.interruptible_sleep(wait)
        _last_req["n"] += 1
        if _last_req["n"] % _BURST == 0:
            browser.interruptible_sleep((_COOL + random.uniform(0, 15)) * factor)
        _last_req["t"] = time.time()
        st["reqs"] = int(st.get("reqs", 0)) + 1
        _save_state(st)


def _record_block() -> None:
    with _throttle_lock:
        st = _load_state()
        st["blocks"] = int(st.get("blocks", 0)) + 1
        _save_state(st)


def _search_url(city: str, state: str, price_min: int, price_max: int, page_no: int) -> str:
    """LoopNet 页码走路径段：/for-lease/2/?pr=0-2000。
    注意 &pg=2 这种 query 参数会被静默忽略（永远返回第 1 页，实测确认）。"""
    base = f"{_BASE}/search/commercial-real-estate/{_slug(city, state)}/for-lease/"
    if page_no > 1:
        base += f"{page_no}/"
    return f"{base}?pr={price_min}-{price_max}"


def _parse_total_pages(page) -> int:
    """从分页条读总页数（"Showing Results 1 - 40, Page 1 of 19"），
    兜底取 data-page 最大值；无分页条则视为只有 1 页。"""
    try:
        txt = page.evaluate(
            "() => { const e = document.querySelector('.pagination__range');"
            " return e ? e.innerText : ''; }") or ""
        m = re.search(r"of\s+([\d,]+)", txt, re.I)
        if m:
            return max(int(m.group(1).replace(",", "")), 1)
    except Exception:
        pass
    try:
        vals = page.eval_on_selector_all(
            "[data-page]", "els => els.map(e => parseInt(e.dataset.page, 10))"
                           ".filter(n => n > 0)")
        if vals:
            return max(vals)
    except Exception:
        pass
    return 1


def search_candidates(city: str, state: str, price_min: int, price_max: int,
                      limit: int = 6, tag: str = "search", page: int = 1) -> dict:
    """直接打开搜索页，确认有挂牌后再解析分页。"""
    page_no = max(int(page or 1), 1)
    url = _search_url(city, state, price_min, price_max, page_no)
    page = None
    try:
        page = browser.new_listing_page()
        _throttle()
        cards, meta = listing_access.search_page(page, "LoopNet", url, _LIKING_JS,
                                                 f"{tag}_loopnet")
        if not cards:
            if meta.get("blocked"):
                _record_block()
            return meta
        total_pages = _parse_total_pages(page)
        info = paginate.check(page, page_no)
        if page_no > 1 and info["page_ok"] is False:
            return {"status": "warn", "not_found": True, "page_ok": False,
                    "message": f"LoopNet 第 {page_no} 页超出末页"
                               f"（站点回落到第 {info['actual']} 页）",
                    "candidates": [], **meta, "total_pages": max(page_no - 1, 0)}
    except Exception as e:
        return listing_access.navigation_error("LoopNet", e)
    finally:
        browser.safe_close(page)

    candidates, seen = [], set()
    for c in cards:
        addr = _parse_address(c.get("text", ""), city, state)
        if not addr:
            continue
        key = store_norm(addr)
        if key in seen:
            continue
        seen.add(key)
        card_text = c.get("text", "") or ""
        card_price = _parse_price(card_text)
        candidates.append({
            "address": addr,
            "price": card_price,
            "agent": _parse_broker(card_text),
            "phone": _parse_phone(card_text),
            "email": "",
            "area": _parse_area(card_text),
            # 卡片自己就写"价格面议"→ 详情页也没有数字，不必再开页（每条省 8s）
            "undisclosed": (not card_price) and (
                "undisclosed" in card_text.lower()
                or "contact for pricing" in card_text.lower()),
            "listing_url": c["url"],
        })
        if len(candidates) >= limit:
            break
    msg = (f"LoopNet 第 {page_no}/{total_pages or '?'} 页采集到 {len(candidates)} 个候选房源"
           f"（区间 ${price_min}-${price_max}/月）"
           if candidates else
           f"LoopNet 第 {page_no} 页未解析到候选地址（卡片结构可能变化，已留档搜索页截图）")
    return {"status": "pass" if candidates else "warn", "message": msg,
            "candidates": candidates, **meta,
            "total_pages": total_pages, "page_ok": True}


def candidates_from_urls(urls: list) -> dict:
    """手动房源链接兜底：逐条打开详情页解析候选。"""
    candidates = []
    page = None
    shot = ""
    try:
        page = browser.new_listing_page()
        for u in urls:
            u = u.strip()
            if not u:
                continue
            try:
                _throttle()
                response = browser.goto_retry(page, u, timeout=20000, wait=5000, retries=0,
                                              return_response=True)
                status = response.status if response else None
                error = listing_access.check_access("LoopNet", status, "", "")
                if not error:
                    error = listing_access.check_access("LoopNet", status, page.title(),
                                                        page.evaluate("() => document.body.innerText"))
                if error:
                    if error.get("blocked"):
                        _record_block()
                        denied = browser.shot(page, "manual_loopnet_denied", pending_fonts=True)
                        return {**error, "candidates": candidates, "screenshot": denied}
                    continue
                shot = shot or browser.shot(page, "manual_loopnet", pending_fonts=True)
                cand = _detail_candidate(page, u)
                if cand["address"]:
                    candidates.append(cand)
            except Exception:
                continue
    except Exception as e:
        return listing_access.navigation_error("LoopNet", e)
    finally:
        browser.safe_close(page)
    return {"status": "pass" if candidates else "warn",
            "message": f"手动链接解析出 {len(candidates)} 个候选房源",
            "candidates": candidates, "screenshot": shot or ""}


_SPACES_JS = r"""
() => {
    const out = [];
    for (const tr of document.querySelectorAll("table tr")) {
        const cells = [...tr.children].map(td => (td.innerText || "").trim());
        if (cells.length < 3) continue;
        const joined = cells.join(" ");
        if (/^space/i.test(cells[0]) && /size/i.test(joined)) continue;   // 表头
        const detail = cells.slice(1).join("\n");
        if (!/\d[\d,.]*\s*(SF|sq\.?\s*ft)\b/i.test(detail)) continue;
        out.push({name: cells[0], size: detail, rate: detail});
        if (out.length >= 20) break;
    }
    return out;
}
"""


def _parse_spaces(page) -> list:
    """详情页「可用套间/空间」表：每行 = 套间名 + 面积 + 单价。
    例：["3rd Floor, Ste 302", "Office", "384 SF", "$28.00 /SF/YR", ...]
        ["33rd Floor, Ste 3320", "Office", "200 SF", "--", "$1,750 /MO", ...]"""
    try:
        rows = page.evaluate(_SPACES_JS) or []
    except Exception:
        return []
    spaces = []
    for r in rows:
        size = _parse_area(r.get("size", ""))
        rate = _parse_price(r.get("rate", ""))
        spaces.append({"name": r.get("name", ""), "size": size, "rate": rate,
                       "monthly": monthly_price(rate, size) if size else None})
    return spaces


def fetch_broker_info(listing_url: str) -> dict:
    """详情页补抓：已停用（NO_DETAIL_PAGE）。

    自动任务不再打开 LoopNet 详情页。
    价格/套间由 pipeline 走 Crexi 接口兜底（lookup_suites_by_address），
    电话/经纪人由交叉查询的 Crexi 通道（_via_crexi）补。
    返回 skipped=True 供 pipeline 识别，直接进入 Crexi 兜底分支，不开任何 LoopNet 页面。
    """
    return {"price": "", "agent": "", "phone": "", "email": "", "area": "",
            "spaces": [], "blocked": False, "skipped": True}


# 注：房间号挖掘已统一由 Smarty 承担（smarty.api_mine_suites / web_mine_suites），
# LoopNet 只负责房源采集，不再参与房间号挖掘（用户明确要求：在 Smarty 里挖）。


def store_norm(addr: str) -> str:
    from .. import store
    return store.normalize(addr)
