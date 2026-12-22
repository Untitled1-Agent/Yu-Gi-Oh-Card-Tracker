import { expect, type Page } from "@playwright/test";

import { test } from "../quiet";
import { openSignedIn, ownCollection, type TestCopy } from "./helpers";

// Card 1024 is "Azure Wizard 24": DS18-EN024 Common, DS23-EN024 Rare, DS12-EN024 Super Rare.
const WIZARD: TestCopy = { card_id: 1024, set_code: "DS18-EN024", rarity: "Common", language: "EN", condition: "Near Mint", first_edition: false };
const KNIGHT: TestCopy = { card_id: 1012, set_code: "DS22-EN012", rarity: "Common", language: "DE", condition: "Good", first_edition: true };
const wall = (page: Page) => page.locator(".wall:not(.wall--measure) .tile");

test.setTimeout(150_000);

/** Fails only at the end, so that the page has time to come back by itself. */
async function timed(page: Page, what: string, wait: () => Promise<unknown>): Promise<void> {
  const from = Date.now();
  let came = true;
  await wait().catch(() => { came = false; });
  const took = Date.now() - from;
  const probe = await page.evaluate(() => { const { probe } = window as unknown as { probe: { from: number } }; return JSON.stringify({ now: Date.now() - probe.from, ...probe }); }).catch(String);
  console.log(`PROBE ${what} ${took} ms ${came ? "" : "NEVER "}${took > 2000 ? probe : ""}`);
  expect.soft(took, `${what}: stood still`).toBeLessThan(5_000);
  expect(came).toBe(true);
}

test.describe("Probe", () => {
  test("search, filter, sort and view survive a reload and going back", async ({ page }) => {
    await ownCollection(page, "Address", [WIZARD, KNIGHT]);
    await openSignedIn(page, "/cards");
    await page.getByRole("button", { name: "Language", exact: true }).click();
    await page.getByRole("dialog").getByText("German", { exact: true }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Show" }).click();
    await expect(wall(page)).toHaveCount(1);
    await page.getByRole("button", { name: /^Sort/ }).click();
    await page.getByRole("menuitemcheckbox", { name: "Name" }).click();
    await expect(page.getByRole("menu")).toHaveCount(0);
    await page.getByRole("radio", { name: "1 card", exact: true }).click({ force: true });
    await page.getByRole("searchbox", { name: "Search", exact: true }).fill("azure");
    await expect(page).toHaveURL(/q=azure/);
    expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBe(0); // nothing sticks out
    await page.reload();
    await expect(wall(page)).toHaveCount(1);
    await expect(page).toHaveURL(/languages=DE.*sort=name.*view=cards/);
    await wall(page).getByRole("link").click();
    await timed(page, "30 there", () => expect(page.getByRole("heading", { level: 1 })).toHaveText("Azure Knight 12", { timeout: 40_000 }));
    await page.goBack();
    await timed(page, "30 back", () => expect(page.getByRole("searchbox", { name: "Search", exact: true })).toHaveValue("azure", { timeout: 40_000 }));
    await page.getByRole("button", { name: "Clear language" }).click();
    await expect(wall(page)).toHaveCount(2);
  });
  test("going back finds the same place", async ({ page }) => {
    await openSignedIn(page, "/cards");
    await wall(page).first().waitFor();
    await page.evaluate(() => window.scrollTo(0, 3000));
    await expect.poll(() => page.evaluate(() => window.scrollY)).toBeGreaterThan(2500);
    await page.waitForTimeout(300); // the wall draws what came into view
    const link = page.locator(`.tile-open[href="${await page.locator(".tile-open").nth(9).getAttribute("href")}"]`).first();
    const name = await link.locator(".name").textContent();
    const before = await page.evaluate(() => window.scrollY);
    await link.evaluate((element: HTMLElement) => element.click());
    await timed(page, "75 there", () => expect(page.getByRole("heading", { level: 1 })).toHaveText(name!, { timeout: 40_000 }));
    await page.goBack();
    await timed(page, "75 back", () => expect(page.locator(".name", { hasText: name! }).first()).toBeAttached({ timeout: 40_000 }));
    expect(Math.abs((await page.evaluate(() => window.scrollY)) - before)).toBeLessThan(5);
  });});
