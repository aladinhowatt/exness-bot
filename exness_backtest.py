#!/usr/bin/env python3
"""
Backtest กลยุทธ์ MA Crossover + ตัวกรองเทรนด์ ด้วยข้อมูลกราฟจริงจาก Exness API
ใช้ไฟล์ exness_api_bot.py และ exness_config.env (วางไว้โฟลเดอร์เดียวกัน)
ค่ากลยุทธ์/ตัวกรองทั้งหมดอ่านจาก exness_api_bot.py

วิธีใช้:
    python exness_backtest.py                 # ย้อนหลัง 180 วัน เทียบ มี/ไม่มี ตัวกรอง
    python exness_backtest.py --days 730      # ย้อนหลัง 2 ปี
    python exness_backtest.py --grid          # ลองหลายค่า MA / SL / TP (ใช้ตัวกรองตามค่าในบอท)
    python exness_backtest.py --spread 1.2    # กำหนด spread (pips) เอง
    python exness_backtest.py --refresh       # ดึงข้อมูลใหม่จาก API

ผลลัพธ์: ตารางเทียบบนจอ + backtest_trades.csv (+ backtest_equity.png ถ้ามี matplotlib)
"""

import argparse
import csv
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import exness_api_bot as bot

CACHE_FILE = "backtest_candles_{inst}_{tf}.csv"
BARS_PER_REQUEST = 300     # ปรับอัตโนมัติตาม limit ของบัญชี


# ----------------------------- ดึงข้อมูล -----------------------------
def make_client():
    bot.load_config()
    cli = bot.ExnessClient(os.environ["EXN_API_KEY"], bot.load_private_key(os.environ["EXN_PRIVATE_KEY"]),
                           os.environ["EXN_ACCOUNT_ID"], os.environ["EXN_DISCOVERY_BASE_URL"])
    cli.discover()
    global BARS_PER_REQUEST
    try:
        lim = bot.find_key(api_get(cli, f"/v1/configuration/accounts/{cli.account_id}/limits"),
                           "max_candles_per_request")
        if lim:
            BARS_PER_REQUEST = max(50, min(int(lim) - 5, 1000))
            print(f"limit แท่งเทียนต่อคำขอ: {lim} → ใช้ {BARS_PER_REQUEST}")
    except (bot.ExnessError, ValueError, TypeError) as e:
        print(f"อ่าน limit ไม่ได้ ใช้ค่า {BARS_PER_REQUEST}: {e}")
    return cli


def api_get(cli, path, query=None, tries=6):
    """GET พร้อมรอแล้วลองใหม่เมื่อโดน rate limit / เซิร์ฟเวอร์ไม่ว่าง"""
    for k in range(tries):
        try:
            return cli.request("GET", path, query)
        except bot.ExnessError as e:
            if e.status in (429, 500, 502, 503, 504) and k < tries - 1:
                wait = 2 ** k
                print(f"\n  (HTTP {e.status} — รอ {wait} วินาทีแล้วลองใหม่)", end="", flush=True)
                time.sleep(wait)
                continue
            raise


def fetch_history(cli, timeframe, tf_minutes, days):
    chunk = timedelta(minutes=tf_minutes * BARS_PER_REQUEST)
    end = datetime.now(timezone.utc).replace(microsecond=0)
    start_limit = end - timedelta(days=days)
    bars, empty = {}, 0
    while end > start_limit and empty < 4:
        start = max(end - chunk, start_limit)
        try:
            resp = api_get(cli, f"/v1/market-data/accounts/{cli.account_id}/candles", {
                "instrument": bot.INSTRUMENT, "timeframe": timeframe,
                "from": start.isoformat(), "to": end.isoformat(), "price_type": "bid",
            })
            time.sleep(0.3)
        except bot.ExnessError as e:
            print(f"\nหยุดดึง {timeframe} ที่ {start:%Y-%m-%d}: {e}")
            break
        got = bot.parse_ohlc(resp)
        empty = 0 if got else empty + 1
        for b in got:
            bars[b[0]] = b
        print(f"\rดึง {timeframe}... ถึง {start:%Y-%m-%d} รวม {len(bars)} แท่ง", end="", flush=True)
        end = start
    print()
    return [bars[k] for k in sorted(bars)]


