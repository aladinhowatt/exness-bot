#!/usr/bin/env python3
"""
บอทแผนบันได 3 ขั้น + สัญญาณ Ichimoku + EMA (Exness API)
---------------------------------------------------------
แผน A (ค่าเริ่มต้น): XAUUSD
  สัญญาณ (เช็กหลังแท่ง D1 ปิด = 07:00 น. เวลาไทย):
    ราคาปิดเหนือเมฆ Ichimoku 9/26/52 และ เหนือ EMA50 → Buy | ไม่ใช่ → ไม่เข้า
  ไม้ละ: SL $30 / TP $60 (ระยะราคาเท่าเดิมทุกขั้น)
  บันได: ก้อน $30 → ชนะ $90 (0.01 lot) → ชนะ $270 (0.03) → ชนะ $810 (0.09) = สำเร็จ หยุดเอง
         แพ้ขั้นไหน → เสียก้อนนั้น เริ่มขั้น 1 ด้วยก้อนใหม่ | ก้อนหมด 10 ก้อน → หยุดเอง
  เข้าไม้ได้วันละครั้งตอนแท่ง D1 ใหม่เท่านั้น (เหมือน backtest)

แผน B: BTCUSD สองทาง ก้อน $10
    python exness_ladder_bot.py --instrument BTCUSD --side both --seed 10

ต้องมี exness_api_bot.py และ exness_config.env ในโฟลเดอร์เดียวกัน
สถานะบันไดเก็บในไฟล์ ladder_state_<คู่>_<ทิศ>_<ก้อน>_<dry|live>.json (รีสตาร์ทได้ ไม่ลืมว่าอยู่ขั้นไหน
รันหลายแผนพร้อมกันได้ เพราะแต่ละแผนใช้ไฟล์ของตัวเอง)

วิธีใช้:
    python exness_ladder_bot.py                    # DRY RUN — คำนวณจริง จำลองไม้ด้วยราคาจริง ไม่ส่งออเดอร์
    python exness_ladder_bot.py --status           # ดูสถานะบันได + ประวัติไม้
    python exness_ladder_bot.py --reset            # เริ่มรอบใหม่ (ล้างสถานะ)
    python exness_ladder_bot.py --live             # ส่งออเดอร์จริง (ถามยืนยัน)
    python exness_ladder_bot.py --live --yes --config exness_config_ladder.env   # บัญชีแยก (VPS/systemd)
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

import exness_api_bot as core

# ============================ ตั้งค่า ============================
INSTRUMENT = "XAUUSD"
SEED_USD = 30.0           # เงินต่อก้อน = ขาดทุนต่อไม้ขั้นแรก (ที่ 0.01 lot)
SEEDS = 10                # จำนวนก้อน
STEPS = 3                 # ต้องชนะติดกันกี่ไม้
RR = 2.0                  # TP = RR x SL
SIDE = "buy"              # buy / sell / both
ICHI = (9, 26, 52)        # Tenkan / Kijun / Senkou B
EMA_N = 50
BASE_LOT = 0.01
CHECK_EVERY_SEC = 300     # เช็กทุก 5 นาที
ENTRY_WINDOW_H = 12       # เข้าไม้ได้ภายในกี่ชั่วโมงหลังแท่ง D1 ปิด
D1_BARS = 300
HEARTBEAT_H = 6
# ================================================================

UTC = timezone.utc


def iso(t):
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_t(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def th(t):
    """เวลาไทยสำหรับแสดงผล"""
    return (t.astimezone(UTC) + timedelta(hours=7)).strftime("%d/%m %H:%M")


class Bot:
    def __init__(self, cli, args):
        self.cli, self.live, self.args = cli, args.live, args
        self.inst, self.side_mode = args.instrument, args.side
        self.seed = args.seed
        self.state_file = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       f"ladder_state_{self.inst}_{self.side_mode}_{self.seed:g}_{'live' if self.live else 'dry'}.json")
        self.state = self.load()
        self.contract, self.digits, self.comm_side, self.spread = self.load_conditions()
        self.sl_d = self.seed / (self.contract * BASE_LOT)            # ระยะ SL เป็นหน่วยราคา
        self.tp_d = self.sl_d * RR
        self.target = self.seed * (1 + RR) ** STEPS
        self.wait_bar = self.desc_bar = None

    # ---------------- state ----------------
    def fresh(self):
        return {"status": "active", "seeds_used": 0, "step": 0, "pot": 0.0, "bank": self.seed * SEEDS,
                "trade": None, "last_bar": None, "history": [], "started": iso(datetime.now(UTC)),
                "plan": f"{self.inst} {self.side_mode} seed {self.seed:g} x{SEEDS} steps {STEPS} RR {RR:g} "
                        f"Ichimoku {'/'.join(map(str, ICHI))} + EMA{EMA_N}"}

    def load(self):
        if os.path.exists(self.state_file):
            with open(self.state_file, encoding="utf-8") as f:
                return json.load(f)
        return self.fresh()

    def save(self):
        tmp = self.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.state_file)

    # ---------------- market data ----------------
    def load_conditions(self):
        preset = core.PRESETS.get(re.sub(r"[a-z]+$", "", self.inst).upper(), {})
        contract = float(preset.get("CONTRACT", 1))
        digits, comm = 2, 0.0
        spread = preset.get("SPREAD", 0) * preset.get("PIP", 0)
        try:
            cond = self.cli.conditions(self.inst)
            f = lambda k: core.find_key(cond, k)
            contract = float(f("contract_size") or contract)
            digits = int(f("point_digits") or digits)
            cv = f("commission_value") or {}
            comm = float(cv.get("amount", 0)) if isinstance(cv, dict) else 0.0
            if f("commission_type") == "per_lot_per_trade":
                comm /= 2
        except (core.ExnessError, ValueError, TypeError) as e:
            core.log(f"⚠ อ่านเงื่อนไข {self.inst} ไม่ได้ ({e}) — ใช้ค่า preset")
        return contract, digits, comm, spread

    def candles(self, tf, frm, count, price_type="bid"):
        res = self.cli.request("GET", f"/v1/market-data/accounts/{self.cli.account_id}/candles",
                               {"instrument": self.inst, "timeframe": tf, "from": iso(frm),
                                "count": count, "price_type": price_type})
        return core.parse_ohlc(res)

    def signal(self):
        """คืน (ทิศ 1/-1/0, เวลาแท่ง D1 ล่าสุดที่ปิดแล้ว, ราคาปิด, ข้อความอธิบาย)"""
        bars = core.closed_only(core.parse_ohlc(self.cli.candles(self.inst, "D1", D1_BARS, 1440)), 1440)
        t, k, b = ICHI
        if len(bars) < max(b + k, EMA_N) + 5:
            raise core.ExnessError(f"แท่ง D1 ไม่พอ ({len(bars)})")
        h, l, c = [x[2] for x in bars], [x[3] for x in bars], [x[4] for x in bars]
        mid = lambda n, i: (max(h[i - n + 1:i + 1]) + min(l[i - n + 1:i + 1])) / 2
        i, j = len(bars) - 1, len(bars) - 1 - k                   # เมฆ ณ แท่ง i มาจากค่าที่แท่ง i-k
        span_a, span_b = (mid(t, j) + mid(k, j)) / 2, mid(b, j)
        top, bot = max(span_a, span_b), min(span_a, span_b)
        ema = core.ema_series(c, EMA_N)[-1]
        cloud = 1 if c[i] > top else -1 if c[i] < bot else 0
        trend = 1 if c[i] > ema else -1 if c[i] < ema else 0
        d = cloud if cloud == trend else 0
        if (self.side_mode == "buy" and d < 0) or (self.side_mode == "sell" and d > 0):
            d = 0
        pos_txt = {1: "เหนือเมฆ", -1: "ใต้เมฆ", 0: "ในเมฆ"}[cloud]
        desc = (f"D1 ปิด {th(bars[i][0] + timedelta(days=1))}: ราคา {c[i]:,.{self.digits}f} | "
                f"เมฆ {bot:,.{self.digits}f}–{top:,.{self.digits}f} ({pos_txt}) | EMA{EMA_N} {ema:,.{self.digits}f} "
                f"({'เหนือ' if trend > 0 else 'ใต้'}) → "
                + ({1: "สัญญาณ BUY", -1: "สัญญาณ SELL"}.get(d, "ไม่มีสัญญาณ")))
        return d, bars[i][0], c[i], desc

    def last_price(self, price_type):
        bars = self.candles("M1", datetime.now(UTC), -3, price_type)
        if not bars:
            raise core.ExnessError("ไม่มีราคาล่าสุด")
        return bars[-1][4]

    # ---------------- notify ----------------
    def notify(self, msg):
        prefix = "" if self.live else "[DRY RUN] "
        core.log(prefix + msg)
        url = os.environ.get("DISCORD_WEBHOOK")
        if url:
            try:
                requests.post(url, json={"content": f"🪜 {prefix}{self.inst}: {msg}"}, timeout=10)
            except requests.RequestException:
                pass

    def ladder_txt(self):
        s = self.state
        return (f"ขั้น {s['step'] + 1}/{STEPS} | ก้อนที่ใช้ {s['seeds_used']}/{SEEDS} | "
                f"เงินในบันได ${s['pot']:.2f} | เงินนอกบันได ${s['bank']:.2f}")

    # ---------------- trade lifecycle ----------------
    def lot(self, step):
        return round(BASE_LOT * (1 + RR) ** step, 2)

    def open_trade(self, side, bar_time):
        s = self.state
        step = s["step"]
        lot = self.lot(step)
        price = self.last_price("ask" if side > 0 else "bid")
        sl, tp = price - side * self.sl_d, price + side * self.tp_d
        fmt = lambda x: f"{x:,.{self.digits}f}"
        desc = (f"เปิด {'BUY' if side > 0 else 'SELL'} {lot:.2f} lot ~{fmt(price)} | SL {fmt(sl)} | TP {fmt(tp)} | "
                f"เสี่ยง ${self.seed * (1 + RR) ** step:.0f} → เป้า ${self.seed * (1 + RR) ** (step + 1):.0f} | "
                f"ขั้น {step + 1}/{STEPS}, ก้อนที่ {s['seeds_used'] + (1 if step == 0 else 0)}/{SEEDS}")
        pid = None
        if self.live:
            before = {str(p["id"]) for p in core.parse_positions(self.cli.snapshot(), self.inst)}
            res = self.cli.wait_operation(self.cli.open_position(
                self.inst, "buy" if side > 0 else "sell", f"{lot:.2f}", sl, tp, self.digits))
            new = []
            for wait in (1, 5, 15):                    # รอให้ snapshot อัปเดต
                time.sleep(wait)
                new = [p for p in core.parse_positions(self.cli.snapshot(), self.inst)
                       if str(p["id"]) not in before]
                if new or res.get("status") in ("rejected", "failed"):
                    break
            if not new:
                why = f"{res.get('status')} {res.get('error_code') or ''} {res.get('error_message') or ''}".strip()
                if res.get("status") in ("rejected", "failed"):
                    self.notify(f"{desc} → ถูกปฏิเสธ ({why}) — จะลองใหม่รอบถัดไป")
                else:                                  # ไม่รู้ผลแน่ชัด → ไม่ลองซ้ำ กันเปิดไม้ซ้อน
                    self.state["last_bar"] = iso(bar_time)
                    self.save()
                    self.notify(f"{desc} → ไม่ทราบผล ({why}) — ข้ามวันนี้ กรุณาเช็กในแอป Exness ว่ามีไม้เปิดไหม")
                return False
            pid, price = str(new[0]["id"]), new[0]["open_price"] or price
        if step == 0:
            s["seeds_used"] += 1
            s["bank"] -= self.seed
            s["pot"] = self.seed
        s["trade"] = {"side": side, "lot": lot, "entry": price, "sl": sl, "tp": tp, "id": pid,
                      "opened": iso(datetime.now(UTC)), "checked_until": iso(datetime.now(UTC)),
                      "bar": iso(bar_time), "step": step}
        self.save()
        self.notify(desc + (f" → เปิดแล้ว #{pid}" if pid else ""))
        return True

    def scan_hit(self, tr):
        """ไล่แท่ง M5 ตั้งแต่ checked_until ดูว่าชน SL หรือ TP (ชนทั้งคู่ในแท่งเดียว = นับ SL)"""
        side, sl, tp = tr["side"], tr["sl"], tr["tp"]
        adj = 0.0 if side > 0 else self.spread                    # Sell ปิดที่ ask ≈ bid + spread
        frm = parse_t(tr["checked_until"])
        while True:
            bars = core.closed_only(self.candles("M5", frm, 990), 5)
            bars = [b for b in bars if b[0] >= frm]
            for t, o, h, l, c in bars:
                h, l = h + adj, l + adj
                hit_sl = l <= sl if side > 0 else h >= sl
                hit_tp = h >= tp if side > 0 else l <= tp
                if hit_sl or hit_tp:
                    tr["checked_until"] = iso(t + timedelta(minutes=5))
                    return ("SL", sl) if hit_sl else ("TP", tp)
            if not bars:
                return None
            frm = bars[-1][0] + timedelta(minutes=5)
            tr["checked_until"] = iso(frm)
            if len(bars) < 900:
                return None

    def live_result(self, tr):
        """โพซิชันหายไปแล้ว → อ่านกำไรจริงจากประวัติ deals"""
        frm = parse_t(tr["opened"]) - timedelta(minutes=5)
        try:
            res = self.cli.request("GET", f"/v1/history/accounts/{self.cli.account_id}/deals",
                                   {"from": iso(frm), "deal_type": "close", "instrument": self.inst,
                                    "limit": 200})
            for item in res.get("items", []):
                d = item.get("deal", {})
                if str(d.get("position_id")) == str(tr["id"]):
                    profit = float((d.get("profit") or {}).get("amount") or 0)
                    return ("TP" if profit > 0 else "SL"), float(d.get("price") or 0), profit
        except (core.ExnessError, ValueError, TypeError) as e:
            core.log(f"⚠ อ่านประวัติ deals ไม่ได้ ({e}) — ใช้กราฟตัดสินแทน")
        hit = self.scan_hit(dict(tr, checked_until=tr["opened"]))
        if hit:
            reason, px = hit
            return reason, px, (px - tr["entry"]) * tr["side"] * self.contract * tr["lot"]
        px = self.last_price("bid")
        return "ปิดเอง", px, (px - tr["entry"]) * tr["side"] * self.contract * tr["lot"]

    def check_trade(self):
        s, tr = self.state, self.state["trade"]
        if self.live:
            ids = {str(p["id"]) for p in core.parse_positions(self.cli.snapshot(), self.inst)}
            if tr["id"] in ids:
                return
            reason, px, gross = self.live_result(tr)
        else:
            hit = self.scan_hit(tr)
            self.save()
            if not hit:
                return
            reason, px = hit
            gross = (px - tr["entry"]) * tr["side"] * self.contract * tr["lot"]
        pnl = gross - 2 * self.comm_side * tr["lot"]
        win = gross > 0
        s["pot"] += pnl
        s["history"].append({"opened": tr["opened"], "closed": iso(datetime.now(UTC)), "side": tr["side"],
                             "lot": tr["lot"], "step": tr["step"] + 1, "seed": s["seeds_used"],
                             "entry": tr["entry"], "exit": px, "reason": reason, "pnl": round(pnl, 2)})
        s["trade"] = None
        msg = (f"ปิด {'BUY' if tr['side'] > 0 else 'SELL'} {tr['lot']:.2f} lot ที่ {px:,.{self.digits}f} "
               f"({reason}) {pnl:+.2f} USD")
        if win:
            s["step"] += 1
            if s["step"] >= STEPS:
                s["bank"] += s["pot"]
                s["status"] = "success"
                self.notify(f"{msg} → 🎉 ชนะติด {STEPS} ไม้! ได้ ${s['pot']:.2f} | รวมเงิน ${s['bank']:.2f} "
                            f"— จบรอบ บอทหยุดเข้าไม้ (เริ่มรอบใหม่: --reset)")
                s["pot"] = 0.0
            else:
                self.notify(f"{msg} → ชนะ ขึ้นขั้น {s['step'] + 1}/{STEPS} (เงินในบันได ${s['pot']:.2f})")
        else:
            s["bank"] += s["pot"]
            s["pot"], s["step"] = 0.0, 0
            if s["seeds_used"] >= SEEDS:
                s["status"] = "exhausted"
                self.notify(f"{msg} → แพ้ ก้อนหมด {SEEDS} ก้อนแล้ว เหลือเงิน ${s['bank']:.2f} "
                            f"— จบรอบ บอทหยุดเข้าไม้")
            else:
                self.notify(f"{msg} → แพ้ เสียก้อนที่ {s['seeds_used']} เริ่มขั้น 1 ด้วยก้อนใหม่ "
                            f"(เหลือ {SEEDS - s['seeds_used']} ก้อน)")
        self.save()

    # ---------------- main loop ----------------
    def step_once(self):
        s = self.state
        if s["trade"]:
            self.check_trade()
        if s["status"] != "active":
            return
        d, bar_t, close, desc = self.signal()
        if iso(bar_t) == s["last_bar"]:
            return
        if self.desc_bar != bar_t:
            core.log(desc)
            self.desc_bar = bar_t
        if s["trade"]:
            s["last_bar"] = iso(bar_t)           # มีไม้เปิดอยู่ตอนแท่งใหม่ → ข้ามวันนี้ (เหมือน backtest)
            self.save()
            core.log("มีไม้เปิดอยู่ — รอไม้นี้ปิดก่อน")
            return
        first = self.candles("M5", bar_t + timedelta(days=1), 1)        # ราคาแรกหลังแท่ง D1 ปิด
        if not first:
            since = (datetime.now(UTC) - (bar_t + timedelta(days=1))).total_seconds() / 60
            if self.wait_bar != bar_t and since > 30:
                core.log("ตลาดยังไม่เปิด (เช่น วันหยุด) — จะเข้าไม้เมื่อมีราคาแรกหลังแท่ง D1 ปิด")
                self.wait_bar = bar_t
            return
        age_h = (datetime.now(UTC) - first[0][0]).total_seconds() / 3600
        if age_h > ENTRY_WINDOW_H:
            s["last_bar"] = iso(bar_t)
            self.save()
            core.log(f"แท่ง D1 ปิดมาแล้ว {age_h:.0f} ชม. — เลยเวลาเข้า รอแท่ง D1 ถัดไป (~07:00 น.)")
            return
        if d == 0:
            s["last_bar"] = iso(bar_t)
            self.save()
            core.log("ไม่เข้าไม้วันนี้ — รอแท่ง D1 ถัดไป")
            return
        if self.open_trade(d, bar_t):
            s["last_bar"] = iso(bar_t)
            self.save()

    def run(self):
        mode = "LIVE" if self.live else "DRY RUN"
        self.notify(f"เริ่มบอทบันได ({mode}) | {self.state['plan']} | SL {self.sl_d:,.{self.digits}f} / "
                    f"TP {self.tp_d:,.{self.digits}f} (ระยะราคา) | lot {' → '.join(f'{self.lot(i):.2f}' for i in range(STEPS))} "
                    f"| เป้า ${self.target:.0f}")
        core.log(f"สถานะ: {self.state['status']} | {self.ladder_txt()} | ไฟล์สถานะ: {os.path.basename(self.state_file)}")
        last_hb, done_logged = 0.0, False
        while True:
            try:
                self.step_once()
                if self.state["status"] != "active" and not done_logged:
                    core.log(f"รอบนี้จบแล้ว ({self.state['status']}) — บอทไม่เข้าไม้เพิ่ม "
                             f"สั่ง --reset เพื่อเริ่มรอบใหม่ หรือ systemctl stop exness-ladder")
                    done_logged = True
                if time.time() - last_hb > HEARTBEAT_H * 3600:
                    tr = self.state["trade"]
                    core.log(f"ทำงานปกติ ({mode}) | {self.ladder_txt()} | ไม้เปิด: "
                             + (f"{'BUY' if tr['side'] > 0 else 'SELL'} {tr['lot']:.2f} @ {tr['entry']:,.{self.digits}f} "
                                f"SL {tr['sl']:,.{self.digits}f} TP {tr['tp']:,.{self.digits}f}" if tr else "ไม่มี"))
                    last_hb = time.time()
            except core.ExnessError as e:
                core.log(f"API ผิดพลาด: {e}")
            except requests.RequestException as e:
                core.log(f"เครือข่ายผิดพลาด: {e}")
            time.sleep(CHECK_EVERY_SEC)


def show_status(bot):
    s = bot.state
    print(f"แผน: {s['plan']}")
    print(f"ไฟล์: {bot.state_file}")
    print(f"สถานะ: {s['status']} | {bot.ladder_txt()} | เริ่มรอบ {th(parse_t(s['started']))}")
    tr = s["trade"]
    if tr:
        print(f"ไม้เปิด: {'BUY' if tr['side'] > 0 else 'SELL'} {tr['lot']:.2f} lot @ {tr['entry']:,.{bot.digits}f} "
              f"SL {tr['sl']:,.{bot.digits}f} TP {tr['tp']:,.{bot.digits}f} (เปิด {th(parse_t(tr['opened']))})")
    if s["history"]:
        print(f"\n{'เปิด':<13}{'ปิด':<13}{'ก้อน':>5}{'ขั้น':>5}{'ทิศ':>6}{'lot':>6}{'ผล':>8}{'USD':>9}")
        for h in s["history"]:
            print(f"{th(parse_t(h['opened'])):<13}{th(parse_t(h['closed'])):<13}{h['seed']:>5}{h['step']:>5}"
                  f"{'BUY' if h['side'] > 0 else 'SELL':>6}{h['lot']:>6.2f}{h['reason']:>8}{h['pnl']:>+9.2f}")
        print(f"\nรวม {len(s['history'])} ไม้ | ชนะ {sum(h['pnl'] > 0 for h in s['history'])} | "
              f"กำไร/ขาดทุนสุทธิ {sum(h['pnl'] for h in s['history']):+.2f} USD")
    else:
        print("ยังไม่มีไม้ที่ปิดแล้ว")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="ส่งออเดอร์จริง")
    ap.add_argument("--yes", action="store_true", help="ไม่ถามยืนยัน (สำหรับ VPS)")
    ap.add_argument("--instrument", default=INSTRUMENT)
    ap.add_argument("--side", default=SIDE, choices=["buy", "sell", "both"])
    ap.add_argument("--seed", type=float, default=SEED_USD, help="เงินต่อก้อน (USD)")
    ap.add_argument("--config", help="ไฟล์ config อื่น เช่น exness_config_ladder.env (บัญชีแยก)")
    ap.add_argument("--status", action="store_true", help="แสดงสถานะแล้วออก")
    ap.add_argument("--reset", action="store_true", help="ล้างสถานะ เริ่มรอบใหม่")
    args = ap.parse_args()

    if args.config:
        core.CONFIG_FILE = args.config
    core.load_config()
    cli = core.ExnessClient(os.environ["EXN_API_KEY"], core.load_private_key(os.environ["EXN_PRIVATE_KEY"]),
                            os.environ["EXN_ACCOUNT_ID"], os.environ["EXN_DISCOVERY_BASE_URL"])
    try:
        cli.discover()
        bot = Bot(cli, args)
    except core.ExnessError as e:
        sys.exit(f"เชื่อมต่อไม่ได้: {e}")

    if args.status:
        show_status(bot)
        return
    if args.reset:
        if bot.state.get("trade") and not args.yes:
            sys.exit("ยังมีไม้เปิดอยู่ — ปิดไม้ก่อน หรือใส่ --yes ถ้าแน่ใจ")
        if not args.yes and input(f"ล้างสถานะ {os.path.basename(bot.state_file)} เริ่มรอบใหม่? พิมพ์ YES: ").strip() != "YES":
            sys.exit("ยกเลิก")
        bot.state = bot.fresh()
        bot.save()
        print("เริ่มรอบใหม่แล้ว")
        return
    if args.live and not args.yes:
        if input(f"ยืนยันส่งออเดอร์จริงที่บัญชี {cli.account_id}? พิมพ์ YES: ").strip() != "YES":
            sys.exit("ยกเลิก")
    try:
        bot.run()
    except KeyboardInterrupt:
        core.log("หยุดโดยผู้ใช้ — สถานะบันไดบันทึกไว้แล้ว ไม้ที่เปิดอยู่ยังคงอยู่")


if __name__ == "__main__":
    main()
