#!/usr/bin/env python3
"""End-to-end MVP tests against a running server (see README). Stdlib only."""
import io, json, os, struct, urllib.request, urllib.error, uuid, zipfile, zlib

BASE = os.environ.get("JCD_TEST_BASE", "http://127.0.0.1:18765")
passed = failed = 0

def check(name, cond, extra=""):
    global passed, failed
    print(("PASS " if cond else "FAIL ") + name + (f"  {extra}" if extra and not cond else ""))
    passed, failed = passed + bool(cond), failed + (not cond)

def req(method, path, body=None, raw=None, ctype="application/json"):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": ctype})
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()

def jreq(method, path, body=None):
    s, raw = req(method, path, body)
    return s, json.loads(raw)

def png(rgb):
    def chunk(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    ihdr = struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"".join(b"\x00" + bytes(rgb) * 4 for _ in range(4)))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")

def upload(pid, itype, files):
    boundary = "----" + uuid.uuid4().hex
    body = b""
    body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"image_type\"\r\n\r\n{itype}\r\n".encode()
    for name, data in files:
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; "
                 f"filename=\"{name}\"\r\nContent-Type: image/png\r\n\r\n").encode() + data + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    s, raw = req("POST", f"/api/products/{pid}/images", raw=body,
                 ctype=f"multipart/form-data; boundary={boundary}")
    return s, json.loads(raw)

# 场景一 创建商品 + 上传照片
s, r = jreq("POST", "/api/products", {"sku": "PKM001", "name": "宝可梦测试卡 A", "category": "宝可梦",
                                     "purchase_price": 1200, "internal_note": "内部成本勿外泄"})
check("创建商品", s == 201, str(r))
pid = r["data"]["id"]
s, r = jreq("POST", "/api/products", {"sku": "PKM001", "name": "重复", "category": "宝可梦"})
check("SKU 重复被拒绝", s == 409)
for itype, name, rgb in [("front", "front.png", (255, 0, 0)), ("back", "back.png", (0, 255, 0)),
                         ("detail", "detail.png", (0, 0, 255)), ("receipt", "receipt.png", (255, 255, 0))]:
    s, r = upload(pid, itype, [(name, png(rgb))])
    check(f"上传{itype}照片", s == 201, str(r))
s, r = upload(pid, "front", [("fake.png", b"not an image")])
check("伪造图片被拒绝", s == 400)
s, r = jreq("GET", f"/api/products/{pid}")
check("商品详情含4张照片且小票单独标记",
      len(r["data"]["images"]) == 4 and
      sum(i["image_type"] == "receipt" for i in r["data"]["images"]) == 1)

# 场景二 创建订单 + 自动匹配
s, r = jreq("POST", "/api/orders", {"xianyu_order_no": "TEST001", "sku": "PKM001"})
check("创建订单并自动匹配", s == 201 and r["data"]["can_generate"] and r["data"]["status"] == "ready", str(r))
oid = r["data"]["id"]

# 场景六 重复订单
s, r = jreq("POST", "/api/orders", {"xianyu_order_no": "TEST001", "sku": "PKM001"})
check("重复订单号被拒绝", s == 409 and r["error_code"] == "ORDER_DUPLICATE")
s, r = jreq("POST", "/api/orders", {"xianyu_order_no": "TEST404", "sku": "NOPE"})
check("不存在的 SKU 不能建单", s == 404)

# 场景三 生成交付包
s, r = jreq("POST", f"/api/orders/{oid}/generate-delivery")
check("生成 ZIP 且状态=已生成交付包（未自动已发送）",
      s == 200 and r["data"]["status"] == "generated" and not r["data"]["sent_at"], str(r))
s, raw = req("GET", f"/api/orders/{oid}/download-delivery")
names = zipfile.ZipFile(io.BytesIO(raw)).namelist() if s == 200 else []
check("ZIP 结构正确（01_card/02_receipt/delivery_info）",
      any("01_card/front.png" in n for n in names) and
      any("02_receipt/receipt.png" in n for n in names) and
      any(n.endswith("delivery_info.txt") for n in names), str(names))

# 场景四 人工交付状态流
s, r = jreq("POST", f"/api/orders/{oid}/mark-sent", {})
check("未确认不能标记已发送", s == 400)
s, r = jreq("POST", f"/api/orders/{oid}/mark-sent", {"confirm": True})
check("标记已发送并记录时间", s == 200 and r["data"]["status"] == "sent" and r["data"]["sent_at"])
s, r = jreq("POST", f"/api/orders/{oid}/mark-sent", {"confirm": True})
check("重复标记发送需再次确认", s == 409)
s, r = jreq("POST", f"/api/orders/{oid}/mark-completed", {"confirm": True})
check("标记已完成并记录时间", s == 200 and r["data"]["status"] == "completed" and r["data"]["completed_at"])

# 场景五 缺少小票
s, r = jreq("POST", "/api/products", {"sku": "PKM002", "name": "无小票卡", "category": "游戏王"})
pid2 = r["data"]["id"]; upload(pid2, "front", [("f.png", png((1, 2, 3)))])
s, r = jreq("POST", "/api/orders", {"xianyu_order_no": "TEST002", "sku": "PKM002"})
oid2 = r["data"]["id"]
check("缺小票订单可登记但提示缺失", s == 201 and "日本购买小票" in r["data"]["missing"])
s, r = jreq("POST", f"/api/orders/{oid2}/generate-delivery")
check("缺必需照片禁止生成交付包", s == 400 and r["error_code"] == "MISSING_PHOTOS")

# 场景七 AI 客服（本地模型不可达时 FAQ 降级；内部信息不外泄）
s, r = jreq("POST", "/api/ai/generate-reply",
            {"sku": "PKM001", "buyer_message": "请问这是在日本购买的吗？有小票吗？"})
check("AI/FAQ 生成中文回复", s == 200 and "日本" in r["data"]["reply"], str(r))
check("回复不含内部价格/备注", "1200" not in r["data"]["reply"] and "内部成本" not in r["data"]["reply"])
s, r = jreq("POST", "/api/ai/generate-reply", {"buyer_message": "我要退款，这是假货吗？"})
check("敏感问题提醒人工判断", s == 200 and bool(r["data"]["warning"]))

# Dashboard / 日志
s, r = jreq("GET", "/api/dashboard")
check("Dashboard 统计来自数据库", s == 200 and r["data"]["products"] >= 2 and r["data"]["completed"] >= 1)
s, r = jreq("GET", "/api/logs")
check("操作日志有记录", s == 200 and len(r["data"]) >= 5)

# 场景八 备份与恢复
s, raw = req("GET", "/api/system/backup")
bnames = zipfile.ZipFile(io.BytesIO(raw)).namelist() if s == 200 else []
check("备份含数据库与照片", "database/app.db" in bnames and any(n.startswith("products/") for n in bnames), str(bnames))
boundary = "----" + uuid.uuid4().hex
body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"backup.zip\"\r\n"
        "Content-Type: application/zip\r\n\r\n").encode() + raw + f"\r\n--{boundary}--\r\n".encode()
s, raw2 = req("POST", "/api/system/restore", raw=body, ctype=f"multipart/form-data; boundary={boundary}")
check("恢复备份成功", s == 200, raw2.decode()[:200])
s, r = jreq("GET", "/api/products?q=PKM001")
check("恢复后商品与照片完整", s == 200 and len(r["data"]) == 1 and len(r["data"][0]["images"]) == 4)

print(f"\n结果：{passed} 通过，{failed} 失败")
raise SystemExit(1 if failed else 0)
