#!/usr/bin/env python3
"""Japan Card Photo Delivery — MVP V0.1 (zero-dependency, local only).

Run:  python3 app.py            -> http://127.0.0.1:8765
Env:  JCD_PORT, JCD_DATA_DIR, JCD_MAX_IMAGE_MB
Only the seller's own product/order/photo data is managed here.
No Xianyu login, scraping, automation or auto-sending of any kind.
"""
import io, json, os, re, sqlite3, sys, urllib.request, uuid, zipfile
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote

BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("JCD_DATA_DIR", BASE / "data"))
DB_PATH = DATA / "database" / "app.db"
PRODUCTS_DIR = DATA / "products"
DELIVERIES_DIR = DATA / "deliveries"
BACKUPS_DIR = DATA / "backups"
MAX_IMAGE = int(os.environ.get("JCD_MAX_IMAGE_MB", "15")) * 1024 * 1024
JST = timezone(timedelta(hours=9))
IMAGE_TYPES = {"front", "back", "detail", "other", "receipt"}
CATEGORIES = {"宝可梦", "游戏王", "明星卡", "球星卡", "其他"}
PRODUCT_STATUS = {"available", "sold", "paused", "archived"}
ORDER_STATUS = {"pending", "ready", "generated", "sent", "completed",
                "cancelled", "refunding", "refunded", "exception"}
# allowed manual transitions (mark-sent / mark-completed handled separately too)
TRANSITIONS = {
    "pending": {"ready", "cancelled", "exception", "refunding"},
    "ready": {"pending", "cancelled", "exception", "refunding"},
    "generated": {"ready", "cancelled", "exception", "refunding"},
    "sent": {"exception", "refunding"},
    "completed": {"exception", "refunding"},
    "cancelled": {"pending"},
    "refunding": {"refunded", "exception", "ready"},
    "refunded": set(),
    "exception": {"pending", "ready", "cancelled", "refunding"},
}
DEFAULT_TEMPLATE = ("您好，您购买的卡片资料已经整理完成。\n\n附件包含：\n"
                    "1. 卡片正面照片\n2. 卡片背面照片\n3. 卡片细节照片\n"
                    "4. 日本购买小票照片\n\n请查收。")
DEFAULT_FAQ = [
    ("这是日本购买的吗？", "您好，是的，这张卡是在日本购买的。", "购买"),
    ("有购买小票吗？", "您好，可以提供对应的日本购买小票照片，下单后会和卡片照片一起发给您。", "小票"),
    ("有其他照片吗？", "您好，可以提供商品正面、背面及细节照片，您想确认哪个位置也可以告诉我。", "照片"),
    ("商品什么时候交付？", "您好，我确认好照片后会尽快发给您，具体以实际处理进度为准。", "交付"),
    ("可以确认商品细节吗？", "您好，可以的，请告诉我您想确认的具体位置，我拍给您看。", "照片"),
]
SENSITIVE = ["退款", "退货", "赔偿", "真伪", "假货", "争议", "投诉", "举报"]


def now_iso():
    return datetime.now(JST).isoformat(timespec="seconds")


def uid():
    return uuid.uuid4().hex[:16]


