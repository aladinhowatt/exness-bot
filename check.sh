#!/bin/bash
cd /root/bot
P=venv/bin/python
S=exness_ladder_bot.py
echo "===== สถานะ service ====="
for s in exness-bot exness-ladder exness-ladder-xau2 exness-ladder-btc; do
  echo "$s: $(systemctl is-active $s)"
done
echo; echo "===== BTC สองทาง (DRY) ====="
$P $S --status --instrument BTCUSD --side both --seed 10
sleep 2
echo; echo "===== ทอง สองทาง (DRY) ====="
$P $S --status --side both
sleep 2
echo; echo "===== ทอง Buy อย่างเดียว (DRY) ====="
$P $S --status
echo; echo "===== เปิด/ปิดไม้ 7 วันล่าสุด ====="
journalctl -u exness-ladder -u exness-ladder-xau2 -u exness-ladder-btc \
  --since "7 days ago" --no-pager -o cat | grep -E "\] (เปิด|ปิด) "
echo; echo "===== บอท BTC ตัวจริง ====="
journalctl -u exness-bot -n 3 --no-pager -o cat
