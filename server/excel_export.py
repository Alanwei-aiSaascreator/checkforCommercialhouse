"""SOP 输出物：核查结果导出 Excel。

格式对齐用户样例（微信文件《（7个预算 2000 一个月）加洲.xlsx》）：
  列：编码 | 序号 | 地址 | 价格 | 面积 | 中介姓名 | 电话 | 网址 | smarty截图 | 房源照片 | 查重截图 | 邮箱
  smarty截图/房源照片/查重截图 直接内嵌图片（样例为 WPS DISPIMG，程序导出用 openpyxl 原生图片）。
  截图文件按文件名归类：*smarty* / *photo*（数据源房源照片，不用 Google 街景图） / *opencorp*。
"""
import time
from pathlib import Path

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from . import config, store
from . import browser

COLUMNS = ["编码", "序号", "地址", "价格", "面积/人数", "中介姓名", "电话",
           "网址", "smarty截图", "房源照片", "查重截图", "邮箱", "数据源"]

# 列宽（字符数；截图列略宽以容纳缩略图）
_WIDTHS = [8, 6, 42, 10, 9, 16, 15, 40, 16, 16, 16, 26, 12]
_IMG_W = 150  # 内嵌图显示宽度（像素）
_ROW_H = 100  # 截图行高（像素换算 pt：px * 0.75）


def _price_display(price: str, area: str) -> str:
    """价格列直接写「该套间/该房源一个月多少钱」。
    挂牌价常见 $16.00 SF/YR 这种每英尺单价，甲方看不懂；
    按 面积 × 每英尺单价 ÷ 12 折成月租显示（算不出则保留原文）。"""
    try:
        from .steps.loopnet import monthly_price

        monthly = monthly_price(price, area)
    except Exception:
        monthly = None
    if monthly is None:
        return price or ""
    return f"${monthly:,.0f}/月"


_SOURCE_NAMES = {
    "loopnet": "LoopNet",
    "crexi": "Crexi",
    "cityfeet": "CityFeet",
    "commercialcafe": "CommercialCafe",
    "commercialsearch": "CommercialSearch",
    "officespace": "OfficeSpace",
    "cbre": "CBRE",
}


def _source_display(source: str) -> str:
    """数据源列：7 个数据源都要有中文/品牌名（否则导出这列是空的）。"""
    s = (source or "").strip().lower()
    return _SOURCE_NAMES.get(s, s.upper() if s else "")


def _classify_shots(screenshots: list) -> tuple:
    """把记录的截图归到 smarty / 房源照片 / 查重 三类。

    房源照片列：只取数据源房源照片（文件名含 photo），**绝不用 Google 街景图**
    （用户明确要求；maps/streetview 文件一律不入此列）。最多 2 张并排。"""
    s_shot = oc_shot = ""
    photos: list = []
    for p in screenshots or []:
        low = Path(p).name.lower()
        if "smarty" in low and not s_shot:
            s_shot = p
        elif "photo" in low and len(photos) < 2:
            photos.append(p)
        elif "opencorp" in low and not oc_shot:
            oc_shot = p
    return s_shot, photos, oc_shot


def _embed(ws, col_idx: int, row_idx: int, img_path: str, offset_col: int = 0):
    """把图片内嵌到 (row_idx, col_idx+offset_col) 单元格，等比缩放到 _IMG_W 宽。
    offset_col 用于房源照片多张并排（每张占 2 列宽度的偏移用像素算，不占列）。"""
    if not img_path or not Path(img_path).is_file():
        if offset_col == 0:   # 只有第一格才写提示文字（避免多张时重复写）
            ws.cell(row=row_idx, column=col_idx,
                    value="无房源照片" if "photo" in str(img_path).lower() else
                          ("截图缺失" if img_path else ""))
        return
    try:
        img = XLImage(img_path)
        ratio = min(_IMG_W / img.width, 96 / max(img.height, 1))
        img.width = int(img.width * ratio)
        img.height = int(img.height * ratio)
        # 多张并排：向右偏移 _IMG_W 像素（EMU 换算 1px≈9525EMU）
        anchor_cell = f"{get_column_letter(col_idx)}{row_idx}"
        if offset_col:
            from openpyxl.drawing.spreadsheet_drawing import OneCellAnchor, AnchorMarker
            from openpyxl.utils.units import pixels_to_EMU
            marker = AnchorMarker(col=col_idx - 1, colOff=pixels_to_EMU(offset_col * _IMG_W + 4),
                                  row=row_idx - 1, rowOff=0)
            img.anchor = OneCellAnchor(_from=marker,
                                       ext=__import__("openpyxl.drawing.xdr", fromlist=["XDRPositiveSize2D"])
                                       .XDRPositiveSize2D(pixels_to_EMU(img.width),
                                                          pixels_to_EMU(img.height)))
        else:
            img.anchor = anchor_cell
        ws.add_image(img)
    except Exception:
        if offset_col == 0:
            ws.cell(row=row_idx, column=col_idx, value="截图加载失败")


