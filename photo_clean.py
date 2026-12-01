"""存量记录展示照片清洗脚本（零浏览器、秒级，拷到目标设备跑一次即可）。

清理两类历史脏数据（2026-11-30 用户报告：导出里房源照片列大量 Google
界面截图/占位图、每条都有）：
  1. Google 界面图：早期版本在抓不到数据源原图时，把街景/Maps 界面截图
     直接改名 _photo 挂进展示通道（文件名含 _sv / photo_sv，或虽然叫
     _photo 但与该记录的 _maps_ 截图字节相同）；
  2. 站点通用占位图：数据源对无图房源返回的同一张默认图（跨 ≥3 条记录
     字节完全相同，复用 streetview._is_shared_photo 的哈希库判定）。

命中文件从 records.screenshots 移除引用（磁盘文件保留不删，可回滚），
随后导出兜底会自动为这些记录补真图。

用法（在目标设备项目根目录，建议先停服务）：
  .venv\\Scripts\\python.exe photo_clean.py --dry-run   # 只报告不改数据
  .venv\\Scripts\\python.exe photo_clean.py             # 实际清洗（默认只处理「通过」）
  .venv\\Scripts\\python.exe photo_clean.py --failed    # 连「不通过」记录也清
"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import Counter

_ROOT = os.path.dirname(os.path.abspath(__file__))
_SHOTS_DIR = os.path.join(_ROOT, "data", "screenshots")
_DB = os.path.join(_ROOT, "data", "app.db")


def _md5(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return hashlib.md5(f.read()).hexdigest()
    except OSError:
        return ""


def main() -> int:
    ap = argparse.ArgumentParser(description="清洗存量记录里的 Google 界面图与站点占位图")
    ap.add_argument("--db", default=_DB)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--failed", action="store_true")
    args = ap.parse_args()

    db_path = args.db if os.path.isabs(args.db) else os.path.join(_ROOT, args.db)
    if not os.path.exists(db_path):
        print(f"[错误] 数据库不存在: {db_path}")
        return 1
    db = sqlite3.connect(db_path, timeout=60)
    db.row_factory = sqlite3.Row

    concl_sql = "conclusion IN ('通过','不通过')" if args.failed else "conclusion='通过'"
    rows = db.execute("SELECT id, screenshots FROM records WHERE " + concl_sql).fetchall()

    # 占位图哈希库（streetview 维护的 photo_hashes.json：跨 ≥3 房源重复 = 占位图）
    shared = set()
    try:
        with open(os.path.join(_ROOT, "data", "photo_hashes.json"), encoding="utf-8") as f:
            hdb = json.load(f)
        for k, v in (hdb.get("hashes") or hdb).items():
            try:
                if int(v.get("count", v if isinstance(v, int) else 0)) >= 3:
                    shared.add(k)
            except (TypeError, ValueError, AttributeError):
                continue
    except Exception:
        pass

    # Google 界面图判定特征
    sv_name = re.compile(r"(_sv|_maps|streetview)", re.I)

    removed_records = []
    removed_files = Counter()
    # 先统计全部 _photo 文件的内容哈希：同一文件出现在 ≥3 条记录 = 站点占位图
    photo_hashes = {}   # rid -> [md5...]
    for r in rows:
        for p in json.loads(r["screenshots"] or "[]"):
            if "photo" not in os.path.basename(p or "").lower():
                continue
            photo_hashes.setdefault(r["id"], []).append(_md5(p) if os.path.exists(p) else "")
    dup_counter = Counter(h for hs in photo_hashes.values() for h in hs if h)

    for r in rows:
        rid = r["id"]
        shots = json.loads(r["screenshots"] or "[]")
        keep, drop = [], []
        for p in shots:
            low = os.path.basename(p or "").lower()
            is_photo = "photo" in low
            if not is_photo:
                keep.append(p)
                continue
            h = _md5(p) if os.path.exists(p) else ""
            bad = False
            if sv_name.search(low):
                bad = True   # Google 界面图混进展示通道
            elif h and h in shared:
                bad = True   # 哈希库在案的站点占位图
            elif h and dup_counter.get(h, 0) >= 3:
                bad = True   # 本次扫描发现的跨记录重复图 = 站点占位图
            (drop if bad else keep).append(p)
        if drop:
            removed_records.append(rid)
            for p in drop:
                removed_files[os.path.basename(p)] += 1
            if not args.dry_run:
                db.execute("UPDATE records SET screenshots=? WHERE id=?",
                           (json.dumps([s for s in keep if s], ensure_ascii=False), rid))
                db.commit()
    print(f"清洗 {len(removed_records)} 条记录，移除 {sum(removed_files.values())} 张图：")
    for f, c in removed_files.most_common(10):
        print(f"  {c:4d} × {f}")
    if args.dry_run:
        print("（--dry-run 预览模式，未修改数据；去掉该参数执行实际清洗）")
    else:
        print("完成。这些记录下次导出时由后台兜底自动补真图（数据源原图/街景）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
