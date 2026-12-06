#!/usr/bin/env python3
"""
ทดสอบแผน "ตามสีแท่ง D1" + SL/TP คงที่เป็นเงิน (ค่าเริ่มต้น XAUUSD, SL $10 / TP $20)
--------------------------------------------------------------------------------------
กติกา:
  - แท่ง D1 ปิดสูงกว่าเปิด → Buy / ปิดต่ำกว่าเปิด → Sell  (เข้าที่ราคาเปิดของวันถัดไป)
  - ตั้ง SL = ขาดทุน $10, TP = กำไร $20 (คิดที่ขนาด lot ที่กำหนด)
  - ใช้กราฟ timeframe เล็ก (ค่าเริ่มต้น H1) ไล่ดูทีละแท่งว่าราคาชน TP หรือ SL ก่อน
  - ถ้าแท่งเล็กแท่งเดียวชนทั้ง SL และ TP จะตัดสินไม่ได้ว่าอะไรก่อน →
    รายงานทั้งแบบ "มองแง่ร้าย" (นับเป็น SL) และ "มองแง่ดี" (นับเป็น TP)

ทดสอบ 2 แบบการถือ:
  ถือจนชน  = ถือจนกว่าจะชน SL หรือ TP (ระหว่างนั้นไม่เปิดไม้ใหม่)
  ปิดสิ้นวัน = ถ้าไม่ชนภายในวัน ปิดที่ราคาเปิดวันถัดไป

และเทียบกับ: เทรดสวนสีแท่ง, Buy ทุกวัน, Sell ทุกวัน (ไว้ดูว่าสัญญาณสีแท่งมีความหมายจริงไหม)

วิธีใช้ (บน VPS):
    venv/bin/python exness_candle_rr.py --no-swap
    venv/bin/python exness_candle_rr.py --no-swap --sl 20 --tp 40
    venv/bin/python exness_candle_rr.py --no-swap --tf M15 --days 1000     # ละเอียดขึ้น (M15 ย้อนได้ ~3 ปี)
"""

import argparse
import bisect
import re
import sys
from datetime import timedelta
from types import SimpleNamespace

import exness_api_bot as bot
import exness_backtest as bt
import exness_strategies as st

