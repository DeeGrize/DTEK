#!/bin/sh
# Ставит Chrome без окна для fetch_page.js (Ubuntu 20.04+, нужен Node 18+).
# Запуск на сервере: ~/dtek-bot/browser/install.sh
set -e
cd "$(dirname "$0")"
sudo apt-get install -y --no-install-recommends \
  libatk1.0-0 libatk-bridge2.0-0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 \
  libgbm1 libxkbcommon0 libatspi2.0-0 libnss3 libasound2
npm install --no-fund --no-audit
npx --yes @puppeteer/browsers install chrome-headless-shell@stable --path "$PWD/chrome"
