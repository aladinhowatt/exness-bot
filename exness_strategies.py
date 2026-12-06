#!/usr/bin/env python3
"""
เปรียบเทียบหลายกลยุทธ์บนข้อมูลชุดเดียวกัน + ทดสอบแบบแบ่งครึ่ง (walk-forward)
ใช้ข้อมูลที่ exness_backtest.py ดึงเก็บไว้ (backtest_candles_<INSTRUMENT>_<TF>.csv)
และค่าตั้งต้นจาก exness_api_bot.py (INSTRUMENT, TIMEFRAME, TREND_TIMEFRAME, VOLUME ...)

วิธีใช้:
    python exness_strategies.py                    # ใช้ข้อมูล 730 วัน
    python exness_strategies.py --spread 1         # spread (หน่วย PIP)
    (swap/ค่าคอมดึงจากบัญชีจริงผ่าน API อัตโนมัติ หรือกำหนดเอง: --swap-long -1778.7 --swap-short 0 --commission 2)
    python exness_strategies.py --no-costs         # ไม่หัก swap/ค่าคอม (เทียบดูผลกระทบ)

กลยุทธ์ที่ทดสอบ:
  1. Donchian Breakout   — ทะลุกรอบสูงสุด/ต่ำสุด 55 แท่ง ออกเมื่อหลุดกรอบ 20 แท่ง (แบบ Turtle)
  2. Donchian + เทรนด์ D1 — เหมือนข้อ 1 แต่เล่นตามเทรนด์ใหญ่เท่านั้น
  3. RSI Pullback        — เทรนด์ใหญ่ขึ้น + RSI ย่อต่ำกว่า 30 แล้วเด้ง → Buy (ขาลงกลับกัน)
  4. EMA Pullback        — เทรนด์ใหญ่ขึ้น + ราคาย่อแตะ EMA20 แล้วปิดเหนือ → Buy
  5. Bollinger Reversion — หลุดขอบล่างแล้วกลับเข้า → Buy ออกที่เส้นกลาง (ขากลับกัน)
  6. Bollinger + ADX<20  — เหมือนข้อ 5 แต่เล่นเฉพาะตอนตลาดออกข้าง
  7. ตามเทรนด์ D1 (Long/Short) — ถือตามทิศ EMA ของ D1 ตลอด
  8. ตามเทรนด์ D1 (Long only)  — ถือ Buy เฉพาะตอน D1 ขาขึ้น นอกนั้นถือเงินสด
  9. Buy & Hold          — ซื้อแล้วถือ (ใช้เป็นเกณฑ์เทียบ)

คำแนะนำในการอ่านผล: กลยุทธ์ที่ใช้ได้ควร PF > 1 ทั้ง 'ครึ่งแรก' และ 'ครึ่งหลัง'
ถ้าดีแค่ครึ่งเดียว = น่าจะบังเอิญ
"""

import argparse
import csv
import math
import os
import sys
from datetime import timedelta

WEEKDAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]

import exness_api_bot as bot
import exness_backtest as bt


# ------------------------------ indicators ------------------------------
def rolling_max(vals, n):
    """ค่าสูงสุดของ n แท่ง 'ก่อนหน้า' (ไม่รวมแท่งปัจจุบัน)"""
    return [None if i < n else max(vals[i - n:i]) for i in range(len(vals))]


def rolling_min(vals, n):
    return [None if i < n else min(vals[i - n:i]) for i in range(len(vals))]


