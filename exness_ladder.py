#!/usr/bin/env python3
"""
ทดสอบแผน "บันได 3 ขั้น" (ทบกำไรเมื่อชนะ, แพ้แล้วเริ่มใหม่)
-------------------------------------------------------------
กติกา (ค่าเริ่มต้น):
  - ทุน $100 แบ่งเป็น 10 ก้อน ก้อนละ $10
  - ขั้น 1: เสี่ยง $10 (0.01 lot) SL $10 / TP $20  → ชนะได้ $30
  - ขั้น 2: เอา $30 ทั้งหมดไปเสี่ยง (0.03 lot)       → ชนะได้ $90
  - ขั้น 3: เอา $90 ทั้งหมดไปเสี่ยง (0.09 lot)       → ชนะได้ $270 = สำเร็จ หยุดเล่น
  - แพ้ขั้นไหนก็ตาม เสียก้อนนั้นไป แล้วเริ่มขั้น 1 ด้วยก้อนใหม่
  - ก้อนหมด 10 ก้อน = จบ

สัญญาณเลือกทิศ (ดูจากแท่ง D1 หรือ H4 ด้วย --signal-tf H4 ที่ปิดแล้ว เข้าที่ราคาเปิดแท่งถัดไป ถือจนชน SL หรือ TP):
  - Ichimoku เมฆ: ราคาปิดเหนือเมฆ → Buy / ใต้เมฆ → Sell / อยู่ในเมฆ → ไม่เข้า
    ลอง 5 ชุดค่า (9/26/52 มาตรฐาน ฯลฯ) ทั้งแบบสองทาง, Buy อย่างเดียว, Sell อย่างเดียว
  - ตามสีแท่ง D1 (แผนเดิม)
เทียบกับ: สวน Ichimoku, Buy ทุกวัน, Sell ทุกวัน, สุ่มทิศ (ไว้ดูว่าสัญญาณช่วยจริงไหม)
และ "ไม้เดียว TP ใหญ่" ที่ให้ผลตอบแทนเท่ากัน (เสี่ยง $10 เอา $260 ในไม้เดียว ทิศตาม Ichimoku)

ผลจริงจากประวัติ: เริ่มเล่นจากทุกวันที่เป็นไปได้ แล้วนับว่ากี่ % ไปถึง $270

วิธีใช้ (บน VPS):
    venv/bin/python exness_ladder.py --instrument XAUUSD
    venv/bin/python exness_ladder.py --instrument EURUSD
    venv/bin/python exness_ladder.py --instrument XAUUSD --seed-usd 30     # SL $30 / TP $60
    venv/bin/python exness_ladder.py --instrument BTCUSD
    venv/bin/python exness_ladder.py --instrument EURUSD --seed-usd 5      # 50 pip / 100 pip
    venv/bin/python exness_ladder.py --instrument XAUUSD --seed-usd 30 --ema    # Ichimoku + EMA 20/50/100/200
    venv/bin/python exness_ladder.py --instrument XAUUSD --seed-usd 30 --ema --signal-tf H4   # สัญญาณจากแท่ง H4
    venv/bin/python exness_ladder.py --instrument XAUUSD --seed-usd 30 --psar  # Parabolic SAR เดี่ยว/ผสม
    venv/bin/python exness_ladder.py --instrument XAUUSD --seed-usd 30 --rr 3 --ema 50 --signal-tf H1   # สัญญาณ H1, RR 3
"""

import argparse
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
from exness_indicator_search import sig_ichi_cloud, sig_psar

ICHI = ((9, 26, 52), (7, 22, 44), (10, 30, 60), (12, 24, 120), (20, 60, 120))
PSAR = ((0.02, 0.2), (0.01, 0.1), (0.02, 0.1), (0.005, 0.05), (0.01, 0.2))
GROW = 3.0          # เงินในบันไดโตกี่เท่าเมื่อชนะ = 1 + RR (ตั้งใน main)


