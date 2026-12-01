#!/usr/bin/env node
/* 真实网页图片检索与来源页截图。仅作为下载失败时的兜底。 */
const { chromium } = require(
  "/root/.hermes/node/lib/node_modules/@askjo/camofox-browser/node_modules/playwright-core"
);

const EXE = "/root/.cache/ms-playwright/chromium_headless_shell-1223/chrome-headless-shell-linux64/chrome-headless-shell";
const UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36";

async function launch() {
  return chromium.launch({
    executablePath: EXE,
    headless: true,
    args: ["--no-sandbox", "--disable-dev-shm-usage", "--ignore-certificate-errors"],
  });
}

async function search(query, limit) {
  const browser = await launch();
  try {
    const page = await browser.newPage({
      viewport: { width: 1440, height: 1100 },
      userAgent: UA,
      locale: "zh-CN",
    });
    const url = "https://pic.sogou.com/pics?query=" + encodeURIComponent(query);
    await page.goto(url, { waitUntil: "domcontentloaded", timeout: 30000 });
    await page.waitForTimeout(3500);
    const items = await page.evaluate((limit) => {
      const seen = new Set();
      const out = [];
      for (const img of Array.from(document.images)) {
        const src = img.currentSrc || img.src || "";
        const w = img.naturalWidth || img.width || 0;
        const h = img.naturalHeight || img.height || 0;
        if (!src.startsWith("http") || w < 240 || h < 160 || seen.has(src)) continue;
        seen.add(src);
        const card = img.closest("a, [data-mdurl], [data-url]");
        const pageUrl = card?.href || card?.getAttribute?.("data-mdurl") ||
          card?.getAttribute?.("data-url") || url;
        out.push({
          thumb: src,
          full: src,
          link: pageUrl,
          title: (img.alt || card?.title || "").trim().slice(0, 180),
          width: w,
          height: h,
        });
        if (out.length >= limit) break;
      }
      return out;
    }, Math.max(1, Math.min(24, limit)));
    process.stdout.write(JSON.stringify({
      ok: items.length > 0,
      source: "搜狗图片",
      query,
      items,
      error: items.length ? null : "没有提取到图片",
    }));
  } finally {
    await browser.close();
  }
}

async function capture(pageUrl, outPath) {
  const browser = await launch();
  try {
    const page = await browser.newPage({
      viewport: { width: 1440, height: 1100 },
      userAgent: UA,
      locale: "zh-CN",
    });
    await page.goto(pageUrl, { waitUntil: "domcontentloaded", timeout: 35000 });
    await page.waitForTimeout(2500);
    await page.evaluate(async () => {
      for (let y = 0; y < Math.min(document.body.scrollHeight, 5000); y += 700) {
        window.scrollTo(0, y);
        await new Promise((resolve) => setTimeout(resolve, 180));
      }
      window.scrollTo(0, 0);
    });
    await page.waitForTimeout(1200);
    const blocked = await page.evaluate(() => {
      const text = ((document.title || "") + " " + (document.body?.innerText || ""))
        .toLowerCase().slice(0, 12000);
      return [
        "just a moment", "checking your browser", "正在验证", "安全验证",
        "verify you are human", "captcha", "access denied", "cloudflare",
      ].some((marker) => text.includes(marker));
    });
    if (blocked) throw new Error("来源页触发安全验证或加载页");
    const index = await page.evaluate(() => {
      const ranked = Array.from(document.images)
        .map((img, idx) => {
          const w = img.naturalWidth || img.width || 0;
          const h = img.naturalHeight || img.height || 0;
          const r = img.getBoundingClientRect();
          return { img, idx, score: w * h, visible: r.width > 180 && r.height > 120 };
        })
        .filter((x) => x.score >= 160000 && x.visible)
        .sort((a, b) => b.score - a.score);
      if (!ranked.length) {
        for (const el of Array.from(document.querySelectorAll("a, div, figure, section"))) {
          const style = getComputedStyle(el);
          if (!style.backgroundImage || style.backgroundImage === "none") continue;
          const r = el.getBoundingClientRect();
          if (r.width < 240 || r.height < 160) continue;
          ranked.push({ img: el, idx: -1, score: r.width * r.height, visible: true });
        }
        ranked.sort((a, b) => b.score - a.score);
      }
      if (!ranked.length) return -1;
      const chosen = ranked[0].img;
      chosen.setAttribute("data-content-console-capture", "1");
      return ranked[0].idx;
    });
    if (index < 0) throw new Error("来源页没有可截图的内容大图");
    else {
      const target = page.locator('img[data-content-console-capture="1"]').first();
      await target.scrollIntoViewIfNeeded();
      await page.waitForTimeout(1200);
      await target.screenshot({ path: outPath, type: "png" });
      process.stdout.write(JSON.stringify({
        ok: true,
        url: page.url(),
        file: outPath,
        full_page: false,
      }));
    }
  } finally {
    await browser.close();
  }
}

async function pageImages(pageUrl, limit) {
  const browser = await launch();
  try {
    const page = await browser.newPage({
      viewport: { width: 1440, height: 1100 },
      userAgent: UA,
      locale: "zh-CN",
    });
    await page.goto(pageUrl, { waitUntil: "domcontentloaded", timeout: 35000 });
    await page.waitForTimeout(4000);
    await page.evaluate(async () => {
      for (let y = 0; y < Math.min(document.body.scrollHeight, 6000); y += 650) {
        window.scrollTo(0, y);
        await new Promise((resolve) => setTimeout(resolve, 160));
      }
      window.scrollTo(0, 0);
    });
    await page.waitForTimeout(1200);
    const result = await page.evaluate((limit) => {
      const seen = new Set();
      const items = [];
      for (const img of Array.from(document.images)) {
        const src = img.currentSrc || img.src || img.getAttribute("data-src") || "";
        const w = img.naturalWidth || img.width || 0;
        const h = img.naturalHeight || img.height || 0;
        if (!src.startsWith("http") || w < 240 || h < 160 || seen.has(src)) continue;
        seen.add(src);
        const card = img.closest("a, figure, [data-id], .item, li, div");
        items.push({
          thumb: src,
          full: src,
          link: card?.href || pageUrl,
          title: (img.alt || card?.title || "").trim().slice(0, 180),
          card_text: (card?.innerText || "").replace(/\s+/g, " ").trim().slice(0, 300),
          card_class: String(card?.className || "").slice(0, 160),
          width: w,
          height: h,
        });
        if (items.length >= limit) break;
      }
      return {
        ok: items.length > 0,
        source: "网页图库",
        url: document.location.href,
        title: document.title,
        text: (document.body?.innerText || "").slice(0, 5000),
        items,
        error: items.length ? null : "没有提取到图片",
      };
    }, Math.max(1, Math.min(40, limit)));
    process.stdout.write(JSON.stringify(result));
  } finally {
    await browser.close();
  }
}

(async () => {
  const [mode, a, b] = process.argv.slice(2);
  try {
    if (mode === "search") await search(a || "", Number(b || 12));
    else if (mode === "capture") await capture(a || "", b || "/tmp/capture.png");
    else if (mode === "page") await pageImages(a || "", Number(b || 20));
    else throw new Error("mode must be search or capture");
  } catch (error) {
    process.stdout.write(JSON.stringify({ ok: false, error: String(error.message || error) }));
    process.exitCode = 1;
  }
})();
