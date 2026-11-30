"""Smarty 存量「通过」记录全字段清洗脚本（可拷到其他设备对当地数据库执行）。

背景（2026-11-30）：Smarty 判定规则升级为官方可投递性完整公式
（smarty.py 的 _deliverability_reject，commit b2a65bd）：
  ① CMRA：dpv_cmra=Y 或脚注 RR/R1——私人邮箱代办点，官网红色感叹号；
  ② 空置：dpv_vacant=Y（90 天以上无邮件往来）；
  ③ NoStat：dpv_no_stat=Y（USPS 无投递点/未建立投递）；
  ④ 脚注码 R7：邮编级不可投递（phantom route）；
  ⑤ 其余 R 系脚注（R2/R3/R5…）：EWS 早期预警，地址在建/暂不可投递；
  ⑥ 脚注 C1：次要信息必需但未匹配 → 与缺房间号同路。
另外复查 dpv_match_code 本身：旧记录若 dpv 非 Y/S（重查后变 N/空）同样改判。

本脚本把存量「通过」记录重新过一遍 Smarty，凡命中上述任一规则的：
  1. records.conclusion 改「不通过」，备注注明具体淘汰原因；
  2. smarty_cache 改 fail（后续重跑不重复验证、也不会再误判通过）；
  3. 从收录表 known_addresses 移除；
  4. 写入失败档案（楼栋级，同楼其他候选自动跳过）；
  5. 通过列表固定序号（seq_pass）重排递补。

用法（在目标设备的项目根目录，用该设备的 venv python 执行）：
  .venv\\Scripts\\python.exe cmra_clean.py --dry-run    # 只报告，不改数据（仍耗 Smarty 额度）
  .venv\\Scripts\\python.exe cmra_clean.py              # 实际清洗
  .venv\\Scripts\\python.exe cmra_clean.py --limit 5    # 只查前 5 条（试跑验证通道）
  .venv\\Scripts\\python.exe cmra_clean.py --db D:\\path\\to\\app.db   # 指定数据库
  .venv\\Scripts\\python.exe cmra_clean.py --forget     # 清空进度表，强制全量重查

注意：
  * 执行前最好先停掉该设备上的核查服务（run.py），避免 SQLite 写锁冲突；
    脚本已带 60s 锁等待，不停服务通常也能跑完。
  * 每条重查消耗 1 次 Smarty 额度（与验证同价）。
  * 幂等 + 省额度：本地 cmra_checked 进度表记录已查过且合格的记录，重跑自动跳过；
    查询失败的不标记，下次重跑补查。
  * 脚本同时检查该设备的 server/steps/smarty.py 是否已含完整判定规则；
    若没有，清洗后新任务仍会产生不合规通过记录——先同步 smarty.py 再清洗。
"""
import argparse
import os
import sqlite3
import sys
import time

_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _ROOT)


def _rule_present() -> bool:
    """检查该设备的 smarty.py 是否已带完整可投递性判定（防清洗后再产生）。"""
    path = os.path.join(_ROOT, "server", "steps", "smarty.py")
    try:
        src = open(path, encoding="utf-8").read()
        return "_deliverability_reject" in src
    except Exception:
        return False


def _renumber_pass_list(con: sqlite3.Connection) -> None:
    """通过列表固定序号重排为连续 1..N（与 store._renumber_list 逻辑一致）。"""
    con.execute("UPDATE records SET seq_pass=NULL WHERE conclusion!='通过'")
    rows = con.execute("SELECT id FROM records WHERE conclusion='通过' ORDER BY id").fetchall()
    for new, row in enumerate(rows, 1):
        con.execute("UPDATE records SET seq_pass=? WHERE id=?", (new, row[0]))


def _ensure_progress_table(db: sqlite3.Connection) -> None:
    """本地进度标记：已重查过的通过记录不再重复查（重跑不浪费 Smarty 额度）。
    只记"查过且合格"；命中淘汰规则与查询失败的不记（下次重跑会再处理/补查）。"""
    db.execute("""CREATE TABLE IF NOT EXISTS cmra_checked (
        record_id INTEGER PRIMARY KEY,
        checked_at TEXT NOT NULL DEFAULT (datetime('now'))
    )""")


