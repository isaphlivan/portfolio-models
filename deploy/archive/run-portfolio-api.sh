#!/bin/bash
# portfolio-api konteynerini (yeniden) başlatır. Kullanım: run-portfolio-api.sh [imaj]  (vars. portfolio-models:local)
set -euo pipefail
IMAGE=${1:-portfolio-models:local}
docker rm -f portfolio-api >/dev/null 2>&1 || true
docker run -d --name portfolio-api --restart unless-stopped \
  -p 127.0.0.1:8770:8770 -v pm-archive:/data --memory 1500m -e PM_API_CORS='*' \
  --health-cmd 'python -c "import urllib.request; urllib.request.urlopen(\"http://127.0.0.1:8770/api/health\", timeout=4)"' \
  --health-interval 30s --health-timeout 10s --health-start-period 60s \
  "$IMAGE" api >/dev/null
for i in $(seq 1 60); do curl -sf -m 5 -o /dev/null http://127.0.0.1:8770/api/health && break; sleep 2; done
curl -s http://127.0.0.1:8770/api/health; echo
