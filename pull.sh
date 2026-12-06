#!/bin/bash
# อัปเดตโค้ดจาก GitHub — ไฟล์ config / สถานะบอท / ข้อมูลกราฟ ไม่ถูกแตะ (อยู่ใน .gitignore)
cd /root/bot || exit 1
before=$(git rev-parse HEAD)
if ! git pull --ff-only -q; then
  echo "อัปเดตไม่สำเร็จ — ส่งข้อความด้านบนให้ Claude ดู"
  exit 1
fi
after=$(git rev-parse HEAD)
if [ "$before" = "$after" ]; then
  echo "ไม่มีอะไรใหม่ (โค้ดล่าสุดอยู่แล้ว)"
  exit 0
fi
echo "อัปเดตแล้ว:"
git log --format="  %h %s (%cr)" "$before..$after"
changed=$(git diff --name-only "$before" "$after")
echo "$changed" | sed 's/^/  ไฟล์ที่เปลี่ยน: /'
if echo "$changed" | grep -qE "exness_trend_bot.py|exness_api_bot.py"; then
  echo "⚠ บอท BTC ตัวจริงมีโค้ดใหม่ — รีสตาร์ทเมื่อพร้อม: systemctl restart exness-bot"
fi
if echo "$changed" | grep -qE "exness_ladder_bot.py|exness_api_bot.py"; then
  echo "⚠ บอทบันได (DRY RUN) มีโค้ดใหม่ — รีสตาร์ท: systemctl restart exness-ladder exness-ladder-xau2 exness-ladder-btc"
fi
