#!/usr/bin/env python3
"""
ทดสอบกลยุทธ์ D1 EMA50 + SL/TP แบบ Risk:Reward 1:2 กับหลายคู่เงิน
--------------------------------------------------------------------
กติกา:
  - ทุกวันเมื่อแท่ง D1 ปิด: ราคาปิด > EMA50 = ฝั่ง Buy / ราคาปิด < EMA50 = ฝั่ง Sell
  - เข้าที่ราคาเปิดของวันถัดไป
  - SL = k x ATR(14) ของ D1   |   TP = 2 x SL  (Reward:Risk = 2:1)
  - ออกเมื่อ: โดน SL / โดน TP / ราคาปิดข้าม EMA50 ไปอีกฝั่ง (กลับทิศ)

ทดสอบ 2 แบบการเข้า:
  cross  = เข้าเฉพาะวันที่ราคาตัดข้าม EMA50 (สัญญาณใหม่เท่านั้น)
  regime = เหมือน cross + ถ้าไม่มีออเดอร์และราคายังอยู่ฝั่งเดิม ให้เข้าซ้ำได้ (หลังโดน SL/TP)

ต้นทุน: spread + ค่าคอม + swap จริงของบัญชี (ดึงจาก API)

วิธีใช้ (โฟลเดอร์เดียวกับ exness_api_bot.py, exness_backtest.py, exness_strategies.py):
    python exness_ema_rr.py                              # XAUUSD + EURUSD ย้อนหลัง 5 ปี
    python exness_ema_rr.py --instruments XAUUSD,EURUSD,BTCUSD --days 1825
    python exness_ema_rr.py --rr 3                       # ลอง Reward:Risk 3:1
"""

import argparse
import csv
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import exness_api_bot as bot
import exness_backtest as bt
import exness_strategies as st

EMA_N = 50
ATR_N = 14
SL_MULTS = (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 4.0)


def set_instrument(name):
    """สลับ instrument ใน exness_api_bot (ใช้ตอนดึงข้อมูล/ต้นทุน)"""
    bot.INSTRUMENT = name
    p = bot.PRESETS.get(re.sub(r"[a-z]+$", "", name).upper())
    if p is None:
        sys.exit(f"ไม่มีค่า preset ของ {name} ใน exness_api_bot.PRESETS")
    bot.PIP, bot.CONTRACT, bot.DEFAULT_SPREAD = p["PIP"], p["CONTRACT"], p["SPREAD"]


def simulate(bars, ema, atr, k, rr, mode, spread, costs):
    """คืนรายการเทรด (กำไรเป็นหน่วยราคา หลังหักต้นทุนแล้ว)"""
    trades, pos = [], None   # pos = dict(side, entry, time, sl, tp)

    def close(price, t, reason):
        side, entry, et = pos["side"], pos["entry"], pos["time"]
        diff = (price - entry) * side
        nights = st.swap_nights(et, t, costs["mult"])
        swap = (costs["swap_long"] if side == 1 else costs["swap_short"]) * nights
        trades.append({"side": "buy" if side == 1 else "sell", "entry_time": et, "exit_time": t,
                       "entry": entry, "exit": price, "reason": reason,
                       "pnl": diff + swap - costs["comm"], "swap": swap})

    side_of = lambda i: 1 if bars[i][4] > ema[i] else -1 if bars[i][4] < ema[i] else 0

    for i in range(EMA_N, len(bars) - 1):
        t, o, h, l, _ = bars[i + 1]
        s_now, s_prev = side_of(i), side_of(i - 1)
        crossed = s_now != 0 and s_now != s_prev

        # 1) กลับทิศ → ปิดที่ราคาเปิดวันถัดไป
        if pos and s_now == -pos["side"]:
            close(o if pos["side"] == 1 else o + spread, t, "flip")
            pos = None

        # 2) เข้าใหม่
        want = crossed or (mode == "regime" and s_now != 0)
        if pos is None and want and atr[i]:
            entry = o + spread if s_now == 1 else o
            risk = k * atr[i]
            pos = {"side": s_now, "entry": entry, "time": t,
                   "sl": entry - s_now * risk,
                   "tp": entry + s_now * risk * rr if rr else None}

        # 3) SL/TP ระหว่างวัน (ถ้าโดนทั้งคู่ในวันเดียว นับเป็น SL)
        if pos:
            if pos["side"] == 1:
                if l <= pos["sl"]:
                    close(pos["sl"], t, "SL"); pos = None
                elif pos["tp"] is not None and h >= pos["tp"]:
                    close(pos["tp"], t, "TP"); pos = None
            else:
                if h + spread >= pos["sl"]:
                    close(pos["sl"], t, "SL"); pos = None
                elif pos["tp"] is not None and l + spread <= pos["tp"]:
                    close(pos["tp"], t, "TP"); pos = None

    if pos:
        last = bars[-1]
        close(last[4] if pos["side"] == 1 else last[4] + spread, last[0], "end")
    return trades


