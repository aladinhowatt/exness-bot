#!/usr/bin/env python3
"""
บอทเทรด Exness ผ่าน Exness API (ไม่ต้องใช้ MT5) — กลยุทธ์ MA Crossover
-----------------------------------------------------------------------
ใช้ได้ทั้ง Windows / Mac / Linux

ติดตั้ง:
    pip install requests cryptography

ตั้งค่า: สร้างไฟล์ exness_config.env ไว้โฟลเดอร์เดียวกับสคริปต์ แล้วใส่

    EXN_API_KEY=exnsk_xxxxxxxxxxxx
    EXN_PRIVATE_KEY=<private key 128 ตัวอักษร hex ที่ได้ตอนสร้าง key>
    EXN_ACCOUNT_ID=<เลขบัญชีเทรด>
    EXN_DISCOVERY_BASE_URL=https://<Gateway URL จาก DNS widget ในหน้า Key Management>

วิธีใช้ (ทำตามลำดับ):
    python exness_api_bot.py --check     # 1) ทดสอบการเชื่อมต่อ ดึงบัญชี/ออเดอร์/กราฟ (ไม่เทรด)
    python exness_api_bot.py             # 2) รันบอทแบบ DRY RUN — แค่แจ้งสัญญาณ ไม่ส่งออเดอร์จริง
    python exness_api_bot.py --live      # 3) ส่งออเดอร์จริง (ทำเมื่อมั่นใจแล้วเท่านั้น)

ห้ามแชร์ไฟล์ exness_config.env หรือ private key ให้ใคร
"""

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit

import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

# ============================ ตั้งค่ากลยุทธ์ ============================
INSTRUMENT = "BTCUSD"      # ชื่อสัญลักษณ์ตามที่บัญชีใช้ (บัญชี Standard อาจเป็น BTCUSDm — เช็กด้วย --check)
TIMEFRAME = "H1"           # timeframe ที่ใช้หาจังหวะเข้า
TF_MINUTES = 60            # ต้องตรงกับ TIMEFRAME
FAST_MA = 20
SLOW_MA = 50
VOLUME = "0.01"            # ขนาด lot (BTCUSD 0.01 lot = 0.01 BTC)

# ค่าเฉพาะสินทรัพย์: PIP = หน่วยราคาที่ใช้นับ, CONTRACT = ขนาดสัญญาต่อ 1 lot, SPREAD = spread เฉลี่ย (หน่วย PIP)
PRESETS = {
    "EURUSD": {"PIP": 0.0001, "CONTRACT": 100_000, "SPREAD": 1.0},
    "GBPUSD": {"PIP": 0.0001, "CONTRACT": 100_000, "SPREAD": 1.2},
    "USDJPY": {"PIP": 0.01,   "CONTRACT": 100_000, "SPREAD": 1.2},   # กำไรเป็น JPY
    "XAUUSD": {"PIP": 0.1,    "CONTRACT": 100,     "SPREAD": 2.0},
    "BTCUSD": {"PIP": 1.0,    "CONTRACT": 1,       "SPREAD": 20.0},  # PIP = $1
    "ETHUSD": {"PIP": 0.1,    "CONTRACT": 1,       "SPREAD": 15.0},
}
_preset = PRESETS.get(re.sub(r"[a-z]+$", "", INSTRUMENT).upper(), PRESETS["EURUSD"])
PIP, CONTRACT, DEFAULT_SPREAD = _preset["PIP"], _preset["CONTRACT"], _preset["SPREAD"]

