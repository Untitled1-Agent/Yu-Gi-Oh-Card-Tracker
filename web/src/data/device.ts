import { useSyncExternalStore } from "react";

import type { components } from "../api/schema";
import { fileNow, renameListed } from "./renames";
import { choosing, type Chosen, openFile, replacedBy } from "./whichOpen";

export type Moves = components["schemas"]["CollectionMoves"];

/**
 * Which collection is open on this device. Only somebody on it changes that; a rename, a merge and a deletion are
 * followed, also if they happened while it was closed. The choice kept by the server is only where a new device starts.
 */
export interface Device extends Chosen {
  /** Up to where the moves of collections are followed, see `CollectionMoves`. */
  list?: string;
  seen?: number;
  /** It was away for too long to know what became of its collection. Somebody has to say which one it is. */
  asks?: boolean;
  /** The first of several is shown, because nobody ever chose one. Nothing is saved there without asking. */
  isFirst?: boolean;
  /** Opened here since the collection for scans was chosen, so the scan page offers it. */
  offered?: string | null;
}

const KEY = "openyugi-collection";
function kept(): string | null {
  try {
    return localStorage.getItem(KEY);
  } catch {
    return null; // the browser keeps nothing
  }
}
function read(): Device | undefined {
  try {
    const device: unknown = JSON.parse(kept() ?? "null");
    return device && typeof device === "object" && !Array.isArray(device) ? (device as Device) : undefined;
  } catch {
    const name = kept();
    return name ? { collection: name } : undefined; // from before there was more to keep
  }
}
function write(device: Device): void {
  try {
    localStorage.setItem(KEY, JSON.stringify(device));
  } catch {}
}

/** Of this tab. Another tab of the same browser goes on with its own until it is loaded again. */
let mine = read();
let latest: Pick<Device, "list" | "seen"> = {};
const listeners = new Set<() => void>();
const listen = (listener: () => void) => {
  listeners.add(listener);
  return () => void listeners.delete(listener);
};
const tell = () => listeners.forEach((listener) => listener());
function set(next: Device): void {
  mine = next;
  write(next);
  tell();
}

export const deviceNow = (): Device | undefined => mine;
export const useDevice = (): Device | undefined => useSyncExternalStore(listen, deviceNow);

/** The names that a device keeps, after what happened since it asked last. */
export function follow(device: Device, { list, last, moves }: Moves): Device {
  if (device.list === undefined || device.seen === undefined) return { ...device, list, seen: last };
  if (device.list === list && device.seen === last) return device;
  const since = moves.filter(({ number }) => number > device.seen!);
  const isKnown = (device.list === list || (device.list === "" && device.seen === 0)) && since.length === last - device.seen;
  const seen = { list, seen: last };
  if (!isKnown) return { ...device, ...seen, ...(device.collection && { asks: true }) };
  return since.reduce<Device>((now, { kind, file, to }) => {
    const former = now.former_collections ?? [];
    const others = former.filter((name) => name !== file);
    if (kind === "renamed") return renamed(now, file, to!);
    if (kind === "back") return !now.collection && now.replaced_collection === file ? { ...now, collection: to!, replaced_collection: null } : now;
    if (now.collection !== file) return { ...now, former_collections: others };
    if (kind === "merged") return { ...now, collection: to!, former_collections: others, replaced_collection: null };
    return { ...now, collection: null, former_collections: others, replaced_collection: file };
  }, { ...device, ...seen });
}
function renamed(device: Device, from: string, to: string): Device {
  const now = (name: string | null | undefined) => (name === from ? to : name);
  return {
    ...device, collection: now(device.collection) ?? null, former_collections: (device.former_collections ?? []).map((name) => now(name)!),
    replaced_collection: now(device.replaced_collection) ?? null, ...(device.offered && { offered: now(device.offered)! }),
  };
}

/** With every list of collections. The pages are told after they have the list. Returns what was deleted meanwhile. */
export function followMoves(moves: Moves): string[] {
  const { list, last, moves: all } = moves;
  latest = { list, seen: last };
  const before = mine;
  const since = all.filter(({ number }) => before?.seen !== undefined && number > before.seen);
  for (const { kind, file, to } of since) if (kind === "renamed") renameListed(file, to!);
  const stored = read(); // of another tab, perhaps
  if (stored) write(follow(stored, moves));
  if (mine) mine = follow(mine, moves);
  if (mine !== before) setTimeout(tell);
  return since.filter(({ kind }) => kind === "deleted" || kind === "merged").map(({ file }) => file);
}

/** Somebody opens a collection on this device. `start`: the choice of the server, as long as there is none here. */
export function chooseHere(collection: string, files: readonly string[] | undefined, start: Chosen | undefined): void {
  const { asks: _, isFirst: __, ...device } = mine ?? { ...latest };
  set({ ...device, ...choosing(mine ?? start ?? {}, collection, files), offered: collection });
}

export function renamedHere(from: string, to: string): void {
  if (mine) set(renamed(mine, from, to));
}

/** It was deleted. `isBefore`: going back to the one before is what was asked for, so nothing has to ask. */
export function deletedHere(gone: string, isBefore: boolean): void {
  if (!mine) return;
  const former = (mine.former_collections ?? []).filter((name) => name !== gone);
  set(mine.collection === gone ? { ...mine, collection: null, former_collections: former, replaced_collection: isBefore ? null : gone } : { ...mine, former_collections: former });
}

/** What is on the page now is what this device has open, if it had none, or if that one is gone. `last`: what the page
 * showed before. One that was made a moment ago is not in the list yet, and is not gone. */
export function settle(files: readonly string[], start: Chosen | undefined, last: string | undefined): void {
  const from = mine ?? start;
  if (!from) return; // the server has not said where to start
  const file = openFile(from, files);
  if (mine && (mine.collection === file || !file || (mine.collection && mine.collection !== last))) return;
  const isChosen = files.length < 2 || [from.collection, ...(from.former_collections ?? [])].some((name) => name && fileNow(name) === file);
  set({
    ...(mine ?? latest), ...(!isChosen && { isFirst: true }), collection: file ?? null, former_collections: (from.former_collections ?? []).filter((name) => name !== file),
    replaced_collection: replacedBy(from, files) ?? null,
  });
}

export function answerOffer(): void {
  if (mine?.offered) set({ ...mine, offered: null });
}

/** Where new cards go if nobody chose it for them. If the open one was deleted, that one: then the server asks. */
export const forNewCards = (): string | undefined => mine?.replaced_collection ?? (mine?.isFirst ? undefined : mine?.collection) ?? undefined;