_BACKFILL_STATE = {"running": False, "done": 0, "total": 0, "stop": False,
                   "mode": "", "ok": 0}


def backfill_status() -> dict:
    """后台补图进度（/api/export 挂起前前端可轮询 /api/photo-backfill-status）。"""
    return dict(_BACKFILL_STATE)


def _backfill_write_back(rid: int, paths: list) -> None:
    """把补到的图并进记录 screenshots（重新读库合并，避免覆盖并发写入）。"""
    cur = store.get_record(rid) or {}
    shots = [s for s in (cur.get("screenshots") or []) if s]
    shots += [p for p in paths if p and p not in shots]
    store.update_record(rid, screenshots=shots)


def _backfill_one(r: dict, mode: str) -> list:
    """按 mode 抓一条记录的展示图：source=数据源原图，streetview=街景兜底。"""
    from .steps import streetview

    rid = r["id"]
    tag = f"r{rid}"
    if mode == "source":
        url = (r.get("listing_url") or "").strip()
        if not url:
            return []
        try:
            return streetview.grab_listing_photos(url, tag=tag) or []
        except Exception:
            return []
    addr = (r.get("address") or "").strip()
    if not addr:
        return []
    try:
        return streetview.grab_streetview_as_photo(addr, tag) or []
    except Exception:
        return []


