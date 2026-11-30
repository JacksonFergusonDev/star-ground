# 🏗️ Architecture: The Signal Processing Pipeline

The `src/` directory is structured as a unidirectional data pipeline. Data flows from **High Entropy** (Raw PDFs/Text) to **Low Entropy** (Structured Objects, Manufacturing Artifacts).

The system enforces strict separation between **Ingestion**, **Normalization**, **State Management**, and **Presentation**.

Everything in `src/` except `server/` is the **backend**: it imports no web framework, and the server reaches it through `api.py`. `tests/test_api.py` fails if a backend module imports FastAPI.

---

## 📂 Module Map

### 1. Ingestion Layer (The Senses)

- **`bom_lib/strategies/`**: Input dispatch.
  - **Role:** `BOMParserContext` picks a strategy by input (PDF, CSV, pasted text). A URL is first fetched by `bom_lib/fetch.py`, since the hosted app fetches on the user's behalf. A `FetchPolicy` sets its reach: `http(s)` on ports 80 and 443 only, every resolved address public (IPv4 inside IPv6 unwrapped), each redirect checked again and never from https to http, the connection pinned to the checked address (so DNS can't rebind the host in between) with TLS still verified against the hostname, 30 MB at most counted after decompression, and 30 seconds for the whole download. Share links (GitHub file pages, Google Drive, Dropbox) are rewritten to the file. The result is routed by content: a PDF, a CSV (read as columns), or text; a web page or a damaged PDF is explained to the builder.
