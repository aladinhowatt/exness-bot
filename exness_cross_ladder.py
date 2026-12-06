#!/usr/bin/env python3
"""
ทดสอบแผน: ราคาตัด EMA บนกราฟ H1 + บันได 3 ขั้น
------------------------------------------------
แผนหลัก (ค่าเริ่มต้น): XAUUSD
  - กราฟ H1, EMA50
  - แท่ง H1 ปิด "ตัดขึ้น" เหนือ EMA50 (แท่งก่อนปิดใต้/บนเส้น แท่งนี้ปิดเหนือเส้น) → Buy ที่ราคาเปิดแท่งถัดไป
  - 0.01 lot, SL $10 / TP $30 (RR 3:1)
  - ชนะ → ไม้ถัดไปเบิ้ล lot (0.01 → 0.02 → 0.04) ต้องชนะติดกัน 3 ไม้ = สำเร็จ หยุด
  - แพ้ → เริ่มใหม่ที่ 0.01 lot | ทั้งหมด 10 รอบ (ก้อนละ $10 = ทุน $100)

เทียบกับ: แบบ "ลงหมด" (เอาเงินทั้งหมดในบันไดไปเสี่ยง lot x4), ตัดลง → Sell, สองทาง,
อยู่เหนือเส้น → Buy (ไม่รอตัด), และสุ่มทิศที่จุดตัดเดียวกัน (ไว้ดูว่าทิศจาก EMA ช่วยจริงไหม)

ใช้ไฟล์ร่วม: exness_api_bot.py, exness_backtest.py, exness_strategies.py, exness_candle_rr.py

วิธีใช้ (บน VPS):
    venv/bin/python exness_cross_ladder.py
    venv/bin/python exness_cross_ladder.py --tf M5          # ไล่ SL/TP ละเอียดขึ้น (ข้อมูล 2 ปี)
    venv/bin/python exness_cross_ladder.py --instrument BTCUSD --sl 10 --tp 30
    venv/bin/python exness_cross_ladder.py --refresh --list-days 14   # ข้อมูลล่าสุด + รายการทุกไม้ 14 วัน
    venv/bin/python exness_cross_ladder.py --d1-ema 50 --monthly      # รับเฉพาะจุดตัดที่ตามเทรน D1
"""

import argparse
import bisect
import random
import re
import statistics
import sys
from datetime import timedelta
from types import SimpleNamespace

import exness_api_bot as bot
import exness_backtest as bt
import exness_strategies as st
from exness_candle_rr import TF_MIN, simulate

PRESETS = getattr(bot, "PRESETS", None) or {
    "XAUUSD": {"PIP": 0.1, "CONTRACT": 100, "SPREAD": 2.0},
    "BTCUSD": {"PIP": 1.0, "CONTRACT": 1, "SPREAD": 20.0},
    "EURUSD": {"PIP": 0.0001, "CONTRACT": 100000, "SPREAD": 1.0},
}


def simulate_all(sig, sub, times, tf_min, cross, sl_d, tp_d, spread, comm):
    """ทุกจุดตัดเปิดไม้ใหม่เสมอ (ไม่ข้าม): ตัดขึ้น Buy / ตัดลง Sell ที่ราคาเปิดแท่งถัดไป
    แต่ละไม้แยกกัน ถือจนชน SL หรือ TP (แท่งที่ชนทั้งคู่ นับเป็น SL)"""
    trades = []
    for i in range(len(sig) - 1):
        side = cross.get(sig[i][0], 0)
        if not side:
            continue
        start_t = sig[i + 1][0]
        j = bisect.bisect_left(times, start_t)
        if j >= len(sub) or sub[j][0] - start_t > timedelta(days=4):
            continue
        adj = 0.0 if side == 1 else spread
        entry = sub[j][1] + (spread if side == 1 else 0.0)
        sl, tp = entry - side * sl_d, entry + side * tp_d
        exit_p = reason = exit_t = None
        amb = False
        for k in range(j, len(sub)):
            t, o, h, l, c = sub[k]
            bo, bh, bl = o + adj, h + adj, l + adj
            if k > j and ((side == 1 and bo <= sl) or (side == -1 and bo >= sl)):
                exit_p, reason, exit_t = bo, "SL", t
                break
            if k > j and ((side == 1 and bo >= tp) or (side == -1 and bo <= tp)):
                exit_p, reason, exit_t = bo, "TP", t
                break
            hit_sl = bl <= sl if side == 1 else bh >= sl
            hit_tp = bh >= tp if side == 1 else bl <= tp
            if hit_sl or hit_tp:
                amb = hit_sl and hit_tp
                exit_p, reason = (sl, "SL") if hit_sl else (tp, "TP")
                exit_t = t + timedelta(minutes=tf_min)
                break
        if exit_p is None:
            exit_p, reason, exit_t = sub[-1][4] + adj, "end", sub[-1][0]
        trades.append({"time": start_t, "side": side, "reason": reason, "amb": amb, "exit_t": exit_t,
                       "pnl": (exit_p - entry) * side - comm,
                       "hours": (exit_t - sub[j][0]).total_seconds() / 3600})
    return trades


