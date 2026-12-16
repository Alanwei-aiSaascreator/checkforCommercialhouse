"""步骤1（数据源）：CityFeet 商业地产出租房源采集（搜索页 + 详情页）。

与 LoopNet / Crexi 同构：返回同样的候选结构
  candidates: [{address, price, agent, phone, email, area, listing_url, spaces}]

实测结构（Louisville, KY）：
  * 列表页 /cont/<city-slug>/office-space-for-lease?pgnum=N，每页 30 条
    （`?page=2` 无效、`/2` 报 0 条，真正的翻页参数是 pgnum）
  * 卡片是 <article>，**内部没有链接**，详情 URL 在祖先 <a> 上
    （article.closest('a[href*="/cont/listing/"]')）
  * 卡片文案：街址 / 城市, 州 邮编 / 价格 / 面积 / Built 年份 / 类型
  * 详情页顶部直接给「每月总租金区间」：$938 - $1,500 USD/MO
  * 套间表是 <tr>：1st Floor Ste 12 | Office | 1,500 SF | $12.00 USD/SF/YR
  * 经纪人姓名 + 电话是明文（tel: 链接），比 Crexi 友好（Crexi 打码）

价格口径以详情页为准（卡片多为 $/SF/YR，面积是区间，按它折算会误杀小套间）。
"""
import re

from .. import browser
from . import listing_access, paginate
from .loopnet import _parse_area, _parse_price, monthly_price

_BASE = "https://www.cityfeet.com"
DETAIL_IS_PRICE_SOURCE = True
PAGE_OK_SIGNAL = True      # 当前页从 <title> 的 "- Page N -" 读，越界时回落第 1 页

_PTYPE = "office"          # office / industrial / retail / flex

_CARDS_JS = r"""
() => [...document.querySelectorAll("article")].map(a => {
    const link = a.closest('a[href*="/cont/listing/"]');
    return {url: link ? link.href : "", text: (a.innerText || "").slice(0, 400)};
}).filter(c => c.text)
"""

_PAGES_JS = r"""
() => {
    const nums = [...document.querySelectorAll("a[href*='pgnum']")]
        .map(a => parseInt((/pgnum=(\d+)/.exec(a.getAttribute("href") || "") || [])[1] || 0))
        .filter(n => n > 0);
    return nums.length ? Math.max(...nums) : 0;
}
"""

_DETAIL_JS = r"""
() => {
    const body = document.body.innerText || "";
    const rows = [...document.querySelectorAll("tr")].map(t =>
        [...t.querySelectorAll("td,th")].map(c => (c.innerText || "").trim()).filter(Boolean))
        .filter(r => r.length >= 3 && r.some(c => /sq\s*ft|sf/i.test(c)));
    const tel = document.querySelector("a[href^='tel:']");
    const mail = document.querySelector("a[href^='mailto:']");
    return {body: body.slice(0, 6000), rows: rows.slice(0, 20),
            tel: tel ? tel.getAttribute("href").replace("tel:", "") : "",
            mail: mail ? mail.getAttribute("href").replace("mailto:", "") : ""};
}
"""


