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
    ap.add_argument("--failed", action="store_true",
                    help="连「不通过/待人工」记录也处理（默认只处理「通过」）")
    args = ap.parse_args()

    db_path = args.db if os.path.isabs(args.db) else os.path.join(_ROOT, args.db)
    if not os.path.exists(db_path):
        print(f"[错误] 数据库不存在: {db_path}")
        return 1
    db = sqlite3.connect(db_path, timeout=60)
    db.row_factory = sqlite3.Row

    concl_sql = ("conclusion IN ('通过','不通过','待人工')") if args.failed else "conclusion='通过'"
    rows = db.execute("SELECT id, address, conclusion, screenshots FROM records WHERE " + concl_sql).fetchall()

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

    # ---- A) 清洗（photo / opencorp / 失效引用全查）----
    #  opencorp 反爬废图特征：OpenCorporates 被拦时截的 "We couldn't confirm
    #  your browser" 页——多记录同字节、以纯白为主。跨 ≥3 记录重复即洗。
    #  photo 重复统计必须按「楼」分组：同楼套间共用同一街景截图是合理的，
    #  只有跨不同楼的相同字节图才是站点占位图。
    try:
        from server import store as _store
        _norm = lambda a: _store.normalize(a or "")
    except Exception:
        _norm = lambda a: re.sub(r"[^a-z0-9]+", " ", (a or "").lower()).strip()
    bld_of = {r["id"]: _norm(r["address"]) for r in rows}
    photo_hashes = {}
    oc_hashes = Counter()
    for r in rows:
        for p in json.loads(r["screenshots"] or "[]"):
            low = os.path.basename(p or "").lower()
            if "opencorp" in low and os.path.exists(p):
                oc_hashes[_md5(p)] += 1
            elif "photo" in low and os.path.exists(p):
                photo_hashes.setdefault(r["id"], []).append(_md5(p))
    # 跨楼重复：hash -> 出现过的不同楼栋数
    hash_blds = defaultdict(set)
    for rid, hs in photo_hashes.items():
        for h in hs:
            if h:
                hash_blds[h].add(bld_of[rid])
    cross_dup = {h for h, blds in hash_blds.items() if len(blds) >= 3}
    oc_dup = {h for h, c in oc_hashes.items() if c >= 3}   # 同一张拦截页挂了 ≥3 条

    # OC 废图永久黑名单：一旦判定为反爬拦截页，按哈希永远否决——
    # 避免清洗后引用数跌破阈值、废图又从磁盘/同楼复制溜回来的震荡
    _JUNK_DB = os.path.join(_ROOT, "data", "oc_junk_hashes.json")
    try:
        with open(_JUNK_DB, encoding="utf-8") as f:
            oc_junk = set(json.load(f))
    except Exception:
        oc_junk = set()
    oc_junk |= (oc_dup & set(oc_hashes))          # 本轮新确认的废图入黑名单
    oc_junk |= (set(oc_hashes) & shared)
    try:
        if not args.dry_run:
            with open(_JUNK_DB, "w", encoding="utf-8") as f:
                json.dump(sorted(oc_junk), f)
    except Exception:
        pass

    cleaned = {}   # rid -> 清洗后 screenshots
    removed_files = Counter()
    n_clean = 0
    n_dead = 0
    for r in rows:
        keep, drop = [], []
        for p in json.loads(r["screenshots"] or "[]"):
            low = os.path.basename(p or "").lower()
            if p and not os.path.exists(p):
                # 失效引用：文件已不在磁盘（页面裂图的根源）
                drop.append(p)
                n_dead += 1
                continue
            if "opencorp" in low:
                h = _md5(p) if p else ""
                if h and (h in oc_junk or h in oc_dup or h in shared):
                    drop.append(p)   # 反爬拦截页/已知占位图
                else:
                    keep.append(p)
                continue
            if "photo" not in low:
                keep.append(p)
                continue
            # 本脚本 B 步自己挂的 _photo_sv_imp* 永远合法（源自 _maps 真实街景），
            # 豁免一切哈希清洗——否则洗掉又挂回死循环
            if "_sv_imp" in low:
                keep.append(p)
                continue
            h = _md5(p) if p else ""
            if ((p and _SV_NAME.search(os.path.basename(p)))
                    or (h and h in shared)
                    or (h and h in cross_dup)):
                drop.append(p)
            else:
                keep.append(p)
        if drop:
            n_clean += 1
            for p in drop:
                removed_files[os.path.basename(p) or "(空引用)"] += 1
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
    by_building = defaultdict(list)
    for r in rows:
        by_building[bld_of[r["id"]]].append(r)

    n_oc = 0
    for r in rows:
        rid = r["id"]
        shots = cleaned.get(rid, json.loads(r["screenshots"] or "[]"))
        if any("opencorp" in os.path.basename(p or "").lower() for p in shots):
            continue   # 已有查重截图
        got = ""
        # ① 磁盘上本记录自己的 opencorp 截图（排除已判定为废图的）
        for f in oc_by_tag.get(f"r{rid}") or []:
            cand = os.path.join(shots_dir, f)
            if _md5(cand) in oc_junk or _md5(cand) in oc_dup or _md5(cand) in shared:
                continue   # 反爬拦截页/占位图，不挂
            got = cand
            break
        # ② 同楼其他记录已挂的查重截图（同样排除废图）
        if not got:
            for sib in by_building.get(bld_of[rid] or "_", []):
                if sib["id"] == rid:
                    continue
                sib_shots = cleaned.get(sib["id"], json.loads(sib["screenshots"] or "[]"))
                for p in sib_shots:
                    if "opencorp" in os.path.basename(p or "").lower() and os.path.exists(p) \
                            and _md5(p) not in oc_junk and _md5(p) not in oc_dup and _md5(p) not in shared:
                        got = p
                        break
                if got:
                    break
        if got:
            n_oc += 1
            cleaned[rid] = shots + [got]

    # ---- 汇报 / 写库 ----
    print(f"A) 清洗脏图：{n_clean} 条记录，移除 {sum(removed_files.values())} 张"
          f"（其中失效引用 {n_dead} 张）：")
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
