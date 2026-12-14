#!/usr/bin/env python3
"""V0.2 测试：协议层单元 + HTTP 接口 + 回复引擎行为。Stdlib only.

先启动服务（见 README）：
  JCD_DATA_DIR=/tmp/jcd-test JCD_PORT=18765 python3 app.py &
再运行：
  python3 tests/test_mvp.py
"""
import base64, io, json, os, socket, struct, sys, threading, time
import urllib.request, urllib.error, uuid, zipfile, zlib

os.environ.setdefault("JCD_DATA_DIR", "/tmp/jcd-test")
os.environ.setdefault("JCD_TEST_BASE", "http://127.0.0.1:18765")
BASE = os.environ["JCD_TEST_BASE"]
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import xy_proto as p          # noqa: E402
import app                   # noqa: E402  （与被测服务同一数据目录）

passed = failed = 0
U4 = uuid.uuid4().hex[:6]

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
    body = f"--{boundary}\r\nContent-Disposition: form-data; name=\"image_type\"\r\n\r\n{itype}\r\n".encode()
    for name, data in files:
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; "
                 f"filename=\"{name}\"\r\nContent-Type: image/png\r\n\r\n").encode() + data + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    return req("POST", f"/api/products/{pid}/images", raw=body,
               ctype=f"multipart/form-data; boundary={boundary}")

# ================= A. 协议层单元（xy_proto） =================
print("\n--- A. 协议层 ---")
check("mtop 签名 = md5(token&t&appKey&data)",
      p.generate_sign("123", "tok", "data") ==
      __import__("hashlib").md5(b"tok&123&34839810&data").hexdigest())
check("cookie 解析/合并",
      p.trans_cookies("a=1; b=2") == {"a": "1", "b": "2"} and
      p.merge_cookies("a=1; b=2", {"b": "3", "c": "4"}) == "a=1; b=3; c=4")
check("normalize_cookie 清洗粘贴污染（换行/前缀/重复键）",
      p.normalize_cookie("a=1; b=2\nPriority: u=0, i") == "a=1; b=2" and
      p.normalize_cookie("Cookie: a=1; b=2") == "a=1; b=2" and
      p.normalize_cookie(" a=1 ; =x ; a=2; b=3 ") == "a=1; b=3" and
      p.normalize_cookie("  ") == "")
d = p.generate_device_id("999")
check("device_id 形态（36位UUID样式+用户ID）",
      len(d) == 40 and d[:36].count("-") == 4 and d[37:] == "999" and d[14] == "4", d)

def mpenc(v):  # 测试用最小 msgpack 编码器
    if isinstance(v, bool): return b"\xc3" if v else b"\xc2"
    if v is None: return b"\xc0"
    if isinstance(v, int):
        if 0 <= v < 128: return bytes([v])
        if -32 <= v < 0: return bytes([v & 0xFF])
        return b"\xcc" + bytes([v])
    if isinstance(v, str):
        b = v.encode()
        if len(b) < 32: return bytes([0xa0 | len(b)]) + b
        return b"\xda" + struct.pack(">H", len(b)) + b
    if isinstance(v, dict):
        out = bytes([0x80 | len(v)])
        for k, val in v.items(): out += mpenc(k) + mpenc(val)
        return out
    if isinstance(v, list):
        out = bytes([0x90 | len(v)])
        for val in v: out += mpenc(val)
        return out
    raise TypeError(v)

check("msgpack 解码（map/数组/负数/长字符串）",
      p.MsgPack(mpenc({"k": "v", "n": 7, "a": [1, "x"], "f": True})).decode()
      == {"k": "v", "n": 7, "a": [1, "x"], "f": True} and
      p.MsgPack(mpenc(-5)).decode() == -5 and
      p.MsgPack(mpenc("x" * 300)).decode() == "x" * 300)
check("内容解释：文本/图片/语音/旧格式",
      p.interpret_content({"contentType": 1, "text": {"text": "hi"}}) == ("hi", [], "text") and
      p.interpret_content({"contentType": 2, "image": {"pics": [{"url": "http://a/1.jpg"}]}})[2] == "image" and
      p.interpret_content({"contentType": 3, "audio": {}})[0] == "[语音消息]" and
      p.interpret_content({"picUrl": "http://b/2.png"})[2] == "image")
check("内容载荷：明文 JSON 与 base64 都认",
      p.load_content_json('{"contentType":1}') is not None and
      p.load_content_json(base64.b64encode(b'{"contentType":1}').decode()) is not None)
check("同步包解码：base64-JSON / base64-msgpack / chatType 系统消息跳过",
      p.decode_sync_data({"data": base64.b64encode(b'{"1":{"2":"c@goofish"}}').decode()}) == {"1": {"2": "c@goofish"}} and
      p.decode_sync_data({"data": base64.b64encode(mpenc({"1": {"2": "c2@goofish"}})).decode()}) == {"1": {"2": "c2@goofish"}} and
      p.decode_sync_data({"data": base64.b64encode(b'{"chatType":11}').decode()}) is None)