def _slug(city: str, state: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", f"{city}".strip().lower()).strip("-")


def _list_url(city: str, page: int) -> str:
    url = f"{_BASE}/cont/{_slug(city, '')}/{_PTYPE}-space-for-lease"
    return f"{url}?pgnum={page}" if page > 1 else url


_CITY_LINE = re.compile(r"^(.+?),\s*([A-Z]{2})\s+(\d{5})")


def _parse_card(text: str) -> dict:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    addr = ""
    for i, ln in enumerate(lines):
        if _CITY_LINE.match(ln) and i > 0:
            addr = f"{lines[i - 1]}, {ln}"
            break
    price = _parse_price(text)
    undisclosed = "rate upon request" in (text or "").lower() or not price
    return {"address": re.sub(r"\s+", " ", addr).strip(" |,"), "price": price,
            "area": _parse_area(text), "undisclosed": undisclosed}


def _monthly_from_text(text: str):
    """保留原始报价。范围、起价、多个金额或单价均不能直接当成月租。"""
    price = _parse_price(text)
    return monthly_price(price), price


def _spaces_from_rows(rows: list) -> list:
    """同一行对应一个套间。保留有歧义的行，防止回退到整栋价格。"""
    out = []
    for row in rows or []:
        if len(row) < 2:
            continue
        detail = "\n".join(row[1:])
        if not re.search(r"\d[\d,.]*\s*(?:SF|sq\.?\s*ft)\b", detail, re.I):
            continue
        size = _parse_area(detail)
        rate = _parse_price(detail)
        out.append({"name": row[0], "size": size, "rate": rate,
                    "monthly": monthly_price(rate, size) if size else None})
    return out


def _agent_from_body(body: str) -> str:
    """详情页经纪人区块：姓名在上、经纪公司在下（实测 Sohan Nigam / 502-305-7711 / Nigam Retail Complex）。"""
    lines = [ln.strip() for ln in (body or "").splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        if re.fullmatch(r"\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}", ln):
            name = lines[i - 1] if i > 0 else ""
            company = lines[i + 1] if i + 1 < len(lines) else ""
            if company and re.search(r"first name|last name|phone|email", company, re.I):
                company = ""
            return f"{name}（{company}）" if name and company else (name or company)
    return ""


def search_candidates(city: str, state: str, price_min: int, price_max: int,
                      limit: int = 30, tag: str = "search", page: int = 1) -> dict:
    page_no = max(int(page or 1), 1)
    url = _list_url(city, page_no)
    pg = None
    try:
        pg = browser.new_listing_page()
        cards, meta = listing_access.search_page(pg, "CityFeet", url, _CARDS_JS,
                                                 f"{tag}_cityfeet")
        if not cards:
            return meta
        # 分页条最大页码（?pgnum=N）。读不到会返回 0 → pipeline 会退化为逐页探测
        try:
            total = int(pg.evaluate(_PAGES_JS) or 0)
        except Exception:
            total = 0
        # CityFeet 页面没有 aria-current 之类的标记，当前页只写在 <title>：
        #   第 1 页 "Chicago Office Space For Lease - CityFeet"
        #   第 3 页 "Chicago Office Space For Lease - Page 3 - CityFeet"
        cur = 0
        try:
            title = pg.title() or ""
            m = re.search(r"-\s*Page\s*(\d+)\s*-", title, re.I)
            cur = int(m.group(1)) if m else (1 if "for lease" in title.lower() else 0)
        except Exception:
            cur = 0
        if page_no > 1 and cur and cur != page_no:
            r = paginate.out_of_range(page_no, cur)
            r["message"] = f"CityFeet 第 {page_no} 页超出末页（站点回落到第 {cur} 页）"
            r.update(meta)
            r["total_pages"] = total      # 分页条是准的，直接把真值带给上层
            return r
    except Exception as e:
        return listing_access.navigation_error("CityFeet", e)
    finally:
        browser.safe_close(pg)

    candidates, seen = [], set()
    for c in cards:
        parsed = _parse_card(c.get("text", ""))
        addr = parsed["address"]
        if not addr or re.search(r"^\D*$", addr):
            continue
        key = re.sub(r"[^a-z0-9]+", "", addr.lower())
        if key in seen:
            continue
        seen.add(key)
        candidates.append({
            "address": addr,
            "price": parsed["price"],
            "agent": "",
            "phone": "",
            "email": "",
            "area": parsed["area"],
            "undisclosed": parsed["undisclosed"],
            "listing_url": c.get("url", ""),
            "spaces": [],
        })
        if len(candidates) >= limit:
            break

    msg = (f"CityFeet 第 {page_no}/{total or '?'} 页采集到 {len(candidates)} 个候选"
           f"（{city} {_PTYPE} 出租；价格以详情页为准）"
           if candidates else f"CityFeet 第 {page_no} 页未解析到候选")
    return {"status": "pass" if candidates else "warn", "message": msg,
            "candidates": candidates, **meta, "total_pages": total,
            "page_ok": True}


def fetch_broker_info(listing_url: str) -> dict:
    """详情页补抓：月租区间 / 套间表 / 经纪人 / 电话 / 邮箱。"""
    info = {"price": "", "agent": "", "phone": "", "email": "", "area": "",
            "spaces": [], "photo_urls": []}
    if not listing_url:
        return info
    pg = None
    try:
        pg = browser.new_listing_page()
        response = browser.goto_retry(pg, listing_url, timeout=20000, wait=1500, retries=0,
                                      return_response=True)
        status = response.status if response else None
        error = listing_access.check_access("CityFeet", status, "", "")
        if error:
            return {**info, **error, "http_status": status}
        data = {}
        for _ in range(8):
            if browser.stop_requested():
                return info
            data = pg.evaluate(_DETAIL_JS) or {}
            if (data.get("rows") or []) or data.get("body"):
                break
            pg.wait_for_timeout(1000)
        body = data.get("body") or ""
        error = listing_access.check_access("CityFeet", status, pg.title(), body)
        if error:
            return {**info, **error, "http_status": status}
        _, info["price"] = _monthly_from_text(body)
        info["spaces"] = _spaces_from_rows(data.get("rows") or [])
        info["area"] = _parse_area(body, labeled_only=True)
        info["phone"] = (data.get("tel") or "").strip()
        info["email"] = (data.get("mail") or "").strip()
        info["agent"] = _agent_from_body(body)
    except Exception as e:
        return {**info, **listing_access.navigation_error("CityFeet", e)}
    finally:
        browser.safe_close(pg)
    return info


def candidates_from_urls(urls: list) -> dict:
    """手动链接兜底：逐条打开 CityFeet 详情页解析候选。"""
    out = []
    for u in urls or []:
        u = (u or "").strip()
        if not u:
            continue
        info = fetch_broker_info(u)
        if info.get("blocked"):
            return {**info, "candidates": out}
        if not info.get("price") and not info.get("agent"):
            continue
        out.append({"address": "", "price": info.get("price", ""), "agent": info.get("agent", ""),
                    "phone": info.get("phone", ""), "email": info.get("email", ""),
                    "area": info.get("area", ""), "undisclosed": False,
                    "listing_url": u, "spaces": info.get("spaces") or []})
    return {"status": "pass" if out else "warn",
            "message": f"手动链接解析出 {len(out)} 个候选", "candidates": out, "screenshot": ""}
