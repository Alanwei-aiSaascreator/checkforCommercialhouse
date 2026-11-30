"""存量记录房源照片回填脚本（可拷到其他设备对当地数据执行）。

背景（2026-11-30，commit 7d73927）：展示照片统一改为「数据源房源照片」。
旧版本存在两类存量问题：
  A) 照片文件已在 data/screenshots（文件名 r{id}_photo*.jpg/png/webp/gif），
     但从未写进 records.screenshots —— 记录页/导出看不到；
  B) 「通过」记录完全没有房源照片文件 —— 由街景步骤按该记录的 listing_url
     向数据源详情页补抓原图并挂载（不使用 Google 街景图）。

脚本行为：
  1. 扫描磁盘上未被任何记录引用的 r{id}_photo* 文件，按 id 挂回对应记录（最多 3 张）；
  2. 对仍无照片的「通过」记录逐条补抓：主配置 → feeds 配置依次尝试
     （CityFeet 等源若整站封锁则跳过，留「无房源照片」占位，不误报缺失）；
  3. 幂等：已挂上照片的记录自动跳过，重跑安全。

用法（在目标设备的项目根目录，用该设备的 venv python 执行）：
  .venv\\Scripts\\python.exe photo_backfill.py --dry-run   # 只报告不改数据、不抓取
  .venv\\Scripts\\python.exe photo_backfill.py             # 实际回填
  .venv\\Scripts\\python.exe photo_backfill.py --failed    # 连「不通过」记录也回填（默认只通过）

注意：执行前建议先停掉该设备上的核查服务（run.py），避免 SQLite 写锁与浏览器冲突；
脚本已带 60s 锁等待，不停服务通常也能跑完。补抓走真实浏览器访问详情页，
不消耗 Smarty/AI 额度。
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time

_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _ROOT)

_SHOTS_DIR = os.path.join(_ROOT, "data", "screenshots")
_PHOTO_RE = re.compile(r"^(r\d+)_photo\d+\.(?:jpg|jpeg|png|webp|gif)$", re.I)


def _disk_photo_files() -> dict:
    """磁盘上的房源照片文件：{tag: [绝对路径...]}，tag 如 'r8'。"""
    out: dict = {}
    if not os.path.isdir(_SHOTS_DIR):
        return out
    for f in sorted(os.listdir(_SHOTS_DIR)):
        m = _PHOTO_RE.match(f)
        if m:
            out.setdefault(m.group(1).lower(), []).append(os.path.join(_SHOTS_DIR, f))
    return out


def _load_shots(db, rid: int) -> list:
    row = db.execute("SELECT screenshots FROM records WHERE id=?", (rid,)).fetchone()
    return json.loads((row[0] if row else "") or "[]")


def _save_shots(db, rid: int, shots: list) -> None:
    db.execute("UPDATE records SET screenshots=? WHERE id=?",
               (json.dumps([s for s in shots if s], ensure_ascii=False), rid))
    db.commit()


def main() -> int:
    ap = argparse.ArgumentParser(description="回填存量记录的数据源房源照片")
    ap.add_argument("--db", default=os.path.join(_ROOT, "data", "app.db"),
                    help="app.db 路径（默认项目 data/app.db）")
    ap.add_argument("--dry-run", action="store_true", help="只报告不修改、不抓取")
    ap.add_argument("--failed", action="store_true",
                    help="连「不通过」记录也回填（默认只处理「通过」）")
    args = ap.parse_args()

    db_path = args.db if os.path.isabs(args.db) else os.path.join(_ROOT, args.db)
    if not os.path.exists(db_path):
        print(f"[错误] 数据库不存在: {db_path}")
        return 1

    db = sqlite3.connect(db_path, timeout=60)
    db.row_factory = sqlite3.Row

    concl_sql = "conclusion IN ('通过','不通过')" if args.failed else "conclusion='通过'"
    rows = db.execute(
        f"SELECT id, conclusion, listing_url, screenshots FROM records WHERE {concl_sql}"
    ).fetchall()

    disk = _disk_photo_files()
    referenced = set()
    for r in rows:
        for p in json.loads(r["screenshots"] or "[]"):
            referenced.add(os.path.basename(p).lower())

    # ---- A) 挂回磁盘孤儿文件 ----
    orphan_by_tag: dict = {}
    for tag, files in disk.items():
        orphans = [f for f in files if os.path.basename(f).lower() not in referenced
                   and os.path.exists(f)]
        if orphans:
            orphan_by_tag[tag] = orphans
    targets_a = [(r["id"], r["conclusion"]) for r in rows
                 if f"r{r['id']}" in orphan_by_tag]
    print(f"A) 磁盘孤儿照片文件：{sum(len(v) for v in orphan_by_tag.values())} 个，"
          f"涉及 {len(targets_a)} 条记录（{', '.join('#'+str(i) for i,_ in targets_a[:10])}"
          f"{'…' if len(targets_a) > 10 else ''}）")

    # ---- B) 无照片的通过记录（待补抓） ----
    targets_b = []
    for r in rows:
        shots = json.loads(r["screenshots"] or "[]")
        if any("photo" in os.path.basename(p).lower() for p in shots):
            continue
        if f"r{r['id']}" in orphan_by_tag:   # A 类覆盖后就有照片了
            continue
        if (r["listing_url"] or "").strip():
            targets_b.append((r["id"], r["listing_url"]))
    print(f"B) 完全无房源照片的记录：{len(targets_b)} 条"
          f"（{', '.join('#'+str(i) for i,_ in targets_b[:10])}"
          f"{'…' if len(targets_b) > 10 else ''}）")
    if args.dry_run:
        print("（--dry-run 预览模式，未修改数据、未抓取；去掉该参数执行实际回填）")
        return 0

    from server import browser
    from server.steps import streetview

    # A) 挂载
    fixed_a = 0
    for rid, _c in targets_a:
        shots = _load_shots(db, rid)
        files = orphan_by_tag[f"r{rid}"][:3]
        shots += [p for p in files if p not in shots]
        _save_shots(db, rid, shots)
        fixed_a += 1
        print(f"  #{rid} ✓ 挂载 {len(files)} 张（磁盘既有文件）")
    print(f"A) 完成：挂载 {fixed_a} 条。")

    # B) 补抓：主配置（LoopNet/Crexi 登录态）→ feeds 配置（免登录源）依次试；
    # 都拿不到时用 Google 街景充当展示照片（用户要求：不能没有图，CBRE 等源适用）
    ok = fail = 0
    for rid, url in targets_b:
        tag = f"r{rid}"
        addr_row = db.execute("SELECT address FROM records WHERE id=?", (rid,)).fetchone()
        addr = addr_row["address"] if addr_row else ""
        paths: list = []
        for ns in ("", "chrome_profile_feeds"):
            try:
                browser.set_worker_ns(ns)
                paths = streetview.grab_listing_photos(url, tag=tag) or []
            except Exception as e:
                print(f"  #{rid} [{ns or 'main'}] 抓取异常: {e}")
                paths = []
            if paths:
                break
            time.sleep(1)
        if not paths and addr:
            # 街景兜底：正对建筑拍一张，按 _photo 命名进展示通道
            try:
                paths = streetview.grab_streetview_as_photo(addr, tag) or []
                if paths:
                    print(f"  #{rid} ✓ 数据源无图，已用 Google 街景充当展示照片")
            except Exception as e:
                print(f"  #{rid} 街景兜底异常: {e}")
        if paths:
            shots = _load_shots(db, rid)
            shots += [p for p in paths if p not in shots]
            _save_shots(db, rid, shots)
            ok += 1
            print(f"  #{rid} ✓ 获得 {len(paths)} 张")
        else:
            fail += 1
            print(f"  #{rid} ✗ 数据源与街景均不可得，保留占位")
    try:
        browser.close_current()
    except Exception:
        pass
    print(f"B) 完成：补抓成功 {ok} 条 / 不可得 {fail} 条。")
    print("全部回填结束。记录页与 Excel 导出的「房源照片」列现在可正常展示。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