def overlaps(trades):
    """จำนวนไม้ที่เปิดตอนไม้ก่อนหน้ายังไม่ปิด"""
    n, last_exit = 0, None
    for t in trades:
        if last_exit is not None and t["time"] < last_exit:
            n += 1
        last_exit = t["exit_t"] if last_exit is None else max(last_exit, t["exit_t"])
    return n


def exposure(trades, usd):
    """ไม้ซ้อนสูงสุดพร้อมกัน, Buy/Sell สูงสุดพร้อมกัน และ MaxDD ของกำไรที่ปิดแล้ว (0.01 lot ต่อไม้)"""
    ev = sorted([(t["time"], 1, t["side"]) for t in trades] + [(t["exit_t"], -1, t["side"]) for t in trades],
                key=lambda x: (x[0], x[1]))
    cur = mx = 0
    cs = {1: 0, -1: 0}
    mxs = {1: 0, -1: 0}
    for _, d, sd in ev:
        cur += d
        cs[sd] += d
        mx = max(mx, cur)
        mxs[sd] = max(mxs[sd], cs[sd])
    eq = peak = dd = 0.0
    for t in sorted(trades, key=lambda x: x["exit_t"]):
        eq += t["pnl"] * usd
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return mx, mxs[1], mxs[-1], dd


def play(trades, start, usd, mult, steps, seeds, seed):
    """เล่นบันไดเริ่มที่ไม้ start | mult = ตัวคูณ lot ต่อขั้น | คืน None ถ้าข้อมูลหมดก่อนจบ"""
    bank, used, step, pot = seeds * seed, 0, 0, 0.0
    k = start
    for k in range(start, len(trades)):
        t = trades[k]
        if t["reason"] == "end":
            return None
        if step == 0:
            if used == seeds:
                break
            used += 1
            bank -= seed
            pot = float(seed)
        pot += t["pnl"] * usd * mult ** step
        if t["pnl"] > 0:
            step += 1
            if step == steps:
                end = t["time"] + timedelta(hours=t["hours"])
                return {"ok": True, "bank": bank + pot, "days": (end - trades[start]["time"]).days}
        else:
            bank += pot                     # ที่เหลือในบันได (เบิ้ลลอทอาจยังเหลือกำไร)
            step, pot = 0, 0.0
    else:
        return None
    end = trades[k - 1]["time"] + timedelta(hours=trades[k - 1]["hours"])
    return {"ok": False, "bank": bank, "days": (end - trades[start]["time"]).days}


def ladder(trades, usd, mult, steps, seeds, seed):
    runs = [r for r in (play(trades, s, usd, mult, steps, seeds, seed) for s in range(len(trades))) if r]
    if not runs:
        return None
    ok = [r for r in runs if r["ok"]]
    return {"ok": 100 * len(ok) / len(runs), "bank": statistics.mean(r["bank"] for r in runs),
            "worst": min(r["bank"] for r in runs),
            "days": statistics.median(r["days"] for r in ok) if ok else None}


