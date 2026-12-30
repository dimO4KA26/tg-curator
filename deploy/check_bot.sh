#!/usr/bin/env bash
# Снимок состояния бота Personal AI OS на этой машине. Только чтение, без sudo.
# Снимай ДО и ПОСЛЕ любых действий с tg-curator и сравнивай: pid, health, память.
set -u
BOT=pai-os-backend.service
PID=$(systemctl show "$BOT" -p MainPID --value)
MEM=$(systemctl show "$BOT" -p MemoryCurrent --value)
[ "$MEM" = "[not set]" ] && MEM=0
LIMITS=$(systemctl show "$BOT" -p MemoryHigh -p MemoryMax | paste -sd' ')

echo "time:        $(date -u +%FT%TZ)"
echo "bot:         $(systemctl is-active "$BOT")  pid=$PID  с $(systemctl show "$BOT" -p ActiveEnterTimestamp --value)"
echo "bot память:  $((MEM / 1048576)) МиБ  ($LIMITS)"
echo "bot процесс: $(ps -o rss=,etime=,nlwp= -p "$PID" | awk '{printf "rss=" int($1/1024) "МиБ  uptime=" $2 "  потоков=" $3}')"
echo "health:      $(curl -s -m 5 -o /dev/null -w '%{http_code} за %{time_total}s' http://127.0.0.1:8000/api/health)"
echo "caddy:       $(systemctl is-active caddy.service)"
free -m | awk '/^Mem:/{printf "ram:         всего=%s занято=%s доступно=%s МиБ\n",$2,$3,$7} /^Swap:/{printf "swap:        всего=%s занято=%s МиБ\n",$2,$3}'
echo "load:        $(cut -d' ' -f1-3 /proc/loadavg)"
echo "свопинг:     $(vmstat 1 2 | tail -1 | awk '{print "si=" $7 " so=" $8 " КиБ/с (в покое около нуля)"}')"
