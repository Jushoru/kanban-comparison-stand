#!/usr/bin/env bash
# Запуск серии (A/A или основной эксперимент) с полным логированием и
# защитой от сна. Использование (из корня репозитория, в терминале с группой docker):
#   bash runner/run_series.sh aa
#   bash runner/run_series.sh experiment
#
# Пишет в results/logs/<режим>_<время>/:
#   console.log      — весь вывод раннера и анализа (то же, что на экране)
#   docker_stats.csv — CPU/память всех контейнеров каждые 5 с (k6 и бэкенд)
#   network.log      — каждые 30 с: маршрут по умолчанию и состояние VPN-интерфейса
#   meta.txt         — время начала/конца, git-коммит, версии, uname
set -uo pipefail

MODE="${1:-}"
case "$MODE" in aa|experiment) ;; *) echo "usage: $0 aa|experiment" >&2; exit 2;; esac
cd "$(dirname "$0")/.."

# Не давать системе уснуть/простаивать на время серии (перезапуск под systemd-inhibit).
if [ -z "${STAND_INHIBITED:-}" ] && command -v systemd-inhibit >/dev/null 2>&1; then
  exec env STAND_INHIBITED=1 systemd-inhibit --what=sleep:idle --who="stand" \
    --why="stand series $MODE" bash "$0" "$@"
fi

[ -x .venv/bin/python ] || { echo ".venv не найден: python3 -m venv .venv && .venv/bin/pip install -r runner/requirements.txt" >&2; exit 1; }
[ -f .env ] || { echo ".env не найден" >&2; exit 1; }
docker info >/dev/null 2>&1 || { echo "docker недоступен (нужна группа docker: newgrp docker)" >&2; exit 1; }

TS="$(date +%Y%m%d_%H%M%S)"
LOG="results/logs/${MODE}_${TS}"
mkdir -p "$LOG"
VPN_IF="${VPN_IF:-happ-xray}"   # имя интерфейса VPN (ip -br link)

{
  echo "mode=$MODE"
  echo "started_local=$(date -Is)"
  echo "git_commit=$(git rev-parse HEAD)"
  echo "git_dirty=$([ -n "$(git status --porcelain)" ] && echo yes || echo no)"
  echo "uname=$(uname -a)"
  echo "docker=$(docker version --format '{{.Server.Version}}' 2>/dev/null)"
  echo "vpn_interface=$VPN_IF"
} > "$LOG/meta.txt"

echo "timestamp,container,cpu_percent,mem_usage" > "$LOG/docker_stats.csv"
(
  while true; do
    now="$(date -Is)"
    docker stats --no-stream --format '{{.Name}},{{.CPUPerc}},{{.MemUsage}}' 2>/dev/null \
      | sed "s/^/${now},/" >> "$LOG/docker_stats.csv"
    sleep 5
  done
) &
STATS_PID=$!
(
  while true; do
    vpn="down"; ip -br link show "$VPN_IF" >/dev/null 2>&1 && vpn="present"
    echo "$(date -Is) vpn_iface=$vpn default_route=$(ip route show default | head -1)" >> "$LOG/network.log"
    sleep 30
  done
) &
NET_PID=$!
trap 'kill $STATS_PID $NET_PID 2>/dev/null' EXIT

if [ "$MODE" = "aa" ]; then ANALYZE="analysis/analyze.py --aa"; else ANALYZE="analysis/analyze.py"; fi

{
  PYTHONUNBUFFERED=1 .venv/bin/python runner/run_experiment.py --mode "$MODE"
  RC=$?
  echo "--- runner exit code: $RC ---"
  if [ $RC -eq 0 ]; then
    echo "--- analysis ---"
    PYTHONUNBUFFERED=1 .venv/bin/python $ANALYZE
  fi
  echo "finished_local=$(date -Is)" >> "$LOG/meta.txt"
  echo "runner_exit_code=$RC" >> "$LOG/meta.txt"
} 2>&1 | tee "$LOG/console.log"
echo "Логи: $LOG"
