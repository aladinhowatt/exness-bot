#!/bin/bash
# ติดตั้งบอทเทรนด์ D1 บน Vultr (Ubuntu/Debian) ให้รันตลอด 24 ชม. และเริ่มใหม่เองเมื่อเครื่องรีบูต
# วิธีใช้ (อยู่ในโฟลเดอร์ที่มีไฟล์บอท):
#   bash setup_vultr.sh          → ติดตั้งแบบ DRY RUN (ไม่ส่งออเดอร์)
#   bash setup_vultr.sh live     → ติดตั้งแบบส่งออเดอร์จริง
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
MODE="${1:-dry}"

for f in exness_api_bot.py exness_trend_bot.py exness_config.env; do
  [ -f "$DIR/$f" ] || { echo "ไม่พบไฟล์ $f ใน $DIR"; exit 1; }
done

echo "==> ติดตั้ง Python venv"
apt-get update -y -qq && apt-get install -y -qq python3-venv
python3 -m venv "$DIR/venv"
"$DIR/venv/bin/pip" install -q --upgrade pip requests cryptography
sed -i 's/\r$//' "$DIR/exness_config.env"        # แก้ปัญหาไฟล์จาก Windows (CRLF)
chmod 600 "$DIR/exness_config.env"

echo "==> ทดสอบการเชื่อมต่อ Exness API"
if ! "$DIR/venv/bin/python" "$DIR/exness_api_bot.py" --check > /tmp/exness_check.log 2>&1; then
  tail -5 /tmp/exness_check.log
  echo "เชื่อมต่อไม่สำเร็จ — ตรวจว่าใส่ IP ของ VPS นี้ใน Allowed IPs ของ API key แล้ว: $(curl -s ifconfig.me)"
  exit 1
fi
echo "เชื่อมต่อสำเร็จ"

ARGS=""
[ "$MODE" = "live" ] && ARGS="--live --yes"

echo "==> สร้าง service: exness-bot ($MODE)"
cat > /etc/systemd/system/exness-bot.service <<EOF
[Unit]
Description=Exness BTC D1 trend bot
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$DIR
ExecStart=$DIR/venv/bin/python -u $DIR/exness_trend_bot.py $ARGS
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable exness-bot >/dev/null
systemctl restart exness-bot
sleep 3
systemctl --no-pager --lines=0 status exness-bot | head -3

cat <<EOF

เสร็จแล้ว — บอทรันอยู่เบื้องหลัง ($MODE)
  ดู log สด      : journalctl -u exness-bot -f
  หยุดบอท        : systemctl stop exness-bot
  เริ่มใหม่       : systemctl restart exness-bot
  เปลี่ยนเป็น live : bash $DIR/setup_vultr.sh live
EOF