def mkmsg(cid, sender, text, item_id="", ts=1734000000000, mid=None, nick="买家",
          ext="", biz="", robot=None):
    return {"1": {"2": f"{cid}@goofish", "5": ts, "3": mid,
                  "10": {"senderUserId": f"{(robot or sender)}@goofish", "senderNick": nick,
                         "reminderContent": text,
                         "reminderUrl": f"https://x?itemId={item_id}&y=1" if item_id else "",
                         "bizTag": biz, "extJson": ext},
                  "6": {"3": {"5": json.dumps({"contentType": 1, "text": {"text": text}},
                                              ensure_ascii=False)}}}}
r = p.parse_chat_message(mkmsg("c1", "buyer9", "在吗", "88881", mid="m1"), "777")
check("聊天消息解析（买家文本）",
      r and r["chat_id"] == "c1" and r["sender_id"] == "buyer9" and r["text"] == "在吗"
      and r["item_id"] == "88881" and not r["is_self"] and r["dedup_ids"] == ("m1",), str(r))
check("卖家自己的消息识别", p.parse_chat_message(mkmsg("c1", "777", "hi"), "777")["is_self"])
check("官方机器人识别", p.parse_chat_message(mkmsg("c1", "x", "hi", robot="2223046249624"), "777")["is_robot"])
check("系统营销提示识别（MsgTips）",
      p.parse_chat_message(mkmsg("c1", "b", "hi", ext=json.dumps({"msgArg1": "MsgTips"})), "777")["is_tip"])
card = {"1": {"2": "c@goofish", "6": {"3": {"2": "[我已拍下，待付款]", "1": {"1": "b@goofish"}}}}}
rc = p.parse_chat_message(card, "777")
check("卡片消息解析", rc and rc["msg_type"] == "card" and rc["text"] == "[我已拍下，待付款]", str(rc))
check("itemId 提取（reminderUrl / bizTag / extJson）",
      p.extract_item_id(mkmsg("c", "b", "x", "111")) == "111" and
      p.extract_item_id({"1": {"10": {"bizTag": '{"itemId":"222"}'}}}) == "222" and
      p.extract_item_id({"1": {"10": {"extJson": '{"itemId":"333"}'}}}) == "333")
sf = p.build_send_text_frame("cid1", "buyer9", "777", "你好")
inner = json.loads(base64.b64decode(sf["body"][0]["content"]["custom"]["data"]))
check("发送帧结构（cid/双层内容/收件人）",
      sf["lwp"] == "/r/MessageSend/sendByReceiverScope" and sf["body"][0]["cid"] == "cid1@goofish"
      and inner == {"contentType": 1, "text": {"text": "你好"}}
      and sf["body"][1]["actualReceivers"] == ["buyer9@goofish", "777@goofish"])
check("注册/ACK/心跳帧",
      p.build_reg_frame("tok", "did")["headers"]["token"] == "tok" and
      p.build_ack({"headers": {"mid": "m", "sid": "s"}})["code"] == 200 and
      p.build_heartbeat()["lwp"] == "/!")
res = p.fetch_im_token("unb=1; _m_h5_tk=x_1", "did", timeout=8)
check("取 Token 不抛异常（假 Cookie 优雅失败）",
      isinstance(res, dict) and res["ok"] is False and bool(res["error"]), str(res))
check("富文本描述 → 纯文本片段",
      p.rich_text_texts(json.dumps({"children": [
          {"type": "Element", "children": [{"type": "Text", "text": "标题"},
                                           {"type": "Text", "text": "描述段"}]}]}))
      == ["标题", "描述段"])
fd = p.fetch_item_detail("unb=1; _m_h5_tk=x_1", "123", timeout=8)
check("fetch_item_detail 失败优雅返回",
      isinstance(fd, dict) and fd["ok"] is False and bool(fd["error"]), str(fd)[:160])
sess_item = {"data": base64.b64encode(json.dumps({
    "chatType": 1, "sessionId": "62049254758",
    "operation": {"receiverIds": ["777"], "sessionInfo": {
        "sessionId": "62049254758", "sessionType": 1, "createTime": 1780456020000,
        "extensions": {"itemId": "1055398050411", "itemTitle": "测试商品",
                       "ownerUserId": "777", "extUserId": "888", "orderId": "123"}}}}).encode()).decode()}
ss = p.parse_session_summary(sess_item, "777")
check("会话摘要解析（vulcan 回填：对家/商品/标题）",
      ss and ss["chat_id"] == "62049254758" and ss["peer_id"] == "888"
      and ss["item_id"] == "1055398050411" and ss["item_title"] == "测试商品", str(ss))
check("普通消息项不算会话摘要",
      p.parse_session_summary({"data": base64.b64encode(b'{"1":{"2":"c@goofish"}}').decode()}, "777") is None)

