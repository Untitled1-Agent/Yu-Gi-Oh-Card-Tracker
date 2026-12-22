import { useState } from "react";

/** What was renamed since the page was loaded, in this order. The name of a change begins with its file. */
const renames: { from: string; to: string }[] = [];
/** Heard as it happened, and not yet with a list of collections, which says it once more. */
const heard: { from: string; to: string }[] = [];
export function fileRenamed(from: string, to: string): void {
  renames.push({ from, to });
  heard.push({ from, to });
}
/** The list of collections says it, once for each. */
export function renameListed(from: string, to: string): void {
  const at = heard.findIndex((one) => one.from === from && one.to === to);
  if (at >= 0) heard.splice(at, 1);
  else renames.push({ from, to });
}

/** For `fileNow` later: a name that is known now. There may be another collection with a name that one had before. */
export const renamesNow = (): number => renames.length;

/** What a file is called after every rename that this page knows of. `since`: when it had the name `file`. */
export const fileNow = (file: string, since = 0): string => renames.slice(since).reduce((now, { from, to }) => (now === from ? to : now), file);

/** `file#number`, with the name that the file has now. */
export function nameNow(id: string, since = 0): string {
  const end = id.lastIndexOf("#");
  return end < 0 ? id : fileNow(id.slice(0, end), since) + id.slice(end);
}

/** The present name of a file that a window or a form was opened for. */
export function useFileNow(file: string): string {
  const [kept, setKept] = useState(() => ({ file, since: renamesNow() }));
  if (kept.file === file) return fileNow(kept.file, kept.since);
  setKept({ file, since: renamesNow() });
  return file;
}
