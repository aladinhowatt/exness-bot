#!/usr/bin/env python3
"""
ทดสอบอินดิเคเตอร์ยอดนิยม: Ichimoku, MACD, Supertrend, Parabolic SAR, ADX/DMI, Heikin Ashi, Stochastic
--------------------------------------------------------------------------------------------------------
ใช้กราฟ D1 ตัดสินใจจากแท่งที่ปิดแล้ว ทำที่ราคาเปิดวันถัดไป (ไม่มี look-ahead)
แต่ละตระกูลลองหลายค่าพารามิเตอร์ แล้ววัดความทนทานแบบเดียวกับ exness_gold_search.py:
  - แบ่งเวลาเป็น 4 ช่วง ต้องกำไร "ทุกช่วง" ถึงจะนับว่าผ่าน
  - ตระกูลที่ทนทานจริง ต้องผ่าน ≥70% ของชุดค่า และกำไร/MaxDD ดีกว่า Buy & Hold
  - ทดสอบหลายคู่พร้อมกัน — อินดิเคเตอร์ที่ดีจริงควรใช้ได้มากกว่าหนึ่งคู่

วิธีใช้ (บน VPS):
    venv/bin/python exness_indicator_search.py
    venv/bin/python exness_indicator_search.py --instruments XAUUSD,EURUSD,BTCUSD
    venv/bin/python exness_indicator_search.py --instruments XAUUSD --detail      # ดูทุกชุดค่า
    venv/bin/python exness_indicator_search.py --with-swap                       # บัญชีที่มี swap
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
from exness_gold_search import SEGMENTS, WARMUP, clip, measure, run, sma


# ------------------------------ indicators ------------------------------
def mid(h, l, n):
    """(สูงสุด + ต่ำสุด) / 2 ของ n แท่งล่าสุด รวมแท่งปัจจุบัน"""
    return [None if i < n - 1 else (max(h[i - n + 1:i + 1]) + min(l[i - n + 1:i + 1])) / 2 for i in range(len(h))]


def shift(v, k):
    return [None] * k + v[:len(v) - k]


def ema_opt(v, n):
    """EMA ของ list ที่มี None นำหน้า"""
    first = next((i for i, x in enumerate(v) if x is not None), len(v))
    return [None] * first + bot.ema_series(v[first:], n)


def ichimoku(d, t, k, b):
    h, l = d["h"], d["l"]
    ten, kij = mid(h, l, t), mid(h, l, k)
    a_raw = [None if x is None or y is None else (x + y) / 2 for x, y in zip(ten, kij)]
    return ten, kij, shift(a_raw, k), shift(mid(h, l, b), k)


# ------------------------------ signals ------------------------------
# คืน list สถานะที่ต้องการ ณ ปิดแท่ง i: 1 = Buy, -1 = Sell, 0 = ไม่ถือ
def sig_ichi_cloud(d, t, k, b, lo):
    _, _, sa, sb = ichimoku(d, t, k, b)
    out = []
    for c, x, y in zip(d["c"], sa, sb):
        out.append(0 if x is None or y is None else 1 if c > max(x, y) else -1 if c < min(x, y) else 0)
    return clip(out, lo)


def sig_ichi_tk(d, t, k, b, lo):
    ten, kij, _, _ = ichimoku(d, t, k, b)
    out, pos = [], 0
    for x, y in zip(ten, kij):
        if x is not None and y is not None and x != y:
            pos = 1 if x > y else -1
        out.append(pos)
    return clip(out, lo)


def sig_ichi_full(d, t, k, b, lo):
    """เข้าเมื่อ 3 อย่างตรงกัน: ราคาพ้นเมฆ + Tenkan/Kijun + Chikou | ออกเมื่อปิดข้าม Kijun"""
    c = d["c"]
    ten, kij, sa, sb = ichimoku(d, t, k, b)
    out, pos = [], 0
    for i in range(len(c)):
        if None not in (ten[i], kij[i], sa[i], sb[i]) and i >= k:
            if pos == 1 and c[i] < kij[i]:
                pos = 0
            elif pos == -1 and c[i] > kij[i]:
                pos = 0
            top, bot_ = max(sa[i], sb[i]), min(sa[i], sb[i])
            if c[i] > top and ten[i] > kij[i] and c[i] > c[i - k]:
                pos = 1
            elif c[i] < bot_ and ten[i] < kij[i] and c[i] < c[i - k]:
                pos = -1
        out.append(pos)
    return clip(out, lo)


def sig_macd(d, f, s, g, lo):
    a, b = bot.ema_series(d["c"], f), bot.ema_series(d["c"], s)
    m = [None if x is None or y is None else x - y for x, y in zip(a, b)]
    sg = ema_opt(m, g)
    return clip([0 if x is None or y is None else (1 if x > y else -1) for x, y in zip(m, sg)], lo)


def sig_supertrend(d, n, mult, lo):
    h, l, c = d["h"], d["l"], d["c"]
    atr = bot.atr_series(h, l, c, n)
    out, trend, fu, fl = [], 0, None, None
    for i in range(len(c)):
        if atr[i] is None:
            out.append(0)
            continue
        hl2 = (h[i] + l[i]) / 2
        ub, lb = hl2 + mult * atr[i], hl2 - mult * atr[i]
        if fu is None:
            fu, fl, trend = ub, lb, 1 if c[i] > hl2 else -1
        else:
            fu = ub if ub < fu or c[i - 1] > fu else fu
            fl = lb if lb > fl or c[i - 1] < fl else fl
            if trend == 1 and c[i] < fl:
                trend = -1
            elif trend == -1 and c[i] > fu:
                trend = 1
        out.append(trend)
    return clip(out, lo)


def sig_psar(d, step, mx, lo):
    h, l = d["h"], d["l"]
    out = [0]
    trend, sar, ep, af = 1, l[0], h[0], step
    for i in range(1, len(h)):
        sar = sar + af * (ep - sar)
        if trend == 1:
            sar = min(sar, l[i - 1], l[i - 2] if i > 1 else l[i - 1])
            if l[i] < sar:
                trend, sar, ep, af = -1, ep, l[i], step
            elif h[i] > ep:
                ep, af = h[i], min(af + step, mx)
        else:
            sar = max(sar, h[i - 1], h[i - 2] if i > 1 else h[i - 1])
            if h[i] > sar:
                trend, sar, ep, af = 1, ep, h[i], step
            elif l[i] < ep:
                ep, af = l[i], min(af + step, mx)
        out.append(trend if i > 30 else 0)
    return clip(out, lo)


def sig_dmi(d, n, thr, lo):
    """+DI > -DI และ ADX > thr → ตามทิศนั้น | ADX ต่ำ = ไม่ถือ"""
    h, l, c = d["h"], d["l"], d["c"]
    size = len(c)
    out = [0] * size
    s_tr = s_p = s_m = 0.0
    adx, dxs = None, []
    for i in range(1, size):
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm = up if up > dn and up > 0 else 0.0
        mdm = dn if dn > up and dn > 0 else 0.0
        tr = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
        if i <= n:
            s_tr, s_p, s_m = s_tr + tr, s_p + pdm, s_m + mdm
            if i < n:
                continue
        else:
            s_tr, s_p, s_m = s_tr - s_tr / n + tr, s_p - s_p / n + pdm, s_m - s_m / n + mdm
        if s_tr == 0:
            continue
        pdi, mdi = 100 * s_p / s_tr, 100 * s_m / s_tr
        dx = 100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0.0
        if adx is None:
            dxs.append(dx)
            if len(dxs) == n:
                adx = sum(dxs) / n
        else:
            adx = (adx * (n - 1) + dx) / n
        if adx is not None and adx > thr:
            out[i] = 1 if pdi > mdi else -1 if mdi > pdi else 0
    return clip(out, lo)


def sig_heikin(d, need, lo):
    """ถือตามสีแท่ง Heikin Ashi เมื่อสีเดียวกันติดกัน need แท่ง"""
    o, h, l, c = d["o"], d["h"], d["l"], d["c"]
    out, pos, ho, run_col, run_len = [], 0, (o[0] + c[0]) / 2, 0, 0
    for i in range(len(c)):
        hc = (o[i] + h[i] + l[i] + c[i]) / 4
        if i > 0:
            ho = (ho + prev_hc) / 2
        prev_hc = hc
        col = 1 if hc > ho else -1 if hc < ho else 0
        run_len = run_len + 1 if col == run_col and col != 0 else (1 if col else 0)
        run_col = col
        if col and run_len >= need:
            pos = col
        out.append(pos if i > 30 else 0)
    return clip(out, lo)


def sig_stoch(d, n, low, high, trend_n):
    """ย่อตัวในขาขึ้น: ราคาเหนือ SMA ยาว และ %D < low → Buy | ออกเมื่อ %D > high"""
    h, l, c = d["h"], d["l"], d["c"]
    k = [None if i < n - 1 or max(h[i - n + 1:i + 1]) == min(l[i - n + 1:i + 1]) else
         100 * (c[i] - min(l[i - n + 1:i + 1])) / (max(h[i - n + 1:i + 1]) - min(l[i - n + 1:i + 1]))
         for i in range(len(c))]
    dd = [None if i < 2 or None in k[i - 2:i + 1] else sum(k[i - 2:i + 1]) / 3 for i in range(len(c))]
    t = sma(c, trend_n)
    out, pos = [], 0
    for i in range(len(c)):
        if t[i] is not None and dd[i] is not None:
            if pos == 1 and dd[i] > high:
                pos = 0
            elif pos == 0 and c[i] > t[i] and dd[i] < low:
                pos = 1
        out.append(pos)
    return out


def build_families():
    ichi = ((9, 26, 52), (7, 22, 44), (10, 30, 60), (12, 24, 120), (20, 60, 120))
    macd = ((12, 26, 9), (8, 17, 9), (5, 35, 5), (19, 39, 9), (24, 52, 18))
    stp = ((7, 3.0), (10, 2.0), (10, 3.0), (14, 3.0), (20, 2.5), (20, 4.0))
    psar = ((0.02, 0.2), (0.01, 0.1), (0.02, 0.1), (0.005, 0.05), (0.01, 0.2))
    dmi = ((14, 0), (14, 15), (14, 20), (14, 25), (20, 20), (10, 20))
    fam = []
    for lo, tag in ((False, "L/S"), (True, "Long")):
        tl = lambda x: "/".join(map(str, x))
        fam.append((f"Ichimoku เมฆ {tag}", [(tl(p), lambda d, p=p, lo=lo: sig_ichi_cloud(d, *p, lo)) for p in ichi]))
        fam.append((f"Ichimoku TK {tag}", [(tl(p), lambda d, p=p, lo=lo: sig_ichi_tk(d, *p, lo)) for p in ichi]))
        fam.append((f"Ichimoku ครบ {tag}", [(tl(p), lambda d, p=p, lo=lo: sig_ichi_full(d, *p, lo)) for p in ichi]))
        fam.append((f"MACD {tag}", [(tl(p), lambda d, p=p, lo=lo: sig_macd(d, *p, lo)) for p in macd]))
        fam.append((f"Supertrend {tag}", [(f"{n}/{m}", lambda d, n=n, m=m, lo=lo: sig_supertrend(d, n, m, lo))
                                          for n, m in stp]))
        fam.append((f"Parabolic SAR {tag}", [(f"{a}/{m}", lambda d, a=a, m=m, lo=lo: sig_psar(d, a, m, lo))
                                             for a, m in psar]))
        fam.append((f"ADX/DMI {tag}", [(f"{n} ADX>{t}", lambda d, n=n, t=t, lo=lo: sig_dmi(d, n, t, lo))
                                       for n, t in dmi]))
        fam.append((f"Heikin Ashi {tag}", [(f"ติด {k} แท่ง", lambda d, k=k, lo=lo: sig_heikin(d, k, lo))
                                           for k in (1, 2, 3, 4)]))
    fam.append(("Stochastic ย่อตัว Long", [(f"{n} <{a} >{b} SMA{t}",
                                            lambda d, n=n, a=a, b=b, t=t: sig_stoch(d, n, a, b, t))
                                           for n in (5, 14) for a, b in ((20, 80), (10, 90)) for t in (100, 200)]))
    return fam


# ------------------------------ main ------------------------------
def test_instrument(inst, args, holder):
    p = bot.PRESETS.get(re.sub(r"[a-z]+$", "", inst).upper())
    if p is None:
        print(f"\n⚠ ไม่มีค่า preset ของ {inst} — ข้าม")
        return None
    bot.INSTRUMENT, bot.PIP, bot.CONTRACT, bot.DEFAULT_SPREAD = inst, p["PIP"], p["CONTRACT"], p["SPREAD"]
    try:
        bars = bot.closed_only(bt.load_or_fetch(holder, "D1", 1440, args.days, args.refresh), 1440)
    except bot.ExnessError as e:
        print(f"\n⚠ ดึงข้อมูล {inst} ไม่ได้: {e}")
        return None
    if len(bars) < WARMUP + 400:
        print(f"\n⚠ ข้อมูล {inst} ไม่พอ ({len(bars)} แท่ง)")
        return None

    costs = st.load_costs(SimpleNamespace(swap_long=None, swap_short=None, commission=None, no_costs=False), holder)
    if not args.with_swap:
        costs = dict(costs, swap_long=0.0, swap_short=0.0, desc=costs["desc"] + " | swap-free")
    cost_unit = (bot.DEFAULT_SPREAD * bot.PIP + costs["comm"]) / 2
    usd = bot.CONTRACT * float(args.volume)

    d = {"o": [b[1] for b in bars], "h": [b[2] for b in bars], "l": [b[3] for b in bars], "c": [b[4] for b in bars]}
    start = WARMUP + 1
    years = (bars[-1][0] - bars[start][0]).days / 365.25
    bh = measure(run(bars, [1] * len(bars), cost_unit, costs)[0], usd, start)
    seg = lambda m: " ".join(f"{x:>+7.0f}" for x in m["segs"])

    print(f"\n{'=' * 100}\n{inst} D1 | {bars[start][0]:%Y-%m-%d} → {bars[-1][0]:%Y-%m-%d} ({years:.1f} ปี) | "
          f"{args.volume} lot | {costs['desc']}")
    print(f"Buy & Hold: {bh['usd']:+,.0f} USD | MaxDD {bh['dd']:,.0f} | กำไร/MaxDD {bh['ratio']:.2f} | รายช่วง: {seg(bh)}")

    fams, rows = [], []
    for fname, configs in build_families():
        res = []
        for label, fn in configs:
            pnl, entries, held = run(bars, fn(d), cost_unit, costs)
            m = measure(pnl, usd, start)
            m.update(family=fname, label=label, entries=entries / years, ok=m["npos"] == SEGMENTS,
                     exposure=100 * held / (len(bars) - start))
            res.append(m)
            rows.append(dict(m, inst=inst))
        fams.append({"family": fname, "n": len(res), "pass": sum(r["ok"] for r in res),
                     "share": sum(r["ok"] for r in res) / len(res),
                     "med_usd": statistics.median(r["usd"] for r in res),
                     "worst": min(r["usd"] for r in res),
                     "med_dd": statistics.median(r["dd"] for r in res),
                     "med_ratio": statistics.median(r["ratio"] for r in res), "res": res})

    fams.sort(key=lambda f: (f["share"], f["med_ratio"]), reverse=True)
    print(f"\n{'ตระกูล':<24}{'ผ่าน':>7}{'USD กลาง':>10}{'USD แย่สุด':>11}{'MaxDD กลาง':>11}{'กำไร/DD':>9}  เทียบ B&H")
    print("-" * 86)
    for f in fams:
        mark = " ★" if f["share"] >= 0.7 and f["med_ratio"] > bh["ratio"] else ""
        print(f"{f['family']:<24}{f['pass']:>3}/{f['n']:<3}{f['med_usd']:>10.0f}{f['worst']:>11.0f}{f['med_dd']:>11.0f}"
              f"{f['med_ratio']:>9.2f}  {'ชนะ' if f['med_ratio'] > bh['ratio'] else 'แพ้'}{mark}")
    print("-" * 86)
    total = sum(f["n"] for f in fams)
    passed = sum(f["pass"] for f in fams)
    print(f"ผ่านทั้งหมด {passed}/{total} ชุดค่า | ถ้าเดาสุ่มล้วน ๆ คาดว่าผ่านราว {total / 2 ** SEGMENTS:.0f} ชุด "
          f"(ฝั่ง Long ได้เปรียบเองถ้าราคาขาขึ้น) | ★ = ทนทานและชนะ B&H")

    if args.detail:
        print(f"\n{'ตระกูล':<24}{'ค่า':<18}{'เข้า/ปี':>8}{'ถือ%':>6}{'USD':>8}{'MaxDD':>8}{'กำไร/DD':>8}   กำไรรายช่วง")
        for f in fams:
            for r in f["res"]:
                print(f"{r['family']:<24}{r['label']:<18}{r['entries']:>8.1f}{r['exposure']:>6.0f}{r['usd']:>8.0f}"
                      f"{r['dd']:>8.0f}{r['ratio']:>8.2f}   {seg(r)}{'  ✓' if r['ok'] else ''}")
            print()
    return {"inst": inst, "bh": bh, "fams": {f["family"]: f for f in fams}, "rows": rows}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--instruments", default="XAUUSD,EURUSD,BTCUSD")
    ap.add_argument("--days", type=int, default=2100, help="ย้อนหลังกี่วัน (Exness มีราว 6 ปี)")
    ap.add_argument("--volume", default="0.01")
    ap.add_argument("--with-swap", action="store_true", help="หัก swap (ค่าเริ่มต้น: บัญชี swap-free)")
    ap.add_argument("--detail", action="store_true", help="แสดงทุกชุดค่า")
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args()

    holder, results = [], []
    for inst in [x.strip() for x in args.instruments.split(",") if x.strip()]:
        r = test_instrument(inst, args, holder)
        if r:
            results.append(r)
    if not results:
        sys.exit("ไม่มีผลทดสอบ")

    if len(results) > 1:
        print(f"\n{'=' * 100}\nสรุปข้ามคู่เงิน (ผ่าน/ทั้งหมด, ★ = ผ่าน ≥70% และชนะ B&H)")
        head = f"{'ตระกูล':<24}" + "".join(f"{r['inst']:>12}" for r in results)
        print(head + "\n" + "-" * len(head))
        names = list(results[0]["fams"])
        names.sort(key=lambda n: -sum(r["fams"][n]["share"] for r in results))
        for n in names:
            cells = ""
            for r in results:
                f = r["fams"][n]
                star = "★" if f["share"] >= 0.7 and f["med_ratio"] > r["bh"]["ratio"] else " "
                cells += f"{f['pass']:>9}/{f['n']}{star}"
            print(f"{n:<24}{cells}")
        robust = [n for n in names if sum(r["fams"][n]["share"] >= 0.7 and r["fams"][n]["med_ratio"]
                                          > r["bh"]["ratio"] for r in results) >= 2]
        print("\nข้อสรุป: " + (f"ตระกูลที่ผ่านเกณฑ์อย่างน้อย 2 คู่: {', '.join(robust)} — น่าศึกษาต่อ"
                               if robust else "ไม่มีตระกูลไหนผ่านเกณฑ์ได้มากกว่า 1 คู่ — "
                               "ผลที่ดูดีในคู่เดียวมีโอกาสเป็นความบังเอิญสูง"))

    with open("indicator_search_results.csv", "w", newline="", encoding="utf-8-sig") as fcsv:
        w = csv.writer(fcsv)
        w.writerow(["instrument", "family", "params", "entries_per_year", "exposure%", "usd", "maxdd", "ratio", "pass"]
                   + [f"seg{k + 1}" for k in range(SEGMENTS)])
        for r in results:
            for x in r["rows"]:
                w.writerow([x["inst"], x["family"], x["label"], round(x["entries"], 1), round(x["exposure"]),
                            round(x["usd"], 2), round(x["dd"], 2), round(x["ratio"], 2), int(x["ok"])]
                           + [round(s, 2) for s in x["segs"]])
    print("บันทึกผลทั้งหมด: indicator_search_results.csv")


if __name__ == "__main__":
    main()