a, b = socket.socketpair()
w = p.WSClient(); w.sock = a
b.sendall(p.encode_ws_frame(0x1, "LWP你好".encode(), mask=False))
ok1 = w.recv_text() == "LWP你好"
b.sendall(p.encode_ws_frame(0x1, b"frag1", mask=False, fin=False))
b.sendall(p.encode_ws_frame(0x0, b"-frag2", mask=False, fin=True))
ok2 = w.recv_text() == "frag1-frag2"
b.sendall(p.encode_ws_frame(0x9, b"hb", mask=False))
box = {}
th = threading.Thread(target=lambda: box.setdefault("t", w.recv_text()), daemon=True); th.start()
b.settimeout(2); pong = b.recv(64)
b.sendall(p.encode_ws_frame(0x1, b"after", mask=False)); th.join(2)
ok3 = pong[0] == 0x8A and box.get("t") == "after"
b.sendall(p.encode_ws_frame(0x8, b"", mask=False))
try: w.recv_text(); ok4 = False
except p.WSClosed: ok4 = True
check("WebSocket 帧编解码（文本/分片/ping-pong/close）", ok1 and ok2 and ok3 and ok4)

# ================= B. HTTP 接口 =================
print("\n--- B. HTTP 接口 ---")
s, r = jreq("POST", "/api/products", {"sku": f"PKM-{U4}", "name": "宝可梦测试卡 A", "category": "宝可梦",
                                       "purchase_price": 1200, "sell_price": "299",
                                       "xianyu_item_id": f"XY-{U4}", "internal_note": "内部成本勿外泄"})
check("创建商品（含闲鱼商品ID/在售价格）", s == 201 and r["data"]["sell_price"] == 299.0
      and r["data"]["xianyu_item_id"] == f"XY-{U4}", str(r))
pid = r["data"]["id"]
s, r = jreq("POST", "/api/products", {"sku": f"PKM-{U4}", "name": "重复", "category": "宝可梦"})
check("SKU 重复被拒绝", s == 409)
s, r = jreq("POST", "/api/products", {"sku": f"X-{U4}", "name": "重复ID", "category": "其他",
                                       "xianyu_item_id": f"XY-{U4}"})
check("闲鱼商品ID重复被拒绝", s == 409 and r["error_code"] == "ITEM_DUPLICATE")
for itype, name, rgb in [("front", "front.png", (255, 0, 0)), ("receipt", "r.png", (255, 255, 0))]:
    s, r = upload(pid, itype, [(name, png(rgb))])
    check(f"上传{itype}照片", s == 201, str(r))
s, r = upload(pid, "front", [("fake.png", b"not an image")])
check("伪造图片被拒绝", s == 400)

s, r = jreq("PUT", "/api/settings", {"xy_cookie": f"unb={U4}; _m_h5_tk=tok_1"})
check("保存 Cookie", s == 200)
s, r = jreq("GET", "/api/settings")
check("Cookie 与 API Key 不回显",
      "xy_cookie" not in r["data"] and r["data"]["xy_cookie_set"] is True and "ai_api_key" not in r["data"])
s, r = jreq("PUT", "/api/settings", {"auto_reply_enabled": True, "auto_debounce_sec": "7"})
s, r2 = jreq("GET", "/api/settings")
check("自动回复开关/防抖保存", s == 200 and r2["data"]["auto_reply_enabled"] == "1"
      and r2["data"]["auto_debounce_sec"] == "7")
s, r = jreq("GET", "/api/xianyu/status")
check("闲鱼状态接口", s == 200 and "cookie_state" in r["data"] and r["data"]["cookie_set"])
s, r = jreq("POST", "/api/xianyu/test-cookie", {"cookie": "junk_no_equals"})
check("测试坏 Cookie 优雅返回", s == 200 and r["data"]["ok"] is False and r["data"]["myid"] == "")
s, r = jreq("POST", "/api/xianyu/reconnect")
check("重连接口", s == 200)

