#!/usr/bin/env python3
"""
ทดสอบ "แผนเดียวกับบอท BTC" กับ instrument อื่น
-------------------------------------------------
กติกา (ตรงกับ exness_trend_bot.py):
  - ทุกวันเมื่อแท่ง D1 ปิด: ราคาปิด > EMA = ถือ Buy / ราคาปิด < EMA = ถือ Sell
  - เทรนด์เปลี่ยน → ปิดไม้เดิม เปิดฝั่งใหม่ที่ราคาเปิดวันถัดไป
  - ไม่มี TP — ถือจนเทรนด์กลับ
  - SL ฉุกเฉิน x% จากราคาเข้า (ค่าเริ่มต้น 15%) ถ้าโดน วันถัดไปจะเข้าใหม่ตามเทรนด์

ทดสอบหลายค่า EMA พร้อมกัน + แบ่งครึ่งช่วงเวลา + เทียบ Buy & Hold

วิธีใช้ (บน VPS: venv/bin/python ...):
    python exness_trend_test.py --no-swap                         # XAUUSD 5 ปี
    python exness_trend_test.py --instruments XAUUSD,BTCUSD,EURUSD --no-swap
    python exness_trend_test.py --sl-pct 5 --no-swap              # ลอง SL ฉุกเฉิน 5%
"""

import argparse
import re
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import exness_api_bot as bot
import exness_backtest as bt
import exness_strategies as st


def set_instrument(name):
    p = bot.PRESETS.get(re.sub(r"[a-z]+$", "", name).upper())
    if p is None:
        sys.exit(f"ไม่มีค่า preset ของ {name} ใน exness_api_bot.PRESETS")
    bot.INSTRUMENT = name
    bot.PIP, bot.CONTRACT, bot.DEFAULT_SPREAD = p["PIP"], p["CONTRACT"], p["SPREAD"]


def simulate(bars, ema, start_idx, sl_pct, spread, costs):
    trades, pos = [], None

    def close(price, t, reason):
        side, entry, et = pos["side"], pos["entry"], pos["time"]
        nights = st.swap_nights(et, t, costs["mult"])
        swap = (costs["swap_long"] if side == 1 else costs["swap_short"]) * nights
        trades.append({"entry_time": et, "exit_time": t, "side": side, "reason": reason,
                       "pnl": (price - entry) * side + swap - costs["comm"], "swap": swap})

    for i in range(start_idx, len(bars) - 1):
        if ema[i] is None:
            continue
        t, o, h, l, _ = bars[i + 1]
        c = bars[i][4]
        s = 1 if c > ema[i] else -1 if c < ema[i] else 0

        if pos and s == -pos["side"]:
            close(o if pos["side"] == 1 else o + spread, t, "flip")
            pos = None
        if pos is None and s != 0:
            entry = o + spread if s == 1 else o
            pos = {"side": s, "entry": entry, "time": t,
                   "sl": entry * (1 - s * sl_pct / 100) if sl_pct else None}
        if pos and pos["sl"] is not None:
            if pos["side"] == 1 and l <= pos["sl"]:
                close(pos["sl"], t, "SL"); pos = None
            elif pos["side"] == -1 and h + spread >= pos["sl"]:
                close(pos["sl"], t, "SL"); pos = None

    if pos:
        last = bars[-1]
        close(last[4] if pos["side"] == 1 else last[4] + spread, last[0], "end")
    return trades


def stats(ts, usd):
    if not ts:
        return {"n": 0, "win": 0.0, "pf": 0.0, "usd": 0.0, "dd": 0.0, "swap": 0.0, "hold": 0.0, "sl": 0}
    p = [t["pnl"] for t in ts]
    gw, gl = sum(x for x in p if x > 0), -sum(x for x in p if x <= 0)
    eq = peak = dd = 0.0
    for x in p:
        eq += x * usd
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return {"n": len(p), "win": 100 * sum(x > 0 for x in p) / len(p),
            "pf": gw / gl if gl else float("inf"), "usd": sum(p) * usd, "dd": dd,
            "swap": sum(t["swap"] for t in ts) * usd,
            "hold": sum((t["exit_time"] - t["entry_time"]).days for t in ts) / len(ts),
            "sl": sum(t["reason"] == "SL" for t in ts)}


