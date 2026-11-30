<!-- markdownlint-disable-file MD041 -->
<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/readme-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/readme-light.svg">
  <img alt="Star Ground Logo"
       src="assets/readme-light.svg"
       width="520"
       style="max-width:100%; height:auto;">
</picture>

<br>

**A deterministic dependency manager for physical hardware manufacturing.**

[![Version](https://img.shields.io/github/v/release/JacksonFergusonDev/star-ground?style=flat-square&labelColor=0A0A0A&color=4ade80)](https://github.com/JacksonFergusonDev/star-ground/releases)
![Python Version](https://img.shields.io/badge/python-3.14-4ade80?style=flat-square&labelColor=0A0A0A&logo=python&logoColor=white)
[![Deploy](https://github.com/JacksonFergusonDev/star-ground/actions/workflows/deploy.yml/badge.svg?style=flat-square)](https://github.com/JacksonFergusonDev/star-ground/actions/workflows/deploy.yml)
[![Docker](https://github.com/JacksonFergusonDev/star-ground/actions/workflows/docker-publish.yml/badge.svg?style=flat-square)](https://github.com/JacksonFergusonDev/star-ground/actions/workflows/docker-publish.yml)
[![Ruff](https://img.shields.io/badge/style-ruff-4ade80?style=flat-square&labelColor=0A0A0A)](https://github.com/astral-sh/ruff)
[![Mypy](https://img.shields.io/badge/mypy-checked-4ade80?style=flat-square&labelColor=0A0A0A)](https://mypy-lang.org/)
[![prek](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/j178/prek/master/docs/assets/badge-v0.json&style=flat-square&labelColor=0A0A0A&color=4ade80)](https://github.com/j178/prek)
![License](https://img.shields.io/badge/license-MIT-4ade80?style=flat-square&labelColor=0A0A0A)

</div>

> **In circuit design, a "Star Ground" is the single reference point where all signal paths converge to eliminate noise.**
>
> **In manufacturing, this application serves the same function: it is the Single Source of Truth for your inventory, eliminating the "noise" of disorganized BOMs and supply chain drift.**

---

## 📡 The Mission: Deterministic Procurement

In software, dependency resolution is **deterministic**: `uv sync` gives the same environment every time. In hardware, procurement is still manual: you copy parts lists by hand from several build documents, and one forgotten $0.01 resistor stalls a build weeks later.

*Star Ground* makes hardware logistics behave like software. Give it the build documents for the guitar pedals you plan to build, and it returns one shopping list, net of the parts you already own, plus printable build checklists and bin labels. Where it can't be sure it read a document right, it tells you exactly what to check.

**🚀 [Try the Live App](https://star-ground.jacksonferguson.me/app/)**

<img src="assets/demo.gif" alt="Demo"
     style="display:block;margin-left:auto;margin-right:auto;width:70%;" />

> **Case Study:** This engine was the logistics backbone for [**Systems Audio Lab**](https://github.com/JacksonFergusonDev/systems-audio-lab), a project demonstrating the recursive engineering of physical instrumentation.

---

## 🛠 Features

### Inputs

- **Build documents (PDF):** upload a file or paste a link. The parser reads the build documents of five PCB publishers: **PedalPCB, GuitarPCB, Aion FX, Five Cats and Tonepad**. Links must be public `http(s)` addresses; GitHub, Google Drive and Dropbox share links work too. Tonepad's file links open a download page, so download those PDFs and upload them.
- **Pasted text, text files and spreadsheets:** any `REF VALUE` list (`R1 10k`, `C1-C3 100n`, `R1, R2, R5 10k`), pasted or uploaded as a `.txt` file, or a `.csv` or `.tsv` export with reference and value columns. A spreadsheet without a header row works too: the first column is read as the references and the second as the values.
- **The circuit catalog:** hundreds of build documents from PedalPCB, GuitarPCB, Five Cats and Tonepad whose parts lists are already read, to search and filter by kind of effect. It's the first tab when adding a project, and a filter picks out good first builds: small, verified fuzz, overdrive, distortion and boost pedals. A "Before your first build" page recommends the tools for a first pedal from my own bench, with what each cost and where to find it.
- **Your stock:** upload an inventory CSV, and only what you're missing is bought. No CSV? Count your parts into one, with a drawer for each common value, or just say which of an order's parts you already have. A part identifier reads resistor colour bands and the codes printed on capacitors and pots.

### Reading build documents

- **Ruled tables, borderless layouts and side-by-side lists**, including values that wrap onto a second line, ranges (`R1-R5`), lettered designators and named controls (`GAIN`, `P1-Crackle`).
- **Several circuits in one document** (Muffin Fuzz's versions, a Germanium and a Silicon list, a "Cleft mod"): the app asks which one you're building, and has no default.
- **Interchangeable parts** (through-hole or SMD, a bridge rectifier or four diodes): the document's first choice is used and the alternative is noted.
- **Image-only parts lists** are read by OCR, but only after you opt in, and every part OCR read is listed for you to check.
- **Parts that come with the PCB** are marked "included" and not bought.
- **Lists that count parts by value** (`4 - 10k` under a Resistors heading, as Tonepad prints most of its lists): each row is bought by its count, with no designator. A row whose kind neither its heading nor its value states (`1 - 4k7` under "Millbypass") is not guessed: it is listed for you to enter by hand.

### Review warnings

The parser's priority is **no silent errors**. Self-checks re-read each document independently and flag every place the shopping list might disagree with it, grouped by part:

- a designator printed in the document but missing from the list;
- a value that can't be parsed, or a part filed under the wrong category;
- a footnote or build note that changes a part for another version;
- a position offered with two parts ("install T2, not the Boost pot");
- a counted row (`1 - 4k7`) that couldn't be read, or rows OCR couldn't read.

### Outputs

- **Master shopping list**, merged across projects and quantities, with supplier search links and buying notes. It downloads as a CSV, with clickable Excel/Google Sheets links if you like.
- **Supplier cart file**: the parts to buy as a CSV for Mouser's or Digi-Key's BOM upload page. Parts named by a part number (`TL072`, `2N5088`) match directly; generic parts (resistors, capacitors, pots) come with a description to pick a match from.
- **Tayda cart**: the parts Star Ground knows Tayda's SKU for, to paste or upload on Tayda's [Quick Order](https://www.taydaelectronics.com/quick-order/) page, each in the multiples Tayda sells it in. The shopping list links every other part to a search on Tayda's site.
- **Updated inventory CSV**: your stock after this build.
- **Build book:** a printable PDF with the shopping list, then each project's checklist in build order (see below), with values written out (`4.7 kΩ`, `100 nF`), resistor colour bands, capacitor codes and which way round each part goes.
- **Labels:** one per part, for Avery 5160 sheets, in the same order.
- **Build pack:** one ZIP with all of the above and the source documents.
- **Bench mode and help when it's done:** bench mode ticks off each part as you solder it, by keyboard or touch, and an "It doesn't work" page covers what to check, how to measure a pedal's voltages and how to trace its signal.

---

## ⚙️ Engineering Philosophy: Invariants over Inference

### 1. Determinism over Probabilistic Models (Why not LLMs?)

Supply chains have zero tolerance for hallucination. A 10k resistor cannot be "inferred" as 1k.

- **The Decision:** The parser reads word positions and table lines with `pdfplumber` and pairs designators with values by layout, with no language model involved. The same document always gives the same list.
- **The Rule:** The parser may be wrong, but never *silently*. When a document is ambiguous, it raises a review warning instead of guessing.

### 2. Measured, Not Assumed

Accuracy is graded against hand-labeled parts lists, not against the parser's own output.

- **The corpus:** every build document of the five publishers, about 1,240 PDFs and 60,000 labeled parts, with a separate tuning set and held-out test set for each publisher.
- **The metrics:** *silent errors* (a wrong or missing part with no warning) and *false alarms* (a warning on a correct part). On the labeled documents, both are zero.
- **The ratchet:** a committed corpus of 19 documents runs in CI, and any new failure, lost warning or false alarm fails the build.

### 3. Physical-Digital Isomorphism (Z-Height Sorting)

Most BOM tools sort lists alphabetically. **Star Ground** sorts by **physical height**.

- **The Insight:** PCB assembly goes best when low-profile parts (resistors, diodes) are soldered before tall ones (electrolytic capacitors, switches), so the board sits flat on the bench.
- **The Implementation:** The build book and bench mode list parts in that order (`src/star_ground/bom_lib/stages.py`), one stage at a time.

### 4. Yield Management ("Nerd Economics")

The cost of a stockout (halting work for a $0.05 part) is far higher than the cost of a few spares. The sourcing engine applies a **category-specific buffer** to the net need only, never to parts you already own:

| Category | Rule |
|---|---|
| Resistors | +5, rounded up to the next 10 |
| Capacitors | +5; +10 for 100n bypass caps; +1 at 1µF and above |
| Diodes | +5, at least 10 |
| Transistors, crystals, optoelectronics | +1 (heat and fragile legs) |
| ICs | exact count, with a socket recommended |
| Inductors, transformers, relays | exact count |

A standard hardware kit (enclosure, jacks, DC jack, footswitch, status LED and its resistor, knobs, wire and so on) is added for each pedal. Anything the document lists itself is not added again.

### 5. Exact Units

Component values are written many ways (`4k7`, `4.7k`, `4700`, `4,700R`). A `pyparsing` grammar (`src/star_ground/bom_lib/grammar/`) parses them into exact `Decimal` values, each carried with its unit, so `4k7` and `4700` merge into one line and a capacitance is never compared with a resistance.

### 6. Transparent Failure States

Errors are shown in the app, never swallowed. The in-app debug console shows the parser's log, and the log can be downloaded and attached to a GitHub issue.

---

## 🍷 Feature Spotlight: The "Silicon Sommelier"

Beyond parsing, the shopping list carries expert notes from a table of substitutions based on audio engineering practice:

- **Op-amps:** suggests hi-fi alternatives to generic chips (e.g., `TL072` → `OPA2134` for a lower noise floor).
- **Diodes:** suggests clipping diodes with a different character (e.g., `1N4148` → `1N4001` for a smoother clip, or an IR LED for more crunch).
- **Capacitors:** recommends a type by value and role (C0G/NP0 ceramic, box film, bulk 100n bypass caps).
- **Obsolete parts:** flags parts such as the `2N5457` and suggests replacements.

---

## 🛡️ Verification & Validation

1. **Ground-truth accuracy:** hand-labeled parts lists in `tests/golden/` grade every designator (correct, missing, extra, wrong category, wrong value) and check that each failure is warned. A baseline only ratchets upward. See [tests/golden/README.md](tests/golden/README.md).
1. **Snapshot regression:** sample PDFs are parsed in CI and diffed against stored JSON, so any change in output is reviewed.
1. **Property-based testing:** `Hypothesis` throws generated input at the parser, which must never crash, and at the buying math, which must stay sound.
1. **Browser tests:** Playwright drives the website in Chromium, Firefox and WebKit, at desktop and phone sizes, with an axe accessibility scan.

See [tests/README.md](tests/README.md) for how to run each layer.

---

## 🔬 Tech Stack

- **Python 3.14**: strictly typed (`mypy --strict`)
- **uv**: dependency management and locking
- **FastAPI**: the HTTP API
- **Astro, Svelte 5**: the website and the app
- **pdfplumber** and **pdfium** (pypdfium2): PDF words, lines and tables, read by pdfium in a worker process of their own
- **RapidOCR**: OCR for image-only parts lists (ONNX runtime)
- **pyparsing**: the value grammar
- **Typst**: the build book and labels, set in DM Sans and JetBrains Mono
- **Docker**: container image, published to GHCR on release
- **GitHub Actions**: Ruff, Mypy, pytest (accuracy ratchet, snapshots, Hypothesis) and the website's linters and browser tests on every PR

---

## 📦 Project Structure

```text
.
├── assets/                <-- Images and demo
├── examples/              <-- Sample generated build pack
├── src/star_ground/       <-- The Python package (see its README.md)
│   ├── bom_lib/           <-- Domain logic
│   │   ├── strategies/    <-- Input dispatch: PDF, CSV, pasted text, URL
│   │   ├── fetch.py       <-- Safe URL fetching
│   │   ├── pdf/           <-- Build document reader: tables, listings, layout
│   │   ├── ingest.py      <-- One row into inventory parts
│   │   ├── builds.py      <-- Variants and options
│   │   ├── ocr.py         <-- OCR for image-only parts lists
│   │   ├── verification.py <-- Self-checks and review warnings
│   │   ├── designators.py <-- What counts as a designator
│   │   ├── classifier.py  <-- Component categories
│   │   ├── grammar/       <-- Value grammar (pyparsing)
│   │   ├── manager.py     <-- Inventory merging and net needs
│   │   └── sourcing.py    <-- Buffers, buying notes, hardware kit
│   ├── server/            <-- HTTP API over api.py, for the web frontend
│   ├── api.py             <-- The backend API every frontend calls
│   └── exports/           <-- Build book, labels (Typst), CSVs and the build pack
├── tests/                 <-- Test suite, golden parts lists and samples
├── web/                   <-- The website: Astro, with Svelte for the app
├── scripts/               <-- Release, OpenAPI and corpus scripts
├── AGENTS.md              <-- Guidelines for AI coding agents
├── CONTRIBUTING.md        <-- Development guide
├── Dockerfile
├── PLAN.md                <-- The frontend rebuild plan and its status
├── openapi.json           <-- The HTTP API's schema (just openapi)
├── justfile               <-- Task runner (lint, test, accuracy)
└── pyproject.toml
```

---

## 🚀 Quick Start

### Option 1: Web Interface (Live App)

**🌐 [Use the hosted app here](https://star-ground.jacksonferguson.me/app/)**

### Option 2: Run via Docker

The image is the website and its API in one container, at <http://localhost:8000>.

You can pull the pre-built image directly from the GitHub Container Registry without building it yourself. Images support Linux on x86-64 (`linux/amd64`) and 64-bit ARM (`linux/arm64`). Docker selects the matching architecture on Linux hosts and in the Linux VM used by Docker Desktop on macOS and Windows.

```bash
# Run latest stable release
docker run -p 8000:8000 ghcr.io/jacksonfergusondev/star-ground:latest
```

Or build from source:

```bash
docker build -t star-ground .
docker run -p 8000:8000 star-ground
```

### Option 3: Local Development

This project uses **[uv](https://github.com/astral-sh/uv)** for dependency management and Python 3.14.

```bash
# 1. Clone & Enter
git clone https://github.com/JacksonFergusonDev/star-ground.git
cd star-ground

# 2. Install Dependencies (Creates virtualenv automatically)
uv sync

# 3. Run the API, then the website in a second terminal (http://127.0.0.1:4500/)
just serve-api
just serve-web
```

---

## 🔭 Roadmap

### Now: rebuild the frontend, then launch

1. **Replace Streamlit** with a FastAPI service over the backend API (`src/star_ground/api.py`) and an Astro site with Svelte for the app, in the shared house style of my other sites. This is a redesign, not a port: a build workspace instead of a one-shot form, review warnings shown on the document itself, a catalog of supported circuits, and a bench mode for building. The new app is built and Streamlit is gone; what's left before launch is in [PLAN.md](PLAN.md).
1. **Launch on builder forums**, once the new frontend is up, so feedback is about the app people will keep using. Collect failures, with the document attached, so each can be labeled and added to the regression suite.
1. **Measure again on unseen documents.** Every held-out test set has now been used for tuning. An honest accuracy figure needs a fresh set: documents users submit, or ones published after this release, set aside before anyone looks at them.

### Later, if users ask

- **Accounts and sync.** The app keeps your stock, builds and checklists in your browser, with no sign-up. Accounts would sync them across devices and keep them safe from a cleared browser. This needs sign-in, a small per-user database, and a privacy policy with account deletion.
- **More publishers**, chosen by what people upload. Each one gets its own labeled tuning set and an untouched test set before it is listed as supported.
- **Live prices** from supplier APIs. This needs API keys and ongoing upkeep, so it waits until someone wants it.

---

## 🤝 Contributing

We welcome contributions! Please see **[CONTRIBUTING.md](CONTRIBUTING.md)** for details on how to set up the dev environment, run the snapshot tests, and submit PRs.

---

## Contact

[![GitHub](https://img.shields.io/badge/GitHub-100000?style=for-the-badge&logo=github&logoColor=white)](https://github.com/JacksonFergusonDev)
[![LinkedIn](https://img.shields.io/badge/LinkedIn-0077B5?style=for-the-badge&logo=linkedin&logoColor=white)](https://www.linkedin.com/in/jackson--ferguson/)
[![Email](https://img.shields.io/badge/Email-D14836?style=for-the-badge&logo=gmail&logoColor=white)](mailto:jackson.ferguson0@gmail.com)

[![Website](https://raw.githubusercontent.com/JacksonFergusonDev/JacksonFergusonDev.github.io/refs/heads/main/.github/assets/badge.svg)](https://jacksonferguson.me)

---

## 📄 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.