# 会话 fixtures（直接写库，模拟引擎已收过消息）
c = app.db()
def fixture_conv(chat_id, item_id=None, product_id=None, mode="auto",
                 msgs=(("in", "buyer", "pending", "测试消息", "text", None),)):
    cid, t = uuid.uuid4().hex[:16], app.now_iso()
    c.execute("""INSERT INTO conversations (id,chat_id,buyer_id,buyer_nick,item_id,product_id,
        last_message,last_sender,last_message_at,mode,created_at,updated_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
              (cid, chat_id, "b-" + chat_id, "测试买家", item_id, product_id,
               "测试消息", "买家", t, mode, t, t))
    for i, (direction, source, status, content, mtype, reason) in enumerate(msgs):
        c.execute("""INSERT INTO messages (id,conversation_id,direction,source,sender_id,
            sender_nick,content,msg_type,dedup_key,status,hold_reason,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (uuid.uuid4().hex[:16], cid, direction, source, "b-" + chat_id,
                   "测试买家" if direction == "in" else "卖家", content, mtype,
                   f"fix:{chat_id}:{i}", status, reason, app.ts_iso(int(time.time() * 1000) + i)))
    return cid
c.execute("INSERT OR REPLACE INTO settings VALUES('ai_provider','faq')")
c.commit()
chat_id = f"CHAT-{U4}"
conv_id = fixture_conv(chat_id, item_id=f"XY-{U4}", product_id=pid)
c.commit(); c.close()

s, r = jreq("GET", "/api/conversations")
check("会话列表（含商品名/待人工计数）",
      s == 200 and any(x["chat_id"] == chat_id and x["product_name"] for x in r["data"]))
s, r = jreq("GET", f"/api/conversations/{conv_id}")
check("会话详情（消息+商品）", s == 200 and r["data"]["product"]["sku"] == f"PKM-{U4}"
      and len(r["data"]["messages"]) == 1)
s, r = jreq("PUT", f"/api/conversations/{conv_id}", {"mode": "manual"})
check("会话切换接管模式", s == 200 and r["data"]["mode"] == "manual")
s, r = jreq("PUT", f"/api/conversations/{conv_id}", {"mode": "auto"})
check("会话交还 AI", s == 200 and r["data"]["mode"] == "auto")
s, r = jreq("PUT", f"/api/conversations/{conv_id}", {"product_id": None})
check("解除商品关联", s == 200 and r["data"]["product_id"] is None)
s, r = jreq("PUT", f"/api/conversations/{conv_id}", {"product_id": pid})
check("关联商品", s == 200 and r["data"]["product_id"] == pid)
s, r = jreq("PUT", f"/api/conversations/{conv_id}", {"clear_attention": True})
check("清掉待人工", s == 200)
s, r = jreq("POST", f"/api/conversations/{conv_id}/messages", {"content": "人工回复"})
check("未连闲鱼时人工回复返回 503", s == 503 and r["error_code"] == "XY_NOT_READY", str(r))
s, r = jreq("POST", f"/api/conversations/{conv_id}/messages", {"content": "  "})
check("空回复被拒绝", s == 400)
s, r = jreq("GET", "/api/conversations/nope")
check("会话不存在 404", s == 404)

s, r = jreq("GET", "/api/dashboard")
check("Dashboard 统计", s == 200 and r["data"]["products"] >= 1 and r["data"]["conversations"] >= 1
      and "xianyu" in r["data"], str(r["data"])[:200])
s, r = jreq("POST", "/api/faq", {"question": f"测试问题{U4}", "answer": "测试回答", "category": "测试"})
check("FAQ 新增", s == 201)
fid = r["data"]["id"]
s, r = jreq("PUT", f"/api/faq/{fid}", {"enabled": False})
check("FAQ 停用", s == 200 and r["data"]["enabled"] == 0)
s, r = jreq("DELETE", f"/api/faq/{fid}")
check("FAQ 删除", s == 200)
s, r = jreq("GET", "/api/logs")
check("操作日志有记录", s == 200 and len(r["data"]) >= 5)
s, r = jreq("GET", "/api/nope")
check("未知接口 404", s == 404)
_h = lambda pw: {"Authorization": "Basic " + base64.b64encode(("any:" + pw).encode()).decode()}
check("Basic auth 校验（JCD_PASSWORD 机制）",
      app.basic_auth_ok(_h("secret"), "secret") and app.basic_auth_ok(_h("s3cr:t"), "s3cr:t")
      and not app.basic_auth_ok(_h("bad"), "secret") and not app.basic_auth_ok({}, "secret")
      and not app.basic_auth_ok(_h("x"), ""), "auth helper")

# 备份/恢复
s, raw = req("GET", "/api/system/backup")
z = zipfile.ZipFile(io.BytesIO(raw)); names = z.namelist()
sj = json.loads(z.read("settings.json"))
check("备份含数据库与照片，且不含秘密配置",
      s == 200 and "database/app.db" in names and any(n.startswith("products/") for n in names)
      and "xy_cookie" not in sj and "ai_api_key" not in sj)
boundary = "----" + uuid.uuid4().hex
body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"backup.zip\"\r\n"
        "Content-Type: application/zip\r\n\r\n").encode() + raw + f"\r\n--{boundary}--\r\n".encode()
s, raw2 = req("POST", "/api/system/restore", raw=body, ctype=f"multipart/form-data; boundary={boundary}")
check("恢复备份成功", s == 200, raw2.decode()[:200])
s, r = jreq("GET", f"/api/conversations/{conv_id}")
check("恢复后会话完整", s == 200 and r["data"]["product"]["sku"] == f"PKM-{U4}")

# ================= C. 回复引擎行为 =================
print("\n--- C. 回复引擎 ---")
class FakeService:
    myid = "777"
    def __init__(self): self.sent = []
    def send_text(self, chat_id, to_user_id, content):
        self.sent.append((chat_id, to_user_id, content)); return True, ""
fake = FakeService(); app.ENGINE.service = fake; eng = app.ENGINE
NOW = int(time.time() * 1000)

def raw(cid, sender, text, item_id="", ts=None, mid=None, nick="买家", img=None):
    content = ({"contentType": 2, "image": {"pics": [{"url": img}]}} if img
               else {"contentType": 1, "text": {"text": text}})
    return {"1": {"2": f"{cid}@goofish", "5": ts or NOW, "3": mid,
                  "10": {"senderUserId": f"{sender}@goofish", "senderNick": nick,
                         "reminderContent": "[图片]" if img else text,
                         "reminderUrl": f"https://x?itemId={item_id}&y=1" if item_id else ""},
                  "6": {"3": {"5": json.dumps(content, ensure_ascii=False)}}}}

def rows_of(chat):
    cc = app.db()
    conv = cc.execute("SELECT * FROM conversations WHERE chat_id=?", (chat,)).fetchone()
    out = [dict(x) for x in cc.execute(
        "SELECT direction,source,status,hold_reason,content,msg_type FROM messages "
        "WHERE conversation_id=? ORDER BY created_at,id", (conv["id"],))] if conv else []
    cc.close(); return (dict(conv) if conv else None), out