def rsi_series(closes, n=14):
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    gains = [max(closes[i] - closes[i - 1], 0) for i in range(1, len(closes))]
    losses = [max(closes[i - 1] - closes[i], 0) for i in range(1, len(closes))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for i in range(n, len(closes)):
        if i > n:
            ag = (ag * (n - 1) + gains[i - 1]) / n
            al = (al * (n - 1) + losses[i - 1]) / n
        out[i] = 100 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def bollinger(closes, n=20, k=2.0):
    mid, up, lo = [None] * len(closes), [None] * len(closes), [None] * len(closes)
    for i in range(n - 1, len(closes)):
        w = closes[i - n + 1:i + 1]
        m = sum(w) / n
        sd = math.sqrt(sum((x - m) ** 2 for x in w) / n)
        mid[i], up[i], lo[i] = m, m + k * sd, m - k * sd
    return mid, up, lo


# ------------------------------ strategies ------------------------------
# แต่ละกลยุทธ์คืน (enter, exit_long, exit_short, sl_atr, tp_atr)
#   enter[i] = 1 Buy / -1 Sell / 0 ไม่ทำ  (คิดจากแท่ง i ที่ปิดแล้ว → ทำที่ราคาเปิดแท่ง i+1)

def s_donchian(d, use_trend=False, n_in=55, n_out=20):
    c, tr = d["c"], d["trend"]
    hh, ll = rolling_max(d["h"], n_in), rolling_min(d["l"], n_in)
    xh, xl = rolling_max(d["h"], n_out), rolling_min(d["l"], n_out)
    N = len(c)
    enter, el, es = [0] * N, [False] * N, [False] * N
    for i in range(1, N):
        if hh[i] is None or hh[i - 1] is None:
            continue
        up_ok = not use_trend or tr[i] == "up"
        dn_ok = not use_trend or tr[i] == "down"
        if c[i] > hh[i] and c[i - 1] <= hh[i - 1] and up_ok:
            enter[i] = 1
        elif c[i] < ll[i] and c[i - 1] >= ll[i - 1] and dn_ok:
            enter[i] = -1
        el[i] = c[i] < xl[i] or (use_trend and tr[i] == "down")
        es[i] = c[i] > xh[i] or (use_trend and tr[i] == "up")
    return enter, el, es, 2.0, None


def s_rsi_pullback(d):
    c, tr, r = d["c"], d["trend"], d["rsi"]
    N = len(c)
    enter, el, es = [0] * N, [False] * N, [False] * N
    for i in range(1, N):
        if r[i] is None or r[i - 1] is None:
            continue
        if tr[i] == "up" and r[i - 1] < 30 <= r[i]:
            enter[i] = 1
        elif tr[i] == "down" and r[i - 1] > 70 >= r[i]:
            enter[i] = -1
        el[i] = r[i] >= 65
        es[i] = r[i] <= 35
    return enter, el, es, 2.0, None


def s_ema_pullback(d):
    c, l, h, tr = d["c"], d["l"], d["h"], d["trend"]
    e20, e50 = d["ema20"], d["ema50"]
    N = len(c)
    enter = [0] * N
    for i in range(N):
        if e50[i] is None:
            continue
        if tr[i] == "up" and c[i] > e50[i] and l[i] <= e20[i] < c[i]:
            enter[i] = 1
        elif tr[i] == "down" and c[i] < e50[i] and h[i] >= e20[i] > c[i]:
            enter[i] = -1
    return enter, [False] * N, [False] * N, 2.0, 3.0


def s_bollinger(d, adx_max=None):
    c, adx = d["c"], d["adx"]
    mid, up, lo = d["bb"]
    N = len(c)
    enter, el, es = [0] * N, [False] * N, [False] * N
    for i in range(1, N):
        if lo[i - 1] is None:
            continue
        ranging = adx_max is None or (adx[i] is not None and adx[i] < adx_max)
        if ranging and c[i - 1] < lo[i - 1] and c[i] > lo[i]:
            enter[i] = 1
        elif ranging and c[i - 1] > up[i - 1] and c[i] < up[i]:
            enter[i] = -1
        el[i] = c[i] >= mid[i]
        es[i] = c[i] <= mid[i]
    return enter, el, es, 2.0, None


def s_trend_regime(d, long_only=False):
    tr = d["trend"]
    N = len(tr)
    enter = [1 if t == "up" else (-1 if t == "down" and not long_only else 0) for t in tr]
    el = [t != "up" for t in tr]
    es = [t != "down" for t in tr]
    return enter, el, es, None, None


def s_buy_hold(d):
    N = len(d["c"])
    enter = [0] * N
    enter[0] = 1
    return enter, [False] * N, [False] * N, None, None


STRATEGIES = [
    ("1 Donchian Breakout", lambda d: s_donchian(d)),
    ("2 Donchian + เทรนด์", lambda d: s_donchian(d, use_trend=True)),
    ("3 RSI Pullback", s_rsi_pullback),
    ("4 EMA Pullback", s_ema_pullback),
    ("5 Bollinger Revert", lambda d: s_bollinger(d)),
    ("6 Bollinger+ADX<20", lambda d: s_bollinger(d, adx_max=20)),
    ("7 เทรนด์ D1 L/S", lambda d: s_trend_regime(d)),
    ("8 เทรนด์ D1 Long", lambda d: s_trend_regime(d, long_only=True)),
    ("9 Buy & Hold", s_buy_hold),
]
LABELS_EN = ["Donchian", "Donchian+Trend", "RSI Pullback", "EMA Pullback", "Bollinger",
             "Bollinger+ADX", "D1 Trend L/S", "D1 Trend Long", "Buy & Hold"]


# ------------------------------ engine ------------------------------
def swap_nights(et, t, mult):
    """จำนวนคืนที่โดน swap (นับตามตัวคูณรายวัน เช่น ศุกร์ x3)"""
    n, d = 0, et.date()
    while d < t.date():
        n += mult.get(WEEKDAYS[d.weekday()], 1)
        d += timedelta(days=1)
    return n


def simulate(bars, atr, plan, spread, costs):
    enter, exit_long, exit_short, sl_atr, tp_atr = plan
    trades, pos = [], None

    def close(price, t, reason):
        side, entry, et, _, _ = pos
        diff = (price - entry) if side == 1 else (entry - price)
        nights = swap_nights(et, t, costs["mult"])
        swap = (costs["swap_long"] if side == 1 else costs["swap_short"]) * nights   # หน่วยราคา (+ได้ / -จ่าย)
        comm = costs["comm"]
        trades.append({"side": "buy" if side == 1 else "sell", "entry_time": et, "exit_time": t,
                       "entry": entry, "exit": price, "pips": (diff + swap - comm) / bot.PIP,
                       "swap_pips": swap / bot.PIP, "comm_pips": comm / bot.PIP, "reason": reason})

    for i in range(len(bars) - 1):
        t, o, h, l, _ = bars[i + 1]
        if pos:
            side = pos[0]
            if (side == 1 and (exit_long[i] or enter[i] == -1)) or \
               (side == -1 and (exit_short[i] or enter[i] == 1)):
                close(o if side == 1 else o + spread, t, "signal")
                pos = None
        if pos is None and enter[i]:
            side = enter[i]
            a = atr[i]
            if sl_atr and not a:
                continue
            entry = o + spread if side == 1 else o
            sl = entry - side * sl_atr * a if sl_atr else None
            tp = entry + side * tp_atr * a if tp_atr else None
            pos = (side, entry, t, sl, tp)
        if pos:
            side, _, _, sl, tp = pos
            if side == 1:
                if sl is not None and l <= sl:
                    close(sl, t, "SL"); pos = None
                elif tp is not None and h >= tp:
                    close(tp, t, "TP"); pos = None
            else:
                if sl is not None and h + spread >= sl:
                    close(sl, t, "SL"); pos = None
                elif tp is not None and l + spread <= tp:
                    close(tp, t, "TP"); pos = None
    if pos:
        last = bars[-1]
        close(last[4] if pos[0] == 1 else last[4] + spread, last[0], "end")
    return trades


def load_costs(args, holder):
    """ต้นทุน: swap (points/lot/คืน) และค่าคอม (USD/lot/ข้าง) → แปลงเป็นหน่วยราคาต่อ 1 หน่วยสัญญา"""
    zero = {"swap_long": 0.0, "swap_short": 0.0, "comm": 0.0, "mult": {}, "desc": "ไม่หัก swap/ค่าคอม"}
    if args.no_costs:
        return zero
    sl, ss, cm, mult, digits = args.swap_long, args.swap_short, args.commission, {}, None
    if sl is None or ss is None or cm is None:
        try:
            if not holder:
                holder.append(bt.make_client())
            cond = holder[0].conditions(bot.INSTRUMENT)
            f = lambda k: bot.find_key(cond, k)
            sl = float(f("swap_long") or 0) if sl is None else sl
            ss = float(f("swap_short") or 0) if ss is None else ss
            if cm is None:
                cv = f("commission_value") or {}
                cm = float(cv.get("amount", 0)) if isinstance(cv, dict) else 0.0
                if f("commission_type") == "per_lot_per_trade":
                    cm /= 2
            digits = int(f("point_digits") or 2)
            mult = {m["day"]: int(m["multiplier"]) for m in (f("swap_multipliers") or [])}
            print(f"ดึงต้นทุนจากบัญชีจริง: swap L/S {sl}/{ss} points, ค่าคอม ${cm}/lot/ข้าง, ทศนิยม {digits}")
        except (bot.ExnessError, KeyError, ValueError, TypeError) as e:
            print(f"⚠ ดึงต้นทุนจาก API ไม่ได้ ({e}) — ไม่หัก swap/ค่าคอม")
            return zero
    point = 10 ** -(digits if digits is not None else 2)
    contract = bot.CONTRACT
    per_night_long = sl * point          # หน่วยราคาต่อ 1 หน่วยสัญญาต่อคืน
    per_night_short = ss * point
    usd_lot_night = sl * point * contract
    return {
        "swap_long": per_night_long, "swap_short": per_night_short,
        "comm": 2 * cm / contract, "mult": mult,
        "desc": (f"swap Buy {usd_lot_night:+.2f} / Sell {ss * point * contract:+.2f} USD ต่อ lot ต่อคืน"
                 f" | ค่าคอม ${2 * cm:g}/lot ไปกลับ"),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=730)
    ap.add_argument("--spread", type=float, default=bot.DEFAULT_SPREAD, help="spread (หน่วย PIP)")
    ap.add_argument("--swap-long", type=float, help="swap ฝั่ง Buy (points ต่อ lot ต่อคืน)")
    ap.add_argument("--swap-short", type=float, help="swap ฝั่ง Sell (points ต่อ lot ต่อคืน)")
    ap.add_argument("--commission", type=float, help="ค่าคอม USD ต่อ lot ต่อข้าง")
    ap.add_argument("--no-costs", action="store_true", help="ไม่หัก swap/ค่าคอม")
    ap.add_argument("--ema-test", default="20,30,50,100,150,200", help="ค่า EMA ที่ใช้ทดสอบความทนทาน")
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args()

    holder = []
    try:
        bars = bt.load_or_fetch(holder, bot.TIMEFRAME, bot.TF_MINUTES, args.days, args.refresh)
        ema_list = sorted({int(x) for x in args.ema_test.split(",") if x.strip()} | {bot.TREND_EMA})
        warm = max(ema_list) * bot.TREND_TF_MINUTES / 1440 * 1.5 + 5
        tbars = bt.load_or_fetch(holder, bot.TREND_TIMEFRAME, bot.TREND_TF_MINUTES,
                                 int(args.days + warm), args.refresh)
    except bot.ExnessError as e:
        sys.exit(f"ผิดพลาด: {e}")
    if len(bars) < 300:
        sys.exit(f"ข้อมูลไม่พอ ({len(bars)} แท่ง)")

    costs = load_costs(args, holder)
    h, l, c = [b[2] for b in bars], [b[3] for b in bars], [b[4] for b in bars]
    d = {
        "h": h, "l": l, "c": c,
        "trend": bt.trend_per_bar(bars, tbars),
        "rsi": rsi_series(c, 14),
        "ema20": bot.ema_series(c, 20), "ema50": bot.ema_series(c, 50),
        "bb": bollinger(c, 20, 2.0),
        "adx": bot.adx_series(h, l, c, 14),
    }
    atr = bot.atr_series(h, l, c, 14)
    spread = args.spread * bot.PIP
    usd_per_pip = bot.PIP * bot.CONTRACT * float(bot.VOLUME)
    mid_time = bars[0][0] + (bars[-1][0] - bars[0][0]) / 2

    print(f"\n{bot.INSTRUMENT} {bot.TIMEFRAME} | เทรนด์ {bot.TREND_TIMEFRAME} EMA{bot.TREND_EMA} | "
          f"{bars[0][0]:%Y-%m-%d} → {bars[-1][0]:%Y-%m-%d} | แบ่งครึ่งที่ {mid_time:%Y-%m-%d}")
    print(f"spread {args.spread} PIP | {costs['desc']} | {bot.VOLUME} lot\n")
    hdr = (f"{'กลยุทธ์':<22}{'เทรด':>6}{'ชนะ%':>7}{'PF':>6}{'USD':>9}{'MaxDD$':>8}"
           f"{'PF ครึ่งแรก':>12}{'PF ครึ่งหลัง':>13}{'USD ครึ่งหลัง':>14}{'swap$':>8}")
    print(hdr)
    print("-" * 105)

    all_results = []
    for name, fn in STRATEGIES:
        trades = simulate(bars, atr, fn(d), spread, costs)
        swap_usd = sum(t["swap_pips"] for t in trades) * usd_per_pip
        s = bt.stats(trades, usd_per_pip)
        s1 = bt.stats([t for t in trades if t["entry_time"] < mid_time], usd_per_pip)
        s2 = bt.stats([t for t in trades if t["entry_time"] >= mid_time], usd_per_pip)
        both = s1["pf"] > 1 and s2["pf"] > 1 and s1["trades"] >= 10 and s2["trades"] >= 10
        print(f"{name:<22}{s['trades']:>6}{s['win%']:>7}{s['pf']:>6}{s['net_usd']:>9.2f}{s['maxdd_usd']:>8.2f}"
              f"{s1['pf']:>12}{s2['pf']:>13}{s2['net_usd']:>14.2f}{swap_usd:>8.1f}{'  ✓' if both else ''}")
        all_results.append((name, trades))
    print("-" * 105)
    print("✓ = PF > 1 ทั้งสองครึ่ง และมีเทรดครึ่งละ 10 ไม้ขึ้นไป (ผ่านเกณฑ์ขั้นต้น)")
    print("Buy & Hold มีไว้เทียบ: ถ้ากลยุทธ์ไหนแพ้ Buy & Hold มาก ก็ไม่คุ้มที่จะรันบอท")

    # ---------- ทดสอบความทนทาน: เปลี่ยนค่า EMA ของเทรนด์ใหญ่ ----------
    print(f"\n===== ความทนทาน: กลยุทธ์ตามเทรนด์ {bot.TREND_TIMEFRAME} เมื่อเปลี่ยนค่า EMA =====")
    print(f"{'EMA':>5} | {'L/S เทรด':>8} {'PF':>5} {'USD':>9} {'ครึ่งแรก':>8} {'ครึ่งหลัง':>9} | "
          f"{'Long เทรด':>9} {'PF':>5} {'USD':>9} {'ครึ่งแรก':>8} {'ครึ่งหลัง':>9}")
    original = bot.TREND_EMA
    for n in ema_list:
        bot.TREND_EMA = n
        dd = dict(d, trend=bt.trend_per_bar(bars, tbars))
        row = f"{n:>5} |"
        for long_only in (False, True):
            tr_ = simulate(bars, atr, s_trend_regime(dd, long_only), spread, costs)
            s = bt.stats(tr_, usd_per_pip)
            a = bt.stats([t for t in tr_ if t["entry_time"] < mid_time], usd_per_pip)
            b = bt.stats([t for t in tr_ if t["entry_time"] >= mid_time], usd_per_pip)
            row += (f" {s['trades']:>8} {s['pf']:>5} {s['net_usd']:>9.2f} {a['pf']:>8} {b['pf']:>9} |")
        print(row.rstrip("|") + ("  ← ค่าในบอท" if n == original else ""))
    bot.TREND_EMA = original
    print("ถ้า PF > 1 เกือบทุกค่า EMA = กลยุทธ์ทนทาน / ถ้าดีแค่บางค่า = น่าจะบังเอิญ")

    with open("strategies_trades.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["strategy", "side", "entry_time", "exit_time", "entry", "exit", "pips", "reason"])
        for name, trades in all_results:
            for t in trades:
                w.writerow([name, t["side"], t["entry_time"], t["exit_time"], t["entry"], t["exit"],
                            round(t["pips"], 1), t["reason"]])
    print("\nบันทึกรายการเทรดทุกกลยุทธ์: strategies_trades.csv")

    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return
    plt.figure(figsize=(12, 5.5))
    for (name, trades), label in zip(all_results, LABELS_EN):
        eq, xs, ys = 0.0, [bars[0][0]], [0.0]
        for t in trades:
            eq += t["pips"] * usd_per_pip
            xs.append(t["exit_time"]); ys.append(eq)
        style = "--" if label == "Buy & Hold" else "-"
        plt.plot(xs, ys, style, linewidth=1.5, label=label)
    plt.axhline(0, color="#999", linewidth=0.8)
    plt.axvline(mid_time, color="#555", linewidth=0.8, linestyle=":")
    plt.text(mid_time, plt.ylim()[1], " 2nd half →", va="top", fontsize=9, color="#555")
    plt.title(f"Strategy comparison — {bot.INSTRUMENT} {bot.TIMEFRAME} (USD @ {bot.VOLUME} lot)")
    plt.legend(fontsize=8, ncol=3)
    plt.grid(alpha=0.25)
    plt.tight_layout()
    plt.savefig("strategies_equity.png", dpi=130)
    print("บันทึกกราฟ: strategies_equity.png")


if __name__ == "__main__":
    main()
