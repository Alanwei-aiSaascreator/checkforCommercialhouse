"""历史全量核查记录导出脚本（可拷到任意设备、对当地数据库执行）。

用途：把 data/app.db 里现有的**全部**核查记录导出成一个 Excel，
      不只看「通过」，不依赖网页 /api/export，不需要服务在运行。

特点：
  * 全量：默认导出 records 表所有记录（本机 2243 条：通过 + 不通过）。
  * 全字段：结论、数据源、地址、价格、面积、中介、电话、邮箱、网址、
            备注、步骤1~4、截图路径、创建时间、三套固定序号等一个不少。
  * 分 sheet：全部记录 / 通过 / 不通过 / 每个数据源各一张。
  * 截图以「文件路径文本」保留（原样，跨设备可读）；加 --images 才把
    本机真实存在的图片内嵌进 Excel（webp 自动转 png，规避 openpyxl
    在 Windows 上 KeyError '.webp' 的坑）。默认不内嵌，导出快、体积小。
  * 不触发后台补图、不调用 Smarty/AI、不消耗任何额度、不改数据库。
  * 跨设备通用：路径都基于脚本所在目录；也可 --db / --out 显式指定。

用法（在目标设备项目根目录，用该设备的 venv python 执行）：
  .venv\\Scripts\\python.exe export_all_records.py
  .venv\\Scripts\\python.exe export_all_records.py --db D:\\path\\to\\app.db
  .venv\\Scripts\\python.exe export_all_records.py --out D:\\历史全量.xlsx
  .venv\\Scripts\\python.exe export_all_records.py --images           # 内嵌存在的截图（慢、文件大）
  .venv\\Scripts\\python.exe export_all_records.py --images --only-pass  # 只给通过的 82 条内嵌图

输出默认写到 data/exports/历史全量导出_YYYYMMDD_HHMMSS.xlsx。
"""
import argparse
import json
import mimetypes
import os
import sqlite3
import sys
import time
from pathlib import Path

# Windows 的 mimetypes 不认 webp，openpyxl 内嵌 webp 会 KeyError '.webp'
mimetypes.add_type("image/webp", ".webp")

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(_ROOT))

_SOURCE_NAMES = {
    "loopnet": "LoopNet", "crexi": "Crexi", "cityfeet": "CityFeet",
    "commercialcafe": "CommercialCafe", "commercialsearch": "CommercialSearch",
    "officespace": "OfficeSpace", "cbre": "CBRE",
}

# (表头, 数据库列名, 列宽)
FIELDS = [
    ("序号",            "id",            8),
    ("结论",            "conclusion",    10),
    ("数据源",          "source",        16),
    ("地址",            "address",       46),
    ("挂牌价",          "price",         22),
    ("面积/人数",       "area",          12),
    ("中介姓名",        "agent",         18),
    ("电话",            "phone",         20),
    ("邮箱",            "email",         26),
    ("网址",            "listing_url",   46),
    ("备注",            "notes",         50),
    ("步骤1",           "step1",         40),
    ("步骤2",           "step2",         40),
    ("步骤3",           "step3",         40),
    ("步骤4",           "step4",         40),
    ("截图文件",        "screenshots",   60),
    ("创建时间",        "created_at",    20),
    ("通过序号",        "seq_pass",      10),
    ("不通过序号",      "seq_fail",      11),
    ("待人工序号",      "seq_manual",    11),
]
HEADERS = [f[0] for f in FIELDS]
WIDTHS = [f[2] for f in FIELDS]
SHOT_COL = len(FIELDS)  # 截图路径列（1-based）；--images 时图片另起一列放在其后

IMG_W = 150
IMG_COL_W = 24
ROW_H_WITH_IMG = 100


def _default_db() -> Path:
    try:
        from server import config
        return Path(config.DB_PATH)
    except Exception:
        return _ROOT / "data" / "app.db"


def _source_display(s: str) -> str:
    s = (s or "").strip().lower()
    return _SOURCE_NAMES.get(s, s.upper() if s else "")


def _shot_paths(raw) -> list:
    """screenshots 列是 JSON 数组字符串，容错解析成路径列表。"""
    if not raw:
        return []
    try:
        v = json.loads(raw)
        if isinstance(v, list):
            return [str(x) for x in v if x]
    except Exception:
        pass
    return []


def _load_rows(db: Path) -> list:
    con = sqlite3.connect(str(db), timeout=60)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("SELECT * FROM records ORDER BY id").fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def _style_header(ws):
    hf = Font(name="Arial", bold=True, color="FFFFFF", size=11)
    hfill = PatternFill("solid", start_color="0B6B4F")
    center = Alignment(horizontal="center", vertical="center")
    thin = Border(*[Side(style="thin", color="D1D5DB")] * 4)
    for c, (name, width) in enumerate(zip(HEADERS, WIDTHS), 1):
        cell = ws.cell(row=1, column=c, value=name)
        cell.font = hf
        cell.fill = hfill
        cell.alignment = center
        cell.border = thin
        ws.column_dimensions[get_column_letter(c)].width = width
    ws.row_dimensions[1].height = 22
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(HEADERS))}1"


