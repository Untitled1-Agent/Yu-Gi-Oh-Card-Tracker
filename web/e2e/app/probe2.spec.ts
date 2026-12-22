import { expect } from "@playwright/test";
import { test } from "../quiet";
import { openSignedIn } from "./helpers";
test.setTimeout(400_000);
for (const pause of [0, 1500]) test(`place after back, pause ${pause}`, async ({ page }) => {
  await openSignedIn(page, "/cards");
  await page.locator(".wall:not(.wall--measure) .tile").first().waitFor();
  const lost: string[] = [], slow: string[] = [];
  const width = page.viewportSize()!.width;
  const state = () => page.evaluate(() => JSON.stringify((window as unknown as { probe: object }).probe).slice(-700));
  for (let i = 0; i < 10; i++) {
    const want = 1500 + 150 * i;
    await page.evaluate((y) => window.scrollTo(0, y), want);
    await page.waitForTimeout(500);
    const before = await page.evaluate(() => window.scrollY);
    let from = Date.now();
    const href = await page.evaluate(() => { const e = [...document.querySelectorAll<HTMLElement>(".tile-open")].find((one) => { const { top } = one.getBoundingClientRect(); return top > 100 && top < innerHeight - 200; })!; e.click(); return e.getAttribute("href"); });
    await expect(page).toHaveURL(/\/cards\/\d+/, { timeout: 15_000 });
    await expect(page.locator(".grown").first()).toBeAttached({ timeout: 15_000 });
    if (Date.now() - from > 3500) slow.push(`${i} there ${Date.now() - from} ${await state()}`);
    if (pause) await page.waitForTimeout(pause);
    from = Date.now();
    await page.goBack();
    await expect(page.getByRole("heading", { level: 1 })).toHaveText("Collection", { timeout: 15_000 });
    if (Date.now() - from > 3500) slow.push(`${i} back ${Date.now() - from} ${await state()}`);
    await page.waitForTimeout(1500);
    const after = await page.evaluate(() => window.scrollY);
    if (Math.abs(after - before) > 5) lost.push(`${i}: ${before}->${after} ${href}`);
  }
  console.log(`PLACE ${width} pause ${pause} slow ${slow.length} lost ${lost.length} of 10 ${lost.join("; ")} ${slow.join(" ## ")}`);
});
