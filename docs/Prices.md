# What a card is worth

One rule gives one value for every printing and every sealed product. All screens and the totals use it.
How the prices get here is described in [Updates.md](Updates.md).

## The value

- **Europe counts.** The value is Cardmarket's trend in euro. It is checked against Cardmarket's averages, the lowest
  offer, the US price and, for a case, the price of its boxes. When the trend is clearly an accident, the average takes
  its place.
- **The US price only checks or fills a gap.** For the same card the two markets differ by a typical factor of 1.4, so
  an average of both would describe neither. Without a European price the US price is converted and marked so.
- **An offer is not a value.** If a product is offered but was not sold, the app shows the lowest offer as an offer.
- **Unknown stays unknown.** No price is never shown or added up as 0.
- **Prices older than 7 days** are not used. A price that you or an assistant recorded is used for 30 days, but only
  where the market gives no sure value.

`state` says how sure it is: `normal`, `medium`, `low`, `converted`, `offer_only`, `none`. The rule has a version
(`rule`, now `combined-2`), so a value that was stored earlier can be explained later. The numbers in the rule are in
`src/services/price_rule.py`.

## Which product is which printing

Cardmarket's files name the card but not the rarity. If a card has several versions in a set, the app works out from the
prices which is which, and only accepts that when they prove it. Otherwise it shows the **range of all versions**, counts
the **lowest**, and says "version not confirmed". On one real catalog about two thirds of the printings had exactly one
product, 13 % were proven by price, 18 % stayed open and 5 % had no product. Of the links proven by price, about 1 in
75 was wrong in a test with prices held back, mostly in Battle Packs and Speed Duel sets.

You or an assistant can state the right product with `PUT /api/v1/prices/links`. It counts more than every estimate, is
in the history, and `DELETE` takes it back.

German, French and other printings use the price of the printing with the same number. Cardmarket has no price per
language.

## API

| Call | Answer |
| --- | --- |
| `GET /prices/value?item=&day=` | One value with range, state, sources and notes |
| `GET /prices/history?item=&from=&to=&max_points=` | The chart: combined line, averages before the first day, US prices in dollars and converted, recorded prices. Days without a price are left out, never filled in |
| `GET`, `PUT`, `DELETE /prices/links` | The products behind an item |
| `GET /app/prices`, `/app/prices/{version}` | Today's values of the whole catalog in one file, in whole cents |
| `GET /collections/{file}/value-history` | One total per day: copies, value, copies without a price, uncertain part |

An item is `card:<card id>/<variant id>` or `sealed:cm-<Cardmarket product number>`.

The total of a day is written after the prices came in and not changed later. Days on which the app did not run are
missing.

## Files in `data/prices/`

| File | Can be built again |
| --- | --- |
| `raw/` | no, a missed day is gone |
| `collection_totals.json` | no |
| `recorded_links.json` | no, somebody stated them |
| `rates.json` | the last 90 days |
| `series/` (the same prices by product, for charts), `links.json.gz`, `current.json.gz` | yes, from the ones above |

All of it stays in your installation. Do not publish it.
