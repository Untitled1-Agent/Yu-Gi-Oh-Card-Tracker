# Import Tools

Import Tools allow you to bring external data into OpenYuGi.

![Import Tools](images/import_tools.png)

## 1. Import Manager
Supports importing from:
- **JSON Backup**: Restore a collection file previously exported from OpenYuGi.
- **Cardmarket**: Import a list of cards from a Cardmarket export (PDF or Text).

### Modes
- **Add to Collection**: Increases quantities of existing cards or adds new ones.
- **Subtract from Collection**: Decreases quantities (useful for removing a sold list).

### Procedure
1. Select the **Target Collection**.
2. Choose **Source Type** and **Mode**.
3. Upload the file.
4. **Review**: The system will parse the file and show a summary:
   - **Ready to Import**: Clean matches.
   - **Ambiguous**: Cards needing manual resolution (e.g., matching names but unknown sets).
   - **Failures**: Rows that could not be understood.
5. Click **Import** to finalize.

## 2. Merge Collections
Combine two collections into a new file.
- Select **Collection A** and **Collection B**.
- Enter a **New Name**.
- Click **Merge**. The new collection will contain the sum of quantities from both sources.

## 3. Import drafts (API)
`/api/v1/imports` reads a Cardmarket order (PDF or pasted text), a card list, a CSV/TSV file or an OpenYuGi backup into a **draft**. The draft shows every line and what saving would do. Nothing else is saved: no card, purchase or product changes. Saving a draft is not available yet.

- **Every line is a row:** cards, sealed products, accessories (sleeves, dice), storages of a backup, and lines that could not be read (`unread`). Lines below a heading that are no articles are in `ignored_lines`, unused CSV columns in `warnings`.
- **Status:** `new`, `adds_to_existing`, `changes`, `skipped`, `needs_decision`, `unread`, each with a `reason`. A printing is only chosen if set, number, rarity and name do not contradict each other; otherwise the possible ones are offered.
- **`notes`** say what was assumed or left open. Prices such as `1.000` and dates such as `03/11/2026` can be read in two ways and are left open.
- **`saves`** says exactly what saving does. `copies` counts cards and sealed products that are added. Accessories belong to the cost of the order, never to the collection. With `arrived: false`, copies are `expected`: neither owned nor part of any value.
- **Not received:** `missing`, `not_sent` and `cancelled` count single copies. `suggested_refund` is only shown; `refunded` is what you enter.
- **Order:** `adds_up` compares the articles, shipping and fees with the totals printed on the document.
- **`revision`** protects against overwriting someone else's change; **`base`** changes when the collection, products or purchases change the result.

Limits: 20 MB per file and 50,000 rows. A PDF is read in a process of its own with at most 200 pages, 5 million characters, 30 seconds and 512 MB of memory (on Windows there is no memory limit). Drafts and the unchanged source are kept in `data/imports/` until they are deleted; they can contain the address on an order.