# 商品关联 + FAQ 自动回复
item2 = f"XY2-{U4}"
cc = app.db(); pid2 = uuid.uuid4().hex[:16]
cc.execute("""INSERT INTO products (id,sku,name,category,description,public_note,sell_price,
 xianyu_item_id,status,created_at,updated_at) VALUES (?,?,'引擎测试卡','宝可梦','日版','附小票',88.0,?,
 'available',?,?)""", (pid2, f"ENG-{U4}", item2, app.now_iso(), app.now_iso()))
cc.commit(); cc.close()
chatA = f"ENG-A-{U4}"
eng.on_message(raw(chatA, "buyerA", "请问这是在日本购买的吗？有小票吗？", item_id=item2, mid="mA"), "777")
convA, _ = rows_of(chatA)
check("引擎：会话建立并自动关联商品", convA and convA["product_id"] == pid2)
eng.reply(convA["id"]); time.sleep(0.1)
_, rA = rows_of(chatA)
outs = [x for x in rA if x["direction"] == "out"]
check("引擎：FAQ 自动发送（in=auto_sent, out=sent）",
      len(fake.sent) == 1 and outs and outs[-1]["source"] == "faq" and outs[-1]["status"] == "sent"
      and any(x["status"] == "auto_sent" for x in rA if x["direction"] == "in"), str(rA))
check("引擎：重复推送去重",
      eng.on_message(raw(chatA, "buyerA", "请问这是在日本购买的吗？有小票吗？", item_id=item2, mid="mA"), "777") is None)
n1 = len(fake.sent); eng.reply(convA["id"])
check("引擎：认领防双发（重复 reply 只发一次）", len(fake.sent) == n1)

def hold_case(chat, text, kw, img=None):
    eng.on_message(raw(chat, "b-" + chat, text, mid="m-" + chat, img=img), "777")
    conv, _ = rows_of(chat); eng.reply(conv["id"])
    _, rr = rows_of(chat)
    ins = [x for x in rr if x["direction"] == "in"]
    return (bool(ins) and ins[-1]["status"] == "hold"
            and kw in (ins[-1]["hold_reason"] or "")), (ins[-1] if ins else None)

ok, last = hold_case(f"ENG-B-{U4}", "能退款吗？", "退款")
check("引擎：敏感词转人工", ok, str(last))
ok, last = hold_case(f"ENG-C-{U4}", "能便宜点吗", "议价")
check("引擎：砍价转人工", ok, str(last))
ok, last = hold_case(f"ENG-D-{U4}", "", "图片", img="http://i/1.jpg")
check("引擎：图片转人工", ok and last["msg_type"] == "image", str(last))

n_before = len(rows_of(chatA)[1])
eng.on_message(raw(chatA, "777", fake.sent[0][2], mid="mEcho", nick="卖家"), "777")  # chatA 的 FAQ 回复（第一条发送）
check("引擎：发送回显合并不重复", len(rows_of(chatA)[1]) == n_before)
eng.on_message(raw(chatA, "777", "我在手机闲鱼上回你", mid="mPhone",
                   ts=NOW + 60000, nick="卖家"), "777")
_, rA2 = rows_of(chatA)
selfs = [x for x in rA2 if x["source"] == "self"]
check("引擎：卖家手机回复记为 self/skipped",
      selfs and selfs[-1]["status"] == "skipped" and selfs[-1]["direction"] == "out", str(rA2[-1:]))

chatE = f"ENG-E-{U4}"
eng.on_message(raw(chatE, "buyerE", "在吗", mid="mE"), "777")
convE, _ = rows_of(chatE)
cc = app.db(); cc.execute("UPDATE conversations SET mode='manual' WHERE id=?", (convE["id"],)); cc.commit(); cc.close()
eng.reply(convE["id"])
_, rE = rows_of(chatE)
check("引擎：接管模式 → manual", rE[-1]["status"] == "manual")
cc = app.db(); cc.execute("INSERT OR REPLACE INTO settings VALUES('auto_reply_enabled','0')"); cc.commit(); cc.close()
chatF = f"ENG-F-{U4}"
eng.on_message(raw(chatF, "buyerF", "你好", mid="mF"), "777")
convF, _ = rows_of(chatF); eng.reply(convF["id"])
_, rF = rows_of(chatF)
check("引擎：总开关关闭 → manual", rF[-1]["status"] == "manual")
cc = app.db(); cc.execute("INSERT OR REPLACE INTO settings VALUES('auto_reply_enabled','1')"); cc.commit(); cc.close()

eng.on_message({"1": {"2": f"ENG-G-{U4}@goofish", "5": NOW, "3": "mG",
                      "6": {"3": {"2": "[我已拍下，待付款]", "1": {"1": "b@goofish"}}}}}, "777")
_, rG = rows_of(f"ENG-G-{U4}")
check("引擎：交易卡片只记录不回复",
      rG and rG[-1]["msg_type"] == "card" and rG[-1]["status"] == "skipped" and rG[-1]["source"] == "system")

