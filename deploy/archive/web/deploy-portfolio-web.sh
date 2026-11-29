#!/bin/bash
# GitHub Actions'tan SSH ile çağrılır (authorized_keys'te command= ile zorunlu komut).
# stdin: sitenin kaynak kodu (tar.gz). Derler, yeni konteyneri dener; sağlıklıysa eskisinin yerine koyar.
set -euo pipefail
exec 9>/tmp/deploy-portfolio-web.lock
flock -w 600 9 || { echo "another deploy is running"; exit 1; }

BASE=${PM_WEB_DEPLOY_DIR:-$HOME/portfolio-web-deploy}
SRC=$(mktemp -d /tmp/portfolio-web-src.XXXXXX)
trap 'rm -rf "$SRC"' EXIT
head -c 50000000 | tar xzf - -C "$SRC"
cp "$BASE/Dockerfile" "$SRC/Dockerfile"
printf "node_modules\n.output\n.git\n.github\n" > "$SRC/.dockerignore"

echo "== build"
docker build -q -t portfolio-web:new "$SRC"

echo "== smoke test"
docker rm -f portfolio-web-test >/dev/null 2>&1 || true
docker run -d --name portfolio-web-test -p 127.0.0.1:3011:3000 --memory 512m portfolio-web:new >/dev/null
ok=0
for i in $(seq 1 30); do
  if curl -sf -o /dev/null http://127.0.0.1:3011/ && curl -sf -o /dev/null http://127.0.0.1:3011/model-analizi; then ok=1; break; fi
  sleep 1
done
docker rm -f portfolio-web-test >/dev/null
if [ "$ok" != 1 ]; then echo "smoke test failed; live site unchanged"; docker rmi portfolio-web:new >/dev/null || true; exit 1; fi

echo "== switch"
docker tag portfolio-web:local portfolio-web:previous 2>/dev/null || true
docker tag portfolio-web:new portfolio-web:local
docker rmi portfolio-web:new >/dev/null
docker rm -f portfolio-web >/dev/null 2>&1 || true
docker run -d --name portfolio-web --restart unless-stopped -p 127.0.0.1:3010:3000 --memory 512m portfolio-web:local >/dev/null
for i in $(seq 1 30); do curl -sf -o /dev/null http://127.0.0.1:3010/ && break; sleep 1; done
if ! curl -sf -o /dev/null http://127.0.0.1:3010/; then
  echo "new container unhealthy; rolling back"
  docker rm -f portfolio-web >/dev/null
  docker tag portfolio-web:previous portfolio-web:local
  docker run -d --name portfolio-web --restart unless-stopped -p 127.0.0.1:3010:3000 --memory 512m portfolio-web:local >/dev/null
  exit 1
fi
docker image prune -f >/dev/null
echo "== deployed $(date -u +%FT%TZ)"
