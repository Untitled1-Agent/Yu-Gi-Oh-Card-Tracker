import { signIn } from "./app/helpers";
import { test } from "./quiet";

/** Only a measurement: a page is loaded anew while it still draws, again and again. How often does WebKit break off, how often does it draw no more? */
for (const kind of ["frames asked for", "nothing asked for"]) {
  test(`loads of Home, ${kind}`, async ({ page }) => {
    test.setTimeout(400_000);
    let isGone = false;
    page.on("crash", () => (isGone = true));
    await signIn(page);
    if (kind === "frames asked for") await page.addInitScript(() => {
      const look = () => {
        requestAnimationFrame(look);
        for (const one of document.querySelectorAll("#content :is(button, input)")) one.getBoundingClientRect();
      };
      requestAnimationFrame(look);
    });
    const start = Date.now();
    let loads = 0;
    let stood = 0;
    while (!isGone && loads < 60 && Date.now() - start < 240_000) {
      try {
        await page.goto("/", { timeout: 20_000 });
        loads += 1;
        await page.waitForTimeout(300 + ((loads * 137) % 900));
        const drawn = page.evaluate(() => new Promise((go) => requestAnimationFrame(() => go("drawn")))).catch(() => "gone");
        if ((await Promise.race([drawn, new Promise((go) => setTimeout(() => go("stands"), 8000))])) === "stands") {
          stood += 1;
          console.log(`STANDS after ${loads} loads`);
          break;
        }
      } catch (error) {
        console.log(`ERROR ${String(error).split("\n")[0]}`);
        break;
      }
    }
    console.log(`PROBE ${kind} | loads ${loads} | crashed ${isGone ? 1 : 0} | stands ${stood} | ${Math.round((Date.now() - start) / 1000)} s`);
  });
}
