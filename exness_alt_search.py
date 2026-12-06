#!/usr/bin/env python3
"""
ค้นหาแผนเทรดที่ "ไม่ใช้ EMA / ไม่ใช่การตามเทรนด์" สำหรับ XAUUSD และ EURUSD
---------------------------------------------------------------------------
กราฟ D1 (ตัดสินใจตอนแท่งปิด ทำที่ราคาเปิดวันถัดไป):
  - Bollinger กลับตัว   : หลุดขอบล่าง → Buy, ทะลุขอบบน → Sell, ออกที่เส้นกลาง
  - RSI กลับตัว         : RSI ต่ำ → Buy, RSI สูง → Sell, ออกเมื่อ RSI กลับมา 50
  - ลงติดกัน N วัน       : ลงติดกัน N วัน → Buy ถือ M วัน (ขึ้นติดกัน → Sell)
  - สวนวันแกว่งแรง       : วันที่ราคาขยับเกิน k x ATR → เทรดสวนทาง ถือ M วัน
  - ตามวันแกว่งแรง       : เหมือนข้างบนแต่เทรดตามทาง
กราฟ H1 (ระหว่างวัน เวลา UTC):
  - Breakout กรอบเอเชีย : ทะลุกรอบราคาช่วงเช้า → เข้าตามทาง ปิดก่อนสิ้นวัน
  - ถือตามช่วงเวลา       : ถือ Buy หรือ Sell เฉพาะช่วงตลาดเอเชีย / ลอนดอน / นิวยอร์ก

เกณฑ์เดียวกับ exness_gold_search.py: แบ่งเวลา 4 ช่วง ต้องกำไรครบทุกช่วง
และตระกูลต้องมีชุดค่าผ่าน >= 70% ถึงจะนับว่าทนทาน

วิธีใช้ (บน VPS):
    venv/bin/python exness_alt_search.py --no-swap
    venv/bin/python exness_alt_search.py --no-swap --instruments EURUSD --skip-h1
"""

import argparse
import csv
import re
import statistics
import sys
from types import SimpleNamespace

import exness_api_bot as bot
import exness_backtest as bt
import exness_strategies as st
import exness_gold_search as gs

SEGMENTS = gs.SEGMENTS
CHANCE = 0.5 ** SEGMENTS      # โอกาสที่กลยุทธ์ไร้ความได้เปรียบจะกำไรครบทุกช่วงโดยบังเอิญ


# ============================ สัญญาณ D1 ============================
def sig_bollinger(d, n, k, long_only):
    c = d["c"]
    mid, up, lo = st.bollinger(c, n, k)
    out, pos = [], 0
    for i in range(len(c)):
        if mid[i] is not None:
            if pos == 1 and c[i] >= mid[i]:
                pos = 0
            elif pos == -1 and c[i] <= mid[i]:
                pos = 0
            if pos == 0:
                if c[i] < lo[i]:
                    pos = 1
                elif c[i] > up[i]:
                    pos = -1
        out.append(pos)
    return gs.clip(out, long_only)


def sig_rsi(d, n, low, long_only):
    r = st.rsi_series(d["c"], n)
    out, pos = [], 0
    for x in r:
        if x is not None:
            if pos == 1 and x >= 50:
                pos = 0
            elif pos == -1 and x <= 50:
                pos = 0
            if pos == 0:
                if x < low:
                    pos = 1
                elif x > 100 - low:
                    pos = -1
        out.append(pos)
    return gs.clip(out, long_only)


def hold_signal(trigger, hold):
    """trigger[i] = 1/-1/0 → เข้าแล้วถือ hold วัน (ไม่เข้าซ้อน)"""
    out, pos, left = [], 0, 0
    for t in trigger:
        if left > 0:
            left -= 1
            if left == 0:
                pos = 0
        if pos == 0 and t:
            pos, left = t, hold
        out.append(pos)
    return out


def sig_streak(d, n, hold, long_only):
    c = d["c"]
    trig, down, up = [0], 0, 0
    for i in range(1, len(c)):
        down = down + 1 if c[i] < c[i - 1] else 0
        up = up + 1 if c[i] > c[i - 1] else 0
        trig.append(1 if down >= n else -1 if up >= n else 0)
    return gs.clip(hold_signal(trig, hold), long_only)


