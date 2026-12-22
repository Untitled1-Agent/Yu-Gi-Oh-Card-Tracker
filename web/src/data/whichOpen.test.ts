import { expect, test } from "vitest";

import { fileRenamed } from "./renames";
import { choosing, openFile, replacedBy } from "./whichOpen";

test("the last choice is open while it exists, then the one before it, then the first by name", () => {
  expect(openFile({ collection: "B.json" }, ["A.json", "B.json"])).toBe("B.json");
  expect(openFile({ collection: "Gone.json", former_collections: ["Gone too.json", "C.json", "B.json"] }, ["A.json", "B.json", "C.json"])).toBe("C.json");
  expect(openFile({ collection: "Gone.json" }, ["Zeta.json", "beta.json", "Alpha.json"])).toBe("Alpha.json");
  expect(openFile({ collection: null }, ["b.json", "A.json"])).toBe("A.json");
  expect(openFile({ collection: "B.json" }, [])).toBeNull();
});

test("a new name is followed, also if the list is older", () => {
  fileRenamed("Old.json", "New.json");
  expect(openFile({ collection: "Old.json" }, ["A.json", "New.json"])).toBe("New.json");
  expect(replacedBy({ collection: "Old.json" }, ["A.json", "New.json"])).toBeUndefined();
});

test("a choice remembers the one before", () => {
  const files = ["A.json", "B.json", "C.json"];
  const first = choosing({ collection: null }, "C.json", files);
  expect(first).toEqual({ collection: "C.json", former_collections: ["A.json"], replaced_collection: null });
  const second = choosing(first, "B.json", files);
  expect(second.former_collections).toEqual(["C.json", "A.json"]);
  expect(replacedBy(second, ["A.json", "C.json"])).toBe("B.json");
  expect(replacedBy(second, files)).toBeUndefined();
});
