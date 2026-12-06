#!/usr/bin/env python3
"""
ค้นหาแผนเทรดที่ "ทนทาน" (ค่าเริ่มต้น XAUUSD, กราฟ D1)
---------------------------------------------------------
ทดสอบ 11 ตระกูลกลยุทธ์ แต่ละตระกูลลองหลายค่าพารามิเตอร์ แล้ววัดความทนทาน 3 ชั้น:
  1) แบ่งช่วงเวลาเป็น 4 ช่วง — ต้องกำไร "ทุกช่วง" ถึงจะนับว่าผ่าน
  2) ดูทั้งตระกูล — ถ้าพารามิเตอร์ส่วนใหญ่ผ่าน = ทนทาน / ผ่านแค่บางค่า = บังเอิญ
  3) เทียบ Buy & Hold ด้วย กำไร/MaxDD — ต้องคุ้มความเสี่ยงกว่าการซื้อแล้วถือเฉย ๆ

ทุกกลยุทธ์ตัดสินใจจากแท่ง D1 ที่ปิดแล้ว และทำที่ราคาเปิดวันถัดไป
MaxDD คิดจาก equity รายวัน (รวมขาดทุนที่ยังไม่ปิด)

วิธีใช้ (บน VPS):
    venv/bin/python exness_gold_search.py --no-swap
    venv/bin/python exness_gold_search.py --no-swap --days 3650 --instrument XAUUSD
"""

import argparse
import csv
import re
import statistics
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import exness_api_bot as bot
import exness_backtest as bt
import exness_strategies as st

WARMUP = 260
SEGMENTS = 4