def theory(p, rr, mult, steps, seeds, seed):
    """ค่าคาดหวังทางคณิตศาสตร์ (ไม่มีต้นทุน): (โอกาสสำเร็จอย่างน้อย 1 ครั้ง, เงินจบเฉลี่ย)"""
    s = p ** steps
    target = seed + seed * rr * sum(mult ** i for i in range(steps))
    resid = [seed + seed * rr * sum(mult ** i for i in range(k)) - seed * mult ** k for k in range(steps)]
    fail_val = sum(p ** k * (1 - p) * resid[k] for k in range(steps))
    exp = sum((1 - s) ** (j - 1) * (s * (target + (seeds - j) * seed) + fail_val) for j in range(1, seeds + 1))
    return 1 - (1 - s) ** seeds, exp


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--instrument", default="XAUUSD")
    ap.add_argument("--signal-tf", default="H1", choices=["H1", "H4", "D1"])
    ap.add_argument("--tf", choices=list(TF_MIN), help="TF ที่ใช้ไล่ดูว่าชน SL หรือ TP ก่อน (ไม่ใส่ = M15)")
    ap.add_argument("--ema", type=int, default=50)
    ap.add_argument("--d1-ema", type=int, default=0,
                    help="ตัวกรองเทรนใหญ่: เข้าเฉพาะทิศเดียวกับ D1 (ราคาปิด D1 เหนือ EMA นี้ = Buy เท่านั้น, "
                         "ใต้ = Sell เท่านั้น) เช่น --d1-ema 50 | 0 = ไม่กรอง")
    ap.add_argument("--sl", type=float, default=10.0, help="ขาดทุนไม้แรก (USD ที่ 0.01 lot)")
    ap.add_argument("--tp", type=float, default=30.0, help="กำไรไม้แรก (USD ที่ 0.01 lot)")
    ap.add_argument("--steps", type=int, default=3)
    ap.add_argument("--seeds", type=int, default=10)
    ap.add_argument("--days", type=int, help="ไม่ใส่ = ตามที่ Exness เก็บ (M5 ~2 ปี, M15 ~3 ปี)")
    ap.add_argument("--commission", type=float, help="ค่าคอม USD/lot/ข้าง (ไม่ใส่ = ดึงจากบัญชี)")
    ap.add_argument("--random-runs", type=int, default=100)
    ap.add_argument("--list-days", type=int, default=0, help="แสดงทุกจุดตัดย้อนหลังกี่วัน พร้อมผลแต่ละไม้")
    ap.add_argument("--list-side", default="buy", choices=["buy", "sell", "both"],
                    help="รายการจุดตัดขึ้น (buy), ตัดลง (sell) หรือทุกจุดตัดสองทางไม่ข้าม (both)")
    ap.add_argument("--monthly", action="store_true", help="สรุปผลรายเดือน ย้อนหลังทั้งหมด")
    ap.add_argument("--walk", help='ไล่บันไดทีละไม้ เริ่มจากจุดตัดแรกตั้งแต่เวลานี้ (เวลาไทย) เช่น "2026-11-23 20:00"')
    ap.add_argument("--walk-side", default="both", choices=["buy", "sell", "both"],
                    help="ทิศที่ใช้ตอนไล่บันได (ค่าเริ่มต้น: ตัดขึ้น Buy + ตัดลง Sell)")
    ap.add_argument("--refresh", action="store_true", help="ดึงข้อมูลใหม่ทั้งหมด (ให้มีแท่งล่าสุด)")
    a = ap.parse_args()

    tf = a.tf or ("M15" if a.signal_tf == "H1" else "H1")
    days = a.days or {"M5": 700, "M15": 1060, "M30": 1060}.get(tf, 2100)
    sig_min, tf_min = {"D1": 1440, "H4": 240, "H1": 60}[a.signal_tf], TF_MIN[tf]
    if tf_min >= sig_min:
        sys.exit("--tf ต้องเล็กกว่า --signal-tf")
    p = PRESETS.get(re.sub(r"[a-z]+$", "", a.instrument).upper())
    if p is None:
        sys.exit(f"ไม่มีค่า preset ของ {a.instrument}")
    bot.INSTRUMENT, bot.PIP, bot.CONTRACT, bot.DEFAULT_SPREAD = a.instrument, p["PIP"], p["CONTRACT"], p["SPREAD"]

    holder = []
    try:
        sig = bot.closed_only(bt.load_or_fetch(holder, a.signal_tf, sig_min, days, a.refresh), sig_min)
        sub = bot.closed_only(bt.load_or_fetch(holder, tf, tf_min, days, a.refresh), tf_min)
    except bot.ExnessError as e:
        sys.exit(f"ดึงข้อมูลไม่ได้: {e}")

    c = [b[4] for b in sig]
    ema = bot.ema_series(c, a.ema)
    above, cross, ema_at, close_at = {}, {}, {}, {}
    for i, b in enumerate(sig):
        if ema[i] is None:
            continue
        ema_at[b[0]], close_at[b[0]] = ema[i], c[i]
        above[b[0]] = 1 if c[i] > ema[i] else -1 if c[i] < ema[i] else 0
        if i and ema[i - 1] is not None:
            if c[i - 1] <= ema[i - 1] and c[i] > ema[i]:
                cross[b[0]] = 1
            elif c[i - 1] >= ema[i - 1] and c[i] < ema[i]:
                cross[b[0]] = -1
    if a.d1_ema:                                 # กรองจุดตัดให้ตามทิศเทรน D1 (ใช้แท่ง D1 ที่ปิดแล้วเท่านั้น)
        try:
            d1 = bot.closed_only(bt.load_or_fetch(holder, "D1", 1440, max(days + 200, 2100), a.refresh), 1440)
        except bot.ExnessError as e:
            sys.exit(f"ดึง D1 ไม่ได้: {e}")
        d1c = [b[4] for b in d1]
        d1e = bot.ema_series(d1c, a.d1_ema)
        d1t = [b[0] for b in d1]
        before = sum(1 for v in cross.values() if v)
        for t in list(cross):
            k = bisect.bisect_right(d1t, t + timedelta(minutes=sig_min) - timedelta(days=1)) - 1
            trend = 0 if k < 0 or d1e[k] is None else (1 if d1c[k] > d1e[k] else -1 if d1c[k] < d1e[k] else 0)
            if cross[t] != trend:
                del cross[t]
        print(f"ตัวกรอง D1 EMA{a.d1_ema}: เหลือจุดตัดที่ตามเทรนใหญ่ {len(cross)} จาก {before} จุด")
    sig = [b for b in sig if b[0] >= sub[0][0]]
    times = [b[0] for b in sub]

    if a.commission is not None:
        cargs = SimpleNamespace(swap_long=0.0, swap_short=0.0, commission=a.commission, no_costs=False)
    else:
        cargs = SimpleNamespace(swap_long=None, swap_short=None, commission=None, no_costs=False)
    comm = st.load_costs(cargs, holder)["comm"]

    usd = bot.CONTRACT * 0.01
    rr = a.tp / a.sl
    sl_d, tp_d = a.sl / usd, a.tp / usd
    spread = bot.DEFAULT_SPREAD * bot.PIP
    seed, steps, seeds = a.sl, a.steps, a.seeds
    m2, m_all = 2.0, 1 + rr
    t2 = seed + seed * rr * sum(m2 ** i for i in range(steps))
    t_all = seed * (1 + rr) ** steps
    lots = lambda m: " → ".join(f"{0.01 * m ** i:.2f}" for i in range(steps))

    if a.walk:                                   # โหมดไล่บันได: แสดงเฉพาะตารางไล่ทีละไม้
        walk(a, sig, sub, times, tf_min, cross, ema_at, close_at, sl_d, tp_d, spread, comm, usd)
        return

    print(f"\n{a.instrument} | {sig[0][0]:%Y-%m-%d} → {sig[-1][0]:%Y-%m-%d} | สัญญาณ {a.signal_tf} EMA{a.ema} "
          f"| ไล่ SL/TP ด้วย {tf}")
    if a.d1_ema:
        print(f"⚑ กรองด้วยเทรน D1 EMA{a.d1_ema}: D1 เหนือเส้น → รับเฉพาะตัดขึ้น Buy | ใต้เส้น → รับเฉพาะตัดลง Sell")
    print(f"ไม้แรก 0.01 lot: SL ${a.sl:g} (ราคา {sl_d:,.4g}) / TP ${a.tp:g} (ราคา {tp_d:,.4g}) | RR {rr:g}:1 "
          f"| จุดเท่าทุนต่อไม้ {100 / (1 + rr):.1f}%")
    print(f"ทุน ${seed * seeds:g} = {seeds} รอบ x ${seed:g} | ต้องชนะติด {steps} ไม้")
    print(f"  เบิ้ลลอท : lot {lots(m2)} | ชนะติด {steps} ได้ ${t2:g} (แพ้ขั้นหลังยังเหลือกำไรบางส่วน)")
    print(f"  ลงหมด   : lot {lots(m_all)} | ชนะติด {steps} ได้ ${t_all:g} (แพ้ขั้นไหนเสียทั้งก้อน)")

    print(f"\n===== คณิตศาสตร์ (ไม่มีต้นทุน) =====")
    print(f"{'ชนะต่อไม้':<10}{'ชนะติด ' + str(steps):>10}{'สำเร็จ≥1 ใน ' + str(seeds):>16}"
          f"{'เงินจบ เบิ้ล':>14}{'เงินจบ ลงหมด':>14}")
    for wr in sorted({0.20, 1 / (1 + rr), 0.30, 0.35, 0.40, 0.50}):
        ok, e2 = theory(wr, rr, m2, steps, seeds, seed)
        _, ea = theory(wr, rr, m_all, steps, seeds, seed)
        print(f"{100 * wr:>7.1f}%{100 * wr ** steps:>12.1f}%{100 * ok:>15.1f}%{e2:>14.0f}{ea:>14.0f}")

    def row(name, fn, tr=None):
        if tr is None:
            tr = simulate(sig, sub, times, tf_min, fn, sl_d, tp_d, spread, comm, False, False)
        done = [t for t in tr if t["reason"] != "end"]
        if not done:
            print(f"{name:<26}  ไม่มีไม้")
            return
        w = sum(t["pnl"] > 0 for t in done)
        flat = sum(t["pnl"] for t in done) * usd
        l2, la = ladder(tr, usd, m2, steps, seeds, seed), ladder(tr, usd, m_all, steps, seeds, seed)
        amb = sum(t["amb"] for t in done)
        if l2 is None:
            print(f"{name:<26}{len(done):>6}{w:>6}{len(done) - w:>6}{100 * w / len(done):>7.1f}  ข้อมูลไม่พอเล่นบันได")
            return
        dtxt = f"{l2['days']:.0f}" if l2["days"] is not None else "-"
        print(f"{name:<26}{len(done):>6}{w:>6}{len(done) - w:>6}{100 * w / len(done):>7.1f}{amb:>8}{flat:>+11.0f}"
              f"{l2['ok']:>9.1f}{l2['bank']:>10.0f}{l2['worst']:>8.0f}{la['bank']:>10.0f}{la['worst']:>8.0f}{dtxt:>7}")

    print(f"\n===== ผลจริงจากประวัติ (บันได: เริ่มเล่นจากทุกจุดที่เป็นไปได้, แท่งที่ชนทั้ง SL/TP นับเป็นแพ้) =====")
    hdr = (f"{'แผน':<26}{'ไม้':>6}{'ชนะ':>6}{'แพ้':>6}{'ชนะ%':>7}{'ไม่ชัด':>8}{'0.01คงที่':>11}"
           f"{'สำเร็จ%':>9}{'เบิ้ล:จบ':>10}{'แย่สุด':>8}{'ลงหมด:จบ':>10}{'แย่สุด':>8}{'วัน':>7}")
    print(hdr)
    print("-" * len(hdr))
    row(f"ตัดขึ้น → Buy (แผนนี้)", lambda b: max(cross.get(b[0], 0), 0))
    row(f"ตัดลง → Sell", lambda b: min(cross.get(b[0], 0), 0))
    row(f"ตัดขึ้น Buy + ตัดลง Sell", lambda b: cross.get(b[0], 0))
    every = simulate_all(sig, sub, times, tf_min, cross, sl_d, tp_d, spread, comm)
    ev_b, ev_s = [t for t in every if t["side"] == 1], [t for t in every if t["side"] == -1]
    print("- ทุกจุดตัดเปิดไม้ใหม่ ไม่ข้าม (ไม้ซ้อนกันได้) -")
    row(f"ทุกจุดตัด สองทาง", None, every)
    row(f"ทุกจุดตัดขึ้น → Buy", None, ev_b)
    row(f"ทุกจุดตัดลง → Sell", None, ev_s)
    row(f"อยู่เหนือ EMA → Buy (ไม่รอตัด)", lambda b: max(above.get(b[0], 0), 0))

    rng = random.Random(42)
    res = []
    for _ in range(a.random_runs):
        tr = simulate(sig, sub, times, tf_min, lambda b: rng.choice((1, -1)) if b[0] in cross else 0,
                      sl_d, tp_d, spread, comm, False, False)
        r = ladder(tr, usd, m2, steps, seeds, seed)
        if r:
            done = [t for t in tr if t["reason"] != "end"]
            res.append((r["ok"], r["bank"], 100 * sum(t["pnl"] > 0 for t in done) / len(done)))
    if res:
        oks, banks, wrs = sorted(x[0] for x in res), sorted(x[1] for x in res), sorted(x[2] for x in res)
        q = lambda v: (v[len(v) // 20], v[-len(v) // 20 - 1])
        print("-" * len(hdr))
        print(f"สุ่มทิศที่จุดตัดเดียวกัน ({len(res)} รอบ): ชนะ% {q(wrs)[0]:.1f}–{q(wrs)[1]:.1f} | "
              f"สำเร็จ% {q(oks)[0]:.0f}–{q(oks)[1]:.0f} | เบิ้ล:จบ ${q(banks)[0]:.0f}–{q(banks)[1]:.0f} (ช่วง 90%)")
    print("-" * len(hdr))
    print(f"0.01คงที่ = กำไรรวมถ้าเล่น 0.01 lot ทุกไม้ไม่ทบ | สำเร็จ% = โอกาสชนะติด {steps} ภายใน {seeds} รอบ")
    print(f"เบิ้ล:จบ / ลงหมด:จบ = เงินจบเฉลี่ยจากทุน ${seed * seeds:g} | แย่สุด = จุดเริ่มที่แย่ที่สุด | "
          f"วัน = ค่ากลางวันที่ใช้จนสำเร็จ")
    print("ไม่ชัด = แท่งที่ชนทั้ง SL และ TP (นับเป็นแพ้) — ถ้าเยอะ ลอง --tf M5")
    ov = overlaps(every)
    print(f"ทุกจุดตัด: {ov} จาก {len(every)} ไม้ ({100 * ov / max(len(every), 1):.0f}%) เปิดตอนไม้ก่อนหน้ายังไม่ปิด "
          f"— บันไดของแถวนี้ใช้จริงไม่ได้ ดูช่อง 0.01คงที่ แทน")

    # ---- ความเสี่ยงของแบบไม้ซ้อน + ตัวเทียบ: Buy/Sell ที่เวลาสุ่ม จำนวนไม้เท่ากัน ----
    print(f"\n===== ทุกจุดตัด (ไม้ซ้อนกันได้): ความเสี่ยงจริงที่ 0.01 lot ต่อไม้ =====")
    h2 = f"{'แผน':<26}{'ไม้':>6}{'ชนะ%':>7}{'0.01คงที่':>11}{'MaxDD':>9}{'ซ้อนสูงสุด':>11}{'Buy ค้าง':>9}{'Sell ค้าง':>10}"
    print(h2)
    print("-" * len(h2))
    for name, tr in (("ทุกจุดตัด สองทาง", every), ("ทุกจุดตัดขึ้น → Buy", ev_b), ("ทุกจุดตัดลง → Sell", ev_s)):
        done = [t for t in tr if t["reason"] != "end"]
        if not done:
            continue
        mx, mb, ms, dd = exposure(done, usd)
        print(f"{name:<26}{len(done):>6}{100 * sum(t['pnl'] > 0 for t in done) / len(done):>7.1f}"
              f"{sum(t['pnl'] for t in done) * usd:>+11.0f}{dd:>9.0f}{mx:>11}{mb:>9}{ms:>10}")
    rng2 = random.Random(7)
    bars = [b[0] for b in sig[:-1] if b[0] in above]
    for sd, n_tr, label in ((1, len(ev_b), "Buy"), (-1, len(ev_s), "Sell")):
        if not n_tr or len(bars) < n_tr:
            continue
        wr, pl = [], []
        for _ in range(20):
            pick = {t: sd for t in rng2.sample(bars, n_tr)}
            tr = [t for t in simulate_all(sig, sub, times, tf_min, pick, sl_d, tp_d, spread, comm)
                  if t["reason"] != "end"]
            wr.append(100 * sum(t["pnl"] > 0 for t in tr) / len(tr))
            pl.append(sum(t["pnl"] for t in tr) * usd)
        print(f"{label + ' เวลาสุ่ม (20 รอบ)':<26}{n_tr:>6}{min(wr):>5.1f}–{max(wr):<5.1f}"
              f"{min(pl):>+8.0f} ถึง {max(pl):+.0f}")
    print("-" * len(h2))
    print("MaxDD = ขาดทุนสะสมสูงสุดจากจุดสูงสุด | ซ้อนสูงสุด = จำนวนไม้ที่เปิดค้างพร้อมกันมากที่สุด")
    print("เวลาสุ่ม = เปิด Buy/Sell ที่แท่ง H1 สุ่ม จำนวนไม้เท่ากัน — ถ้าจุดตัดไม่ดีกว่านี้ชัดเจน "
          "แปลว่ากำไรมาจากทิศของตลาด ไม่ใช่จังหวะตัดเส้น")

    if a.list_days:
        list_recent(a, sig, sub, times, tf_min, cross, ema_at, close_at, sl_d, tp_d, spread, comm, usd)
    if a.monthly:
        monthly(a, sig, sub, times, tf_min, cross, sl_d, tp_d, spread, comm, usd)


def monthly(a, sig, sub, times, tf_min, cross, sl_d, tp_d, spread, comm, usd):
    """ผลรายเดือน: ไม้/ชนะ/แพ้/กำไร 0.01 lot + บันไดเบิ้ลลอทที่เริ่มจากไม้แรกของเดือน"""
    seeds, seed, steps = a.seeds, a.sl, a.steps
    for title, sides in (("ตัดขึ้น → Buy", (1,)), ("ตัดขึ้น Buy + ตัดลง Sell", (1, -1))):
        tr = simulate(sig, sub, times, tf_min, lambda b: cross.get(b[0], 0) if cross.get(b[0], 0) in sides else 0,
                      sl_d, tp_d, spread, comm, False, False)
        print(f"\n===== รายเดือน: {title} | SL ${a.sl:g} / TP ${a.tp:g} | ไม้เดียวในตลาด (เวลาไทย) =====")
        hdr = (f"{'เดือน':<9}{'ไม้':>5}{'ชนะ':>5}{'แพ้':>5}{'ชนะ%':>7}{'0.01 lot':>10}   "
               f"{'บันไดเริ่มต้นเดือน (ทุน $' + format(seeds * seed, 'g') + ')':<34}")
        print(hdr)
        print("-" * len(hdr))
        months = sorted({(t["time"] + timedelta(hours=7)).strftime("%Y-%m") for t in tr})
        up = 0
        for mth in months:
            idx = [i for i, t in enumerate(tr) if (t["time"] + timedelta(hours=7)).strftime("%Y-%m") == mth]
            done = [tr[i] for i in idx if tr[i]["reason"] != "end"]
            if not done:
                continue
            w = sum(t["pnl"] > 0 for t in done)
            pl = sum(t["pnl"] for t in done) * usd
            up += pl > 0
            r = play(tr, idx[0], usd, 2.0, steps, seeds, seed)
            if r is None:
                lad = "ยังเล่นไม่จบ (ข้อมูลหมด)"
            else:
                lad = (f"{'สำเร็จ ✓' if r['ok'] else 'ไม่สำเร็จ ✗'} จบ ${r['bank']:.0f} "
                       f"({r['bank'] - seeds * seed:+.0f}) ใน {r['days']} วัน")
            print(f"{mth:<9}{len(done):>5}{w:>5}{len(done) - w:>5}{100 * w / len(done):>7.1f}{pl:>+10.0f}   {lad}")
        print("-" * len(hdr))
        print(f"เดือนที่ 0.01 lot ได้กำไร: {up} จาก {len(months)} เดือน")


def walk(a, sig, sub, times, tf_min, cross, ema_at, close_at, sl_d, tp_d, spread, comm, usd):
    """ไล่บันไดเบิ้ลลอททีละไม้ เริ่มจากจุดตัดที่กำหนด: ไม้เดียวในตลาด (ตัดระหว่างมีไม้ค้าง = ข้าม)"""
    from datetime import datetime, timezone
    try:
        t0 = datetime.strptime(a.walk, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc) - timedelta(hours=7)
    except ValueError:
        sys.exit('--walk ต้องเป็นรูปแบบ "YYYY-MM-DD HH:MM" (เวลาไทย)')
    sides = {"buy": (1,), "sell": (-1,), "both": (1, -1)}[a.walk_side]
    if cross.get(t0) not in sides:
        later = [t for t in sorted(cross) if t >= t0 and cross[t] in sides]
        if not later:
            sys.exit(f"หลัง {th(t0)} ไม่มีจุดตัดตามทิศที่เลือกในข้อมูล")
        print(f"\nแท่ง {th(t0)} ไม่ใช่จุดตัด → เริ่มที่จุดตัดแรกหลังจากนั้น: {th(later[0])} "
              f"({'ตัดขึ้น' if cross[later[0]] > 0 else 'ตัดลง'})")
        t0 = later[0]
    fn = lambda b: cross.get(b[0], 0) if b[0] >= t0 and cross.get(b[0], 0) in sides else 0
    trades = simulate(sig, sub, times, tf_min, fn, sl_d, tp_d, spread, comm, False, False)
    by_entry = {t["time"]: t for t in trades}
    nxt = {sig[i][0]: sig[i + 1][0] for i in range(len(sig) - 1)}
    m, steps, seeds, seed = 2.0, a.steps, a.seeds, a.sl
    print(f"\n===== ไล่บันไดเบิ้ลลอท เริ่มที่แท่ง {th(t0)} | ทิศ: {a.walk_side} | SL ${a.sl:g} / TP ${a.tp:g} "
          f"| {seeds} รอบ x ${seed:g} =====")
    print("ไม้เดียวในตลาด: ตัดระหว่างมีไม้ค้าง = ข้าม | เวลาไทย | ชนะ → ไม้ถัดไปเบิ้ล lot | แพ้ → เริ่มรอบใหม่ 0.01")
    hdr = (f"{'แท่งที่ตัด':<16}{'ทิศ':<5}{'รอบ':>4}{'ขั้น':>5}{'lot':>6}  {'เข้า':<16}{'ราคาเข้า':>10}  "
           f"{'ผล':<9}{'ปิด':<13}{'USD':>8}{'ในบันได':>9}  หมายเหตุ")
    print(hdr)
    print("-" * len(hdr))
    used, step, pot, outside = 0, 0, 0.0, seeds * seed
    f = lambda x: f"{x:,.2f}"
    for t in [t for t in sorted(cross) if t >= t0 and cross[t] in sides]:
        side_txt = "BUY" if cross[t] > 0 else "SELL"
        tr = by_entry.get(nxt.get(t))
        if tr is None:
            note = "ยังไม่มีแท่งถัดไป" if nxt.get(t) is None else "ข้าม (มีไม้ค้างอยู่)"
            print(f"{th(t):<16}{side_txt:<5}{'':>4}{'':>5}{'':>6}  {note}")
            continue
        if step == 0:
            used += 1
            outside -= seed
            pot = seed
        lot = 0.01 * m ** step
        j = bisect.bisect_left(times, tr["time"])
        entry = sub[j][1] + (spread if tr["side"] > 0 else 0.0)
        if tr["reason"] == "end":
            print(f"{th(t):<16}{side_txt:<5}{used:>4}{step + 1:>5}{lot:>6.2f}  {th(tr['time']):<16}{f(entry):>10}  "
                  f"{'ยังเปิด':<9}{'':<13}{tr['pnl'] * usd * m ** step:>+8.2f}{pot:>9.2f}  ข้อมูลหมด")
            break
        gain = tr["pnl"] * usd * m ** step
        pot += gain
        exit_t = sub[j][0] + timedelta(hours=tr["hours"])
        res = "ชนะ TP" if tr["pnl"] > 0 else "แพ้ SL"
        if tr["pnl"] > 0:
            step += 1
            note = f"ชนะติด {steps}! 🎉 จบ" if step == steps else f"ไม้ถัดไปเบิ้ลเป็น {0.01 * m ** step:.2f}"
        else:
            note = f"จบรอบ {used} ({pot - seed:+.2f})"
        print(f"{th(t):<16}{side_txt:<5}{used:>4}{(step if tr['pnl'] > 0 else step + 1):>5}{lot:>6.2f}  "
              f"{th(tr['time']):<16}{f(entry):>10}  {res:<9}{th(exit_t).split(' ', 1)[1]:<13}{gain:>+8.2f}"
              f"{pot:>9.2f}  {note}")
        if tr["pnl"] > 0 and step == steps:
            outside += pot
            pot, step = 0.0, 0
            break
        if tr["pnl"] <= 0:
            outside += pot
            pot, step = 0.0, 0
            if used >= seeds:
                print("ใช้ครบทุกรอบแล้ว — จบ")
                break
    total = outside + pot
    print("-" * len(hdr))
    print(f"สรุป: ใช้ไป {used}/{seeds} รอบ | เงินนอกบันได ${outside:.2f} + ในบันได ${pot:.2f} = ${total:.2f} "
          f"(ทุน ${seeds * seed:g} → {total - seeds * seed:+.2f})"
          + (f" | ค้างที่ขั้น {step + 1}/{steps} รอจุดตัดถัดไป lot {0.01 * m ** step:.2f}" if step else ""))


TH_DAY = ["จ.", "อ.", "พ.", "พฤ.", "ศ.", "ส.", "อา."]


def th(t):
    t = t + timedelta(hours=7)
    return f"{TH_DAY[t.weekday()]} {t:%d/%m %H:%M}"


def list_recent(a, sig, sub, times, tf_min, cross, ema_at, close_at, sl_d, tp_d, spread, comm, usd):
    """ทุกจุดตัดในช่วงล่าสุด: เข้าไม้หรือข้าม + ผลแต่ละไม้ (เวลาไทย, แท่งตามเวลาเปิด)"""
    side = {"buy": 1, "sell": -1, "both": 0}[a.list_side]
    if side:
        trades = simulate(sig, sub, times, tf_min, lambda b: side if cross.get(b[0], 0) == side else 0,
                          sl_d, tp_d, spread, comm, False, False)
    else:
        trades = simulate_all(sig, sub, times, tf_min, cross, sl_d, tp_d, spread, comm)
    by_entry = {t["time"]: t for t in trades}
    nxt = {sig[i][0]: sig[i + 1][0] for i in range(len(sig) - 1)}
    since = sig[-1][0] - timedelta(days=a.list_days)
    pts = [t for t in sorted(cross) if (cross[t] == side or not side) and t >= since]
    title = {1: "ตัดขึ้น → Buy", -1: "ตัดลง → Sell", 0: "ตัดขึ้น Buy / ตัดลง Sell ทุกจุด (ไม่ข้าม)"}[side]
    print(f"\n===== จุด{title} EMA{a.ema} บน {a.signal_tf} "
          f"ย้อนหลัง {a.list_days} วัน (เวลาไทย, แท่งเรียกตามเวลาเปิดแบบในกราฟ) =====")
    print(f"ข้อมูลถึงแท่ง {th(sig[-1][0])} | SL/TP ไล่ด้วย {a.tf or 'M15'} | ราคาเป็น bid "
          f"(Buy เข้าที่ ask ≈ bid + spread, Sell ปิดที่ ask)")
    hdr = (f"{'แท่งที่ตัด':<16}{'ปิด':>11}{'EMA':>11}  {'เข้า (แท่งถัดไป)':<16}{'ราคาเข้า':>11}{'SL':>11}"
           f"{'TP':>11}  {'ผล':<20}{'USD':>7}")
    print(hdr)
    print("-" * len(hdr))
    f = lambda x: f"{x:,.2f}"
    for t in pts:
        e_t = nxt.get(t)
        tr = by_entry.get(e_t) if e_t else None
        head = f"{th(t):<16}{f(close_at[t]):>11}{f(ema_at[t]):>11}  "
        if tr is None:
            why = "ยังไม่มีแท่งถัดไป" if e_t is None else "ข้าม: ไม้ก่อนหน้ายังเปิดอยู่ (ทิศเดียวกัน)"
            print(head + why)
            continue
        j = bisect.bisect_left(times, tr["time"])
        sd = tr["side"]
        entry = sub[j][1] + (spread if sd > 0 else 0.0)
        exit_t = sub[j][0] + timedelta(hours=tr["hours"])
        res = {"TP": "ชนะ (TP)", "SL": "แพ้ (SL)", "end": "ยังเปิดอยู่"}.get(tr["reason"], tr["reason"])
        res = ("B " if sd > 0 else "S ") + res
        if tr["amb"]:
            res += "*"
        if tr["reason"] != "end":
            res += " " + th(exit_t).split(" ", 1)[1]
        print(head + f"{th(tr['time']):<16}{f(entry):>11}{f(entry - sd * sl_d):>11}{f(entry + sd * tp_d):>11}  "
              f"{res:<20}{tr['pnl'] * usd:>+7.2f}")
    done = [by_entry[nxt[t]] for t in pts if nxt.get(t) in by_entry and by_entry[nxt[t]]["reason"] != "end"]
    if done:
        w = sum(x["pnl"] > 0 for x in done)
        print("-" * len(hdr))
        print(f"รวมช่วงนี้: เข้า {len(done)} ไม้ | ชนะ {w} | แพ้ {len(done) - w} | "
              f"{sum(x['pnl'] for x in done) * usd:+.2f} USD ที่ 0.01 lot | * = แท่งเดียวชนทั้ง SL/TP นับเป็นแพ้")


if __name__ == "__main__":
    main()
