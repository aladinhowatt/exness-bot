#!/usr/bin/env python3
"""
บอทถือตามเทรนด์ D1 (Long/Short) สำหรับ Exness API
----------------------------------------------------
กลยุทธ์ (ผ่าน backtest 2 ปี + ทดสอบ EMA 20–200):
  - ราคาปิด D1 เหนือ EMA50 → ถือ Buy
  - ราคาปิด D1 ใต้ EMA50   → ถือ Sell
  - เทรนด์เปลี่ยน → ปิดไม้เดิม เปิดฝั่งใหม่ (เช็กวันละครั้งตอนแท่ง D1 ปิด = 07:00 น. เวลาไทย)
  - มี SL ฉุกเฉินที่เซิร์ฟเวอร์ (ค่าเริ่มต้น 15% จากราคาเข้า) กันกรณีราคาร่วงแรงผิดปกติ

ต้องมีไฟล์ exness_api_bot.py และ exness_config.env อยู่โฟลเดอร์เดียวกัน

วิธีใช้:
    python exness_trend_bot.py                 # DRY RUN — แจ้งว่าจะทำอะไร ไม่ส่งออเดอร์
    python exness_trend_bot.py --live          # ส่งออเดอร์จริง (ถามยืนยัน)
    python exness_trend_bot.py --live --yes    # ส่งออเดอร์จริง ไม่ถาม (ใช้กับ VPS/systemd)

แจ้งเตือน Discord (ไม่บังคับ): ใส่บรรทัดนี้ใน exness_config.env
    DISCORD_WEBHOOK=https://discord.com/api/webhooks/...
"""

import argparse
import os
import sys
import time
from datetime import datetime, timezone

import requests

import exness_api_bot as core

# ============================ ตั้งค่า ============================
INSTRUMENT = "BTCUSD"
VOLUME = "0.01"            # BTCUSD 0.01 lot = 0.01 BTC
TREND_TIMEFRAME = "D1"
TREND_TF_MINUTES = 1440
TREND_EMA = 50
EMERGENCY_SL_PCT = 15.0    # SL ฉุกเฉิน % จากราคาเข้า (ใส่ None = ไม่ตั้ง)
CHECK_EVERY_SEC = 300      # เช็กทุก 5 นาที (ลงมือจริงเฉพาะเมื่อมีแท่ง D1 ใหม่)
D1_BARS = TREND_EMA * 3    # จำนวนแท่ง D1 ที่ใช้คำนวณ EMA
# ================================================================


def notify(msg, live):
    prefix = "" if live else "[DRY RUN] "
    core.log(prefix + msg)
    url = os.environ.get("DISCORD_WEBHOOK")
    if url:
        try:
            requests.post(url, json={"content": f"🤖 {prefix}{INSTRUMENT}: {msg}"}, timeout=10)
        except requests.RequestException:
            pass


def get_trend(cli):
    bars = core.closed_only(core.parse_ohlc(
        cli.candles(INSTRUMENT, TREND_TIMEFRAME, D1_BARS, TREND_TF_MINUTES)), TREND_TF_MINUTES)
    if len(bars) < TREND_EMA + 5:
        raise core.ExnessError(f"ข้อมูล D1 ไม่พอ ({len(bars)} แท่ง)")
    closes = [b[4] for b in bars]
    ema = core.ema_series(closes, TREND_EMA)[-1]
    trend = "buy" if closes[-1] > ema else "sell" if closes[-1] < ema else None
    return trend, bars[-1][0], closes[-1], ema


def reconcile(cli, live, digits):
    """ปรับโพซิชันให้ตรงกับเทรนด์ล่าสุด คืน True ถ้าทุกอย่างเรียบร้อย"""
    trend, bar_time, close, ema = get_trend(cli)
    core.log(f"D1 ปิด {bar_time:%Y-%m-%d}: ราคา {close:,.2f} | EMA{TREND_EMA} {ema:,.2f} → "
             f"{'ขาขึ้น (Buy)' if trend == 'buy' else 'ขาลง (Sell)' if trend == 'sell' else 'ไม่ชัด'}")
    if trend is None:
        return True

    positions = core.parse_positions(cli.snapshot(), INSTRUMENT)
    ok = True

    for p in positions:
        if p["side"] != trend:
            desc = f"ปิด {p['side'].upper()} #{p['id']} (เทรนด์เปลี่ยนเป็น {trend.upper()})"
            if live:
                res = cli.wait_operation(cli.close_position(p["id"]))
                ok &= res.get("status") == "confirmed"
                notify(f"{desc} → {res.get('status')} {res.get('error_code') or ''}", live)
            else:
                notify(desc, live)

    if not any(p["side"] == trend for p in positions):
        sl = None
        if EMERGENCY_SL_PCT:
            d = 1 if trend == "buy" else -1
            sl = close * (1 - d * EMERGENCY_SL_PCT / 100)
        desc = (f"เปิด {trend.upper()} {VOLUME} lot (~{close:,.2f})"
                + (f" SL ฉุกเฉิน {sl:,.{digits}f}" if sl else ""))
        if live:
            res = cli.wait_operation(cli.open_position(INSTRUMENT, trend, VOLUME, sl, None, digits))
            ok &= res.get("status") == "confirmed"
            notify(f"{desc} → {res.get('status')} {res.get('error_code') or ''}", live)
        else:
            notify(desc, live)
    else:
        core.log(f"ถือ {trend.upper()} อยู่แล้ว — ไม่ต้องทำอะไร")
    return ok