def run(name, args, holder, emas):
    set_instrument(name)
    print(f"\n{'=' * 104}\n{name}  —  แผนเดียวกับบอท BTC (ถือตามเทรนด์ D1, ไม่มี TP, SL ฉุกเฉิน {args.sl_pct}%)")
    warm = int(max(emas) * 1.5) + 10
    try:
        bars = bt.load_or_fetch(holder, "D1", 1440, args.days + warm, args.refresh)
    except bot.ExnessError as e:
        print(f"ดึงข้อมูลไม่ได้: {e}")
        return
    bars = bot.closed_only(bars, 1440)
    start_time = datetime.now(timezone.utc) - timedelta(days=args.days)
    start_idx = next((i for i, b in enumerate(bars) if b[0] >= start_time), None)
    if start_idx is None or start_idx < max(emas):
        print(f"⚠ ข้อมูลย้อนหลังไม่พอสำหรับ EMA{max(emas)} (มี {len(bars)} แท่ง) — ลอง --refresh หรือลด --days")
        if start_idx is None:
            return

    costs = st.load_costs(SimpleNamespace(swap_long=None, swap_short=None, commission=None,
                                          no_costs=False), holder)
    if args.no_swap:
        costs = dict(costs, swap_long=0.0, swap_short=0.0, desc=costs["desc"] + " | swap-free")
    spread = bot.DEFAULT_SPREAD * bot.PIP
    usd = bot.CONTRACT * float(args.volume)
    first, last = bars[start_idx], bars[-1]
    mid = first[0] + (last[0] - first[0]) / 2
    years = (last[0] - first[0]).days / 365.25
    bh = (last[4] - first[1]) * usd

    print(f"{first[0]:%Y-%m-%d} → {last[0]:%Y-%m-%d} ({years:.1f} ปี) | แบ่งครึ่งที่ {mid:%Y-%m-%d}")
    print(f"{costs['desc']} | spread {bot.DEFAULT_SPREAD} PIP | {args.volume} lot")
    print(f"Buy & Hold ช่วงเดียวกัน: {bh:+,.2f} USD (ราคา {first[1]:,.2f} → {last[4]:,.2f})\n")
    print(f"{'EMA':>5}{'เทรด':>6}{'/ปี':>6}{'ถือเฉลี่ย':>10}{'ชนะ%':>7}{'PF':>6}{'USD':>10}{'MaxDD$':>9}"
          f"{'PF ครึ่งแรก':>12}{'PF ครึ่งหลัง':>13}{'โดน SL':>8}{'swap$':>8}")
    print("-" * 104)
    passed = 0
    for n in emas:
        ema = bot.ema_series([b[4] for b in bars], n)
        tr = simulate(bars, ema, max(start_idx, n), args.sl_pct, spread, costs)
        a = stats(tr, usd)
        s1 = stats([t for t in tr if t["entry_time"] < mid], usd)
        s2 = stats([t for t in tr if t["entry_time"] >= mid], usd)
        ok = s1["pf"] > 1 and s2["pf"] > 1
        passed += ok
        print(f"{n:>5}{a['n']:>6}{a['n'] / years:>6.1f}{a['hold']:>8.0f}วัน{a['win']:>7.1f}{a['pf']:>6.2f}"
              f"{a['usd']:>10.2f}{a['dd']:>9.2f}{s1['pf']:>12.2f}{s2['pf']:>13.2f}{a['sl']:>8}{a['swap']:>8.1f}"
              f"{'  ✓' if ok else ''}{'  ← บอท BTC ใช้ค่านี้' if n == 50 else ''}")
    print("-" * 104)
    verdict = ("ทนทาน — ได้กำไรทั้งสองครึ่งเกือบทุกค่า EMA" if passed >= len(emas) - 1 else
               "พอใช้ — ผ่านบางค่า EMA" if passed >= len(emas) / 2 else "ไม่ทนทาน — ไม่แนะนำ")
    print(f"ผ่าน {passed}/{len(emas)} ค่า EMA → {verdict}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--instruments", default="XAUUSD")
    ap.add_argument("--days", type=int, default=1825, help="ช่วงทดสอบย้อนหลัง (วัน)")
    ap.add_argument("--emas", default="20,30,50,100,150,200")
    ap.add_argument("--sl-pct", type=float, default=15.0, help="SL ฉุกเฉิน %% (0 = ไม่ตั้ง)")
    ap.add_argument("--volume", default="0.01")
    ap.add_argument("--no-swap", action="store_true", help="บัญชี swap-free")
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args()
    emas = [int(x) for x in args.emas.split(",") if x.strip()]
    holder = []
    for name in [x.strip() for x in args.instruments.split(",") if x.strip()]:
        run(name, args, holder, emas)
    print("\n✓ = PF > 1 ทั้งครึ่งแรกและครึ่งหลัง")


if __name__ == "__main__":
    main()
