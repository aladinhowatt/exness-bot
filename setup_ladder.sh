#!/bin/bash
# ติดตั้งบอทแผนบันได (exness_ladder_bot.py) เป็น service: exness-ladder — รันตลอด 24 ชม. เริ่มใหม่เองเมื่อรีบูต
# แยกจากบอท BTC (exness-bot) — สองตัวรันพร้อมกันได้
#
# วิธีใช้ (อยู่ในโฟลเดอร์ /root/bot):
#   bash setup_ladder.sh                                   → DRY RUN (ไม่ส่งออเดอร์) ใช้ exness_config.env
#   bash setup_ladder.sh live exness_config_ladder.env     → ส่งออเดอร์จริง ใช้ config ของบัญชีแยก
#   EXTRA="--instrument BTCUSD --side both --seed 10" bash setup_ladder.sh   → แผน B (BTC)
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
MODE="${1:-dry}"
CONF="${2:-exness_config.env}"

for f in exness_api_bot.py exness_ladder_bot.py "$CONF"; do
  [ -f "$DIR/$f" ] || { echo "ไม่พบไฟล์ $f ใน $DIR"; exit 1; }
done
sed -i 's/\r$//' "$DIR/exness_ladder_bot.py" "$DIR/$CONF"
chmod 600 "$DIR/$CONF"

if [ ! -x "$DIR/venv/bin/python" ]; then
  echo "==> ติดตั้ง Python venv"
  apt-get update -y -qq && apt-get install -y -qq python3-venv
  python3 -m venv "$DIR/venv"
  "$DIR/venv/bin/pip" install -q --upgrade pip requests cryptography
fi

ARGS="--config $CONF $EXTRA"
[ "$MODE" = "live" ] && ARGS="--live --yes $ARGS"

echo "==> ทดสอบการเชื่อมต่อ"
"$DIR/venv/bin/python" "$DIR/exness_ladder_bot.py" --status $ARGS | head -3

echo "==> สร้าง service: exness-ladder ($MODE)"
cat > /etc/systemd/system/exness-ladder.service <<EOF
[Unit]
Description=Exness ladder bot (Ichimoku + EMA)
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$DIR
ExecStart=$DIR/venv/bin/python -u $DIR/exness_ladder_bot.py $ARGS
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable exness-ladder >/dev/null
systemctl restart exness-ladder
sleep 5
journalctl -u exness-ladder -n 6 --no-pager

cat <<EOF

เสร็จแล้ว — บอทบันไดรันอยู่เบื้องหลัง ($MODE)
  ดู log สด        : journalctl -u exness-ladder -f
  ดูสถานะ/ประวัติ    : venv/bin/python exness_ladder_bot.py --status $ARGS
  หยุดบอท          : systemctl stop exness-ladder
EOF
