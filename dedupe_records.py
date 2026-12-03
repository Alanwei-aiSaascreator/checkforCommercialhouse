"""楼栋级去重清理：把历史重复核查记录合并成「一楼一条」。

为什么还需要脚本：2b71549 及后续加固只拦**新**重复；本机实测 2243 条里
还有 90 组 address_norm 完全相同的历史重复（全部早于去重提交），不清理
记录页/导出表就会继续显示同地址多行。2026-12-03 还发现 OfficeSpace URL
slug 会产生「Ave 102」这种裸房号，旧 normalize 只去显式 Ste/Suite，导致
同楼 key 不一致——这部分已在 store.normalize 里修掉，脚本同时把存量
address_norm 重新归一。

分组键（任一命中即视为同一楼/同一房源）：
  1. 楼栋级归一化地址 + 城市/州（新规则，裸房号/楼层号也会去掉）
  2. 规范化挂牌链接 + 城市/州（去查询串/锚点/末尾斜杠/大小写）

城市/州必须参与分组：2026-12-03 实测旧版把「6060 Center Drive」在
Los Angeles / Visalia / Fairfield / Rialto 等不同城市的记录合成一组，
误删了不同楼盘。现在没有城市/州线索时**只按链接**归并，绝不按裸街址
跨城市合并。

保留谁：结论优先级 通过 > 不通过 > 待人工 > 核查中；同级保留字段更全、
截图更多的那条；完全同级保留最早一条（ID 稳定）。

用法（建议先停服务）：
  .venv\\Scripts\\python.exe dedupe_records.py              # 只看，不写
  .venv\\Scripts\\python.exe dedupe_records.py --limit 0    # 看全部组
  .venv\\Scripts\\python.exe dedupe_records.py --apply      # 备份后实际删除
"""
import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _ROOT)
from server import store  # noqa: E402

_CONCLUSION_RANK = {"通过": 4, "不通过": 3, "待人工": 2, "核查中": 1}
_FIELDS = ("price", "agent", "phone", "email", "area", "step1", "step2",
           "step3", "step4", "notes")
_US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID",
    "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS",
    "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
    "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC",
}
_STATE_ALT = "|".join(sorted(_US_STATES))


def _address_location(raw: str) -> tuple:
    """从 '..., Los Angeles, CA 90045' / '..., Visalia CA' 取 (city, state)。"""
    s = str(raw or "")
    m = re.search(
        r",\s*([A-Za-z][A-Za-z .'\-]*?)\s*,?\s*\b(" + _STATE_ALT + r")\b",
        s, re.I)
    if not m:
        return ("", "")
    city = re.sub(r"\s+", " ", m.group(1)).strip(" ,")
    return (city.lower(), m.group(2).upper())


def _url_location(url: str) -> tuple:
    """从 /ca/los-angeles/... 或 /us/ca/calabasas/... 取 (city, state)。"""
    s = str(url or "").lower()
    m = re.search(r"/us/([a-z]{2})/([a-z0-9\-]+)/", s)
    if not m:
        m = re.search(r"/([a-z]{2})/([a-z0-9\-]+)/\d+-", s)
    if not m:
        return ("", "")
    state, city = m.group(1).upper(), m.group(2).replace("-", " ")
    return (city, state) if state in _US_STATES else ("", "")


def _record_location(row) -> tuple:
    """展示地址优先，其次原始 norm，最后才从 URL 路径补城市/州。"""
    for value, fn in ((row["address"], _address_location),
                      (row["address_norm"], _address_location),
                      (row["listing_url"], _url_location)):
        loc = fn(value)
        if loc[1]:
            return loc
    return ("", "")


class _DSU:
    def __init__(self, items):
        self.p = {x: x for x in items}

    def find(self, x):
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[rb] = ra


def _score(row) -> tuple:
    """结论优先，其次资料完整度/截图数；同级让先出现的（更早）保持保留。"""
    try:
        shots = len(json.loads(row["screenshots"] or "[]"))
    except Exception:
        shots = 0
    filled = sum(1 for k in _FIELDS
                 if str((row[k] if k in row.keys() else "") or "").strip())
    return (_CONCLUSION_RANK.get(row["conclusion"] or "", 0), filled, shots)


def _better(new, old) -> bool:
    return _score(new) > _score(old)


