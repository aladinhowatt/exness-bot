import argparse
from collections import defaultdict
from types import SimpleNamespace
import exness_api_bot as bot, exness_backtest as bt, exness_strategies as st
from exness_candle_rr import simulate
ap = argparse.ArgumentParser()
ap.add_argument("--instrument", default="XAUUSD")
ap.add_argument("--sl", type=float, default=30.0, help="ขาดทุนต่อไม้ (USD ที่ 0.01 lot)")
ap.add_argument("--tp", type=float, default=90.0, help="กำไรต่อไม้ (USD ที่ 0.01 lot)")
ap.add_argument("--ema", type=int, default=50)
ap.add_argument("--days", type=int, default=2100)
a = ap.parse_args()
INST, EMA, DAYS = a.instrument, a.ema, a.days
COMM = {"XAUUSD": 3.5, "BTCUSD": 2.0, "EURUSD": 2.5, "ETHUSD": 0.25}.get(INST, 0.0)
p = bot.PRESETS[INST]
bot.INSTRUMENT, bot.PIP, bot.CONTRACT, bot.DEFAULT_SPREAD = INST, p["PIP"], p["CONTRACT"], p["SPREAD"]
usd = bot.CONTRACT * 0.01
SL, TP = a.sl / usd, a.tp / usd          # ระยะราคา
h = []
d1 = bot.closed_only(bt.load_or_fetch(h, "D1", 1440, DAYS, False), 1440)
sub = bot.closed_only(bt.load_or_fetch(h, "H1", 60, DAYS, False), 60)
ema = dict(zip((b[0] for b in d1), bot.ema_series([b[4] for b in d1], EMA)))
d1 = [b for b in d1 if b[0] >= sub[0][0]]
cost = st.load_costs(SimpleNamespace(swap_long=0.0, swap_short=0.0, commission=COMM, no_costs=False), h)
spread = bot.DEFAULT_SPREAD * bot.PIP
sig = lambda b: 0 if ema[b[0]] is None else (1 if b[4] > ema[b[0]] else -1)
print(f"{INST} {d1[0][0]:%Y-%m-%d} -> {d1[-1][0]:%Y-%m-%d} | D1 close vs EMA{EMA} | 0.01 lot "
      f"SL ${a.sl:g} (ราคา {SL:,.4g}) TP ${a.tp:g} (ราคา {TP:,.4g})")
print(f"{'แผน':<12}{'ไม้':>6}{'ชนะ':>6}{'แพ้':>6}{'ชนะ%':>7}{'ต้องได้%':>9}{'USD':>9}{'แพ้ติดสุด':>10}{'ไม่ชัด':>8}")
for name, fn in (("สองทาง", sig), ("Buy อย่างเดียว", lambda b: max(sig(b), 0)), ("Sell อย่างเดียว", lambda b: min(sig(b), 0))):
    tr = [t for t in simulate(d1, sub, [b[0] for b in sub], 60, fn, SL, TP, spread, cost["comm"], False, False)
          if t["reason"] != "end"]
    if not tr:
        print(f"{name:<12}  ไม่มีไม้")
        continue
    w = sum(t["reason"] == "TP" for t in tr)
    run = best = 0
    for t in tr:
        run = run + 1 if t["reason"] == "SL" else 0
        best = max(best, run)
    print(f"{name:<12}{len(tr):>6}{w:>6}{len(tr) - w:>6}{100 * w / len(tr):>7.1f}{100 * SL / (SL + TP):>9.1f}"
          f"{sum(t['pnl'] for t in tr) * usd:>+9.0f}{best:>10}{sum(t['amb'] for t in tr):>8}")
    if name == "สองทาง":
        yr = defaultdict(lambda: [0, 0, 0.0])
        for t in tr:
            y = yr[t["time"].year]
            y[0 if t["reason"] == "TP" else 1] += 1
            y[2] += t["pnl"] * usd
        rows = "  ".join(f"{k}: ชนะ {v[0]} แพ้ {v[1]} ({v[2]:+.0f})" for k, v in sorted(yr.items()))
        both_rows = rows
print("รายปี (สองทาง): " + globals().get("both_rows", "-"))
print("ต้องได้% = อัตราชนะขั้นต่ำที่ไม่ขาดทุน | ไม่ชัด = แท่ง H1 ที่ชนทั้ง SL และ TP (นับเป็นแพ้)")
