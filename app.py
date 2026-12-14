#!/usr/bin/env python3
"""Japan Card · 闲鱼 AI 客服 V0.2（零依赖，仅本机使用）。

Run:  python3 app.py            -> http://127.0.0.1:8765
Env:  JCD_PORT, JCD_DATA_DIR, JCD_MAX_IMAGE_MB

V0.1（照片交付管理）→ V0.2（AI 自动回复）：
- 闲鱼没有官方 API，自动发货不现实；改为逆向协议 + Cookie 直连闲鱼 IM
  （mtop 取 token + WebSocket 长连接收发消息，协议层见 xy_proto.py）。
- 后台线程收买家消息 → 组装上下文（商品资料 + 会话历史 + FAQ）→ AI 决策：
  有把握自动发送；拿不准（退款/真伪/争议/砍价/图片/语音）标记「待人工」。
- 商品库、照片、FAQ 成为 AI 客服的知识库（只有公开字段进 AI 上下文，
  购买价/内部备注绝不外发）。
- 订单/交付（ZIP）流程移除；订单数据表保留在旧库中不再使用。
"""
import base64
import hashlib
import hmac
import io
import json
import os
import re
import socket
import sqlite3
import sys
import threading
import time
import urllib.request
import uuid
import zipfile
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote

import xy_proto as xy

BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("JCD_DATA_DIR", BASE / "data"))
DB_PATH = DATA / "database" / "app.db"
PRODUCTS_DIR = DATA / "products"
BACKUPS_DIR = DATA / "backups"
MAX_IMAGE = int(os.environ.get("JCD_MAX_IMAGE_MB", "15")) * 1024 * 1024
JST = timezone(timedelta(hours=9))
# 可选访问密码（JCD_PASSWORD）：设置后所有请求需 Basic auth；留空 = 无密码
ACCESS_PASSWORD = os.environ.get("JCD_PASSWORD", "").strip()
IMAGE_TYPES = {"front", "back", "detail", "other", "receipt"}
CATEGORIES = {"宝可梦", "游戏王", "明星卡", "球星卡", "礼品卡", "代下单", "其他"}


def map_category(cat_name):
    """闲鱼平台类目名 → 本系统分类（对不上就归「其他」，用户可手改）。"""
    cat = (cat_name or "").strip()
    if not cat:
        return "其他"
    if cat in CATEGORIES:
        return cat
    if "礼品卡" in cat:
        return "礼品卡"
    if "代下单" in cat or "商超" in cat:
        return "代下单"
    return "其他"


def map_item_status(status_desc, item_status=""):
    """平台商品状态 → 本系统商品状态。"""
    d = str(status_desc or "").strip()
    if "在卖" in d or "在售" in d:
        return "available"
    if "售出" in d or "已售" in d:
        return "sold"
    if d:
        return "paused"          # 审核中/下架等
    return {"0": "available", "1": "sold"}.get(str(item_status), "paused")


def sku_summary_text(skus, limit=12):
    """多规格明细 → 描述里可用的文本行（让 AI 能答「某面额多少钱/有货吗」）。"""
    lines = []
    for s in (skus or [])[:limit]:
        if not isinstance(s, dict):
            continue
        specs, price, qty = s.get("specs") or "", s.get("price") or "", s.get("quantity")
        if not specs and price in ("", None):
            continue
        line = f"- {specs}" if specs else "-"
        if price not in ("", None):
            line += f" ¥{price}"
        if qty not in ("", None):
            line += f"（库存 {qty}）"
        lines.append(line)
    return "\n".join(lines)
PRODUCT_STATUS = {"available", "sold", "paused", "archived"}
CONV_MODES = {"auto", "manual"}
# 需要人工关注的消息状态（会话红/蓝点计数用）
ATTENTION_STATUSES = ("hold", "manual", "pending")
# 命中即转人工（不经 AI）
SENSITIVE = ["退款", "退货", "赔偿", "真伪", "假货", "争议", "投诉", "举报"]
BARGAIN = ["刀", "便宜", "优惠", "最低", "包邮", "少点", "降价", "能少"]
# AI 不可用且无 FAQ 可答时的过渡话术（保住「句句有回应」）
DEFAULT_ACK = "您好，收到～这个我先确认一下，稍后回复您哈。"
HISTORY_LIMIT = 10          # 进 AI 上下文的历史条数
# 本地模型默认端点（OpenAI 兼容）与默认模型名：服务端要求精确 model id，
# 设置里模型名留空时用这个
DEFAULT_AI_BASE = "http://127.0.0.1:8001/v1"
DEFAULT_AI_MODEL = "corysus/Qwen4-35B-A3B-Uncensored-Sushi-STQ-6bpw"
OLD_AI_BASE = "http://127.0.0.1:12345/v1"   # 旧默认，init_db 里迁移
DEFAULT_FAQ = [
    ("这是日本购买的吗？", "您好，是的，这张卡是在日本购买的。", "购买"),
    ("有购买小票吗？", "您好，可以提供对应的日本购买小票照片，下单后会和卡片照片一起发给您。", "小票"),
    ("有其他照片吗？", "您好，可以提供商品正面、背面及细节照片，您想确认哪个位置也可以告诉我。", "照片"),
    ("商品什么时候交付？", "您好，我确认好照片后会尽快发给您，具体以实际处理进度为准。", "交付"),
    ("可以确认商品细节吗？", "您好，可以的，请告诉我您想确认的具体位置，我拍给您看。", "照片"),
]


def now_iso():
    return datetime.now(JST).isoformat(timespec="seconds")


def ts_iso(ms):
    """消息时间戳（毫秒）→ JST ISO；无效则用当前时间。"""
    if not ms:
        return now_iso()
    try:
        return datetime.fromtimestamp(int(ms) / 1000, JST).isoformat(timespec="seconds")
    except Exception:
        return now_iso()


def trunc(s, n=120):
    s = str(s or "")
    return s if len(s) <= n else s[:n] + "…"


def uid():
    return uuid.uuid4().hex[:16]