def play(trades, start, scale, steps, seeds, seed_usd):
    """เล่นแผนบันไดเริ่มที่ไม้ลำดับ start คืน None ถ้าข้อมูลหมดก่อนเล่นจบ"""
    bank, used, step, pot = seeds * seed_usd, 0, 0, 0.0
    for k in range(start, len(trades)):
        t = trades[k]
        if t["reason"] == "end":
            return None
        if step == 0:
            if used == seeds:
                break
            used += 1
            bank -= seed_usd
            pot = float(seed_usd)
        pot += t["pnl"] * scale * (GROW ** step if steps > 1 else 1)
        if t["pnl"] > 0:
            step += 1
            if step == steps:
                bank += pot
                end = t["time"] + timedelta(hours=t["hours"])
                return {"ok": True, "bank": bank, "used": used,
                        "days": (end - trades[start]["time"]).days}
        else:
            bank += pot          # เศษที่เหลือ (ปกติติดลบนิดหน่อยจากค่าคอม)
            step, pot = 0, 0.0
    else:
        return None
    end = trades[k - 1]["time"] + timedelta(hours=trades[k - 1]["hours"])
    return {"ok": False, "bank": bank, "used": used, "days": (end - trades[start]["time"]).days}


def evaluate(trades, scale, steps, seeds, seed_usd):
    runs = [r for r in (play(trades, s, scale, steps, seeds, seed_usd) for s in range(len(trades))) if r]
    if not runs:
        return None
    wins = [r for r in runs if r["ok"]]
    return {"starts": len(runs), "ok": 100 * len(wins) / len(runs),
            "bank": statistics.mean(r["bank"] for r in runs),
            "days": statistics.median(r["days"] for r in runs),
            "days_ok": statistics.median(r["days"] for r in wins) if wins else None}


def agree(maps, t):
    """ทิศที่ทุกสัญญาณเห็นตรงกัน ณ แท่ง t (ถ้ามีตัวไหนไม่ตรงหรือเป็น 0 → 0)"""
    d = 0
    for m in maps:
        v = m.get(t, 0)
        if v == 0 or (d and v != d):
            return 0
        d = v
    return d