def sig_bigmove(d, k, hold, follow):
    c, atr = d["c"], d["atr"]
    trig = [0]
    for i in range(1, len(c)):
        a = atr[i - 1]
        mv = c[i] - c[i - 1]
        t = 0
        if a and abs(mv) > k * a:
            t = (1 if mv > 0 else -1) * (1 if follow else -1)
        trig.append(t)
    return hold_signal(trig, hold)


def d1_families():
    fam = []
    for lo, tag in ((False, "L/S"), (True, "Long")):
        fam.append((f"Bollinger กลับตัว {tag}",
                    [(f"n{n} k{k}", lambda d, n=n, k=k, lo=lo: sig_bollinger(d, n, k, lo))
                     for n in (10, 20, 30) for k in (1.5, 2.0, 2.5)]))
        fam.append((f"RSI กลับตัว {tag}",
                    [(f"RSI{n}<{x}", lambda d, n=n, x=x, lo=lo: sig_rsi(d, n, x, lo))
                     for n in (7, 14, 21) for x in (20, 25, 30)]))
        fam.append((f"ลงติดกัน N วัน {tag}",
                    [(f"{n}วัน ถือ{m}", lambda d, n=n, m=m, lo=lo: sig_streak(d, n, m, lo))
                     for n in (2, 3, 4, 5) for m in (1, 3, 5)]))
    for follow, tag in ((False, "สวน"), (True, "ตาม")):
        fam.append((f"{tag}วันแกว่งแรง",
                    [(f">{k}ATR ถือ{m}", lambda d, k=k, m=m, f=follow: sig_bigmove(d, k, m, f))
                     for k in (1.5, 2.0, 2.5) for m in (1, 3, 5)]))
    return fam


# ============================ สัญญาณ H1 ============================
def sig_range_breakout(d, end, exit_h):
    """กรอบราคา 00:00–end UTC → ทะลุแล้วเข้าตามทาง (วันละครั้ง) ปิดที่ exit_h"""
    bars = d["bars"]
    out, day, hi, lo, cnt, pos, done = [], None, None, None, 0, 0, False
    for t, o, h, l, c in bars:
        if t.date() != day:
            day, hi, lo, cnt, pos, done = t.date(), None, None, 0, 0, False
        hr = t.hour
        if hr < end:
            hi = h if hi is None else max(hi, h)
            lo = l if lo is None else min(lo, l)
            cnt += 1
        elif hr >= exit_h - 1:
            pos = 0
        elif not done and cnt >= 3:
            if c > hi:
                pos, done = 1, True
            elif c < lo:
                pos, done = -1, True
        out.append(pos)
    return out


def sig_session(d, a, b, side):
    """ถือ side ตลอดช่วงชั่วโมง [a, b) UTC ทุกวัน"""
    inside = (lambda x: a <= x < b) if a < b else (lambda x: x >= a or x < b)
    return [side if inside((bar[0].hour + 1) % 24) else 0 for bar in d["bars"]]


def h1_families():
    sessions = (("เอเชีย 22-07", 22, 7), ("เอเชีย 00-07", 0, 7), ("ลอนดอน 07-13", 7, 13), ("นิวยอร์ก 13-21", 13, 21))
    return [
        ("Breakout กรอบเอเชีย", [(f"กรอบถึง{e}น. ปิด{x}น.", lambda d, e=e, x=x: sig_range_breakout(d, e, x))
                                 for e in (6, 7, 8) for x in (16, 20)]),
        ("ถือ Buy ตามช่วงเวลา", [(n, lambda d, a=a, b=b: sig_session(d, a, b, 1)) for n, a, b in sessions]),
        ("ถือ Sell ตามช่วงเวลา", [(n, lambda d, a=a, b=b: sig_session(d, a, b, -1)) for n, a, b in sessions]),
    ]


# ============================ engine ============================
def run(bars, target, cost_unit, costs, warm):
    n = len(bars)
    pnl, pos, entries, held = [0.0] * n, 0, 0, 0
    for i in range(1, n):
        o, c, pc = bars[i][1], bars[i][4], bars[i - 1][4]
        p = pos * (o - pc)
        if pos and bars[i][0].date() != bars[i - 1][0].date():      # ถือข้ามคืน
            m = costs["mult"].get(st.WEEKDAYS[bars[i - 1][0].weekday()], 1) if costs["mult"] else 1
            p += (costs["swap_long"] if pos > 0 else costs["swap_short"]) * m
        new = target[i - 1] if i - 1 >= warm else 0
        if new != pos:
            p -= abs(new - pos) * cost_unit
            entries += new != 0
            pos = new
        p += pos * (c - o)
        held += pos != 0
        pnl[i] = p
    return pnl, entries, held


