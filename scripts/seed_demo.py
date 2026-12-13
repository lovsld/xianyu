#!/usr/bin/env python3
"""一键试运行：用独立的 data-demo/ 目录启动系统并灌入模拟数据。

- 12 个模拟商品（多数带模拟闲鱼商品 ID 与在售价格，用于会话自动关联与 AI 知识库演示）
- 7 个模拟客服会话，覆盖全部回复路径：
  FAQ 自动回复 / 砍价转人工 / 图片转人工 / 人工接管 / 真伪转人工 /
  打招呼 AI 回复 / 拍下卡片 + 发货 FAQ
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
    # sku, name, category, xianyu_item_id, sell_price, missing(None/"receipt"/"front")
    ("DEMO-PKM-001", "皮卡丘 VMAX 模拟卡", "宝可梦", "DEMO-ITEM-001", 299, None),
    ("DEMO-PKM-002", "喷火龙 ex 模拟卡", "宝可梦", "DEMO-ITEM-002", 399, None),
    ("DEMO-PKM-003", "伊布 模拟卡（缺小票）", "宝可梦", "DEMO-ITEM-003", 199, "receipt"),
    ("DEMO-YGO-001", "青眼白龙 模拟卡", "游戏王", "DEMO-ITEM-004", 259, None),
    ("DEMO-YGO-002", "黑魔导 模拟卡", "游戏王", "DEMO-ITEM-005", 229, None),
    ("DEMO-YGO-003", "真红眼黑龙 模拟卡（缺正面）", "游戏王", "DEMO-ITEM-006", 209, "front"),
    ("DEMO-STAR-001", "明星收藏模拟卡 A", "明星卡", "DEMO-ITEM-007", 189, None),
    ("DEMO-STAR-002", "明星收藏模拟卡 B", "明星卡", None, 179, None),
    ("DEMO-SPORT-001", "球星模拟卡 A", "球星卡", "DEMO-ITEM-008", 159, None),
    ("DEMO-SPORT-002", "球星模拟卡 B", "球星卡", None, 149, None),
    ("DEMO-OTHER-001", "其他收藏模拟卡 A", "其他", None, 99, None),
    ("DEMO-OTHER-002", "其他收藏模拟卡 B", "其他", None, 89, None),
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


# 会话剧本：chat_id, buyer_nick, buyer_id, item_id, sku, mode,
# messages = (direction, source, status, content, msg_type, hold_reason, 几分钟前)
CONVERSATIONS = [
    {"chat_id": "DEMO-CHAT-A", "buyer_nick": "小明", "buyer_id": "demo-buyer-a",
     "item_id": "DEMO-ITEM-001", "sku": "DEMO-PKM-001", "mode": "auto",
     "messages": [
         ("in", "buyer", "auto_sent", "请问这是在日本购买的吗？", "text", None, 62),
         ("out", "faq", "sent", "您好，是的，这张卡是在日本购买的。", "text", None, 61),
         ("in", "buyer", "auto_sent", "有小票吗？", "text", None, 30),
         ("out", "faq", "sent", "您好，可以提供对应的日本购买小票照片，下单后会和卡片照片一起发给您。", "text", None, 29)]},
    {"chat_id": "DEMO-CHAT-B", "buyer_nick": "阿豪", "buyer_id": "demo-buyer-b",
     "item_id": "DEMO-ITEM-002", "sku": "DEMO-PKM-002", "mode": "auto",
     "messages": [
         ("in", "buyer", "hold", "能便宜点吗？", "text", "买家在议价（「便宜」），让利于人工", 15)]},
    {"chat_id": "DEMO-CHAT-C", "buyer_nick": "琳琳", "buyer_id": "demo-buyer-c",
     "item_id": "DEMO-ITEM-003", "sku": "DEMO-PKM-003", "mode": "auto",
     "messages": [
         ("in", "buyer", "hold", "http://demo.img/card-front.jpg", "image",
          "买家发来图片，需要人工查看", 40)]},
    {"chat_id": "DEMO-CHAT-D", "buyer_nick": "粒粒", "buyer_id": "demo-buyer-d",
     "item_id": "DEMO-ITEM-004", "sku": "DEMO-YGO-001", "mode": "manual",
     "messages": [
         ("in", "buyer", "resolved", "这张卡评级了吗？", "text", None, 200),
         ("out", "human", "sent", "您好，这张没有评级，是原卡哦。", "text", None, 190),
         ("in", "buyer", "manual", "好的，我再考虑一下", "text", None, 50)]},
    {"chat_id": "DEMO-CHAT-E", "buyer_nick": "qq", "buyer_id": "demo-buyer-e",
     "item_id": "DEMO-ITEM-999", "sku": None, "mode": "auto",
     "messages": [
         ("in", "buyer", "hold", "是正品吗？怕买到假的", "text",
          "提到「真伪」，涉及退款/真伪/争议，建议人工判断", 25)]},
    {"chat_id": "DEMO-CHAT-F", "buyer_nick": "zhouzhou", "buyer_id": "demo-buyer-f",
     "item_id": None, "sku": None, "mode": "auto",
     "messages": [
         ("in", "buyer", "auto_sent", "在吗？", "text", None, 10),
         ("out", "ai", "sent", "在的～卡片有什么想了解的直接问就行。", "text", None, 9)]},
    {"chat_id": "DEMO-CHAT-G", "buyer_nick": "淘淘", "buyer_id": "demo-buyer-g",
     "item_id": "DEMO-ITEM-008", "sku": "DEMO-SPORT-001", "mode": "auto",
     "messages": [
         ("in", "system", "skipped", "[我已拍下，待付款]", "card", None, 8),
         ("in", "buyer", "auto_sent", "什么时候发货呀？", "text", None, 7),
         ("out", "faq", "sent", "您好，我确认好照片后会尽快发给您，具体以实际处理进度为准。", "text", None, 6)]},
]


def seed_products():
    existing = {p["sku"]: p for p in api("GET", "/api/products?q=DEMO")}
    ids = {}
    for sku, name, cat, item, price, missing in PRODUCTS:
        if sku in existing:
            ids[sku] = existing[sku]["id"]
            continue
        p = api("POST", "/api/products", {
            "sku": sku, "name": name, "category": cat,
            "description": "试运行模拟商品，非真实库存。",
            "purchase_price": 1000, "purchase_location": "模拟店铺（内部信息）",
            "internal_note": "模拟数据", "public_note": "日本购买，附小票照片。",
            "xianyu_item_id": item, "sell_price": price})
        ids[sku] = p["id"]
        for itype in ("front", "back", "detail", "receipt"):
            if itype == missing:
                continue
            upload(p["id"], itype, f"{sku}_{itype}.png", png(COLORS[itype]))
    print(f"商品就绪：{len(ids)} 个（含 1 个缺小票、1 个缺正面；多数已挂模拟闲鱼商品 ID）")
    return ids


def seed_chats(ids):
    """会话/消息直接写库（模拟数据没有 HTTP 灌入口，也不该有）。"""
    os.environ["JCD_DATA_DIR"] = str(ROOT / "data-demo")
    sys.path.insert(0, str(ROOT))
    import app
    app.init_db()
    c = app.db()
    have = {r["chat_id"] for r in c.execute("SELECT chat_id FROM conversations")}
    now_ms = int(time.time() * 1000)
    made = 0
    for spec in CONVERSATIONS:
        if spec["chat_id"] in have:
            continue
        cid, t = app.uid(), app.now_iso()
        prod_id = ids.get(spec["sku"]) if spec.get("sku") else None
        last = spec["messages"][-1]
        last_at = app.ts_iso(now_ms - last[6] * 60000)
        last_sender = "卖家" if last[0] == "out" else spec["buyer_nick"]
        c.execute("""INSERT INTO conversations
            (id,chat_id,buyer_id,buyer_nick,item_id,product_id,
             last_message,last_sender,last_message_at,mode,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (cid, spec["chat_id"], spec["buyer_id"], spec["buyer_nick"],
                   spec.get("item_id"), prod_id, last[3], last_sender, last_at,
                   spec.get("mode", "auto"), t, t))
        for i, (direction, source, status, content, mtype, reason, ago) in enumerate(spec["messages"]):
            c.execute("""INSERT INTO messages
                (id,conversation_id,direction,source,sender_id,sender_nick,content,
                 msg_type,dedup_key,status,hold_reason,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (app.uid(), cid, direction, source,
                       spec["buyer_id"] if direction == "in" and source == "buyer" else "777",
                       spec["buyer_nick"] if direction == "in" else "卖家",
                       content, mtype, f"demo:{spec['chat_id']}:{i}", status, reason,
                       app.ts_iso(now_ms - ago * 60000)))
        made += 1
    c.commit(); c.close()
    print(f"客服会话就绪：新增 {made} 个（FAQ 自动回复 / 砍价、真伪、图片转人工 / 人工接管 / 拍下卡片）")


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
        ids = seed_products()
        seed_chats(ids)
        print(f"\n试运行已就绪：打开 {BASE} （真实 data/ 未受影响）")
        print("提示：试运行没有真实闲鱼 Cookie，会话里的发送/重连会显示未连接，属正常。")
        print("重置试运行：停止后删除 data-demo/ 文件夹再跑一次。Ctrl+C 停止。")
        server.wait()
    except KeyboardInterrupt:
        server.terminate()


if __name__ == "__main__":
    main()