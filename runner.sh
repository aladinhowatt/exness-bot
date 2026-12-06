#!/bin/bash
# งานอัตโนมัติบน VPS (cron ทุก 5 นาที)
#   1) ดึงโค้ดล่าสุดจาก GitHub
#   2) รันงานใน jobs/queue.txt ที่ยังไม่มีผล → บันทึกที่ results/<ID>.txt
#   3) อัปเดต results/status.txt (สถานะบอท) ทุกชั่วโมง
#   4) ส่งผลกลับขึ้น GitHub ให้ Claude อ่านได้เอง
# ความปลอดภัย: รันได้เฉพาะ "venv/bin/python exness_*.py ..." และ "bash check.sh" เท่านั้น
cd /root/bot || exit 1
exec 9>/tmp/exness_runner.lock
flock -n 9 || exit 0
git pull --rebase -q || { echo "$(date -u) git pull ไม่สำเร็จ"; exit 1; }
mkdir -p results
ok_re='^(venv/bin/python exness_[a-z_]+\.py( .*)?|bash check\.sh)$'
bad_re='[;&|`$<>\\]'
changed=0
if [ -f jobs/queue.txt ]; then
  while IFS='|' read -r id cmd; do
    [[ $id =~ ^[[:space:]]*# ]] && continue
    id=$(printf '%s' "$id" | tr -cd 'A-Za-z0-9_-')
    { [ -z "$id" ] || [ -z "$cmd" ]; } && continue
    [ -f "results/$id.txt" ] && continue
    if [[ ! $cmd =~ $ok_re ]] || [[ $cmd =~ $bad_re ]]; then
      echo "ปฏิเสธคำสั่ง (ไม่อยู่ในรายการที่อนุญาต): $cmd" > "results/$id.txt"
    else
      {
        echo "\$ $cmd"
        echo "เริ่ม: $(date -u '+%Y-%m-%d %H:%M UTC')"
        timeout 1200 bash -c "$cmd" 2>&1 < /dev/null
        rc=$?
        echo "จบ: $(date -u '+%Y-%m-%d %H:%M UTC') (exit $rc)"
      } > "results/$id.txt"
    fi
    changed=1
  done < jobs/queue.txt
fi
if [ ! -f results/status.txt ] || [ $(( $(date +%s) - $(stat -c %Y results/status.txt) )) -ge 3600 ]; then
  bash check.sh > results/status.txt 2>&1 < /dev/null
  changed=1
fi
if [ "$changed" = 1 ]; then
  git add results
  git commit -q -m "results $(date -u '+%Y-%m-%d %H:%M')" && { git pull --rebase -q; git push -q; }
fi
