# Ledger, sealed products and openings

A hobby overview of what cards and sealed products cost and brought in. It is not a tax record.

## Records

`data/ledger/journal.jsonl` holds one operation per line, with the complete new value of every record it changed. Lines are only ever added; the current state is the journal read from top to bottom. Undo adds an operation that puts the previous values back. Every operation is also written to the [history](History.md). A damaged line stops the ledger with an error, because figures after it could not be trusted; only an unfinished last line (a crash while writing) is set aside in `journal.jsonl.unfinished`.

| Transaction | Meaning |
| --- | --- |
| `buy` | Copies and what they cost, plus shipping, fees, discounts |
| `sell` | Copies and what they brought in, minus fees and postage |
| `open` | One sealed copy is opened; its cards are `pull` records |
| `expense` | Sleeves, grading, ... |
| `adjust` | Copies in (`opening_balance`, `found`), copies out (`missing`, `not_sent`, `cancelled`, `lost`, `damaged`, `given_away`, with the money refunded for them), or only money back (`refund`) |

A **lot** is the copies of one purchase line, or one card pulled from a product. Costs belong to lots. An item is an `item_ref` (`kind`, `game`, `key`, plus facets such as language and condition); the ledger itself knows no game rules.

## Cost rules

- Amounts are whole cents. Dividing uses largest remainders, ties to the earlier part, so parts always add up to the whole.
- Shipping, fees and discounts are spread over the lines by line amount.
- A missing price or exchange rate means **unknown** cost, never zero. Foreign amounts use the rate stored with the transaction; the converted total is rounded once, half up.
- Sales take the oldest matching copies (same printing, no contradicting condition, language or edition, not bought after the sale). The lots can be chosen per sale. Sold copies without a purchase record have unknown cost and stay out of profit.
- **An opened product, still running:** recorded cards carry `recorded / expected cards` of the cost, the rest stays with the unopened packs. Provisional. If the pack size is unknown, packs started / packs is used.
- **Finished:** packs nobody recorded keep `their number / all packs` of the cost. The rest is spread over the recorded and the missing cards of the other packs by value on the opening day (or equally, if chosen). A card without a price that day counts with the median value of the priced cards of that opening (of two middle values the lower one). Without any price all cards count the same.
- Values of the opening day are frozen with their sources, range, confidence and rule version. Later price changes do not move them. Moving a card to another product, changing the opening day or correcting the printing looks the value up again, unless the owner entered it.
- Any change that would not add up (selling a copy twice, removing a purchase whose copies are sold) is refused before anything is written. `GET /api/v1/ledger/balance` shows where every known cent is.

## Sealed products

A product has a type, set codes, packs per box, cards per pack, cards every copy contains (`fixed_cards` as a list or `fixed_count`), or for a case the boxes inside. Values come from the catalog, from the owner (asked once) or from the type itself (a booster pack is one pack); `origin` says which. Nothing is assumed silently: opening a product with missing values is refused with the list of what to enter, unless `allow_unknown` is set. Stock and state (sealed, opening, opened, sold) are read from the ledger.

## Which product does a scanned card belong to?

A running opening fits if it contains the card's set (or lists the card), has the card's language and has room left.

| Situation | Decision |
| --- | --- |
| One opening fits | `auto`: recorded, and visible with its reasons |
| Several fit | `choose`: the one used last is suggested |
| Several fit, and the owner said which one they are scanning into (`preferred_opening_id`) | `auto` for that one |
| A copy of the same printing was bought or counted separately | `choose`, with that reason |
| The language is unclear | `choose` |
| None fits, or all cards are recorded | `none`: an ordinary card |

Cards already in a collection are never claimed: only a scan that is handed in with its own `source_ref` can be assigned, once. Assigning does not add the card to a collection. The next card goes to the highest started pack until it is full, then to the next pack, and to gaps in earlier packs last. Every assignment can be moved, released or corrected, one or many at once, also after the product is finished; counts and costs follow. If a released card was already sold, that sale's cost becomes unknown.

## API

Request and response types are in `/api/docs`. Amounts are strings such as `"12.34"`, `null` is unknown. Errors carry `detail.code` and `detail.message`. Send an `Idempotency-Key` header with writes: repeating the same request returns the first answer with `"replayed": true`; the same key for something else gives `409`.

`GET /api/v1/openings/events` is a server-sent event stream. `opening.changed` events carry a number; a client that reconnects with `Last-Event-ID` gets everything it missed. `cards.unassigned` reports scans that need a decision, `resync` means "load everything again".