def run(cli, live):
    mode = "LIVE" if live else "DRY RUN"
    try:
        digits = int(core.find_key(cli.conditions(INSTRUMENT), "point_digits") or 2)
    except (core.ExnessError, ValueError, TypeError):
        digits = 2
    notify(f"เริ่มบอท ({mode}) เทรนด์ {TREND_TIMEFRAME} EMA{TREND_EMA} | {VOLUME} lot | "
           f"SL ฉุกเฉิน {EMERGENCY_SL_PCT}%", live)

    # ปรับโพซิชันเฉพาะตอนแท่ง D1 ใหม่ปิด (~07:00 น.) เท่านั้น
    # ปิดไม้เองระหว่างวัน / รีสตาร์ท / เน็ตหลุด → บอทไม่เปิดใหม่จนกว่าแท่ง D1 ถัดไปปิด
    last_bar, last_heartbeat = None, 0.0
    try:
        _, last_bar, _, _ = get_trend(cli)
        core.log(f"แท่ง D1 ล่าสุด {last_bar:%Y-%m-%d} — จะปรับโพซิชันครั้งถัดไปเมื่อแท่ง D1 ใหม่ปิด (~07:00 น.)")
    except (core.ExnessError, requests.RequestException) as e:
        core.log(f"อ่านแท่ง D1 ตอนเริ่มไม่ได้ ({e}) — จะปรับโพซิชันทันทีที่อ่านได้")
    while True:
        try:
            _, bar_time, _, _ = get_trend(cli)
            if bar_time != last_bar:
                if reconcile(cli, live, digits):
                    last_bar = bar_time          # ทำครบแล้ว — วันนี้ไม่แตะอีก
                else:
                    notify("บางคำสั่งไม่สำเร็จ — จะลองใหม่รอบถัดไป", live)
            if time.time() - last_heartbeat > 6 * 3600:
                snap = cli.snapshot()
                pos = core.parse_positions(snap, INSTRUMENT)
                core.log(f"ทำงานปกติ | equity {core.parse_equity(snap)} | "
                         f"โพซิชัน: {', '.join(p['side'].upper() for p in pos) or 'ไม่มี'}")
                last_heartbeat = time.time()
        except core.ExnessError as e:
            notify(f"API ผิดพลาด: {e}", live)
        except requests.RequestException as e:
            core.log(f"เครือข่ายผิดพลาด: {e}")
        time.sleep(CHECK_EVERY_SEC)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="ส่งออเดอร์จริง")
    ap.add_argument("--yes", action="store_true", help="ไม่ต้องถามยืนยัน (สำหรับ VPS)")
    args = ap.parse_args()

    core.load_config()
    cli = core.ExnessClient(os.environ["EXN_API_KEY"], core.load_private_key(os.environ["EXN_PRIVATE_KEY"]),
                            os.environ["EXN_ACCOUNT_ID"], os.environ["EXN_DISCOVERY_BASE_URL"])
    if args.live and not args.yes:
        if input("ยืนยันส่งออเดอร์ด้วยเงินจริง? พิมพ์ YES: ").strip() != "YES":
            sys.exit("ยกเลิก")
    try:
        core.log(f"Access Point: {cli.discover()}")
        run(cli, args.live)
    except KeyboardInterrupt:
        core.log("หยุดโดยผู้ใช้ — โพซิชันที่เปิดอยู่ยังคงอยู่")
    except core.ExnessError as e:
        sys.exit(f"ผิดพลาด: {e}")


if __name__ == "__main__":
    main()