def evaluate(title, bars, families, warm, cost_unit, costs, usd, rows, inst):
    h, l, c = [b[2] for b in bars], [b[3] for b in bars], [b[4] for b in bars]
    d = {"bars": bars, "h": h, "l": l, "c": c, "atr": bot.atr_series(h, l, c, 14)}
    start = warm + 1
    years = (bars[-1][0] - bars[start][0]).days / 365.25
    size = (len(bars) - start) // SEGMENTS
    bh_pnl, _, _ = run(bars, [1] * len(bars), cost_unit, costs, warm)
    bh = gs.measure(bh_pnl, usd, start)
    seg_txt = lambda m: " ".join(f"{x:>+7.0f}" for x in m["segs"])

    print(f"\n--- {title} | {bars[start][0]:%Y-%m-%d} → {bars[-1][0]:%Y-%m-%d} ({years:.1f} ปี) | "
          f"ช่วงเริ่ม: " + ", ".join(f"{bars[start + k * size][0]:%Y-%m}" for k in range(SEGMENTS)))
    print(f"Buy & Hold: {bh['usd']:+,.0f} USD | MaxDD {bh['dd']:,.0f} | กำไร/DD {bh['ratio']:.2f} | รายช่วง: {seg_txt(bh)}\n")
    print(f"{'ตระกูล':<24}{'ผ่าน':>7}{'USD กลาง':>10}{'USD แย่สุด':>11}{'MaxDD กลาง':>11}{'กำไร/DD กลาง':>13}")
    print("-" * 78)

    summary, total, total_pass = [], 0, 0
    for fname, configs in families:
        res = []
        for label, fn in configs:
            pnl, entries, held = run(bars, fn(d), cost_unit, costs, warm)
            m = gs.measure(pnl, usd, start)
            m.update(family=fname, label=label, per_year=entries / years,
                     exposure=100 * held / (len(bars) - start), ok=m["npos"] == SEGMENTS)
            res.append(m)
            rows.append([inst, title, fname, label, round(m["per_year"], 1), round(m["exposure"]),
                         round(m["usd"], 2), round(m["dd"], 2), round(m["ratio"], 2), int(m["ok"])]
                        + [round(x, 2) for x in m["segs"]])
        npass = sum(r["ok"] for r in res)
        total += len(res)
        total_pass += npass
        summary.append({"family": fname, "res": res, "n": len(res), "pass": npass, "share": npass / len(res),
                        "med_usd": statistics.median(r["usd"] for r in res),
                        "worst": min(r["usd"] for r in res),
                        "med_dd": statistics.median(r["dd"] for r in res),
                        "med_ratio": statistics.median(r["ratio"] for r in res)})
    summary.sort(key=lambda f: (f["share"], f["med_ratio"]), reverse=True)
    for f in summary:
        print(f"{f['family']:<24}{f['pass']:>3}/{f['n']:<3}{f['med_usd']:>10.0f}{f['worst']:>11.0f}"
              f"{f['med_dd']:>11.0f}{f['med_ratio']:>13.2f}")
    print("-" * 78)

    for f in summary:
        if f["share"] > 0.5:
            print(f"\nรายละเอียด: {f['family']}")
            print(f"{'ค่า':<22}{'เข้า/ปี':>8}{'ถือ%':>6}{'USD':>8}{'MaxDD':>8}{'กำไร/DD':>8}   กำไรรายช่วง")
            for r in f["res"]:
                print(f"{r['label']:<22}{r['per_year']:>8.1f}{r['exposure']:>6.0f}{r['usd']:>8.0f}"
                      f"{r['dd']:>8.0f}{r['ratio']:>8.2f}   {seg_txt(r)}{'  ✓' if r['ok'] else ''}")
    robust = [f for f in summary if f["share"] >= 0.7 and f["med_usd"] > 0]
    return total, total_pass, robust, bh


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--instruments", default="XAUUSD,EURUSD")
    ap.add_argument("--days", type=int, default=2100, help="ย้อนหลังกี่วัน (ค่าเริ่มต้น ~5.75 ปี)")
    ap.add_argument("--volume", default="0.01")
    ap.add_argument("--spread", type=float, help="spread หน่วย PIP (ไม่ใส่ = ค่า preset)")
    ap.add_argument("--no-swap", action="store_true", help="บัญชี swap-free")
    ap.add_argument("--skip-h1", action="store_true", help="ข้ามกลยุทธ์ระหว่างวัน (ไม่ต้องดึงกราฟ H1)")
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args()

    holder, rows = [], []
    grand_total = grand_pass = 0
    findings = []
    for inst in [x.strip() for x in args.instruments.split(",") if x.strip()]:
        p = bot.PRESETS.get(re.sub(r"[a-z]+$", "", inst).upper())
        if p is None:
            print(f"ไม่มีค่า preset ของ {inst} — ข้าม")
            continue
        bot.INSTRUMENT, bot.PIP, bot.CONTRACT, bot.DEFAULT_SPREAD = inst, p["PIP"], p["CONTRACT"], p["SPREAD"]
        spread_pip = args.spread if args.spread is not None else bot.DEFAULT_SPREAD
        print(f"\n{'=' * 100}\n{inst}")
        try:
            d1 = bot.closed_only(bt.load_or_fetch(holder, "D1", 1440, args.days, args.refresh), 1440)
            h1 = [] if args.skip_h1 else bot.closed_only(
                bt.load_or_fetch(holder, "H1", 60, args.days, args.refresh), 60)
        except bot.ExnessError as e:
            print(f"ดึงข้อมูลไม่ได้: {e}")
            continue
        costs = st.load_costs(SimpleNamespace(swap_long=None, swap_short=None, commission=None,
                                              no_costs=False), holder)
        if args.no_swap:
            costs = dict(costs, swap_long=0.0, swap_short=0.0, desc=costs["desc"] + " | swap-free")
        cost_unit = (spread_pip * bot.PIP + costs["comm"]) / 2
        usd = bot.CONTRACT * float(args.volume)
        print(f"{costs['desc']} | spread {spread_pip} PIP | {args.volume} lot | "
              f"ต้นทุนไปกลับต่อไม้ ≈ {2 * cost_unit * usd:.2f} USD")

        jobs = []
        if len(d1) > 500:
            jobs.append(("D1", d1, d1_families(), 60))
        if len(h1) > 5000:
            jobs.append(("H1 ระหว่างวัน", h1, h1_families(), 48))
        elif not args.skip_h1:
            print(f"⚠ ข้อมูล H1 ไม่พอ ({len(h1)} แท่ง) — ข้ามกลยุทธ์ระหว่างวัน")
        for title, bars, fams, warm in jobs:
            t, tp, robust, _ = evaluate(title, bars, fams, warm, cost_unit, costs, usd, rows, inst)
            grand_total += t
            grand_pass += tp
            findings += [(inst, title, f) for f in robust]

    print(f"\n{'=' * 100}\n===== ข้อสรุป =====")
    expect = grand_total * CHANCE
    print(f"ทดสอบทั้งหมด {grand_total} ชุดค่า | กำไรครบ {SEGMENTS} ช่วง: {grand_pass} ชุด | "
          f"คาดว่าผ่านโดยบังเอิญล้วน ๆ ≈ {expect:.0f} ชุด")
    if grand_pass <= expect * 1.5:
        print("→ จำนวนที่ผ่านใกล้เคียงกับความบังเอิญ: ภาพรวมไม่มีหลักฐานว่ากลยุทธ์กลุ่มนี้มีความได้เปรียบ")
    if findings:
        print("ตระกูลที่ผ่านเกณฑ์ทนทาน (ชุดค่า >= 70% กำไรครบทุกช่วง):")
        for inst, title, f in findings:
            print(f"  - {inst} {title}: {f['family']} (ผ่าน {f['pass']}/{f['n']}, USD กลาง {f['med_usd']:+.0f}, "
                  f"MaxDD กลาง {f['med_dd']:.0f})")
        print("ก่อนใช้จริงควรยืนยันซ้ำด้วยข้อมูลช่วงอื่นหรือ instrument ใกล้เคียง")
    else:
        print("ไม่มีตระกูลไหนผ่านเกณฑ์ทนทาน — ยังไม่ควรเทรดด้วยแผนเหล่านี้")

    with open("alt_search_results.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["instrument", "timeframe", "family", "params", "entries_per_year", "exposure%", "usd",
                    "maxdd", "ratio", "pass"] + [f"seg{k + 1}" for k in range(SEGMENTS)])
        w.writerows(rows)
    print("\nบันทึกผลทั้งหมด: alt_search_results.csv")


if __name__ == "__main__":
    main()
