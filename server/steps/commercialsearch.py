"""CommercialSearch 复用 CommercialCafe 的卡片解析，按页面控件顺序换页。"""
from contextlib import closing
import re
from urllib.parse import urlsplit

from .. import browser, store
from ..addrutil import matches_location
from . import commercialcafe as _cc

_BASE = "https://www.commercialsearch.com"
DETAIL_IS_PRICE_SOURCE = True
SEQUENTIAL_PAGES = True

# 站点可能忽略 ?Page=。保留原标签页的筛选状态，仅操作结果列表的翻页控件。
_NEXT_JS = r"""
target => {
    const pager = '[class*="pagination" i], [class*="pager" i], [aria-label*="pagination" i]';
    const options = [];
    let end = false;
    for (const el of document.querySelectorAll('a,button,[role="button"],[data-page]')) {
        if (!el.getClientRects().length || getComputedStyle(el).visibility !== "visible" ||
            el.closest('footer,header,[class*="carousel" i],[class*="slider" i]')) continue;
        const label = (el.getAttribute("aria-label") || el.title || el.innerText || "").trim();
        const inPager = el.closest(pager);
        const more = /^(?:load|show|view) more (?:listings|results|properties)$/i.test(label) ||
            (/^(?:load|show|view) more$/i.test(label) &&
             (inPager || el.closest('[class*="results" i],[class*="listings" i]')) &&
             !el.closest('aside,form,article,[class*="filter" i],[class*="facet" i],[class*="card" i]'));
        const number = inPager && [el.dataset.page, label, (el.innerText || "").trim()]
            .some(s => s === String(target) || new RegExp("^page\\s+" + target + "$", "i").test(s || ""));
        const next = el.rel === "next" || /^next page$/i.test(label) ||
            (inPager && (/^(?:next|[›»>→])$/i.test(label) || /next/i.test(el.className)));
        if (!more && !next && !number) continue;
        if (el.matches(':disabled,[aria-disabled="true"]') || el.closest('.disabled,[aria-disabled="true"]')) {
            if (next) end = true;
            continue;
        }
        const a = el.closest("a[href]");
        if (a && (a.origin !== location.origin || a.target === "_blank" ||
            !/^\/(?:office|commercial-real-estate)\/us\//i.test(a.pathname))) continue;
        options.push({el, priority: number ? 0 : next ? 1 : 2, kind: more ? "more" : "next"});
    }
    if (!options.length) return end ? "end" : "";
    const best = options.sort((a, b) => a.priority - b.priority)[0];
    best.el.click();
    return best.kind;
}
"""


def _on_site(url: str) -> bool:
    parts = urlsplit(url or "")
    return (parts.scheme in {"http", "https"} and
            parts.hostname in {"www.commercialsearch.com", "commercialsearch.com"})


def _detail_url(url: str) -> bool:
    return _on_site(url) and urlsplit(url).path.startswith("/commercial-property/")


def _read_cards(pg, previous: set) -> dict:
    """等待异步换页，卡片次序、追踪参数和末尾斜杠变化不算新挂牌。"""
    cards, prior = {}, None
    for _ in range(8):
        try:
            raw = [c for c in pg.evaluate(_cc._CARDS_JS) or [] if _detail_url(c.get("url"))]
            cards = {store.canonical_listing_url(c["url"]): c for c in raw if _cc._address(c.get("text") or "")}
        except Exception:
            cards, prior = {}, None  # 切换 document 时重试
            pg.wait_for_timeout(500)
            continue
        if cards.keys() - previous and cards == prior and len(cards) == len(raw):
            break
        prior = cards
        pg.wait_for_timeout(550)
    return cards


def _stop(message: str, shot: str = "", status: str = "warn") -> dict:
    return {"status": status, "message": f"CommercialSearch {message}", "candidates": [],
            "screenshot": shot, "total_pages": 0, "last_page": True, "page_ok": False}