# SL/TP ตั้งที่เซิร์ฟเวอร์ Exness ตอนเปิดออเดอร์ (บอทดับก็ยังทำงาน)
SL_MODE = "atr"            # "atr" = ระยะตามความผันผวน (เหมาะกับ BTC) / "pips" = ระยะคงที่
ATR_PERIOD = 14
SL_ATR = 2.0               # SL = 2 x ATR
TP_ATR = 4.0               # TP = 4 x ATR
SL_PIPS = 30               # ใช้เมื่อ SL_MODE = "pips"
TP_PIPS = 60
# --- ตัวกรองเทรนด์ ---
USE_TREND_FILTER = True    # Buy เฉพาะตอนเทรนด์ใหญ่ขึ้น / Sell เฉพาะตอนเทรนด์ใหญ่ลง
TREND_TIMEFRAME = "D1"     # timeframe ใหญ่ที่ใช้ดูเทรนด์
TREND_TF_MINUTES = 1440
TREND_EMA = 50             # ราคาปิด D1 เหนือ EMA50 = ขาขึ้น / ใต้ = ขาลง
USE_ADX_FILTER = True      # ไม่เข้าเทรดตอนตลาดออกข้าง
ADX_PERIOD = 14            # ADX คำนวณบน TIMEFRAME หลัก
ADX_MIN = 20               # ADX ต่ำกว่านี้ = ไม่มีเทรนด์ → ไม่เข้า
MAX_DRAWDOWN = 0.05        # equity ลด 5% จากตอนเริ่ม → ปิดทุกออเดอร์แล้วหยุด
CHECK_EVERY_SEC = 20
CONFIG_FILE = "exness_config.env"
# ======================================================================

EMPTY_BODY_HASH = "47DEQpj8HBSa-_TImW-5JCeuQeRkm5NMpJWZG3hSuFU"


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


# ----------------------------- config / key -----------------------------
def load_config():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), CONFIG_FILE)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    missing = [k for k in ("EXN_API_KEY", "EXN_PRIVATE_KEY", "EXN_ACCOUNT_ID",
                           "EXN_DISCOVERY_BASE_URL") if not os.environ.get(k)]
    if missing:
        sys.exit(f"ยังไม่ได้ตั้งค่า: {', '.join(missing)} (ใส่ในไฟล์ {CONFIG_FILE})")