def _backfill_parallel(records: list) -> None:
    """并行版后台补图：多个工人线程各持独立 Chrome 配置目录同时抓，
    数据源原图失败当场转街景兜底，全部永久写回数据库。"""
    import queue as _queue
    import threading

    need = []
    for r in records:
        shots = r.get("screenshots") or []
        if not any("photo" in Path(p or "").name.lower() for p in shots):
            if (r.get("address") or "").strip() or (r.get("listing_url") or "").strip():
                need.append(r)
    _BACKFILL_STATE["total"] = len(need)
    if not need:
        return

    total = len(need)
    n_workers = 2
    q = _queue.Queue()
    for r in need:
        q.put(r)
    lock = threading.Lock()
    print(f"[导出兜底] {total} 条记录无房源照片，后台并行补图开始"
          f"（{n_workers} 线程，数据源原图 → 街景兜底）...")

    def source_worker(wid: int) -> None:
        ns = f"_w{wid + 1}"   # _w2/_w3…独立配置目录，绝不与主配置或彼此冲突
        browser.set_worker_ns(ns)
        try:
            while not _BACKFILL_STATE["stop"]:
                try:
                    r = q.get_nowait()
                except _queue.Empty:
                    return
                rid = r["id"]
                paths = _backfill_one(r, "source")
                if paths:
                    _backfill_write_back(rid, paths)
                    with lock:
                        _BACKFILL_STATE["ok"] += 1
                        _BACKFILL_STATE["done"] += 1
                    print(f"  [原图{wid}] #{rid} ✓ 数据源原图 {len(paths)} 张"
                          f"（{_BACKFILL_STATE['done']}/{total}）")
                else:
                    # 数据源拿不到，当场转街景兜底（不再排第二轮）
                    sv = _backfill_one(r, "streetview")
                    with lock:
                        done = _BACKFILL_STATE["done"] = _BACKFILL_STATE["done"] + 1
                        if sv:
                            _BACKFILL_STATE["ok"] += 1
                    if sv:
                        _backfill_write_back(rid, sv)
                        print(f"  [原图{wid}] #{rid} ✓ Google 街景充当展示图（{done}/{total}）")
                    else:
                        print(f"  [原图{wid}] #{rid} ✗ 数据源与街景均不可得（{done}/{total}）")
                q.task_done()
        finally:
            try:
                browser.close_current()   # 只关本线程自己的 Chrome
            except Exception:
                pass

    threads = [threading.Thread(target=source_worker, args=(i,),
                                daemon=True, name=f"photo-backfill-w{i}")
               for i in range(n_workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def _backfill_worker(records: list) -> None:
    """后台线程入口：并行补图并永久写回记录。导出本身不再等它。"""
    try:
        _backfill_parallel(records)
    finally:
        print(f"[导出兜底] 后台补图结束（本轮成功 {_BACKFILL_STATE['ok']}"
              f"/{_BACKFILL_STATE['total']}），下次导出直接用现成图。")
        _BACKFILL_STATE["running"] = False


def start_photo_backfill_async(records: list) -> bool:
    """启动后台补图线程。已有线程在跑则返回 False（不重复开）。"""
    import threading
    if _BACKFILL_STATE["running"]:
        return False
    _BACKFILL_STATE.update(running=True, done=0, total=0, stop=False,
                           mode="parallel", ok=0)
    threading.Thread(target=_backfill_worker, args=(records,),
                     daemon=True, name="photo-backfill").start()
    return True


def export_records(records: list, sheet_name: str = "核查通过记录",
                   out_path: str = "") -> str:
    """records：store.list_records() 过滤后的列表（顺序按导出先后）。返回 xlsx 路径。

    缺照片的记录不在本次导出里等（导出立即完成）；后台线程补图写库，
    下次导出就带上。前端在导出后轮询 /api/photo-backfill-status 提示用户。"""
    missing = [r for r in records
               if not any("photo" in Path(p or "").name.lower()
                          for p in (r.get("screenshots") or []))
               and ((r.get("address") or "").strip()
                    or (r.get("listing_url") or "").strip())]
    if missing:
        # 先复用库里现成的：上次后台补图可能刚写完
        fresh = {r["id"]: r for r in store.list_records()}
        for r in records:
            if r["id"] in fresh:
                r["screenshots"] = fresh[r["id"]].get("screenshots") or r.get("screenshots")
        still = [r for r in records
                 if not any("photo" in Path(p or "").name.lower()
                            for p in (r.get("screenshots") or []))
                 and ((r.get("address") or "").strip()
                      or (r.get("listing_url") or "").strip())]
        if still:
            started = start_photo_backfill_async(still)
            print(f"[导出兜底] {len(still)} 条缺照片，本次导出先用现有图；"
                  f"后台补图{'已启动' if started else '进行中'}，下次导出自动带上。")

    wb = Workbook()
    ws = wb.active
    ws.title = (sheet_name or "核查记录")[:31]  # Excel sheet 名上限 31 字符
    header_font = Font(name="Arial", bold=True, color="FFFFFF", size=11)
    header_fill = PatternFill("solid", start_color="0B6B4F")
    body_font = Font(name="Arial", size=11)
    center = Alignment(horizontal="center", vertical="center")
    left = Alignment(horizontal="left", vertical="center", wrap_text=True)
    thin = Border(*[Side(style="thin", color="D1D5DB")] * 4)

    # 表头
    for c, name in enumerate(COLUMNS, 1):
        cell = ws.cell(row=1, column=c, value=name)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center
        cell.border = thin
        ws.column_dimensions[get_column_letter(c)].width = _WIDTHS[c - 1]
    ws.row_dimensions[1].height = 22

    for i, r in enumerate(records, 1):
        row = i + 1
        s_shot, photos, oc_shot = _classify_shots(r.get("screenshots"))
        values = [
            "",                      # 编码（内部编码，留空由人工补）
            i,                       # 序号
            r.get("address", ""),
            _price_display(r.get("price", ""), r.get("area", "")),
            r.get("area", ""),
            r.get("agent", ""),
            r.get("phone", ""),
            r.get("listing_url", ""),
            "", "", "",              # 三个截图列由内嵌图片填充
            r.get("email", ""),
            _source_display(r.get("source", "")),
        ]
        for c, v in enumerate(values, 1):
            cell = ws.cell(row=row, column=c, value=v)
            cell.font = body_font
            cell.border = thin
            cell.alignment = left if c in (3, 8, 12) else center
        _embed(ws, 9, row, s_shot)
        # 房源照片列（第 10 列）：数据源房源照片最多 2 张并排，无则写「无房源照片」
        if photos:
            for k, ph in enumerate(photos):
                _embed(ws, 10, row, ph, offset_col=k)
        else:
            _embed(ws, 10, row, "")
            ws.cell(row=row, column=10, value="无房源照片")
        _embed(ws, 11, row, oc_shot)
        ws.row_dimensions[row].height = _ROW_H * 0.75

    if not out_path:
        out_dir = config.DATA_DIR / "exports"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = str(out_dir / f"核查导出_{time.strftime('%Y%m%d_%H%M%S')}.xlsx")
    wb.save(out_path)
    return out_path
