#!/bin/sh
# Ставит Chrome без окна для fetch_page.js (Ubuntu 20.04+, нужен Node 18+).
# Шрифты обязательны: без них Chrome падает при загрузке страницы ДТЭК.
# Запуск на сервере: ~/dtek-bot/browser/install.sh
set -e
cd "$(dirname "$0")"
sudo apt-get install -y --no-install-recommends \
  libatk1.0-0 libatk-bridge2.0-0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 \
  libgbm1 libxkbcommon0 libatspi2.0-0 libnss3 libasound2 fontconfig fonts-dejavu-core
npm install --no-fund --no-audit
# Версия Chrome, с которой тестировался установленный puppeteer-core: с более новым
# Chrome страница обрывается ошибкой «Navigating frame was detached».
VERSION=$(node -p 'require("puppeteer-core/lib/cjs/puppeteer/revisions.js").PUPPETEER_REVISIONS["chrome-headless-shell"]')
rm -rf "$PWD/chrome"
npx --yes @puppeteer/browsers install "chrome-headless-shell@$VERSION" --path "$PWD/chrome"