eng.backfill([{"chat_id": f"BF-{U4}", "peer_id": "b-bf", "item_id": item2,
               "item_title": "回填测试", "order_id": None,
               "create_ms": NOW - 86400000, "arouse_ms": NOW - 3600000}])
convBF, _ = rows_of(f"BF-{U4}")
check("引擎：会话回填（建会话+商品关联+标题）",
      convBF and convBF["product_id"] == pid2 and convBF["item_title"] == "回填测试"
      and convBF["buyer_id"] == "b-bf", str(convBF))
eng.backfill([{"chat_id": f"BF-{U4}", "peer_id": "b-bf", "item_id": item2,
               "item_title": "回填测试", "order_id": None,
               "create_ms": NOW - 86400000, "arouse_ms": NOW - 3600000}])
convBF2, _ = rows_of(f"BF-{U4}")
check("引擎：回填幂等（重连不重复建）", convBF2 and convBF2["id"] == convBF["id"])

# ---- 商品同步 ----
check("分类映射（平台类目 → 本系统分类）",
      app.map_category("商超代下单") == "代下单" and app.map_category("礼品卡") == "礼品卡"
      and app.map_category("宝可梦") == "宝可梦" and app.map_category("母婴") == "其他"
      and app.map_category("") == "其他")
cc = app.db()
cid_sync, t0 = uuid.uuid4().hex[:16], app.now_iso()
cc.execute("""INSERT INTO conversations (id,chat_id,buyer_id,item_id,mode,created_at,updated_at)
  VALUES(?,?,'b-sync','9001','auto',?,?)""", (cid_sync, f"SYNC-{U4}", t0, t0))
cc.commit(); cc.close()

def fake_fetch(cookie, item_id):
    if item_id == "9001":
        return {"ok": True, "item_id": "9001", "title": "Apple礼品卡【日区】", "price": 55.0,
                "description": "日区充值卡", "images": ["http://img/a.jpg", "http://img/b.heic"],
                "cat_name": "商超代下单", "item_status": "0", "quantity": 966,
                "error": "", "cookies": cookie}
    return {"ok": False, "item_id": item_id, "title": "", "price": None, "description": "",
            "images": [], "cat_name": "", "item_status": "", "quantity": None,
            "error": "FAIL_BIZ_USER_NOT_AUTH", "cookies": cookie}
fake_dl = lambda url: png((10, 20, 30)) if url.endswith(".jpg") else None
list_empty = lambda cookie, **kw: {"ok": True, "items": [], "has_more": False,
                                   "error": "", "cookies": cookie}

check("价格区间解析（取最低价）",
      p.parse_price_text("55.00~465.00") == 55.0 and p.parse_price_text("¥85.00") == 85.0
      and p.parse_price_text("") is None)
check("商品状态映射",
      app.map_item_status("在卖", "0") == "available" and app.map_item_status("售出", "1") == "sold"
      and app.map_item_status("审核中", "2") == "paused" and app.map_item_status("", "0") == "available")
check("SKU 库存文本",
      "面额:1000日元 ¥55.00（库存 183）" in app.sku_summary_text(
          [{"price": "55.00", "quantity": 183, "specs": "面额:1000日元"}]))

s1 = app.sync_products(fetch_detail=fake_fetch, download_image=fake_dl, fetch_list=list_empty)
cc = app.db()
prod = cc.execute("SELECT * FROM products WHERE xianyu_item_id='9001'").fetchone()
check("同步：新建商品（标题/售价/分类映射）",
      prod and prod["name"] == "Apple礼品卡【日区】" and prod["sell_price"] == 55.0
      and prod["category"] == "代下单" and prod["sku"] == "9001", str(prod and dict(prod)))
imgs = cc.execute("SELECT COUNT(*) FROM product_images WHERE product_id=?",
                  (prod["id"],)).fetchone()[0] if prod else 0
check("同步：主图入库且 HEIC 跳过", imgs == 1, imgs)
conv_sync = cc.execute("SELECT * FROM conversations WHERE chat_id=?", (f"SYNC-{U4}",)).fetchone()
check("同步：会话反向关联", bool(prod) and conv_sync and conv_sync["product_id"] == prod["id"])
check("同步：容忍非本人商品（NOT_AUTH 计入跳过）",
      s1["created"] >= 1 and any(e["item_id"] != "9001" for e in s1["errors"]), str(s1))
cc.close()
s2 = app.sync_products(fetch_detail=fake_fetch, download_image=fake_dl, fetch_list=list_empty)
cc = app.db()
prod2 = cc.execute("SELECT * FROM products WHERE xianyu_item_id='9001'").fetchone()
imgs2 = cc.execute("SELECT COUNT(*) FROM product_images WHERE product_id=?",
                   (prod2["id"],)).fetchone()[0]
cc.close()
check("同步：幂等（二次运行只更新、不新建、不重复图）",
      s2["created"] == 0 and s2["updated"] >= 1 and imgs2 == 1, str((s2["created"], s2["updated"], imgs2)))

