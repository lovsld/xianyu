#!/usr/bin/env python3
"""闲鱼 IM 逆向协议模块（零依赖，仅标准库）。

协议参照 zhinianboke/xianyu-auto-reply（MIT 参考实现的抓包结论），抽取单账号
本地应用需要的最小子集：

1. mtop 签名与 IM Token 获取
   POST https://h5api.m.goofish.com/h5/mtop.taobao.idlemessage.pc.login.token/1.0/
   appKey=34839810，sign=md5(token & t & appKey & data)，
   data={"appKey":"444e9908a51d1cb236a27862abc769c9","deviceId":...}
   → data.accessToken；Set-Cookie 刷新的 _m_h5_tk 必须回写用于下次签名。

2. WebSocket 长连接 wss://wss-goofish.dingtalk.com/（Cookie 请求头），LWP 帧：
   /reg（注册，携带 token）→ /r/SyncStatus/ackDiff（增量同步，取回补消息）
   → 心跳 {"lwp":"/!"} → 每条推送回 ACK {"code":200,...}（不回 ACK 服务器会断开）。

3. 消息解析：body.syncPushPackage.data[].data → base64(JSON) 或 base64(msgpack)；
   聊天消息 = message["1"]["10"]["reminderContent"]，内容载荷在
   ["1"]["6"]["3"]["5"]（明文 JSON）或 ["1"]["6"]["3"]["1"]（base64 JSON）；
   交易/系统卡片无 reminderContent，文本在 ["1"]["6"]["3"]["2"]。

4. 发文本消息：/r/MessageSend/sendByReceiverScope，
   content = contentType 101 + custom.type 1 + data=base64({"contentType":1,"text":{"text":...}})。

Cookie 里必须有 unb（卖家自己的用户 ID）；_m_h5_tk 用于 mtop 签名。
"""
import base64
import hashlib
import json
import os
import random
import socket
import ssl
import struct
import threading
import time
import urllib.request
from urllib.parse import urlencode, urlparse

WS_URL = "wss://wss-goofish.dingtalk.com/"
MTOP_BASE = "https://h5api.m.goofish.com/h5"
MTOP_APP_KEY = "34839810"          # mtop 网关 appKey（签名用）
IM_APP_KEY = "444e9908a51d1cb236a27862abc769c9"  # IM accessToken 的 app-key（/reg 用）
TOKEN_API = "mtop.taobao.idlemessage.pc.login.token"
ORIGIN = "https://www.goofish.com"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36")
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
HEARTBEAT_INTERVAL = 15            # 秒；服务端约 15-20s 有心跳响应
# 官方机器人与系统通知账号：只记录、不自动回复
ROBOT_USER_IDS = {"2223046249624", "2222880673631"}

# 令牌过期标志（闲鱼历史拼写 EXOIRED，兼容标准拼写与 EMPTY）
_TOKEN_EXPIRED_MARKERS = ("FAIL_SYS_TOKEN_EXOIRED", "FAIL_SYS_TOKEN_EXPIRED",
                          "FAIL_SYS_TOKEN_EMPTY")


# ---------------------------------------------------------------- cookie / 签名

def trans_cookies(cookies_str):
    """"k1=v1; k2=v2" → dict。空串抛 ValueError。"""
    if not cookies_str or not cookies_str.strip():
        raise ValueError("cookies 不能为空")
    out = {}
    for part in cookies_str.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def merge_cookies(cookies_str, updates):
    """把 Set-Cookie 的更新合并进 cookie 字符串（保持原有顺序，更新值）。"""
    try:
        pairs = trans_cookies(cookies_str)
    except ValueError:
        pairs = {}
    for k, v in (updates or {}).items():
        pairs[k] = v
    return "; ".join(f"{k}={v}" for k, v in pairs.items())


