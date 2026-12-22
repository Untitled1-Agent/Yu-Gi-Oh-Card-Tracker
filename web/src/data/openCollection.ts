import { type QueryClient, queryOptions, useQuery } from "@tanstack/react-query";
import { useEffect, useEffectEvent, useState, useSyncExternalStore } from "react";
import { useLocation } from "react-router";

import { api, take } from "../api/client";
import { deviceNow, followMoves, settle, useDevice } from "./device";
import { preferencesQuery, useRememberChoice } from "./preferences";
import { fileNow, renamesNow } from "./renames";
import { openFile, replacedBy } from "./whichOpen";

export const collectionsQuery = queryOptions({
  queryKey: ["collections", "list"],
  queryFn: async ({ signal }) => {
    const ask = () => take(api.GET("/api/v1/collections", { signal }));
    let { collections, moves } = await ask();
    const open = lastShown();
    const isLost = () => open !== undefined && !collections.includes(open) && !moves.moves.some(({ number, file }) => file === open && number > (deviceNow()?.seen ?? 0));
    if (isLost()) { // it is being renamed or deleted at this moment, and what became of it follows
      await new Promise((done) => setTimeout(done, 300));
      ({ collections, moves } = await ask());
    }
    for (const there of collections) deleted.delete(there);
    for (const gone of followMoves(moves)) deleted.add(gone);
    return collections;
  },
});

/** The file name without its ending, as every list shows it. */
export const collectionName = (file: string): string => file.replace(/\.(json|ya?ml)$/i, "");

/** Made by "Try it with sample cards", and not renamed: `Sample Collection.json`, `Sample Collection (2).json`. */
export const isSample = (file: string): boolean => /^Sample Collection( \(\d+\))?\.json$/.test(file);

/** What counts as owned: the open collection, all of them together, or nothing. */
export type OwnedFrom = "open" | "all" | "none";

export interface OpenCollection {
  /** undefined: not known yet. null: there is no collection. */
  file: string | null | undefined;
  /** All of them; undefined until they are loaded. */
  files: string[] | undefined;
  error: Error | null;
  /** It was open and is gone, and nobody has chosen another one since. What nobody named a collection for has to ask. */
  replaced: string | undefined;
  /** Also if nobody ever chose one of several. */
  asks: boolean;
  /** For pages that count what is owned; the others work with `file`. */
  from: OwnedFrom;
  choose: (file: string) => void;
  /** Only for the page that is open, such as the one of a card: nothing is chosen for the others, or remembered. */
  openHere: (file: string) => void;
  countFrom: (from: OwnedFrom) => void;
}

/** The one that a page is about, without anybody having chosen it. */
let here: { page: string; file: string } | undefined;
const listeners = new Set<() => void>();
const setHere = (next: typeof here): void => {
  here = next;
  listeners.forEach((listener) => listener());
};
const listen = (listener: () => void) => {
  listeners.add(listener);
  return () => void listeners.delete(listener);
};

/** Before the page has shown any: what this device had open. */
let shown = deviceNow()?.collection;
export const lastShown = (): string | undefined => shown ?? undefined;
/** Deleted from this page, which says so itself. */
export const told = new Set<string>();
/** Of these the server said that they were deleted. */
export const deleted = new Set<string>();

/** For code outside a page: the collection that is open. */
export function openNow(client: QueryClient): string | null | undefined {
  const files = client.getQueryData(collectionsQuery.queryKey);
  return files && openFile(deviceNow() ?? client.getQueryData(preferencesQuery.queryKey), files);
}

/** Once for the whole app: `say` when the open collection is gone and another one is open instead, whoever deleted it. */
export function useCollectionGone(say: (gone: string, next: string | null, isDeleted: boolean) => void): void {
  const { file, files } = useOpenCollection();
  const start = useQuery(preferencesQuery).data;
  const tell = useEffectEvent(say);
  useEffect(() => {
    if (file === undefined || !files) return;
    const last = lastShown();
    shown = file;
    settle(files, start, last);
    if (deviceNow()?.asks) return; // a window asks which one it is
    if (!last || last === file || fileNow(last) === file) return;
    const isGone = !files.includes(last) || deleted.has(last);
    const isDeleted = deleted.has(last) || start?.replaced_collection === last;
    if (!told.delete(last) && isGone) tell(last, file, isDeleted);
  }, [file, files, start]);
}

/**
 * The collection that is open on this device, see `device.ts`. The only way to ask for it.
 */
export function useOpenCollection(): OpenCollection {
  const preferences = useQuery(preferencesQuery);
  const list = useQuery(collectionsQuery);
  const remember = useRememberChoice();
  const page = useLocation().pathname;
  const ofPage = useSyncExternalStore(listen, () => (here?.page === page ? here.file : undefined));
  const device = useDevice();
  const known = device !== undefined || preferences.data !== undefined || preferences.isError; // without any choice, the first one is open
  const chosen = device ?? preferences.data;
  const opened = known && list.data ? openFile(chosen, list.data) : undefined;
  const replaced = replacedBy(chosen, list.data);
  return {
    file: ofPage && list.data?.includes(ofPage) ? ofPage : opened,
    files: list.data,
    error: list.data ? null : list.error,
    replaced,
    asks: replaced !== undefined || device?.isFirst === true,
    from: preferences.data?.owned_from ?? "open",
    choose: (collection) => {
      setHere(undefined);
      remember({ collection, owned_from: "open" });
    },
    openHere: (file) => setHere({ page, file }),
    countFrom: (from) => remember({ owned_from: from }),
  };
}

/** Closes what was begun for one collection, such as a selection or an open form, when the page goes on with another
 * one. Otherwise it would be done to that one. */
export function useOtherCollection(file: string | null | undefined, close: () => void): void {
  const [before, setBefore] = useState(file);
  if (before === file) return;
  setBefore(file);
  if (before && fileNow(before) !== file) close();
}

/**
 * For every form that changes a collection or names what lies in it: the one that it was opened for, `start`, or else the
 * one that was open then; null is none. The form keeps it whatever is opened behind it, also under a new name, and saves only there.
 * `isGone`: it was deleted. The server refuses it; no other one is taken. `scripts/form-collection.test.mjs` finds a
 * form that asks for the open collection instead.
 */
export function useFormCollection(start?: string | null): { file: string | null | undefined; isGone: boolean } {
  const { file: opened, files } = useOpenCollection();
  const [first, setFirst] = useState({ file: start === undefined ? opened : start, since: renamesNow() });
  if (first.file === undefined && opened !== undefined) setFirst({ file: opened, since: renamesNow() });
  const file = first.file && fileNow(first.file, first.since);
  return { file, isGone: Boolean(file && files && !files.includes(file)) };
}