def compare_section(title, rule, groups, ctx):
    """groups: [(ชื่อ, [[map, map, ...] ต่อ 1 ชุดค่า, ...])] → ตารางผลเป็นช่วง ต่ำสุด–สูงสุด"""
    d1, sub, times, tf_min, sl_d, tp_d, spread, comm, usd, steps, seeds, seed, rand = ctx

    def make(maps, mode):
        def f(b):
            d = agree(maps, b[0])
            return max(d, 0) if mode == 1 else min(d, 0) if mode == -1 else d
        return f

    def stats(fn):
        tr = simulate(d1, sub, times, tf_min, fn, sl_d, tp_d, spread, comm, False, False)
        done = [t for t in tr if t["reason"] != "end"]
        e = evaluate(tr, usd, steps, seeds, seed)
        if not done or e is None:
            return None
        return {"n": len(done), "wr": 100 * sum(t["pnl"] > 0 for t in done) / len(done),
                "ok": e["ok"], "bank": e["bank"], "days": e["days_ok"]}

    ok = sorted(r["ok"] for r in rand if r)
    lo_r, hi_r = ok[len(ok) // 20], ok[-len(ok) // 20 - 1]
    rng_txt = lambda v, f="{:.0f}": f.format(v[0]) if len(v) == 1 or min(v) == max(v) else \
        f"{f.format(min(v))}–{f.format(max(v))}"
    print(f"\n===== {title} =====")
    print(f"กติกา: {rule}")
    print(f"สุ่มทิศ: สำเร็จเฉลี่ย {statistics.mean(ok):.1f}% (ช่วง 90%: {lo_r:.0f}–{hi_r:.0f}%) "
          f"| ทุน ${seed * seeds:g}\n")
    hdr = f"{'ตัวกรอง':<28}{'แบบ':<8}{'ไม้':>10}{'ชนะ%':>11}{'สำเร็จจริง%':>15}{'เงินจบเฉลี่ย':>15}{'ถ้าสำเร็จ(วัน)':>15}"
    print(hdr)
    print("-" * len(hdr))
    best = []
    for gname, variants in groups:
        for mode, mname in ((0, "สองทาง"), (1, "Buy"), (-1, "Sell")):
            res = [r for r in (stats(make(maps, mode)) for maps in variants) if r]
            if not res:
                print(f"{gname:<28}{mname:<8}  ไม่มีไม้")
                continue
            days = [r["days"] for r in res if r["days"] is not None]
            mark = " ✓" if min(r["ok"] for r in res) > hi_r else ""
            print(f"{gname:<28}{mname:<8}{rng_txt([r['n'] for r in res]):>10}"
                  f"{rng_txt([r['wr'] for r in res], '{:.1f}'):>11}{rng_txt([r['ok'] for r in res], '{:.1f}'):>15}"
                  f"{rng_txt([r['bank'] for r in res]):>15}{rng_txt(days) if days else '-':>15}{mark}")
            best.append((statistics.median(r["bank"] for r in res), min(r["ok"] for r in res), gname, mname))
        print()
    print("-" * len(hdr))
    print(f"✓ = ทุกชุดค่าสำเร็จสูงกว่าขอบบนของการสุ่ม ({hi_r:.0f}%)")
    best.sort(reverse=True)
    print("\nเรียงตามเงินจบเฉลี่ย (ค่ากลาง) 5 อันดับแรก:")
    for bank, mn, g, m in best[:5]:
        print(f"  {g} {m}: เงินจบเฉลี่ย ${bank:.0f} | สำเร็จต่ำสุด {mn:.1f}%")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--instrument", default="XAUUSD")
    ap.add_argument("--seed-usd", type=float, default=10.0, help="เงินต่อก้อน = SL ขั้นแรก (USD)")
    ap.add_argument("--seeds", type=int, default=10, help="จำนวนก้อน")
    ap.add_argument("--steps", type=int, default=3, help="ต้องชนะติดกันกี่ไม้")
    ap.add_argument("--rr", type=float, default=2.0, help="TP = RR x SL (ค่าเริ่มต้น 2)")
    ap.add_argument("--tf", choices=list(TF_MIN), help="TF เล็กที่ใช้ไล่ดูว่าชน SL หรือ TP ก่อน "
                                                      "(ไม่ใส่ = H1 หรือ M15 ถ้าสัญญาณ H1)")
    ap.add_argument("--signal-tf", default="D1", choices=["D1", "H4", "H1"], help="TF ที่ใช้ดูสัญญาณ Ichimoku/EMA")
    ap.add_argument("--days", type=int, help="ย้อนหลังกี่วัน (ไม่ใส่ = 2100 หรือ ~3 ปีถ้าใช้ M15)")
    ap.add_argument("--spread", type=float, help="spread หน่วย PIP (ไม่ใส่ = ค่า preset)")
    ap.add_argument("--commission", type=float, help="ค่าคอม USD/lot/ข้าง (ไม่ใส่ = ดึงจากบัญชี)")
    ap.add_argument("--random-runs", type=int, default=100, help="จำนวนรอบของแผนสุ่มทิศ")
    ap.add_argument("--ema", nargs="?", const="20,50,100,200",
                    help="เทียบ Ichimoku + ตัวกรอง EMA (เช่น --ema หรือ --ema 50,200)")
    ap.add_argument("--psar", action="store_true", help="เทียบ Parabolic SAR (เดี่ยว / + EMA50 / + Ichimoku)")
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args()

    p = bot.PRESETS.get(re.sub(r"[a-z]+$", "", args.instrument).upper())
    if p is None:
        sys.exit(f"ไม่มีค่า preset ของ {args.instrument}")
    bot.INSTRUMENT, bot.PIP, bot.CONTRACT, bot.DEFAULT_SPREAD = args.instrument, p["PIP"], p["CONTRACT"], p["SPREAD"]
    global GROW
    GROW = 1 + args.rr
    if args.tf is None:
        args.tf = "M15" if args.signal_tf == "H1" else "H1"
    if args.days is None:
        args.days = {"M5": 700, "M15": 1060, "M30": 1060}.get(args.tf, 2100)   # Exness เก็บ M5 2 ปี, M15 3 ปี
    tf_min = TF_MIN[args.tf]

    holder = []
    try:
        sig_min = {"D1": 1440, "H4": 240, "H1": 60}[args.signal_tf]
        if sig_min <= tf_min:
            sys.exit("--tf ต้องเล็กกว่า --signal-tf")
        d1 = bot.closed_only(bt.load_or_fetch(holder, args.signal_tf, sig_min, args.days, args.refresh), sig_min)
        sub = bot.closed_only(bt.load_or_fetch(holder, args.tf, tf_min, args.days, args.refresh), tf_min)
    except bot.ExnessError as e:
        sys.exit(f"ดึงข้อมูลไม่ได้: {e}")
    if len(d1) < 200 or len(sub) < 2000:
        sys.exit(f"ข้อมูลไม่พอ ({args.signal_tf} {len(d1)} แท่ง, {args.tf} {len(sub)} แท่ง)")
    dd = {"h": [b[2] for b in d1], "l": [b[3] for b in d1], "c": [b[4] for b in d1]}
    ichi = {p: dict(zip((b[0] for b in d1), sig_ichi_cloud(dd, *p, False))) for p in ICHI}   # คำนวณก่อนตัดช่วง
    psar = {q: dict(zip((b[0] for b in d1), sig_psar(dd, *q, False))) for q in PSAR} if args.psar else {}
    emas = [int(x) for x in args.ema.split(",")] if args.ema else []
    ema_dir = {}
    for n in sorted(set(emas) | ({50} if args.psar else set())):
        e = bot.ema_series(dd["c"], n)
        ema_dir[n] = {b[0]: (0 if x is None else 1 if b[4] > x else -1 if b[4] < x else 0) for b, x in zip(d1, e)}
    d1 = [b for b in d1 if b[0] >= sub[0][0] - timedelta(days=1)]
    times = [b[0] for b in sub]

    cost_args = SimpleNamespace(swap_long=None, swap_short=None, commission=None, no_costs=False)
    if args.commission is not None:
        cost_args = SimpleNamespace(swap_long=0.0, swap_short=0.0, commission=args.commission, no_costs=False)
    comm = st.load_costs(cost_args, holder)["comm"]

    seed, steps, seeds = args.seed_usd, args.steps, args.seeds
    usd = bot.CONTRACT * 0.01                                  # USD ต่อราคาขยับ 1 หน่วย ที่ 0.01 lot
    sl_d, tp_d = seed / usd, args.rr * seed / usd
    spread = (args.spread if args.spread is not None else bot.DEFAULT_SPREAD) * bot.PIP
    target = seed * GROW ** steps
    big_tp_d = (target - seed) / usd                           # ไม้เดียวที่ได้เท่ากัน
    lots = " → ".join(f"{0.01 * GROW ** i:.2f}" for i in range(steps))
    fmt = lambda x: f"{x:.2f}" if bot.PIP >= 0.01 else f"{x / bot.PIP:.0f} pip"

    print(f"\n{args.instrument} | {d1[0][0]:%Y-%m-%d} → {d1[-1][0]:%Y-%m-%d} | สัญญาณจากแท่ง {args.signal_tf} | ไล่ดู SL/TP ด้วย {args.tf}")
    print(f"ทุน ${seed * seeds:g} = {seeds} ก้อน x ${seed:g} | ต้องชนะติด {steps} ไม้ | lot {lots} | เป้า ${target:g}")
    print(f"SL ขั้นแรก ${seed:g} = ราคาขยับ {fmt(sl_d)} | TP ${args.rr * seed:g} = {fmt(tp_d)} (RR {args.rr:g}:1) | "
          f"ต้นทุนต่อไม้ขั้นแรก ≈ ${(spread + comm) * usd:.2f}")

    print(f"\n===== คณิตศาสตร์ (ไม่มีต้นทุน) =====")
    print(f"{'อัตราชนะต่อไม้':<16}{'ชนะติด ' + str(steps) + ' ไม้':>14}{'สำเร็จอย่างน้อย 1 ใน ' + str(seeds):>24}"
          f"{'เสียหมด $' + format(seed * seeds, 'g'):>16}{'เงินจบเฉลี่ย':>14}")
    for wr in sorted({0.20, 1 / GROW, 0.30, 0.35, 0.40, 0.50}):
        s = wr ** steps
        any_ok = 1 - (1 - s) ** seeds
        # ค่าคาดหวัง: เล่นจนสำเร็จหรือก้อนหมด (ก้อนที่ไม่ได้ใช้ยังอยู่)
        exp_bank = sum((1 - s) ** (k - 1) * s * (target + (seeds - k) * seed) for k in range(1, seeds + 1))
        print(f"{100 * wr:>6.1f}%{'':<9}{100 * s:>13.1f}%{100 * any_ok:>23.1f}%{100 * (1 - any_ok):>15.1f}%"
              f"{exp_bank:>13.0f}")
    print(f"(ที่ RR {args.rr:g}:1 ถ้าไม่มีความได้เปรียบ อัตราชนะจะอยู่ราว {100 / GROW:.1f}% "
          f"และเงินจบเฉลี่ย ≈ ทุนเดิม ก่อนหักต้นทุน)")

    follow = lambda b: 1 if b[4] > b[1] else -1 if b[4] < b[1] else 0
    ich = lambda p: (lambda b: ichi[p].get(b[0], 0))
    std = ICHI[0]
    tag = lambda p: "/".join(map(str, p))
    variants = [(f"Ichi {tag(p)} สองทาง", ich(p)) for p in ICHI]
    variants += [(f"Ichi {tag(p)} Buy", lambda b, p=p: max(ich(p)(b), 0)) for p in ICHI]
    variants += [(f"Ichi {tag(p)} Sell", lambda b, p=p: min(ich(p)(b), 0)) for p in ICHI]
    variants += [("สวน Ichimoku", lambda b: -ich(std)(b)),
                 ("ตามสีแท่ง (แผนเดิม)", follow),
                 ("Buy ทุกวัน", lambda b: 1), ("Sell ทุกวัน", lambda b: -1)]

    if emas or args.psar:
        rng = random.Random(42)
        rand = [evaluate(simulate(d1, sub, times, tf_min, lambda b: rng.choice((1, -1)), sl_d, tp_d, spread, comm,
                                  False, False), usd, steps, seeds, seed) for _ in range(args.random_runs)]
        ctx = (d1, sub, times, tf_min, sl_d, tp_d, spread, comm, usd, steps, seeds, seed, rand)
        std = ICHI[0]
        if emas:
            groups = [("Ichimoku อย่างเดียว", [[ichi[p]] for p in ICHI])]
            for n in emas:
                groups += [(f"EMA{n} อย่างเดียว", [[ema_dir[n]]]),
                           (f"Ichimoku + EMA{n}", [[ichi[p], ema_dir[n]] for p in ICHI])]
            compare_section("Ichimoku + EMA (ผลเป็นช่วง ต่ำสุด–สูงสุด จาก Ichimoku 5 ชุดค่า)",
                            "Ichimoku + EMA = Buy เมื่อเหนือเมฆ และ เหนือ EMA / Sell เมื่อใต้เมฆ และ ใต้ EMA",
                            groups, ctx)
            print("ถ้า Ichimoku + EMA ไม่ดีกว่า Ichimoku อย่างเดียว แปลว่า EMA ไม่ได้ช่วยเพิ่ม")
        if args.psar:
            e50 = ema_dir[50]
            groups = [("PSAR อย่างเดียว", [[psar[q]] for q in PSAR]),
                      ("PSAR + EMA50", [[psar[q], e50] for q in PSAR]),
                      ("PSAR + Ichimoku", [[psar[q], ichi[std]] for q in PSAR]),
                      ("PSAR + Ichimoku + EMA50", [[psar[q], ichi[std], e50] for q in PSAR]),
                      ("Ichimoku + EMA50 (ตัวเทียบ)", [[ichi[p], e50] for p in ICHI])]
            compare_section("Parabolic SAR (ผลเป็นช่วง จาก PSAR 5 ชุดค่า: " +
                            ", ".join(f"{a}/{m}" for a, m in PSAR) + ")",
                            "PSAR อยู่ใต้ราคา = Buy / เหนือราคา = Sell | แบบผสม: ทุกตัวต้องชี้ทิศเดียวกันถึงเข้า "
                            "(Ichimoku ใช้ 9/26/52)", groups, ctx)
        return

    print(f"\n===== ผลจริงจากประวัติ (เริ่มเล่นจากทุกจุดที่เป็นไปได้, มองแง่ร้าย) =====")
    hdr = (f"{'แผน':<24}{'ไม้':>6}{'ชนะ%':>7}{'คาด%':>7}{'สำเร็จจริง%':>13}{'เงินจบเฉลี่ย':>14}"
           f"{'ใช้เวลา(วัน)':>13}{'ถ้าสำเร็จ(วัน)':>15}")
    print(hdr)
    print("-" * len(hdr) * 1)

    def row(name, trades, steps_, scale=1.0):
        done = [t for t in trades if t["reason"] != "end"]
        wr = sum(t["pnl"] > 0 for t in done) / len(done) if done else 0
        s = wr ** steps_
        e = evaluate(trades, usd * scale, steps_, seeds, seed)
        if e is None:
            print(f"{name:<24}  ข้อมูลไม่พอให้เล่นจบสักรอบ")
            return
        dok = f"{e['days_ok']:.0f}" if e["days_ok"] is not None else "-"
        print(f"{name:<24}{len(done):>6}{100 * wr:>7.1f}{100 * (1 - (1 - s) ** seeds):>7.1f}{e['ok']:>13.1f}"
              f"{e['bank']:>14.0f}{e['days']:>13.0f}{dok:>15}")

    for i, (name, fn) in enumerate(variants):
        row(name, simulate(d1, sub, times, tf_min, fn, sl_d, tp_d, spread, comm, False, False), steps)
        if i in (len(ICHI) - 1, 2 * len(ICHI) - 1, 3 * len(ICHI) - 1):
            print()

    rng = random.Random(42)
    rand = [evaluate(simulate(d1, sub, times, tf_min, lambda b: rng.choice((1, -1)), sl_d, tp_d, spread, comm,
                              False, False), usd, steps, seeds, seed) for _ in range(args.random_runs)]
    rand = [r for r in rand if r]
    if rand:
        ok = sorted(r["ok"] for r in rand)
        print(f"{'สุ่มทิศ (' + str(len(rand)) + ' รอบ)':<24}{'':>6}{'':>7}{'':>7}{statistics.mean(ok):>13.1f}"
              f"{statistics.mean(r['bank'] for r in rand):>14.0f}{statistics.median(r['days'] for r in rand):>13.0f}"
              f"   ช่วง 90%: {ok[len(ok) // 20]:.0f}–{ok[-len(ok) // 20 - 1]:.0f}%")

    big = simulate(d1, sub, times, tf_min, ich(std), sl_d, big_tp_d, spread, comm, False, False)
    row(f"Ichimoku ไม้เดียว TP ${target - seed:g}", big, 1)
    print("-" * len(hdr))
    print("ชนะ% = อัตราชนะต่อไม้ | คาด% = โอกาสสำเร็จถ้าแต่ละไม้เป็นอิสระกัน | "
          "สำเร็จจริง% = จากการเล่นย้อนหลังจริง")
    print(f"เงินจบเฉลี่ย ต่ำกว่า ${seed * seeds:g} = แผนนี้ขาดทุนโดยเฉลี่ย | "
          "สัญญาณที่ช่วยจริง ต้องดีกว่า 'สุ่มทิศ' ชัดเจน และ Ichimoku ควรดีเกือบทุกชุดค่า ไม่ใช่แค่ชุดเดียว")


if __name__ == "__main__":
    main()
