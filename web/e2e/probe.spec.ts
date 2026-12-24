import { signIn } from "./app/helpers";
import { test } from "./quiet";

/** What a page costs to draw: the time of a frame in which every tile changes a little, with single rules taken out. */
const WITHOUT: Record<string, string> = {
  "as it is": "",
  "no filter on missing": ".tile--missing .art { filter: none !important; }",
  "no shadow": ".art { box-shadow: none !important; }",
  "no blur, no drop shadow": ".sets-blur { display: none !important; } .sets-cover > img { filter: none !important; }",
  "square corners": ".art { border-radius: 0 !important; overflow: visible !important; }",
  "no pictures": ".art img { visibility: hidden !important; }",
  "no tiles": ".wall, .virtual { display: none !important; }",
  "only grayscale": ".tile--missing .art { filter: grayscale(1) !important; }",
  "only opacity": ".tile--missing .art { filter: none !important; opacity: .5; }",
  "blend": ".tile--missing .art { filter: none !important; opacity: .5; } .tile--missing .art::after { content: ''; position: absolute; inset: 0; background: #808080; mix-blend-mode: saturation; }",
  "filter on the picture": ".tile--missing .art { filter: none !important; } .tile--missing .art img { filter: grayscale(1) brightness(.5); }",
};

for (const address of ["/", "/storage", "/sets/DS24", "/sets/DS13", "/cards?owned=all", "/cards?owned=owned", "/add", "/dev/components?part=library"]) {
  test(`frames of ${address}`, async ({ page }) => {
    test.setTimeout(900_000);
    await signIn(page);
    const from = Date.now();
    await page.goto(address);
    await page.waitForTimeout(4000);
    const what = await page.evaluate(() => ({ tiles: document.querySelectorAll(".art").length, missing: document.querySelectorAll(".tile--missing").length }));
    console.log(`PROBE ${test.info().project.name} ${address} ${JSON.stringify(what)} there after ${Date.now() - from} ms`);
    for (const [name, css] of Object.entries(WITHOUT)) {
      const times = await page.evaluate(async (text) => {
        const sheet = new CSSStyleSheet();
        sheet.replaceSync(text);
        document.adoptedStyleSheets = [sheet];
        const frame = () => new Promise((go) => requestAnimationFrame(go));
        for (let i = 0; i < 3; i++) await frame();
        const all: number[] = [];
        for (let i = 0; i < 8; i++) {
          const start = performance.now();
          for (const one of document.querySelectorAll<HTMLElement>(".art")) one.style.outline = `1px solid rgb(${i}, 0, 0)`;
          await frame();
          await frame();
          all.push(Math.round((performance.now() - start) / 2));
        }
        return all.sort((a, b) => a - b);
      }, css);
      console.log(`PROBE ${test.info().project.name} ${address} | ${name} | median ${times[4]} ms, longest ${times[7]} ms`);
    }
  });
}
