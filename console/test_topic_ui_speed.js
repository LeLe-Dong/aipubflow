const puppeteer = require("/root/codex-agents/illustrator/node_modules/puppeteer");

const BASE = process.env.BASE || "http://127.0.0.1:8899";
const USER = process.env.APP_USER || "payathon-review";
const PASS = process.env.APP_PASS;

(async () => {
  if (!PASS) throw new Error("APP_PASS is required");
  const browser = await puppeteer.launch({
    headless: "new",
    executablePath: process.env.CHROME_BIN || "/snap/bin/chromium",
    args: ["--no-sandbox", "--disable-dev-shm-usage", "--lang=zh-CN"],
  });
  const page = await browser.newPage();
  await page.setViewport({width: 1440, height: 1000});
  const started = new Map();
  const requests = [];
  page.on("request", (request) => {
    if (request.url().endsWith("/api/topics/suggest")) started.set(request, Date.now());
  });
  page.on("response", (response) => {
    if (!response.url().endsWith("/api/topics/suggest")) return;
    requests.push({
      status: response.status(),
      ms: Date.now() - (started.get(response.request()) || Date.now()),
    });
  });
  try {
    await page.goto(BASE + "/login", {waitUntil: "domcontentloaded"});
    const inputs = await page.$$("input");
    await inputs[0].type(USER);
    await inputs[1].type(PASS);
    await page.click("#b");
    await page.waitForFunction(() => location.pathname === "/", {timeout: 60000});
    await page.evaluate(() => {
      localStorage.setItem("console.draft.v1", JSON.stringify({
        account: "a",
        vertical: "health",
        content: "",
        topic: "",
      }));
    });
    await page.reload({waitUntil: "domcontentloaded"});
    await page.waitForSelector("#newTask", {visible: true, timeout: 30000});

    const warmResponse = page.waitForResponse(
      (response) => response.url().endsWith("/api/topics/suggest-batch"),
      {timeout: 30000},
    );
    await page.click("#newTask");
    await page.waitForSelector("#aiTopic", {visible: true});
    const prefetchResponse = await warmResponse;
    const prefetchPayload = await prefetchResponse.json();
    const prefetched = requests.slice();
    const selectedVertical = await page.$eval("#fVertical", (element) => element.value);

    const clickedAt = Date.now();
    await page.click("#aiTopic");
    await page.waitForSelector("#aiPickList .aip-card", {visible: true, timeout: 15000});
    const choices = await page.$$eval("#aiPickList .aip-card", (nodes) =>
      nodes.map((node) => node.querySelector("b")?.textContent || ""));
    await page.click("#aiPickList .aip-card");
    await page.waitForFunction(() => document.querySelector("#fTopic").value.length > 0);
    const fillMs = Date.now() - clickedAt;
    const topic = await page.$eval("#fTopic", (element) => element.value);
    const refreshAt = Date.now();
    await page.click("#aiMore");
    await page.waitForFunction(
      (oldFirst) => {
        const first = document.querySelector("#aiPickList .aip-card b");
        return first && first.textContent !== oldFirst;
      },
      {timeout: 30000},
      choices[0],
    );
    const refreshMs = Date.now() - refreshAt;
    const refreshed = await page.$$eval("#aiPickList .aip-card b", (nodes) =>
      nodes.map((node) => node.textContent || ""));
    await new Promise((resolve) => setTimeout(resolve, 500));
    if (process.env.SCREENSHOT) {
      await page.screenshot({path: process.env.SCREENSHOT, type: "png"});
    }
    console.log(JSON.stringify({
      prefetched,
      prefetchStatus: prefetchResponse.status(),
      prefetchCount: (prefetchPayload.items || []).length,
      selectedVertical,
      fillMs,
      choices,
      topic,
      refreshMs,
      refreshed,
      requests,
    }));
  } finally {
    await browser.close();
  }
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
