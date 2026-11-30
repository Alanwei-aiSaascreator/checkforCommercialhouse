"""存量记录展示照片一次性拯救脚本（零浏览器、秒级，拷到目标设备跑一次即可）。

原理：核查步骤3当时就把 Google 街景截图存进了 data/screenshots
（文件名 r{id}_maps_时间戳.png / r{id}_streetview_时间戳.png），
只是旧版导出只认带 photo 的文件名所以没展示。本脚本把这些现成文件
直接复制成 r{id}_photo_sv_impN.png 挂进 records.screenshots，
导出的「房源照片」列立即有图。不抓取、不消耗任何额度、幂等可重跑。

用法（在目标设备项目根目录，先停服务更稳妥，脚本带 60s 锁等待）：
  .venv\\Scripts\\python.exe photo_reuse.py --dry-run   # 只报告不改数据
  .venv\\Scripts\\python.exe photo_reuse.py             # 实际挂载（默认只处理「通过」）
  .venv\\Scripts\\python.exe photo_reuse.py --failed    # 连「不通过」记录也挂
"""
import argparse
import json
import os
import re
import shutil
import sqlite3
import sys

_ROOT = os.path.dirname(os.path.abspath(__file__))
_SHOTS_DIR = os.path.join(_ROOT, "data", "screenshots")
# 只匹配核查成功留档的街景图；_maps_error/_maps_retry 等失败/重试镜头不挂展示
_SV_RE = re.compile(r"^(r\d+)_(?:maps|streetview)(?:_\d+)?\.(?:png|jpe?g|webp)$", re.I)


def main() -> int:
    ap = argparse.ArgumentParser(description="把磁盘上核查时的街景截图挂成展示照片")
    ap.add_argument("--db", default=os.path.join(_ROOT, "data", "app.db"))
    ap.add_argument("--dry-run", action="store_true", help="只报告不修改")
    ap.add_argument("--failed", action="store_true", help="连「不通过」记录也挂")
    args = ap.parse_args()

    db_path = args.db if os.path.isabs(args.db) else os.path.join(_ROOT, args.db)
    if not os.path.exists(db_path):
        print(f"[错误] 数据库不存在: {db_path}")
        return 1
    db = sqlite3.connect(db_path, timeout=60)
    db.row_factory = sqlite3.Row

    concl_sql = "conclusion IN ('通过','不通过')" if args.failed else "conclusion='通过'"
    rows = db.execute(
        f"SELECT id, screenshots FROM records WHERE {concl_sql}"
    ).fetchall()

    # 磁盘街景文件按记录 tag 归组（时间戳名，字典序即时间序）
    by_tag: dict = {}
    if os.path.isdir(_SHOTS_DIR):
        for f in sorted(os.listdir(_SHOTS_DIR)):
            m = _SV_RE.match(f)
            if m:
                by_tag.setdefault(m.group(1).lower(), []).append(f)

    targets = []
    for r in rows:
        shots = json.loads(r["screenshots"] or "[]")
        if any("photo" in os.path.basename(p or "").lower() for p in shots):
            continue   # 已有展示照片，幂等跳过
        if f"r{r['id']}" in by_tag:
            targets.append(r["id"])

    total_files = sum(len(v) for v in by_tag.values())
    print(f"磁盘街景文件 {total_files} 个；缺展示照片且磁盘有图的记录：{len(targets)} 条"
          f"（{', '.join('#' + str(i) for i in targets[:10])}"
          f"{'…' if len(targets) > 10 else ''}）")
    if args.dry_run:
        print("（--dry-run 预览模式，未修改数据；去掉该参数执行实际挂载）")
        return 0

    fixed = 0
    for rid in targets:
        files = by_tag[f"r{rid}"][-2:]   # 取最新 2 张
        new_paths = []
        for i, f in enumerate(files):
            dst = os.path.join(_SHOTS_DIR, f"r{rid}_photo_sv_imp{i}{os.path.splitext(f)[1] or '.png'}")
            try:
                shutil.copyfile(os.path.join(_SHOTS_DIR, f), dst)
                new_paths.append(dst)
            except OSError as e:
                print(f"  #{rid} 复制失败 {f}: {e}")
        if not new_paths:
            continue
        row = db.execute("SELECT screenshots FROM records WHERE id=?", (rid,)).fetchone()
        shots = json.loads((row[0] if row else "") or "[]")
        shots += [p for p in new_paths if p not in shots]
        db.execute("UPDATE records SET screenshots=? WHERE id=?",
                   (json.dumps([s for s in shots if s], ensure_ascii=False), rid))
        db.commit()
        fixed += 1
        print(f"  #{rid} ✓ 挂载 {len(new_paths)} 张（核查时已有街景图）")
    print(f"完成：挂载 {fixed} 条。现在点「导出」，房源照片列即为全图。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