def normalize_cookie(s):
    """清洗复制粘贴来的 Cookie 字符串。

    实测踩坑：从 DevTools 复制请求头常会带上下一行（如 "\\nPriority: u=0, i"），
    值里的裸换行会让 urllib 直接抛 Invalid header value。清洗规则：
    - 去掉开头的 "Cookie:" 前缀；
    - 只保留第一行；
    - 只保留分号分隔、键名不含空白的 k=v 段；重复键取第一个。
    """
    s = str(s or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not s:
        return ""
    line = s.split("\n", 1)[0].strip()
    if line[:7].lower() == "cookie:":
        line = line[7:].strip()
    parts, seen = [], set()
    for part in line.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if not k or k in seen or any(ch.isspace() for ch in k):
            continue
        seen.add(k)
        parts.append(f"{k}={v}")
    return "; ".join(parts)


def generate_sign(t, token, data, app_key=MTOP_APP_KEY):
    return hashlib.md5(f"{token}&{t}&{app_key}&{data}".encode()).hexdigest()


def generate_mid():
    return f"{int(1000 * random.random())}{int(time.time() * 1000)} 0"


def generate_uuid():
    return f"-{int(time.time() * 1000)}1"


def generate_device_id(user_id):
    """UUID 形态（版本/变体位固定）+ "-" + 用户 ID；每账号生成一次后持久化。"""
    chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    out = []
    for i in range(36):
        if i in (8, 13, 18, 23):
            out.append("-")
        elif i == 14:
            out.append("4")
        elif i == 19:
            out.append(chars[(int(16 * random.random()) & 0x3) | 0x8])
        else:
            out.append(chars[int(16 * random.random())])
    return "".join(out) + "-" + str(user_id)


# ---------------------------------------------------------------- msgpack（最小完整解码）

class MsgPack:
    """MessagePack 解码器：部分同步消息是 base64(msgpack) 而非 base64(JSON)。"""

    def __init__(self, data):
        self.d = data
        self.p = 0

    def _take(self, n):
        if self.p + n > len(self.d):
            raise ValueError("msgpack: 数据截断")
        b = self.d[self.p:self.p + n]
        self.p += n
        return b

    def decode(self):
        v = self._value()
        return v

    def _value(self):
        b = self._take(1)[0]
        if b <= 0x7F:
            return b
        if b >= 0xE0:
            return b - 0x100
        if 0xA0 <= b <= 0xBF:
            return self._take(b & 0x1F).decode("utf-8", "replace")
        if 0x90 <= b <= 0x9F:
            return [self._value() for _ in range(b & 0x0F)]
        if 0x80 <= b <= 0x8F:
            return {self._mkey(): self._value() for _ in range(b & 0x0F)}
        if b == 0xC0:
            return None
        if b == 0xC2:
            return False
        if b == 0xC3:
            return True
        if b == 0xCA:
            return struct.unpack(">f", self._take(4))[0]
        if b == 0xCB:
            return struct.unpack(">d", self._take(8))[0]
        if b == 0xCC:
            return self._take(1)[0]
        if b == 0xCD:
            return struct.unpack(">H", self._take(2))[0]
        if b == 0xCE:
            return struct.unpack(">I", self._take(4))[0]
        if b == 0xCF:
            return struct.unpack(">Q", self._take(8))[0]
        if b == 0xD0:
            return struct.unpack(">b", self._take(1))[0]
        if b == 0xD1:
            return struct.unpack(">h", self._take(2))[0]
        if b == 0xD2:
            return struct.unpack(">i", self._take(4))[0]
        if b == 0xD3:
            return struct.unpack(">q", self._take(8))[0]
        if b in (0xC4, 0xC5, 0xC6):
            return self._take(self._len(b, (0xC4, 0xC5, 0xC6)))
        if b in (0xD9, 0xDA, 0xDB):
            return self._take(self._len(b, (0xD9, 0xDA, 0xDB))).decode("utf-8", "replace")
        if b in (0xDC, 0xDD):
            n = struct.unpack(">H" if b == 0xDC else ">I",
                              self._take(2 if b == 0xDC else 4))[0]
            return [self._value() for _ in range(n)]
        if b in (0xDE, 0xDF):
            n = struct.unpack(">H" if b == 0xDE else ">I",
                              self._take(2 if b == 0xDE else 4))[0]
            return {self._mkey(): self._value() for _ in range(n)}
        if b in (0xC7, 0xC8, 0xC9):  # ext：跳过载荷
            n = self._take(1)[0]
            self._take(self._len(b, (0xC7, 0xC8, 0xC9)) + n)
            return None
        raise ValueError(f"msgpack: 未支持格式 0x{b:02X}")

    def _len(self, b, family):
        """bin/str/ext 系列的长度前缀（1/2/4 字节）。"""
        n = {0: 1, 1: 2, 2: 4}[family.index(b)]
        return struct.unpack({1: ">B", 2: ">H", 4: ">I"}[n], self._take(n))[0]

    def _mkey(self):
        # map 键：字符串原样；二进制键按 utf-8 解码
        v = self._value()
        if isinstance(v, bytes):
            return v.decode("utf-8", "replace")
        return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)


# ---------------------------------------------------------------- WebSocket（标准库实现）

class WSClosed(Exception):
    pass


class WSError(Exception):
    pass


def encode_ws_frame(opcode, payload, mask=True, fin=True):
    """客户端→服务端帧（默认带掩码）。payload 为 bytes。"""
    head = bytearray([(0x80 if fin else 0) | opcode])
    n = len(payload)
    mask_bit = 0x80 if mask else 0
    if n < 126:
        head.append(mask_bit | n)
    elif n < 65536:
        head.append(mask_bit | 126)
        head += struct.pack(">H", n)
    else:
        head.append(mask_bit | 127)
        head += struct.pack(">Q", n)
    if mask:
        m = os.urandom(4)
        head += m
        payload = bytes(p ^ m[i % 4] for i, p in enumerate(payload))
    return bytes(head) + payload