def load_private_key(text: str) -> Ed25519PrivateKey:
    text = text.strip()
    if text.startswith("-----BEGIN"):
        key = serialization.load_pem_private_key(text.encode(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("private key ต้องเป็น Ed25519")
        return key
    if not re.fullmatch(r"[0-9a-fA-F]{128}", text):
        raise ValueError("private key ต้องเป็น hex 128 ตัวอักษร (หรือ PEM)")
    raw = bytes.fromhex(text)
    key = Ed25519PrivateKey.from_private_bytes(raw[:32])
    pub = key.public_key().public_bytes(serialization.Encoding.Raw,
                                        serialization.PublicFormat.Raw)
    if pub != raw[32:]:
        raise ValueError("private key ไม่ถูกต้อง (public key ไม่ตรงกับ seed)")
    return key


def bare_origin(url: str) -> str:
    url = re.sub(r"^https?:/*", "", url.strip(), flags=re.I)   # รับได้ทั้ง api.x.com / https:api.x.com
    p = urlsplit("https://" + url)
    if p.scheme != "https" or not p.hostname:
        raise ValueError(f"URL ต้องเป็น https: {url}")
    return f"https://{p.netloc}"


# ----------------------------- API client ------------------------------
class ExnessError(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


class ExnessClient:
    def __init__(self, api_key, private_key, account_id, gateway):
        self.api_key = api_key
        self.key = private_key
        self.account_id = account_id
        self.gateway = bare_origin(gateway)
        self.base = None
        self.session = requests.Session()

    def _headers(self, method, path, body: bytes, idem: str):
        ts = int(time.time() * 1000)
        payload = json.dumps({
            "api_key": self.api_key,
            "idempotency_key": idem,
            "timestamp": ts,
            "sign_version": 1,
            "method": method,
            "path": path,
            "body_hash": b64url(hashlib.sha256(body).digest()) if body else EMPTY_BODY_HASH,
        }, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        h = {
            "EXN-API-KEY": self.api_key,
            "EXN-IDEMPOTENCY-KEY": idem,
            "EXN-TIMESTAMP": str(ts),
            "EXN-SIGN-VERSION": "1",
            "EXN-DATA": b64url(payload),
            "EXN-SIGN": b64url(self.key.sign(payload)),
        }
        if body:
            h["Content-Type"] = "application/json"
        return h

    MIN_INTERVAL = 0.6          # วินาทีขั้นต่ำระหว่างคำขอ กันโดน rate limit
    RETRY_STATUS = (429, 500, 502, 503, 504)

    def request(self, method, path, query=None, body=None, base=None, tries=6):
        if query:
            path = f"{path}?{urlencode(query)}"
        body_bytes = json.dumps(body, separators=(",", ":")).encode() if body is not None else b""
        # ใช้ idempotency key เดิมทุกครั้งที่ลองใหม่ → ไม่มีทางเปิดออเดอร์ซ้ำ
        idem = "" if method == "GET" else f"bot-{int(time.time()*1000)}-{uuid.uuid4().hex[:10]}"
        url = (base or self.base) + path
        for k in range(tries):
            wait = self.MIN_INTERVAL - (time.time() - getattr(self, "_last_call", 0))
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.time()
            r = self.session.request(method, url, data=body_bytes or None,
                                     headers=self._headers(method, path, body_bytes, idem),
                                     timeout=20, allow_redirects=False)
            if r.status_code in self.RETRY_STATUS and k < tries - 1:
                delay = 2 ** (k + 1)
                log(f"HTTP {r.status_code} ({path.split('?')[0].rsplit('/', 1)[-1]}) — รอ {delay} วินาทีแล้วลองใหม่")
                time.sleep(delay)
                continue
            if r.status_code >= 300:
                raise ExnessError(f"{method} {path.split('?')[0]} → HTTP {r.status_code}: {r.text[:500]}",
                                  r.status_code)
            return r.json() if r.content else {}

    # --- endpoints ---
    def discover(self):
        res = self.request("GET", "/v1/trading/access-point",
                           {"account_id": self.account_id}, base=self.gateway)
        ap = res.get("access_point")
        if not ap:
            raise ExnessError(f"discovery ไม่คืน access_point: {res}")
        self.base = bare_origin(ap)
        return self.base

    def account(self):
        return self.request("GET", f"/v1/configuration/accounts/{self.account_id}/account")

    def snapshot(self):
        return self.request("GET", f"/v1/trading/accounts/{self.account_id}/snapshot")

    def candles(self, instrument, timeframe, bars, tf_minutes=None):
        """ดึง N แท่งล่าสุด (count ติดลบ = ย้อนหลังจาก from) ถ้าไม่ได้จะใช้ช่วงเวลาแทน"""
        path = f"/v1/market-data/accounts/{self.account_id}/candles"
        now = datetime.now(timezone.utc).replace(microsecond=0)
        try:
            return self.request("GET", path, {"instrument": instrument, "timeframe": timeframe,
                                              "from": now.isoformat(), "count": -bars,
                                              "price_type": "bid"})
        except ExnessError as e:
            if e.status != 400:          # ใช้วิธีสำรองเฉพาะเมื่อ API ไม่รับรูปแบบ count
                raise
            start = now - timedelta(minutes=(tf_minutes or TF_MINUTES) * bars * 2)
            return self.request("GET", path, {"instrument": instrument, "timeframe": timeframe,
                                              "from": start.isoformat(), "to": now.isoformat(),
                                              "price_type": "bid"})

    def conditions(self, instrument):
        return self.request("GET", f"/v1/configuration/accounts/{self.account_id}"
                                   f"/instruments/{instrument}/conditions")

    def open_position(self, instrument, side, volume, sl=None, tp=None, digits=5):
        body = {"instrument": instrument, "side": side, "volume": volume, "comment": "ma_bot"}
        if sl is not None:
            body["stop_loss_price"] = f"{sl:.{digits}f}"
        if tp is not None:
            body["take_profit_price"] = f"{tp:.{digits}f}"
        return self.request("POST", f"/v1/trading/accounts/{self.account_id}/positions", body=body)

    def close_position(self, position_id):
        return self.request("DELETE",
                            f"/v1/trading/accounts/{self.account_id}/positions/{position_id}")

    def operation(self, op_id):
        return self.request("GET", f"/v1/trading/accounts/{self.account_id}/operations/{op_id}")

    def wait_operation(self, ack, timeout=15):
        op_id = ack.get("operation_id")
        if not op_id:
            return ack
        end = time.time() + timeout
        while time.time() < end:
            st = self.operation(op_id)
            if st.get("status") in ("confirmed", "rejected", "failed"):
                return st
            time.sleep(1)
        return {"status": "timeout", "operation_id": op_id}


# ------------------------- response parsing ---------------------------
def pick(d, *names):
    for n in names:
        if isinstance(d, dict) and d.get(n) is not None:
            return d[n]
    return None


def find_key(obj, key):
    """ค้นหา key ในโครงสร้าง JSON ซ้อนกันได้"""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            found = find_key(v, key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = find_key(v, key)
            if found is not None:
                return found
    return None


def first_list_of_dicts(obj):
    if isinstance(obj, list) and (not obj or isinstance(obj[0], dict)):
        return obj
    if isinstance(obj, dict):
        for k in ("candles", "data", "items", "results"):
            if isinstance(obj.get(k), list):
                return obj[k]
        for v in obj.values():
            lst = first_list_of_dicts(v)
            if lst is not None:
                return lst
    return None


def parse_closes(resp):
    rows = first_list_of_dicts(resp) or []
    closes = []
    for c in rows:
        val = pick(c, "close", "c")
        if val is None:
            for side in ("bid", "ask", "mid"):
                if isinstance(c.get(side), dict):
                    val = pick(c[side], "close", "c")
                    break
        if val is not None:
            closes.append((str(pick(c, "time", "timestamp", "t", "open_time") or ""), float(val)))
    return closes


def parse_positions(snap, instrument):
    out = []
    for p in find_key(snap, "positions") or []:
        inst = str(pick(p, "instrument", "symbol") or "")
        if inst.upper() != instrument.upper():
            continue
        side = str(pick(p, "side", "type", "direction") or "").lower()
        out.append({
            "id": pick(p, "position_id", "id", "ticket"),
            "side": "buy" if ("buy" in side or "long" in side) else "sell",
            "open_price": float(pick(p, "open_price", "price_open", "entry_price", "price") or 0),
            "raw": p,
        })
    return out


def parse_equity(snap):
    eq = find_key(snap, "equity")
    try:
        return float(eq)
    except (TypeError, ValueError):
        return None


def sma(values, n):
    return sum(values[-n:]) / n


def ma_signal(closes):
    if len(closes) < SLOW_MA + 2:
        return None
    f_now, s_now = sma(closes, FAST_MA), sma(closes, SLOW_MA)
    f_prev, s_prev = sma(closes[:-1], FAST_MA), sma(closes[:-1], SLOW_MA)
    if f_prev <= s_prev and f_now > s_now:
        return "buy"
    if f_prev >= s_prev and f_now < s_now:
        return "sell"
    return None


def parse_ohlc(resp):
    """คืน [(time, open, high, low, close)] เรียงจากเก่าไปใหม่"""
    out = []
    for c in first_list_of_dicts(resp) or []:
        src = c if c.get("close") is not None else next(
            (c[s] for s in ("bid", "mid", "ask") if isinstance(c.get(s), dict)), c)
        try:
            out.append((
                datetime.fromisoformat(str(pick(c, "time", "timestamp", "t")).replace("Z", "+00:00")),
                float(pick(src, "open", "o")), float(pick(src, "high", "h")),
                float(pick(src, "low", "l")), float(pick(src, "close", "c")),
            ))
        except (TypeError, ValueError):
            continue
    return sorted(out, key=lambda b: b[0])


def closed_only(bars, tf_minutes):
    now = datetime.now(timezone.utc)
    return [b for b in bars if b[0] + timedelta(minutes=tf_minutes) <= now]


def ema_series(values, n):
    out, e, k = [], None, 2 / (n + 1)
    for i, v in enumerate(values):
        if i < n - 1:
            out.append(None)
        elif i == n - 1:
            e = sum(values[:n]) / n
            out.append(e)
        else:
            e = v * k + e * (1 - k)
            out.append(e)
    return out


def atr_series(highs, lows, closes, n=14):
    """ATR แบบ Wilder"""
    out = [None] * len(closes)
    tr = [None] + [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
                   for i in range(1, len(closes))]
    if len(closes) <= n:
        return out
    a = sum(tr[1:n + 1]) / n
    out[n] = a
    for i in range(n + 1, len(closes)):
        a = (a * (n - 1) + tr[i]) / n
        out[i] = a
    return out


def sltp_distance(atr_val):
    """คืน (ระยะ SL, ระยะ TP) เป็นหน่วยราคา"""
    if SL_MODE == "atr":
        if not atr_val:
            return None, None
        return SL_ATR * atr_val, TP_ATR * atr_val
    return SL_PIPS * PIP, TP_PIPS * PIP


def adx_series(highs, lows, closes, n=14):
    """ADX แบบ Wilder — คืน list ยาวเท่าข้อมูล (None ช่วงที่ยังคำนวณไม่ได้)"""
    size = len(closes)
    out = [None] * size
    if size < 2 * n + 1:
        return out
    tr, pdm, mdm = [], [], []
    for i in range(1, size):
        up, dn = highs[i] - highs[i - 1], lows[i - 1] - lows[i]
        pdm.append(up if up > dn and up > 0 else 0.0)
        mdm.append(dn if dn > up and dn > 0 else 0.0)
        tr.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    s_tr, s_p, s_m = sum(tr[:n]), sum(pdm[:n]), sum(mdm[:n])
    dxs, adx = [], None
    for j in range(n - 1, len(tr)):
        if j >= n:
            s_tr = s_tr - s_tr / n + tr[j]
            s_p = s_p - s_p / n + pdm[j]
            s_m = s_m - s_m / n + mdm[j]
        pdi = 100 * s_p / s_tr if s_tr else 0
        mdi = 100 * s_m / s_tr if s_tr else 0
        dx = 100 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) else 0
        dxs.append(dx)
        if len(dxs) == n:
            adx = sum(dxs) / n
        elif len(dxs) > n:
            adx = (adx * (n - 1) + dx) / n
        if adx is not None:
            out[j + 1] = adx
    return out


def trend_from_closes(closes):
    """'up' / 'down' / None จากราคาปิดล่าสุดเทียบ EMA"""
    if len(closes) < TREND_EMA:
        return None
    e = ema_series(closes, TREND_EMA)[-1]
    return "up" if closes[-1] > e else "down" if closes[-1] < e else None


def filter_check(signal, trend, adx_val, use_trend=None, use_adx=None):
    """คืน (อนุญาตไหม, เหตุผล)"""
    use_trend = USE_TREND_FILTER if use_trend is None else use_trend
    use_adx = USE_ADX_FILTER if use_adx is None else use_adx
    if use_trend:
        if trend is None:
            return False, "ข้อมูลเทรนด์ไม่พอ"
        if (signal == "buy") != (trend == "up"):
            return False, f"สวนเทรนด์ {TREND_TIMEFRAME} ({trend})"
    if use_adx:
        if adx_val is None:
            return False, "ข้อมูล ADX ไม่พอ"
        if adx_val < ADX_MIN:
            return False, f"ADX {adx_val:.1f} < {ADX_MIN} (ตลาดออกข้าง)"
    return True, "ผ่าน"


def market_filters(cli, main_bars):
    """คืน (trend, adx) ปัจจุบัน จากแท่งที่ปิดแล้ว"""
    trend = None
    if USE_TREND_FILTER:
        tb = closed_only(parse_ohlc(cli.candles(INSTRUMENT, TREND_TIMEFRAME, TREND_EMA + 100,
                                                TREND_TF_MINUTES)), TREND_TF_MINUTES)
        trend = trend_from_closes([b[4] for b in tb])
    adx_val = None
    if main_bars:
        adx_val = adx_series([b[2] for b in main_bars], [b[3] for b in main_bars],
                             [b[4] for b in main_bars], ADX_PERIOD)[-1]
    return trend, adx_val


# ------------------------------ modes ---------------------------------
def show(title, obj, limit=1500):
    text = json.dumps(obj, indent=2, ensure_ascii=False)
    print(f"\n===== {title} =====\n{text[:limit]}{' ...(ตัด)' if len(text) > limit else ''}")


def run_check(cli):
    steps = [
        ("บัญชี", cli.account),
        ("Snapshot (ออเดอร์/โพซิชันปัจจุบัน)", cli.snapshot),
        (f"เงื่อนไข {INSTRUMENT}", lambda: cli.conditions(INSTRUMENT)),
        (f"กราฟ {INSTRUMENT} {TIMEFRAME}", lambda: cli.candles(INSTRUMENT, TIMEFRAME, 100)),
    ]
    results = {}
    for title, fn in steps:
        try:
            results[title] = fn()
            show(title, results[title])
        except ExnessError as e:
            print(f"\n===== {title} =====\nผิดพลาด: {e}")
    snap = results.get("Snapshot (ออเดอร์/โพซิชันปัจจุบัน)")
    candles = results.get(f"กราฟ {INSTRUMENT} {TIMEFRAME}")
    print("\n===== สรุปการอ่านข้อมูล =====")
    if snap is not None:
        print(f"Equity ที่อ่านได้ : {parse_equity(snap)}")
        print(f"โพซิชัน {INSTRUMENT}: {len(parse_positions(snap, INSTRUMENT))}")
    if candles is not None:
        closes = parse_closes(candles)
        print(f"จำนวนแท่งเทียน   : {len(closes)}" + (f" (ล่าสุด {closes[-1]})" if closes else ""))
        if not closes:
            print("อ่านราคาปิดไม่ได้ — ส่งผลลัพธ์ส่วน 'กราฟ' ด้านบนมาให้ปรับโค้ด")
    try:
        main_bars = closed_only(parse_ohlc(cli.candles(INSTRUMENT, TIMEFRAME, 150)), TF_MINUTES)
        trend, adx_val = market_filters(cli, main_bars)
        print(f"เทรนด์ {TREND_TIMEFRAME} (EMA{TREND_EMA}) : {trend}")
        print(f"ADX{ADX_PERIOD} ({TIMEFRAME})      : {adx_val and round(adx_val, 1)}")
        for sig in ("buy", "sell"):
            print(f"ถ้ามีสัญญาณ {sig.upper():4}       : {filter_check(sig, trend, adx_val)[1]}")
    except ExnessError as e:
        print(f"ตัวกรองเทรนด์ผิดพลาด: {e}")


def run_bot(cli, live):
    mode = "LIVE (ส่งออเดอร์จริง)" if live else "DRY RUN (ไม่ส่งออเดอร์)"
    log(f"เริ่มบอท {INSTRUMENT} {TIMEFRAME} MA{FAST_MA}/{SLOW_MA} | โหมด {mode} | Ctrl+C เพื่อหยุด")
    log(f"ตัวกรอง: เทรนด์ {TREND_TIMEFRAME} EMA{TREND_EMA} = {'เปิด' if USE_TREND_FILTER else 'ปิด'} | "
        f"ADX>={ADX_MIN} = {'เปิด' if USE_ADX_FILTER else 'ปิด'}")

    start_equity = parse_equity(cli.snapshot())
    if not start_equity:
        log(f"Equity = {start_equity} — บัญชียังไม่มีเงิน ระบบหยุดเมื่อขาดทุนเกินกำหนดจะไม่ทำงาน")
    try:
        digits = int(find_key(cli.conditions(INSTRUMENT), "point_digits") or 5)
    except (ExnessError, ValueError, TypeError):
        digits = 5
    sl_txt = f"SL {SL_ATR}xATR / TP {TP_ATR}xATR" if SL_MODE == "atr" else f"SL {SL_PIPS} / TP {TP_PIPS} pips"
    log(f"ทศนิยมราคา {INSTRUMENT}: {digits} หลัก | {sl_txt} (ตั้งที่เซิร์ฟเวอร์)")
    last_bar = None

    def act(desc, fn):
        if not live:
            log(f"[DRY RUN] {desc}")
            return
        try:
            res = cli.wait_operation(fn())
            log(f"{desc} → {res.get('status')} {res.get('error_code') or ''}")
        except ExnessError as e:
            log(f"{desc} ล้มเหลว: {e}")

    while True:
        try:
            snap = cli.snapshot()
            positions = parse_positions(snap, INSTRUMENT)
            equity = parse_equity(snap)

            if start_equity and equity is not None and equity < start_equity * (1 - MAX_DRAWDOWN):
                log(f"Equity ลดลงเกิน {MAX_DRAWDOWN:.0%} ({start_equity:.2f} → {equity:.2f}) ปิดทั้งหมดแล้วหยุด")
                for p in positions:
                    act(f"ปิด #{p['id']}", lambda p=p: cli.close_position(p["id"]))
                return

            bars = parse_ohlc(cli.candles(INSTRUMENT, TIMEFRAME, max(SLOW_MA, ADX_PERIOD * 4, ATR_PERIOD * 4) + 60))
            closed = closed_only(bars, TF_MINUTES)
            if len(closed) < SLOW_MA + 3:
                log(f"ข้อมูลกราฟไม่พอ ({len(closed)} แท่ง)")
                time.sleep(CHECK_EVERY_SEC)
                continue
            price = bars[-1][4]

            # สำรอง: ถ้าโพซิชันไม่มี SL/TP ฝั่งเซิร์ฟเวอร์ (เช่นเปิดเองด้วยมือ) บอทจะปิดให้
            for p in positions:
                if SL_MODE != "pips" or not p["open_price"]:
                    continue
                move = (price - p["open_price"]) / PIP * (1 if p["side"] == "buy" else -1)
                if move <= -SL_PIPS or move >= TP_PIPS:
                    act(f"ปิด #{p['id']} ({'TP' if move > 0 else 'SL'} {move:+.1f} pips)",
                        lambda p=p: cli.close_position(p["id"]))

            # สัญญาณจากแท่งที่ปิดแล้วเท่านั้น
            bar_time = closed[-1][0]
            if bar_time != last_bar:
                last_bar = bar_time
                sig = ma_signal([b[4] for b in closed])
                if sig:
                    log(f"สัญญาณ {sig.upper()} @ {price}")
                    # สัญญาณสวนทาง = ปิดของเดิมเสมอ (ตัวกรองใช้กับการเปิดใหม่เท่านั้น)
                    for p in positions:
                        if p["side"] != sig:
                            act(f"ปิด #{p['id']} (กลับทิศ)", lambda p=p: cli.close_position(p["id"]))
                    trend, adx_val = market_filters(cli, closed)
                    ok, why = filter_check(sig, trend, adx_val)
                    if not ok:
                        log(f"ไม่เปิด {sig.upper()}: {why}")
                    elif not any(p["side"] == sig for p in positions):
                        d = 1 if sig == "buy" else -1
                        atr_val = atr_series([b[2] for b in closed], [b[3] for b in closed],
                                             [b[4] for b in closed], ATR_PERIOD)[-1]
                        sl_d, tp_d = sltp_distance(atr_val)
                        if sl_d is None:
                            log("คำนวณ ATR ไม่ได้ — ไม่เปิดออเดอร์")
                        else:
                            sl, tp = price - d * sl_d, price + d * tp_d
                            act(f"เปิด {sig.upper()} {VOLUME} lot SL {sl:.{digits}f} TP {tp:.{digits}f}",
                                lambda: cli.open_position(INSTRUMENT, sig, VOLUME, sl, tp, digits))
        except ExnessError as e:
            log(f"API ผิดพลาด: {e}")
        except requests.RequestException as e:
            log(f"เครือข่ายผิดพลาด: {e}")
        time.sleep(CHECK_EVERY_SEC)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="ทดสอบการเชื่อมต่อแล้วจบ ไม่เทรด")
    ap.add_argument("--live", action="store_true", help="ส่งออเดอร์จริง")
    args = ap.parse_args()

    load_config()
    try:
        key = load_private_key(os.environ["EXN_PRIVATE_KEY"])
    except ValueError as e:
        sys.exit(str(e))
    cli = ExnessClient(os.environ["EXN_API_KEY"], key, os.environ["EXN_ACCOUNT_ID"],
                       os.environ["EXN_DISCOVERY_BASE_URL"])
    try:
        log(f"Access Point: {cli.discover()}")
        if args.check:
            run_check(cli)
        else:
            if args.live:
                ok = input("ยืนยันส่งออเดอร์ด้วยเงินจริง? พิมพ์ YES: ")
                if ok.strip() != "YES":
                    sys.exit("ยกเลิก")
            run_bot(cli, args.live)
    except ExnessError as e:
        sys.exit(f"ผิดพลาด: {e}")
    except KeyboardInterrupt:
        log("หยุดโดยผู้ใช้ — โพซิชันที่เปิดอยู่ยังคงอยู่ และมี SL/TP ที่เซิร์ฟเวอร์คุ้มครอง")


if __name__ == "__main__":
    main()
