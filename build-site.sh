#!/usr/bin/env bash
# Сборка для Cloudflare Pages: публикуем только сайт и зашифрованные данные, без кода робота и diag/.
set -euo pipefail
rm -rf dist && mkdir dist
cp index.html dist/
cp *.enc.json dist/ 2>/dev/null || true
if [ -d protocols ]; then mkdir -p dist/protocols && cp protocols/*.enc.json dist/protocols/ 2>/dev/null || true; fi  # файлы протоколов (зашифрованы)
cp server-pub.json vault-access.json relay-status.json dist/ 2>/dev/null || true
cp -r vendor dist/vendor
mkdir -p dist && cat > dist/_headers <<'H'
/*
  X-Robots-Tag: noindex, nofollow
  Referrer-Policy: no-referrer
  X-Content-Type-Options: nosniff
/*.json
  Cache-Control: no-store
H
printf 'User-agent: *\nDisallow: /\n' > dist/robots.txt
echo "dist готов:"; ls dist
