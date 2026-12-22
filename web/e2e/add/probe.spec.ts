import { type Page } from "@playwright/test";
import { test } from "../quiet";
import { openSignedIn } from "../app/helpers";
import { stored } from "../storage/helpers";

const GREY = ".tile--missing .art";
/** Ways to make a card grey, in turns, so that the load of the computer meets all of them. */
const WAYS: Record<string, string> = {
  now: "",
  none: `${GREY}{filter:none!important}`,
  image: `${GREY}{filter:none!important}${GREY} img{filter:grayscale(1) brightness(.5)}`,
  layer: `${GREY}{will-change:transform}`,
  opacity: `${GREY}{filter:none!important}${GREY} img{opacity:.45}`,
  blend: `${GREY}{filter:none!important;isolation:isolate}${GREY}::after{content:"";position:absolute;inset:0;background:#808080;mix-blend-mode:saturation}${GREY} img{opacity:.5}`,
};
const middle = (all: number[]) => Math.round(all.toSorted((a, b) => a - b)[Math.floor(all.length / 2)]!);

async function measure(page: Page, what: string) {
  const frames: Record<string, number[]> = {};
  const presses: Record<string, number[]> = {};
  for (let round = 0; round < 3; round++) for (const [name, css] of Object.entries(WAYS)) {
    await page.evaluate((text) => {
      let style = document.querySelector("#probe");
      if (!style) { style = document.createElement("style"); style.id = "probe"; document.head.append(style); }
      style.textContent = text;
    }, css);
    await page.waitForTimeout(300);
    // Everything is drawn again in each of these frames.
    (frames[name] ??= []).push(await page.evaluate(async () => {
      const start = performance.now();
      for (let at = 0; at < 6; at++) {
        document.body.style.outline = `${at + 1}px solid rgb(${at},0,0)`;
        (document.querySelector(".wall:not(.wall--measure)") as HTMLElement).parentElement!.style.opacity = at % 2 ? "1" : ".999";
        await new Promise((done) => requestAnimationFrame(done));
      }
      return (performance.now() - start) / 6;
    }));
    const start = Date.now();
    await page.locator("main").getByRole("button", { name: /^Sort: / }).click();
    await page.getByRole("menu").getByText("Name", { exact: true }).waitFor();
    (presses[name] ??= []).push(Date.now() - start);
    await page.keyboard.press("Escape");
    await page.getByRole("menu").waitFor({ state: "hidden" });
  }
  for (const name of Object.keys(WAYS)) console.log(`PROBE ${what} ${name}: frame ${middle(frames[name]!)} ms [${frames[name]!.map(Math.round).join(" ")}], menu ${middle(presses[name]!)} ms [${presses[name]!.join(" ")}]`);
}

test("probe of the drawing", async ({ page }) => {
  test.skip(page.viewportSize()!.width !== 1440, "one size is enough");
  test.setTimeout(600_000);
  await stored(page, "Probe", []);
  await openSignedIn(page, "/add");
  await page.locator(".wall:not(.wall--measure) .tile img").first().waitFor();
  await page.waitForTimeout(3000);
  await measure(page, "24 tiles");
  await page.locator("main").getByRole("searchbox").fill("azure");
  await page.waitForTimeout(4000);
  await measure(page, "75 tiles");
});
