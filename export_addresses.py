"""只导出地址列表（极简、零依赖、跨设备）。

把本脚本拷到任意装了这个系统的设备项目根目录，运行即可生成
一个纯文本文件，每行一个地址。只用 Python 标准库，不需要 venv、
不需要 openpyxl、不需要服务在运行、不调任何外部 API。

用法（项目根目录）：
  python export_addresses.py
  python export_addresses.py --db D:\\path\\to\\app.db
  python export_addresses.py --out D:\\地址列表.txt
  python export_addresses.py --unique          # 去重（按大小写不敏感）
  python export_addresses.py --pass-only       # 只导通过记录的地址

默认输出：data/exports/地址列表_YYYYMMDD_HHMMSS.txt
"""
import argparse
import os
import sqlite3
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent


def _default_db() -> Path:
    # 优先读 server/config.py 的 DB_PATH，读不到就用项目根 data/app.db
    try:
        sys.path.insert(0, str(_ROOT))
        from server import config
        return Path(config.DB_PATH)
    except Exception:
        return _ROOT / "data" / "app.db"


def main():
    ap = argparse.ArgumentParser(description="导出全部核查记录的地址（每行一个）")
    ap.add_argument("--db", default=str(_default_db()), help="数据库路径（默认 data/app.db）")
    ap.add_argument("--out", default="", help="输出 txt 路径（默认 data/exports/地址列表_时间戳.txt）")
    ap.add_argument("--unique", action="store_true", help="地址去重（大小写不敏感，保留首次出现）")
    ap.add_argument("--pass-only", action="store_true", help="只导通过记录的地址")
    args = ap.parse_args()

    db = Path(args.db)
    if not db.is_file():
        print(f"[错误] 找不到数据库：{db}  （用 --db 指定 app.db 路径）")
        sys.exit(1)

    con = sqlite3.connect(str(db), timeout=60)
    try:
        sql = "SELECT address FROM records"
        if args.pass_only:
            sql += " WHERE conclusion='通过'"
        sql += " ORDER BY id"
        rows = con.execute(sql).fetchall()
    finally:
        con.close()

    addrs = [(r[0] or "").strip() for r in rows]
    addrs = [a for a in addrs if a]

    if args.unique:
        seen, uniq = set(), []
        for a in addrs:
            k = a.lower()
            if k not in seen:
                seen.add(k)
                uniq.append(a)
        addrs = uniq

    out = Path(args.out) if args.out else (
        _ROOT / "data" / "exports" / f"地址列表_{time.strftime('%Y%m%d_%H%M%S')}.txt")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(addrs) + ("\n" if addrs else ""), encoding="utf-8")

    print(f"[完成] {len(addrs)} 个地址 -> {out}")


if __name__ == "__main__":
    main()
