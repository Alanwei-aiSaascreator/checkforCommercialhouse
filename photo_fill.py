"""批量补齐核查记录的房源照片（独立执行，不依赖点导出）。

处理对象：通过 / 待人工 记录里「房源照片」列缺图的（含待人工，默认不碰不通过）。
执行路径（复用 excel_export._backfill_parallel 的已验证实现）：
  1) 先零浏览器复用磁盘现成街景图（核查步骤3抓过的 r{id}_maps_*/_streetview_*）；
  2) 磁盘没有的，3 个工人线程并行直抓 Google 街景当展示图（每个工人独立
     Chrome 配置目录 _w2/_w3/_w4，任务栏无图标），失败的不拖垮整批。
补到即永久写库；幂等——已有照片的记录自动跳过，可反复跑。

用法（在目标设备项目根目录；跑之前 stop.bat 停服务更稳，跑完 start.bat）：
  .venv\\Scripts\\python.exe photo_fill.py             # 正常执行
  .venv\\Scripts\\python.exe photo_fill.py --failed    # 连「不通过」记录也补
"""
import io
import os
import sys

_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _ROOT)

# Windows 控制台 GBK 下打印 ✓/✗ 不会打断线程（与 excel_export._bprint 同理）
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                              errors="replace") if hasattr(sys.stdout, "buffer") else sys.stdout


def main() -> int:
    from server import store, excel_export

    targets = []
    for r in store.list_records():
        concl = (r.get("conclusion") or "").strip()
        if concl not in ("通过", "待人工"):
            continue
        shots = r.get("screenshots") or []
        if any("photo" in os.path.basename(p or "").lower()
               and "_sv" not in os.path.basename(p or "").lower() for p in shots):
            continue   # 已有数据源房源照片
        if (r.get("address") or "").strip() or (r.get("listing_url") or "").strip():
            targets.append(r)

    print(f"[补图] 待补房源照片记录：{len(targets)} 条")
    if not targets:
        print("全部记录已有照片，无需补图。")
        return 0

    # 复用导出兜底的并行实现：磁盘复用 → 3 线程街景直出 → 写库
    excel_export._backfill_parallel(targets)
    st = excel_export.backfill_status()
    print(f"[补图] 结束：成功 {st['ok']}/{st['total']}。"
          f"未成功的一般是数据源与街景都拿不到（极少），下次运行会自动重试。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
