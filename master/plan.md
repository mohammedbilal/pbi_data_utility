# PBI Test Utility — Implementation Plan

## Goals

1. Combine three standalone scripts into one unified application
2. Provide a React UI so non-technical users can run each tool without touching the CLI
3. Centralise environment/credential management — one place to switch between QA, UAT, etc.
4. Stream live output back to the browser so users can see progress event-by-event

---

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│  Browser (React / Vite)                                     │
│                                                             │
│  Header [logo · env dropdown · host badge]                  │
│  Tabs: Bonds | Loans | Securitized | Munis | Interest |     │
│        TIG Orders | CSV Upload | Email Compare | History | Settings │
│        (+ LGIM — specified 2026-12-16, not built; spec §22)        │
│                                                             │
│  Run tabs:                                                  │
│    Left — parameter form + Run/Stop buttons                 │
│    Right — live output: run-id + status chip + summary +    │
│            log viewer (SSE stream)                          │
│  History tab — table of past runs (re-run prefills params)  │
└───────────────────────┬─────────────────────────────────────┘
                        │ HTTP + SSE  (proxied via Vite → :8000)
┌───────────────────────┴─────────────────────────────────────┐
│  FastAPI backend  (:8000)                                   │
│                                                             │
│  /api/config           GET / PUT  environments.json         │
│  /api/bonds/run           POST → starts bonds engine thread  │
│  /api/bonds/stream/:id    GET  → SSE log stream              │
│  /api/bonds/stop/:id      POST → signals stop event          │
│  (same pattern for /api/loans, /api/securitized, /api/munis, │
│   /api/interest, /api/tig_orders, /api/csv_upload)           │
│  /api/csv_upload/run      POST (multipart) → file + params   │
│  /api/history             GET / POST  history.json           │
│  /api/compare/**          REST (no SSE) — scoring, calibration│
│                                                             │
│  engines/                                                   │
│    bonds_engine.py    (adapted deal_poster_url_auth_v3.py)  │
│    loans_engine.py    (adapted loan multi-module project)   │
│    securitized_engine.py (ABS — four-level tree, spec §20)  │
│    munis_engine.py    (Munis — spec §21)                    │
│    interest_engine.py (adapted capture_interest.py)         │
│    tig_engine.py      (TIG orders)                          │
│    csv_engine.py      (adapted csv_to_json_publisher_V4.py) │
│    url_utils.py       (host_name → URL, one place)          │
└─────────────────────────────────────────────────────────────┘
```

---

## Build Order

### Phase 1 — Backend skeleton

1. Create `C:\python\PBI_Test_Utility\` directory structure
2. Write `config_manager.py` — load/save `environments.json`
3. Write `run_manager.py` — track active runs (queue + stop event per run)
4. Write `main.py` — FastAPI app with CORS, mount routers
5. Write `routers/_shared.py` — reusable `start_tool_run`, `stream_tool_run`, `stop_tool_run`
6. Write `routers/bonds.py`, `routers/loans.py`, `routers/interest.py`, `routers/config_router.py`
7. Write `requirements.txt`
8. Create `.venv` and install deps

### Phase 2 — Engines

Each engine is a standalone function `run_<tool>(params, env, stop_event, log_queue)`.  
It puts `{"type": "log", "level": "...", "msg": "..."}` dicts into `log_queue` instead of printing.  
It checks `stop_event.is_set()` before each HTTP call and between delay sleeps.  
It puts `None` as a sentinel when done.

**Bonds engine** — adapted from `deal_poster_url_auth_v3.py`:
- Add login step (original used a hardcoded token)
- Make `RefData` take an explicit `ref_dir: Path` parameter
- Replace `print()` → `log_queue.put()`
- Replace `time.sleep()` → `_interruptible_sleep()` with stop event checks

**Loans engine** — inlined from all loan modules:
- Inline `DataGenerator`, auth, publish, deal_query into one file
- Same logging and stop-event pattern
- Dry-run support preserved

**Interest engine** — adapted from `capture_interest.py`:
- Extract all pure functions unchanged
- Add both `SESSION_AUTH_TOKEN` and `REFRESH_AUTH_TOKEN` extraction
- Replace `print()` → `log_queue.put()`
- Replace `time.sleep()` → `_interruptible_sleep()`

### Phase 3 — Frontend

1. `package.json` + `vite.config.js` — Vite + React, proxy `/api` → `localhost:8000`
2. `index.css` — Operator design system (dark, mono-forward), colour-coded log levels, toggle switches
3. `src/api.js` — thin fetch wrappers: `getConfig`, `saveConfig`, `startRun`, `startCsvRun` (multipart), `stopRun`, `createEventSource`, `getHistory`, `addHistory`
4. `src/hooks/useRunState.js` — shared hook: manages `running`, `logs`, `summary`, `error`, `runId`, `status`; opens/closes EventSource; fires `onFinish` to record history; accepts optional `startFn` override for non-JSON start calls
5. `src/components/Header.jsx` — logo mark + subtitle + environment dropdown + host badge
6. `src/components/LogViewer.jsx` — monospace terminal panel, auto-scrolls to bottom
7. `src/components/LiveOutput.jsx` — right-hand console card: run-id + status chip + summary stats + LogViewer
8. `src/tabs/BondsTab.jsx` — bonds parameter form (force-currency override + dry-run toggle)
9. `src/tabs/LoansTab.jsx` — loans parameter form (dry-run toggle, currency override; Delay / Deal-query-wait stacked vertically)
10. `src/tabs/InterestTab.jsx` — interest capture form (sizing rules, quantity ranges, strategy mode, dry-run toggle)
11. `src/tabs/CsvUploadTab.jsx` — CSV/Excel upload tab: drop zone, row range, delay, simulation/time-scale, dry-run; multipart POST
12. `src/tabs/HistoryTab.jsx` — run-history table; re-run (↻) prefills the tool's params
13. `src/tabs/SettingsTab.jsx` — environment CRUD, credentials, reference data paths
14. `src/App.jsx` — tab router, loads config on mount, persists env switch, wires re-run prefill + toast

### Phase 4 — Startup scripts

The original `start_backend.bat` / `start_frontend.bat` pair was replaced by a no-terminal launch flow driven from the project root:

- `Setup.bat` — one-time: creates `backend\.venv`, installs `requirements.txt`, runs `npm install`
- `Launch.vbs` — double-click entry point; runs `Start-App.ps1` hidden (no console)
- `Start-App.ps1` — starts uvicorn + Vite hidden, waits for both ports, opens the browser (see spec §12.1 for PATH/npm/IPv6 robustness guards)
- `Stop-App.vbs` — double-click to stop both servers

**macOS (added 2026-09-24)** — `Launch.command` / `Stop.command`, run by Finder in Terminal.
`Launch.command` is `Setup.bat` + `Launch.vbs` + `Start-App.ps1` in one file: a `.command`
window is visible, so first-run setup can show its progress and then launch. See spec §12.3.

**Docker (added 2026-09-24)** — `Dockerfile` + `docker-compose.yml`, one image and one port:
the frontend is built at image-build time and served by FastAPI, so there is no Vite and no
`/api` proxy. `docker-compose.dev.yml` adds backend `--reload`. See spec §12.4.

### Phase 5 — LGIM client: tranche status lifecycle (specified 2026-12-16, not started)

All four rounds of questions answered on 2026-12-16 (spec §22.12–§22.15). **Nothing blocks the
build.** The §22.7 research run (R10) only decides which fields carry values at each status, so
it can arrive while steps 2–7 are built. §22.16 has the detail.

**Built as slices S1–S7, one fresh chat each** (`start S<n>`). The slice definitions and the status
table are in `implementation.md` ("LGIM build — slices S1–S7"), and the protocol is in `CLAUDE.md`.
The steps below map onto them: 2 → S1, 3 → S2, 4–5 → S3, 6 → S4, 7 → S4 + S5, 8 → S6, 1 → S7.

1. **Data-by-status matrix, in parallel.** The user runs the §22.7 prompt and reviews the result;
   the agreed rules are recorded in §22.7. Until then, an insert populates every field.
2. **Reference data.** Build `backend/reference/lgim/`. The issuer pool (≈8,200) merges
   `master/US_UK_Listed_Companies.csv` with the filtered existing list, with no invented names
   (§22.6). Each issuer row carries its issuer-level fields; for BICS that is the **Equity** tree
   at all 4 levels, with L1 read off the company's `INDUSTRY`. The Bloomberg enums are extracted
   from the workbook.
3. **Engine: insert.** Extend the Bonds payload with 64 generated keys: the 63 fields plus a flat
   `CUSIP`, keyed by Genesis DB name, at any starting status. Dry-run first.
4. **Deal store.** `lgim_deals.json` in `STATE_DIR`: last-sent payload, `ISSUANCE_DATA_KEY` and
   status per tranche. Only deals in the store can be updated.
5. **Engine: update.** Re-send each tranche's stored payload with the new `TRANCHE_STATUS` and
   that stage's data, with the same status for the whole deal. A backward or repeated status
   warns and never blocks.
6. **Lookup.** The `REQ_DEAL_INFORMATION` client. It is read-only: it shows the platform's stage
   (from `DEAL_STATUS` + `BOOK_STATUS`) and is never needed to send anything.
7. **Router + tab + config.** The `lgim` credential set (`TRPUser`) and the LGIM environment in
   Settings.
8. **Live verification** on the LGIM host, then the CLAUDE.md gotchas.

---

## Key Design Decisions

### Credentials: two sets, not one

Bonds and loans authenticate as `RahulK`; interest capture authenticates as `TRPUser_QA`. This mirrors the existing script behaviour and is explicit in the Settings tab with two separate credential groups per environment.

### No `.env` file

The loans project originally used a `.env` file for secrets. The new utility stores everything in `environments.json` and exposes it through the Settings tab UI. This makes environment switching a one-click action rather than editing hidden files.

**Amended 2026-09-24:** still no `.env`, but `environments.json` is no longer *tracked*. It holds
credentials and is the one file everyone must edit, so a tracked copy meant secret churn plus a
permanent merge conflict. `environments.example.json` is tracked instead and seeds the real file
on first start. See spec §4.2.1.

### SSE over WebSockets

Server-Sent Events (one-way server→client stream) is sufficient for log streaming and simpler to implement than WebSockets. The browser's native `EventSource` API handles reconnection automatically.

### One run per tool at a time

Prevents accidental flooding of the test environment. Attempting to start a second run returns HTTP 409. The Stop button lets the user cancel mid-run cleanly.

### Interruptible sleep

`time.sleep(delay)` is replaced with a loop that sleeps 0.1s at a time and checks `stop_event.is_set()`. This ensures a Stop click is honoured within 0.1s rather than waiting for the full delay to expire.

### Absolute imports in backend

All backend files use absolute imports (e.g. `from engines.bonds_engine import run_bonds`) rather than relative imports. This allows `uvicorn main:app` to be run directly from the `backend/` directory without needing a parent package.

### Reference data stays in original locations

The bonds and loans reference CSV files remain in their original directories. The paths are configurable in the Settings tab. No data migration required.

**Superseded.** All four asset classes now ship their reference CSVs inside the repo at
`backend/reference/{bonds,loans,securitized,munis}/`, and the paths use the `{BACKEND_DIR}`
placeholder rather than absolute `C:\python\...` (2026-09-24), so one config file is correct on
every platform. The Settings tab still exposes them.

### Run history persisted server-side (added 2026-06-22)

The redesign added a History tab. History could live in browser `localStorage` (fastest, zero backend) or in a backend store (shared, durable). We chose a **backend JSON store** (`history.json` via `history_manager.py` + `/api/history`) so the QA team shares one history and records survive browser/cache resets. Records are still *written* from the frontend on run completion (the engine layer doesn't know the env name or a params summary); the backend only persists and prunes them. See spec §12.

### Form state persisted to localStorage (added 2026-06-26)

All four run-parameter tabs (Bonds, Loans, Interest, CSV Upload) save their field values to `localStorage` on every change and read them back on mount, between the history-prefill priority and the `environments.json` defaults priority. File selections on CSV Upload are not persisted (a `File` object is not serialisable).

### Re-run prefills, never auto-fires (added 2026-06-22)

The History ↻ action switches to the tool's tab and prefills the stored params but does **not** start the run — re-running posts real test data, so the user must click Run deliberately. (The prototype auto-fired.)

### Broker-email generation via Outlook COM (added 2026-07-21)

Bonds & Loans can render each generated deal as a broker-style email and send it to a Settings-configured recipient, to feed the Genesis email-parsing POC (see spec §17). Decisions:

- **Outlook Classic COM (`pywin32`) over SMTP.** The near-term workflow is "email lands in my inbox → I save the `.msg` and upload it", and there is no monitored mailbox yet. Sending through the user's logged-in Outlook profile needs no SMTP relay/allow-listing and produces a genuine Outlook message. COM is initialised per-thread since engines run on a background thread. Falls back to a skip-with-warning if Outlook/pywin32 is absent.
- **Three modes threaded through `params`** (`email_mode` = `off`/`both`/`email_only`, plus `email_format`). No new endpoints or router logic — email config is injected server-side in `_shared.py` from the top-level `email` block, exactly like `ref_dir`. `email_only` skips auth and POST.
- **Template library, one renderer per bank/desk format** (`email_builder.py`), because the POC samples vary widely by sender. Gap fields use fixed **boilerplate** and small **random pools** (per the user's choice). Multi-deal digest formats (bank calendars) are deferred.
- One email per **deal** (multi-tranche deals produce one email covering all tranches).

### Email comparison / LLM accuracy harness (specified 2026-08-06, not built)

The utility becomes the **source of ground truth** for the email-parsing agent: when it generates an email (§17) it also writes the *expected* database state for that email into its own mirror tables, so the rows the agent actually produced can be diffed against it and scored. See spec §18. Decisions:

- **Mirror the four app tables, keep the column names identical** — `util_issuance_deal`, `util_issuance_data`, `util_issuance`, `util_issuance_security`. Prefix (not a `_util` suffix) so they sort together, never match a `t_%` pattern used by app tooling, and diff column-for-column against `t_*` with no aliasing. Metadata rides in `util_`-prefixed extra columns (`util_run_id`, `util_source`, `util_match_key`, …).
- **One set of tables, three lanes** — `util_source` ∈ `expected` (utility) / `baseline` (current pipeline, the diagram's top lane) / `actual` (agent). Every comparison is then a self-join, and any pair can be scored by the same code.
> **Superseded 2026-08-07 (decision D9, spec §18.14).** The bullets below describe the design as
> built across sessions S1–S8. On seeing the finished tab the user's verdict was *"the entire design
> is a complete mess … I am not sure how to use it and it looks very complicated"*, and step 15 cuts
> it back to expected-vs-actual with one accuracy figure and a four-word verdict set. **Removed:**
> the baseline lane and three-way verdicts, the calibration / override / known-differences loop, LLM
> run metadata and the cost leaderboard, the relational assertions, and seven of the eight scores.
> What survives: capture, the field map, score-only-what-the-email-said, row matching, the
> normalizers, the read-only DB fetch and CSV import. The bullets are kept because each records
> *why* a piece existed, which is what makes it safe to delete — and because the failure is worth
> remembering: every addition was individually defensible and individually agreed, and the total was
> still unusable. An accuracy harness earns its complexity only when someone can read its output
> without being taught it.

- **All three lanes ship in v1.** The payoff is **three-way verdicts** — `AGENT_ERROR` (both references agree, the model is wrong) vs `CALIBRATION` (pipeline and agent agree, *our expectation* is wrong) vs `AGENT_BETTER`. Without the baseline every disagreement is an undifferentiated MISMATCH, and early on the wrong-expectation kind dominates, so the harness would read as model failure when it is really spec drift.
- **Same ticker in every lane; `datasource_id` does the separating.** A ticker identifies the issuer, so email and API POST must carry the *same* one — different tickers would be different issuers and misbehave in the app. Lanes are told apart by `datasource_id` (`LLM` = agent, `BBG` = current pipeline; confirmed the app does not overwrite it). Unique-per-run tickers still apply: one fresh ticker per run, shared by both lanes, so repeat runs of an issuer don't contaminate each other.
- **`t_issuance_data` is the scoring surface, by design.** Because it is append-only per update with a `datasource_id` on every row, both lanes stay attributable there even if the app associates the two ingests into one deal. That is not a compromise — it is the widest of the four tables and carries every field in the comparison map, so three-lane scoring and the whole calibration loop run on it with nothing omitted. `t_issuance` / `t_issuance_deal` / `t_issuance_security` hold current state and rollups, so a blended row belongs to neither lane; they are scored two-way from email-only runs, and blend detection restricts baseline scoring with a warning naming the excluded tables.
- **Association / merge testing is backlog.** Email first, *then* a `BBG` POST for the same deal, to check the app associates rather than duplicates (`deal_closest_match`), is its own scenario: sequenced emission with a wait, per-column merge-precedence expectations, and its own assertions (one `deal_id`, tranche count didn't double, both audit rows retained). v1 neither tests nor prevents association — blend detection keeps it from contaminating the numbers.
- **Calibration is a loop, not a report.** Each `CALIBRATION` finding is resolvable in the UI: *accept baseline* writes a reversible, audited override (`util_map_override`) so future expectations use the app's value, or *keep expectation* records a suspected app defect. The effective map = seed CSVs + active overrides, and re-scoring applies corrections to historical runs — so calibrating today improves yesterday's numbers instead of invalidating them.
- **Actual rows come from a read-only DB query in v1** (credentials are available): `SELECT` by ticker + ingest window, lanes assigned by `datasource_id`, bound parameters only, statement timeout and row cap, no write path. CSV import stays as the offline/hand-off route.
- **SQLite (`backend/expected/pbi_util.db`) as the system of record**, with an optional Postgres mirror. Capture needs no credentials and no network, so it works in `dry_run` / `email_only`, and the utility can never write to the environment under test. Actual rows come in either from a read-only Postgres connection or from a CSV upload in the same shape as the `Sample_issuance*.csv` exports.
- **Schema is data, not code** — the four `information_schema` exports (`*_fields_size.csv`) ship as reference data and drive DDL generation, column-length validation of generated values, and the comparison surface. The payload→column mapping lives in `field_map.csv` (tier + normalizer per column), so ABS/Munis are added by authoring rows, not by editing Python.
- **Score only what the email rendered.** Each renderer declares its rendered field set; the headline *extraction accuracy* is measured over that set, with a second *coverage accuracy* over everything the utility intended. The gap between them is a template bug, not a model failure.
- **Never simplify the email to make the diff easier.** Where the email states prose and the app stores a code (use-of-proceeds classification, splitting `Baa2/Stable` into rating + outlook), the translation *is* the capability under test. The templates keep their prose and the **expectation** holds the post-normalization value, with `vocab_map.csv` as the generated-text → expected-DB-value authority. (Decision D3 — reverses an earlier "restrict the pools" recommendation.)
- **Email-ingested rows are stamped `LLM`** — `datasource_id` / `deal_id_datasource` / `issuance_created_by`, which also filters match candidates.
- **Business-key row matching** (ISIN/CUSIP → ticker+currency+tenor → ticker+maturity+size), because the agent's rows carry app-assigned ids. A new "unique ticker per run" option on the Bonds tab makes this unambiguous.
- **`expected_writer.py` and `comparators.py` are pure** (no I/O), mirroring `email_builder.py`, so both are testable in dry run. Capture failures are logged as warnings and never fail a run.
- **LLM run metadata is first-class** (`util_llm_run`: provider / model / prompt version / method / tokens / cost / latency), entered manually or imported, so accuracy can be ranked against cost and latency across configurations.

- **Built across fresh chats, with the repo as the only shared state.** 11 steps grouped into 7 sessions (§18.16). Each build chat reads the spec, builds only its named steps, verifies them, flips the status rows, adds an `implementation.md` entry, and emits a completion report ending with a self-contained hand-off prompt for the next session (§18.17). Nothing relies on chat history, so a session can be re-run or picked up cold. Deviations must be written back into §18 in the same session — an unrecorded deviation silently breaks every later session that trusted the spec.

Build order, per-step definition of done, and decisions: spec §18.16, §18.17 and §18.14.

### Securitized (ABS) and Munis as the third and fourth asset classes (added 2026-08-13 / 2026-09-15)

Both are tree payloads posted as **one request per deal**, so neither needs the linkage query the
Loans multi-tranche flow does — but they are trees of different kinds, and the difference is the
design decision worth recording:

- **ABS** (spec §20) is `DETAILS → SERIES{} → TRANCHES{} → SECURITIES{}` with children as **maps
  keyed by `TEMP-<Level>-<n>`**, every child repeating its ancestors' ids. Its schema is **closed**
  (`additionalProperties: false`), which makes a wrong field name a hard NACK naming the property —
  turning the server into a field-name oracle. Sizes, credit enhancement, net proceeds and ratings
  are **derived, not randomised** (§20.6). Deal identity is `DEAL_TYPE`, not asset type (2026-09-09).
- **Munis** (spec §21) is `DETAILS → SERIES[] → TRANCHES[] → SECURITIES[]` — plain **arrays, no id
  fields at all**, and a `TRANCHE` is a *maturity on a serial ladder*, not a credit class. Its
  envelope differs too: `SESSION_AUTH_TOKEN` and a per-deal UUID `SOURCE_REF` go in the **body**.

The decision that shaped Munis most: **its reference data was derived by analysing data, not by
transcribing a drop-down.** The platform lookup defines only 4 vocabularies; everything else comes
from `master/MUNIS_DATA.csv` (95 deals / 237 series / 2,142 maturities), and every rule in §21.6
carries the count that establishes it. The organising rule is **issuer-dependence** — state,
sector, purpose, tax status, ratings, repayment source, enhancement and typical size are one
`issuers.csv` row, drawn **once per deal** and then read off, never re-drawn. Drawing those fields
independently is precisely the failure mode the tool exists to avoid.

Both ship a checked-in, seeded `_generate.py` that rebuilds the CSVs from the `master/` sources and
is **never called at runtime**; the engines themselves are deliberately *not* seeded.

### `host_name` carries the scheme (added 2026-09-24)

Six of the seven engines hardcoded `f"https://{host}"` — 13 sites — so running against a local dev
server meant editing Python. `interest_engine` had had the right answer since it was written, so
that function became `engines/url_utils.py` and every engine now uses it: an explicit scheme in
`host_name` wins, https is only the default. Chosen over adding a separate `scheme` config key,
because the scheme belongs *to* the host value and a second key can contradict the first. See
spec §4.1.1.

### Hot reload on by default (added 2026-09-24)

The frontend always had it (Vite HMR). The backend now launches with `uvicorn --reload` from both
launchers, with `PBI_NO_RELOAD=1` to opt out. Safe to make the default because uvicorn watches
`*.py` only, so the app's own writes — settings, history, the expectation DB — cannot bounce the
server mid-run. No new dependency: `watchfiles` ships with `uvicorn[standard]`. See spec §12.5.

### Cross-platform: Docker and macOS launchers (added 2026-09-24)

The app was Windows-only by *launcher*, not by architecture. Two routes now exist and they are
deliberately different: **Docker** is one image, one process, one port (frontend built at image
build, served by FastAPI — no Vite, no proxy), while **`Launch.command`** reproduces the Windows
two-server arrangement natively on macOS. Docker wins when the machine has no Python/Node; the
native launcher wins behind a corporate VPN, where the container's NAT bridge is the thing most
likely to fail. One feature does not survive containerisation: Outlook COM email *sending*. Its
existing `OutlookUnavailable` path already degrades to a warning, so no code changed for it.
See spec §12.3–12.4.

### LGIM client — insert, then update (specified 2026-12-16, not built)

LGIM is a second client on the same product. It brings the first requirement that this utility
talk to a deal **after** creating it; every tool so far is insert-only. Decided by the user (spec
§22.12–§22.13):

- **Its own tab, `LGIM`**, so the T. Rowe Bonds tab and its email/expectation paths stay untouched.
  No email generation and no compare for now.
- **Insert and update are the same event**, `EVENT_NEW_ISSUANCE_DATA`. The payload is the Bonds
  payload **plus** the new fields, keyed by the **Genesis DB column names**
  (`master/Genesis and BBG Field mapping.xlsx`). Every update carries the **full tranche**.
- **An update finds its tranche by re-sending the insert's `ISSUANCE_DATA_KEY`.** The user
  verified this in Postman. So the tool updates **only deals it created**; the platform ids
  (`ISSUANCE_KEY`, `DEAL_ID`) are never sent.
- **`TRANCHE_STATUS` carries the Bloomberg source status.** The platform derives the deal and book
  status.
  - Progress is forward, with an order inside a stage (`GUIDANCE` → `REVISED GUIDANCE` →
    `FINAL GUIDANCE`).
  - Steps can be skipped, and an insert can start at any status.
  - `IPT` / `NEW DEAL` share a position, and so do `FINAL GUIDANCE` / `FINAL SPREAD`.
  - One status applies to the whole deal.
  - A backward or repeated status **warns but is not blocked**.
- **`TRPUser` for everything**, on a **separate LGIM host** configured in Settings.
- **Value formats follow Bonds** where Bonds already has the field. Booleans are `TRUE`/`FALSE` and
  dates are epoch ms. Only Bloomberg's **Equity** fields are dropped (the 8 `ICB_*`).
  `CURRENT_TBOOK_SIZE` is paused. The 22 `DER_*` fields are derived by the app and never sent.
  The `SEC_*` security bundle is unchanged; flat `ISIN` / `FIGI` / `CUSIP` are added.
- **BICS comes from Bloomberg's Equity tree at all four levels.** It is the only tree that reaches
  level 4, and the client wants all four. A real corporate-bond feed would carry the Fixed-Income
  `3x` codes at L1/L2; that trade-off was accepted.
- **Issuers:** one per deal, ≈8,200 real US/UK names (the listed-companies file plus the filtered
  existing list), with no invented names.

Two design consequences, both proposals pending agreement:

- **A local deal store is required.** Updates resend the full tranche, but 34 of the 63 generated
  fields never come back from the lookup. The store also holds `ISSUANCE_DATA_KEY` (which the
  lookup does not return) and the position within a stage (which the platform cannot report).
  Without it, every update would re-draw the issuer's sector chain and ratings, which is the
  issuer-dependence failure §21 warns about.
- **The lookup becomes the platform's view, not a prerequisite.** The 8 stages map to 8 distinct
  `(deal status, book status)` pairs, so it reports the platform's stage exactly. That feeds the
  backward-move warning.

Round 4 (spec §22.15) settled the last details:
- On a `144A/Reg S` tranche, the flat `ISIN` / `FIGI` / `CUSIP` carry the **144A** security's
  values, and the registration booleans are sent flat.
- `REFIX_FREQ` is the Bloomberg code.
- `EXPECTED_PRICING_DATE` is the insert date, kept on updates.
- Reverse moves inside a shared position don't warn.

**No question is open.** Only the research run remains.

### Env switch persists (added 2026-06-22)

Switching environment in the header now writes `active` back to `environments.json` (`PUT /api/config`), so the selection survives a reload — previously it was local React state only.

---

## SSE Flow (detailed)

```
Frontend                           Backend
   |                                  |
   | POST /api/bonds/run {params}      |
   |--------------------------------->|
   |                                  | create run_id
   |                                  | start Thread(engine)
   | <-- {run_id}                      |
   |                                  |
   | GET /api/bonds/stream/{run_id}   |
   |--------------------------------->|
   |                                  | loop: q.get(timeout=0.5)
   | <-- data: {"type":"log",...}      |   engine puts log messages
   | <-- data: {"type":"ping"}        |   (timeout → ping)
   | <-- data: {"type":"log",...}      |
   | <-- data: {"type":"summary",...} |   engine puts summary
   | <-- data: {"type":"done"}        |   engine puts None sentinel
   |                                  |
   | [EventSource closes]             |
```

---

## File Map

Verified against the tree on 2026-09-24.

```
PBI_Test_Utility/
├── CLAUDE.md              <- guidance for Claude Code / contributors
├── Setup.bat              <- Windows: one-time setup (venv + pip + npm install)
├── Launch.vbs             <- Windows: double-click to start (hidden)
├── Start-App.ps1          <- Windows: launcher (uvicorn --reload + Vite)
├── Stop-App.vbs           <- Windows: double-click to stop
├── Launch.command         <- macOS: setup-if-needed + start + open browser   (2026-09-24)
├── Stop.command           <- macOS: stop both servers                        (2026-09-24)
├── Dockerfile             <- 2-stage build, one image, one port              (2026-09-24)
├── docker-compose.yml     <- :8000, ./data state mount, TZ
├── docker-compose.dev.yml <- override: mounts backend/, uvicorn --reload
├── .dockerignore
├── .gitattributes         <- LF for *.command/*.sh, CRLF for *.bat/*.ps1/*.vbs
├── data/                  <- Docker state mount (settings, history, expectation store)
├── master/
│   ├── spec.md            <- authoritative requirements
│   ├── plan.md            <- this file
│   ├── implementation.md  <- what was built, decisions, open items, dated changelog
│   ├── MUNIS_DATA.csv     <- munis source analysis (git-ignored; 95 deals / 2,142 maturities)
│   ├── Bloomberg Field Reference.xlsx <- LGIM: 72 Bloomberg fields, 4 tabs (spec §22.5)   (2026-12-16)
│   ├── sample_response.json <- LGIM: REQ_DEAL_INFORMATION sample reply (spec §22.4.2) (2026-12-16)
│   ├── Genesis and BBG Field mapping.xlsx <- LGIM: BBG field → Genesis DB name + level (§22.5) (2026-12-16)
│   ├── US_UK_Listed_Companies.csv <- LGIM: 7,416 US/GB listed issuers (§22.6)       (2026-12-16)
│   └── LIST_LOOKUP_TROWE-209_MUNIS_INSERT.csv  <- the 4 platform munis vocabularies (git-ignored)
├── backend/
│   ├── main.py                    <- routers + static mount of frontend/dist when present
│   ├── paths.py                   <- STATE_DIR = $PBI_STATE_DIR or backend/   (2026-09-24)
│   ├── config_manager.py          <- load/save, {BACKEND_DIR} resolution, first-run seeding
│   ├── run_manager.py
│   ├── history_manager.py         <- run-history JSON store (add/list + retention)
│   ├── expected_store.py          <- util_* mirror tables (SQLite) - DDL/insert/export
│   ├── comparators.py             <- normalizers, row matching, scoring
│   ├── db_reader.py               <- read-only Postgres fetch of the four app tables
│   ├── email_ingest.py            <- .msg/.eml/.html parsing for uploaded email sets (§19)
│   ├── label_form.py              <- labelling-form prefill (§19.23)
│   ├── environments.example.json  <- TRACKED template: no passwords, "Local" env (2026-09-24)
│   ├── environments.json          <- real settings - NOT tracked, seeded from the example
│   ├── history.json               <- persisted run records (created on first run)
│   ├── requirements.txt
│   ├── expected/                  <- pbi_util.db (created on first capture)
│   ├── reference/
│   │   ├── bonds/ · loans/
│   │   ├── securitized/           <- 10 CSVs + _generate.py (§20.5)
│   │   ├── munis/                 <- 7 CSVs + _generate.py (§21.5)
│   │   └── db_schema/             <- *_fields_size.csv + field_map.csv + vocab_map.csv
│   ├── engines/
│   │   ├── url_utils.py           <- host_name -> URL; the only place https is a default (2026-09-24)
│   │   ├── bonds_engine.py · loans_engine.py
│   │   ├── securitized_engine.py  <- ABS four-level tree (§20)
│   │   ├── munis_engine.py        <- Munis deal tree (§21)
│   │   ├── interest_engine.py · tig_engine.py · csv_engine.py
│   │   ├── email_builder.py       <- broker-email HTML renderers
│   │   ├── outlook_sender.py      <- Outlook COM send (Windows only; degrades to a warning)
│   │   ├── expected_writer.py     <- payload -> expected table rows (pure)
│   │   └── loan_utils/            <- cusip.py · dates.py
│   ├── routers/
│   │   ├── _shared.py · bonds.py · loans.py · securitized.py · munis.py
│   │   ├── interest.py · tig_orders.py · csv_upload.py
│   │   ├── config_router.py · history_router.py
│   │   └── compare_router.py      <- /api/compare (REST, no SSE)
│   └── tests/                     <- test_munis · test_abs_slice1 · test_abs_slice2
│       └── fixtures/                 test_email_ingest · test_label_form · test_upload_flow
└── frontend/
    ├── index.html · package.json · vite.config.js
    ├── dist/                      <- production build; served by FastAPI in Docker
    └── src/
        ├── main.jsx · App.jsx · index.css · api.js
        ├── hooks/useRunState.js
        ├── components/            <- Header · LogViewer · LiveOutput · LabelForm
        └── tabs/
            ├── BondsTab · LoansTab · SecuritizedTab · MunisTab
            ├── InterestTab · TigOrdersTab · CsvUploadTab
            └── EmailCompareTab · HistoryTab · SettingsTab
```

> **There is no `components/compare/` directory.** CLAUDE.md describes
> `CalibrationPanel.jsx` / `OverridesPanel.jsx` / `KnownDifferencesPanel.jsx` / `shared.js`; none of
> them exist in the tree, and nothing imports them. That is consistent with decision **D9**
> (2026-08-07, recorded above), which cut the calibration / override / known-differences loop —
> the CLAUDE.md text describing them was never rolled back. `EmailCompareTab.jsx` imports exactly
> one component, `../components/LabelForm.jsx`.

> `graphify-out/` (generated, ~2 MB, git-ignored) holds the knowledge graph. Refresh with
> `graphify update .` **from the repo root only** — from a subdirectory it silently rebuilds
> scoped to that subtree and discards the rest.
