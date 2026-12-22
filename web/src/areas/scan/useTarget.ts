import { useQuery } from "@tanstack/react-query";
import { useEffect, useEffectEvent } from "react";

import { useLibrary } from "../../data/catalog";
import { forNewCards } from "../../data/device";
import type { Library } from "../../data/library";
import { collectionName, useOpenCollection } from "../../data/openCollection";
import { fileNow } from "../../data/renames";
import { sessionQuery } from "../../data/scan";
import { useSettings } from "./data";

export interface Target {
  /** Where the cards go. undefined: not known yet, or `gone`; null: there is no collection. */
  file: string | null | undefined;
  name: string;
  /** The one they were to go to, if it was deleted. No other one is taken for it: somebody has to choose. */
  gone: string | undefined;
  /** Somebody has to choose one, because it is `gone` or nobody ever said it. */
  asks: boolean;
  files: string[] | undefined;
  /** The catalog with this collection; undefined while it loads. */
  library: Library | undefined;
}

/** Where the cards go. The server says it, because it saves those of an opened product by itself. */
export function useTarget(): Target {
  const { data: session } = useQuery(sessionQuery);
  const { file: open, files } = useOpenCollection();
  // From here on the cards stay with the one that is open here, whatever is opened later, on this device or another one.
  const starts = session?.settings.collection === null && open ? forNewCards() : undefined;
  const change = useSettings();
  const start = useEffectEvent((collection: string) => change({ open_collection: collection }));
  useEffect(() => {
    if (starts) start(starts);
  }, [starts]);
  const said = session?.target.collection;
  const wanted = said && (files?.includes(said) ? said : fileNow(said)); // it may have a new name since
  const isGone = wanted && files && !files.includes(wanted); // the session comes a moment after the list
  const gone = files?.length === 0 ? undefined : isGone ? wanted : (session?.target.gone ?? undefined);
  const file = files?.length === 0 ? null : gone ? undefined : wanted;
  const { library } = useLibrary(file ?? undefined);
  const asks = gone !== undefined || (session !== undefined && !said && (files?.length ?? 0) > 0);
  return { file, name: file ? collectionName(file) : "", gone, asks, files, library };
}
