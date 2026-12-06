#!/bin/bash
# ติดตั้งงานอัตโนมัติ: VPS เช็กงานจาก GitHub ทุก 5 นาที แล้วส่งผลกลับ (ทำครั้งเดียว)
cd /root/bot || exit 1
chmod +x runner.sh pull.sh check.sh 2>/dev/null
line="*/5 * * * * /root/bot/runner.sh >> /root/bot/runner.log 2>&1"
( crontab -l 2>/dev/null | grep -v '/root/bot/runner.sh'; echo "$line" ) | crontab -
echo "ติดตั้งแล้ว:"
crontab -l | grep runner.sh
echo "กำลังรันรอบแรก (งานที่ค้างอยู่อาจใช้เวลาหลายนาที)..."
bash runner.sh && echo "เสร็จ — ผลถูกส่งขึ้น GitHub แล้ว"
