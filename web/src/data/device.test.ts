import { expect, test } from "vitest";

import { chooseHere, type Device, deviceNow, follow, forNewCards, type Moves, settle } from "./device";

type Move = Moves["moves"][number];
const device = (more: Partial<Device> = {}): Device => ({ collection: "A.json", former_collections: ["Before.json"], replaced_collection: null, list: "one", seen: 3, ...more });
const moves = (...all: [Move["kind"], string, string?][]): Moves => ({
  list: "one", last: 3 + all.length, moves: all.map(([kind, file, to], at) => ({ number: 4 + at, kind, file, to: to ?? null })),
});

test("a closed device follows its collection through every new name, and never lands in a new one with the old name", () => {
  // A became B, and somebody made another A, which was renamed and made again.
  expect(follow(device(), moves(["renamed", "A.json", "B.json"], ["renamed", "A.json", "Other.json"])).collection).toBe("B.json");
  expect(follow(device(), moves(["renamed", "A.json", "B.json"], ["renamed", "B.json", "C.json"])).collection).toBe("C.json");
  expect(follow(device(), moves(["renamed", "A.json", "B.json"], ["renamed", "B.json", "A.json"])).collection).toBe("A.json");
  expect(follow(device(), moves(["renamed", "Before.json", "Earlier.json"])).former_collections).toEqual(["Earlier.json"]);
  expect(follow(device({ offered: "A.json" }), moves(["renamed", "A.json", "B.json"])).offered).toBe("B.json");
});

test("a deleted one is not open any more, also if there is another one with its name", () => {
  expect(follow(device(), moves(["deleted", "A.json"]))).toMatchObject({ collection: null, replaced_collection: "A.json", former_collections: ["Before.json"] });
  expect(follow(device(), moves(["deleted", "Before.json"]))).toMatchObject({ collection: "A.json", former_collections: [] });
  expect(follow(device(), moves(["deleted", "A.json"], ["back", "A.json", "A 2.json"]))).toMatchObject({ collection: "A 2.json", replaced_collection: null });
  // It went on with another one since; that one stays.
  expect(follow(device({ collection: "C.json", replaced_collection: "A.json" }), moves(["back", "A.json", "A.json"])).collection).toBe("C.json");
});

test("a merged one leads to the collection that has its copies", () => {
  expect(follow(device(), moves(["merged", "A.json", "All.json"], ["renamed", "All.json", "Everything.json"]))).toMatchObject({ collection: "Everything.json", replaced_collection: null });
});

test("a device that was away for longer than the list goes back has to ask", () => {
  const now = moves(["renamed", "X.json", "Y.json"]);
  expect(follow(device({ seen: 1 }), now)).toMatchObject({ asks: true, seen: 4 });
  expect(follow(device({ list: "another" }), now).asks).toBe(true);
  expect(follow(device({ seen: 9 }), now).asks).toBe(true);
  expect(follow(device({ seen: 1, collection: null }), now).asks).toBeUndefined();
  expect(follow(device(), now).asks).toBeUndefined();
  expect(follow(device({ list: "", seen: 0 }), { list: "one", last: 1, moves: [{ number: 1, kind: "renamed", file: "A.json", to: "B.json" }] })).toMatchObject({ collection: "B.json" });
});

test("the first of several is shown, and nothing is saved there before somebody chooses", () => {
  settle(["A.json", "B.json"], {}, undefined);
  expect([deviceNow()?.collection, forNewCards()]).toEqual(["A.json", undefined]);
  chooseHere("A.json", ["A.json", "B.json"], undefined);
  expect(forNewCards()).toBe("A.json");
});