def main() -> int:
    ap = argparse.ArgumentParser(
        description="清洗「通过」记录中不合 Smarty 可投递性规则的地址（CMRA/空置/NoStat/R7/EWS/C1）")
    ap.add_argument("--db", default=os.path.join(_ROOT, "data", "app.db"),
                    help="app.db 路径（默认项目 data/app.db）")
    ap.add_argument("--dry-run", action="store_true", help="只报告不修改")
    ap.add_argument("--limit", type=int, default=0, help="只检查前 N 条通过记录（0=全部）")
    ap.add_argument("--forget", action="store_true",
                    help="清空进度表，强制全量重查（规则升级后用）")
    args = ap.parse_args()

    if not os.path.exists(args.db):
        print(f"[错误] 数据库不存在: {args.db}")
        return 1
    if not _rule_present():
        print("[警告] 该设备的 server/steps/smarty.py 尚无完整可投递性判定规则！")
        print("       先从主仓库同步 smarty.py（commit b2a65bd 起），")
        print("       否则清洗后新任务仍会误判通过。")

    # 延迟导入：依赖项目根目录在 sys.path（config 会读 data/config.json 的密钥/代理）
    from server.steps import smarty

    db = sqlite3.connect(args.db, timeout=60)
    db.row_factory = sqlite3.Row
    _ensure_progress_table(db)
    if args.forget:
        db.execute("DELETE FROM cmra_checked")
        print("进度表已清空，将全量重查。")
    db.commit()

    rows = db.execute(
        """SELECT r.id, r.address
             FROM records r
             LEFT JOIN smarty_cache c ON c.address_norm=r.address_norm AND c.status='fail'
             LEFT JOIN cmra_checked k ON k.record_id=r.id
            WHERE r.conclusion='通过' AND c.address_norm IS NULL AND k.record_id IS NULL
            ORDER BY r.id"""
    ).fetchall()
    # 缓存已是 fail 的通过记录（异常残留）也纳入清洗：不再重查 API，直接改判
    stale = db.execute(
        """SELECT r.id, r.address FROM records r
             JOIN smarty_cache c ON c.address_norm=r.address_norm
            WHERE r.conclusion='通过' AND c.status='fail'
            ORDER BY r.id"""
    ).fetchall()
    if args.limit:
        rows = rows[:args.limit]
    total_passed = db.execute(
        "SELECT COUNT(*) FROM records WHERE conclusion='通过'").fetchone()[0]
    print(f"通过记录共 {total_passed} 条，本次需重查 {len(rows)} 条"
          f"（其余为已查过/缓存已 fail 的，不重复耗额度；"
          f"缓存已 fail 的异常残留 {len(stale)} 条一并处理）")
    print("-" * 100)

    hits: list = []          # (id, address, norm, note)
    errors = 0
    for i, r in enumerate(rows, 1):
        addr = r["address"]
        norm = None
        try:
            norm = db.execute("SELECT address_norm FROM records WHERE id=?",
                              (r["id"],)).fetchone()[0]
        except Exception:
            pass
        try:
            d = smarty._smarty_query(addr)
        except Exception as e:
            errors += 1
            print(f"  #{r['id']:>5} 查询失败（跳过，下次重跑再试）: {e}")
            continue
        a = d.get("analysis") or {}
        dpv = a.get("dpv_match_code") or ""
        cmra = a.get("dpv_cmra") or ""
        vacant = a.get("dpv_vacant") or ""
        nostat = a.get("dpv_no_stat") or ""
        codes = smarty._footnote_codes(a)
        fn = "".join(codes)

        # 判定与 smarty.py 同口径：dpv 复查 + _deliverability_reject 全字段
        reject, rlabel, rdetail = smarty._deliverability_reject(a)
        note = ""
        if dpv not in ("Y", "S"):
            note = f"重查 dpv_match={dpv or 'N'}（此前判通过，现复查非有效匹配），按 SOP 直接淘汰"
        elif reject:
            note = f"Smarty {rlabel}：{rdetail.split('（')[0].strip()}，按 SOP 直接淘汰"
        bad = bool(note)

        mark = " <<< 淘汰" if bad else ""
        print(f"  [{i}/{len(rows)}] #{r['id']:>5} {addr[:46]:<46} "
              f"dpv={dpv or '-'} cmra={cmra or '-'} vac={vacant or '-'} "
              f"ns={nostat or '-'} fn={fn or '-'}{mark}")
        if bad:
            hits.append((r["id"], addr, norm or "", note))
        else:
            db.execute("INSERT OR IGNORE INTO cmra_checked (record_id) VALUES (?)",
                       (r["id"],))
            db.commit()
        time.sleep(0.2)

    # 缓存已 fail 却仍挂着「通过」的异常残留：无需重查，直接并入清洗
    for r in stale:
        norm = db.execute("SELECT address_norm FROM records WHERE id=?",
                          (r["id"],)).fetchone()[0]
        hits.append((r["id"], r["address"], norm,
                     "Smarty 缓存为未通过而记录仍为通过（异常残留），统一改判"))
    if errors:
        print(f"[注意] {errors} 条查询失败未判定（不影响已判定的），重跑本脚本会补查")

    if not hits:
        print("结果：通过记录全部符合可投递性规则，无需清洗。")
        return 0

    print("-" * 100)
    print(f"发现 {len(hits)} 条不合格地址：")
    for rid, addr, _n, note in hits:
        print(f"  #{rid} {addr}\n        原因: {note}")

    if args.dry_run:
        print("（--dry-run 预览模式，未修改任何数据；去掉该参数执行实际清洗）")
        return 0

    # ---- 实际清洗 ----
    from server import store
    for rid, addr, norm, note in hits:
        db.execute("UPDATE records SET conclusion='不通过', notes=? WHERE id=?",
                   (note, rid))
        if norm:
            db.execute("UPDATE smarty_cache SET status='fail', standard='' "
                       "WHERE address_norm=?", (norm,))
            db.execute("DELETE FROM known_addresses WHERE address_norm=?", (norm,))
        db.commit()
        for attempt in range(5):   # store 有独立连接，遇锁退避重试
            try:
                store.add_failed_address(addr, "Smarty", note, building=True)
                break
            except sqlite3.OperationalError:
                time.sleep(1)
    with db:
        _renumber_pass_list(db)
    left = db.execute("SELECT COUNT(*) FROM records WHERE conclusion='通过'").fetchone()[0]
    print(f"清洗完成：{len(hits)} 条改判不通过；剩余通过记录 {left} 条。")
    print("收录表已移除对应地址，失败档案已登记（楼栋级），通过列表序号已重排。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
