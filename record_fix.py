"""核查记录一站式纠正脚本（零浏览器、秒级；针对存量记录的三个导出问题）。

修复项（2026-11-30）：
  A) 清洗：从 screenshots 移除两类脏图（磁盘文件保留，可回滚）——
     · Google 界面图（文件名含 _maps/_streetview/_sv，早期版本误挂进展示通道）；
     · 站点通用占位图（同一张图跨 ≥3 条记录字节相同，或哈希库在案）。
  B) 补房源照片：磁盘上有核查时抓好的街景截图（r{id}_maps_*/_streetview_*）
     的记录，复制成展示照片挂回（秒级，不开浏览器）。
  C) 补第四步查重截图：通过记录缺 opencorp 截图的——
     · 磁盘有本记录的 r{id}_opencorp* → 直接挂回；
     · 否则找同楼（地址归一后相同）已带查重截图的记录，复制其截图挂上
       （同址缓存本就只查一次，同楼共用首查截图天经地义）。

用法（在目标设备项目根目录，建议先停服务；脚本带 60s 锁等待）：
  .venv\\Scripts\\python.exe record_fix.py --dry-run   # 只报告不改数据
  .venv\\Scripts\\python.exe record_fix.py             # 实际纠正（默认只处理「通过」）
  .venv\\Scripts\\python.exe record_fix.py --failed    # 连「不通过」记录也处理
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
from collections import Counter, defaultdict

_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _ROOT)
_SHOTS_DIR = os.path.join(_ROOT, "data", "screenshots")

# 只洗「原始未裁剪的核查截图」：文件名是 _maps_时间戳 / _streetview_时间戳。
# _photo_sv*（街景兜底展示图，已裁掉 UI）是合法展示图，不在清洗之列。
_SV_NAME = re.compile(r"_(?:maps|streetview)(?:_\d+)?\.(?:png|jpe?g|webp)$", re.I)
_DISK_SV = re.compile(r"^(r\d+)_(?:maps|streetview)(?:_\d+)?\.(?:png|jpe?g|webp)$", re.I)
_OC_FILE = re.compile(r"^(r\d+)_opencorp.*\.(?:png|jpe?g|webp)$", re.I)


def _md5(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return hashlib.md5(f.read()).hexdigest()
    except OSError:
        return ""


def main() -> int:
    ap = argparse.ArgumentParser(description="核查记录一站式纠正（占位图清洗/补房源照片/补查重截图）")
    ap.add_argument("--db", default=os.path.join(_ROOT, "data", "app.db"))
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
    rows = db.execute("SELECT id, address, screenshots FROM records WHERE " + concl_sql).fetchall()

    shots_dir = _SHOTS_DIR
    disk = sorted(os.listdir(shots_dir)) if os.path.isdir(shots_dir) else []

    # ---- 素材盘点 ----
    sv_by_tag = defaultdict(list)     # r{id} -> 街景文件名列表
    oc_by_tag = defaultdict(list)     # r{id} -> 本记录 opencorp 截图
    for f in disk:
        m = _DISK_SV.match(f)
        if m:
            sv_by_tag[m.group(1).lower()].append(f)
        m2 = _OC_FILE.match(f)
        if m2:
            oc_by_tag[m2.group(1).lower()].append(f)

    # 占位图哈希库（streetview 维护）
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

    # ---- A) 清洗：先全量统计跨记录重复的 _photo 内容 ----
    photo_hashes = {}
    for r in rows:
        for p in json.loads(r["screenshots"] or "[]"):
            if "photo" in os.path.basename(p or "").lower() and os.path.exists(p):
                photo_hashes.setdefault(r["id"], []).append(_md5(p))
    dup_counter = Counter(h for hs in photo_hashes.values() for h in hs if h)

    cleaned = {}   # rid -> 清洗后 screenshots
    removed_files = Counter()
    n_clean = 0
    for r in rows:
        keep, drop = [], []
        for p in json.loads(r["screenshots"] or "[]"):
            low = os.path.basename(p or "").lower()
            if "photo" not in low:
                keep.append(p)
                continue
            h = _md5(p) if os.path.exists(p) else ""
            if (_SV_NAME.search(low) or (h and h in shared)
                    or (h and dup_counter.get(h, 0) >= 3)):
                drop.append(p)
            else:
                keep.append(p)
        if drop:
            n_clean += 1
            for p in drop:
                removed_files[os.path.basename(p)] += 1
            cleaned[r["id"]] = keep

    # ---- B) 补房源照片 ----
    n_photo = 0
    photo_added = {}   # rid -> paths
    for r in rows:
        shots = cleaned.get(r["id"], json.loads(r["screenshots"] or "[]"))
        if any("photo" in os.path.basename(p or "").lower()
               and not _SV_NAME.search(os.path.basename(p or ""))
               for p in shots):
            continue   # 已有干净的房源照片
        files = sv_by_tag.get(f"r{r['id']}") or []
        if not files:
            continue
        new_paths = []
        for i, f in enumerate(files[-2:]):
            dst = os.path.join(shots_dir, f"r{r['id']}_photo_sv_imp{i}{os.path.splitext(f)[1] or '.png'}")
            try:
                if not args.dry_run:
                    shutil.copyfile(os.path.join(shots_dir, f), dst)
                else:
                    dst = os.path.join(shots_dir, f)   # 预览时直接指原文件
                new_paths.append(dst)
            except OSError:
                pass
        if new_paths:
            n_photo += 1
            photo_added[r["id"]] = new_paths
            cleaned[r["id"]] = shots + [p for p in new_paths if p not in shots]

    # ---- C) 补查重截图 ----
    # 同楼分组：store.normalize（与流水线同一套归一规则）
    try:
        from server import store
        norm = lambda a: store.normalize(a or "")
    except Exception:
        norm = lambda a: re.sub(r"[^a-z0-9]+", " ", (a or "").lower()).strip()
    by_building = defaultdict(list)
    for r in rows:
        by_building[norm(r["address"])].append(r)

    n_oc = 0
    for r in rows:
        rid = r["id"]
        shots = cleaned.get(rid, json.loads(r["screenshots"] or "[]"))
        if any("opencorp" in os.path.basename(p or "").lower() for p in shots):
            continue   # 已有查重截图
        got = ""
        # ① 磁盘上本记录自己的 opencorp 截图
        for f in oc_by_tag.get(f"r{rid}") or []:
            got = os.path.join(shots_dir, f)
            break
        # ② 同楼其他记录已挂的查重截图
        if not got:
            for sib in by_building.get(norm(r["address"]) or "_", []):
                if sib["id"] == rid:
                    continue
                sib_shots = cleaned.get(sib["id"], json.loads(sib["screenshots"] or "[]"))
                for p in sib_shots:
                    if "opencorp" in os.path.basename(p or "").lower() and os.path.exists(p):
                        got = p
                        break
                if got:
                    break
        if got:
            n_oc += 1
            cleaned[rid] = shots + [got]

    # ---- 汇报 / 写库 ----
    print(f"A) 清洗脏图：{n_clean} 条记录，移除 {sum(removed_files.values())} 张：")
    for f, c in removed_files.most_common(8):
        print(f"     {c:4d} × {f}")
    print(f"B) 补房源照片（磁盘街景复用）：{n_photo} 条")
    print(f"C) 补查重截图（磁盘/同楼首查）：{n_oc} 条")
    if args.dry_run:
        print("（--dry-run 预览模式，未修改数据；去掉该参数执行实际纠正）")
        return 0

    fixed = 0
    for rid, shots in cleaned.items():
        db.execute("UPDATE records SET screenshots=? WHERE id=?",
                   (json.dumps([s for s in shots if s], ensure_ascii=False), rid))
        fixed += 1
    db.commit()
    print(f"完成：写回 {fixed} 条记录。点「导出」即可看到干净的全图版；"
          f"仍缺真图的记录由导出兜底自动补（数据源原图/街景）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