- **`bom_lib/ingest.py`**: Turns one parts-list row into inventory parts, for every input format: expands ranges, classifies, catches duplicates, adds IC sockets.
- **`bom_lib/choices.py`**: Picks the first value where a document offers several (`1M to 2M2`, `15k or 22k`), and says what the builder may choose instead.
- **`bom_lib/enrichment.py`**: Reads a table's TYPE and NOTES columns into the value (`1n` + `Film`).
- **`bom_lib/pdf/`**: The build document reader. pdfium reads each page in a worker process (`pdfium_worker`), `pdfplumber` maps its ruled tables, and a column-aware layout pass recovers everything the tables missed (or everything, for borderless multi-column parts lists).
  - **`document.py`** opens the PDF, cleans up its pages (overprint, skew, footnote marks, another program's OCR layer) and guesses the title. It refuses a damaged page, or one that asks for far more work than a build document's, as a `StarGroundError` before reading it; `content.py` measures a page's drawing instructions without decoding more than the bound.
  - **`reading.py`** runs the readers over the pages and assembles the builds (`assemble.py`); `self_check.py` then checks the reading against the pages. OCR'd pages come through the same function.
  - **The readers:** `ruled.py` reads ruled tables, `text_tables.py` and `bom_table.py` read unruled `Part | Value | Type` tables, and `listings.py` reads `R1 10k` listings that `scan.py` finds.
  - **Words to cells:** `geometry.py` groups positioned words into lines and *cells* (split at column-sized gaps), and `cells.py` tells what a cell holds. Pairing each designator cell with its value cell keeps multi-word values whole (`3mm Red LED`, `10u (25V or higher)`) without bleeding into the neighboring column.
  - **Counted rows:** A cell that counts parts by value (`4 - 10k`, Tonepad) is read with its column's heading (`counted.py`). The classifier takes its category from a word in the value (`1n4001 diode`) or from the heading (`Resistors`, `Pots`, a designator prefix such as `RX`); a row neither names is not guessed. Counted parts have no designator: `PartData.counted` records how many one build of each project needs, and the build planner gives a row to each build only when every build's list repeats it (otherwise it is common).
- **`bom_lib/ocr.py`**: The OCR fallback for parts lists printed as images.
  - **Role:** When a parse looks incomplete (no parts list, or designators missing from it), renders the candidate pages, reads them with RapidOCR, keeps only each page's parts *table* (evenly spaced rows of aligned listings), and runs the words through the same readers as a text layer. The reading is graded (`Looks complete` / `Partial` / `Unusable`) and offered on `ParseResult.ocr`; its parts join the list only through `ParseResult.accept_ocr()`, each with a `Read by OCR` warning. OCR runs one page at a time under a lock, at about 500 MB and 2.5 s a page.
- **`bom_lib/designators.py`**: The designator grammar.
  - **Role:** Decides what is a reference designator (`R1A`, `IC_A`, `LEDA`, `CLR1`) and what category its prefix implies; anything else is a named control classified by its value. Shared by the classifier and the layout reader so they cannot disagree.
- **`bom_lib/builds.py`**: The build planner.
  - **Role:** Splits extracted entries into common parts, *variants* (separate circuits in one document: Muffin Fuzz's versions, a Germanium and a Silicon list, a "Cleft mod") and *options* (interchangeable parts: through-hole or SMD). A multi-circuit result has no default build: `ParseResult.select()` must be called with the builder's choice, and the app asks for it.
- **`bom_lib/verification.py`**: The self-checks.
  - **Role:** Independently re-reads the document and reports every place the output may disagree with it (unextracted designators, conflicting duplicates, category contradictions, unparseable values, bill-of-materials mismatches). The invariant: the parser may be wrong, but never *silently*.

### 2. Classification & Normalization (The Filter)

- **`bom_lib/classifier.py`**: The identification engine.
  - **Heuristics:** Uses reference designators (`R1`, `U1`) and value signatures to categorize components. It determines if `C1` is a Ceramic Disc (low profile) or an Electrolytic (high profile) based on value thresholds.
- **`bom_lib/grammar/value_parser.py`**: The value grammar.
  - **Role:** The "Unit Enforcer." A `pyparsing` grammar converts chaotic strings (`4k7`, `4.7k`, `4,700R`, `0R1`) into exact `Decimal` values ($4.7 \times 10^3$), so equal values merge into one line.
- **`bom_lib/units.py`**: `Value`, a resistance or capacitance with its unit. It compares only with a value in the same unit and prints the way builders write it (`4.7 kΩ`, `100 nF`).
- **`bom_lib/utils.py`**: Designator helpers: range expansion (`R1-R5`), natural sorting, display strings.
- **`bom_lib/constants.py`**: The knowledge base.
  - **Content:** Stores the "Silicon Sommelier" dictionaries (audio-grade substitutions), Regex patterns, and SI multipliers. This separates *configuration* from *logic*.
- **`bom_lib/types.py`**: The schema definitions.
  - **Role:** Defines the pipeline's types: `Inventory` and `PartData`, `ReadingStats`, `ParseWarning`, and `ParseResult` with its builds and OCR attempt. Discrete choices are enums (`bom_lib/enums.py`), never magic strings.

### 3. Logic Kernel (The Brain)

- **`bom_lib/manager.py`**: Pure Python state management.
  - **Role:** The "Controller." It calculates `Net Needs = BOM - Stock` and handles the merging of multiple projects into a single master list.

- **`bom_lib/sourcing.py`**: Yield Management ("Nerd Economics").
  - **Logic:** Applies category-specific buffers to the net need:
    - *Resistors:* +5, rounded up to the next 10 (economy of scale).
    - *Capacitors:* +5; +10 for 100n bypass caps; +1 at 1µF and above.
    - *Diodes:* +5, at least 10. *Transistors, crystals, optoelectronics:* +1.
    - *ICs:* Exact count (high cost), with a socket recommended.
    - *Inductors, transformers, relays:* Exact count.
  - **Parts included with the PCB** are subtracted from what to buy.
  - **Hardware Injection:** Adds a standard kit per pedal (enclosure, jacks, footswitch, status LED with one resistor per LED, knobs, wire), skipping whatever the document lists itself (`provided_hardware`).
  - **Electrolytics:** 25 V, or 35 V when a project using one has a charge pump (TC1044, 7660, LT1054; `chips.is_charge_pump`), which runs it at 18 V or more.

- **`bom_lib/tayda.py`**: Tayda's SKUs for the products the list recommends.
  - **Table:** `bom_lib/data/tayda.csv` maps a line's search term to Tayda's SKU, the multiple Tayda sells it in, and its product page. Rows are checked by hand on Tayda's site, because Tayda answers no script.
  - **Cart:** a line with a SKU carries its cart quantity, the buy quantity rounded up to Tayda's multiple (a quantity between multiples fails at Tayda's checkout). `exports/spreadsheets.tayda_cart_csv` writes the cart for Tayda's Quick Order page.

### 4. Output Layer (The Hands)

- **`exports/`**: What the builder takes away.
  - **`documents.py`** decides what the build book and label sheet say: each project's parts by build stage (lowest first, so the board sits flat), values written out (`4.7 kΩ`, `100 nF`), resistor colour bands, capacitor codes, and which way round each polarised part goes. It's plain frozen dataclasses, tested without rendering a page.
  - **`typeset.py`** lays them out with Typst, from the templates in `templates/` and only the fonts in `fonts/`, so a PDF looks the same everywhere. The label sheet matches Avery 5160's geometry, column gaps included.
  - **`spreadsheets.py`** writes the CSVs: the shopping list (with optional `=HYPERLINK()` formulas), the stock after this build, and a supplier cart. The cart's `Quantity, Manufacturer Part Number, Description` columns suit Mouser's and Digi-Key's BOM upload pages; only values in part-number categories (ICs, transistors, diodes, optoelectronics, transformers, relays) that look like one word of letters and digits are given as part numbers.
  - **`pack.py`** puts all of it, and the documents the builder gave, in one dated folder in a ZIP.

### 5. Telemetry (The Nervous System)

- **`server/logs.py`**: Logs as Google Cloud reads them.
  - **Role:** On Cloud Run, writes each log record as one line of JSON. A bug becomes an Error Reporting event with its traceback and code; a builder's bug or part report is an entry with a `feedback` field. A log sink keeps both in BigQuery (`deploy/README.md`), and `AGENTS.md` says how to read them with `bq`.

### 6. The API (The Front Door)

- **`api.py`**: What a frontend calls.
  - **Flow:** The frontend gathers each project into a `Project` (name, count, input method, and the text, link or `FileUpload`). It may read uploads and links ahead of time with `read_document`, to ask which build or whether to use OCR's parts, and passes the reading back on the `Project`. `generate_master_list` returns a `MasterList`: the merged parts, the parts plus the hardware kit, the totals with every input's errors, and each project as a `BuiltProject` (its final name and label, warnings, options and source document). The `MasterList` gives the shopping list; `exports/` turns it into the build book, labels, CSVs and build pack.
  - **Invariants:** The backend never sees a UI framework's objects: uploads arrive as `FileUpload` (name and bytes). A multi-circuit document's build has no default, so `generate_master_list` raises `BuildNotChosenError` until each one is chosen. A reading passed in is never mutated, so the frontend can keep it between runs.

---

## 🧬 Data Flow

1. **Input:** The user uploads a PDF or CSV, or pastes text or a link; `strategies/` dispatches it.
1. **Parse:** `pdf/` (or the CSV and text strategies) reads the parts list; `builds.py` separates variants and options; `ocr.py` offers a reading of image-only lists.
1. **Verify:** `verification.py` re-reads the document and attaches review warnings.
1. **Classify & Normalize:** `classifier.py` tags each part; the grammar parses its value to a `Decimal`.
1. **Choose:** The frontend asks which build to make, and whether to use OCR's parts; `api.py` refuses to guess.
1. **Mutate:** `manager.py` merges projects and subtracts stock and parts included with the PCB.
1. **Enrich:** `sourcing.py` applies buffers and buying notes, and adds the hardware kit.
1. **Render:** `exports/` writes the CSVs and typesets the build book and labels in build order.

## 🛠 Type Safety

The pipeline's types live in `bom_lib/types.py` as dataclasses. Accumulators, filled in as documents are read and merged, are mutable (`PartData`, `ReadingStats`); everything handed onward is frozen (`ShoppingLine`, `ParseResult`, `BuiltProject`). Column headers and display labels belong to the writers in `exports/`, never to these types.

```python
@dataclass(slots=True)
class PartData:
    qty: int = 0
    refs: list[str] = field(default_factory=list)  # ["R1", "R2"]
    sources: defaultdict[str, list[str]] = ...  # Traceability back to each project
    included: int = 0  # Of qty, how many come with the PCB
    counted: dict[str, int] = field(default_factory=dict)
    hardware: list[str] = field(default_factory=list)  # Kit notes: ["Input"]
    multiples: dict[str, dict[str, int]] = ...  # {"Fuzz": {"TB1": 3}}
```

A builder's correction gives the list a document printing the corrected value would give. The designator moves with every part it stands for (`multiples`), and the classifier decides again which parts it implies, so correcting `IC1` from a TL072 to a 78L05 drops its socket.

Star Ground's own parts are told apart by identity, never by text a document or builder could write. The hardware kit records itself in `PartData.hardware`, which only `with_standard_hardware` fills, so a project named "Auto-Inject" stays a project. The socket added for each chip is the key `constants.IC_SOCKET`, so a document's own DC socket or tube socket is never mistaken for it. The shopping list alone sizes these sockets: `sourcing.sized_sockets` moves each chip's sockets to `constants.SIZED_SOCKETS` by the pin count its part number gives (`chips.chip_pins`), and leaves a chip of unknown size on `IC_SOCKET`, with a note naming it. One rule, `classifier.is_chip_socket` (a socket that names a chip or its package, such as `DIP-8 socket`), decides that a parts list includes its own chip sockets. Its reading (PDF, pasted or CSV) then adds none, a correction adds none, and the build order solders them with the sockets. Otherwise a chip gets one socket for each part its designator stands for.