def search_pages(city: str, state: str, price_min: int, price_max: int,
                 limit: int | None = None, tag: str = "search"):
    """在同一标签页读取新挂牌。未证实后续页可用时，只结束本来源。"""
    pg = None
    try:
        pg = browser.new_page_in(_cc._PROFILE)
        url = _cc._list_url(city, state, 1, _BASE, price_max=price_max)
        browser.goto_retry(pg, url, timeout=60000, wait=2000)
        seen, addresses = set(), set()
        mode, number = "", 1
        while True:
            _cc._wait_challenge(pg)
            cards = _read_cards(pg, seen)
            body = (pg.evaluate("() => document.body.innerText") or "").lower()
            shot = browser.shot(pg, f"{tag}_commercialsearch")
            if not _on_site(pg.url) or re.fullmatch(
                r"/(?:commercial-real-estate|office)/us/[a-z]{2}/?", urlsplit(pg.url).path, re.I
            ):
                yield _stop("搜索未停留在指定城市，忽略该页", shot)
                return
            if not cards:
                blocked = any(k in body for k in _cc._BLOCK_KEYWORDS)
                yield _stop("页面被拦截" if blocked else f"第 {number} 页无可读取的挂牌",
                            shot, "fail" if blocked else "warn")
                return
            meta = pg.evaluate(_cc._PAGES_JS) or {}
            current = int(meta.get("current") or 0)
            total = int(meta.get("totalListings") or 0)
            linked = int(meta.get("maxPage") or 0)
            estimate = max(linked, (total + 29) // 30)
            marker = None if not current or mode == "more" else current == number
            if marker is False:
                yield _stop(f"请求第 {number} 页实际显示第 {current} 页，停止翻页", shot)
                return
            fresh = cards.keys() - seen
            if not fresh and not (marker and linked > number):
                yield _stop(f"第 {number} 页没有新挂牌，停止重复读取", shot)
                return
            seen.update(cards)
            candidates = []
            outside = 0
            for key, card in cards.items():
                if key not in fresh:
                    continue
                parsed = _cc._parse_card(card.get("text", ""))
                address = parsed["address"]
                if not address:
                    continue
                if not matches_location(address, city, state):
                    outside += 1
                    continue
                norm = store.normalize(address)
                if norm in addresses:
                    continue
                addresses.add(norm)
                candidates.append({**parsed, "listing_url": card["url"], "source": "commercialsearch",
                                   "agent": "", "phone": "", "email": "", "spaces": []})
                if limit and len(candidates) >= limit:
                    break
            msg = (f"CommercialSearch 第 {number} 页读取 {len(cards)} 条，"
                   f"新增 {len(candidates)} 个本市候选，排除 {outside} 个异地挂牌")
            yield {"status": "pass" if candidates else "warn", "message": msg,
                   "candidates": candidates, "screenshot": shot, "total_pages": estimate,
                   "page_ids": list(cards), "page_ok": marker}
            mode = pg.evaluate(_NEXT_JS, number + 1)
            if mode == "end":
                return
            if not mode:
                # 无控件时，只有存在后页证据才试探 URL，仍校验页码及挂牌。
                if linked <= number and (not total or len(seen) >= total or estimate <= number):
                    return
                url = _cc._list_url(city, state, number + 1, _BASE, price_max=price_max)
                browser.goto_retry(pg, url, timeout=60000, wait=2000)
            else:
                pg.wait_for_timeout(700)
            number += 1
    except Exception as exc:
        yield _stop(f"读取失败，{type(exc).__name__} {str(exc)[:100]}", status="fail")
    finally:
        if pg is not None:
            browser.safe_close(pg)


def search_candidates(city: str, state: str, price_min: int, price_max: int,
                      limit: int = 30, tag: str = "search", page: int = 1) -> dict:
    """兼容单页调用，流水线通过 search_pages 在同一标签页翻页。"""
    target = max(1, int(page or 1))
    with closing(search_pages(city, state, price_min, price_max, limit, tag)) as pages:
        for idx, result in enumerate(pages, 1):
            if idx == target or result.get("last_page"):
                return result
    return _stop(f"没有第 {target} 页")


def _detail_fields(data: dict) -> dict:
    """CommercialSearch 用 Space Type 定位一行，房号也可能是纯数字或自定义名称。"""
    body = data.get("body") or ""
    body = re.split(r"(?im)^\s*(?:nearby (?:properties|listings)|similar (?:properties|listings)|"
                    r"other properties|you may also like)\b", body, maxsplit=1)[0]
    header = re.search(r"(?im)^\s*Space Available For Lease\s+(\d+)\s*$", body)
    if not header:
        return _cc._detail_fields(data)
    info = _cc._detail_fields(data)
    # 不能让全页的年单价乘以物业总面积。只用表格之前的地址核对挂牌。
    info.update(address=_cc._address(body[:header.start()]), price="", area="",
                price_uncertain=True, spaces=[])
    if not info["address"]:
        return info
    lines = []
    for raw in body[header.end():].splitlines():
        line = raw.strip()
        if _cc._END.match(line) or re.match(r"(?i)^(?:other properties|you may also like)\b", line):
            break
        if line:
            lines.append(line)
    starts = [i for i, line in enumerate(lines) if line.casefold() == "space type" and i]
    if not starts or len(starts) != int(header[1]):
        return info
    for i, end in zip(starts, [j - 1 for j in starts[1:]] + [len(lines)]):
        name = lines[i - 1]
        if (name.casefold() in {"see more", "see less", "attachments", "photos", "video", "sublease",
                                 "space type", "floor", "yes", "no", "lease rate", "total space available"}
                or (i >= 2 and lines[i - 2].casefold() in {"floor", "lease rate", "total space available",
                                                          "divisible space", "status", "space type"})
                or "$" in name):
            continue
        if re.fullmatch(r"\d+[A-Za-z]?", name):
            name = "Suite " + name
        block = lines[i:end]
        text = "\n".join(block)
        if _cc._UNAVAILABLE.search(text) or _cc._UNAVAILABLE.search(name):
            continue
        labels = [line.casefold() for line in block]
        quote = size = ""
        if labels.count("lease rate") == 1 and labels.count("total space available") == 1:
            j, k = labels.index("lease rate"), labels.index("total space available")
            if k == j + 2 and k + 1 < len(block):
                quote, size = block[j + 1], block[k + 1]
        rate, area, uncertain = _cc._terms(quote + "\n" + size)
        if not _cc._SIZE_RE.fullmatch(size):
            area = ""
        if not _cc._PRICE_RE.fullmatch(quote):
            rate = ""
        uncertain = bool(uncertain or not area or not rate or _cc._BY_SEAT.search(text)
                         or re.search(r"(?im)^(?:\+|(?:and up|starting at|from|per month|per year)\b)", text))
        monthly = _cc.monthly_price(rate, area) if not uncertain else None
        info["spaces"].append({"name": name, "size": area, "rate": rate,
                               "monthly": round(monthly, 2) if monthly else None,
                               "price_uncertain": uncertain})
    return info


def fetch_broker_info(listing_url: str) -> dict:
    if not _detail_url(listing_url):
        return {"gone": True}
    data = _cc.fetch_broker_info(listing_url, parse_detail=_detail_fields)
    return data if data.get("address") or data.get("gone") else {"unverified_address": True}


def candidates_from_urls(urls: list) -> dict:
    return _cc.candidates_from_urls([u.strip() for u in urls if u and _detail_url(u.strip())],
                                    fetch=fetch_broker_info)