def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    PRODUCTS_DIR.mkdir(parents=True, exist_ok=True)
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS products(
      id TEXT PRIMARY KEY, sku TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
      category TEXT NOT NULL, description TEXT, purchase_price REAL,
      purchase_date TEXT, purchase_location TEXT,
      status TEXT NOT NULL DEFAULT 'available', internal_note TEXT,
      public_note TEXT, xianyu_item_id TEXT, sell_price REAL,
      detail_synced_at TEXT,
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS product_images(
      id TEXT PRIMARY KEY, product_id TEXT NOT NULL REFERENCES products(id),
      file_name TEXT NOT NULL, storage_path TEXT NOT NULL, image_type TEXT NOT NULL,
      display_order INTEGER DEFAULT 0, file_size INTEGER, mime_type TEXT,
      created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS conversations(
      id TEXT PRIMARY KEY, chat_id TEXT NOT NULL UNIQUE,
      buyer_id TEXT, buyer_nick TEXT, item_id TEXT, item_title TEXT,
      product_id TEXT REFERENCES products(id),
      last_message TEXT, last_sender TEXT, last_message_at TEXT,
      mode TEXT NOT NULL DEFAULT 'auto',
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS messages(
      id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id),
      direction TEXT NOT NULL,               -- in | out
      source TEXT NOT NULL,                  -- buyer|self|ai|faq|human|system
      sender_id TEXT, sender_nick TEXT, content TEXT,
      msg_type TEXT NOT NULL DEFAULT 'text', -- text|image|voice|card
      dedup_key TEXT UNIQUE,                 -- in:<推送ID或哈希> / out:<本地ID>
      status TEXT NOT NULL DEFAULT 'pending',
      -- in:  pending → processing → auto_sent|hold|manual|resolved|skipped
      -- out: sending|sent|failed|skipped
      hold_reason TEXT,
      created_at TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, created_at);
    CREATE INDEX IF NOT EXISTS idx_conv_recent ON conversations(last_message_at);
    CREATE TABLE IF NOT EXISTS faq(
      id TEXT PRIMARY KEY, question TEXT NOT NULL, answer TEXT NOT NULL,
      category TEXT, enabled INTEGER NOT NULL DEFAULT 1,
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS operation_logs(
      id TEXT PRIMARY KEY, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL,
      action TEXT NOT NULL, details_json TEXT, created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
    """)
    # 旧库迁移：products 补新列（V0.1 的 orders/deliveries 表留着不再使用）
    cols = {r["name"] for r in c.execute("PRAGMA table_info(products)")}
    if cols and "xianyu_item_id" not in cols:
        c.execute("ALTER TABLE products ADD COLUMN xianyu_item_id TEXT")
    if cols and "sell_price" not in cols:
        c.execute("ALTER TABLE products ADD COLUMN sell_price REAL")
    if cols and "detail_synced_at" not in cols:
        c.execute("ALTER TABLE products ADD COLUMN detail_synced_at TEXT")
    ccols = {r["name"] for r in c.execute("PRAGMA table_info(conversations)")}
    if ccols and "item_title" not in ccols:
        c.execute("ALTER TABLE conversations ADD COLUMN item_title TEXT")
    if c.execute("SELECT COUNT(*) FROM faq").fetchone()[0] == 0:
        for q, a, cat in DEFAULT_FAQ:
            c.execute("INSERT INTO faq (id,question,answer,category,enabled,created_at,updated_at)"
                      " VALUES(?,?,?,?,1,?,?)", (uid(), q, a, cat, now_iso(), now_iso()))
    defaults = {
        "ai_provider": "openai",  # openai 兼容(含本地模型) | ollama | faq
        "ai_base_url": DEFAULT_AI_BASE,
        "ai_model": DEFAULT_AI_MODEL, "ai_api_key": "",
        "ai_tone": "自然、礼貌、简短",
        "xy_cookie": "", "xy_device_id": "",
        "auto_reply_enabled": "1", "auto_debounce_sec": "6",
    }
    for k, v in defaults.items():
        c.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (k, v))
    # 迁移：旧默认端点 12345 → 8001；模型名为空的补默认（服务端要精确 id）
    s = get_settings(c)
    if s.get("ai_base_url") == OLD_AI_BASE:
        c.execute("INSERT OR REPLACE INTO settings VALUES('ai_base_url',?)", (DEFAULT_AI_BASE,))
    if not (s.get("ai_model") or "").strip():
        c.execute("INSERT OR REPLACE INTO settings VALUES('ai_model',?)", (DEFAULT_AI_MODEL,))
    c.commit(); c.close()


def log(c, entity, eid, action, details=None):
    c.execute("INSERT INTO operation_logs VALUES(?,?,?,?,?,?)",
              (uid(), entity, eid, action,
               json.dumps(details or {}, ensure_ascii=False), now_iso()))


def get_settings(c):
    return {r["key"]: r["value"] for r in c.execute("SELECT * FROM settings")}


def row_dict(r):
    return dict(r) if r else None


def product_with_images(c, p):
    d = row_dict(p)
    imgs = c.execute("SELECT id,product_id,file_name,image_type,display_order,"
                     "file_size,mime_type,created_at FROM product_images "
                     "WHERE product_id=? ORDER BY display_order,created_at",
                     (p["id"],)).fetchall()
    d["images"] = [row_dict(i) for i in imgs]
    return d


def detect_image(data):
    if data[:3] == b"\xff\xd8\xff": return "jpg", "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n": return "png", "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP": return "webp", "image/webp"
    return None, None


def parse_multipart(body, content_type):
    m = re.search(r"boundary=(.+)", content_type or "")
    if not m: return {}, []
    boundary = m.group(1).strip().strip('"').encode()
    fields, files = {}, []
    for part in body.split(b"--" + boundary):
        if part in (b"", b"--", b"--\r\n", b"\r\n"): continue
        part = part[2:] if part.startswith(b"\r\n") else part
        part = part[:-2] if part.endswith(b"\r\n") else part
        if part.endswith(b"--"): part = part[:-2].rstrip(b"\r\n")
        head, sep, data = part.partition(b"\r\n\r\n")
        if not sep: continue
        head = head.decode("utf-8", "replace")
        name_m = re.search(r'name="([^"]*)"', head)
        if not name_m: continue
        fn_m = re.search(r'filename="([^"]*)"', head)
        if fn_m and fn_m.group(1):
            files.append((name_m.group(1), fn_m.group(1), data))
        else:
            fields[name_m.group(1)] = data.decode("utf-8", "replace")
    return fields, files


# ---------------------------------------------------------------- AI（模块级，供引擎与接口共用）

def call_ai(s, provider, prompt):
    base = (s.get("ai_base_url") or "").rstrip("/")
    model = s.get("ai_model") or ""
    if provider == "ollama":
        url = (base or "http://127.0.0.1:11434") + "/api/chat"
        payload = {"model": model or "qwen2.5", "stream": False,
                   "messages": [{"role": "user", "content": prompt}]}
        headers = {"Content-Type": "application/json"}
        parse = lambda d: d["message"]["content"].strip()
    else:  # OpenAI 兼容接口（含卖家本地模型）
        url = (base or DEFAULT_AI_BASE) + "/chat/completions"
        payload = {"model": model or DEFAULT_AI_MODEL, "temperature": 0.3,
                   "messages": [{"role": "user", "content": prompt}]}
        headers = {"Content-Type": "application/json"}
        if s.get("ai_api_key"):
            headers["Authorization"] = "Bearer " + s["ai_api_key"]
        # content 为最终回复；reasoning_content（思考链）单独存放，不取
        parse = lambda d: (d["choices"][0]["message"].get("content") or "").strip()
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=60) as resp:  # 推理模型可能想很久
        return parse(json.loads(resp.read()))


def faq_match(c, message, min_score=1, limit=3):
    """FAQ 二元语法匹配。min_score=1 供 AI prompt 参考；
    AI 不可用时的兜底自动发送建议用 min_score=2，避免答非所问。"""
    rows = c.execute("SELECT * FROM faq WHERE enabled=1").fetchall()
    def score(r):
        text = r["question"]
        grams = {text[i:i+2] for i in range(len(text) - 1)}
        return sum(1 for g in grams if g in message)
    scored = [(score(r), r) for r in rows]
    scored = [(s, r) for s, r in scored if s >= min_score]
    scored.sort(key=lambda x: -x[0])
    return [r for _, r in scored[:limit]]


def faq_strong(rows, message, min_score=2):
    """从已匹配的 FAQ 里挑「强匹配」（score≥min_score）的第一条，供兜底自动发送。"""
    def score(r):
        text = r["question"]
        grams = {text[i:i+2] for i in range(len(text) - 1)}
        return sum(1 for g in grams if g in message)
    best = [r for r in rows if score(r) >= min_score]
    best.sort(key=score, reverse=True)
    return best[0] if best else None


def basic_auth_ok(headers, password):
    """Basic auth 校验：取 Authorization: Basic base64(user:pass) 的密码部分比对。"""
    auth = (headers or {}).get("Authorization", "") or ""
    if not auth.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(auth[6:].strip()).decode("utf-8")
    except Exception:
        return False
    _, _, pw = decoded.partition(":")
    return bool(password) and hmac.compare_digest(pw, password)


def lan_ip():
    """尽力探测本机局域网 IP（UDP connect 不发流量，只查路由）。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"


def parse_decision(raw):
    """AI 输出 → {reply, needs_human, reason}。

    宽容解析：JSON / 代码块 / 散文里嵌 JSON / 纯文本（当回复发）/ 旧 action 格式。
    reply 永远非空（空则回过渡话术并转人工）——「句句有回应」由这一层兜底。
    """
    raw = (raw or "").strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw).strip()
    obj = None
    try:
        obj = json.loads(raw)
    except Exception:
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            try:
                obj = json.loads(m.group(0))
            except Exception:
                obj = None
    if not isinstance(obj, dict):
        return {"reply": raw or DEFAULT_ACK, "needs_human": False, "reason": ""}

    def as_bool(v):
        return v if isinstance(v, bool) else str(v).strip().lower() in ("true", "1", "yes", "是")

    reply = str(obj.get("reply") or "").strip()
    reason = str(obj.get("reason") or "").strip()
    needs_human = as_bool(obj.get("needs_human"))
    if "needs_human" not in obj and "action" in obj:  # 旧 action 格式兼容
        needs_human = str(obj.get("action", "")).strip().lower() == "hold"
    if not reply:  # 空回复视为模型失误：过渡话术 + 转人工
        reply, needs_human = DEFAULT_ACK, True
        reason = reason or "AI 返回空回复"
    return {"reply": reply, "needs_human": needs_human, "reason": reason}


# ---------------------------------------------------------------- 回复引擎

class ReplyEngine:
    """买家消息 → 落库去重 → 防抖 → AI 自然回复（句句有回应）。

    需要拍板的消息（议价/退款/争议/图片/语音）在已回复的同时标「待人工」；
    AI 不可用时强匹配 FAQ 直发，否则过渡话术 + 待人工。
    卖家亲自在闲鱼端回过的消息 AI 让位。

    on_message 由闲鱼服务接收线程调用；reply 由防抖定时器线程调用；
    两个线程都通过独立的 sqlite 连接访问数据库。
    """

    def __init__(self, service=None):
        self.service = service
        self._timers = {}
        self._tlock = threading.Lock()

    # ---- 消息入口（服务接收线程）----
    def on_message(self, message, myid):
        parsed = xy.parse_chat_message(message, myid)
        if not parsed:
            return None
        ids = parsed["dedup_ids"]
        dedup = ids[0] if ids else hashlib.md5(
            f"{parsed['chat_id']}|{parsed['sender_id']}|{parsed['ts_ms']}|{parsed['text']}"
            .encode("utf-8")).hexdigest()
        dedup = "in:" + str(dedup)
        c = db()
        try:
            if c.execute("SELECT 1 FROM messages WHERE dedup_key=?", (dedup,)).fetchone():
                return None  # 重连补推的重复消息
            conv = self._upsert_conversation(c, parsed)
            cid = conv["id"]
            ts = ts_iso(parsed["ts_ms"])

            if parsed["is_self"]:
                # 卖家侧回显：优先合并进本系统刚发出的回复（避免重复气泡）
                matched = c.execute(
                    "SELECT id FROM messages WHERE conversation_id=? AND direction='out' "
                    "AND content=? AND status IN ('sending','sent') AND dedup_key LIKE 'out:%' "
                    "ORDER BY created_at DESC LIMIT 1",
                    (cid, parsed["text"])).fetchone()
                if matched:
                    c.execute("UPDATE messages SET dedup_key=? WHERE id=?", (dedup, matched["id"]))
                    self._touch_conversation(c, cid, parsed, ts)
                    c.commit()
                    return cid

            direction = "out" if parsed["is_self"] else "in"
            if direction == "in":
                source = "system" if (parsed["is_robot"] or parsed["is_tip"]
                                      or parsed["msg_type"] == "card") else "buyer"
                status = "skipped" if source == "system" else "pending"
            else:
                source, status = "self", "skipped"
            mid = uid()
            c.execute("""INSERT INTO messages
                (id,conversation_id,direction,source,sender_id,sender_nick,content,
                 msg_type,dedup_key,status,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                      (mid, cid, direction, source, parsed["sender_id"] or None,
                       parsed["sender_nick"] or None, parsed["text"], parsed["msg_type"],
                       dedup, status, ts))
            # 会话字段：买家昵称/商品ID 只补空，商品关联每条消息重试
            self._touch_conversation(c, cid, parsed, ts, fill_identity=True)
            yielded = 0
            if parsed["is_self"]:
                # 卖家亲自在闲鱼端说话（非本系统发送的回显）→ AI 让位：
                # 它之前的买家消息（待处理/处理中/待人工/接管）标为已处理，取消防抖定时器
                cur = c.execute(
                    "UPDATE messages SET status='resolved' WHERE conversation_id=? "
                    "AND direction='in' AND status IN ('pending','processing','hold','manual') "
                    "AND created_at<=?", (cid, ts))
                yielded = cur.rowcount or 0
            c.commit()
            if yielded:
                with self._tlock:
                    old = self._timers.pop(cid, None)
                    if old:
                        old.cancel()
            if source == "buyer":
                log(c, "conversation", cid, "message_in",
                    {"text": trunc(parsed["text"], 60), "from": parsed["sender_nick"]})
                c.commit()
                self._schedule(cid)
            return cid
        finally:
            c.close()

    def _upsert_conversation(self, c, parsed):
        row = c.execute("SELECT * FROM conversations WHERE chat_id=?",
                        (parsed["chat_id"],)).fetchone()
        if row:
            return row
        cid, t = uid(), now_iso()
        c.execute("""INSERT INTO conversations
            (id,chat_id,buyer_id,buyer_nick,item_id,mode,created_at,updated_at)
            VALUES(?,?,?,?,?,'auto',?,?)""",
                  (cid, parsed["chat_id"], parsed["sender_id"] or None,
                   parsed["sender_nick"] or None, parsed["item_id"] or None, t, t))
        return c.execute("SELECT * FROM conversations WHERE id=?", (cid,)).fetchone()

    def _touch_conversation(self, c, cid, parsed, ts, fill_identity=False):
        if fill_identity:
            c.execute("""UPDATE conversations SET
                buyer_nick=COALESCE(NULLIF(buyer_nick,''),?),
                buyer_id=COALESCE(NULLIF(buyer_id,''),?),
                item_id=COALESCE(NULLIF(item_id,''),?),
                updated_at=? WHERE id=?""",
                      (parsed["sender_nick"] or None, parsed["sender_id"] or None,
                       parsed["item_id"] or None, ts, cid))
        c.execute("""UPDATE conversations SET last_message=?,last_sender=?,last_message_at=?,
            updated_at=? WHERE id=?""",
                  (trunc(parsed["text"], 200), parsed["sender_nick"] or ("卖家" if parsed["is_self"] else "买家"),
                   ts, ts, cid))
        # item_id → 商品自动关联（卖家事后补录商品 ID 也能挂上）
        row = c.execute("SELECT item_id,product_id FROM conversations WHERE id=?", (cid,)).fetchone()
        item_id = row["item_id"] or parsed["item_id"]
        if item_id and not row["product_id"]:
            prod = c.execute("SELECT id FROM products WHERE xianyu_item_id=? LIMIT 1",
                             (str(item_id),)).fetchone()
            if prod:
                c.execute("UPDATE conversations SET product_id=? WHERE id=?", (prod["id"], cid))

    def backfill(self, summaries):
        """首连/重连回填：把 /s/vulcan 推来的会话摘要铺进会话列表。

        只补空字段（实时消息永远优先），幂等，可在每次重连后重复执行。
        没有消息正文——回填的会话可直接人工回复，买家下次发消息起有完整记录。
        """
        if not summaries:
            return
        c = db()
        try:
            new = 0
            for s in summaries:
                row = c.execute("SELECT * FROM conversations WHERE chat_id=?",
                                (s["chat_id"],)).fetchone()
                ts = ts_iso(s.get("arouse_ms") or s.get("create_ms"))
                prod = None
                if s.get("item_id"):
                    prod = c.execute("SELECT id FROM products WHERE xianyu_item_id=? LIMIT 1",
                                     (str(s["item_id"]),)).fetchone()
                if row:
                    sets, args = [], []
                    if not row["buyer_id"] and s.get("peer_id"):
                        sets.append("buyer_id=?"); args.append(s["peer_id"])
                    if not row["item_id"] and s.get("item_id"):
                        sets.append("item_id=?"); args.append(s["item_id"])
                    if not row["item_title"] and s.get("item_title"):
                        sets.append("item_title=?"); args.append(s["item_title"])
                    if prod and not row["product_id"]:
                        sets.append("product_id=?"); args.append(prod["id"])
                    if sets:
                        args.append(row["id"])
                        c.execute("UPDATE conversations SET " + ",".join(sets) +
                                  " WHERE id=?", args)
                else:
                    cid, t = uid(), now_iso()
                    c.execute("""INSERT INTO conversations
                        (id,chat_id,buyer_id,buyer_nick,item_id,item_title,product_id,
                         last_message,last_sender,last_message_at,mode,created_at,updated_at)
                        VALUES(?,?,?,?,?,?,?,NULL,NULL,?,'auto',?,?)""",
                              (cid, s["chat_id"], s.get("peer_id"), None,
                               s.get("item_id"), s.get("item_title"),
                               prod["id"] if prod else None, ts, t, t))
                    new += 1
            if new:
                log(c, "system", "conversations", "backfill",
                    {"new": new, "seen": len(summaries)})
            c.commit()
            if new:
                print(f"[引擎] 会话回填：新增 {new} 个（共收到 {len(summaries)} 条摘要）",
                      file=sys.stderr)
        finally:
            c.close()

    def _schedule(self, cid):
        c = db()
        try:
            s = get_settings(c)
        finally:
            c.close()
        try:
            delay = max(0.0, min(120.0, float(s.get("auto_debounce_sec", "6"))))
        except Exception:
            delay = 6.0
        with self._tlock:
            old = self._timers.pop(cid, None)
            if old:
                old.cancel()
            t = threading.Timer(delay if delay > 0 else 0.05, self.safe_reply, args=(cid,))
            t.daemon = True
            self._timers[cid] = t
            t.start()

    def safe_reply(self, cid):
        try:
            self.reply(cid)
        except Exception as e:
            print(f"[引擎] 自动回复失败 conv={cid}: {e!r}", file=sys.stderr)

    # ---- 决策与发送（定时器线程）----
    def reply(self, cid):
        c = db()
        try:
            conv = c.execute("SELECT * FROM conversations WHERE id=?", (cid,)).fetchone()
            if not conv:
                return
            # 原子认领：pending → processing。防抖定时器与其他调用并发时，
            # 只有一边能认领到消息，避免同一条消息被回复两次。
            cur = c.execute("UPDATE messages SET status='processing' "
                            "WHERE conversation_id=? AND direction='in' AND status='pending'",
                            (cid,))
            c.commit()
            if cur.rowcount == 0:
                return
            pending = c.execute(
                "SELECT * FROM messages WHERE conversation_id=? AND direction='in' "
                "AND status='processing' ORDER BY created_at, id", (cid,)).fetchall()
            if not pending:
                return
            s = get_settings(c)
            if conv["mode"] == "manual" or s.get("auto_reply_enabled", "1") != "1":
                for m in pending:
                    c.execute("UPDATE messages SET status='manual' WHERE id=?", (m["id"],))
                c.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now_iso(), cid))
                c.commit()
                return
            texts = [(m["msg_type"], m["content"] or "") for m in pending]
            product = None
            if conv["product_id"]:
                product = c.execute("SELECT * FROM products WHERE id=?",
                                    (conv["product_id"],)).fetchone()
            history = self._history(c, cid)
            faq = faq_match(c, texts[-1][1])
            decision = self._ask(s, product, history, faq, texts)
            self._send_reply(c, conv, pending, decision)
        except Exception:
            # 认领后失败：退回 pending，等下次防抖/人工处理，避免消息卡死
            try:
                c.execute("UPDATE messages SET status='pending' WHERE conversation_id=? "
                          "AND direction='in' AND status='processing'", (cid,))
                c.commit()
            except Exception:
                pass
            raise
        finally:
            c.close()

    @staticmethod
    def _topic_hints(texts):
        """关键词 → 给 AI 的话题提示与强制转人工标记。

        不再是硬闸门：AI 对每条消息都自然回应，关键词只影响
        「是否额外标待人工」与提示语气（图片/语音 AI 看不到 → 强制）。
        """
        joined = " ".join(t for _, t in texts if t)
        hints = []
        if any(k in joined for k in SENSITIVE):
            hints.append("退款/真伪/争议")
        if any(k in joined for k in BARGAIN):
            hints.append("议价/包邮")
        if any(t == "image" for t, _ in texts):
            hints.append("买家发图片")
        if any(t == "voice" for t, _ in texts):
            hints.append("买家发语音")
        forced = any(t in ("image", "voice") for t, _ in texts)
        return hints, forced

    @staticmethod
    def _history(c, cid):
        rows = c.execute("SELECT direction,source,content FROM messages "
                         "WHERE conversation_id=? AND msg_type!='card' "
                         "ORDER BY created_at, id DESC LIMIT ?",
                         (cid, HISTORY_LIMIT)).fetchall()
        out = []
        for r in reversed(rows):
            who = "买家" if (r["direction"] == "in" and r["source"] == "buyer") else "卖家"
            out.append(f"[{who}] {trunc(r['content'], 120)}")
        return "\n".join(out)

    def _ask(self, s, product, history, faq, texts):
        """决策永远返回 {reply(非空), needs_human, reason, source}——句句有回应。"""
        hints, forced = self._topic_hints(texts)
        provider = s.get("ai_provider", "faq")
        if provider in ("openai", "ollama"):
            prompt = self._prompt(product, history, faq, texts, s.get("ai_tone", ""), hints)
            try:
                raw = call_ai(s, provider, prompt)
                d = parse_decision(raw)
                d["source"] = "ai"
                if forced and not d["needs_human"]:
                    d["needs_human"] = True
                    d["reason"] = d["reason"] or (
                        "买家发来图片，需要人工查看" if any(t == "image" for t, _ in texts)
                        else "买家发来语音，需要人工收听")
                return d
            except Exception as e:
                print("[引擎] AI 不可用，FAQ/过渡话术兜底:", repr(e), file=sys.stderr)
        # AI 不可用：强匹配 FAQ 直接答；否则过渡话术 + 转人工
        base_reason = "AI 不可用" + (f"，涉及{'、'.join(hints)}" if hints else "")
        strong = faq_strong(faq, texts[-1][1])
        if strong:
            return {"reply": strong["answer"], "needs_human": bool(hints),
                    "reason": (base_reason + "，建议人工跟进") if hints else "",
                    "source": "faq"}
        return {"reply": DEFAULT_ACK, "needs_human": True,
                "reason": base_reason + "，建议人工跟进", "source": "ack"}

    @staticmethod
    def _prompt(product, history, faq, texts, tone, hints):
        public = "（本会话未关联商品，买家可能在问店里任意商品）"
        if product:
            lines = [f"商品名称：{product['name']}", f"分类：{product['category']}"]
            if product["description"]:
                lines.append(f"描述：{product['description']}")
            if product["public_note"]:
                lines.append(f"公开备注：{product['public_note']}")
            if product["sell_price"] is not None:
                lines.append(f"在售价格：{product['sell_price']}元")
            public = "\n".join(lines)
        faq_txt = "\n".join(f"问：{r['question']}\n答：{r['answer']}" for r in faq) or "无"
        buyer_txt = "\n".join(t for _, t in texts if t) or "[图片]"
        hint_line = ("\n话题提示（关键词命中，供拿捏分寸）：" + "、".join(hints)) if hints else ""
        return (
            "你是闲鱼卖家「日本卡片代购」本人在回买家消息——不是客服机器人，"
            "你的回复会原样出现在闲鱼聊天里，买家看到的每个字都是你打的。\n"
            f"语气：{tone or '自然，像跟朋友聊天'}。口语化，可以用「～」「哈」「哦」，"
            "1~3 句，别客套、别复读买家的话、不用 markdown。\n\n"
            f"买家最新消息：\n{buyer_txt}{hint_line}\n\n"
            "怎么回：\n"
            "1. 句句有回应：买家说的每一点都自然接话；答不上来的部分用「我确认一下/稍后回你」带过，别装懂也别冷场。\n"
            "2. 只用商品资料、FAQ、会话历史里的事实；资料里写得有的（产地/小票/价格/面额库存）就大方回答。\n"
            "3. 砍价：资料里有价格就自然回（如「已经是最实在的价啦～」）；让不让拿不准 → 软接一句 + needs_human。\n"
            "4. 退款/真伪/争议：保守自然地接（如「正品，有小票的」「没拆封都能退哈」），别把话说死 → needs_human。\n"
            "5. 买家发图片/语音你看不到内容 → 自然接一句（如「看到图啦」）→ needs_human。\n"
            "6. 打招呼/寒暄/简单确认 → 简短自然回应，needs_human=false。\n"
            "7. 不透露购买成本、利润与内部备注。\n"
            "8. 直接回应买家当前这句话：别总以「在的哈～」这类寒暄开头"
            "（除非买家就在问在不在），也别重复上一轮已经说过的内容。\n\n"
            f"关联商品资料：\n{public}\n\n"
            f"会话历史（旧→新，[买家]/[卖家]）：\n{history or '无'}\n\n"
            f"FAQ 参考：\n{faq_txt}\n\n"
            '只输出一个 JSON（不要代码块）：'
            '{"reply":"发给买家的话（必填，自然口语）","needs_human":true或false,'
            '"reason":"needs_human=true 时写原因，否则空字符串"}')

    def _send_reply(self, c, conv, pending, decision):
        """先落库（sending）再发送，保证闲鱼回显能合并进这条记录。"""
        cid = conv["id"]
        out_id = uid()
        source = decision.get("source") if decision.get("source") in ("ai", "faq", "ack") else "ai"
        myid = getattr(self.service, "myid", "") or None
        c.execute("""INSERT INTO messages
            (id,conversation_id,direction,source,sender_id,sender_nick,content,
             msg_type,dedup_key,status,created_at)
            VALUES(?,?,'out',?,?,?,?, 'text',?,'sending',?)""",
                  (out_id, cid, source, myid, "卖家",
                   decision["reply"], "out:" + out_id, now_iso()))
        c.commit()
        time.sleep(0.4)  # 连续发送之间略作间隔
        # AI 决策期间卖家可能已亲自回复 → 让位，不重复发送
        alive = c.execute("SELECT COUNT(*) FROM messages WHERE conversation_id=? "
                          "AND direction='in' AND status='processing'", (cid,)).fetchone()[0]
        if not alive:
            c.execute("DELETE FROM messages WHERE id=? AND status='sending'", (out_id,))
            log(c, "conversation", cid, "ai_yielded", {"reason": "卖家已亲自回复"})
            c.commit()
            return
        if self.service:
            ok, err = self.service.send_text(conv["chat_id"], conv["buyer_id"], decision["reply"])
        else:
            ok, err = False, "无连接服务"
        if ok:
            c.execute("UPDATE messages SET status='sent' WHERE id=?", (out_id,))
            if decision.get("needs_human"):
                reason = decision.get("reason") or "AI 判断需人工跟进"
                for m in pending:
                    c.execute("UPDATE messages SET status='hold',hold_reason=? WHERE id=?",
                              (reason, m["id"]))
            else:
                for m in pending:
                    c.execute("UPDATE messages SET status='auto_sent',hold_reason=NULL "
                              "WHERE id=?", (m["id"],))
            log(c, "conversation", cid, "auto_reply",
                {"source": source, "needs_human": bool(decision.get("needs_human")),
                 "reply": trunc(decision["reply"], 80)})
        else:
            c.execute("UPDATE messages SET status='failed' WHERE id=?", (out_id,))
            for m in pending:
                c.execute("UPDATE messages SET status='hold',hold_reason=? WHERE id=?",
                          ("发送失败：" + str(err), m["id"]))
            log(c, "conversation", cid, "send_failed", {"error": str(err)})
        c.execute("""UPDATE conversations SET last_message=?,last_sender='卖家',
            last_message_at=?,updated_at=? WHERE id=?""",
                  (trunc(decision["reply"], 200), now_iso(), now_iso(), cid))
        c.commit()


# ---------------------------------------------------------------- 闲鱼连接服务

class XianyuService:
    """后台线程：mtop 取 token → WebSocket 注册 → 收消息 → 心跳 → 断线重连。"""

    def __init__(self, engine):
        self.engine = engine
        self.ws = None
        self.myid = ""
        self._thread = None
        self._stop = threading.Event()
        self._slock = threading.Lock()
        self._st = {"connected": False, "cookie_state": "missing", "myid": "",
                    "device_id": "", "last_error": "", "connected_at": None,
                    "last_event_at": None, "last_event": ""}

    def status(self):
        with self._slock:
            return dict(self._st)

    def _set(self, **kw):
        with self._slock:
            self._st.update(kw)

    def start(self):
        with self._slock:
            if self._thread and self._thread.is_alive():
                return
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._loop, args=(self._stop,),
                                            daemon=True, name="xianyu")
            self._thread.start()

    def stop(self):
        with self._slock:
            self._stop.set()
            th, ws = self._thread, self.ws
        if ws:
            ws.close()
        if th and th.is_alive():
            th.join(timeout=8)
        self._set(connected=False)

    def restart(self):
        self.stop()
        self.start()

    # ---- 连接主循环 ----
    def _loop(self, stop_ev):
        backoff = 5
        while not stop_ev.is_set():
            c = db()
            try:
                s = get_settings(c)
            finally:
                c.close()
            cookie = xy.normalize_cookie(s.get("xy_cookie"))  # 旧库里的脏数据也在这一步被清洗
            if not cookie:
                self._set(cookie_state="missing", connected=False,
                          last_error="未配置闲鱼 Cookie")
                if stop_ev.wait(10):
                    break
                continue
            myid = ""
            try:
                myid = xy.trans_cookies(cookie).get("unb", "")
            except Exception:
                myid = ""
            if not myid:
                self._set(cookie_state="error", connected=False,
                          last_error="Cookie 缺少 unb 字段，请从浏览器重新复制")
                if stop_ev.wait(60):
                    break
                continue
            device_id = (s.get("xy_device_id") or "").strip()
            if not device_id:
                device_id = xy.generate_device_id(myid)
                c = db()
                c.execute("INSERT OR REPLACE INTO settings VALUES('xy_device_id',?)",
                          (device_id,))
                c.commit(); c.close()
            self._set(myid=myid, device_id=device_id)

            res = xy.fetch_im_token(cookie, device_id)
            if res.get("cookies") and res["cookies"] != cookie:
                cookie = res["cookies"]
                c = db()
                c.execute("INSERT OR REPLACE INTO settings VALUES('xy_cookie',?)", (cookie,))
                c.commit(); c.close()
            if res.get("session_expired"):
                self._set(cookie_state="expired", connected=False,
                          last_error="Cookie 已过期（Session 失效），请重新从浏览器复制并保存")
                if stop_ev.wait(300):
                    break
                continue
            if not res.get("ok"):
                self._set(cookie_state="error", connected=False,
                          last_error=res.get("error") or "取 Token 失败")
                if stop_ev.wait(min(backoff, 60)):
                    break
                backoff = min(backoff * 2, 60)
                continue

            ws = None
            try:
                ws = xy.WSClient(cookie=cookie)
                ws.connect()
                ws.send_text(json.dumps(xy.build_reg_frame(res["token"], device_id),
                                        ensure_ascii=False))
                time.sleep(1)
                ws.send_text(json.dumps(xy.build_ackdiff_frame(), ensure_ascii=False))
                self.ws = ws
                self._set(connected=True, cookie_state="ok", last_error="",
                          connected_at=now_iso(), failures=0)
                backoff = 5
                print(f"[闲鱼] 已连接，卖家 ID={myid}", file=sys.stderr)
                hb = threading.Thread(target=self._heartbeat, args=(stop_ev, ws),
                                      daemon=True, name="xianyu-hb")
                hb.start()
                threading.Thread(target=self._auto_sync, daemon=True,
                                 name="product-sync").start()
                self._recv_loop(stop_ev, ws)
            except Exception as e:
                print(f"[闲鱼] 连接异常: {e!r}", file=sys.stderr)
                self._set(connected=False, last_error=f"连接异常：{e}")
            finally:
                self.ws = None
                if ws:
                    ws.close()
            if stop_ev.is_set():
                break
            time.sleep(min(backoff, 60))
            backoff = min(backoff * 2, 60)

    def _heartbeat(self, stop_ev, ws):
        while not stop_ev.is_set() and self.ws is ws:
            stop_ev.wait(xy.HEARTBEAT_INTERVAL)
            try:
                ws.send_text(json.dumps(xy.build_heartbeat()))
            except Exception:
                return

    def _auto_sync(self):
        try:
            start_sync("auto")
        except Exception as e:
            print(f"[商品] 自动同步启动失败: {e!r}", file=sys.stderr)

    def _recv_loop(self, stop_ev, ws):
        while not stop_ev.is_set():
            try:
                frame = ws.recv_text()
            except (xy.WSClosed, TimeoutError, OSError, ConnectionError) as e:
                print(f"[闲鱼] 连接断开: {e!r}", file=sys.stderr)
                self._set(connected=False, last_error=f"连接断开：{e}")
                return
            if not frame or not frame.strip():
                continue
            try:
                data = json.loads(frame)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            self._set(last_event_at=now_iso())
            # 每条推送都要回 ACK，否则服务器会断开连接
            try:
                ws.send_text(json.dumps(xy.build_ack(data), ensure_ascii=False))
            except Exception:
                pass
            if xy.is_sync_package(data):
                summaries = []
                for sd in (data.get("body") or {}).get("syncPushPackage", {}).get("data") or []:
                    msg = xy.decode_sync_data(sd)
                    if msg:
                        self._deliver(msg)
                    else:
                        ss = xy.parse_session_summary(sd, self.myid)
                        if ss:
                            summaries.append(ss)
                if summaries:
                    try:
                        self.engine.backfill(summaries)
                    except Exception as e:
                        print(f"[闲鱼] 会话回填失败: {e!r}", file=sys.stderr)
            elif isinstance(data.get("1"), dict):
                self._deliver(data)

    def _deliver(self, msg):
        try:
            self.engine.on_message(msg, self.myid)
        except Exception as e:
            print(f"[闲鱼] 消息处理失败: {e!r}", file=sys.stderr)

    # ---- 发送（引擎线程与 HTTP 线程共用）----
    def send_text(self, chat_id, to_user_id, content):
        ws, st = self.ws, self.status()
        if not ws or not st.get("connected"):
            detail = st.get("last_error") or st.get("cookie_state") or ""
            return False, ("闲鱼连接未就绪" + (f"（{detail}）" if detail else ""))
        if not to_user_id:
            return False, "会话缺少买家 ID，无法发送"
        try:
            ws.send_text(json.dumps(xy.build_send_text_frame(
                chat_id, to_user_id, self.myid, content), ensure_ascii=False))
            self._set(last_event_at=now_iso(), last_event=f"已发送 → {to_user_id}")
            return True, ""
        except Exception as e:
            return False, f"发送异常：{e!r}"


# ---------------------------------------------------------------- 商品同步

def _download_image(url, timeout=20):
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": xy.UA, "Referer": "https://www.goofish.com/"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except Exception:
        return None


DETAIL_REFRESH_DAYS = 7  # 富详情（描述/多图/类目）的最长缓存天数


def sync_products(fetch_detail=None, download_image=None, fetch_list=None):
    """两阶段商品同步，幂等 upsert 进商品库。

    阶段一 fetch_item_list 翻页拉全店列表（鱼小铺主路径，个人版兜底）：
      itemId/标题/价格(区间取最低)/状态/封面图/SKU——轻量，每次同步都刷新。
    阶段二 editdetail 只给「新商品、从未富化、或富化超过 7 天」的商品：
      富文本描述（并附 SKU 库存行）/ 多图 / 平台类目。
    商品 ID 另含会话 item_id 与已登记商品 ID（覆盖买家侧商品与列表外商品）。

    upsert 规则：新建全取闲鱼数据；更新刷 名称/价格/状态（状态只在当前为
    available/sold 时跟随平台，不覆盖手动 paused/archived）；描述/图片/类目
    只在详情路径写入；用户手改的分类、内部备注、公开备注、购买信息、
    小票照片一律不动。会话按 item_id 反向关联。
    """
    fetch = fetch_detail or xy.fetch_item_detail
    flist = fetch_list or xy.fetch_item_list
    downloader = download_image or _download_image
    c = db()
    try:
        s = get_settings(c)
        cookie = xy.normalize_cookie(s.get("xy_cookie") or "")
        if not cookie:
            return {"ok": False, "total": 0, "created": 0, "updated": 0,
                    "errors": [], "message": "未配置闲鱼 Cookie", "list_error": ""}

        def persist_cookie(new_cookie):
            nonlocal cookie
            if new_cookie and new_cookie != cookie:
                cookie = new_cookie
                c.execute("INSERT OR REPLACE INTO settings VALUES('xy_cookie',?)",
                          (cookie,))
                c.commit()

        # ---- 阶段一：全店列表（翻页，最多 20 页；单页失败重试一次）----
        list_items = {}
        list_err = ""
        page = 1
        while page <= 20:
            res = flist(cookie, page_no=page, page_size=50)
            if not res.get("ok"):
                time.sleep(1.5)
                res = flist(cookie, page_no=page, page_size=50)
            persist_cookie(res.get("cookies"))
            if not res.get("ok"):
                list_err = res.get("error", "")
                break
            for it in res.get("items") or []:
                if it.get("item_id"):
                    list_items[it["item_id"]] = it
            if not res.get("has_more") or not res.get("items"):
                break
            page += 1

        # ---- 商品 ID 全集：列表 + 会话 + 已登记 ----
        item_ids = list(list_items)
        for r in c.execute("SELECT DISTINCT item_id FROM conversations "
                           "WHERE item_id IS NOT NULL AND item_id != ''"):
            if str(r["item_id"]) not in list_items:
                item_ids.append(str(r["item_id"]))
        for r in c.execute("SELECT xianyu_item_id FROM products "
                           "WHERE xianyu_item_id IS NOT NULL AND xianyu_item_id != ''"):
            v = str(r["xianyu_item_id"])
            if v not in list_items and v not in item_ids:
                item_ids.append(v)

        summ = {"ok": True, "total": len(item_ids), "created": 0, "updated": 0,
                "errors": [], "message": "", "list_error": list_err}
        now = datetime.now(JST)
        for item_id in item_ids:
            base = list_items.get(item_id)
            prod = c.execute("SELECT * FROM products WHERE xianyu_item_id=?",
                             (item_id,)).fetchone()
            if not prod:
                prod = c.execute("SELECT * FROM products WHERE sku=?",
                                 (item_id,)).fetchone()
            # ---- 阶段二：详情（增量富化）----
            det, det_ok = None, False
            # 新建、从未富化（含旧库迁移后 detail_synced_at 为空）、富化过期 → 拉详情
            need_detail = prod is None or not prod["detail_synced_at"]
            if prod is not None and prod["detail_synced_at"]:
                try:
                    age = (now - datetime.fromisoformat(prod["detail_synced_at"])).total_seconds()
                    need_detail = age > DETAIL_REFRESH_DAYS * 86400
                except Exception:
                    need_detail = True
            if need_detail:
                det = fetch(cookie, item_id)
                persist_cookie(det.get("cookies"))
                det_ok = det.get("ok")
                if not det_ok and not base:
                    summ["errors"].append({"item_id": item_id,
                                           "error": str(det.get("error", ""))[:60]})
                    time.sleep(0.3)
                    continue
            title = ((det_ok and det.get("title")) or (base and base.get("title")) or "").strip()
            if not title:
                title = prod["name"] if prod else f"闲鱼商品 {item_id}"
            price = (det_ok and det.get("price")) or (base and base.get("price_min"))
            desc, set_desc = None, False
            sku_txt = sku_summary_text((base or {}).get("skus"))
            if det_ok:
                desc = (det.get("description") or "").strip()
                if sku_txt:
                    desc = (desc + "\n\n" if desc else "") + "规格与库存：\n" + sku_txt
                desc = desc or None
                set_desc = True
            elif sku_txt and (prod is None or not prod["description"]):
                desc = "规格与库存：\n" + sku_txt   # 详情失败也不丢规格信息
                set_desc = True
            images = (det_ok and det.get("images")) or []
            if not images and base and base.get("image_url"):
                images = [base["image_url"]]
            new_status = ("available" if not base else
                          map_item_status(base.get("status_desc"), base.get("item_status")))

            pid = None
            if prod:
                pid = prod["id"]
                sets, args = ["name=?"], [title]
                if price is not None:
                    sets.append("sell_price=?"); args.append(price)
                if not prod["xianyu_item_id"]:
                    sets.append("xianyu_item_id=?"); args.append(item_id)
                if set_desc:
                    sets.append("description=?"); args.append(desc)
                if det_ok:
                    sets.append("detail_synced_at=?"); args.append(now_iso())
                    if base and prod["status"] in ("available", "sold"):
                        st = map_item_status(base.get("status_desc"),
                                             base.get("item_status"))
                        if st != prod["status"]:
                            sets.append("status=?"); args.append(st)
                sets.append("updated_at=?"); args.append(now_iso())
                args.append(pid)
                c.execute("UPDATE products SET " + ",".join(sets) + " WHERE id=?", args)
                summ["updated"] += 1
            else:
                sku_taken = c.execute("SELECT 1 FROM products WHERE sku=?",
                                      (item_id,)).fetchone()
                sku = f"XY-{item_id}" if sku_taken else item_id
                pid, t = uid(), now_iso()
                c.execute("""INSERT INTO products
                    (id,sku,name,category,description,purchase_price,purchase_date,
                     purchase_location,status,internal_note,public_note,
                     xianyu_item_id,sell_price,detail_synced_at,created_at,updated_at)
                    VALUES(?,?,?,?,?,NULL,NULL,NULL,?,?,?,?,?,?,?,?)""",
                          (pid, sku, title,
                           map_category(det.get("cat_name") if det_ok else ""),
                           desc, new_status, None, None, item_id, price,
                           now_iso() if det_ok else None, t, t))
                summ["created"] += 1
                log(c, "product", pid, "sync_create",
                    {"item_id": item_id, "title": trunc(title, 40)})
            # 商品图：仅在还没有任何图片时补拉（最多 4 张，JPG/PNG/WEBP；HEIC 跳过）
            if not c.execute("SELECT 1 FROM product_images WHERE product_id=? LIMIT 1",
                             (pid,)).fetchone():
                for url in (images or [])[:4]:
                    data = downloader(url)
                    if not data or len(data) > MAX_IMAGE:
                        continue
                    ext, mime = detect_image(data)
                    if not ext:
                        continue
                    ddir = PRODUCTS_DIR / pid
                    ddir.mkdir(parents=True, exist_ok=True)
                    iid = uid()
                    (ddir / f"{iid}.{ext}").write_bytes(data)
                    order = c.execute("SELECT COALESCE(MAX(display_order),-1) "
                                      "FROM product_images WHERE product_id=?",
                                      (pid,)).fetchone()[0] + 1
                    fname = Path(str(url).split("?")[0]).name or f"{iid}.{ext}"
                    c.execute("INSERT INTO product_images VALUES(?,?,?,?,?,?,?,?,?)",
                              (iid, pid, fname, str(ddir / f"{iid}.{ext}"), "other",
                               order, len(data), mime, now_iso()))
            # 会话反向关联
            c.execute("UPDATE conversations SET product_id=?,updated_at=? "
                      "WHERE item_id=? AND product_id IS NULL", (pid, now_iso(), item_id))
            c.commit()
            if need_detail:   # 纯列表刷新不用歇，拉了详情才防风控限速
                time.sleep(0.3)
        log(c, "system", "products", "sync",
            {"total": summ["total"], "created": summ["created"],
             "updated": summ["updated"], "errors": len(summ["errors"])})
        c.commit()
        summ["message"] = (f"同步 {summ['total']} 个商品：新增 {summ['created']}、"
                           f"更新 {summ['updated']}")
        if summ["errors"]:
            summ["message"] += f"、跳过 {len(summ['errors'])}（详见日志）"
        if list_err:
            if not list_items:
                summ["message"] += f"；商品列表接口失败（{list_err[:40]}），仅用会话/已登记商品 ID"
            else:
                summ["message"] += f"；列表第 {page} 页异常（{list_err[:40]}），本次可能不全，可再同步一次"
        return summ
    finally:
        c.close()


SYNC = {"running": False, "started_at": None, "summary": None}
_SYNC_LOCK = threading.Lock()


def start_sync(reason="manual"):
    """后台线程跑一次同步；已在跑时直接返回 False（防重入）。"""
    with _SYNC_LOCK:
        if SYNC["running"]:
            return False
        SYNC["running"] = True
        SYNC["started_at"] = now_iso()
        SYNC["summary"] = None

    def run():
        try:
            summ = sync_products()
        except Exception as e:
            summ = {"ok": False, "total": 0, "created": 0, "updated": 0,
                    "errors": [], "message": f"同步异常：{e!r}"}
        with _SYNC_LOCK:
            SYNC["running"] = False
            SYNC["summary"] = summ
        print(f"[商品] 同步完成（{reason}）：{summ.get('message', '')}", file=sys.stderr)

    threading.Thread(target=run, daemon=True, name="product-sync").start()
    return True


ENGINE = ReplyEngine()
SERVICE = XianyuService(ENGINE)
ENGINE.service = SERVICE


# ---------------------------------------------------------------- HTTP 接口

class ApiError(Exception):
    def __init__(self, status, message, code="ERROR", extra=None):
        self.status, self.message, self.code, self.extra = status, message, code, extra or {}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    # ---------- plumbing ----------
    def send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def ok(self, data=None, message="操作成功", status=200):
        self.send_json(status, {"success": True, "message": message, "data": data})

    def send_file(self, path, filename, mime):
        data = Path(path).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition",
                         f"attachment; filename*=UTF-8''{quote(filename)}")
        self.end_headers(); self.wfile.write(data)

    def read_body(self):
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def read_json(self):
        raw = self.read_body()
        if not raw: return {}
        try: return json.loads(raw)
        except Exception: raise ApiError(400, "请求 JSON 格式不正确", "BAD_JSON")

    def do_GET(self): self.route("GET")
    def do_POST(self): self.route("POST")
    def do_PUT(self): self.route("PUT")
    def do_DELETE(self): self.route("DELETE")

    def route(self, method):
        if ACCESS_PASSWORD and not basic_auth_ok(self.headers, ACCESS_PASSWORD):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="Japan Card"')  # 头必须 latin-1，realm 用 ASCII
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        parsed = urlparse(self.path)
        path, qs = parsed.path, {k: v[0] for k, v in parse_qs(parsed.query).items()}
        try:
            if not path.startswith("/api/"):
                return self.serve_static(path)
            c = db()
            try:
                self.api(method, path, qs, c)
            finally:
                c.close()
        except ApiError as e:
            self.send_json(e.status, {"success": False, "message": e.message,
                                      "error_code": e.code, "data": e.extra})
        except BrokenPipeError:
            pass
        except Exception as e:  # 不把堆栈/绝对路径泄给前端
            print("ERROR", method, path, repr(e), file=sys.stderr)
            self.send_json(500, {"success": False, "message": "服务器内部错误，请查看终端日志",
                                 "error_code": "INTERNAL"})

    def serve_static(self, path):
        name = "index.html" if path in ("/", "") else path.lstrip("/")
        f = (BASE / "static" / name).resolve()
        if BASE / "static" not in f.parents or not f.is_file():
            return self.send_json(404, {"success": False, "message": "页面不存在"})
        mime = {".html": "text/html; charset=utf-8", ".js": "text/javascript",
                ".css": "text/css"}.get(f.suffix, "application/octet-stream")
        data = f.read_bytes()
        self.send_response(200); self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data))); self.end_headers()
        self.wfile.write(data)

    # ---------- API 路由 ----------
    def api(self, method, path, qs, c):
        seg = [s for s in path.split("/") if s][1:]  # drop 'api'

        if seg == ["dashboard"] and method == "GET":
            today = datetime.now(JST).date().isoformat()
            q = lambda sql, *a: c.execute(sql, a).fetchone()[0]
            attention_sql = ("SELECT COUNT(*) FROM messages m WHERE m.conversation_id=cv.id "
                             "AND m.status IN ('hold','manual','pending')")
            recent = c.execute(
                f"SELECT cv.*, p.name AS product_name, p.sku AS product_sku, "
                f"({attention_sql}) AS attention FROM conversations cv "
                f"LEFT JOIN products p ON p.id=cv.product_id "
                f"ORDER BY cv.last_message_at DESC LIMIT 8").fetchall()
            return self.ok({
                "xianyu": SERVICE.status() if SERVICE else {},
                "today_in": q("SELECT COUNT(*) FROM messages WHERE direction='in' "
                              "AND source='buyer' AND substr(created_at,1,10)=?", today),
                "today_auto": q("SELECT COUNT(*) FROM messages WHERE direction='out' "
                                "AND source IN ('ai','faq','ack') AND substr(created_at,1,10)=?", today),
                "attention": q("SELECT COUNT(*) FROM messages WHERE status "
                               "IN ('hold','manual','pending')"),
                "conversations": q("SELECT COUNT(*) FROM conversations"),
                "products": q("SELECT COUNT(*) FROM products WHERE status!='archived'"),
                "recent_conversations": [row_dict(r) for r in recent]})

        if seg == ["logs"] and method == "GET":
            rows = c.execute("SELECT * FROM operation_logs "
                             "ORDER BY created_at DESC LIMIT 200").fetchall()
            return self.ok([row_dict(r) for r in rows])

        # ----- products -----
        if seg == ["products"] and method == "GET":
            sql, args = "SELECT * FROM products WHERE 1=1", []
            if qs.get("q"):
                sql += " AND (name LIKE ? OR sku LIKE ?)"
                args += [f"%{qs['q']}%"] * 2
            if qs.get("category"): sql += " AND category=?"; args.append(qs["category"])
            if qs.get("status"): sql += " AND status=?"; args.append(qs["status"])
            rows = c.execute(sql + " ORDER BY created_at DESC", args).fetchall()
            return self.ok([product_with_images(c, r) for r in rows])

        if seg == ["products"] and method == "POST":
            b = self.read_json(); self.validate_product(b)
            if c.execute("SELECT 1 FROM products WHERE sku=?", (b["sku"].strip(),)).fetchone():
                raise ApiError(409, "商品编号/SKU 已存在，不能重复", "SKU_DUPLICATE")
            item = (b.get("xianyu_item_id") or "").strip() or None
            if item and c.execute("SELECT 1 FROM products WHERE xianyu_item_id=?", (item,)).fetchone():
                raise ApiError(409, "该闲鱼商品 ID 已关联其他商品", "ITEM_DUPLICATE")
            pid, t = uid(), now_iso()
            c.execute("""INSERT INTO products
                (id,sku,name,category,description,purchase_price,purchase_date,
                 purchase_location,status,internal_note,public_note,
                 xianyu_item_id,sell_price,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (pid, b["sku"].strip(), b["name"].strip(), b["category"],
                       b.get("description"), b.get("purchase_price"), b.get("purchase_date"),
                       b.get("purchase_location"), b.get("status", "available"),
                       b.get("internal_note"), b.get("public_note"),
                       item, b.get("sell_price"), t, t))
            log(c, "product", pid, "create", {"sku": b["sku"]}); c.commit()
            return self.ok(product_with_images(c, self.get_product(c, pid)), "商品已创建", 201)

        if seg == ["products", "sync"] and method == "POST":
            started = start_sync("manual")
            return self.ok({"started": started},
                           "同步已开始（后台运行）" if started else "同步已在进行中，请稍候")
        if seg == ["products", "sync", "status"] and method == "GET":
            with _SYNC_LOCK:
                snap = dict(SYNC)
                if isinstance(snap.get("summary"), dict):
                    snap["summary"] = dict(snap["summary"])
            return self.ok(snap)

        if len(seg) >= 2 and seg[0] == "products":
            pid = seg[1]
            if len(seg) == 2 and method == "GET":
                return self.ok(product_with_images(c, self.get_product(c, pid)))
            if len(seg) == 2 and method == "PUT":
                p = self.get_product(c, pid); b = self.read_json()
                merged = {**row_dict(p), **b}; self.validate_product(merged)
                dup = c.execute("SELECT 1 FROM products WHERE sku=? AND id!=?",
                                (merged["sku"].strip(), pid)).fetchone()
                if dup: raise ApiError(409, "商品编号/SKU 已存在，不能重复", "SKU_DUPLICATE")
                item = (merged.get("xianyu_item_id") or "").strip() or None
                if item:
                    dup2 = c.execute("SELECT 1 FROM products WHERE xianyu_item_id=? AND id!=?",
                                     (item, pid)).fetchone()
                    if dup2: raise ApiError(409, "该闲鱼商品 ID 已关联其他商品", "ITEM_DUPLICATE")
                c.execute("""UPDATE products SET sku=?,name=?,category=?,description=?,
                    purchase_price=?,purchase_date=?,purchase_location=?,status=?,
                    internal_note=?,public_note=?,xianyu_item_id=?,sell_price=?,updated_at=?
                    WHERE id=?""",
                          (merged["sku"].strip(), merged["name"].strip(), merged["category"],
                           merged.get("description"), merged.get("purchase_price"),
                           merged.get("purchase_date"), merged.get("purchase_location"),
                           merged.get("status", "available"), merged.get("internal_note"),
                           merged.get("public_note"), item, merged.get("sell_price"),
                           now_iso(), pid))
                log(c, "product", pid, "update", {"fields": list(b.keys())}); c.commit()
                return self.ok(product_with_images(c, self.get_product(c, pid)), "商品已保存")
            if len(seg) == 2 and method == "DELETE":
                self.get_product(c, pid)
                if c.execute("SELECT 1 FROM conversations WHERE product_id=?", (pid,)).fetchone():
                    raise ApiError(409, "该商品已关联客服会话，不能删除，请改为归档（历史会话需保留）",
                                   "PRODUCT_HAS_CONVERSATIONS")
                for img in c.execute("SELECT storage_path FROM product_images WHERE product_id=?", (pid,)):
                    Path(img[0]).unlink(missing_ok=True)
                c.execute("DELETE FROM product_images WHERE product_id=?", (pid,))
                c.execute("DELETE FROM products WHERE id=?", (pid,))
                log(c, "product", pid, "delete"); c.commit()
                return self.ok(None, "商品已删除")
            if len(seg) == 3 and seg[2] == "images" and method == "GET":
                return self.ok(product_with_images(c, self.get_product(c, pid))["images"])
            if len(seg) == 3 and seg[2] == "images" and method == "POST":
                self.get_product(c, pid)
                fields, files = parse_multipart(self.read_body(), self.headers.get("Content-Type"))
                itype = fields.get("image_type", "detail")
                if itype not in IMAGE_TYPES:
                    raise ApiError(400, "图片类型不正确", "BAD_IMAGE_TYPE")
                if not files: raise ApiError(400, "没有收到图片文件", "NO_FILE")
                saved = []
                order = c.execute("SELECT COALESCE(MAX(display_order),-1) FROM product_images "
                                  "WHERE product_id=?", (pid,)).fetchone()[0]
                for _field, fname, data in files:
                    if len(data) > MAX_IMAGE:
                        raise ApiError(400, f"图片 {fname} 超过 {MAX_IMAGE//1024//1024}MB 上限", "IMAGE_TOO_LARGE")
                    ext, mime = detect_image(data)
                    if not ext:
                        raise ApiError(400, f"文件 {fname} 不是有效的 JPG/PNG/WEBP 图片", "BAD_IMAGE")
                    iid = uid(); order += 1
                    dest_dir = PRODUCTS_DIR / pid; dest_dir.mkdir(parents=True, exist_ok=True)
                    dest = dest_dir / f"{iid}.{ext}"; dest.write_bytes(data)
                    c.execute("INSERT INTO product_images VALUES(?,?,?,?,?,?,?,?,?)",
                              (iid, pid, Path(fname).name, str(dest), itype, order,
                               len(data), mime, now_iso()))
                    saved.append(iid)
                log(c, "product", pid, "upload_images", {"type": itype, "count": len(saved)})
                c.commit()
                return self.ok(product_with_images(c, self.get_product(c, pid)),
                               f"已上传 {len(saved)} 张图片", 201)

        # ----- images -----
        if len(seg) == 3 and seg[0] == "images" and seg[2] == "file" and method == "GET":
            img = c.execute("SELECT * FROM product_images WHERE id=?", (seg[1],)).fetchone()
            if not img or not Path(img["storage_path"]).is_file():
                raise ApiError(404, "图片不存在或文件已丢失", "IMAGE_NOT_FOUND")
            data = Path(img["storage_path"]).read_bytes()
            self.send_response(200); self.send_header("Content-Type", img["mime_type"])
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=3600"); self.end_headers()
            return self.wfile.write(data)

        if len(seg) == 2 and seg[0] == "images" and method == "DELETE":
            img = c.execute("SELECT * FROM product_images WHERE id=?", (seg[1],)).fetchone()
            if not img: raise ApiError(404, "图片不存在")
            Path(img["storage_path"]).unlink(missing_ok=True)
            c.execute("DELETE FROM product_images WHERE id=?", (seg[1],))
            log(c, "product", img["product_id"], "delete_image", {"image": seg[1]}); c.commit()
            return self.ok(None, "图片已删除")

        if len(seg) == 3 and seg[0] == "images" and seg[2] == "move" and method == "POST":
            img = c.execute("SELECT * FROM product_images WHERE id=?", (seg[1],)).fetchone()
            if not img: raise ApiError(404, "图片不存在")
            direction = self.read_json().get("direction", "up")
            sibs = c.execute("SELECT * FROM product_images WHERE product_id=? "
                             "ORDER BY display_order,created_at", (img["product_id"],)).fetchall()
            idx = [s["id"] for s in sibs].index(seg[1])
            j = idx - 1 if direction == "up" else idx + 1
            if 0 <= j < len(sibs):
                sibs[idx], sibs[j] = sibs[j], sibs[idx]
                for n, s in enumerate(sibs):
                    c.execute("UPDATE product_images SET display_order=? WHERE id=?", (n, s["id"]))
                c.commit()
            return self.ok(product_with_images(c, self.get_product(c, img["product_id"])))

        # ----- conversations -----
        if seg == ["conversations"] and method == "GET":
            attention = ("(SELECT COUNT(*) FROM messages m WHERE m.conversation_id=cv.id "
                         "AND m.status IN ('hold','manual','pending'))")
            sql = (f"SELECT cv.*, p.name AS product_name, p.sku AS product_sku, "
                   f"{attention} AS attention, "
                   f"(SELECT COUNT(*) FROM messages m WHERE m.conversation_id=cv.id) AS message_count "
                   f"FROM conversations cv LEFT JOIN products p ON p.id=cv.product_id WHERE 1=1")
            args = []
            if qs.get("q"):
                sql += " AND (cv.buyer_nick LIKE ? OR cv.last_message LIKE ? OR p.name LIKE ?)"
                args += [f"%{qs['q']}%"] * 3
            if qs.get("attention") in ("1", "true"):
                sql += f" AND {attention} > 0"
            sql += " ORDER BY cv.last_message_at DESC LIMIT 300"
            return self.ok([row_dict(r) for r in c.execute(sql, args).fetchall()])

        if len(seg) == 2 and seg[0] == "conversations":
            cid = seg[1]
            if method == "GET":
                return self.ok(self.conversation_detail(c, cid))
            if method == "PUT":
                self.get_conversation(c, cid); b = self.read_json()
                changed = False
                if "mode" in b:
                    if b["mode"] not in CONV_MODES:
                        raise ApiError(400, "会话模式不正确（auto/manual）", "BAD_MODE")
                    c.execute("UPDATE conversations SET mode=?,updated_at=? WHERE id=?",
                              (b["mode"], now_iso(), cid))
                    log(c, "conversation", cid, "mode_change", {"mode": b["mode"]})
                    changed = True
                if "product_id" in b:
                    pid = b["product_id"] or None
                    if pid:
                        if not c.execute("SELECT 1 FROM products WHERE id=?", (pid,)).fetchone():
                            raise ApiError(404, "商品不存在", "PRODUCT_NOT_FOUND")
                    else:
                        # 解除关联时按 item_id 重挂可能又挂回来，这里允许显式置空
                        pass
                    c.execute("UPDATE conversations SET product_id=?,updated_at=? WHERE id=?",
                              (pid, now_iso(), cid))
                    log(c, "conversation", cid, "link_product", {"product_id": pid})
                    changed = True
                if b.get("clear_attention"):
                    c.execute("UPDATE messages SET status='resolved' WHERE conversation_id=? "
                              "AND direction='in' AND status IN ('pending','hold','manual')",
                              (cid,))
                    log(c, "conversation", cid, "clear_attention")
                    changed = True
                if not changed:
                    raise ApiError(400, "没有要修改的字段", "EMPTY_UPDATE")
                c.commit()
                return self.ok(self.conversation_detail(c, cid), "会话已更新")

        if len(seg) == 3 and seg[0] == "conversations" and seg[2] == "messages" and method == "POST":
            conv = self.get_conversation(c, seg[1]); b = self.read_json()
            content = str(b.get("content", "")).strip()
            if not content:
                raise ApiError(400, "回复内容不能为空")
            if not conv["buyer_id"]:
                raise ApiError(400, "会话缺少买家 ID，无法发送", "NO_BUYER")
            ok, err = SERVICE.send_text(conv["chat_id"], conv["buyer_id"], content) if SERVICE \
                else (False, "无连接服务")
            if not ok:
                raise ApiError(503, err or "闲鱼连接未就绪", "XY_NOT_READY")
            out_id, t = uid(), now_iso()
            myid = (SERVICE.myid if SERVICE and SERVICE.myid else None)
            c.execute("""INSERT INTO messages
                (id,conversation_id,direction,source,sender_id,sender_nick,content,
                 msg_type,dedup_key,status,created_at)
                VALUES(?,?,'out','human',?, '卖家',?,'text',?,'sent',?)""",
                      (out_id, conv["id"], myid, content,
                       "out:" + out_id, t))
            c.execute("UPDATE messages SET status='resolved' WHERE conversation_id=? "
                      "AND direction='in' AND status IN ('pending','hold','manual')",
                      (conv["id"],))
            c.execute("""UPDATE conversations SET last_message=?,last_sender='卖家',
                last_message_at=?,updated_at=? WHERE id=?""",
                      (trunc(content, 200), t, t, conv["id"]))
            log(c, "conversation", conv["id"], "human_reply", {"text": trunc(content, 60)})
            c.commit()
            return self.ok(self.conversation_detail(c, conv["id"]), "回复已发送")

        # ----- FAQ -----
        if seg == ["faq"] and method == "GET":
            rows = c.execute("SELECT * FROM faq ORDER BY created_at").fetchall()
            return self.ok([row_dict(r) for r in rows])
        if seg == ["faq"] and method == "POST":
            b = self.read_json()
            if not b.get("question") or not b.get("answer"):
                raise ApiError(400, "问题和回答不能为空")
            fid, t = uid(), now_iso()
            c.execute("INSERT INTO faq VALUES(?,?,?,?,?,?,?)",
                      (fid, b["question"], b["answer"], b.get("category"),
                       1 if b.get("enabled", True) else 0, t, t)); c.commit()
            return self.ok(row_dict(c.execute("SELECT * FROM faq WHERE id=?", (fid,)).fetchone()),
                           "FAQ 已添加", 201)
        if len(seg) == 2 and seg[0] == "faq" and method in ("PUT", "DELETE"):
            row = c.execute("SELECT * FROM faq WHERE id=?", (seg[1],)).fetchone()
            if not row: raise ApiError(404, "FAQ 不存在")
            if method == "DELETE":
                c.execute("DELETE FROM faq WHERE id=?", (seg[1],)); c.commit()
                return self.ok(None, "FAQ 已删除")
            b = self.read_json(); m = {**row_dict(row), **b}
            c.execute("UPDATE faq SET question=?,answer=?,category=?,enabled=?,updated_at=? WHERE id=?",
                      (m["question"], m["answer"], m.get("category"),
                       1 if m.get("enabled", 1) else 0, now_iso(), seg[1])); c.commit()
            return self.ok(row_dict(c.execute("SELECT * FROM faq WHERE id=?", (seg[1],)).fetchone()),
                           "FAQ 已保存")

        # ----- settings -----
        if seg == ["settings"] and method == "GET":
            s = get_settings(c)
            s["ai_api_key_set"] = bool(s.pop("ai_api_key", ""))
            s["xy_cookie_set"] = bool((s.pop("xy_cookie", "") or "").strip())
            return self.ok(s)
        if seg == ["settings"] and method == "PUT":
            b = self.read_json()
            cookie_changed = False
            for k in ("ai_provider", "ai_base_url", "ai_model", "ai_tone",
                      "auto_debounce_sec"):
                if k in b:
                    c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, str(b[k])))
            if "auto_reply_enabled" in b:
                v = b["auto_reply_enabled"]
                val = "1" if (v is True or str(v).strip().lower() in ("1", "true", "on")) else "0"
                c.execute("INSERT OR REPLACE INTO settings VALUES('auto_reply_enabled',?)", (val,))
            if b.get("ai_api_key"):  # 空 = 保持不变；永不回显
                c.execute("INSERT OR REPLACE INTO settings VALUES('ai_api_key',?)", (b["ai_api_key"],))
            if (b.get("xy_cookie") or "").strip():  # 空 = 保持不变
                nv = xy.normalize_cookie(b["xy_cookie"])
                if not nv:
                    raise ApiError(400, "Cookie 解析不出任何 k=v 段，请重新复制", "BAD_COOKIE")
                c.execute("INSERT OR REPLACE INTO settings VALUES('xy_cookie',?)", (nv,))
                cookie_changed = True
            c.commit()
            if cookie_changed and SERVICE:
                SERVICE.restart()  # 用新 Cookie 重连
            return self.ok(None, "设置已保存")

        # ----- xianyu -----
        if seg == ["xianyu", "status"] and method == "GET":
            st = SERVICE.status() if SERVICE else {"connected": False, "cookie_state": "missing"}
            s = get_settings(c)
            st = {**st,
                  "cookie_set": bool((s.get("xy_cookie") or "").strip()),
                  "auto_reply_enabled": s.get("auto_reply_enabled", "1") == "1",
                  "auto_debounce_sec": s.get("auto_debounce_sec", "6")}
            return self.ok(st)
        if seg == ["xianyu", "test-cookie"] and method == "POST":
            b = self.read_json(); s = get_settings(c)
            # 文本框非空 → 测它（哪怕清洗后为空也如实报错）；为空 → 测已保存的
            raw_cookie = str(b.get("cookie") or "")
            cookie = xy.normalize_cookie(raw_cookie) if raw_cookie.strip() \
                else xy.normalize_cookie(s.get("xy_cookie") or "")
            if not cookie and not raw_cookie.strip():
                raise ApiError(400, "请先粘贴闲鱼 Cookie", "NO_COOKIE")
            if not cookie:
                return self.ok({"ok": False, "myid": "",
                                "error": "Cookie 解析不出任何 k=v 段",
                                "session_expired": False})
            myid = ""
            try:
                myid = xy.trans_cookies(cookie).get("unb", "")
            except Exception:
                myid = ""
            device_id = (s.get("xy_device_id") or "").strip() or \
                xy.generate_device_id(myid or "0")
            res = xy.fetch_im_token(cookie, device_id)
            return self.ok({"ok": res["ok"], "myid": myid,
                            "error": res["error"], "session_expired": res["session_expired"]})
        if seg == ["xianyu", "reconnect"] and method == "POST":
            if SERVICE:
                SERVICE.restart()
            return self.ok(None, "正在重连闲鱼")

        # ----- backup / restore -----
        if seg == ["system", "backup"] and method in ("GET", "POST"):
            path = self.make_backup(c, BACKUPS_DIR / f"backup_{datetime.now(JST):%Y%m%d_%H%M%S}.zip")
            return self.send_file(path, path.name, "application/zip")
        if seg == ["system", "restore"] and method == "POST":
            return self.restore(c)

        raise ApiError(404, "接口不存在", "NOT_FOUND")

    # ---------- helpers ----------
    def validate_product(self, b):
        if not str(b.get("name", "")).strip(): raise ApiError(400, "请填写商品名称")
        if not str(b.get("sku", "")).strip(): raise ApiError(400, "请填写商品编号/SKU")
        if b.get("category") not in CATEGORIES: raise ApiError(400, "请选择商品分类")
        if b.get("status", "available") not in PRODUCT_STATUS: raise ApiError(400, "商品状态不正确")
        for key in ("purchase_price", "sell_price"):
            v = b.get(key)
            if v in (None, ""):
                b[key] = None
            else:
                try: b[key] = float(v)
                except Exception: raise ApiError(400, f"{key} 必须是数字")

    def get_product(self, c, pid):
        p = c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        if not p: raise ApiError(404, "商品不存在", "PRODUCT_NOT_FOUND")
        return p

    def get_conversation(self, c, cid):
        conv = c.execute("SELECT * FROM conversations WHERE id=?", (cid,)).fetchone()
        if not conv: raise ApiError(404, "会话不存在", "CONVERSATION_NOT_FOUND")
        return conv

    def conversation_detail(self, c, cid):
        conv = self.get_conversation(c, cid)
        d = row_dict(conv)
        p = c.execute("SELECT * FROM products WHERE id=?",
                      (conv["product_id"],)).fetchone() if conv["product_id"] else None
        d["product"] = product_with_images(c, p) if p else None
        d["messages"] = [row_dict(m) for m in c.execute(
            "SELECT * FROM messages WHERE conversation_id=? ORDER BY created_at, id", (cid,))]
        d["attention"] = c.execute(
            "SELECT COUNT(*) FROM messages WHERE conversation_id=? AND status IN "
            "('hold','manual','pending')", (cid,)).fetchone()[0]
        return d

    def make_backup(self, c, dest):
        BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
        tmp_db = BACKUPS_DIR / f".tmp_{uid()}.db"
        dest_conn = sqlite3.connect(tmp_db)
        c.backup(dest_conn); dest_conn.close()
        s = get_settings(c); s.pop("ai_api_key", None); s.pop("xy_cookie", None)
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(tmp_db, "database/app.db")
            z.writestr("settings.json", json.dumps(s, ensure_ascii=False, indent=2))
            if PRODUCTS_DIR.exists():
                for f in PRODUCTS_DIR.rglob("*"):
                    if f.is_file():
                        z.write(f, "products/" + str(f.relative_to(PRODUCTS_DIR)))
        tmp_db.unlink(missing_ok=True)
        return dest

    def restore(self, c):
        _fields, files = parse_multipart(self.read_body(), self.headers.get("Content-Type"))
        if not files: raise ApiError(400, "请选择备份 ZIP 文件")
        data = files[0][2]
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
            names = z.namelist()
        except Exception:
            raise ApiError(400, "备份文件不是有效的 ZIP", "BAD_BACKUP")
        if "database/app.db" not in names:
            raise ApiError(400, "备份结构不正确：缺少 database/app.db", "BAD_BACKUP")
        for n in names:  # path-traversal guard
            if n.startswith("/") or ".." in Path(n).parts:
                raise ApiError(400, "备份文件包含不安全路径，已拒绝恢复", "BAD_BACKUP")
        tmp = BACKUPS_DIR / f".restore_{uid()}.db"
        tmp.write_bytes(z.read("database/app.db"))
        check = sqlite3.connect(tmp)
        ok = check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        tables = {r[0] for r in check.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        check.close()
        if not ok or not {"products", "product_images", "conversations"} <= tables:
            tmp.unlink(missing_ok=True)
            raise ApiError(400, "备份数据库完整性校验失败，已取消恢复", "BAD_BACKUP")
        self.make_backup(c, BACKUPS_DIR / f"pre_restore_{datetime.now(JST):%Y%m%d_%H%M%S}.zip")
        c.close()
        import shutil
        shutil.copyfile(tmp, DB_PATH); tmp.unlink(missing_ok=True)
        if PRODUCTS_DIR.exists(): shutil.rmtree(PRODUCTS_DIR)
        PRODUCTS_DIR.mkdir(parents=True, exist_ok=True)
        for n in names:
            if n.startswith("products/") and not n.endswith("/"):
                target = PRODUCTS_DIR / n[len("products/"):]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(z.read(n))
        c2 = db()
        for r in c2.execute("SELECT id,product_id,storage_path FROM product_images").fetchall():
            c2.execute("UPDATE product_images SET storage_path=? WHERE id=?",
                       (str(PRODUCTS_DIR / r["product_id"] / Path(r["storage_path"]).name), r["id"]))
        log(c2, "system", "restore", "restore_backup"); c2.commit(); c2.close()
        return self.ok(None, "恢复完成（恢复前的数据已自动备份到 data/backups）")


def main():
    init_db()
    port = int(os.environ.get("JCD_PORT", "8765"))
    host = os.environ.get("JCD_HOST", "0.0.0.0").strip() or "0.0.0.0"
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"Japan Card · 闲鱼 AI 客服 已启动：http://127.0.0.1:{port}  （Ctrl+C 停止）", flush=True)
    if host in ("0.0.0.0", "::"):
        print(f"局域网访问：http://{lan_ip()}:{port}"
              + ("（密码保护）" if ACCESS_PASSWORD else "（无密码，同网段 anyone 可开）"), flush=True)
    print(f"数据目录：{DATA}", flush=True)
    SERVICE.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
        SERVICE.stop()


if __name__ == "__main__":
    main()