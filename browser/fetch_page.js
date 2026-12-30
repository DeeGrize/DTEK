#!/usr/bin/env node
// Открывает страницу ДТЭК в Chrome без окна: иногда защита сайта (Imperva) пускает только
// браузеры, выполняющие её JavaScript-проверку. Печатает JSON {html, home}.
// home: ответ сайта на запрос «дома по улице» (как при вводе адреса), если переданы город и улица.
// Использование: node fetch_page.js [город] [улица]
const fs = require("fs");
const path = require("path");
const puppeteer = require("puppeteer-core");

const URL = "https://www.dtek-oem.com.ua/ua/shutdowns";
const TIMEOUT = 60000;

function chromePath() {
  if (process.env.CHROME_PATH) return process.env.CHROME_PATH;
  const base = path.join(__dirname, "chrome", "chrome-headless-shell");
  const versions = fs.existsSync(base) ? fs.readdirSync(base).filter((v) => v.startsWith("linux")).sort() : [];
  if (!versions.length) throw new Error("Chrome не установлен: запустите browser/install.sh");
  return path.join(base, versions[versions.length - 1], "chrome-headless-shell-linux64", "chrome-headless-shell");
}

async function main() {
  const [city, street] = process.argv.slice(2);
  const browser = await puppeteer.launch({
    executablePath: chromePath(),
    headless: "shell",
    args: ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
           "--disable-extensions", "--mute-audio"],
  });
  const timer = setTimeout(() => { console.error("таймаут браузера"); process.exit(2); }, TIMEOUT * 2);
  try {
    const page = await browser.newPage();
    await page.setRequestInterception(true);
    page.on("request", (r) => (["image", "media"].includes(r.resourceType()) ? r.abort() : r.continue()));
    // Проверка защиты сама перезагружает страницу, и goto может оборваться посреди
    // перехода: это нормально, дальше просто ждём, пока появятся данные графика.
    await page.goto(URL, { waitUntil: "domcontentloaded", timeout: TIMEOUT }).catch(() => {});
    const deadline = Date.now() + TIMEOUT;
    let html = "";
    while (Date.now() < deadline) {
      html = await page.content().catch(() => "");
      if (html.includes("DisconSchedule.fact")) break;
      await new Promise((r) => setTimeout(r, 1000));
    }
    if (!html.includes("DisconSchedule.fact")) throw new Error("защита сайта не пропустила браузер");
    let home = null;
    if (city) {
      home = await page.evaluate(async (city, street) => {
        const token = document.querySelector('meta[name="csrf-token"]')?.content || "";
        const m = document.documentElement.outerHTML.match(/"update":"([^"]*)"/);
        const body = new URLSearchParams({
          method: "getHomeNum",
          "data[0][name]": "city", "data[0][value]": city,
          "data[1][name]": "street", "data[1][value]": street || "",
          "data[2][name]": "updateFact", "data[2][value]": m ? m[1] : "",
        });
        try {
          const r = await fetch("/ua/ajax", {
            method: "POST", body, credentials: "same-origin",
            headers: { "X-CSRF-Token": token, "X-Requested-With": "XMLHttpRequest",
                       "Accept": "application/json, text/javascript, */*; q=0.01" },
          });
          const text = await r.text();
          try { return JSON.parse(text); } catch { return { error: `HTTP ${r.status}: ${text.slice(0, 200)}` }; }
        } catch (e) {
          return { error: String(e) };
        }
      }, city, street);
    }
    process.stdout.write(JSON.stringify({ html, home }));
  } finally {
    clearTimeout(timer);
    await browser.close();
  }
}

main().catch((e) => { console.error(e.message || String(e)); process.exit(1); });