# ------------------------------ helpers ------------------------------
def sma(v, n):
    out, s = [None] * len(v), 0.0
    for i, x in enumerate(v):
        s += x
        if i >= n:
            s -= v[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def clip(pos, long_only):
    return [max(p, 0) if long_only else p for p in pos]


# ------------------------------ signals ------------------------------
# คืน list ของสถานะที่ต้องการ ณ ปิดแท่ง i: 1 = Buy, -1 = Sell, 0 = ไม่ถือ
def sig_ema(d, n, long_only):
    e = bot.ema_series(d["c"], n)
    return clip([0 if x is None else (1 if c > x else -1) for c, x in zip(d["c"], e)], long_only)


def sig_dual(d, f, s, long_only):
    a, b = bot.ema_series(d["c"], f), bot.ema_series(d["c"], s)
    return clip([0 if y is None else (1 if x > y else -1) for x, y in zip(a, b)], long_only)


def sig_mom(d, n, long_only):
    c = d["c"]
    return clip([0 if i < n else (1 if c[i] > c[i - n] else -1) for i in range(len(c))], long_only)


def sig_donchian(d, n, long_only):
    c = d["c"]
    hh, ll = st.rolling_max(d["h"], n), st.rolling_min(d["l"], n)
    xh, xl = st.rolling_max(d["h"], max(n // 2, 5)), st.rolling_min(d["l"], max(n // 2, 5))
    out, pos = [], 0
    for i in range(len(c)):
        if hh[i] is not None:
            if pos == 1 and c[i] < xl[i]:
                pos = 0
            elif pos == -1 and c[i] > xh[i]:
                pos = 0
            if c[i] > hh[i]:
                pos = 1
            elif c[i] < ll[i]:
                pos = -1
        out.append(pos)
    return clip(out, long_only)


def sig_keltner(d, n, k, long_only):
    c, atr = d["c"], d["atr"]
    e = bot.ema_series(c, n)
    out, pos = [], 0
    for i in range(len(c)):
        if e[i] is not None and atr[i]:
            if pos == 1 and c[i] < e[i]:
                pos = 0
            elif pos == -1 and c[i] > e[i]:
                pos = 0
            if c[i] > e[i] + k * atr[i]:
                pos = 1
            elif c[i] < e[i] - k * atr[i]:
                pos = -1
        out.append(pos)
    return clip(out, long_only)


def sig_rsi2(d, trend_n, thr):
    """ย่อตัวในขาขึ้น: ราคาเหนือ SMA ยาว + RSI(2) ต่ำกว่า thr → Buy, ออกเมื่อปิดเหนือ SMA5"""
    c = d["c"]
    t, s5, r = sma(c, trend_n), sma(c, 5), st.rsi_series(c, 2)
    out, pos = [], 0
    for i in range(len(c)):
        if t[i] is not None and r[i] is not None:
            if pos == 1 and c[i] > s5[i]:
                pos = 0
            elif pos == 0 and c[i] > t[i] and r[i] < thr:
                pos = 1
        out.append(pos)
    return out


def build_families():
    ema_n = (20, 30, 50, 75, 100, 150, 200)
    dual = ((10, 50), (20, 50), (20, 100), (30, 100), (50, 100), (20, 200), (50, 200))
    mom_n = (20, 40, 60, 90, 120, 180, 250)
    don_n = (20, 40, 55, 80, 100, 150)
    kel = [(n, k) for n in (20, 50) for k in (1.0, 1.5, 2.0, 2.5)]
    fam = []
    for lo, tag in ((False, "L/S"), (True, "Long")):
        fam.append((f"EMA เดี่ยว {tag}", [(f"EMA{n}", lambda d, n=n, lo=lo: sig_ema(d, n, lo)) for n in ema_n]))
        fam.append((f"EMA คู่ตัดกัน {tag}", [(f"{f}/{s}", lambda d, f=f, s=s, lo=lo: sig_dual(d, f, s, lo))
                                             for f, s in dual]))
        fam.append((f"โมเมนตัม {tag}", [(f"{n} วัน", lambda d, n=n, lo=lo: sig_mom(d, n, lo)) for n in mom_n]))
        fam.append((f"Donchian {tag}", [(f"N={n}", lambda d, n=n, lo=lo: sig_donchian(d, n, lo)) for n in don_n]))
        fam.append((f"Keltner {tag}", [(f"EMA{n}+{k}ATR", lambda d, n=n, k=k, lo=lo: sig_keltner(d, n, k, lo))
                                       for n, k in kel]))
    fam.append(("RSI2 ย่อตัว Long", [(f"SMA{t} RSI<{x}", lambda d, t=t, x=x: sig_rsi2(d, t, x))
                                     for t in (100, 200) for x in (5, 10, 15, 25)]))
    return fam


# ------------------------------ engine ------------------------------
def run(bars, target, cost_unit, costs):
    """คืน (pnl รายวันเป็นหน่วยราคา, จำนวนครั้งที่เข้า, จำนวนวันที่ถือ)"""
    n = len(bars)
    pnl, pos, entries, held = [0.0] * n, 0, 0, 0
    for i in range(1, n):
        o, c, pc = bars[i][1], bars[i][4], bars[i - 1][4]
        p = pos * (o - pc)
        if pos:
            m = costs["mult"].get(st.WEEKDAYS[bars[i - 1][0].weekday()], 1) if costs["mult"] else 1
            p += (costs["swap_long"] if pos > 0 else costs["swap_short"]) * m
        new = target[i - 1] if i - 1 >= WARMUP else 0
        if new != pos:
            p -= abs(new - pos) * cost_unit
            entries += new != 0
            pos = new
        p += pos * (c - o)
        held += pos != 0
        pnl[i] = p
    return pnl, entries, held


def measure(pnl, usd, start):
    v = [x * usd for x in pnl[start:]]
    eq = peak = dd = 0.0
    for x in v:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    size = len(v) // SEGMENTS
    segs = [sum(v[k * size:(k + 1) * size if k < SEGMENTS - 1 else len(v)]) for k in range(SEGMENTS)]
    return {"usd": sum(v), "dd": dd, "segs": segs, "ratio": sum(v) / dd if dd else 0.0,
            "npos": sum(s > 0 for s in segs)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--instrument", default="XAUUSD")
    ap.add_argument("--days", type=int, default=3650, help="ย้อนหลังกี่วัน (ค่าเริ่มต้น 10 ปี)")
    ap.add_argument("--volume", default="0.01")
    ap.add_argument("--no-swap", action="store_true", help="บัญชี swap-free")
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args()

    p = bot.PRESETS.get(re.sub(r"[a-z]+$", "", args.instrument).upper())
    if p is None:
        sys.exit(f"ไม่มีค่า preset ของ {args.instrument}")
    bot.INSTRUMENT, bot.PIP, bot.CONTRACT, bot.DEFAULT_SPREAD = args.instrument, p["PIP"], p["CONTRACT"], p["SPREAD"]

    holder = []
    try:
        bars = bot.closed_only(bt.load_or_fetch(holder, "D1", 1440, args.days, args.refresh), 1440)
    except bot.ExnessError as e:
        sys.exit(f"ดึงข้อมูลไม่ได้: {e}")
    if len(bars) < WARMUP + 400:
        sys.exit(f"ข้อมูลไม่พอ ({len(bars)} แท่ง)")

    costs = st.load_costs(SimpleNamespace(swap_long=None, swap_short=None, commission=None, no_costs=False), holder)
    if args.no_swap:
        costs = dict(costs, swap_long=0.0, swap_short=0.0, desc=costs["desc"] + " | swap-free")
    spread = bot.DEFAULT_SPREAD * bot.PIP
    cost_unit = (spread + costs["comm"]) / 2          # ต้นทุนต่อการเปลี่ยนสถานะ 1 หน่วย
    usd = bot.CONTRACT * float(args.volume)

    h, l, c = [b[2] for b in bars], [b[3] for b in bars], [b[4] for b in bars]
    d = {"h": h, "l": l, "c": c, "atr": bot.atr_series(h, l, c, 14)}
    start = WARMUP + 1
    years = (bars[-1][0] - bars[start][0]).days / 365.25
    seg_days = (len(bars) - start) // SEGMENTS
    seg_dates = [bars[start + k * seg_days][0] for k in range(SEGMENTS)]

    bh_pnl, _, _ = run(bars, [1] * len(bars), cost_unit, costs)
    bh = measure(bh_pnl, usd, start)

    print(f"\n{args.instrument} D1 | {bars[start][0]:%Y-%m-%d} → {bars[-1][0]:%Y-%m-%d} ({years:.1f} ปี) | {args.volume} lot")
    print(f"{costs['desc']} | spread {bot.DEFAULT_SPREAD} PIP")
    print(f"แบ่ง {SEGMENTS} ช่วง เริ่มที่: " + ", ".join(f"{x:%Y-%m}" for x in seg_dates))
    seg_txt = lambda m: " ".join(f"{x:>+8.0f}" for x in m["segs"])
    print(f"\nBuy & Hold: {bh['usd']:+,.0f} USD | MaxDD {bh['dd']:,.0f} | กำไร/MaxDD {bh['ratio']:.2f} | "
          f"รายช่วง: {seg_txt(bh)}")

    rows, fam_summary = [], []
    for fname, configs in build_families():
        res = []
        for label, fn in configs:
            pnl, entries, held = run(bars, fn(d), cost_unit, costs)
            m = measure(pnl, usd, start)
            m.update(family=fname, label=label, entries=entries,
                     exposure=100 * held / (len(bars) - start), ok=m["npos"] == SEGMENTS)
            res.append(m)
            rows.append(m)
        passed = [r for r in res if r["ok"]]
        fam_summary.append({
            "family": fname, "n": len(res), "pass": len(passed), "share": len(passed) / len(res),
            "med_usd": statistics.median(r["usd"] for r in res),
            "med_dd": statistics.median(r["dd"] for r in res),
            "med_ratio": statistics.median(r["ratio"] for r in res),
            "worst_usd": min(r["usd"] for r in res), "res": res, "passed": passed})

    print(f"\n===== สรุปรายตระกูล (เรียงตามความทนทาน) =====")
    print(f"{'ตระกูล':<22}{'ผ่าน':>8}{'USD กลาง':>10}{'USD แย่สุด':>11}{'MaxDD กลาง':>11}{'กำไร/DD กลาง':>13}  เทียบ B&H")
    print("-" * 96)
    fam_summary.sort(key=lambda f: (f["share"], f["med_ratio"]), reverse=True)
    for f in fam_summary:
        beat = "ชนะ" if f["med_ratio"] > bh["ratio"] else "แพ้"
        print(f"{f['family']:<22}{f['pass']:>4}/{f['n']:<3}{f['med_usd']:>10.0f}{f['worst_usd']:>11.0f}"
              f"{f['med_dd']:>11.0f}{f['med_ratio']:>13.2f}  {beat}")
    print("-" * 96)
    print(f"ผ่าน = กำไรครบทั้ง {SEGMENTS} ช่วงเวลา | เทียบ B&H ด้วย กำไร/MaxDD (B&H = {bh['ratio']:.2f})")

    print(f"\n===== รายละเอียดทุกชุดค่า (เฉพาะตระกูลที่ผ่านเกินครึ่ง) =====")
    print(f"{'ตระกูล':<22}{'ค่า':<16}{'เข้า/ปี':>8}{'ถือ%':>6}{'USD':>8}{'MaxDD':>8}{'กำไร/DD':>8}   กำไรรายช่วง")
    shown = False
    for f in fam_summary:
        if f["share"] <= 0.5:
            continue
        shown = True
        for r in f["res"]:
            print(f"{r['family']:<22}{r['label']:<16}{r['entries'] / years:>8.1f}{r['exposure']:>6.0f}"
                  f"{r['usd']:>8.0f}{r['dd']:>8.0f}{r['ratio']:>8.2f}   {seg_txt(r)}{'  ✓' if r['ok'] else ''}")
        print()
    if not shown:
        print("(ไม่มีตระกูลไหนผ่านเกินครึ่ง)")

    print("===== ข้อสรุป =====")
    good = [f for f in fam_summary if f["share"] >= 0.7 and f["med_ratio"] > bh["ratio"]]
    okay = [f for f in fam_summary if f["share"] >= 0.7]
    if good or okay:
        f = (good or okay)[0]
        ps = sorted(f["passed"], key=lambda r: r["ratio"])
        mid = ps[len(ps) // 2]
        print(f"ตระกูลที่ทนทานที่สุด: {f['family']} (ผ่าน {f['pass']}/{f['n']})"
              + ("" if good else "  ⚠ แต่ยังแพ้ Buy & Hold เมื่อเทียบกำไรต่อความเสี่ยง"))
        print(f"ค่ากลางของตระกูล (ไม่ใช่ค่าที่ดีที่สุด เพื่อเลี่ยง overfitting): {mid['label']}")
        print(f"  → {mid['usd']:+,.0f} USD ใน {years:.1f} ปี | MaxDD {mid['dd']:,.0f} USD | "
              f"เข้า {mid['entries'] / years:.1f} ครั้ง/ปี | ถือ {mid['exposure']:.0f}% ของเวลา")
        print(f"  → เงินในบัญชีที่ควรมีสำหรับ {args.volume} lot: อย่างน้อย {mid['dd'] * 2:,.0f}–{mid['dd'] * 3:,.0f} USD")
    else:
        print("ไม่มีตระกูลไหนผ่านเกณฑ์ความทนทาน (พารามิเตอร์ ≥70% กำไรครบทุกช่วง) — ยังไม่ควรเทรดด้วยแผนเหล่านี้")
    longs = [f for f in fam_summary if "Long" in f["family"]]
    if longs and all(f["med_ratio"] <= bh["ratio"] for f in longs):
        print("หมายเหตุ: กลยุทธ์ฝั่ง Long ทั้งหมดไม่ชนะ Buy & Hold ต่อความเสี่ยง — กำไรมาจากทองขาขึ้น ไม่ใช่จากตัวกลยุทธ์")

    with open("gold_search_results.csv", "w", newline="", encoding="utf-8-sig") as fcsv:
        w = csv.writer(fcsv)
        w.writerow(["family", "params", "entries_per_year", "exposure%", "usd", "maxdd", "ratio", "pass"]
                   + [f"seg{k + 1}" for k in range(SEGMENTS)])
        for r in rows:
            w.writerow([r["family"], r["label"], round(r["entries"] / years, 1), round(r["exposure"]),
                        round(r["usd"], 2), round(r["dd"], 2), round(r["ratio"], 2), int(r["ok"])]
                       + [round(x, 2) for x in r["segs"]])
    print("\nบันทึกผลทั้งหมด: gold_search_results.csv")


if __name__ == "__main__":
    main()