TF_MIN = {"M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240}


def simulate(d1, sub, times, tf_min, dir_fn, sl_d, tp_d, spread, comm, day_close, optimistic):
    trades, busy_until = [], None
    last_t = sub[-1][0]
    for i in range(len(d1) - 1):
        side = dir_fn(d1[i])
        start_t = d1[i + 1][0]
        if side == 0 or (busy_until is not None and start_t < busy_until):
            continue
        j = bisect.bisect_left(times, start_t)
        if j >= len(sub) or sub[j][0] - start_t > timedelta(days=4):
            continue
        end_t = None
        if day_close:
            end_t = d1[i + 2][0] if i + 2 < len(d1) else start_t + timedelta(days=1)

        entry = sub[j][1] + spread if side == 1 else sub[j][1]
        sl, tp = entry - side * sl_d, entry + side * tp_d
        exit_p = reason = exit_t = None
        ambiguous = False
        for k in range(j, len(sub)):
            t, o, h, l, c = sub[k]
            if end_t is not None and t >= end_t:
                exit_p, reason, exit_t = (o if side == 1 else o + spread), "EOD", t
                break
            # ราคาที่ใช้ปิด: Buy ปิดที่ bid, Sell ปิดที่ ask
            adj = 0.0 if side == 1 else spread
            bo, bh, bl = o + adj, h + adj, l + adj
            if k > j:   # เปิดกระโดดข้าม SL/TP (gap)
                if (side == 1 and bo <= sl) or (side == -1 and bo >= sl):
                    exit_p, reason, exit_t = bo, "SL", t
                    break
                if (side == 1 and bo >= tp) or (side == -1 and bo <= tp):
                    exit_p, reason, exit_t = bo, "TP", t
                    break
            hit_sl = bl <= sl if side == 1 else bh >= sl
            hit_tp = bh >= tp if side == 1 else bl <= tp
            if hit_sl and hit_tp:
                ambiguous = True
                exit_p, reason = (tp, "TP") if optimistic else (sl, "SL")
            elif hit_sl:
                exit_p, reason = sl, "SL"
            elif hit_tp:
                exit_p, reason = tp, "TP"
            if exit_p is not None:
                exit_t = t + timedelta(minutes=tf_min)
                break
        if exit_p is None:
            exit_p, reason, exit_t = (sub[-1][4] if side == 1 else sub[-1][4] + spread), "end", last_t
        trades.append({"time": start_t, "side": side, "reason": reason, "amb": ambiguous,
                       "pnl": (exit_p - entry) * side - comm,
                       "hours": (exit_t - sub[j][0]).total_seconds() / 3600})
        busy_until = exit_t
    return trades


def summary(trades, usd):
    if not trades:
        return None
    p = [t["pnl"] * usd for t in trades]
    eq = peak = dd = 0.0
    for x in p:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    n = len(p)
    return {"n": n, "tp": sum(t["reason"] == "TP" for t in trades), "sl": sum(t["reason"] == "SL" for t in trades),
            "eod": sum(t["reason"] in ("EOD", "end") for t in trades), "amb": sum(t["amb"] for t in trades),
            "win": 100 * sum(x > 0 for x in p) / n, "usd": sum(p), "dd": dd,
            "hours": sorted(t["hours"] for t in trades)[n // 2]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--instrument", default="XAUUSD")
    ap.add_argument("--sl", type=float, default=10.0, help="ขาดทุนต่อไม้ (USD)")
    ap.add_argument("--tp", type=float, default=20.0, help="กำไรต่อไม้ (USD)")
    ap.add_argument("--volume", default="0.01")
    ap.add_argument("--tf", default="H1", choices=list(TF_MIN), help="timeframe เล็กที่ใช้ไล่ดู SL/TP")
    ap.add_argument("--days", type=int, default=2100)
    ap.add_argument("--spread", type=float, help="spread หน่วย PIP (ไม่ใส่ = ค่า preset)")
    ap.add_argument("--no-swap", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args()

    p = bot.PRESETS.get(re.sub(r"[a-z]+$", "", args.instrument).upper())
    if p is None:
        sys.exit(f"ไม่มีค่า preset ของ {args.instrument}")
    bot.INSTRUMENT, bot.PIP, bot.CONTRACT, bot.DEFAULT_SPREAD = args.instrument, p["PIP"], p["CONTRACT"], p["SPREAD"]
    tf_min = TF_MIN[args.tf]

    holder = []
    try:
        d1 = bot.closed_only(bt.load_or_fetch(holder, "D1", 1440, args.days, args.refresh), 1440)
        sub = bot.closed_only(bt.load_or_fetch(holder, args.tf, tf_min, args.days, args.refresh), tf_min)
    except bot.ExnessError as e:
        sys.exit(f"ดึงข้อมูลไม่ได้: {e}")
    if len(d1) < 200 or len(sub) < 2000:
        sys.exit(f"ข้อมูลไม่พอ (D1 {len(d1)} แท่ง, {args.tf} {len(sub)} แท่ง)")
    d1 = [b for b in d1 if b[0] >= sub[0][0] - timedelta(days=1)]      # ใช้เฉพาะช่วงที่มีกราฟเล็ก
    times = [b[0] for b in sub]

    costs = st.load_costs(SimpleNamespace(swap_long=None, swap_short=None, commission=None, no_costs=False), holder)
    usd = bot.CONTRACT * float(args.volume)                 # USD ต่อราคาขยับ 1 หน่วย
    sl_d, tp_d = args.sl / usd, args.tp / usd               # ระยะ SL/TP เป็นหน่วยราคา
    spread = (args.spread if args.spread is not None else bot.DEFAULT_SPREAD) * bot.PIP
    comm = costs["comm"]
    years = (d1[-1][0] - d1[0][0]).days / 365.25
    be = 100 * (args.sl + (spread + comm) * usd) / (args.sl + args.tp)

    fmt = lambda x: f"{x:.2f}" if bot.PIP >= 0.01 else f"{x / bot.PIP:.0f} pip"
    print(f"\n{args.instrument} | สัญญาณ D1, ไล่ดู SL/TP ด้วย {args.tf} | {d1[0][0]:%Y-%m-%d} → {d1[-1][0]:%Y-%m-%d} "
          f"({years:.1f} ปี) | {args.volume} lot")
    print(f"SL ${args.sl:g} = ราคาขยับ {fmt(sl_d)} | TP ${args.tp:g} = ราคาขยับ {fmt(tp_d)} | "
          f"ต้นทุนต่อไม้ ≈ ${(spread + comm) * usd:.2f}")
    print(f"ต้องชนะเกิน {be:.1f}% ถึงจะเท่าทุน\n")

    follow = lambda b: 1 if b[4] > b[1] else -1 if b[4] < b[1] else 0
    variants = [("ตามสีแท่ง (แผนของคุณ)", follow), ("สวนสีแท่ง", lambda b: -follow(b)),
                ("Buy ทุกวัน", lambda b: 1), ("Sell ทุกวัน", lambda b: -1)]

    print(f"{'แผน':<24}{'การถือ':<11}{'ไม้':>6}{'TP':>6}{'SL':>6}{'สิ้นวัน':>8}{'ชนะ%':>7}"
          f"{'USD (แง่ร้าย)':>15}{'USD (แง่ดี)':>13}{'MaxDD$':>9}{'ตัดสินไม่ได้':>13}")
    print("-" * 118)
    main_trades = None
    for name, fn in variants:
        for mode, dc in (("ถือจนชน", False), ("ปิดสิ้นวัน", True)):
            tr = simulate(d1, sub, times, tf_min, fn, sl_d, tp_d, spread, comm, dc, False)
            a, b = summary(tr, usd), summary(simulate(d1, sub, times, tf_min, fn, sl_d, tp_d, spread, comm, dc, True), usd)
            if a is None:
                continue
            if main_trades is None:
                main_trades, main_sum = tr, a
            print(f"{name:<24}{mode:<11}{a['n']:>6}{a['tp']:>6}{a['sl']:>6}{a['eod']:>8}{a['win']:>7.1f}"
                  f"{a['usd']:>15.0f}{b['usd']:>13.0f}{a['dd']:>9.0f}{a['amb']:>8} ({100 * a['amb'] / a['n']:.0f}%)")
        print("-" * 118)

    print(f"\n===== แผนของคุณ (ถือจนชน, มองแง่ร้าย) แยกรายปี =====")
    print(f"{'ปี':<6}{'ไม้':>6}{'TP':>6}{'SL':>6}{'ชนะ%':>7}{'USD':>9}   {'Buy: ไม้/ชนะ%/USD':<24}{'Sell: ไม้/ชนะ%/USD'}")
    for y in sorted({t["time"].year for t in main_trades}):
        ty = [t for t in main_trades if t["time"].year == y]
        s = summary(ty, usd)
        parts = []
        for side in (1, -1):
            ss = summary([t for t in ty if t["side"] == side], usd)
            parts.append(f"{ss['n']:>4} /{ss['win']:>5.1f} /{ss['usd']:>+7.0f}" if ss else "   -")
        print(f"{y:<6}{s['n']:>6}{s['tp']:>6}{s['sl']:>6}{s['win']:>7.1f}{s['usd']:>+9.0f}   {parts[0]:<24}{parts[1]}")

    amb_share = 100 * main_sum["amb"] / main_sum["n"]
    print(f"\nเวลาถือไม้ (ค่ากลาง): {main_sum['hours']:.0f} ชั่วโมง | ไม้ที่ตัดสินไม่ได้ว่า SL หรือ TP ก่อน: {amb_share:.0f}%")
    if amb_share > 5:
        print(f"⚠ ไม้ที่ตัดสินไม่ได้มีมาก — แท่ง {args.tf} กว้างเกินไปเทียบกับ SL/TP ผลจริงอยู่ระหว่าง 'แง่ร้าย' กับ 'แง่ดี'")
        print("  ลองกราฟละเอียดขึ้น: --tf M15 --days 1000")
    verdict = main_sum["win"] > be
    print(f"สรุป: ชนะ {main_sum['win']:.1f}% เทียบจุดเท่าทุน {be:.1f}% → "
          + ("สูงกว่าจุดเท่าทุน (ดูรายปีว่าสม่ำเสมอไหม)" if verdict else "ต่ำกว่าจุดเท่าทุน — แผนนี้ขาดทุนในระยะยาว"))


if __name__ == "__main__":
    main()