# 列表驱动：详情接口失败（NOT_AUTH）但商品在列表里 → 用列表字段兜底建品
def fake_list(cookie, **kw):
    return {"ok": True, "has_more": False, "cookies": cookie, "items": [
        {"item_id": "8001", "title": "列表商品A", "price_text": "9.90~19.90", "price_min": 9.9,
         "image_url": "", "item_status": "1", "status_desc": "售出", "quantity": 0,
         "skus": [{"price": "9.90", "quantity": 3, "specs": "面额:小额"}]},
        {"item_id": "9001", "title": "Apple礼品卡【日区】", "price_text": "55.00~465.00",
         "price_min": 55.0, "image_url": "", "item_status": "0", "status_desc": "在卖",
         "quantity": 966, "skus": []}]}
det_calls = []
def counting_fetch(cookie, item_id):
    det_calls.append(item_id)
    return fake_fetch(cookie, item_id)
s3 = app.sync_products(fetch_detail=counting_fetch, download_image=fake_dl, fetch_list=fake_list)
cc = app.db()
prodA = cc.execute("SELECT * FROM products WHERE xianyu_item_id='8001'").fetchone()
check("同步：列表兜底建品（NOT_AUTH 商品用列表字段：标题/最低价/售出/SKU入描述）",
      prodA and prodA["name"] == "列表商品A" and prodA["sell_price"] == 9.9
      and prodA["status"] == "sold" and "规格与库存" in (prodA["description"] or "")
      and "面额:小额 ¥9.90（库存 3）" in (prodA["description"] or ""), str(prodA and dict(prodA)))
cc.close()
check("同步：7天内不重复拉详情（已富化的 9001 不再调 editdetail）",
      "9001" not in det_calls, str(det_calls[:8]))
s4 = app.sync_products(fetch_detail=counting_fetch, download_image=fake_dl, fetch_list=fake_list)
cc = app.db()
prodA2 = cc.execute("SELECT * FROM products WHERE sku='8001'").fetchone()
cc.close()
check("同步：二次运行不新建、状态跟随平台",
      s4["created"] == 0 and prodA2 and prodA2["status"] == "sold")

def two_page_list(cookie, **kw):
    if kw.get("page_no", 1) == 1:
        return {"ok": True, "has_more": True, "cookies": cookie,
                "items": [{"item_id": "P1", "title": "第一页商品", "price_text": "10.00",
                           "price_min": 10.0, "image_url": "", "item_status": "0",
                           "status_desc": "在卖", "quantity": 1, "skus": []}]}
    return {"ok": True, "has_more": False, "cookies": cookie,
            "items": [{"item_id": "P2", "title": "第二页商品", "price_text": "20.00",
                       "price_min": 20.0, "image_url": "", "item_status": "1",
                       "status_desc": "售出", "quantity": 0, "skus": []}]}
s5 = app.sync_products(fetch_detail=fake_fetch, download_image=fake_dl, fetch_list=two_page_list)
cc = app.db()
p1 = cc.execute("SELECT * FROM products WHERE sku='P1'").fetchone()
p2 = cc.execute("SELECT * FROM products WHERE sku='P2'").fetchone()
cc.close()
check("同步：列表翻页合并（两页都建品、状态各自跟随）",
      bool(p1) and p1["status"] == "available" and bool(p2) and p2["status"] == "sold",
      str((bool(p1), bool(p2))))
flaky_n = {"n": 0}
def flaky_list(cookie, **kw):
    flaky_n["n"] += 1
    if flaky_n["n"] == 1:
        return {"ok": False, "items": [], "has_more": False,
                "error": "FAIL_SYS_USER_VALIDATE", "cookies": cookie}
    return {"ok": True, "items": [], "has_more": False, "error": "", "cookies": cookie}
s6 = app.sync_products(fetch_detail=fake_fetch, download_image=fake_dl, fetch_list=flaky_list)
check("同步：列表页失败自动重试一次", flaky_n["n"] == 2 and s6["list_error"] == "",
      str((flaky_n["n"], s6.get("list_error"))))

d = app.parse_decision('```json\n{"action":"reply","reply":"在的","reason":""}\n```')
check("决策解析：代码块 + 旧 action 格式兼容", d["reply"] == "在的" and d["needs_human"] is False, str(d))
d = app.parse_decision('前言{"reply":"问一下老板哈","needs_human":true,"reason":"价格"}后语')
check("决策解析：散文嵌 JSON + needs_human", d["needs_human"] is True and "老板" in d["reply"], str(d))
d = app.parse_decision("纯文本没有 JSON")
check("决策解析：纯文本当回复", d["reply"] == "纯文本没有 JSON" and d["needs_human"] is False, str(d))
d = app.parse_decision('{"reply":"","needs_human":false}')
check("决策解析：空回复兜底过渡话术", d["reply"] == app.DEFAULT_ACK and d["needs_human"] is True, str(d))

