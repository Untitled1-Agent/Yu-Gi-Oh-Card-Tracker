import { execSync } from "node:child_process";
import { type Browser, type BrowserContext, test as base } from "@playwright/test";

/** Runs in every page before its own code. Sound goes everywhere but to the speaker; the AudioContext runs as usual. */
function keepFromSpeaker(): void {
  const connect = AudioNode.prototype.connect as (this: AudioNode, ...to: unknown[]) => unknown;
  AudioNode.prototype.connect = function (this: AudioNode, ...to: unknown[]) {
    return to[0] instanceof AudioDestinationNode ? to[0] : connect.apply(this, to);
  } as typeof AudioNode.prototype.connect;
}

async function quiet(context: BrowserContext): Promise<BrowserContext> {
  await context.addInitScript(keepFromSpeaker);
  return context;
}

/**
 * All tests take `test` from here: Playwright mutes Chromium, but not WebKit, and somebody may sit at the computer.
 * It is done to the browser, so that a second one opened with `browser.newContext()` is quiet too.
 */
export const test = base.extend<object, { browser: Browser }>({
  page: async ({ page }, run) => {
    // Only for the measurement: when the page draws no frame any more, what do its threads wait for?
    let [isOver, dumped] = [false, 0];
    void (async () => {
      while (!isOver) {
        await new Promise((go) => setTimeout(go, 1500));
        if (isOver || page.isClosed()) return;
        const start = Date.now();
        const drawn = page.evaluate(() => new Promise((go) => requestAnimationFrame(() => go("drawn")))).catch(() => "gone");
        const what = await Promise.race([drawn, new Promise((go) => setTimeout(() => go("frozen"), 9000))]);
        if (what === "frozen" && !isOver) {
          const isAlive = await Promise.race([page.evaluate(() => 1).catch(() => 0), new Promise((go) => setTimeout(() => go(0), 2000))]);
          console.log(`FROZEN ${new Date().toISOString()} ${test.info().title.slice(0, 40)} ${page.url()} scripts ${isAlive ? "run" : "stand still"}`);
          if (dumped++ === 0) console.log(execSync("sudo bash /tmp/threads.sh 2>&1", { maxBuffer: 1e9, timeout: 60_000 }).toString());
          console.log(`FROZEN then ${String(await drawn)} after ${Date.now() - start} ms`);
        }
      }
    })();
    page.on("crash", () => console.log(`CRASHED ${new Date().toISOString()} ${page.url()}`));
    await run(page);
    isOver = true;
    // An answer still on its way would count as an error of no test. A page that its test closed has none.
    if (!page.isClosed()) await page.unrouteAll({ behavior: "ignoreErrors" });
  },
  browser: [
    async ({ browser }, use) => {
      const open = browser.newContext.bind(browser);
      browser.newContext = async (options) => quiet(await open(options));
      await use(browser);
    },
    { scope: "worker" },
  ],
});
