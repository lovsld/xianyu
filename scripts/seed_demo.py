#!/usr/bin/env python3
"""一键试运行：用独立的 data-demo/ 目录启动系统并灌入模拟数据。

- 12 个模拟商品（10 个照片齐全，1 个缺小票，1 个缺正面，用于验证拦截）
- 24 个模拟订单（待处理 / 可交付 / 已生成 ZIP / 已发送 / 已完成 混合）
- 与真实 data/ 完全隔离；想重置试运行，删掉 data-demo/ 文件夹再跑一次即可
- 重复运行不会重复灌数据

用法（在项目根目录）：python3 scripts/seed_demo.py
然后打开 http://127.0.0.1:8766 ，Ctrl+C 停止。
"""
import json, os, struct, subprocess, sys, time, urllib.request, uuid, zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = int(os.environ.get("JCD_DEMO_PORT", "8766"))
BASE = f"http://127.0.0.1:{PORT}"

PRODUCTS = [
    # sku, name, category, missing (None / "receipt" / "front")
    ("DEMO-PKM-001", "皮卡丘 VMAX 模拟卡", "宝可梦", None),
    ("DEMO-PKM-002", "喷火龙 ex 模拟卡", "宝可梦", None),
    ("DEMO-PKM-003", "伊布 模拟卡（缺小票）", "宝可梦", "receipt"),
    ("DEMO-YGO-001", "青眼白龙 模拟卡", "游戏王", None),
    ("DEMO-YGO-002", "黑魔导 模拟卡", "游戏王", None),
    ("DEMO-YGO-003", "真红眼黑龙 模拟卡（缺正面）", "游戏王", "front"),
    ("DEMO-STAR-001", "明星收藏模拟卡 A", "明星卡", None),
    ("DEMO-STAR-002", "明星收藏模拟卡 B", "明星卡", None),
    ("DEMO-SPORT-001", "球星模拟卡 A", "球星卡", None),
    ("DEMO-SPORT-002", "球星模拟卡 B", "球星卡", None),
    ("DEMO-OTHER-001", "其他收藏模拟卡 A", "其他", None),
    ("DEMO-OTHER-002", "其他收藏模拟卡 B", "其他", None),
]
COLORS = {"front": (240, 200, 60), "back": (60, 110, 200),
          "detail": (120, 200, 140), "receipt": (245, 245, 240)}


def png(rgb, w=480, h=640):
    """生成一张纯色带条纹的占位 PNG（标准库实现，无需 Pillow）。"""
    raw = b""
    for y in range(h):
        shade = 0.85 if (y // 64) % 2 else 1.0
        raw += b"\x00" + bytes(int(c * shade) for c in rgb) * w

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def api(method, path, body=None):
    req = urllib.request.Request(BASE + path, method=method)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode()
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, data=data, timeout=10) as r:
        return json.loads(r.read())["data"]


def upload(pid, image_type, filename, data):
    boundary = "----demo" + uuid.uuid4().hex
    body = b""
    for name, value in [("image_type", image_type)]:
        body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                 f'name="{name}"\r\n\r\n{value}\r\n').encode()
    body += (f"--{boundary}\r\nContent-Disposition: form-data; "
             f'name="files"; filename="{filename}"\r\n'
             "Content-Type: image/png\r\n\r\n").encode() + data + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"{BASE}/api/products/{pid}/images",
                                 data=body, method="POST")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())["data"]


def seed():
    existing = {p["sku"]: p for p in api("GET", "/api/products?q=DEMO")}
    ids = {}
    for sku, name, cat, missing in PRODUCTS:
        if sku in existing:
            ids[sku] = existing[sku]["id"]
            continue
        p = api("POST", "/api/products", {
            "sku": sku, "name": name, "category": cat,
            "description": "试运行模拟商品，非真实库存。",
            "purchase_price": 1000, "purchase_location": "模拟店铺（内部信息）",
            "internal_note": "模拟数据", "public_note": "日本购买，附小票照片。"})
        ids[sku] = p["id"]
        for itype in ("front", "back", "detail", "receipt"):
            if itype == missing:
                continue
            upload(p["id"], itype, f"{sku}_{itype}.png", png(COLORS[itype]))
    print(f"商品就绪：{len(ids)} 个（含 1 个缺小票、1 个缺正面）")

    have = {o["xianyu_order_no"] for o in api("GET", "/api/orders?q=DEMO")}
    complete = [s for s, _, _, m in PRODUCTS if m is None]
    plan = []  # (sku, action) action: none / zip / sent / done
    plan += [(complete[i % len(complete)], "none") for i in range(10)]
    plan += [(complete[i], "zip") for i in range(5)]
    plan += [(complete[i], "sent") for i in range(5, 8)]
    plan += [(complete[i], "done") for i in range(8, 10)]
    plan += [("DEMO-PKM-003", "none"), ("DEMO-YGO-003", "none"),
             ("DEMO-PKM-003", "none"), ("DEMO-YGO-003", "none")]
    made = 0
    for i, (sku, action) in enumerate(plan, 1):
        no = f"DEMO-ORDER-{i:03d}"
        if no in have:
            continue
        o = api("POST", "/api/orders", {"xianyu_order_no": no, "sku": sku,
                                        "order_amount": 199, "buyer_note": "模拟订单"})
        if action in ("zip", "sent", "done"):
            api("POST", f"/api/orders/{o['id']}/generate-delivery", {})
        if action in ("sent", "done"):
            api("POST", f"/api/orders/{o['id']}/mark-sent", {"confirm": True})
        if action == "done":
            api("POST", f"/api/orders/{o['id']}/mark-completed", {"confirm": True})
        made += 1
    print(f"订单就绪：共 {len(plan)} 个（本次新增 {made} 个，"
          "含缺照片被拦截的待处理订单）")


def main():
    env = {**os.environ, "JCD_PORT": str(PORT),
           "JCD_DATA_DIR": str(ROOT / "data-demo")}
    server = subprocess.Popen([sys.executable, str(ROOT / "app.py")], env=env)
    try:
        for _ in range(50):
            try:
                api("GET", "/api/dashboard")
                break
            except Exception:
                if server.poll() is not None:
                    raise SystemExit("服务启动失败，请检查端口是否被占用")
                time.sleep(0.2)
        seed()
        print(f"\n试运行已就绪：打开 {BASE} （真实 data/ 未受影响）")
        print("重置试运行：停止后删除 data-demo/ 文件夹再跑一次。Ctrl+C 停止。")
        server.wait()
    except KeyboardInterrupt:
        server.terminate()


if __name__ == "__main__":
    main()