def _embed(ws, col, row, path: str):
    """把存在的图片内嵌到单元格；webp 转 PNG；失败写占位文字。"""
    if not path or not Path(path).is_file():
        return
    try:
        src = path
        img = None
        if Path(path).suffix.lower() == ".webp":
            from io import BytesIO
            from PIL import Image as PILImage
            with PILImage.open(path) as im:
                buf = BytesIO()
                im.convert("RGB").save(buf, format="PNG")
                buf.seek(0)
            img = XLImage(buf)
            img._keep = buf
        else:
            img = XLImage(src)
        ratio = min(IMG_W / img.width, 96 / max(img.height, 1))
        img.width = int(img.width * ratio)
        img.height = int(img.height * ratio)
        img.anchor = f"{get_column_letter(col)}{row}"
        ws.add_image(img)
    except Exception:
        ws.cell(row=row, column=col, value="截图加载失败")


def _write_sheet(wb, title: str, rows: list, with_images: bool):
    ws = wb.create_sheet(title[:31])
    if with_images:
        headers = HEADERS + ["截图预览"]
        widths = WIDTHS + [IMG_COL_W]
        img_col = len(headers)
    else:
        headers, widths, img_col = HEADERS, WIDTHS, None

    hf = Font(name="Arial", bold=True, color="FFFFFF", size=11)
    hfill = PatternFill("solid", start_color="0B6B4F")
    center = Alignment(horizontal="center", vertical="center")
    left = Alignment(horizontal="left", vertical="center", wrap_text=True)
    thin = Border(*[Side(style="thin", color="D1D5DB")] * 4)
    for c, (name, width) in enumerate(zip(headers, widths), 1):
        cell = ws.cell(row=1, column=c, value=name)
        cell.font = hf
        cell.fill = hfill
        cell.alignment = center
        cell.border = thin
        ws.column_dimensions[get_column_letter(c)].width = width
    ws.row_dimensions[1].height = 22
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}1"

    body = Font(name="Arial", size=11)
    for i, r in enumerate(rows, 1):
        row = i + 1
        for c, (_, key, _) in enumerate(FIELDS, 1):
            v = r.get(key, "")
            if key == "source":
                v = _source_display(v)
            elif key == "screenshots":
                paths = _shot_paths(v)
                v = "\n".join(paths) if paths else ""
            elif v is None:
                v = ""
            cell = ws.cell(row=row, column=c, value=v)
            cell.font = body
            cell.border = thin
            cell.alignment = left if key in ("address", "notes", "listing_url", "screenshots") else center
        if with_images:
            paths = _shot_paths(r.get("screenshots"))
            for p in paths[:1]:  # 每行内嵌第一张存在的图，避免文件过大
                if Path(p).is_file():
                    _embed(ws, img_col, row, p)
                    break
            ws.row_dimensions[row].height = ROW_H_WITH_IMG
    return ws


def main():
    ap = argparse.ArgumentParser(description="导出全部历史核查记录到 Excel")
    ap.add_argument("--db", default=str(_default_db()), help="数据库路径（默认 data/app.db）")
    ap.add_argument("--out", default="", help="输出 xlsx 路径（默认 data/exports/历史全量导出_时间戳.xlsx）")
    ap.add_argument("--images", action="store_true", help="内嵌本机存在的截图（慢、文件大）")
    ap.add_argument("--only-pass", action="store_true", help="只导出通过的记录")
    args = ap.parse_args()

    db = Path(args.db)
    if not db.is_file():
        print(f"[错误] 数据库不存在：{db}")
        sys.exit(1)

    rows = _load_rows(db)
    if args.only_pass:
        rows = [r for r in rows if (r.get("conclusion") or "").strip() == "通过"]
    print(f"[读取] {db}  共 {len(rows)} 条记录（images={args.images}）")

    out = Path(args.out) if args.out else (
        _ROOT / "data" / "exports" / f"历史全量导出_{time.strftime('%Y%m%d_%H%M%S')}.xlsx")
    out.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()
    wb.remove(wb.active)

    groups = [("全部记录", rows)]
    if not args.only_pass:
        groups.append(("通过", [r for r in rows if (r.get("conclusion") or "").strip() == "通过"]))
        groups.append(("不通过", [r for r in rows if (r.get("conclusion") or "").strip() == "不通过"]))
        sources = sorted({(r.get("source") or "").strip().lower() for r in rows if r.get("source")})
        for s in sources:
            groups.append((_source_display(s), [r for r in rows if (r.get("source") or "").strip().lower() == s]))

    for title, data in groups:
        _write_sheet(wb, title, data, args.images)
        print(f"  sheet「{title}」: {len(data)} 条")

    wb.save(str(out))
    print(f"[完成] {out}  ({out.stat().st_size / 1024 / 1024:.2f} MB)")


if __name__ == "__main__":
    main()