class WSClient:
    """极简 WebSocket 客户端：握手 / 文本帧收发 / ping-pong / 分片重组。

    - 发送线程安全（写锁）；recv_text 供单接收线程阻塞调用。
    - 不支持 permessage-deflate：服务端若启用压缩（RSV1）会抛 WSError 提示。
    - socket 级超时：recv 静默超时由调用方视为断线重连。
    """

    def __init__(self, url=WS_URL, cookie="", recv_timeout=75):
        u = urlparse(url)
        self.host = u.hostname
        self.port = u.port or (443 if u.scheme == "wss" else 80)
        self.path = u.path or "/"
        self.cookie = cookie
        self.recv_timeout = recv_timeout
        self.sock = None
        self._buf = b""
        self._wlock = threading.Lock()
        self._frag_op = None
        self._frag = b""

    # ---- 连接 ----
    def connect(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=20)
        try:
            ctx = ssl.create_default_context()
            self.sock = ctx.wrap_socket(self.sock, server_hostname=self.host)
        except ssl.SSLCertVerificationError:
            # 本机证书链不全时降级为不校验（仅本地工具，可接受）
            ctx = ssl.create_default_context(cafile=None)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            self.sock = ctx.wrap_socket(socket.create_connection(
                (self.host, self.port), timeout=20), server_hostname=self.host)
        self.sock.settimeout(self.recv_timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {self.path} HTTP/1.1\r\n"
               f"Host: {self.host}:{self.port}\r\n"
               f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
               f"Origin: {ORIGIN}\r\nUser-Agent: {UA}\r\n")
        if self.cookie:
            req += f"Cookie: {self.cookie}\r\n"
        req += "\r\n"
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WSError("握手：连接被关闭")
            head += chunk
        header, _, rest = head.partition(b"\r\n\r\n")
        self._buf = rest
        lines = header.decode("latin-1").split("\r\n")
        status = lines[0]
        if " 101 " not in status + " ":
            raise WSError(f"握手失败：{status}")
        expect = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        got = ""
        for ln in lines[1:]:
            if ln.lower().startswith("sec-websocket-accept:"):
                got = ln.split(":", 1)[1].strip()
        if got and got != expect:
            raise WSError("握手校验失败：Sec-WebSocket-Accept 不匹配")

    # ---- 收发 ----
    def send_text(self, text):
        self._write(0x1, text.encode("utf-8"))

    def _write(self, opcode, payload):
        frame = encode_ws_frame(opcode, payload)
        with self._wlock:
            self.sock.sendall(frame)

    def _read_exact(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise WSClosed("连接被关闭")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _read_frame(self):
        b0, b1 = self._read_exact(2)
        fin = bool(b0 & 0x80)
        rsv = b0 & 0x70
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        ln = b1 & 0x7F
        if ln == 126:
            ln = struct.unpack(">H", self._read_exact(2))[0]
        elif ln == 127:
            ln = struct.unpack(">Q", self._read_exact(8))[0]
        if rsv:
            raise WSError("服务端启用了 permessage-deflate 压缩，暂不支持")
        mask = self._read_exact(4) if masked else None
        payload = self._read_exact(ln) if ln else b""
        if mask:
            payload = bytes(p ^ mask[i % 4] for i, p in enumerate(payload))
        return fin, opcode, payload

    def recv_text(self):
        """阻塞读一条完整文本消息；自动处理 ping/pong/close/分片。

        返回 str；对端关闭抛 WSClosed；静默超时抛 TimeoutError（socket 超时）。
        """
        while True:
            fin, opcode, payload = self._read_frame()
            if opcode == 0x8:                       # close
                try:
                    self._write(0x8, payload[:125])
                except Exception:
                    pass
                raise WSClosed("服务端关闭连接")
            if opcode == 0x9:                       # ping → pong
                try:
                    self._write(0xA, payload)
                except Exception:
                    pass
                continue
            if opcode == 0xA:                       # pong
                continue
            if opcode == 0x0:                       # continuation
                if self._frag_op is None:
                    continue
                self._frag += payload
                if fin:
                    data, self._frag, op = self._frag, b"", self._frag_op
                    self._frag_op = None
                    return data.decode("utf-8", "replace")
                continue
            if opcode in (0x1, 0x2):                # text / binary
                if not fin:
                    self._frag_op = opcode
                    self._frag = payload
                    continue
                return payload.decode("utf-8", "replace")

    def close(self):
        try:
            if self.sock:
                self._write(0x8, b"")
        except Exception:
            pass
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass


# ---------------------------------------------------------------- mtop 通用请求

def mtop_request(cookie_str, api, data_dict, *, version="1.0", extra_params=None,
                 extra_headers=None, origin=ORIGIN, referer=None, timeout=20):
    """通用 mtop POST 调用。返回 (res_json|None, cookies_str, ret_msg)。

    - 令牌过期（FAIL_SYS_TOKEN_*）自动用 Set-Cookie 刷新后重试一次；
    - 不抛异常：网络/解析失败 → res_json=None + 错误信息在 ret_msg。
    """
    referer = referer or origin + "/"
    try:
        cookies = trans_cookies(cookie_str)
    except ValueError as e:
        return None, cookie_str, str(e)
    current = cookie_str
    data_val = json.dumps(data_dict, separators=(",", ":"), ensure_ascii=False)
    last_err = ""
    res_json = None
    for _attempt in range(2):
        m_h5 = cookies.get("_m_h5_tk", "")
        sign_token = m_h5.split("_")[0] if m_h5 else ""
        t = str(int(time.time() * 1000))
        params = {
            "jsv": "2.7.2", "appKey": MTOP_APP_KEY, "t": t,
            "sign": generate_sign(t, sign_token, data_val),
            "v": version, "type": "originaljson", "accountSite": "xianyu",
            "dataType": "json", "timeout": "20000", "api": api,
            "sessionOption": "AutoLoginOnly", "spm_cnt": "a21ybx.item.0.0",
        }
        if extra_params:
            params.update(extra_params)
        url = f"{MTOP_BASE}/{api}/{version}/?{urlencode(params)}"
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": origin, "Referer": referer,
            "User-Agent": UA, "Cookie": current,
        }
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(url, data=urlencode({"data": data_val}).encode(),
                                     headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                set_cookies = {}
                for sc in resp.headers.get_all("Set-Cookie") or []:
                    if "=" in sc:
                        name, value = sc.split(";", 1)[0].split("=", 1)
                        set_cookies[name.strip()] = value.strip()
        except Exception as e:
            last_err = f"请求异常: {e!r}"
            time.sleep(0.5)
            continue
        if set_cookies:
            current = merge_cookies(current, set_cookies)
            cookies = trans_cookies(current)
        try:
            res_json = json.loads(body)
        except Exception:
            return None, current, "响应不是 JSON（可能触发风控）"
        ret = (res_json.get("ret") or [""])[0]
        if "SUCCESS::" in ret:
            return res_json, current, ret
        if any(mk in ret for mk in _TOKEN_EXPIRED_MARKERS):
            last_err = ret
            time.sleep(0.3)
            continue
        return res_json, current, ret  # 业务失败，交给调用方判断
    return res_json, current, last_err or "调用失败"


# ---------------------------------------------------------------- IM Token

def fetch_im_token(cookie_str, device_id, timeout=20):
    """取 IM accessToken。返回 {ok, token, error, session_expired, cookies}。

    cookies 为合并 Set-Cookie 后的最新 cookie 字符串（调用方应持久化）。
    """
    result = {"ok": False, "token": "", "error": "", "session_expired": False,
              "cookies": cookie_str}
    res, cookies, ret = mtop_request(
        cookie_str, TOKEN_API,
        {"appKey": IM_APP_KEY, "deviceId": device_id},
        timeout=timeout)
    result["cookies"] = cookies
    if res is None:
        result["error"] = ret or "取 Token 失败"
        return result
    if "SUCCESS::" in ret:
        token = (res.get("data") or {}).get("accessToken") or ""
        if token:
            result.update(ok=True, token=token, error="")
        else:
            result["error"] = "SUCCESS 但无 accessToken"
        return result
    if "SESSION_EXPIRED" in ret.upper():
        result.update(error=ret or "Session 过期", session_expired=True)
        return result
    result["error"] = ret or "调用失败"
    return result


# ---------------------------------------------------------------- 商品（卖家后台）

EDIT_DETAIL_API = "mtop.idle.pc.backend.idleitem.editdetail"
SELLER_ORIGIN = "https://seller.goofish.com"
SELLER_REFERER = "https://seller.goofish.com/?site=COMMONPRO"
SELLER_EXTRA_PARAMS = {"idle_site_biz_code": "COMMONPRO",
                       "spm_cnt": "a21107h.42826273.0.0"}
SELLER_EXTRA_HEADERS = {"idle_site_biz_code": "COMMONPRO",
                        "idle_user_group_member_id": ""}


def rich_text_texts(raw):
    """商品描述的富文本 JSON → 按顺序的纯文本片段列表（首段即标题）。"""
    if not raw:
        return []
    try:
        j = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return []
    out = []

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "text" and isinstance(v, str):
                    out.append(v)
                else:
                    walk(v)
        elif isinstance(node, list):
            for x in node:
                walk(x)

    walk(j)
    return out


def parse_price_text(pt):
    """"55.00~465.00" / "¥85.00" → 最低价 float；解析不出 → None。"""
    s = str(pt or "").replace("¥", "").replace("￥", "").strip()
    first = s.split("~")[0].strip()
    try:
        return float(first)
    except Exception:
        return None


def map_skus(raw_list):
    """卖家平台多规格明细（idleItemSkuList）→ [{price, quantity, specs}]。

    specs 形如 "面额:1000日元"，多个规格用空格连接；单规格商品为空列表。
    """
    out = []
    for sku in raw_list or []:
        if not isinstance(sku, dict):
            continue
        feats = sku.get("features") if isinstance(sku.get("features"), dict) else {}
        price = feats.get("priceYuan")
        if price in (None, ""):
            cent = sku.get("priceInCent")
            if cent in (None, ""):
                cent = sku.get("price")
            try:
                price = f"{int(cent) / 100:.2f}" if cent not in (None, "") else ""
            except Exception:
                price = ""
        specs = " ".join(
            f"{pp.get('propertyText', '')}:{pp.get('valueText', '')}"
            for pp in (sku.get("propertyList") or []) if isinstance(pp, dict))
        out.append({"price": str(price or ""), "quantity": sku.get("quantity"),
                    "specs": specs})
    return out


SELLER_ITEM_LIST_API = "mtop.alibaba.idle.seller.pc.common.item.search"
PERSONAL_ITEM_LIST_API = "mtop.idle.web.xyh.item.list"


def fetch_item_list(cookie_str, page_no=1, page_size=50, timeout=20):
    """卖家平台商品列表（鱼小铺，翻页）。失败时退回个人版「在售」列表。

    返回 {ok, items, has_more, error, cookies}；items 元素：
    {item_id, title, price_text, price_min, image_url, item_status,
     status_desc, quantity, skus}
    """
    out = {"ok": False, "items": [], "has_more": False, "error": "",
           "cookies": cookie_str}
    # —— 鱼小铺/卖家平台（主路径）——
    data = {"pageNo": page_no, "pageSize": page_size, "bizType": "commonPro",
            "searchRequest": "{}"}
    res, cookies, ret = mtop_request(
        cookie_str, SELLER_ITEM_LIST_API, data,
        extra_params={"spm_cnt": "a21107h.42826273.0.0", "needLoginPC": "true"},
        extra_headers=SELLER_EXTRA_HEADERS,
        origin=SELLER_ORIGIN, referer=SELLER_REFERER, timeout=timeout)
    out["cookies"] = cookies
    if res is not None and ret.startswith("SUCCESS::"):
        biz = ((res.get("data") or {}).get("data") or {})
        out["has_more"] = bool(biz.get("hasNextPage"))
        for raw in biz.get("itemSearchResponseList") or []:
            if not isinstance(raw, dict):
                continue
            pt = str(raw.get("reservePrice") or "")
            out["items"].append({
                "item_id": str(raw.get("itemId") or ""),
                "title": str(raw.get("title") or ""),
                "price_text": pt, "price_min": parse_price_text(pt),
                "image_url": str(raw.get("itemImageUrl") or ""),
                "item_status": str(raw.get("itemStatus") or ""),
                "status_desc": str(raw.get("itemStatusDesc") or ""),
                "quantity": raw.get("quantity"),
                "skus": map_skus(raw.get("idleItemSkuList")),
            })
        out["ok"] = True
        return out
    seller_err = ret or ("请求失败" if res is None else "调用失败")
    # —— 个人版兜底（仅在售；pageSize 上限 20，超限平台会报 FORBIDDEN）——
    myid = ""
    try:
        myid = trans_cookies(cookie_str).get("unb", "")
    except Exception:
        myid = ""
    pdata = {"needGroupInfo": False, "pageNumber": page_no, "pageSize": 20,
             "groupName": "在售", "groupId": "", "defaultGroup": True,
             "userId": myid}
    res2, cookies2, ret2 = mtop_request(
        cookie_str, PERSONAL_ITEM_LIST_API, pdata,
        extra_params={"spm_cnt": "a21ybx.im.0.0"}, timeout=timeout)
    out["cookies"] = cookies2 or cookies
    if res2 is not None and ret2.startswith("SUCCESS::"):
        d = res2.get("data") or {}
        out["has_more"] = bool(d.get("hasMore"))
        for card in d.get("cardList") or []:
            cd = (card or {}).get("cardData") or {}
            if not cd:
                continue
            pi = cd.get("priceInfo") or {}
            pt = f"{pi.get('preText', '') or ''}{pi.get('price', '') or ''}"
            st = str(cd.get("itemStatus") or "")
            out["items"].append({
                "item_id": str(cd.get("id") or ""),
                "title": str(cd.get("title") or ""),
                "price_text": pt, "price_min": parse_price_text(pt),
                "image_url": str((cd.get("picInfo") or {}).get("url") or ""),
                "item_status": st,
                "status_desc": "在卖" if st in ("0", "") else "售出",
                "quantity": None, "skus": [],
            })
        out["ok"] = True
        return out
    out["error"] = f"{seller_err}；个人版兜底: {ret2 or '失败'}"
    return out


def fetch_item_detail(cookie_str, item_id, timeout=20):
    """卖家后台商品编辑详情 → 商品摘要（标题/描述/价格/图片/类目）。

    只对「自己是卖家」的商品成功；买家视角的商品返回 FAIL_BIZ_USER_NOT_AUTH。
    返回 {ok, item_id, title, price, description, images, cat_name,
          item_status, quantity, error, cookies}。
    """
    out = {"ok": False, "item_id": str(item_id), "title": "", "price": None,
           "description": "", "images": [], "cat_name": "", "item_status": "",
           "quantity": None, "error": "", "cookies": cookie_str}
    res, cookies, ret = mtop_request(
        cookie_str, EDIT_DETAIL_API, {"itemId": str(item_id)},
        extra_params=dict(SELLER_EXTRA_PARAMS),
        extra_headers=dict(SELLER_EXTRA_HEADERS),
        origin=SELLER_ORIGIN, referer=SELLER_REFERER, timeout=timeout)
    out["cookies"] = cookies
    if res is None:
        out["error"] = ret or "请求失败"
        return out
    if not ret.startswith("SUCCESS::"):
        out["error"] = ret or "调用失败"
        return out
    data = res.get("data") or {}
    text_dto = data.get("itemTextDTO")
    texts = [t.strip() for t in rich_text_texts(
        text_dto.get("richTextDesc") if isinstance(text_dto, dict) else "")
        if t and t.strip()]
    price = None
    try:
        cents = (data.get("itemPriceDTO") or {}).get("priceInCent")
        if cents not in (None, ""):
            price = round(int(cents) / 100, 2)
    except Exception:
        pass
    images = [im.get("url") for im in (data.get("imageInfoDOList") or [])
              if isinstance(im, dict) and im.get("url")]
    out.update(ok=True,
               title=texts[0] if texts else "",
               description="\n".join(texts[1:]),
               price=price, images=images,
               cat_name=((data.get("itemCatDTO") or {}).get("catName") or ""),
               item_status=str(data.get("itemStatus") or ""),
               quantity=data.get("quantity"))
    return out


# ---------------------------------------------------------------- 消息解析

def normalize_uid(x):
    """去掉 @goofish 后缀与空白。"""
    s = str(x or "").strip()
    if s.endswith("@goofish"):
        s = s[: -len("@goofish")]
    return s


def load_content_json(raw):
    """内容载荷字符串（明文 JSON 或 base64 JSON）→ dict；失败 None。"""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    try:
        obj = json.loads(base64.b64decode(raw).decode("utf-8"))
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    return None


_CONTENT_KEYS = ("text", "image", "picUrl", "audio")


def looks_like_content(obj):
    return isinstance(obj, dict) and (
        "contentType" in obj or any(k in obj for k in _CONTENT_KEYS))


def decode_first_content(candidates):
    for cand in candidates:
        decoded = load_content_json(cand)
        if looks_like_content(decoded):
            return decoded
    return None


def _extract_text(t):
    if isinstance(t, str):
        return t
    if isinstance(t, dict):
        return str(t.get("text", ""))
    return str(t or "")


def _extract_image_urls(decoded):
    urls = []
    img = decoded.get("image")
    if isinstance(img, dict):
        for pic in img.get("pics") or []:
            if isinstance(pic, dict) and pic.get("url"):
                urls.append(str(pic["url"]))
    if decoded.get("picUrl"):
        urls.append(str(decoded["picUrl"]))
    return urls


def interpret_content(decoded):
    """内容 dict → (text, image_urls, type)；type ∈ text|image|''。"""
    if not isinstance(decoded, dict):
        return "", [], ""
    ct = decoded.get("contentType", 0)
    if ct == 1 and "text" in decoded:
        return _extract_text(decoded["text"]), [], "text"
    if ct == 2 and "image" in decoded:
        return "", _extract_image_urls(decoded), "image"
    if ct == 3 and "audio" in decoded:
        return "[语音消息]", [], "text"
    if "text" in decoded:
        return _extract_text(decoded["text"]), [], "text"
    if decoded.get("picUrl"):
        return "", [str(decoded["picUrl"])], "image"
    return "", [], ""


def decode_sync_data(sync_data):
    """同步包单条 data → 消息 dict；系统消息（含 chatType）或失败 → None。"""
    if not isinstance(sync_data, dict) or "data" not in sync_data:
        return None
    raw = sync_data["data"]
    if not isinstance(raw, str):
        return None
    try:
        padded = raw + "=" * (-len(raw) % 4)
        decoded_bytes = base64.b64decode(padded)
    except Exception:
        return None
    try:
        parsed = json.loads(decoded_bytes.decode("utf-8"))
    except Exception:
        try:
            parsed = MsgPack(decoded_bytes).decode()
        except Exception:
            return None
    if not isinstance(parsed, dict):
        return None
    if "chatType" in parsed:      # 系统消息
        return None
    return parsed


def parse_session_summary(sync_data, myid=""):
    """/s/vulcan 会话摘要项 → 会话回填信息；普通消息项 → None。

    首连时 ackDiff 推回的是会话级摘要（chatType 项）：sessionId、对家用户、
    关联商品的 itemId/itemTitle/orderId、创建与最后活跃时间。没有消息正文，
    但足够把存量会话铺进列表（可直接人工回复，新消息起实时记录）。
    """
    if not isinstance(sync_data, dict) or "data" not in sync_data:
        return None
    raw = sync_data["data"]
    if not isinstance(raw, str):
        return None
    try:
        padded = raw + "=" * (-len(raw) % 4)
        j = json.loads(base64.b64decode(padded).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(j, dict) or "chatType" not in j:
        return None
    op = j.get("operation") or {}
    si = op.get("sessionInfo") or {}
    sid = str(si.get("sessionId") or j.get("sessionId") or "")
    if not sid:
        return None
    ext = si.get("extensions") or {}
    owner = str(ext.get("ownerUserId") or "")
    other = str(ext.get("extUserId") or "")
    myid_s = str(myid or "")
    # 对家 =  extensions 里不是我的那个用户
    peer = other if owner == myid_s else (owner if other == myid_s else (other or owner))
    arouse = (((op.get("content") or {}).get("sessionArouse") or {})
              .get("sessionArouseInfo") or {})
    return {"chat_id": sid, "peer_id": peer or None,
            "item_id": str(ext.get("itemId") or "") or None,
            "item_title": str(ext.get("itemTitle") or "") or None,
            "order_id": str(ext.get("orderId") or "") or None,
            "create_ms": si.get("createTime") or 0,
            "arouse_ms": arouse.get("arouseTimeStamp") or 0}


def _decode_meta(v):
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v.strip():
        try:
            obj = json.loads(v)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}
    return {}


def extract_push_ids(message):
    """推送元数据里的服务端消息 ID（去重用），可能多个，按优先级。"""
    envelope = message.get("1")
    meta = envelope.get("10") if isinstance(envelope, dict) else None
    ids = []
    for m in (meta if isinstance(meta, dict) else {}, message.get("4")):
        if not isinstance(m, dict):
            continue
        for key in ("bizTag", "extJson"):
            mid = _decode_meta(m.get(key)).get("messageId")
            if mid:
                ids.append(str(mid))
    if isinstance(envelope, dict) and envelope.get("3"):
        ids.append(str(envelope["3"]))
    out = []
    for i in ids:
        if i and i not in out:
            out.append(i)
    return tuple(out)


def is_system_tip(message):
    """平台营销/运营提示（extJson.msgArg1 == "MsgTips"）：不回复、不计数。"""
    try:
        inner = message.get("1")
        meta = inner.get("10") if isinstance(inner, dict) else None
        ext = _decode_meta(meta.get("extJson")) if isinstance(meta, dict) else {}
        return ext.get("msgArg1") == "MsgTips"
    except Exception:
        return False


def is_sync_package(message_data):
    try:
        return bool(message_data.get("body", {}).get("syncPushPackage", {})
                    .get("data"))
    except Exception:
        return False


def extract_item_id(message):
    """从 reminderUrl / bizTag / extJson 提取会话关联的闲鱼商品 ID。"""
    try:
        m1 = message.get("1") or {}
        m10 = m1.get("10") or {}
        url = str(m10.get("reminderUrl") or "")
        if "itemId=" in url:
            item = url.split("itemId=")[1].split("&")[0]
            if item:
                return item
        for key in ("bizTag", "extJson"):
            item = _decode_meta(m10.get(key)).get("itemId")
            if item:
                return str(item)
    except Exception:
        pass
    return ""


def parse_chat_message(message, myid=""):
    """原始推送消息 → 统一结构；无法识别 → None。

    返回 dict：
      chat_id / sender_id / sender_nick / text / images / msg_type
      (text|image|card|voice) / item_id / ts_ms / is_self / is_robot / is_tip
      / dedup_ids
    """
    try:
        m1 = message.get("1")
        if not isinstance(m1, dict):
            return None
        m10 = m1.get("10") if isinstance(m1.get("10"), dict) else {}
        chat_id = str(m1.get("2", "") or "").split("@")[0]
        if not chat_id:
            return None
        sender_id = normalize_uid(m10.get("senderUserId")) or ""
        nick = m10.get("senderNick") or m10.get("reminderTitle") or ""
        ts = m1.get("5") or 0
        item_id = extract_item_id(message)
        is_self = bool(myid) and sender_id == normalize_uid(myid)
        is_robot = sender_id in ROBOT_USER_IDS
        is_tip = is_system_tip(message)
        base = {"chat_id": chat_id, "sender_id": sender_id, "sender_nick": str(nick),
                "item_id": item_id, "ts_ms": int(ts or 0), "is_self": is_self,
                "is_robot": is_robot, "is_tip": is_tip,
                "dedup_ids": extract_push_ids(message)}

        reminder = m10.get("reminderContent")
        if reminder is not None and str(reminder) != "":
            m6 = m1.get("6") if isinstance(m1.get("6"), dict) else {}
            m63 = m6.get("3") if isinstance(m6.get("3"), dict) else {}
            decoded = decode_first_content([m63.get("5", ""), m63.get("1", "")])
            if decoded is not None:
                text, images, typ = interpret_content(decoded)
            else:
                text, images, typ = str(reminder), [], "text"
            if typ == "image" and images:
                text = "\n".join(images)
                typ = "image"
            if not text:
                text = str(reminder)
            if text == "[语音消息]":
                typ = "voice"
            base.update(text=text, images=images, msg_type=typ or "text")
            return base

        # 无 reminderContent → 交易/系统卡片（[我已拍下，待付款] 等）
        m6 = m1.get("6") if isinstance(m1.get("6"), dict) else {}
        m63 = m6.get("3") if isinstance(m6.get("3"), dict) else {}
        card_text = str(m63.get("2") or "")
        if not card_text:
            decoded = decode_first_content([m63.get("5", ""), m63.get("1", "")])
            if decoded is not None:
                card_text = interpret_content(decoded)[0] or ""
        if not card_text and not m63:
            return None
        sender_raw = (m1.get("1") or {}).get("1", "") if isinstance(m1.get("1"), dict) else ""
        if not sender_id:
            sender_id = normalize_uid(sender_raw)
            base["sender_id"] = sender_id
            base["is_self"] = bool(myid) and sender_id == normalize_uid(myid)
        base.update(text=card_text or "[卡片消息]", images=[], msg_type="card")
        return base
    except Exception:
        return None


# ---------------------------------------------------------------- LWP 帧构造

def build_reg_frame(token, device_id):
    return {"lwp": "/reg", "headers": {
        "cache-header": "app-key token ua wv", "app-key": IM_APP_KEY,
        "token": token, "ua": UA, "dt": "j", "wv": "im:3,au:3,sy:6",
        "sync": "0,0;0;0;", "did": device_id, "mid": generate_mid()}}


def build_ackdiff_frame():
    now_ms = int(time.time() * 1000)
    return {"lwp": "/r/SyncStatus/ackDiff", "headers": {"mid": generate_mid()},
            "body": [{"pipeline": "sync", "tooLong2Tag": "PNM,1",
                      "channel": "sync", "topic": "sync", "highPts": 0,
                      "pts": now_ms * 1000, "seq": 0, "timestamp": now_ms}]}


def build_heartbeat():
    return {"lwp": "/!", "headers": {"mid": generate_mid()}}


def build_ack(message_data):
    """每条推送都要回 ACK，否则服务器会断开连接。"""
    headers = (message_data or {}).get("headers") or {}
    ack = {"code": 200, "headers": {
        "mid": str(headers.get("mid") or generate_mid()),
        "sid": str(headers.get("sid") or "")}}
    for key in ("app-key", "ua", "dt"):
        if key in headers:
            ack["headers"][key] = headers[key]
    return ack


def build_send_text_frame(chat_id, to_user_id, myid, content):
    """文本消息帧：content 双层包装（101 custom → base64 → {"contentType":1,...}）。"""
    inner = {"contentType": 1, "text": {"text": content}}
    data_b64 = base64.b64encode(
        json.dumps(inner, ensure_ascii=False).encode("utf-8")).decode("ascii")
    return {"lwp": "/r/MessageSend/sendByReceiverScope",
            "headers": {"mid": generate_mid()},
            "body": [
                {"uuid": generate_uuid(), "cid": f"{chat_id}@goofish",
                 "conversationType": 1,
                 "content": {"contentType": 101,
                             "custom": {"type": 1, "data": data_b64}},
                 "redPointPolicy": 0, "extension": {"extJson": "{}"},
                 "ctx": {"appVersion": "1.0", "platform": "web"},
                 "mtags": {}, "msgReadStatusSetting": 1},
                {"actualReceivers": [f"{to_user_id}@goofish",
                                     f"{myid}@goofish"]}]}