# Due list + triage board + chart note — joint build spec

**App:** Donor Management Assistant (`~/workspace/novem-vitae-donor-mgmt/`)
**Status:** SPEC ONLY — no code changed, nothing pushed.
**Written:** December 2, 2026, for Angela Blue's decision.
**Grounded in:** `donor-management-guide.md` (approved Nov 23, 2026), `system-prompt.md` (20 rules + Angela's rulings), `static/index.html` (3,209 lines, read in full for this spec). All field names, function names, and record shapes below are real.

## Why these two features

Angela's product judgment, Dec 2, 2026: the app only earns its place if it **removes work**. A coordinator can already look at iTransplant and pull out paper guidelines. So every feature here must do one of two things:

1. **Watch the clock for the coordinator** (due-list + triage board), or
2. **Write what the coordinator would otherwise have to write by hand** (chart note).

The standing rule for both: **anything that makes the coordinator type the same number twice is dead weight.** Everything below derives from data already in the donor record — readings, interventions, echo state, recs. Nothing new to type except tapping "Done" and tapping the note button.

Design system throughout: Navy `#16233D`, Steely Blue `#5B7A99`, Sage Green `#7A8B7A`, Burnt Orange `#C65A2E` (CTA only), Mist `#F4F6F7`. New cards reuse the existing `.card`, `.rec-card`, `.echo-list`, and modal patterns — no new visual language.

## Current state the spec builds on (verified in code)

- **Donor record** (`newDonorRecord()`, `static/index.html` ~line 1931): `{id, optnId, colorIdx, coordinator, fields, checks, pressors, pmh, readings[], interventions[], recs[], recheckDue, recheckMins, echo:{solumedrol, t4, time, alerted, done, reechoDue}, flotrac, vent, closed, sharedCaseId, lastClose}`. Up to 5 donors, localStorage key `dm_donors_v2`.
- **Worksheet fields** (`DASH_FIELDS`): `d-optn, d-age, d-sex, d-height, d-weight, d-admit, d-admit-other, d-pmh-other, d-art-sbp, d-art-dbp, d-cuff-sbp, d-cuff-dbp, d-map-source, d-map, d-cvp, d-svv, d-hr, d-spo2, d-uo, d-lvef, d-sf, d-pao2, d-fio2, d-peep, d-tv, d-ph, d-paco2, d-na, d-k, d-lactate, d-glucose, d-rx`. There is **no temperature field, no Hb field, no Mg/PO₄/Ca field, no BUN/Cr field, no fluids-rate field**. The note (Feature 2) can only contain what these fields hold.
- **Readings** (`saveReading()`): snapshots `{ts, map, cvp, hr, spo2, uo, pf, na, k, lactate, drips}`, last 20 kept, each with a real timestamp. A reading also sets `d.recheckDue = now + recheckMins` (30 or 60 min, coordinator's choice).
- **Interventions** (`addIntervention()`): timestamped free text, plus 6 quick-add chips — `Fluid bolus given`, `Pressor started`, `Pressor titrated`, `Vent change`, `Labs drawn`, `Echo done`. Only the first four map to therapy types (`THERAPY_TYPES`).
- **Rec tracking** (`trackRecommendation`, `matchRecsOnIntervention`, `updateRecResponses`, `renderRecs`): Novi's ````rec` block (types `fluids` / `pressor_start` / `pressor_titrate` / `vent_change`) lands as a per-donor rec, `pending` until a matching intervention is logged → `followed`, with the response measured on the **next saved reading** (MAP ≥ +10, or P:F improved = worked). The coordinator alone can mark `changed`; dismissing marks `not_followed`. Recs stay on-device.
- **Echo card** (`renderEchoCard`): 5 items, computed states not checkboxes — full tank (CVP 4–12, from vitals), Solu-Medrol given, T4 given, heart has had time (both coordinator-tapped booleans), off all pressors (from the live drips list; vasopressin for DI does not count). When all 5 are met the **one-time** "Ready for ECHO" signal fires and never repeats. `ECHO done` checkbox closes the pathway; if LVEF < 55%, `e.reechoDue` is set to now + 12 h.
- **Organ board** (`updateDashboard` → `evalHeart` / `evalLungs` / `evalKidneys` / `evalLiver` / `evalElectrolytes`, stored in `lastEval`): each organ `cls` = `ok` / `bad` / `nodata`, status words exactly **"In range" / "Out of range" / "No data"**. All thresholds are guide thresholds (DMG scorecard §1, C2, C8).
- **Handoff** (`handoffData`, `handoffText`, `donorRecordForHandoff`): the handover payload today carries `optnId, fields, checks, coordinator, pressors, pmh, readings, interventions, recheckDue, recheckMins, closed, sharedCaseId, lastClose`. **It does NOT carry `recs`, `echo`, `flotrac`, or `vent`.** Pending recs, echo state, and the photo panels are lost on handover today. Both features below depend on fixing that (see §1.8 / build step 1).
- **Page structure:** single scrolling page, no tabs. Dashboard cards in order: framework answer-card (with the recheck chip), Donor profile, Patient & monitor (+ FloTrac and vent panels), Vitals/labs/vent, Readings over time, Organ balance board, ECHO readiness, What-if, What has been done (interventions), Recommendations (rec card), then Handoff / Close case buttons. Chat (Novi) sits below the dashboard. Responsive breakpoints already exist at 1024 px and 640 px.
- **Time format:** `fmtTime()` = 12-hour clock (`hour: '2-digit', minute: '2-digit'`); headers use `toLocaleString()`. The note reuses these, not a new format.
- **Pediatric:** `isPeds = age < 18` — the organ board already replaces adult evals with "Pediatric — see note" (guide §12: no standardized pediatric DMGs; adult targets do not apply).

---

# Feature 1 — Live due-list + multi-donor triage board

## 1.1 What the guide actually specifies (the due-item source table)

Every item below is derived from a stated guide threshold or interval. Anything the guide does **not** give a time or threshold for is **not** a due item — it is listed in §1.9 / Open Questions instead.

| # | Due item | Trigger / anchor | Due time | Guide source |
|---|---|---|---|---|
| D1 | Recheck after fluids / recheck MAP | Last saved reading (`d.recheckDue`) | `recheckDue` (30 or 60 min after the reading) | §3: reassess MAP, CVP, UO, lactate 30–60 min after a fluid challenge. Already implemented as the recheck chip. |
| D2 | ABG after a vent change | Last `Vent change` intervention | Intervention time + 30 min | §11 / Rule 17: repeat the ABG 30 min after any ventilator change. |
| D3 | Labs due (ABG, lactate, electrolytes, glucose) | Last `Labs drawn` intervention, **or** last saved reading containing any of Na / K / lactate / pH / PaO₂ / PaCO₂ / glucose — whichever is later | Anchor + 4 h **or** + 6 h (conflict — see Open Question 2) | §5 baseline cadence: Canadian q6h; Powner/BC q4h. §9: same split. |
| D4 | Re-echo due | `e.reechoDue` (set when echo done and EF < 55%) | Stored `reechoDue` (echo + 12 h) | Angela's ruling Dec 1, 2026 (§8): EF < 55% → wait 12 h and re-echo; consider redosing Solu-Medrol. Already implemented in the echo card. |
| D5 | Serial echo due | Last `Echo done` intervention | Echo time + 12 h (first re-echo window) and + 24 h (second window) | §7/§8: repeat echo at 12–24 h and again at 24–48 h. Anchored to the logged `Echo done` intervention because the app holds no echo-done timestamp elsewhere. |
| D6 | MAP > 95 sustained | Two consecutive saved readings ≥ 30 min apart, both MAP > 95 | At the second reading (condition met) | §6: treat hypertension only if MAP sustained above 95 mm Hg for 30 min after certification. Computed from `readings[]` timestamps — no live monitoring exists, so "sustained" means two spot readings. |
| D7 | Possible DI — check Na / osm | Latest reading: UO > 4 mL/kg/h (UO ÷ weight) **and** Na ≥ 145 | When the reading is saved | §10: DI = UO > 4 mL/kg/h with rising Na ≥ 145 and/or rising osm ≥ 300 and/or falling urine osm ≤ 200. UO alone > 4 mL/kg/h (without Na) is DUE SOON, not urgent — see §1.3. "Rising" needs two readings; with one reading, use Na ≥ 145 as the companion condition. |
| D8 | HRT consideration / escalate | LVEF < 45% entered (echo result) | When the LVEF is entered | §7: consider hormonal resuscitation when hemodynamically unstable or LVEF < 45% (Kotloff; ACC). Also Rule 14 escalation. This is a one-time line, not a recurring timer. |
| D9 | Echo pathway progress | Echo card state (5 items) | — (no due time; it is a status line) | §8 echo pathway (Angela, Dec 1). Shown as one line: "Echo pathway: 3 of 5 met" — the 5 items are **not** re-listed here (see §1.7). |
| D10 | Missing data (DMG unknowns) | Any DMG parameter with no value in `readVitals()` | — (no due time; it is a "need" line) | §1 scorecard + Rule 10/15: an unknown parameter names the missing value. Map: MAP, CVP/SVV, LVEF-or-SF, pH, P:F (needs PaO₂ + FiO₂), Na, glucose, UO (needs weight), pressor count. |
| D11 | Pending Novi recommendation | Any rec with status `pending` | Rec time (`r.at`) | Rec-card discipline. Shown as a linked line, **not** a second item for the same action (see §1.7). |

**Deliberately NOT due items in v1** (guide gives no anchor the app can compute — see Open Questions):
- Solu-Medrol redose at 24 h (§7: 15 mg/kg then q24h) — `echo.solumedrol` is a boolean with **no timestamp**.
- Hydrocortisone 50 mg q6h (§7, Canadian adjunct) — no timestamp of administration.
- GOLM free-water flush 300 cc q4h when Na > 155 (§9) — no logged "flush given" event.
- Electrolyte recheck timers (§9: K 2 h after final dose; Mg 6 h; PO₄/K/ionized Ca 6 h; ionized Ca 6 h) — no logged "replacement given" event.
- The 30-hour vs 48-hour procurement/recovery tension (§8) — the app holds no brain-death declaration time.
- Finger-stick glucose q2h (§11, Powner) — no logged event; cadence question for Angela.
- CBC q12h / BUN-Cr / LFTs / INR q12h (§5) — the app holds no fields for these, so it cannot tell whether they were done.

## 1.2 Due-item model — derived, not stored

**Principle:** due items are **computed** from the donor record on every render, never stored as a list. A stored list goes stale the moment a reading is saved; a computed list cannot lie about the current numbers.

```js
// Pure function — no DOM, no side effects. Testable in jsdom.
computeDueItems(donor, lastEval, now) -> [
  {
    id:        'd3',                 // stable key: kind + anchor (e.g. 'labs', 'abg-after-vent')
    kind:      'labs',               // recheck | abg | labs | reecho | echo | map-high | di | hrt | echo-path | missing | rec
    severity:  'urgent' | 'due-soon' | 'on-track' | 'missing',
    label:     'Labs due',           // short, plain words
    detail:    'Last labs 5 h 20 min ago',   // the evidence, with the anchor time
    dueAt:     1733…,               // ms epoch, or null for status/missing lines
    source:    'Guide §5',          // every item cites its guide section
    recId:     null,                // set when this line IS a pending rec (kind 'rec')
    action:    'done'               // every item has one action: Done
  }
]
```

**What is stored:** only dismissals. Add to the donor record:

```js
due: { dismissed: [ {kind, key, at} ] }   // key = the anchor the dismissal applies to, e.g. the reading ts or intervention ts
```

A dismissed item disappears from the list. **Re-appearance rule:** if the underlying condition still holds at the **next saved reading**, the item comes back — dismissing means "I saw it", not "it is fixed". If the condition cleared (new reading shows MAP 70, labs were drawn), the item is gone by derivation and the dismissal is moot. This mirrors the rec-card discipline (dismiss = "Not doing this" → `not_followed`).

**Anchors the computation may use** (all exist in the record today): `readings[].ts` + values; `interventions[].ts` + text (exact chip text only — **never parse free-text notes**); `d.recheckDue`; `e.reechoDue`; `e.done` + echo items; `d.recs[]` (pending only); `lastEval` statuses; `readVitals()` nulls. **Anchors it may NOT use:** worksheet field entry times (fields carry no timestamps), Novi's chat text (free text is not data), anything the coordinator typed into a free-text note.

## 1.3 Urgency levels and sorting

Derived from guide thresholds only — no invented cutoffs.

| Level | Colour | Meaning | Rule (adult; pediatric see §1.3 note) |
|---|---|---|---|
| **Urgent** | red | Act now | (a) Any DMG parameter currently out of range per `lastEval` (`cls === 'bad'`): MAP outside 60–110, P:F < 300, pH outside 7.3–7.5, Na > 155, glucose > 180, UO < 0.5 mL/kg/h, LVEF < 50% **and** SF < 30%. (b) Any timed item past its `dueAt` (recheck overdue, ABG overdue, labs overdue, re-echo overdue). (c) LVEF < 45% (HRT trigger / escalate, D8). (d) MAP > 95 sustained 30 min (D6). (e) Possible DI with Na ≥ 145 (D7). |
| **Due soon** | amber | Due within the window, or in the "treat" band | (a) Timed item due within 30 min (window — Open Question 10). (b) MAP 60–64 — "DMG-met but treat toward ≥ 65" (guide C2). (c) EF 45–54% — "DMG-not-met, HRT-trigger-not-met" (guide C8). (d) UO > 4 mL/kg/h without a Na to pair it with (possible DI, check Na). |
| **On track** | sage / green | In range, nothing due | No urgent or due-soon item; DMG parameters in range or unknown-but-not-due. |
| **Missing** | neutral grey | Data not entered | A DMG parameter with no value (D10). Shown in its own small group, never counted as urgent. |

**Pediatric note:** for `isPeds` (age < 18) the adult thresholds in the table above **do not apply** (guide §12). Pediatric due items in v1 are only: echo timing (D4/D5 — timing is not age-dependent), the recheck timer (D1), labs cadence (D3), and pending recs (D11). MAP/DI/HRT urgency for children is **not computed** — the triage row for a pediatric donor shows "Pediatric — adult thresholds do not apply" and lists only its timed items. (Open Question 9: which pediatric thresholds, if any, Angela wants computed.)

**Sorting — inside one donor's list:** Urgent first (most overdue first; out-of-range items ordered MAP → P:F → pH → Na → glucose → UO → cardiac), then Due soon (earliest `dueAt` first), then Missing (DMG parameter order §1: 1–9).

**Sorting — triage board rows:** donors with any Urgent item first (most urgent items first, tie-break earliest `dueAt`), then donors with Due soon only (earliest `dueAt` first), then On track, then donors with no data at all. A closed donor (`d.closed`) is shown last, greyed, with "Closed" — it never sorts to the top.

## 1.4 Where it lives + layout

**Dec 2, 2026 change (Angela): the due-list moved to its own "To-do" tab.** Tabs are now Dashboard / Brain-death review / To-do, following the existing `switchTab()` pattern. The triage board stays pinned at the top of the dashboard; only the detailed list moved.

- **Triage board card — pinned at the very top of `#dashboard`, directly above the donor chips (`#donor-bar`).** It is the first thing on the page: the coordinator sees all donors before drilling into one. One row per donor (up to 5): donor colour dot + `OPTN 123456` (or `Donor 2` when no OPTN ID), worst-status word (Urgent / Due soon / On track / No data / Closed), counts (`2 urgent · 1 due soon`), the single most urgent item's label + due/overdue time, and the next due item if one exists. **Tapping a row calls `switchDonor(id)`** — the same function the donor chips use.
- **Due-list card — on the To-do tab (`#todo-tab`), not the dashboard.** Title: "What's due". It shows the active donor's items only, in the §1.3 order, each row: severity mark, label, detail (the evidence + anchor time), due/overdue time in bold, one **Done** button. Pending recs appear here as linked lines (see §1.7), not in a second list. A muted line above the card names the active donor (colour dot + OPTN ID) so it is always clear whose list this is. The "View rec" link switches back to the Dashboard tab first, because the rec card lives there.
- **Alerts: CANCELLED Dec 2, 2026 (Angela).** No sound, no banner, no badge, no silence control. The To-do tab is the only reminder — the list is always there when the coordinator opens the tab. Do not re-add alerts without her explicit say-so.
- **Phone (≤ 640 px):** both cards full-width, stacked list, one item per row, minimum 44 px tap targets, Done button full-width on its own line under the item text. Reuses the existing 640 px breakpoint rules (`.card{padding:14px}` etc.).
- **Tablet (641–1024 px):** triage board as a compact table (one row per donor); due-list as a single-column list (same as phone — the list is a to-do list, not a grid).
- **Laptop (> 1024 px):** same as tablet; the page keeps its existing max-width container. No side-by-side layout — the due-list is read top-to-bottom while working a donor, and side-by-side would split attention.

## 1.5 Update triggers

- **On every `updateDashboard()`** — which already runs on every field input, donor switch, photo apply, and rec event. `renderDueList()` and `renderTriage()` are called from `updateDashboard()` alongside the existing `renderEchoCard()` / `renderOrgan()` calls.
- **On `saveReading()`** — which today does *not* call `updateDashboard()` (it calls `renderReadings()`, `updateRecResponses()`, `updateRecheckChip()`). Add `renderDueList()` + `renderTriage()` there so a saved reading refreshes due times immediately.
- **A 60-second interval timer** that calls `renderDueList()` + `renderTriage()` only — **not** `updateDashboard()` (which would re-save and re-render everything). Countdown text ("due in 12 min" → "due in 11 min") goes stale otherwise; the recheck chip has the same need and the same timer covers both.
- **On intervention log** (`addIntervention`) — a logged `Labs drawn` / `Vent change` / `Echo done` changes anchors, so the due-list re-renders. `addIntervention` already calls `renderInterventions()`; add the two render calls there too.

## 1.6 Dismiss / complete

- **One button per item: "Done".** Tapping it records `{kind, key, at}` in `d.due.dismissed` and re-renders. It does **not** log an intervention — the button means "I saw this / I am handling it", and logging an action the coordinator did not do would be a false record.
- **Completion by action:** when the coordinator does the thing, the item clears by derivation — saving a reading clears the recheck item; logging `Labs drawn` clears the labs item; logging `Vent change` restarts the 30-minute ABG clock; entering an LVEF ≥ 55% clears the re-echo item (the echo card already clears `e.reechoDue` in that case).
- **Re-appearance:** per §1.2 — a dismissed item comes back at the next saved reading if the condition still holds.

## 1.7 Interaction with rec tracking and the echo signal — no duplicates

**One source of truth per action.** The rule, applied in `computeDueItems`:

1. **Pending rec wins.** If a rec with status `pending` exists for the same action, the due-list shows **one** line and it is the rec's line: `Novi: <rec.text> — pending since HH:MM (target <rec.target>)`, with the rec's own Followed/Changed/Not-doing-this actions (the rec card's buttons — the due-list line links to it, it does not duplicate the buttons). No parallel due item is generated for that action. When the rec is Followed, Changed, or Not followed, the linked line resolves with it.
   - Mapping: `fluids` rec ↔ fluid/recheck items; `pressor_start` / `pressor_titrate` rec ↔ pressor items; `vent_change` rec ↔ vent items. The ABG-after-vent-change item (D2) only starts once the vent change is **followed** (intervention logged), so it never duplicates a pending vent rec.
2. **Echo signal stays the only echo alert.** The due-list shows **one** echo line (D9): `Echo pathway: 3 of 5 met`, or `Ready for ECHO — get it as soon as possible` when the one-time signal has fired, or `Re-echo due HH:MM` when `e.reechoDue` is set. It never re-lists the 5 pathway items — those live on the echo card and nowhere else.
3. **The recheck chip stays** in the answer-card (it is a countdown display, not a reminder). The due-list does **not** add a second "recheck due" line while the chip is counting down; the recheck appears in the due-list only when it is **overdue** (D1, severity urgent). Overdue state shown in two places is display, not a second reminder — the action (save a reading) is the same in both.

## 1.8 Data-model changes + handover dependency

**Build step 1 (before either feature can ship):**

```js
// newDonorRecord(): add
due: { dismissed: [] }

// donorRecordForHandoff(d): add — the receiving coordinator needs the same
// state the due-list and the note derive from, or both features go blank
// on handover:
recs: d.recs || [],
echo: d.echo || null,
due: d.due || { dismissed: [] },
flotrac: d.flotrac || null,
vent: d.vent || null
```

Rationale: the due-list and the chart note are **derived** from the record. Today the handover drops `recs`, `echo`, `flotrac`, and `vent`, so a handed-over donor would arrive with no pending recs, no echo pathway state, and no photo vent/FloTrac values. The payloads carry no identifiers beyond what handover already carries (OPTN ID, coordinator, clinical values for one donor, to the oncoming coordinator) — nothing here goes to the learning loop, which stays de-identified and opt-in only. Confirm with Angela (Open Question 18) that the oncoming coordinator seeing pending recs is intended — it is the point of a handover, but she decides.

---

# Feature 2 — Auto-generated iTransplant-ready chart note

## 2.1 Purpose + hard rules

A paste-ready donor summary the coordinator copies into iTransplant **instead of writing the flowsheet by hand**. It is the second half of the "removes work" test: the due-list watches the clock; the note writes the chart.

**Hard rules (non-negotiable, and the tests enforce them):**

1. **Only values actually entered or photo-read into the app.** Anything missing shows as **"not entered"** — never invented, never estimated, never interpolated, never carried forward from an earlier donor, never guessed from the chat.
2. **It is a summary, not a recommendation.** No "consider", "should", "give", "start", "recommend" in the body. Recommendations stay in Novi's chat and the rec card, under the ````rec` block discipline. The note contains no advice at all.
3. **No values mined from Novi's chat.** Chat text is free text, not data. The note reads `readVitals()`, `readings[]`, `interventions[]`, `pressors[]`, `d.vent` / `d.flotrac`, `lastEval`, `d.recs[]`, and the echo state — nothing else.
4. **Generated on demand, not automatically.** The coordinator taps the button when they want the snapshot. No background regeneration, no auto-save of the note.
5. **Local only.** The note is never uploaded, never added to the share-case payload, never sent anywhere by the app. Copy / Download are the only exits.
6. **Partial is honest.** The app does not track temperature, CBC, coagulation, Mg/PO₄/Ca, BUN/Cr, or LFTs. The note says so in a "Not recorded in this app" section (see §2.2.10) instead of pretending to be complete.

## 2.2 Sections (exact) + field mapping

Order is fixed. Every line is `Label: value unit`. Times use `fmtTime()` (12-hour, same as the interventions list); the header time uses `toLocaleString()` (same as the handoff). Statuses use the organ-board words: **In range / Out of range / No data**. Derived values are labelled **(calculated)**.

### 2.2.1 Header
```
DONOR MANAGEMENT NOTE — Donor Management Assistant (Novem Vitae)
Donor OPTN ID: 123456
Generated: 12/2/2026, 2:41 PM
Coordinator: Angela Blue
```
OPTN ID from `d.optnId`; coordinator from `d.coordinator`. No donor colour (app-internal, iTransplant does not need it). No patient name, no hospital, no date of birth — the app does not hold them.

### 2.2.2 Donor
```
Donor: 54-year-old male, 80 kg, 178 cm. IBW 75.9 kg (calculated). PBW 75.9 kg (calculated).
Admission reason: Stroke (as entered)
PMH: Hypertension, Diabetes
```
From `d-age, d-sex, d-weight, d-height` + `profile()` (IBW/PBW); `d-admit` / `d-admit-other`; `pmh[]` + `d-pmh-other`. Missing fields → `not entered` on that line (e.g. `Weight: not entered`).

### 2.2.3 Vitals — latest
```
Vitals (latest saved reading 2:30 PM; worksheet values if no reading saved):
MAP: 58 mmHg (art line)
Art line BP: 88/43 mmHg
CVP: 3 mmHg
Heart rate: 118 bpm
SpO2: 96%
Urine output: 24 mL/h (0.3 mL/kg/h, calculated)
```
From `readVitals()` + the last entry of `readings[]` (for the "latest saved reading" timestamp). MAP source is shown in parentheses — `(art line)` / `(cuff)` / `(direct)` — from `v.mapUsed`. **Cuff BP is shown only when there is no arterial-line reading** — the same rule as the monitor (`showCuff` in `updateDashboard()`, Angela Dec 2: cuff BP is only needed when the A-line isn't working or there is no A-line). Each missing value → `not entered`.

### 2.2.4 Ventilation
```
Ventilation:
FiO2: 40%
PEEP: 8 cm H2O
Tidal volume: 500 mL (6.6 mL/kg PBW, calculated)
PaO2: 120 mmHg
PaCO2: 40 mmHg
pH: 7.38
P:F ratio: 300 (calculated)
From ventilator photo 2:15 PM: Mode AC/VC, Peak pressure 24 cm H2O, Plateau pressure 19 cm H2O, Mean airway pressure 12 cm H2O, Set rate 14/min, Total rate 14/min, Minute volume 7.0 L/min, EtCO2 38 mmHg, I:E 1:2. Static compliance 45 mL/cmH2O (calculated).
```
Worksheet numbers first (`d-fio2, d-peep, d-tv, d-pao2, d-paco2, d-ph`, P:F from `pao2 ÷ fio2`). Photo numbers second, **labelled with their source and time** (`d.vent.values` + `d.vent.at`, from `VENT_CELLS`: mode, fio2, peep, tv, tvSet, rrSet, rrTotal, ppeak, pplat, pmean, minuteVolume, etco2, ieRatio, spo2) — only the cells the photo actually read; a cell the photo did not show is omitted from the note, not guessed. Static compliance from `ventCompliance()` (TV ÷ (plateau − PEEP)) where plateau and PEEP are present. If no ventilator photo has been applied, the photo line is omitted entirely.

### 2.2.5 Drips
```
Drips:
Neo-Synephrine 40 mcg/min
Vasopressin 2.0 U/h (DI)
```
From `pressors[]` via `pressorDoseText()`, in the order entered (Angela's order is the entry order). Vasopressin is annotated **(DI)** — in this practice vasopressin is DI-only, never for BP support (Angela, Dec 1, 2026), so the annotation states practice, not an invented indication. **Fluids rate is not in the record** (no fluids-rate worksheet field) — fluids appear only as logged interventions in §2.2.7, not as a rate here. (Open Question 15: add a fluids-rate field?)

### 2.2.6 Labs
```
Labs:
pH: 7.38
Sodium: 150 mEq/L
Potassium: 4.1 mEq/L
Lactate: 2.8 mmol/L
Glucose: 140 mg/dL
Last labs drawn: 1:45 PM (logged)
```
From `d-ph, d-na, d-k, d-lactate, d-glucose`. "Last labs drawn" from the most recent `Labs drawn` intervention (timestamp only — the chip carries no values). Missing → `not entered`.

### 2.2.7 Interventions + responses
```
What has been done:
2:10 PM — Fluid bolus given: LR 500 mL given
2:25 PM — Pressor titrated: Neo-Synephrine 20 to 40 mcg/min. Response: MAP 58 → 68, worked.
```
From `d.interventions[]` (timestamp + text, newest last — chronological, as written in a chart). Where an intervention matched a followed rec, append the measured response from `r.response`, in the exact wording `renderRecs()` already uses: `MAP <before> → <after>` / `P:F <before> → <after>`, then `worked` / `no clear response yet` / `no numbers to judge yet`. Only interventions with a matched rec get a response line — the note never judges an unmatched intervention.

### 2.2.8 Echo
```
Echo:
Echo pathway: 4 of 5 met — Full tank met, Solu-Medrol given met, T4 given met, Heart has had time pending, Off all pressors pending (Neo-Synephrine 40 mcg/min still running).
Echo done: Yes. LVEF 50%, shortening fraction 32%.
Re-echo due: 12/3/2026, 2:00 AM.
```
From the echo-card state (`renderEchoCard` logic): the 5 items with their met/pending state, `e.done`, `v.lvef` / `v.sf`, `e.reechoDue`. If the echo has not been done: `Echo done: No. LVEF: not entered.` If the signal fired: `Ready for ECHO signal fired at <time>` — the signal time is `e.alerted` (boolean today; the note states it fired without a time unless a timestamp is added — Open Question: add `e.alertedAt`?).

### 2.2.9 Pending / outstanding
```
Pending / outstanding:
- Novi recommendation pending since 2:05 PM: Give 500 mL/hr LR (target MAP ≥65).
- Recheck due: recheck MAP (due 2:30 PM).
- Out of range: Heart — MAP outside DMG range 60–110; Lungs — P:F below 300.
- Not entered: pH (DMG #4), glucose (DMG #7).
```
From pending `d.recs[]` (text + `r.at` + `r.target`); `d.recheckDue` when overdue; `lastEval` entries with `cls === 'bad'` (organ + status line); DMG parameters with no value (D10). This is the block that makes the note useful in iTransplant — it is what is still open, not just what was done. It mirrors `handoffData().outstanding` but with the detail (which parameter, which value) instead of just the organ name.

### 2.2.10 Not recorded in this app
```
Not recorded in this app: temperature, CBC / haemoglobin, coagulation (INR/PTT), magnesium, phosphate, ionised calcium, BUN / creatinine, liver function. See iTransplant / hospital record.
```
A fixed line. It is what keeps the note honest: the note is a summary of what the app holds, not a complete flowsheet.

### 2.2.11 Footer
```
Summary of values entered in the Donor Management Assistant — not orders. Confirm everything with the AOC / medical director. Generated 12/2/2026, 2:41 PM.
```
Fixed wording. (Note the difference from the handoff footer: the handoff says "Recommendation language only — not orders" because the handoff *contains* Novi's recommendations. The note contains none, so it says "Summary of values … — not orders.")

## 2.3 Worked example (sim donor — guide Example 1)

The donor in the guide's worked Example 1 (54-year-old man, 80 kg, brain-dead) with the values from the app's own sim screens. Values the example does not provide show as `not entered` — that is the no-invention rule demonstrated, not a gap in the example.

```
DONOR MANAGEMENT NOTE — Donor Management Assistant (Novem Vitae)
Donor OPTN ID: 123456
Generated: 12/2/2026, 2:41 PM
Coordinator: Angela Blue

Donor: 54-year-old male, 80 kg, 178 cm. IBW 75.9 kg (calculated). PBW 75.9 kg (calculated).
Admission reason: not entered
PMH: not entered

Vitals (latest saved reading 2:30 PM):
MAP: 58 mmHg (art line)
Art line BP: 88/43 mmHg
CVP: 3 mmHg
Heart rate: 118 bpm
SpO2: 96%
Urine output: 24 mL/h (0.3 mL/kg/h, calculated)

Ventilation:
FiO2: 40%
PEEP: 8 cm H2O
Tidal volume: 500 mL (6.6 mL/kg PBW, calculated)
PaO2: not entered
PaCO2: not entered
pH: not entered
P:F ratio: not entered
From ventilator photo 2:15 PM: Mode AC/VC, Peak pressure 24 cm H2O, Plateau pressure 19 cm H2O, Minute volume 7.0 L/min, EtCO2 38 mmHg, I:E 1:2. Static compliance 45 mL/cmH2O (calculated).

Drips:
Neo-Synephrine 40 mcg/min

Labs:
pH: not entered
Sodium: not entered
Potassium: not entered
Lactate: 2.8 mmol/L
Glucose: not entered
Last labs drawn: not logged

What has been done:
2:10 PM — Fluid bolus given: LR 500 mL given

Echo:
Echo pathway: 1 of 5 met — Full tank pending (CVP 3), Solu-Medrol given pending, T4 given pending, Heart has had time pending, Off all pressors pending (Neo-Synephrine 40 mcg/min still running).
Echo done: No. LVEF: not entered.

Pending / outstanding:
- Recheck due: recheck MAP (due 2:30 PM).
- Out of range: Heart — MAP outside DMG range 60–110.
- Not entered: pH (DMG #4), PaO2 (DMG #5), sodium (DMG #6), glucose (DMG #7).

Not recorded in this app: temperature, CBC / haemoglobin, coagulation (INR/PTT), magnesium, phosphate, ionised calcium, BUN / creatinine, liver function. See iTransplant / hospital record.

Summary of values entered in the Donor Management Assistant — not orders. Confirm everything with the AOC / medical director. Generated 12/2/2026, 2:41 PM.
```

## 2.4 Placement + refresh + handoff

- **Button:** `📋 Chart note`, in the same button row as `📋 Handoff report` / `Close case` (`static/index.html` ~line 836). Burnt Orange is CTA-only in the design system — the button is `btn-secondary` like Handoff, not a primary CTA, because generating a note is a routine action, not the app's one call-to-action.
- **Modal:** patterned on the handoff modal (`#d-handoff-modal`): header `Donor management note`, body a `<pre>` with the plain-text note (monospace, wraps), footer with **Copy text** (reuses `copyTextFallback()`), **Download** (`.txt` file, same Blob pattern as the handoff download, filename `chart-note-OPTN-<id>-<date>.txt`), **Close**. No Email button in v1 (Open Question 14).
- **Refresh:** `buildChartNote()` runs fresh every time the modal opens. No caching, no stored copy of the note. If the coordinator changes a value and reopens the modal, the note reflects the new value.
- **Handoff:** the note does **not** travel as a separate payload — it is derived, so the receiving coordinator regenerates it from the imported record. This is why build step 1 (§1.8) matters: without `recs` / `echo` / `flotrac` / `vent` in the handover payload, the regenerated note on the receiving device would be missing the pending-recs section, the echo section, and the photo vent numbers.
- **Plain text that pastes cleanly:** no markdown, no HTML entities, no tables. Line breaks only. Units written out where a symbol would not survive a paste (`cm H2O`, not `cm H₂O`; `SpO2`, not `SpO₂` — the note is for iTransplant's text fields, and subscript characters are the first thing to corrupt). Section headings in plain caps. This is a deliberate break from the app's on-screen typography.

## 2.5 What the note must NOT do

- No recommendations, no "consider / should / give / start / recommend" in the body. (The test plan checks this by word list.)
- No values from Novi's chat, no values from free-text intervention notes (a note saying "LR 500 mL given" is quoted as the intervention text, but its numbers are never parsed into a value field).
- No estimates, no interpolation between readings, no "trending" language — except the factual "since last reading" comparison, which is only included when two saved readings exist and uses the same logic as the readings table's "what changed" line (`MAP 62 → 58 since 2:00 PM` — a fact from two timestamps, not a judgement).
- No identifiers beyond OPTN ID and coordinator name.
- Never uploaded or shared. Not in the share-case payload. Not in the handover payload as a separate item (it is regenerated).
- It does not replace the handoff. The handoff is for the oncoming coordinator (organ board, trend, outstanding, with the app link). The note is for iTransplant (a chart record). Same data, different audience, different wording — the note has no recommendations and no app link.

---

# Open questions for Angela

Clinical thresholds and timing the guide does not settle — the build cannot decide these. Numbered so she can answer by number.

1. **Low MAP — DECIDED Dec 2 (Angela): MAP < 50 = URGENT; MAP 50–60 = needs attention (due-soon tier, not dire); MAP > 60 = on track.** Replaces the below-65 framework entirely. Duration: single reading under 50 = urgent right away (Phae's default — a crashing donor should not wait for a second reading; Angela to correct if she wants a sustained window).
2. **Labs cadence — DECIDED Dec 2 (Angela): q6h.** The q12h CBC / BUN-Cr / LFTs / INR set: "Not recorded" line only, not a due item (Phae's default — the q6h labs item covers the draw; Angela to correct if she wants it as its own due item).
3. **Finger-stick glucose q2h (Powner)? — DECIDED Dec 2 (Angela): leave glucose inside the labs item.** No separate q2h glucose due item.
4. **Solu-Medrol redose — DECIDED Dec 2 (Angela): yes, add the timestamp — with a D/C option.** The 24 h redose timer is derivable from the timestamp, and the coordinator can discontinue (D/C) the timer when it no longer applies.
5. **Hydrocortisone 50 mg q6h (Canadian adjunct)? — DECIDED Dec 2 (Angela): yes, same as Q4 — timestamp with a D/C option.**
6. **GOLM free-water flush 300 cc q4h when Na > 155? — DECIDED Dec 2 (Angela): yes, add the quick-add "flush given" chip — with a D/C option on the timer.**
7. **Electrolyte recheck timers (K 2 h, Mg 6 h, PO₄ 6 h, ionised Ca 6 h after the dose)? — DECIDED Dec 2 (Angela): yes, add quick-add chips for electrolyte replacement — with a D/C option on each timer.**
8. **Brain-death declaration time — DECIDED Dec 2 (Angela): yes, add the declaration date/time field to the donor profile.** Also see Section 3 (BD review tab).
9. **Pediatric triage — DECIDED Dec 2 (Angela): timing-only for children.** v1 computes only echo timing, recheck, labs cadence, and pending recs for children. No adult thresholds applied; MAP 5th-percentile floor and DI definition NOT computed. (Angela said "yes on kids" to the timing-only proposal — confirm if she meant the thresholds instead.)
10. **"Due soon" window — DECIDED Dec 2 (Angela): within the hour (60 minutes).**
11. **Dismissed item re-appears — DECIDED Dec 2 (Angela): yes.** A dismissed item re-appears at the next saved reading if the condition persists ("I saw it" is not "it's fixed").
12. **HRT "consider" line — DECIDED Dec 2 (Angela): wording approved.** EF < 45% line shows as urgent with "consider hormonal resuscitation — discuss with the AOC / medical director".
13. **Note times — DECIDED Dec 2 (Angela): 12-hour clock.** The note uses 12-hour times like the app.
14. **Email button for the note — DECIDED Dec 2 (Angela): yes, add it.** Email button on the note like the handoff has (mailto).
15. **New worksheet fields — DECIDED Dec 2 (Angela): temperature yes; haemoglobin and fluids rate no.** Temperature field is required for the BD tab (temp < 36°C check) and the core-temp q4h cadence. Hb and fluids rate are not needed — they stay on the note's "Not recorded in this app" line.
16. **Vasopressin "(DI)" annotation — DECIDED Dec 2 (Angela): yes.** Vasopressin is for DI only in this practice; the note annotates it "(DI)".
17. **Donor colour in the note — DECIDED Dec 2 (Angela): yes, with the OPTN number.** The note header shows the donor's color band and OPTN ID. The per-donor color coding stays with each donor — stable across the app and the note (green/blue/purple/orange/teal assignment does not change). Reverses the spec's original "no colour" proposal.
18. **Handover payload — DECIDED Dec 2 (Angela): yes, add `recs`, `echo`, `due`, `flotrac`, `vent`.** The oncoming coordinator sees pending recs and the echo pathway state.
19. **Echo "Ready" signal time — DECIDED Dec 2 (Angela): yes, add `e.alertedAt`.** The note states when the signal fired.

# 3. Brain-death declaration review tab (added Dec 2, Angela)

A separate tab for reviewing the brain-death declaration — kept off the main dashboard so the page does not get busier. The coordinator reviews the BD note here; Novi signals if something is off.

## 3.1 What the agent checks (computed from the record, surfaced as flags)

- **Core temperature below 36°C at any point in the last 24 hours** — flags as a confounder (the exam requires normothermia).
- **Paralytic timing** — flags if a paralytic was given within a window that could interfere with the exam (window TBD — open question).
- **Required neuro exam findings** — each component shown as present / absent / not recorded: pupils, cough, gag, apnea test (ventilator overbreathing), motor response to pain (withdrawal), cold calorics (oculovestibular reflex).
- **Declaration time** (the Q8 field) — shown with the 30-hour vs 48-hour timing tension surfaced.

## 3.2 Data needed (new fields)

- Declaration date/time (Q8 — decided yes).
- Temperature history — ties to Q15: a temperature field is now required for this tab (core temp q4h cadence, §5).
- Paralytic administration log (drug + time given).
- Neuro exam component fields — one per component (present / absent / not recorded + time).

## 3.3 Placement + scope

- Separate tab, not on the main dashboard page. No due-list items from this tab in v1 (review only).
- The BD note itself lives in iTransplant — the app cannot read it. Open question whether the coordinator pastes the note in for Novi to review, or the tab is a checklist the coordinator fills in against the iTransplant note.

## 3.4 Open questions (BD tab)

- Paralytic clearance window — which drugs, how many hours before the exam is valid.
- Which temperature source counts (core vs other).
- Whether "absent" vs "not recorded" matters differently for each exam component.
- Whether a confounder flag should also raise a due-list item, or stay review-only.
- Paste-the-note vs checklist (see 3.3).

---

# Test plan (jsdom)

Follow the existing suite pattern: suites live in `/tmp/dm-test` (never in the repo), `jsdom` from `/tmp/dm-test/node_modules/jsdom` (reinstall fresh if `/tmp` was wiped: `mkdir -p /tmp/dm-test && cd /tmp/dm-test && npm init -y && npm install jsdom`), seed `localStorage.setItem('dm_token','test')` in `beforeParse`, stub `window.fetch`, polyfill `scrollIntoView`, drive via `window.eval`, end scripts with `process.exit(0)`. Run **all** existing suites after the change and report the new total. Baseline at spec time: the old 442-check suite was lost when `/tmp` was wiped; the DM fixes build (Jack's Dec 2 list, deployed live Dec 2 ~12:53 PM MST, commit fdbdfa2) rebuilt a fresh suite at **94 checks, 0 failures** — re-verify at build time, since the baseline may have moved again.

## Due-list logic (pure `computeDueItems` — no DOM needed for most of these)

1. MAP 58, CVP 3, no reading saved → urgent item "MAP outside DMG range" present; MAP 62 → due-soon ("DMG-met but treat toward ≥ 65"); MAP 70 → no MAP item.
2. `recheckDue` in the past → urgent "Recheck due"; `recheckDue` 10 min away → not in the list (chip shows the countdown); `recheckDue` 45 min away → not in the list.
3. `Vent change` intervention logged 40 min ago, no reading with pH since → urgent "ABG due (30 min after vent change)"; reading with pH saved after the vent change → item cleared.
4. Echo done, LVEF 50 → `e.reechoDue` set, due-list shows "Re-echo due" with `dueAt` = echo + 12 h; LVEF 60 → no re-echo item.
5. Last `Labs drawn` intervention 5 h ago (6 h cadence) → no labs item; 7 h ago → "Labs due" urgent; with the 4 h cadence the same 5 h anchor is urgent (parameterise the cadence in the test until Angela rules — Open Question 2).
6. Pending `fluids` rec exists → due-list shows exactly one line for it, labelled as Novi's rec, with `recId` set; no separate "fluids" due item. After the matching intervention is logged → rec `followed`, line resolves.
7. Echo pathway 3 of 5 met → exactly one echo line; it does not contain the 5 item labels.
8. Dismissed item: dismiss "Labs due", save a new reading with no new labs → item re-appears; log `Labs drawn` → item gone.
9. Pediatric donor (age 6) with MAP 52 → **no** adult MAP item; echo timing items still computed.
10. DMG unknowns: empty worksheet → "Missing" group lists MAP, CVP/SVV, LVEF-or-SF, pH, P:F, Na, glucose, UO, pressor count — each naming the missing value, none counted as urgent.
11. DI: UO 5 mL/kg/h with Na 148 → urgent "Possible DI — check Na / osm"; UO 5 mL/kg/h with no Na entered → due-soon "UO > 4 mL/kg/h — check Na".
12. MAP > 95 on two readings 35 min apart → urgent "MAP > 95 sustained 30 min"; MAP > 95 on one reading only → no sustained-hypertension item.

## Triage sorting

13. Three donors: A with an urgent item, B due-soon only, C on-track → board order A, B, C. Two urgent donors → earliest `dueAt` first. Closed donor → last, greyed.
14. Board row shows: colour dot, OPTN ID, worst-status word, counts (`2 urgent · 1 due soon`), most urgent item label + due/overdue time.
15. Clicking a board row calls `switchDonor(id)` and the dashboard shows that donor.
16. Layout: at 640 px width the board renders as a stacked list (check the DOM structure/classes — jsdom cannot do real layout, so test structure, not pixels); at desktop width it renders as a table.

## Chart note (pure `buildChartNote` — no DOM needed)

17. Full record (sim donor values) → note contains all 11 sections in order, every value with its unit, times in `fmtTime` format.
18. Empty record → every value reads `not entered`; the note still generates; **no numeric value appears that was not entered** — assert by generating from an empty record and checking that no digit sequence appears in a value position (only the header date/time and the fixed "Not recorded" section may contain numbers).
19. LVEF not entered → echo section says `LVEF: not entered`, and no EF number appears anywhere in the note.
20. No recommendation language: the note body contains none of `consider`, `should`, `recommend`, `give`, `start`, `titrate`, `increase`, `decrease` (outside the fixed footer, which says "not orders"). Test by word list against the generated text.
21. No chat mining: put a number in the chat input / a fake chat message, generate the note — the number does not appear.
22. Cuff BP rule: art-line values present → cuff BP line absent from the note; art-line values cleared → cuff BP line present.
23. Vent photo values: `d.vent.values` present → photo line appears with "From ventilator photo HH:MM"; `d.vent` null → photo line absent, no vent pressure numbers invented.
24. Regeneration: generate, change MAP 58 → 70, generate again → note shows 70 and the pending/outstanding section no longer lists the MAP item.
25. Handover round-trip: build the handover payload with the new fields, import it, regenerate the note on the receiving side → pending recs, echo state, and photo vent numbers survive.
26. Download/copy: the Copy button copies the exact generated text (stub `navigator.clipboard`); Download produces a `.txt` Blob with the same text.

## Regression

27. All pre-existing suites pass. In particular: rec tracking (Pending → Followed on logged intervention, response on next reading), echo signal fires once only, `e.reechoDue` set/cleared correctly, handoff text unchanged, share-case payload unchanged (still de-identified, still opt-in only), photo flow unchanged.

---

# Build order

0. **Rebase on the deployed DM fixes build.** Jack's Dec 2 list (SVV note, Enter button, vent fields, heart card, PaO₂/PaCO₂, ECHO status, two photo buttons, Labs summary, responsive layout, cross-browser audit) was fixed and **deployed live Dec 2 ~12:53 PM MST (deploy dep-dc87du40916s73asplig, commit fdbdfa2)**. Pull the repo fresh and build on that state — the spec's field names and card structure were verified against the pre-fixes code, so re-check any line that names a changed area (vent panel, heart card, labs card, photo buttons) before building.
1. **Data model + handover payload** (§1.8): add `due: {dismissed: []}` to `newDonorRecord()`; add `recs`, `echo`, `due`, `flotrac`, `vent` to `donorRecordForHandoff()`. Small, testable, and a dependency for everything below.
2. **Due-list engine**: `computeDueItems(donor, lastEval, now)` as a pure function + the §Test-plan due-list tests. No UI yet.
3. **Due-list card + triage board UI**: `renderDueList()`, `renderTriage()`, placement per §1.4, 60-second timer, wiring into `updateDashboard()` / `saveReading()` / `addIntervention()`, Done-button dismissal + re-appearance rule.
4. **Chart-note generator**: `buildChartNote()` as a pure function + the §Test-plan note tests, including the no-invention tests (18–21).
5. **Chart-note modal**: button next to Handoff, modal patterned on the handoff modal, Copy + Download, fresh generation on every open.
6. **Dismissal + rec-linking wiring** (if not done in step 3): pending-rec lines, echo single-line rule, recheck-chip rule.
7. **Full regression + deploy**: all jsdom suites green, then push to GitHub and manual Render deploy (Render does not auto-deploy on push — same as the existing flow).

**Out of scope for this build:** Novi answering from live numbers (separate work — the chatbot reading the worksheet is a different change); any new worksheet fields (temperature, Hb, fluids rate) until Angela answers Open Question 15; the learning-loop dataset (unchanged); any iTransplant integration (none exists and none is proposed — the note is copied by hand, by design).

# 4. To-do tab + due alerts + silence (added Dec 2, Angela)

Decided Dec 2, 2026 — after the first live build. Angela liked the new look and asked for three changes:

- **The due-list ("To-do") moves to its own tab.** Tab navigation becomes Dashboard / Brain-death review / To-do. The triage board stays pinned at the top of the dashboard (at-a-glance view); only the detailed todo moves.
- **Alerts — CANCELLED Dec 2 (Angela: "forget the alerts").** The alert design (sound + banner + badge, transition-only) and the silence control (toggle + 1-hour snooze) were dropped because alerts only work while the app is open. No alert/silence code in the build. If closed-app alerts are ever wanted, that needs push infrastructure (service worker + push service; on iPhones only when the app is saved to the home screen) — a separate, bigger piece.
