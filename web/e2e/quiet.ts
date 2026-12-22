import { type Browser, type BrowserContext, test as base } from "@playwright/test";

/** Runs in every page before its own code. Sound goes everywhere but to the speaker; the AudioContext runs as usual. */
function keepFromSpeaker(): void {
  const connect = AudioNode.prototype.connect as (this: AudioNode, ...to: unknown[]) => unknown;
  AudioNode.prototype.connect = function (this: AudioNode, ...to: unknown[]) {
    return to[0] instanceof AudioDestinationNode ? to[0] : connect.apply(this, to);
  } as typeof AudioNode.prototype.connect;
}

declare const process: { env: Record<string, string | undefined> };

/** Writes down how long the page stood still, and what each view transition did. */
function watch(off: boolean): void {
  const w = window as unknown as { probe: { from: number; gaps: string[]; frames: string[]; moves: string[] } };
  const probe = (w.probe = { from: Date.now(), gaps: [] as string[], frames: [] as string[], moves: [] as string[] });
  const at = () => Date.now() - probe.from;
  let last = at();
  setInterval(() => { const now = at(); if (now - last > 700) probe.gaps.push(`${last}-${now}`); last = now; }, 50);
  let drawn = at();
  const draw = () => { const now = at(); if (now - drawn > 700) probe.frames.push(`${drawn}-${now}`); drawn = now; requestAnimationFrame(draw); };
  requestAnimationFrame(draw);
  if (off) { Object.defineProperty(Document.prototype, "startViewTransition", { value: undefined, configurable: true }); return; }
  const old = Document.prototype.startViewTransition;
  if (!old) return;
  Document.prototype.startViewTransition = function (this: Document, ...input: never[]) {
    const move = old.apply(this, input);
    const n = probe.moves.length; const from = at(); probe.moves[n] = `start ${from}`;
    const note = (word: string) => () => { probe.moves[n] += ` ${word}+${at() - from}`; };
    void move.updateCallbackDone.then(note("changed"), note("change-failed"));
    void move.ready.then(note("ready"), note("not-ready"));
    void move.finished.then(note("finished"), note("not-finished"));
    return move;
  } as typeof old;
}

async function quiet(context: BrowserContext): Promise<BrowserContext> {
  await context.addInitScript(keepFromSpeaker);
  await context.addInitScript(watch, process.env.PROBE === "no-transition");
  return context;
}

/**
 * All tests take `test` from here: Playwright mutes Chromium, but not WebKit, and somebody may sit at the computer.
 * It is done to the browser, so that a second one opened with `browser.newContext()` is quiet too.
 */
export const test = base.extend<object, { browser: Browser }>({
  browser: [
    async ({ browser }, use) => {
      const open = browser.newContext.bind(browser);
      browser.newContext = async (options) => quiet(await open(options));
      await use(browser);
    },
    { scope: "worker" },
  ],
});
