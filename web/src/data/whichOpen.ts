import type { components } from "../api/schema";
import { fileNow } from "./renames";

/** What a device remembers about it, and the server for new ones, see `src/services/preferences.py`. */
export type Chosen = Partial<Pick<components["schemas"]["Preferences"], "collection" | "former_collections" | "replaced_collection">>;

const nameOf = (file: string) => file.replace(/\.(json|ya?ml)$/i, "").toLowerCase();
const before = (one: string, other: string) => (one < other ? -1 : one > other ? 1 : 0);
/** As the server sorts them. */
export const byName = (one: string, other: string): number => before(nameOf(one), nameOf(other)) || before(one, other);

function find(file: string | null | undefined, files: readonly string[]): string | undefined {
  if (!file) return undefined;
  return files.includes(file) ? file : files.find((one) => one === fileNow(file));
}

/**
 * Which file is open: the one chosen last. If it is gone, the last one that was open before it, and without one the first
 * by name, which the page shows and says. `null`: there is none.
 */
export function openFile(chosen: Chosen | undefined, files: readonly string[]): string | null {
  for (const one of [chosen?.collection, ...(chosen?.former_collections ?? [])]) {
    const there = find(one, files);
    if (there) return there;
  }
  return files.toSorted(byName)[0] ?? null;
}

/** The one that is gone, as long as another one is open instead of it without anybody having chosen that. */
export function replacedBy(chosen: Chosen | undefined, files: readonly string[] | undefined): string | undefined {
  if (files && chosen?.collection && !find(chosen.collection, files)) return chosen.collection;
  return chosen?.replaced_collection ?? undefined;
}

/** What is remembered after a choice. */
export function choosing(old: Chosen, collection: string, files: readonly string[] | undefined): Chosen {
  const was = files ? openFile(old, files) : old.collection;
  const former = [...new Set([was, ...(old.former_collections ?? [])])].filter((one) => typeof one === "string" && one !== collection) as string[];
  return { collection, former_collections: former.slice(0, 20), replaced_collection: null };
}