def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    for d in (PRODUCTS_DIR, DELIVERIES_DIR, BACKUPS_DIR):
        d.mkdir(parents=True, exist_ok=True)
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS products(
      id TEXT PRIMARY KEY, sku TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
      category TEXT NOT NULL, description TEXT, purchase_price REAL,
      purchase_date TEXT, purchase_location TEXT,
      status TEXT NOT NULL DEFAULT 'available', internal_note TEXT,
      public_note TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS product_images(
      id TEXT PRIMARY KEY, product_id TEXT NOT NULL REFERENCES products(id),
      file_name TEXT NOT NULL, storage_path TEXT NOT NULL, image_type TEXT NOT NULL,
      display_order INTEGER DEFAULT 0, file_size INTEGER, mime_type TEXT,
      created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS orders(
      id TEXT PRIMARY KEY, xianyu_order_no TEXT NOT NULL UNIQUE,
      product_id TEXT NOT NULL REFERENCES products(id),
      product_sku_snapshot TEXT NOT NULL, product_name_snapshot TEXT NOT NULL,
      buyer_note TEXT, order_amount REAL, order_time TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending', internal_note TEXT,
      sent_at TEXT, completed_at TEXT,
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS deliveries(
      id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
      zip_path TEXT, manifest_json TEXT, generated_at TEXT,
      sent_at TEXT, completed_at TEXT,
      status TEXT NOT NULL DEFAULT 'not_generated', created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS faq(
      id TEXT PRIMARY KEY, question TEXT NOT NULL, answer TEXT NOT NULL,
      category TEXT, enabled INTEGER NOT NULL DEFAULT 1,
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS operation_logs(
      id TEXT PRIMARY KEY, entity_type TEXT NOT NULL, entity_id TEXT NOT NULL,
      action TEXT NOT NULL, details_json TEXT, created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
    """)
    if c.execute("SELECT COUNT(*) FROM faq").fetchone()[0] == 0:
        for q, a, cat in DEFAULT_FAQ:
            c.execute("INSERT INTO faq VALUES(?,?,?,?,1,?,?)",
                      (uid(), q, a, cat, now_iso(), now_iso()))
    defaults = {
        "delivery_template": DEFAULT_TEMPLATE,
        "ai_provider": "openai",  # openai-compatible (incl. local model) | ollama | faq
        "ai_base_url": "http://127.0.0.1:12345/v1",
        "ai_model": "", "ai_api_key": "", "ai_tone": "自然、礼貌、简短",
    }
    for k, v in defaults.items():
        c.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (k, v))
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


def completeness(c, product_id):
    imgs = c.execute("SELECT * FROM product_images WHERE product_id=? "
                     "ORDER BY display_order,created_at", (product_id,)).fetchall()
    types = [i["image_type"] for i in imgs]
    checks = {
        "card_photo": any(t != "receipt" for t in types),
        "front": "front" in types, "back": "back" in types,
        "detail": "detail" in types, "receipt": "receipt" in types,
    }
    missing = []
    if not checks["card_photo"]: missing.append("卡片照片")
    if not checks["front"]: missing.append("正面照片")
    if not checks["receipt"]: missing.append("日本购买小票")
    return imgs, checks, missing


def safe_name(s):
    return re.sub(r"[^\w\-]+", "_", str(s), flags=re.UNICODE).strip("_") or "order"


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
        except Exception as e:  # never leak stack / absolute paths to client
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

    # ---------- API ----------
    def api(self, method, path, qs, c):
        seg = [s for s in path.split("/") if s][1:]  # drop 'api'

        if seg == ["dashboard"] and method == "GET":
            today = datetime.now(JST).date().isoformat()
            q = lambda sql, *a: c.execute(sql, a).fetchone()[0]
            recent = c.execute("SELECT * FROM orders ORDER BY created_at DESC LIMIT 10").fetchall()
            return self.ok({
                "today_orders": q("SELECT COUNT(*) FROM orders WHERE substr(order_time,1,10)=?", today),
                "pending": q("SELECT COUNT(*) FROM orders WHERE status='pending'"),
                "ready": q("SELECT COUNT(*) FROM orders WHERE status IN ('ready','generated')"),
                "completed": q("SELECT COUNT(*) FROM orders WHERE status IN ('sent','completed')"),
                "products": q("SELECT COUNT(*) FROM products WHERE status!='archived'"),
                "recent_orders": [row_dict(r) for r in recent]})

        if seg == ["logs"] and method == "GET":
            rows = c.execute("SELECT * FROM operation_logs ORDER BY created_at DESC LIMIT 200").fetchall()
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
            pid, t = uid(), now_iso()
            c.execute("INSERT INTO products VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (pid, b["sku"].strip(), b["name"].strip(), b["category"],
                       b.get("description"), b.get("purchase_price"), b.get("purchase_date"),
                       b.get("purchase_location"), b.get("status", "available"),
                       b.get("internal_note"), b.get("public_note"), t, t))
            log(c, "product", pid, "create", {"sku": b["sku"]}); c.commit()
            return self.ok(product_with_images(c, self.get_product(c, pid)), "商品已创建", 201)

        if len(seg) == 2 and seg[0] == "products" and seg[1] == "by-sku":
            raise ApiError(404, "接口不存在")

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
                c.execute("""UPDATE products SET sku=?,name=?,category=?,description=?,
                    purchase_price=?,purchase_date=?,purchase_location=?,status=?,
                    internal_note=?,public_note=?,updated_at=? WHERE id=?""",
                    (merged["sku"].strip(), merged["name"].strip(), merged["category"],
                     merged.get("description"), merged.get("purchase_price"),
                     merged.get("purchase_date"), merged.get("purchase_location"),
                     merged.get("status", "available"), merged.get("internal_note"),
                     merged.get("public_note"), now_iso(), pid))
                log(c, "product", pid, "update", {"fields": list(b.keys())}); c.commit()
                return self.ok(product_with_images(c, self.get_product(c, pid)), "商品已保存")
            if len(seg) == 2 and method == "DELETE":
                self.get_product(c, pid)
                if c.execute("SELECT 1 FROM orders WHERE product_id=?", (pid,)).fetchone():
                    raise ApiError(409, "该商品已有订单，不能删除，请改为归档（历史订单需保留）",
                                   "PRODUCT_HAS_ORDERS")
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

        # ----- orders -----
        if seg == ["orders"] and method == "GET":
            sql, args = "SELECT * FROM orders WHERE 1=1", []
            if qs.get("q"):
                sql += " AND (xianyu_order_no LIKE ? OR product_name_snapshot LIKE ? OR product_sku_snapshot LIKE ?)"
                args += [f"%{qs['q']}%"] * 3
            if qs.get("status"): sql += " AND status=?"; args.append(qs["status"])
            rows = c.execute(sql + " ORDER BY created_at DESC", args).fetchall()
            return self.ok([row_dict(r) for r in rows])

        if seg == ["orders"] and method == "POST":
            b = self.read_json()
            order_no = str(b.get("xianyu_order_no", "")).strip()
            if not order_no: raise ApiError(400, "请填写闲鱼订单号")
            exist = c.execute("SELECT * FROM orders WHERE xianyu_order_no=?", (order_no,)).fetchone()
            if exist:
                raise ApiError(409, "该订单已经存在，不能重复登记", "ORDER_DUPLICATE",
                               {"existing_order_id": exist["id"]})
            product = None
            if b.get("product_id"):
                product = c.execute("SELECT * FROM products WHERE id=?", (b["product_id"],)).fetchone()
            elif b.get("sku"):
                product = c.execute("SELECT * FROM products WHERE sku=?", (str(b["sku"]).strip(),)).fetchone()
            if not product:
                raise ApiError(404, "商品不存在，请先录入商品或检查 SKU", "PRODUCT_NOT_FOUND")
            oid, t = uid(), now_iso()
            _imgs, _checks, missing = completeness(c, product["id"])
            status = "ready" if not missing else "pending"
            c.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (oid, order_no, product["id"], product["sku"], product["name"],
                       b.get("buyer_note"), b.get("order_amount"),
                       b.get("order_time") or t, status, b.get("internal_note"),
                       None, None, t, t))
            log(c, "order", oid, "create", {"xianyu_order_no": order_no, "sku": product["sku"]})
            c.commit()
            return self.ok(self.order_detail(c, oid), "订单已登记", 201)

        if len(seg) >= 2 and seg[0] == "orders":
            oid = seg[1]
            if len(seg) == 2 and method == "GET":
                return self.ok(self.order_detail(c, oid))
            if len(seg) == 2 and method == "PUT":
                o = self.get_order(c, oid); b = self.read_json()
                new_status = b.get("status", o["status"])
                if new_status not in ORDER_STATUS:
                    raise ApiError(400, "订单状态不正确")
                if new_status != o["status"]:
                    if new_status in ("sent", "completed", "generated"):
                        raise ApiError(400, "该状态只能通过交付操作变更，不能直接修改", "BAD_TRANSITION")
                    if new_status not in TRANSITIONS.get(o["status"], set()):
                        raise ApiError(400, f"不能从当前状态变更为该状态", "BAD_TRANSITION")
                c.execute("""UPDATE orders SET buyer_note=?,order_amount=?,order_time=?,
                    status=?,internal_note=?,updated_at=? WHERE id=?""",
                    (b.get("buyer_note", o["buyer_note"]), b.get("order_amount", o["order_amount"]),
                     b.get("order_time", o["order_time"]), new_status,
                     b.get("internal_note", o["internal_note"]), now_iso(), oid))
                if new_status != o["status"]:
                    log(c, "order", oid, "status_change", {"from": o["status"], "to": new_status})
                c.commit(); return self.ok(self.order_detail(c, oid), "订单已保存")
            if len(seg) == 3 and seg[2] == "delivery-preview" and method == "GET":
                return self.ok(self.order_detail(c, oid))
            if len(seg) == 3 and seg[2] == "generate-delivery" and method == "POST":
                return self.generate_delivery(c, oid)
            if len(seg) == 3 and seg[2] == "download-delivery" and method == "GET":
                o = self.get_order(c, oid)
                d = c.execute("SELECT * FROM deliveries WHERE order_id=? AND zip_path IS NOT NULL "
                              "ORDER BY created_at DESC LIMIT 1", (oid,)).fetchone()
                if not d or not Path(d["zip_path"]).is_file():
                    raise ApiError(404, "尚未生成交付包，请先生成 ZIP", "NO_DELIVERY_ZIP")
                fname = f"{safe_name(o['xianyu_order_no'])}_{safe_name(o['product_sku_snapshot'])}_delivery.zip"
                return self.send_file(d["zip_path"], fname, "application/zip")
            if len(seg) == 3 and seg[2] in ("mark-sent", "mark-completed") and method == "POST":
                o = self.get_order(c, oid); b = self.read_json()
                if not b.get("confirm"):
                    raise ApiError(400, "请先确认已在闲鱼实际发送后再标记", "NEED_CONFIRM")
                if seg[2] == "mark-sent":
                    if o["status"] in ("sent", "completed") and not b.get("reconfirm"):
                        raise ApiError(409, "该订单已标记发送，如确需再次标记请再次确认", "ALREADY_SENT")
                    if o["status"] in ("cancelled", "refunded"):
                        raise ApiError(400, "已取消/已退款订单不能标记发送", "BAD_TRANSITION")
                    t = now_iso()
                    c.execute("UPDATE orders SET status='sent',sent_at=?,updated_at=? WHERE id=?", (t, t, oid))
                    c.execute("UPDATE deliveries SET sent_at=?,status='sent' WHERE order_id=?", (t, oid))
                    log(c, "order", oid, "mark_sent", {"from": o["status"]})
                else:
                    if o["status"] != "sent" and not (o["status"] == "completed" and b.get("reconfirm")):
                        raise ApiError(400, "请先标记已发送，再标记已完成", "BAD_TRANSITION")
                    t = now_iso()
                    c.execute("UPDATE orders SET status='completed',completed_at=?,updated_at=? WHERE id=?", (t, t, oid))
                    c.execute("UPDATE deliveries SET completed_at=?,status='completed' WHERE order_id=?", (t, oid))
                    log(c, "order", oid, "mark_completed", {"from": o["status"]})
                c.commit(); return self.ok(self.order_detail(c, oid), "状态已更新")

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
            return self.ok(row_dict(c.execute("SELECT * FROM faq WHERE id=?", (fid,)).fetchone()), "FAQ 已添加", 201)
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
            return self.ok(row_dict(c.execute("SELECT * FROM faq WHERE id=?", (seg[1],)).fetchone()), "FAQ 已保存")

        # ----- AI -----
        if seg == ["ai", "generate-reply"] and method == "POST":
            return self.ai_reply(c, self.read_json())

        # ----- settings / backup -----
        if seg == ["settings"] and method == "GET":
            s = get_settings(c); s["ai_api_key_set"] = bool(s.pop("ai_api_key", ""))
            return self.ok(s)
        if seg == ["settings"] and method == "PUT":
            b = self.read_json()
            for k in ("delivery_template", "ai_provider", "ai_base_url", "ai_model", "ai_tone"):
                if k in b:
                    c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, str(b[k])))
            if b.get("ai_api_key"):  # empty = keep existing; never echoed back
                c.execute("INSERT OR REPLACE INTO settings VALUES('ai_api_key',?)", (b["ai_api_key"],))
            c.commit(); return self.ok(None, "设置已保存")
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

    def get_product(self, c, pid):
        p = c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        if not p: raise ApiError(404, "商品不存在", "PRODUCT_NOT_FOUND")
        return p

    def get_order(self, c, oid):
        o = c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if not o: raise ApiError(404, "订单不存在", "ORDER_NOT_FOUND")
        return o

    def order_detail(self, c, oid):
        o = self.get_order(c, oid)
        d = row_dict(o)
        p = c.execute("SELECT * FROM products WHERE id=?", (o["product_id"],)).fetchone()
        d["product"] = product_with_images(c, p) if p else None
        imgs, checks, missing = completeness(c, o["product_id"])
        d["checks"], d["missing"] = checks, missing
        d["can_generate"] = not missing
        d["delivery_template"] = get_settings(c).get("delivery_template", DEFAULT_TEMPLATE)
        d["deliveries"] = [row_dict(r) for r in c.execute(
            "SELECT id,manifest_json,generated_at,sent_at,completed_at,status,created_at "
            "FROM deliveries WHERE order_id=? ORDER BY created_at DESC", (oid,))]
        return d

    def generate_delivery(self, c, oid):
        o = self.get_order(c, oid)
        if o["status"] in ("cancelled", "refunded"):
            raise ApiError(400, "已取消/已退款订单不能生成交付包", "BAD_TRANSITION")
        imgs, checks, missing = completeness(c, o["product_id"])
        if missing:
            raise ApiError(400, "缺少必需照片：" + "、".join(missing) + "，请先到商品页补充",
                           "MISSING_PHOTOS", {"missing": missing})
        for img in imgs:
            if not Path(img["storage_path"]).is_file():
                raise ApiError(400, f"图片文件丢失：{img['file_name']}，请重新上传", "FILE_MISSING")
        folder = f"{safe_name(o['xianyu_order_no'])}_{safe_name(o['product_sku_snapshot'])}"
        out_dir = DELIVERIES_DIR / oid; out_dir.mkdir(parents=True, exist_ok=True)
        zip_path = out_dir / f"{folder}_delivery.zip"
        counters, manifest = {}, []
        type_label = {"front": "卡片正面照片", "back": "卡片背面照片", "detail": "卡片细节照片",
                      "other": "其他照片", "receipt": "日本购买小票照片"}
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            for img in imgs:
                t = img["image_type"]; counters[t] = counters.get(t, 0) + 1
                ext = Path(img["storage_path"]).suffix
                base = t if counters[t] == 1 and t in ("front", "back", "receipt") \
                    else f"{t}_{counters[t]:02d}"
                sub = "02_receipt" if t == "receipt" else "01_card"
                arc = f"{folder}/{sub}/{base}{ext}"
                z.write(img["storage_path"], arc)  # original quality, never thumbnail
                manifest.append({"file": arc, "type": t, "label": type_label[t],
                                 "original_name": img["file_name"]})
            info = (f"订单编号：{o['xianyu_order_no']}\n商品编号：{o['product_sku_snapshot']}\n"
                    f"商品名称：{o['product_name_snapshot']}\n\n交付内容：\n" +
                    "\n".join(f"{i+1}. {m['label']}（{m['file']}）" for i, m in enumerate(manifest)) +
                    f"\n\n生成时间：{now_iso()}\n")
            z.writestr(f"{folder}/delivery_info.txt", info)
        did, t = uid(), now_iso()
        c.execute("INSERT INTO deliveries VALUES(?,?,?,?,?,?,?,?,?)",
                  (did, oid, str(zip_path), json.dumps(manifest, ensure_ascii=False),
                   t, o["sent_at"], o["completed_at"],
                   "sent" if o["status"] in ("sent", "completed") else "generated", t))
        # Generating a ZIP must NEVER mark the order as sent.
        if o["status"] in ("pending", "ready", "exception"):
            c.execute("UPDATE orders SET status='generated',updated_at=? WHERE id=?", (t, oid))
        log(c, "order", oid, "generate_delivery", {"files": [m["file"] for m in manifest]})
        c.commit()
        return self.ok(self.order_detail(c, oid), "交付包已生成（尚未发送，请人工在闲鱼发送）")

    def faq_match(self, c, message):
        rows = c.execute("SELECT * FROM faq WHERE enabled=1").fetchall()
        def score(r):
            text = r["question"]
            grams = {text[i:i+2] for i in range(len(text) - 1)}
            return sum(1 for g in grams if g in message)
        ranked = sorted(rows, key=score, reverse=True)
        return [r for r in ranked if score(r) > 0][:3]

    def ai_reply(self, c, b):
        message = str(b.get("buyer_message", "")).strip()
        if not message: raise ApiError(400, "请粘贴买家消息")
        product = None
        if b.get("product_id"):
            product = c.execute("SELECT * FROM products WHERE id=?", (b["product_id"],)).fetchone()
        elif b.get("sku"):
            product = c.execute("SELECT * FROM products WHERE sku=?", (str(b["sku"]).strip(),)).fetchone()
        matched = self.faq_match(c, message)
        # PUBLIC context only — purchase price / location / internal notes never leave here.
        public = "（未选择商品）"
        if product:
            public = (f"商品名称：{product['name']}\n分类：{product['category']}\n"
                      f"描述：{product['description'] or '无'}\n"
                      f"公开备注：{product['public_note'] or '无'}")
        warning = ("该问题涉及退款/真伪/争议，请人工判断后再回复，不要直接承诺。"
                   if any(k in message for k in SENSITIVE) else None)
        s = get_settings(c)
        provider = s.get("ai_provider", "faq")
        if provider in ("openai", "ollama"):
            prompt = (f"你是日本卡片代购业务的中文客服助手。语气：{s.get('ai_tone','')}。\n"
                      "规则：只能使用已提供的真实商品资料；不确定的信息明确表示需要人工确认；"
                      "不透露内部成本、利润和内部备注；不擅自承诺退款、赔偿或交付时间；"
                      "不用夸张营销语言；回复简短，适合闲鱼聊天；只输出建议回复。\n\n"
                      f"商品资料：\n{public}\n\nFAQ：\n" +
                      ("\n".join(f"问：{r['question']}\n答：{r['answer']}" for r in matched) or "无") +
                      f"\n\n买家消息：{message}")
            try:
                reply = self.call_ai(s, provider, prompt)
                return self.ok({"reply": reply, "source": provider, "warning": warning,
                                "matched_faq": [row_dict(r) for r in matched]})
            except Exception as e:
                print("AI provider unavailable, FAQ fallback:", repr(e), file=sys.stderr)
        # FAQ fallback — system fully usable with no AI at all
        if matched:
            reply = matched[0]["answer"]
            if len(matched) > 1 and "小票" in message and "小票" not in reply:
                reply += " " + matched[1]["answer"].replace("您好，", "")
        elif product:
            reply = f"您好，关于「{product['name']}」的这个问题我先确认一下，稍后回复您。"
        else:
            reply = "您好，这个问题我先确认一下，稍后回复您。"
        return self.ok({"reply": reply, "source": "faq", "warning": warning,
                        "matched_faq": [row_dict(r) for r in matched]})

    def call_ai(self, s, provider, prompt):
        base = (s.get("ai_base_url") or "").rstrip("/")
        model = s.get("ai_model") or ""
        if provider == "ollama":
            url = (base or "http://127.0.0.1:11434") + "/api/chat"
            payload = {"model": model or "qwen2.5", "stream": False,
                       "messages": [{"role": "user", "content": prompt}]}
            headers = {"Content-Type": "application/json"}
            parse = lambda d: d["message"]["content"].strip()
        else:  # OpenAI-compatible, incl. the seller's local model endpoint
            url = (base or "http://127.0.0.1:12345/v1") + "/chat/completions"
            payload = {"model": model or "local-model", "temperature": 0.3,
                       "messages": [{"role": "user", "content": prompt}]}
            headers = {"Content-Type": "application/json"}
            if s.get("ai_api_key"):
                headers["Authorization"] = "Bearer " + s["ai_api_key"]
            parse = lambda d: d["choices"][0]["message"]["content"].strip()
        req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            return parse(json.loads(resp.read()))

    def make_backup(self, c, dest):
        BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
        tmp_db = BACKUPS_DIR / f".tmp_{uid()}.db"
        dest_conn = sqlite3.connect(tmp_db)
        c.backup(dest_conn); dest_conn.close()
        s = get_settings(c); s.pop("ai_api_key", None)  # secrets never in backups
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
        if not ok or not {"products", "orders", "product_images"} <= tables:
            tmp.unlink(missing_ok=True)
            raise ApiError(400, "备份数据库完整性校验失败，已取消恢复", "BAD_BACKUP")
        # auto-backup current data first, then swap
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
        # fix stored absolute paths to this machine's data dir
        c2 = db()
        for r in c2.execute("SELECT id,product_id,storage_path FROM product_images").fetchall():
            c2.execute("UPDATE product_images SET storage_path=? WHERE id=?",
                       (str(PRODUCTS_DIR / r["product_id"] / Path(r["storage_path"]).name), r["id"]))
        log(c2, "system", "restore", "restore_backup"); c2.commit(); c2.close()
        return self.ok(None, "恢复完成（恢复前的数据已自动备份到 data/backups）")


def main():
    init_db()
    port = int(os.environ.get("JCD_PORT", "8765"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)  # localhost only by default
    print(f"Japan Card Delivery 已启动：http://127.0.0.1:{port}  （Ctrl+C 停止）")
    print(f"数据目录：{DATA}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")


if __name__ == "__main__":
    main()