def load_or_fetch(cli_holder, timeframe, tf_minutes, days, refresh):
    path = CACHE_FILE.format(inst=bot.INSTRUMENT, tf=timeframe)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    if os.path.exists(path) and not refresh:
        with open(path, encoding="utf-8") as f:
            data = [(datetime.fromisoformat(r[0]), *map(float, r[1:])) for r in csv.reader(f)]
        if data and data[0][0] <= cutoff + timedelta(days=4):
            print(f"ใช้ข้อมูล {timeframe} ที่บันทึกไว้ ({path})")
            return [b for b in data if b[0] >= cutoff]
    if not cli_holder:
        cli_holder.append(make_client())
    data = fetch_history(cli_holder[0], timeframe, tf_minutes, days)
    if data and data[0][0] <= cutoff + timedelta(days=4):
        with open(path, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows([(b[0].isoformat(), *b[1:]) for b in data])
    else:
        got = f"{data[0][0]:%Y-%m-%d}" if data else "ไม่ได้เลย"
        print(f"⚠ ได้ข้อมูล {timeframe} ไม่ครบ (ต้องการตั้งแต่ {cutoff:%Y-%m-%d}, ได้ถึง {got}) — ไม่บันทึก cache")
    return data


# ----------------------------- ตัวกรอง -----------------------------
def trend_per_bar(bars, trend_bars):
    """เทรนด์ที่ 'รู้ได้จริง' ณ ตอนแท่ง M15 แต่ละแท่งปิด (ใช้เฉพาะแท่ง H4 ที่ปิดแล้ว)"""
    closes = [b[4] for b in trend_bars]
    ema = bot.ema_series(closes, bot.TREND_EMA)
    tf_main = timedelta(minutes=bot.TF_MINUTES)
    tf_trend = timedelta(minutes=bot.TREND_TF_MINUTES)
    out, j, cur = [], 0, None
    for b in bars:
        signal_time = b[0] + tf_main
        while j < len(trend_bars) and trend_bars[j][0] + tf_trend <= signal_time:
            if ema[j] is not None:
                cur = "up" if closes[j] > ema[j] else "down" if closes[j] < ema[j] else None
            j += 1
        out.append(cur)
    return out


# ----------------------------- จำลองเทรด -----------------------------
def simulate(bars, fast, slow, sl_k, tp_k, spread_pips, pip,
             trend=None, adx=None, use_trend=False, use_adx=False, atr=None, mode="pips"):
    """
    ตรรกะเดียวกับบอท:
      - สัญญาณ MA ตัดกันบนแท่งที่ปิด → ทำที่ราคาเปิดแท่งถัดไป
      - สัญญาณสวนทาง → ปิดของเดิมเสมอ / เปิดใหม่เฉพาะเมื่อผ่านตัวกรอง
      - SL/TP: mode "pips" = sl_k/tp_k pips, mode "atr" = sl_k/tp_k x ATR ณ แท่งสัญญาณ
      - SL/TP เช็กจาก high/low ถ้าโดนทั้งคู่ในแท่งเดียว นับเป็น SL (มองแง่ร้าย)
      - ราคาเป็น bid: Buy เข้าที่ ask / Sell ออกที่ ask
    """
    closes = [b[4] for b in bars]
    sp = spread_pips * pip
    trades, pos = [], None
    blocked = 0

    def close_trade(exit_price, t, reason):
        side, entry, et = pos
        pips = (exit_price - entry) / pip if side == "buy" else (entry - exit_price) / pip
        trades.append({"side": side, "entry_time": et, "exit_time": t, "entry": entry,
                       "exit": exit_price, "pips": round(pips, 1), "reason": reason})

    fsum = ssum = 0.0
    prev_diff = None
    for i in range(len(bars) - 1):
        fsum += closes[i] - (closes[i - fast] if i >= fast else 0)
        ssum += closes[i] - (closes[i - slow] if i >= slow else 0)
        t, o, h, l, _ = bars[i + 1]

        signal = None
        if i >= slow - 1:
            diff = fsum / fast - ssum / slow
            if prev_diff is not None:
                if prev_diff <= 0 < diff:
                    signal = "buy"
                elif prev_diff >= 0 > diff:
                    signal = "sell"
            prev_diff = diff

        if signal:
            if pos and pos[0] != signal:
                close_trade(o if pos[0] == "buy" else o + sp, t, "reverse")
                pos = None
            if pos is None:
                ok, _ = bot.filter_check(signal, trend[i] if trend else None,
                                         adx[i] if adx else None, use_trend, use_adx)
                if mode == "atr":
                    a = atr[i] if atr else None
                    dist = (sl_k * a, tp_k * a) if a else None
                else:
                    dist = (sl_k * pip, tp_k * pip)
                if ok and dist:
                    pos = (signal, o + sp if signal == "buy" else o, t)
                    sl_d, tp_d = dist
                else:
                    blocked += 1

        if pos:
            side, entry, _ = pos
            if side == "buy":
                sl, tp = entry - sl_d, entry + tp_d
                if l <= sl:
                    close_trade(sl, t, "SL"); pos = None
                elif h >= tp:
                    close_trade(tp, t, "TP"); pos = None
            else:
                sl, tp = entry + sl_d, entry - tp_d
                if h + sp >= sl:
                    close_trade(sl, t, "SL"); pos = None
                elif l + sp <= tp:
                    close_trade(tp, t, "TP"); pos = None

    if pos:
        last = bars[-1]
        close_trade(last[4] if pos[0] == "buy" else last[4] + sp, last[0], "end")
    return trades, blocked


def stats(trades, usd_per_pip):
    if not trades:
        return {"trades": 0, "win%": 0.0, "net_pips": 0.0, "net_usd": 0.0, "pf": 0.0, "maxdd_usd": 0.0}
    pips = [t["pips"] for t in trades]
    wins = [p for p in pips if p > 0]
    losses = [-p for p in pips if p <= 0]
    eq = peak = dd = 0.0
    for p in pips:
        eq += p * usd_per_pip
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return {
        "trades": len(pips),
        "win%": round(100 * len(wins) / len(pips), 1),
        "net_pips": round(sum(pips), 1),
        "net_usd": round(sum(pips) * usd_per_pip, 2),
        "pf": round(sum(wins) / sum(losses), 2) if sum(losses) else float("inf"),
        "maxdd_usd": round(dd, 2),
    }


def save_outputs(results, usd_per_pip):
    best_name, best_trades = results[-1]
    with open("backtest_trades.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["side", "entry_time", "exit_time", "entry", "exit", "pips", "reason"])
        w.writeheader()
        w.writerows(best_trades)
    print(f"\nบันทึกรายการเทรด ({best_name}): backtest_trades.csv")
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("(ติดตั้ง matplotlib เพื่อได้กราฟ equity: pip install matplotlib)")
        return
    colors = ["#9aa0a6", "#2a6fdb", "#e8a33d", "#1e9e6a"]
    labels = ["No filter", f"Trend {bot.TREND_TIMEFRAME} EMA{bot.TREND_EMA}", f"ADX >= {bot.ADX_MIN}", "Trend + ADX"]
    plt.figure(figsize=(11, 4.8))
    for (_, trades), c, name in zip(results, colors, labels):
        eq, xs, ys = 0.0, [], []
        for t in trades:
            eq += t["pips"] * usd_per_pip
            xs.append(t["exit_time"]); ys.append(eq)
        if xs:
            plt.plot(xs, ys, color=c, linewidth=1.6, label=name)
    plt.axhline(0, color="#999", linewidth=0.8)
    plt.title(f"Equity — {bot.INSTRUMENT} {bot.TIMEFRAME} MA{bot.FAST_MA}/{bot.SLOW_MA} (USD @ {bot.VOLUME} lot)")
    plt.legend()
    plt.grid(alpha=0.25)
    plt.tight_layout()
    plt.savefig("backtest_equity.png", dpi=130)
    print("บันทึกกราฟ: backtest_equity.png")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=180)
    ap.add_argument("--spread", type=float, default=bot.DEFAULT_SPREAD,
                    help=f"spread เฉลี่ย หน่วย PIP={bot.PIP} (ค่าเริ่มต้น {bot.DEFAULT_SPREAD})")
    ap.add_argument("--grid", action="store_true", help="ลองหลายชุดพารามิเตอร์")
    ap.add_argument("--refresh", action="store_true", help="ดึงข้อมูลใหม่จาก API")
    args = ap.parse_args()

    holder = []
    try:
        bars = load_or_fetch(holder, bot.TIMEFRAME, bot.TF_MINUTES, args.days, args.refresh)
        warmup_days = bot.TREND_EMA * bot.TREND_TF_MINUTES / 1440 * 1.5 + 5
        trend_bars = load_or_fetch(holder, bot.TREND_TIMEFRAME, bot.TREND_TF_MINUTES,
                                   int(args.days + warmup_days), args.refresh)
    except bot.ExnessError as e:
        sys.exit(f"ผิดพลาด: {e}")
    if len(bars) < bot.SLOW_MA + 50:
        sys.exit(f"ข้อมูลไม่พอ ({len(bars)} แท่ง)")
    if not trend_bars and bot.USE_TREND_FILTER:
        print("⚠ ไม่มีข้อมูลเทรนด์ — ผลแบบที่ใช้ตัวกรองเทรนด์จะไม่มีเทรดเลย")

    print(f"\nข้อมูล {bot.INSTRUMENT} {bot.TIMEFRAME}: {bars[0][0]:%Y-%m-%d} → {bars[-1][0]:%Y-%m-%d} "
          f"({len(bars)} แท่ง) | เทรนด์ {bot.TREND_TIMEFRAME}: {len(trend_bars)} แท่ง | spread {args.spread} PIP")

    trend = trend_per_bar(bars, trend_bars)
    adx = bot.adx_series([b[2] for b in bars], [b[3] for b in bars], [b[4] for b in bars], bot.ADX_PERIOD)
    atr = bot.atr_series([b[2] for b in bars], [b[3] for b in bars], [b[4] for b in bars], bot.ATR_PERIOD)
    usd_per_pip = bot.PIP * bot.CONTRACT * float(bot.VOLUME)   # กำไร (USD) ต่อ 1 PIP ที่ VOLUME lot
    mode = bot.SL_MODE
    sl_k, tp_k = (bot.SL_ATR, bot.TP_ATR) if mode == "atr" else (bot.SL_PIPS, bot.TP_PIPS)
    base = (bars, bot.FAST_MA, bot.SLOW_MA, sl_k, tp_k, args.spread, bot.PIP)
    extra = {"atr": atr, "mode": mode}
    sl_label = f"SL {sl_k}xATR  TP {tp_k}xATR" if mode == "atr" else f"SL{sl_k}  TP{tp_k} pips"

    variants = [
        ("ไม่มีตัวกรอง", False, False),
        (f"เทรนด์ {bot.TREND_TIMEFRAME} EMA{bot.TREND_EMA}", True, False),
        (f"ADX >= {bot.ADX_MIN}", False, True),
        ("เทรนด์ + ADX", True, True),
    ]
    print(f"\n===== {bot.INSTRUMENT} {bot.TIMEFRAME} | MA{bot.FAST_MA}/{bot.SLOW_MA} | {sl_label} | "
          f"เทรนด์ {bot.TREND_TIMEFRAME} EMA{bot.TREND_EMA} =====")
    print(f"(1 PIP = {bot.PIP} | {bot.VOLUME} lot → {usd_per_pip:g} USD ต่อ PIP | ไม่รวมค่า swap ข้ามคืน)")
    print(f"{'แบบ':<22}{'เทรด':>6}{'ชนะ%':>7}{'PIP':>9}{'USD':>9}{'PF':>6}{'MaxDD$':>8}{'ถูกกรอง':>9}")
    results = []
    for name, ut, ua in variants:
        trades, blocked = simulate(*base, trend=trend, adx=adx, use_trend=ut, use_adx=ua, **extra)
        s = stats(trades, usd_per_pip)
        mark = "  ← ค่าในบอท" if (ut, ua) == (bot.USE_TREND_FILTER, bot.USE_ADX_FILTER) else ""
        print(f"{name:<22}{s['trades']:>6}{s['win%']:>7}{s['net_pips']:>9}{s['net_usd']:>9}"
              f"{s['pf']:>6}{s['maxdd_usd']:>8}{blocked:>9}{mark}")
        results.append((name, trades))
    print("PF > 1 = กำไร, > 1.5 = น่าสนใจ | ถูกกรอง = จำนวนสัญญาณที่ตัวกรองไม่ให้เข้า")

    save_outputs(results, usd_per_pip)

    if args.grid:
        ut, ua = bot.USE_TREND_FILTER, bot.USE_ADX_FILTER
        print(f"\n===== Grid (ตัวกรอง: เทรนด์={'เปิด' if ut else 'ปิด'}, ADX={'เปิด' if ua else 'ปิด'}) "
              f"เรียงตาม Profit factor =====")
        print(f"{'fast':>4} {'slow':>4} {'SL':>4} {'TP':>4} {'trades':>6} {'win%':>6} {'USD':>9} {'PF':>5} {'maxDD$':>7}")
        rows = []
        for fast in (5, 10, 20, 50):
            for slow in (20, 50, 100, 200):
                if fast >= slow:
                    continue
                pairs = (((1, 2), (1.5, 3), (2, 4), (2, 6)) if mode == "atr"
                         else ((20, 40), (30, 60), (50, 100), (30, 90)))
                for sl, tp in pairs:
                    trades, _ = simulate(bars, fast, slow, sl, tp, args.spread, bot.PIP,
                                         trend=trend, adx=adx, use_trend=ut, use_adx=ua, **extra)
                    rows.append((fast, slow, sl, tp, stats(trades, usd_per_pip)))
        rows.sort(key=lambda r: (r[4]["pf"] if r[4]["trades"] >= 20 else -1), reverse=True)
        for fast, slow, sl, tp, s in rows[:15]:
            print(f"{fast:>4} {slow:>4} {sl:>4} {tp:>4} {s['trades']:>6} {s['win%']:>6} "
                  f"{s['net_usd']:>9} {s['pf']:>5} {s['maxdd_usd']:>7}")
        print("\nคำเตือน: ชุดที่ดีที่สุดใน grid มักดีเพราะ 'บังเอิญเข้ากับอดีต' (overfitting)\n"
              "ควรทดสอบซ้ำกับช่วงเวลาอื่นก่อนเชื่อผล")


if __name__ == "__main__":
    main()