cc = app.db()
cc.execute("INSERT OR REPLACE INTO settings VALUES('ai_provider','openai')")
cc.execute("INSERT OR REPLACE INTO settings VALUES('ai_base_url','http://127.0.0.1:1/v1')")  # 必拒连
cc.commit(); cc.close()
n_sent = len(fake.sent)
chatH = f"ENG-H-{U4}"
eng.on_message(raw(chatH, "buyerH", "这张卡什么版本", mid="mH"), "777")
convH, _ = rows_of(chatH); eng.reply(convH["id"])
_, rH = rows_of(chatH)
inH = [x for x in rH if x["direction"] == "in"]
outsH = [x for x in rH if x["direction"] == "out"]
check("引擎：AI 不可用且弱匹配 → 过渡话术照发 + 待人工",
      inH and inH[-1]["status"] == "hold" and "AI 不可用" in (inH[-1]["hold_reason"] or "")
      and outsH and outsH[-1]["source"] == "ack" and len(fake.sent) == n_sent + 1, str(rH))
chatI = f"ENG-I-{U4}"
eng.on_message(raw(chatI, "buyerI", "有小票吗", mid="mI"), "777")
convI, _ = rows_of(chatI); eng.reply(convI["id"])
_, rI = rows_of(chatI)
outsI = [x for x in rI if x["direction"] == "out"]
check("引擎：AI 不可用但强匹配 → FAQ 兜底发送",
      outsI and outsI[-1]["source"] == "faq" and outsI[-1]["status"] == "sent" and len(fake.sent) == n_sent + 2,
      str(rI))
cc = app.db()
cc.execute("INSERT OR REPLACE INTO settings VALUES('ai_provider','faq')")
cc.commit(); cc.close()

# ---- 卖家亲自在手机闲鱼回复 → AI 让位 ----
chatY = f"ENG-Y-{U4}"
eng.on_message(raw(chatY, "buyerY", "这是日本买的吗", mid="mY1"), "777")
convY, _ = rows_of(chatY)
eng.on_message(raw(chatY, "777", "是的，日本购入", mid="mY2",
                   ts=NOW + 120000, nick="卖家"), "777")
_, rY = rows_of(chatY)
inY = [x for x in rY if x["direction"] == "in"]
check("引擎：卖家手机亲自回复 → 买家消息标为已处理",
      inY and inY[-1]["status"] == "resolved", str(inY[-1:]))
n_before = len(fake.sent)
eng.reply(convY["id"])  # 就算定时器再触发也应空手而归
check("引擎：已让位 → AI 不再发送", len(fake.sent) == n_before, str(fake.sent[n_before:]))

chatZ = f"ENG-Z-{U4}"
eng.on_message(raw(chatZ, "buyerZ", "能退款吗", mid="mZ1"), "777")
convZ, _ = rows_of(chatZ); eng.reply(convZ["id"])   # 过渡话术照发 + hold
n_z = len(fake.sent)
eng.on_message(raw(chatZ, "777", "可以退的，别担心", mid="mZ2",
                   ts=NOW + 130000, nick="卖家"), "777")
_, rZ = rows_of(chatZ)
inZ = [x for x in rZ if x["direction"] == "in"]
check("引擎：卖家替答了转人工的消息 → hold 清除",
      inZ and inZ[-1]["status"] == "resolved" and len(fake.sent) == n_z, str(inZ[-1:]))

# ---- AI 在线：自然回应 + 按需转人工（monkeypatch call_ai）----
orig_call = app.call_ai
cc = app.db()
cc.execute("INSERT OR REPLACE INTO settings VALUES('ai_provider','openai')")
cc.commit(); cc.close()
n0 = len(fake.sent)
app.call_ai = lambda s, p, prompt: '{"reply":"在的哦～","needs_human":false,"reason":""}'
chatN = f"ENG-N-{U4}"
eng.on_message(raw(chatN, "buyerN", "在吗", mid="mN"), "777")
convN, _ = rows_of(chatN); eng.reply(convN["id"])
_, rN = rows_of(chatN)
inN = [x for x in rN if x["direction"] == "in"]
outsN = [x for x in rN if x["direction"] == "out"]
check("引擎：AI 自然回应且无需人工 → 直发 auto_sent",
      len(fake.sent) == n0 + 1 and fake.sent[-1][2] == "在的哦～"
      and outsN and outsN[-1]["source"] == "ai" and inN[-1]["status"] == "auto_sent", str(rN[-2:]))
app.call_ai = lambda s, p, prompt: '{"reply":"这个我问一下老板哈～","needs_human":true,"reason":"价格让不让"}'
chatN2 = f"ENG-N2-{U4}"
eng.on_message(raw(chatN2, "buyerN2", "能便宜点吗", mid="mN2"), "777")
convN2, _ = rows_of(chatN2); eng.reply(convN2["id"])
_, rN2 = rows_of(chatN2)
inN2 = [x for x in rN2 if x["direction"] == "in"]
outsN2 = [x for x in rN2 if x["direction"] == "out"]
check("引擎：要拍板 → 回复照发 + 标待人工带原因",
      len(fake.sent) == n0 + 2 and outsN2 and outsN2[-1]["status"] == "sent"
      and inN2[-1]["status"] == "hold" and inN2[-1]["hold_reason"] == "价格让不让", str(rN2[-2:]))
app.call_ai = orig_call
cc = app.db(); cc.execute("INSERT OR REPLACE INTO settings VALUES('ai_provider','faq')"); cc.commit(); cc.close()

print(f"\n结果：{passed} 通过，{failed} 失败")
raise SystemExit(1 if failed else 0)