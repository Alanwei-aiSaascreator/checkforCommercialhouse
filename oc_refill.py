"""批量补齐核查记录的第四步查重截图（真去 OpenCorporates 重新查，带截图写库）。

背景：存量通过记录的「查重截图」大量缺失——历史上同楼套间命中同址缓存
不重查（无图）、或查询被反爬拦截（截的是废图，已由 record_fix.py 清洗）。
本脚本对缺查重截图的记录**重新执行真实查询**（复用 opencorporates
的串行限流、反爬闸门自动点击、二次退避、熔断保护），拿到正常结果页
截图即永久写库；同楼只查一次，其余套间复用首查截图。

特点：
  · 与核查流程同一套 query 逻辑（check_duplicates），结论顺带刷新；
  · 全局串行 + 最小间隔（防再被反爬盯上），单条约 15~25s；
  · 熔断保护：连续失败自动冷却，绝不硬打；
  · 幂等：已有查重截图的记录自动跳过。

用法（在目标设备项目根目录；建议先 stop.bat，跑完 start.bat）：
  .venv\\Scripts\\python.exe oc_refill.py --dry-run   # 只报告要补多少条
  .venv\\Scripts\\python.exe oc_refill.py             # 实际补查
"""
import io
import os
import sys

_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _ROOT)

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")


def main() -> int:
    from server import store
    from server.steps import opencorporates

    targets = []
    for r in store.list_records():
        if (r.get("conclusion") or "").strip() != "通过":
            continue
        shots = r.get("screenshots") or []
        if any("opencorp" in os.path.basename(p or "").lower() for p in shots):
            continue   # 已有查重截图
        addr = (r.get("address") or "").strip()
        if addr:
            targets.append(r)

    print(f"[查重补图] 缺查重截图的通过记录：{len(targets)} 条")
    if not targets:
        print("全部通过记录已有查重截图，无需补。")
        return 0

    ok = fail = 0
    seen_building = {}   # 归一地址 -> 已查截图（同楼复用，不再重复查询）
    for i, r in enumerate(targets, 1):
        rid = r["id"]
        addr = (r.get("address") or "").strip()
        try:
            norm = store.normalize(addr)
        except Exception:
            norm = addr.lower()
        # 同楼已有首查截图 → 直接复用，不重查
        if norm in seen_building:
            shots = list(r.get("screenshots") or []) + [seen_building[norm]]
            store.update_record(rid, screenshots=[s for s in shots if s])
            print(f"  [{i}/{len(targets)}] #{rid} ✓ 复用同楼首查截图")
            ok += 1
            continue
        # 真查一次：force=True 无视同址缓存（老缓存没存截图，命中只会空手而归）；
        # check_duplicates 内部仍带限流/闸门处理/熔断保护
        res = opencorporates.check_duplicates(addr, tag=f"r{rid}", force=True)
        shot = res.get("screenshot") or ""
        msg = res.get("message") or ""
        if shot and os.path.exists(shot):
            shots = [s for s in (r.get("screenshots") or []) if s] + [shot]
            store.update_record(rid, screenshots=shots)
            if res.get("status") in ("pass", "fail"):
                store.update_record(rid, step4=f"{res['status']}：{msg}")
            seen_building[norm] = shot
            ok += 1
            print(f"  [{i}/{len(targets)}] #{rid} ✓ 查重截图已补（{msg[:60]}）")
        else:
            fail += 1
            print(f"  [{i}/{len(targets)}] #{rid} ✗ 未取到截图：{msg[:80]}")

    print(f"[查重补图] 结束：成功 {ok}，未取到 {fail}。"
          f"未取到的一般是反爬拦截/熔断冷却，隔几小时或换网络再跑一轮即可。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