def summarize(trades, usd, mid):
    def one(ts):
        if not ts:
            return {"n": 0, "win": 0.0, "pf": 0.0, "usd": 0.0, "dd": 0.0}
        p = [t["pnl"] for t in ts]
        gw, gl = sum(x for x in p if x > 0), -sum(x for x in p if x <= 0)
        eq = peak = dd = 0.0
        for x in p:
            eq += x * usd
            peak = max(peak, eq)
            dd = max(dd, peak - eq)
        return {"n": len(p), "win": 100 * sum(x > 0 for x in p) / len(p),
                "pf": gw / gl if gl else float("inf"), "usd": sum(p) * usd, "dd": dd}
    return (one(trades), one([t for t in trades if t["entry_time"] < mid]),
            one([t for t in trades if t["entry_time"] >= mid]))


def run_instrument(name, args, holder, rows_out):
    set_instrument(name)
    print(f"\n{'=' * 100}\n{name}")
    try:
        bars = bt.load_or_fetch(holder, "D1", 1440, args.days + 120, args.refresh)
    except bot.ExnessError as e:
        print(f"ดึงข้อมูลไม่ได้: {e}")
        return
    bars = bot.closed_only(bars, 1440)
    if len(bars) < EMA_N + 100:
        print(f"ข้อมูลไม่พอ ({len(bars)} แท่ง)")
        return

    costs = st.load_costs(SimpleNamespace(swap_long=None, swap_short=None, commission=None,
                                          no_costs=args.no_costs), holder)
    if args.no_swap:
        costs = dict(costs, swap_long=0.0, swap_short=0.0, desc=costs["desc"] + " | swap-free")
    h, l, c = [b[2] for b in bars], [b[3] for b in bars], [b[4] for b in bars]
    ema = bot.ema_series(c, EMA_N)
    atr = bot.atr_series(h, l, c, ATR_N)
    spread = bot.DEFAULT_SPREAD * bot.PIP
    usd = bot.CONTRACT * float(bot.VOLUME_TEST)
    start = bars[EMA_N][0]
    mid = start + (bars[-1][0] - start) / 2
    atr_now = atr[-1]

    print(f"{start:%Y-%m-%d} → {bars[-1][0]:%Y-%m-%d} ({len(bars) - EMA_N} วัน) | แบ่งครึ่งที่ {mid:%Y-%m-%d}")
    print(f"ATR14 ล่าสุด = {atr_now:.{5 if bot.PIP < 0.01 else 2}f} | spread {bot.DEFAULT_SPREAD} PIP | "
          f"{costs['desc']} | {bot.VOLUME_TEST} lot")
    print(f"EMA{EMA_N} | Reward:Risk = {args.rr}:1 → ต้องชนะเกิน {100 / (1 + args.rr):.1f}% ถึงจะกำไร (ก่อนหักต้นทุน)\n")
    print(f"{'โหมด':<7}{'SL':>9}{'SL ตอนนี้':>12}{'เทรด':>6}{'ชนะ%':>7}{'PF':>6}{'USD':>10}"
          f"{'MaxDD$':>9}{'PF ครึ่งแรก':>12}{'PF ครึ่งหลัง':>13}")
    print("-" * 100)

    best = None
    for mode in ("cross", "regime"):
        for k in SL_MULTS:
            tr = simulate(bars, ema, atr, k, args.rr, mode, spread, costs)
            a, s1, s2 = summarize(tr, usd, mid)
            ok = s1["pf"] > 1 and s2["pf"] > 1 and s1["n"] >= 10 and s2["n"] >= 10
            sl_now = k * atr_now
            sl_txt = f"{sl_now / bot.PIP:,.0f} pip" if bot.PIP < 0.01 else f"${sl_now:,.2f}"
            print(f"{mode:<7}{k:>6.1f}ATR{sl_txt:>12}{a['n']:>6}{a['win']:>7.1f}{a['pf']:>6.2f}"
                  f"{a['usd']:>10.2f}{a['dd']:>9.2f}{s1['pf']:>12.2f}{s2['pf']:>13.2f}{'  ✓' if ok else ''}")
            rows_out.append([name, mode, k, args.rr, a["n"], round(a["win"], 1), round(a["pf"], 2),
                             round(a["usd"], 2), round(a["dd"], 2), round(s1["pf"], 2), round(s2["pf"], 2)])
            score = min(s1["pf"], s2["pf"]) if ok else -1
            if best is None or score > best[0]:
                best = (score, mode, k, a)
        # baseline: ไม่มี TP ออกเมื่อกลับทิศเท่านั้น (SL ฉุกเฉิน 4 ATR)
        tr = simulate(bars, ema, atr, 4.0, None, mode, spread, costs)
        a, s1, s2 = summarize(tr, usd, mid)
        print(f"{mode:<7}{'ไม่มี TP':>9}{'(SL 4ATR)':>12}{a['n']:>6}{a['win']:>7.1f}{a['pf']:>6.2f}"
              f"{a['usd']:>10.2f}{a['dd']:>9.2f}{s1['pf']:>12.2f}{s2['pf']:>13.2f}   ← เทียบ: ถือจนกลับทิศ")
        print("-" * 100)

    if best and best[0] > 0:
        _, mode, k, a = best
        sl_now = k * atr_now
        print(f"แนะนำ (ทนทานที่สุด = PF ครึ่งที่แย่กว่ายังสูงสุด): โหมด {mode}, SL = {k} x ATR14 "
              f"(ตอนนี้ ≈ {sl_now:.{5 if bot.PIP < 0.01 else 2}f}), TP = {k * args.rr} x ATR14")
    else:
        print("ไม่มีค่า SL ไหนผ่านเกณฑ์ (กำไรทั้งสองครึ่ง) — กลยุทธ์นี้ยังไม่น่าใช้กับคู่นี้")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--instruments", default="XAUUSD,EURUSD")
    ap.add_argument("--days", type=int, default=1825, help="ย้อนหลังกี่วัน (ค่าเริ่มต้น 5 ปี)")
    ap.add_argument("--rr", type=float, default=2.0, help="Reward:Risk (2 = TP เป็น 2 เท่าของ SL)")
    ap.add_argument("--volume", default="0.01", help="ขนาด lot ที่ใช้คิดเงิน")
    ap.add_argument("--no-costs", action="store_true")
    ap.add_argument("--no-swap", action="store_true")
    ap.add_argument("--ema", type=int, default=50)
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args()
    bot.VOLUME_TEST = args.volume
    global EMA_N
    EMA_N = args.ema

    holder, rows = [], []
    for name in [x.strip() for x in args.instruments.split(",") if x.strip()]:
        run_instrument(name, args, holder, rows)

    with open("ema_rr_results.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["instrument", "mode", "sl_atr", "rr", "trades", "win%", "pf", "usd", "maxdd_usd",
                    "pf_half1", "pf_half2"])
        w.writerows(rows)
    print("\n✓ = กำไรทั้งครึ่งแรกและครึ่งหลัง (มีเทรดครึ่งละ 10 ไม้ขึ้นไป)")
    print("บันทึกผลทั้งหมด: ema_rr_results.csv")


if __name__ == "__main__":
    main()