def _build_groups(rows) -> list:
    dsu = _DSU([r["id"] for r in rows])
    owner = {}
    for r in rows:
        loc = _record_location(r)
        keys = set()
        # 没有城市/州线索时绝不按裸街址归并：同名街道在不同城市是不同楼盘。
        if loc[1]:
            for value in (r["address_norm"], r["address"]):
                n = store.normalize(value or "")
                if n:
                    keys.add(("a", n, loc))
        url = store.canonical_listing_url(r["listing_url"])
        if url:
            keys.add(("u", url, loc))
        for key in keys:
            if key in owner:
                dsu.union(r["id"], owner[key])
            else:
                owner[key] = r["id"]
    buckets = defaultdict(list)
    for r in rows:
        buckets[dsu.find(r["id"])].append(r)
    return [g for g in buckets.values() if len(g) > 1]


def _plans(rows) -> list:
    out = []
    for group in _build_groups(rows):
        keeper = group[0]
        for r in group[1:]:
            if _better(r, keeper):
                keeper = r
        losers = [r for r in group if r["id"] != keeper["id"]]
        out.append((group, keeper, losers))
    return out


def _load(db_path: Path) -> list:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        return con.execute("SELECT * FROM records ORDER BY created_at, id").fetchall()
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="核查记录楼栋级去重（默认只报告，不写库）")
    ap.add_argument("--db", default=os.path.join(_ROOT, "data", "app.db"))
    ap.add_argument("--apply", action="store_true", help="备份数据库后实际删除重复记录")
    ap.add_argument("--limit", type=int, default=20,
                    help="预览前 N 组；0 表示全部（默认 20）")
    args = ap.parse_args()

    db_path = Path(args.db)
    if not db_path.is_absolute():
        db_path = Path(_ROOT) / db_path
    if not db_path.exists():
        print(f"[错误] 数据库不存在: {db_path}")
        return 1

    rows = _load(db_path)
    plans = _plans(rows)
    losers = [r["id"] for _g, _k, ls in plans for r in ls]
    print(f"记录总数 {len(rows)}；重复组 {len(plans)}；待删记录 {len(losers)}")

    preview = plans if args.limit == 0 else plans[:max(0, args.limit)]
    for i, (group, keeper, ls) in enumerate(preview, 1):
        print(f"\n[{i}] 保留 #{keeper['id']}（{keeper['conclusion']}）"
              f" {keeper['address']} ｜ {keeper['listing_url']}")
        print(f"    本组 {len(group)} 条：")
        for r in group:
            mark = "保留" if r["id"] == keeper["id"] else "删除"
            print(f"      {mark} #{r['id']} {r['conclusion']} {r['created_at']}"
                  f" {r['address']}")
    if args.limit and len(plans) > len(preview):
        print(f"\n（还有 {len(plans) - len(preview)} 组未显示；--limit 0 看全部）")

    if not args.apply:
        print("\n[dry-run] 未改动数据库。确认无误后加 --apply 实际执行。")
        return 0
    if not plans:
        print("\n没有重复记录，无需改动。")
        return 0

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = db_path.with_name(db_path.name + f".bak-dedupe-{stamp}")
    shutil.copy2(db_path, backup)
    print(f"\n已备份: {backup}")

    # 先跑一次迁移：把新 normalize 规则（裸房号）写回存量 address_norm，
    # 再按迁移后的库重新分组，确保删除列表对应的是最终数据。
    store.config.DB_PATH = db_path
    store.init_db()
    rows2 = _load(db_path)
    plans2 = _plans(rows2)
    loser_ids = [r["id"] for _g, _k, ls in plans2 for r in ls]
    if not loser_ids:
        print("迁移后已无重复，无需删除。")
        return 0

    remaining = sorted(r["id"] for r in rows2 if r["id"] not in set(loser_ids))
    id_map = {old: new for new, old in enumerate(remaining, 1)}
    deleted = store.delete_records(loser_ids)

    # 收录表按最终保留记录重建：只有「通过」的保留记录留收录表。
    norms, passed = set(), set()
    for _group, keeper, _ls in plans2:
        rec = store.get_record(id_map.get(keeper["id"], keeper["id"]))
        if not rec:
            continue
        n = store.normalize(rec["address_norm"] or rec["address"])
        if not n:
            continue
        norms.add(n)
        if rec["conclusion"] == "通过":
            passed.add(n)
    if norms:
        marks = ",".join("?" * len(norms))
        with store._lock:
            con = store._con()
            try:
                con.execute(f"DELETE FROM known_addresses WHERE address_norm IN ({marks})",
                            tuple(norms))
                for n in passed:
                    con.execute(
                        "INSERT OR IGNORE INTO known_addresses (address_norm, raw) VALUES (?,?)",
                        (n, n))
                con.commit()
            finally:
                con.close()

    after = _load(db_path)
    print(f"完成：删除 {deleted} 条，剩余 {len(after)} 条；"
          f"重复组 {len(_plans(after))}。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
