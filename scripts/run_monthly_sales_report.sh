#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

mkdir -p /home/sebas/runtime/ballbox/state
exec 9>/home/sebas/runtime/ballbox/state/monthly-sales-report.lock
if ! flock -n 9; then
  echo "monthly sales report already running"
  exit 0
fi

if [[ -f ./.env ]]; then
  set -a
  source ./.env
  set +a
fi

# Reports the last fully completed calendar month, computed at run time so this
# stays correct every month without touching config/monthly_sales_report.json.
month="$(date -d 'last month' +%Y-%m)"

# Sends to the client (recipient_emails) with Ballbox in cc; --dry-run only renders.
# The Pi timer is off: the report runs in GitHub Actions (monthly-sales-report.yml).
exec python3 scripts/send_monthly_sales_report.py --month "$month" "$@"
