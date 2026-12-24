# Changelog

All notable changes to this integration. The format loosely follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the
project uses [Semantic Versioning](https://semver.org/).

## Unreleased

### Added

- **Outdoor Dream Builder plants now feed curated care.** 207 pages from
  [Outdoor Dream Builder](https://www.outdoordreambuilder.com/plants), fetched
  2026-11-07, are stored as printed and merged into `lookup_care`. The USDA
  Quick Stats range is the canonical zone; a conflicting narrative range is
  kept beside it and is not used for the cold limit. Cold tolerance is that
  zone's USDA minimum (zone 9 is 20 F). The site's water classes are mapped
  onto the existing irrigation labels; they are not the UC WUCOLS dataset.
  A stated hot-season interval uses its shorter end. An existing species row
  is never given a longer gap between waterings. Genus rows stay. Schedules,
  zones, and the rain lockout are unchanged. Naming a plant that these pages
  cover can now set a different cadence than the old table.

## v1.66.0 — 2026-12-24 — minor

**Flow-rate monitoring: per-run logging, few-percent deviation flags, and
monthly consumption — built for rate-style Zigbee water meters.**

v1.65 needed a cumulative counter. Most Zigbee irrigation meters lead with an
instantaneous flow-rate sensor instead — so `set_leak_config` now takes
`flow_rate_sensor`, and either meter shape (or both) powers everything:

- **Every run is logged** (capped at 200): volume, duration, steady rate,
  baseline, verdict. With only a rate sensor, volume is integrated from its
  readings (trapezoid over irregular reporting); with both, the counter wins.
- **Steady-rate deviation flags, both directions, at a few percent.** After
  the grace window, each solo run's time-weighted steady rate is compared to
  the zone's learned normal. LOW by the threshold (default 5%, tunable to 3)
  suggests clogged emitters or a half-open valve; HIGH suggests a popped
  emitter or line leak. Flags notify at IMPORTANT priority (the 30% leak path
  stays CRITICAL) and fire `complete_irrigation_flow_deviation` on the bus.
  Low and high thresholds are independent.
- **Monthly consumption tracking** with 24 months of history, in a new
  `Monthly irrigation water` sensor; `Last run water use` exposes the latest
  run with its verdict. Both display in the user's chosen unit
  (`flow_display_unit`: L or gal) — stored in liters, converted automatically
  everywhere at once.
- **The v1.65 emergency leak path now works with only a rate sensor**: mid-run
  volume falls back to integration when no counter is configured.

20 new tests (10 pure, 10 glue). Same trust rules as v1.65: unreadable meter
= unknown, never an alarm; only solo runs learn or get judged; flagged runs
never teach the baseline.

## v1.65.0 — 2026-12-24 — minor

**Leak detection from a water flow meter.**

Point `set_leak_config` at your meter's cumulative total sensor (L, gal, m³ or
ft³) and the integration learns each zone's normal water use from its first few
runs — median liters-per-minute over a rolling window, so one odd run cannot
skew it. From then on, every run is judged as it happens:

- **A run using far more water than normal is flagged mid-run** — not after.
  "Far more" means BOTH over the percentage threshold (default 30%) and over an
  absolute floor (default 8 L), so micro-zones don't false-alarm on drift. The
  first two minutes are judgment-free while pipes pressurize.
- **You get a critical-priority notification** (bypasses quiet hours) and a
  `complete_irrigation_leak_detected` event on the HA bus for automations.
- **Optional auto-shutoff** (`leak_auto_shutoff`): the zone is stopped on the
  spot and locked out — `run_zone` refuses it (manual, scheduled, and
  restart-resume paths alike) until `clear_leak_lockout` is called or the run
  is forced with `ignore_leak_lockout`. A new `Leak lockout` binary sensor
  (device class `problem`) mirrors the lockout state for dashboards.
- **Trust engineering, both directions.** A meter that resets or drops offline
  mid-run yields "unknown", never a false alarm — and never a learned sample.
  Overlapping zones are monitored against the sum of their baselines (each over
  its own elapsed time) but never learned from, since the meter shows only the
  total. Flagged runs never teach the baseline that a leak is normal.
- `reset_flow_baselines` forgets a zone's learned normal after you change
  emitters or supply pressure.

37 new tests (22 pure decision logic, 15 wiring). Not yet verified against a
physical meter — the first real-world run should be watched.

### Security

- The coordinator config Store is opened with `private=True`, so the file
  that holds weather, moisture, and leak-monitor state is not world-readable
  on disk.
- `set_leak_config`, `clear_leak_lockout`, and `reset_flow_baselines` require
  an admin caller. Bypassing a leak lockout with `ignore_leak_lockout` does
  too.

## v1.64.0 — 2026-11-04 — minor

**Rain lockout follows the storm and the heat, per zone type.**

The lockout is no longer one fixed timer driven by today's rain total. It uses
the last 72 hours of rain (Tempest history blended with Open-Meteo
`past_days=3`) and the current plus forecast ETo. Deep drip, flowers and
garden, and turf each have their own day table, then one shared heat ceiling
still caps every type: about 48 hours when it is mild, 24 hours at 105F, down
to 18 hours at 115F. A large rain therefore often ends every holding type at
the same time. Whether the ceiling should be per type instead is an owner
decision; this release does not change the ceiling. Birdbath zones pause only
while rain is falling, and that short clock lights the rain-lockout sensor
only when a birdbath zone exists. Only an enabled establishment schedule
inside its dates is germination (never locked out). A finished scheduled run
releases that one zone, not the whole type. A later rise has to be at least
0.01 in on a source that was already in the blend; Open-Meteo's in-progress
hour is not part of the 72h total. The same 0.01 in floor, with a
1e-9 margin so an exact step does not count, applies when today's rain is
the only input and on the first sample that has no per-source baseline.
Soil moisture below a zone's minimum can
release that zone early, not its neighbors, and not on the same tick the
lockout armed. Moisture never lengthens a lockout. A fresh forecast of at
least 0.25 in at 60% or higher within 24 hours can add one day to an
already-active lockout, still inside the heat ceiling. The clocks persist in
their own storage file. `extend_rain_lockout` adds time on request, skipped
runs show up in history, and the rain-lockout sensor turns off when the clock
expires.

These were written up as an unreleased 1.63.0. That version will not be
tagged; they ship in 1.64.0:

- **Service handlers are importable.** The 52 handlers that lived inside a
  2,805-line closure are module-level functions. `get_config` redacts secrets
  with a fail-closed pattern match instead of a deny-list.
- **Redaction holes closed.** Nested config, bare `*_key` names, and a blanket
  `*_set` bypass no longer leak into the panel payload.
- **Privacy scan.** `scripts/privacy-scan.py` reads the whole tracked tree
  (not the diff) for private IPs, paths, emails, and coordinate pairs, and CI
  runs it on every push. The published parcel bbox and LAN example endpoint
  were replaced in the current tree only. Git history was not rewritten:
  `git log` still contains both values in commits before `0f28300`, and so do
  the release tarballs of those tags.

## v1.62.2 — 2026-07-28 — patch

**Three data-loss bugs found by red-teaming, all introduced by recent work.**

An adversarial review was pointed at one goal: make the user silently lose or
corrupt data. It found three ways, each reproduced numerically before it was
fixed.

- **Loop areas past the 200 cap were silently destroyed.** The cap was enforced
  only when LOADING, never when adding. So a 201st region saved fine, vanished
  in the next restart's truncation, and was then erased from disk by the very
  next region edit — permanently, with one log line and no undo. The cap is now
  enforced where regions are created; the load-side truncation stays only as a
  corrupt-file backstop.
- **Duplicating a plant secretly copied its map position.** The duplicate
  cleared `map_x`/`map_y` but kept the source's ground anchor, so it presented
  as unplaced while still being anchored. Since re-projection trusts the anchor,
  the next zoom, nudge or refresh re-derived a position and the copy reappeared
  stacked exactly on top of the original — the dual-truth state the anchor
  design exists to prevent. Duplicates now clear both.
- **A crash mid-refresh could corrupt every later placement.** Re-fetching the
  aerial writes two separate files (plants, then config) and cannot make them
  atomic. In the old order, a crash in between left markers re-projected into
  the new frame while the stored frame was still the old one — and the next
  marker you dragged would be converted against the wrong frame and written with
  a **wrong ground anchor**, which is unrecoverable. The order is now reversed so
  the failure mode is cosmetic and self-correcting instead.

## v1.62.1 — 2026-07-28 — patch

**Tests now exercise the real code, and the two LLM JSON parsers became one.**

Continuing the audit repairs. No behaviour change for you — this is about the
tests actually protecting what ships.

- **The yard-map durability contract was being asserted against a copy.** The
  re-projection rule lived inside `handle_set_yard_map`, and the only thing
  testing it was a hand-written miniature in the test file — one that omitted
  the legacy-anchor branch, i.e. precisely the code v1.59 added to stop
  pre-v1.59 placements being erased. Extracted as `plant.reproject_plants`; the
  handler and the tests now run the **same** function, plus four new cases
  including the legacy-anchor path the replica could never cover.
- **Two different LLM JSON extractors have been merged into one.** The plant-ID
  path had learned to repair what small models actually emit (`//` comments,
  trailing commas, an annotation echoed after a number); the scheduling path
  shipped a weaker copy with no repair, where a parse failure is *silent* — the
  advisor proposes nothing, indistinguishable from "no conflicts found". Both
  now use `llm_json.extract_json_object`, with 13 tests over the real-world
  reply shapes.
- **Removed `remap_norm`** — a tested function with zero production callers,
  shadowing the path actually in use.

## v1.62.0 — 2026-07-27 — minor

**The frontend is now actually verified, and CI runs the whole test suite.**

An honest audit of the project turned up two holes in the safety net itself:

- **The panel had NO automated check of any kind** — not unit tests, not even a
  syntax parse, in either `scripts/check.sh` or CI. That is ~11k lines, half the
  shipped surface, and it is exactly where the recent user-visible regressions
  landed (v1.60.4 took the whole panel down with a render-time TypeError).
  Fixed: the panel's pure helpers are now exported for testing (inert in a
  browser — `module` is undefined there), and **20 unit tests** cover escaping,
  rotation geometry, EXIF-GPS decoding and i18n substitution. Both a `node
  --check` and those tests now run in `check.sh` **and** in CI.
- **CI was only running 764 of the 1,079 tests.** Without Home Assistant
  installed, 315 tests are skipped at collection — so a third of the suite never
  ran on any release, while the badge said green. Fixed: a new
  `Unit tests (with Home Assistant)` job installs HA and runs the full suite.
  The original no-HA job stays as the import guard it was built to be.

No behaviour changes — this release is entirely about being able to catch the
next regression before you do.

## v1.61.0 — 2026-07-27 — minor

**You can now push back on a single advisor suggestion — and it remembers.**

- The advisor card offered **Apply** or **Dismiss all**, so there was no way to
  reject just one suggestion, and no way to say why. Each item now has
  **✕ Not this** beside **✓ Apply**, which declines that item alone and opens a
  one-line box: *"Why not? e.g. I water the trees late on purpose"*.
- **What you type becomes standing guidance.** Declining on its own would not
  help — the nightly run has no memory and would propose the very same thing
  again tomorrow. Your note is stored and handed to every later run as an
  instruction that OUTRANKS the model's optimisation instincts, explicitly
  telling it not to re-propose what you ruled out.
- Guidance is fed into the built-in scheduler immediately — both the nightly
  conflict review and **Ask the scheduler** — and is exposed in the config the
  external advisor job reads, so a local-model advisor can honour it too.
- Bounded to the 20 most recent notes (each one is pasted into every prompt),
  with `add_advisor_preference` / `delete_advisor_preference` services to manage
  them. 7 new tests.

## v1.60.5 — 2026-07-26 — patch

**Crisper marker text when zoomed, and smoother panning.**

- Both map transform layers carried `will-change: transform`, which promotes them
  to composited layers: the browser rasterises the subtree ONCE and then magnifies
  that bitmap. Marker names are laid out at 12px/zoom inside those layers (that is
  what keeps them a constant size on screen), so magnifying the bitmap made the
  text soft — worst on high-DPI displays and in Safari. Dropping the hint lets the
  browser re-rasterise at the composited scale, so labels stay sharp at any zoom.
- Panning re-wrote every marker's transform on each pointer move, even though only
  a ZOOM changes the counter-scale. Those writes are now skipped unless the scale
  actually changed, which takes ~35 style writes per frame out of a drag.

**Note on the aerial itself:** zooming past 1x magnifies a fixed-resolution photo
and cannot add detail — at a 40 m span the image holds ~38 px per metre, so 8x is
pure magnification. For genuinely sharper ground, use the **Zoom** dropdown (which
re-fetches the aerial at a smaller span) rather than scroll-zoom, or point the map
at a higher-resolution source via the aerial URL template.

## v1.60.4 — 2026-07-26 — patch

**Fix: "Irrigation panel error" the moment you finished drawing a loop area.**

- Releasing the mouse to finish a **Tag loop area** drag crashed the whole panel
  in every browser. The loop picker was built from `_zonePickOptions()`, which
  returns `{id, name}` objects, but each entry was passed to `_zoneName()` as if
  it were an entity-id string — `entityId.replace` on an object throws, and the
  exception took the entire render down. The picker now uses the id and name
  properly, so the panel shows "Area ≈ N sq ft. Watered by [loop]" as intended.
  This made the feature unusable since v1.60.0; nothing was ever saved wrong,
  the render simply died before you could choose a loop.
- `_zoneName()` no longer throws on an unexpected argument. It is called from a
  dozen places, and taking the whole panel down over a label is a wildly
  disproportionate failure — it now coerces and degrades to a readable name.

## v1.60.3 — 2026-07-26 — patch

**Plant names stay legible on a zoomed map.**

- Marker labels are a little larger (12 px) on a stronger plate with a text
  shadow, so a name reads clearly against a pale driveway or bright lawn.
  Combined with v1.60.2's counter-scaling they now hold a constant ~16 px on
  screen at every zoom instead of being magnified with the photo — measured at
  1x/2x/4x/8x, identical each time.

## v1.60.2 — 2026-07-26 — patch

**Zooming in now actually helps you place a plant.**

- **Markers hold a constant screen size.** They live inside the zoomed layer, so
  a 16 px dot was drawn at 16 x zoom px and kept covering the SAME patch of
  ground however far you zoomed — which is why zooming in never made placement
  more precise. The dot and its name now counter-scale by 1/zoom: still a
  comfortable 16 px to see and grab, but at 4x it hides a quarter of the ground
  it used to (measured: 0.73 m of ground at 1x down to 0.09 m at 8x). Loop-area
  labels do the same instead of ballooning.
- **The dot now sits ON the plant's stored position.** The marker is a dot with
  its name beneath it, and the whole block was centred on the stored point — so
  the dot itself drew about 8 px ABOVE it (~36 cm of real ground at a 40 m map,
  measured, not estimated). It is now anchored on the dot, so what you see is
  where the plant is. **Existing placements are unchanged in the data**, but
  will appear to shift down slightly — that is the marker moving onto the point
  it always described.

## v1.60.1 — 2026-07-25 — patch

**Fix: v1.60.0 failed hassfest, so HACS would not have accepted it.**

- The new `add_zone_region` service declared `step: 0.0001` on its number
  selectors. HA's selector schema rejects a step that small, which cascaded
  into a misleading "required key not provided ... ['target']" and failed the
  hassfest job. Switched to `step: any` (what every other numeric field in this
  integration already uses) and rewrote both new service blocks in the same
  block style as their siblings. No behaviour change — the services, panel and
  stored data are identical.
- **Closed the gap that let it through:** `scripts/check.sh` never validated
  services.yaml, so a selector HA rejects passed locally and only broke after
  the tag was pushed. Every selector in services.yaml is now checked against
  HA's own selector helper as part of the normal test suite (skipped on the
  CI-parity pass where HA isn't installed), including a guard that the exact
  rejected shape stays rejected.

## v1.60.0 — 2026-07-25 — minor

**Tag a patch of ground with the loop that waters it — then tap it to ask
"what drives this?"**

- **Loop areas (new).** Grass has no plant markers — a lawn is not a row of
  plant records — so nothing on the map keyed the grass zones and the yard
  report skipped them entirely. Now: hit **💧 Tag loop area**, drag a box round
  the grass (or a bed), pick the loop that waters it, and it is drawn on the
  aerial in that loop's colour with its name. **Tap any area** and the panel
  answers underneath: which loop drives it, its ground area in sq ft, and every
  schedule that waters it — *including disabled ones*, badged as such, because
  "nothing waters this" would be the wrong answer for a paused schedule.
- **Regions are ground truth, not frame state.** A region stores four real
  WGS84 degrees and nothing else; where it lands on the photo is derived per
  render. So moving, zooming, nudging or rotating the aerial cannot displace,
  shrink or lose one — a region wider than the current view keeps its true
  size and simply extends past the edge instead of being clamped into a
  smaller lie. (This is the v1.59 anchor lesson applied from the start: no
  second, staler copy of the same fact.)
- Areas are measured as the full rectangle, not the π/4 ellipse used for
  canopies — an ellipse would under-report a lawn by ~21%.
- Stored in their own file with per-record validation, so one corrupt row can
  never take down the yard view. New services `add_zone_region` /
  `delete_zone_region`.
- **Fix (v1.59 regression):** the live drag box was drawn in the pan/zoom layer
  while the finished overlay sat in the rotation layer, so on a rotated aerial
  the rubber band skewed away from the cursor and a canopy measure or area draw
  landed somewhere other than where you dragged. Both now live in the same
  layer. Also, the start corner of a drag is clamped (only the end corner was),
  and a too-small loop area now says so instead of silently vanishing.
- German translations for the new controls; 17 new tests.

## v1.59.0 — 2026-07-24 — minor

**Plant markers are now anchored to the GROUND, and the aerial can be rotated.**

- **Fix (data loss): placements no longer vanish.** A plant's position was stored
  only as a fraction of whatever aerial frame was current, so re-fetching at a
  different centre or zoom re-projected every marker — and anything landing
  outside the new frame had its position **permanently nulled**. One zoom-in, or
  a refresh that snapped back to the Home Assistant home location, could silently
  erase a whole yard of placements with no undo. Every plant now carries a
  durable **ground anchor** (lat/lon) captured when you place it: the frame is
  just a window onto it. Move, zoom, nudge or rotate the aerial and plants stay
  exactly where you put them; one that falls outside the current view simply
  isn't drawn, and returns intact when the view covers it again. Existing
  placements are upgraded automatically on first start (and their positions are
  kept), so nothing has to be re-placed.
- **Rotate the aerial (new).** Bbox exports are always north-up, so a lot that
  sits at an angle to north reads crooked. New **↺ ↻** buttons beside the zoom
  controls turn the image 1° per tap (hold **Shift** for 5°, double-click to snap
  back to north-up). It is purely presentational — no re-download, no change to
  any stored position — and the angle survives a refresh, nudge or zoom. Also on
  the service: `set_yard_map` with `rotation_deg`.
- **Compass (new).** A compass rose on the map turns with the aerial, so which
  way is north stays obvious once the image is off true north. Its cardinal
  letters stay upright at any angle.
- Marker labels counter-rotate so plant names stay readable on a turned map, and
  clicks, drags, canopy measures and area draws all still land on the ground you
  aimed at (the pointer maths inverts the rotation in pixel space — verified
  exact at 0°, ±7°, ±20°, ±33° and 90°).
- German translations for the new controls; 20 new tests.

## v1.58.3 — 2026-07-24 — patch

**Ask-the-scheduler: no more focus loss while typing, and every change request
gets a confirmed answer.**

- The panel re-renders whenever a watched sensor updates (on a Tempest that is
  every few seconds), and the rebuild destroyed whatever you were typing in the
  chat box — focus gone, text wiped. Two-part fix: background renders now
  **defer while any text field is focused** (same idiom as the v1.19 scroll
  guard — user actions still render instantly), and the chat box keeps a
  **draft** like the plant/care forms, so unsent text also survives renders
  that happen after you click away. Sent messages still clear the box.
- The chat now **always confirms what happened to a change request**: a
  deterministic footer states exactly how many validated proposals landed in
  the Apply card ("✅ 1 proposed change ready…"), or admits when the model's
  drafts failed the never-drop validation so nothing was proposed — the reply
  can no longer imply a change that didn't land. The model is also instructed
  to state its proposal in plain words.

## v1.58.2 — 2026-07-24 — patch

**Yard-map drag fix, an always-visible map legend, and refreshed screenshots.**

- Fix: **marker/view drag could die after an interrupted gesture** — a pointer
  stranded in the pinch tracker made the panel think a two-finger gesture was
  still in progress, so single-pointer drags were ignored until reload. The
  tracker now resets when a new primary pointer arrives.
- **Map legend** — a one-line legend under the aerial explains every control
  (zoom, pan, fit, the 1 m ▲◀▶▼ frame nudge, marker drag, 📐 canopy measure,
  🗺️ light areas). Previously a hint only appeared when there were no unplaced
  plants, so most yards never saw it. German translations included.
- **README screenshots refreshed** — all 7 panels re-captured on v1.58.2 (clean
  panel-only chrome), plus two new shots: the schedule editor's scheduler-
  priority section (Essential run / split profile / ignore-weather-gates) and
  the Notifications tab.

## v1.58.1 — 2026-07-24 — patch

**Yard-map polish: a real scroll isolation zone + frame nudge.**

- **Scroll-zoom isolation** -- with the cursor over the aerial, the wheel now ONLY
  zooms the map (the page never scrolls underneath, even mid-pan/measure or when
  the zoom is at its limit); off the image, the page scrolls normally.
- **Nudge the frame** -- new ▲ ◀ ▶ ▼ buttons beside the zoom controls shift the
  aerial 1 m per tap (e.g. the yard clipped on the north side -> tap ▲ three
  times). Markers are re-projected so plants keep their true ground position, and
  the framing sticks across refreshes and zoom changes. Also available on the
  service: `set_yard_map` with `offset_north_m` / `offset_east_m` meter deltas.
- Fix: a plain **Refresh aerial** now keeps the map's current center instead of
  snapping back to the Home Assistant home location.

## v1.58.0 — 2026-07-24 — minor

**German translation + a multilingual framework.** The panel now follows your Home
Assistant profile language automatically. **Deutsch** ships first: the full panel UI
(~700 strings + 178 dynamic patterns -- tabs, cards, buttons, dialogs, tooltips,
composite lines like the schedule row) plus the setup wizard
(`translations/de.json`). Anything untranslated falls back to English, and a
translation problem can never break the panel (the translator runs after render,
fully error-guarded, with a capped memo cache for performance).

More languages are easy to add -- each is a set of JSON packs compiled in with
`scripts/i18n_assemble.py`; sources + a how-to live in `i18n/`. Contributions
welcome. Multi-model verified (Claude + Grok + Gemini + Qwen): all confirmed
findings fixed, including cumulative pattern application for composite lines and
keeping backend-bound attributes (light-area labels) untranslated.

## v1.57.0 — 2026-07-23 — minor

**Ask-the-scheduler chat + a complete docs walkthrough.** With an AI model attached, a
**chat box** on the Schedules tab lets you ask about your schedules or request changes in
plain English ("move the grass earlier and split the bird bath"). It answers
conversationally, and any change it suggests drops into the Apply card for one-tap review
-- still **propose-only**, so nothing changes your watering on its own. Admin-gated,
never-drop-validated, and prose-tolerant (a conversational answer that isn't strict JSON
is shown as-is).

Also: the README now has a clean install/configure walkthrough for **every** option --
smart scheduling, light areas & lux surveys, weather-adaptive ET, hardiness/frost, name
verification, sun-anchored starts -- plus refreshed service tables.

## v1.56.0 — 2026-07-22 — minor

**Smart schedule assistant -- essential/non-essential runs, conflict detection, and a
propose-only LLM rescheduler.** Schedules can now be marked **Essential** (default) or
**Non-essential**. When runs would collide on the one-zone controller, essential runs
are kept on time and whole while non-essential runs are moved (or split) to fit around
them -- and nothing is ever missed (the never-drop failsafe is unchanged).

- **Conflict check on add/edit** -- the moment a new or edited schedule would collide you
  get a notification to adjust it. With an AI model configured, the assistant instead
  **proposes** shift/split fixes you review and apply with one tap (propose-only --
  nothing changes your watering on its own). A **nightly 9 PM sweep** catches issues
  proactively.
- **Conflict splitting** -- a non-essential run can be split into timed pieces to fill the
  gaps around essentials; the pieces always sum to the full duration (no water lost).
- **Per-plant-type split defaults** -- set the minimum split chunk per type (Tree, Shrub,
  Grass, Flower, Cactus & succulent) in Settings; a schedule tagged with a type inherits
  its default (trees get long soaks, grass splits fine), and changing a type retunes every
  schedule of that type at once.

Every proposal routes through the same validated services you use by hand and is bounded
so an approved fix can never drop a run or change a run's total water. Multi-model
verified (Claude + Grok + Gemini + Qwen); 30+ new unit tests.

## v1.55.0 — 2026-07-19 — minor

**Area-wide lux survey -- one survey covers a whole light area.** Building on last
release's light areas: place the roaming illuminance sensor in an area, pick it in
the new **Light areas** card on the Yard tab, and **Survey** -- the reading is
applied to every plant in that area at once, each verdicted against its own
optimal range (instead of surveying each plant one at a time). Live "surveying..."
progress with a Cancel, and a completion notification summarizing the area result.
The per-plant survey is unchanged.

## v1.54.0 — 2026-07-19 — minor

**Light areas -- group co-located plants for the lux survey.** Plants that share
a spot in the yard can now be grouped into a named **light area** (e.g. "Front
Bed"), so one roaming lux survey can cover the whole group instead of surveying
each plant one at a time (the area-wide survey itself lands next release). Assign
an area two ways: type it into a plant's new **Light area** field (autocompletes
from your existing areas), or open **Assign area** on the yard map and **draw a
region** -- every marker inside joins the area in one step, with a live count as
you drag. Each plant shows its area in the list. Purely additive; ungrouped
plants are unaffected.

## v1.53.0 — 2026-07-18 — minor

**Yard map: two-finger pinch-to-zoom on touch devices.** The slippy-map (v1.48)
already did drag-to-pan and scroll/trackpad zoom; now a phone or tablet can
**pinch to zoom** the aerial directly. Two fingers on the map zoom toward the
point between them (the same 1x-8x range as the zoom buttons and scroll), and a
single finger still pans. Purely a client-side view aid -- the stored bbox and
normalized marker positions are unchanged.

## v1.52.2 — 2026-07-18 — patch

**Fix an aerial-map regression introduced in v1.52.1.** The 15 MB read cap added
last patch used `resp.content.read(15_000_001)`, but aiohttp's
`StreamReader.read(n)` returns only the currently-buffered chunk (it does not loop
to EOF the way `read(-1)` does) -- so any aerial image larger than one network
chunk was truncated and saved as a broken/partial map (the image magic-byte check
only inspects the head, so it slipped through). The read now accumulates the FULL
image via `iter_chunked`, still bailing early past 15 MB, so both the complete
image and the chunked/no-Content-Length DoS cap are preserved. Caught in a
pre-pull review. The capped JSON reads (Perenual etc.) are unaffected -- small
JSON arrives in one chunk and degrades gracefully on the rare partial read.

## v1.52.1 — 2026-07-18 — patch

**Hardening from a security + stability review of the outbound connectors.**
Three low-severity findings from an adversarial multi-agent review, all fixed:

- **Perenual response read is now size-capped** (200 KB, matching the other four
  connectors) instead of reading the body unbounded -- a hostile or buggy upstream
  can no longer buffer an oversized body into memory. Its error handling also now
  degrades gracefully to the LLM path on any failure.
- **Aerial-map read is now a hard-capped stream read** (15 MB) so a chunked /
  no-Content-Length response can't buffer past the limit before the size check.
- **Custom aerial export URL is SSRF-guarded**: the host must be http(s) and may
  not be loopback, link-local, cloud-metadata (169.254.169.254), unspecified, or
  multicast -- checked when you save it and again at fetch time. Private LAN ranges
  stay allowed so a self-hoster can point at their own GIS server. (Admin-only
  feature; the review rated all three low.)

No behavior change for normal use. SECURITY.md documents the new guards and the
DNS-rebinding residual.

## v1.52.0 — 2026-07-16 — minor

**Optional cloud care lookup — Perenual.** "Research details" (research a plant
by name) gained an optional middle step: when the built-in curated care table
doesn't cover a species, and you've added a **free Perenual API key**, it asks
Perenual (perenual.com) for that plant's water-use and sun before falling back to
the AI. Perenual's watering/sunlight classes are mapped onto the same bounded
enums the validation rail enforces, so nothing it returns can push an
out-of-range value into a plant record. Only the species NAME is sent -- never a
photo or your location, and Perenual only wins when it actually carried care data
(a bare name match still falls through to the LLM).

Entirely optional: the curated table always wins first, and with no key Perenual
is never contacted. Getting the key is documented step-by-step in the README
(sign up at perenual.com/docs/api, copy the key, paste it in). Free tier is 100
lookups/day. The key is stored only on your server -- never returned to the
browser (get_config exposes only whether one is set) or written to the logs, and
Clear key removes it. Disclosed as a new opt-in outbound connection in the README
privacy table and SECURITY.md.

## v1.51.0 — 2026-07-16 — minor

**Identify plants without an LLM — Pl@ntNet.** Plant identification now has an
**engine** choice in Settings: the AI vision model (as before), or **Pl@ntNet** --
a purpose-built plant-ID service that needs no language model at all, just a
**free Pl@ntNet API key**. Pick Pl@ntNet, paste your key, and photo identification
uploads the picture to Pl@ntNet and returns the species; the curated care table
then fills water-use/care exactly as the LLM path does. Free non-commercial tier
is 500 IDs/day.

Getting the key is documented step-by-step in the README (sign up at
my.plantnet.org, copy your API key, paste it in). The key is stored only on your
server -- never returned to the browser (get_config exposes only whether one is
set) or written to the logs, and Clear key removes it. Disclosed as a new opt-in
outbound connection in the README privacy table and SECURITY.md.

## v1.50.0 — 2026-07-16 — minor

**Know your frost risk — USDA hardiness zone.** In **Settings -> Hardiness zone**,
enter your ZIP and press *Look up zone*. It fetches your USDA plant-hardiness zone
from the free, **keyless** phzmapi service (e.g. 9b for the low desert) and stores
it. Any plant whose cold tolerance is warmer than the zone's coldest temperature
then shows a **snowflake badge** in the plant list, so you know at a glance which
plants may need winter frost protection. Sends only the ZIP; disclosed in the
README privacy table and SECURITY.md.

## v1.49.0 — 2026-07-16 — minor

**Keyless auto reference-ET via Open-Meteo.** Auto ET no longer needs a Home
Assistant weather entity. On the Yard tab, when *Auto reference ET* is on, pick
the **ET source**: your HA weather entity (the previous behaviour, FAO-56 computed
locally) or **Open-Meteo** -- a free, **keyless** API that returns FAO ET0
directly for your Home Assistant location. No weather entity, no API key, no
setup. It also supplies the near-term daily high used for the hot-weather / rain-
lockout heat signal.

Same safety as before: the value passes the same sane-range guard, so a bad or
missing fetch keeps your previous / manual figure -- it never waters on a guess.
Disclosed in the README privacy table and SECURITY.md as a new opt-in outbound
connection (sends only your latitude/longitude; nothing else).

## v1.48.0 — 2026-07-16 — minor

**The yard map now pans and zooms like a real map.** The old edge chevrons
jumped a big fraction of the view per tap (often onto the neighbour's house) --
useless for fine placement. Replaced with a proper slippy-map interaction:

- **Drag the aerial** to pan in tiny, precise increments.
- **Scroll, pinch, or the +/- buttons** to zoom right in on a plant.
- **Markers move and scale with the view**, so you can drop each one exactly on
  its canopy even when zoomed in -- placement maps back through the transform, so
  the stored position stays accurate at any zoom.
- **Reset (⤢)** returns to fit.

This is a purely client-side view over the already-fetched aerial -- no server
round-trip per pan/zoom, so it's smooth. The separate *Zoom* dropdown still sets
the base image's ground coverage (how much yard is fetched, and how sharp). The
canopy-measure box and marker drag were updated to the same transform math so
they stay accurate at any pan/zoom.

## v1.47.1 — 2026-07-16 — patch (docs)

**Every external connection is now disclosed up front.** A new **Privacy &
external connections** section in the README lays out — in a plain table — the
only three times the integration touches the internet, all opt-in: the aerial
yard map (Esri or your GIS; sends map coordinates; no key), plant-name verify
(GBIF; sends the typed name; no key), and plant identification (your local model
or an external AI you choose; sends photos/prompts; external needs your key). It
states plainly that there is **no telemetry or phone-home**, that weather is read
from HA entities rather than fetched here, and that the whole app can run with no
external connections and no API keys. SECURITY.md's data-handling section is
updated to match (adds the GBIF name-verify flow, now three features not two).

## v1.47.0 — 2026-07-16 — minor

**Measure a plant's canopy right off the aerial — no LLM, no reference object.**
Because the yard map is geo-referenced (its ground span is known in metres), you
can now measure canopy from the top-down image. On the Yard map press **📐
Measure canopy**, drag a box around a plant's canopy, and the footprint in square
feet appears live on the box (read as an ellipse fit to the box, since canopies
are round-ish). Pick the plant from the dropdown and hit **Set canopy** — it fills
that plant's canopy area, which is what drives its water need.

This is the honest no-LLM answer to "measure canopy from the picture": a single
close-up phone photo can't give real size without a reference object or depth
sensor, but the top-down aerial *can*, because the map already knows metres per
pixel. Markers are frozen and pan controls hidden while measuring so a drag draws
a box instead. The area math is a tested pure helper (canopy_sqft_from_box).

## v1.46.0 — 2026-07-16 — minor

**Verify a plant name — free, no API key, no LLM.** The plant editor has a new
**✓ Verify name** button next to the species field. It checks what you typed
against **GBIF** (the open Global Biodiversity Information Facility taxonomy) and
tells you the accepted scientific name — catching typos ("Leucophylum" →
*Leucophyllum frutescens*), resolving common names, and offering a one-tap **Use
"…"** to accept the corrected name. Restricted to the plant kingdom so an animal
homonym can't hijack a match. Purely a name check — water-use still comes from
the curated care table, and if GBIF is unreachable it just says so and you carry
on. Another piece of the no-LLM path: type a name → verify it → (offline)
curated care fills the rest.

## v1.45.0 — 2026-07-16 — minor

**Correct a species → its care follows, with no LLM.** Editing a plant's species
to one the built-in care table covers now **auto-applies** that species'
water-use (WUCOLS), sun, frost/heat range, and watering/fertilizing cadence. It
only fills the derived care fields — your **name, canopy, zone, emitters, and map
position are never touched** — and an explicit water-use you set in the same edit
still wins. Purely the offline table; no model, no network. (Before, you had to
hit the separate "Research details" button.)

**Much bigger care table — 37 → ~82 species.** Added the three species that were
only fallback-guesses when your yard was imported (**Fig**, **Scarlet Sage**,
**Mexican Heather**) plus a broad set of common Southwest / low-desert landscape
plants: palo verde, mesquite, desert willow, creosote, brittlebush, ocotillo,
saguaro, prickly pear, agave, aloe, red yucca, desert spoon, desert marigold,
fairy duster, penstemon, bougainvillea, trailing lantana, lavender, olive,
pomegranate, grape, crepe myrtle, heavenly bamboo, photinia, juniper, boxwood,
gardenia, hydrangea, marigold, petunia, geranium, impatiens, begonia, sunflower,
plumbago, hopseed bush, jojoba, Arizona rosewood, fan palm, date palm.

This is **our own compilation** (water-use categories are facts; the plant list
and values are ours) — deliberately **not** the WUCOLS® dataset, which is
copyright the Regents of the University of California and not licensed for
redistribution in an open-source project. The genus-level keys are guarded
against substring mis-matches and tested.

## v1.44.0 — 2026-07-16 — minor

**Pan the yard map.** Chevron buttons on the map edges (▲▼◀▶) shift the view by
30% of the span per tap, and a **⌂** button re-centres on your Home Assistant
location — so you can line the view up exactly before fine-placing plant
markers. Markers are re-projected through real lat/lon on every move (same
machinery as zoom), so plants keep their true ground position; **Refresh
aerial** now preserves both your zoom *and* your panned centre.

**Documentation trued up against the code** — a 5-lane audit of every doc
surface (48 review agents, findings adversarially verified) produced 37
confirmed fixes:

- **Functional:** `run_zone`'s Developer Tools form still enforced the 60-min
  cap that v1.24 removed — the selector blocked valid 61–480 min runs. Now 480.
- **SECURITY.md told the truth of an older version:** "photos you add stay
  local" / "Esri is the only external call" predate the external-LLM providers
  (v1.41) and custom aerial sources (v1.42). The data-flow section now
  accurately describes what the opt-in plant-brain features send where, plus
  how the external API key is stored/redacted.
- **README:** the retired three-policy conflict resolver replaced with the real
  serialize-and-compress behaviour; correct calendar entity id
  (`calendar.irrigation`); ET-scaled rain-lockout description; Smart Irrigation
  added to auto-detect (ESPHome moved to manual, matching the code); true tab
  order; sun-anchored/seasonal/every-N-hours schedule features surfaced; valve
  verification and chunked long-runs get their own bullets; Rachio guidance
  rewritten around the block-size mechanics; screenshots reorganized with
  accurate alt text; ~740 test count.
- **services.yaml:** ~30 previously-undocumented fields added across
  `set_general_config` (all 11 plant-ID/LLM + controller knobs),
  `set_zone_moisture` (fail-closed, auto-soak set — plus a replace-not-merge
  warning), `add_schedule`/`update_schedule` (sun anchors, seasonal windows,
  weather-gate opt-outs, colour), `set_notification_config`
  (missed/aborted-run toggles), `update_plant` (emitters), and more. Removed
  yaml defaults that don't exist in the schemas (they could silently enable
  hot-weather boost from a pre-filled form).
- **CONTRIBUTING.md** matches the current 4-step check.sh (incl. CI parity) and
  release protocol; **PRD docs** clearly marked historical.

## v1.43.2 — 2026-07-16 — patch (docs)

**Everything is documented now.** Five services were registered in code but
missing from `services.yaml`, so they had **no description or field hints in
Developer Tools → Actions** — effectively undiscoverable: `start_establishment`,
`duplicate_plant`, `research_plant_species`, `propose_watering_advice`,
`dismiss_watering_advice`. All added with full field docs (39/39 services now
documented). Also documented the `map_export_url_template` config field.

**README** brought current after ~a dozen releases: a proper **Yard & plants**
section (add/identify/duplicate/photos, drip sizing, the zoomable map + custom
aerial source, care tasks); the **Plant identification & AI** section rewritten
for the local + external (Claude/Grok/Gemini) model picker, curated-care-first
design, key safety, and the reasoning-model token budget; the **services table**
expanded from 14 to all 39, grouped; and the **Architecture** section refreshed
with the current pure-module list and the CI-parity discipline.

No behaviour change — descriptions and docs only.

## v1.43.1 — 2026-07-16 — patch

**Fix red CI.** The test suite had been failing on GitHub since v1.41.0 while
`scripts/check.sh` reported green locally — because a developer machine has
`homeassistant` / `voluptuous` / `aiohttp` installed and **CI deliberately does
not** (the tests are pure-logic; HA-dependent ones `importorskip`). Two tests
imported modules that only resolved locally, and an import error at collection
is a hard failure, not a skip:

- `test_image_mime` imported `services` → `voluptuous`. Magic-byte image
  detection is *pure logic*, so it moved to a new HA-free **`image_type`**
  module (`services` re-exports it). The test now runs in CI instead of erroring.
- `test_llm_client` needed `aiohttp`, which `call_chat` imports for its
  `ClientTimeout`. Added to `requirements-dev.txt` — it ships with HA core at
  runtime, so this is a test dependency only, and those provider-fallback tests
  now actually run in CI rather than being skipped.

**And a guard so this can't recur:** `check.sh` gained a **CI-parity** step that
re-runs the whole suite in a throwaway venv built from `requirements-dev.txt`
alone. It catches any import that only resolves because the dev machine happens
to have the package. Result: **637 passed, 10 skipped, 0 failed** with no HA
installed.

## v1.43.0 — 2026-07-15 — minor

**Zoom the yard map.** The map defaulted to 60 m across, which on a typical
suburban lot (~20 × 36 m) means most of the picture is your neighbours. The Yard
tab now has a **Zoom** control (20 / 30 / 40 / 60 / 80 / 120 m across) that
re-fetches the aerial at that span.

**Plant markers survive the zoom** — and that's the important part. Markers are
stored *normalized to the bbox they were placed against*, so changing the span
without re-projecting them would slide every plant across the yard. Each marker
is now round-tripped through real lat/lon: old frame → ground position → new
frame. Same physical spot, new view, nothing to re-place by hand.

- **This also fixes a latent bug**: `set_yard_map` already accepted `span_m` and
  wrote the new bbox, but never touched marker positions — so anyone who changed
  the span (or the centre) silently had every plant misplaced.
- **"Refresh aerial" now keeps your zoom.** It used to send no span, so a refresh
  quietly reset the view to 60 m.
- A plant that falls **outside** a tighter view is **un-placed**, not clamped to
  the border — an edge-pinned marker would be a confident lie about where the
  plant is. You get a notification saying how many, so they don't just vanish.

## v1.42.1 — 2026-07-15 — patch

**Accept an aerial template copied from a browser.** `{` and `}` aren't legal URL
characters (RFC 3986), so anything that treats the template as a real URL — a
browser address bar, a linkified URL in a chat or doc, most "copy link" buttons —
hands back `%7Bbbox%7D` instead of `{bbox}`. v1.42.0 rejected that outright with
"must be an http(s) URL containing {bbox}…", which was maddening because the
template *looked* perfectly correct. Since that's the overwhelmingly common way
you get the string, it's now accepted: the token braces are percent-decoded
before validating and substituting, and config stores the clean form.

The decoding is deliberately narrow — **only** `%7B`/`%7D` (either case), never a
blanket unquote, so a legitimately-encoded query value (e.g. a `%26` meant to
stay data rather than become a parameter separator) is preserved untouched.

## v1.42.0 — 2026-07-15 — minor

**Use a sharper aerial for the yard map.** The default Esri World Imagery is
poor at yard scale — it refuses to render sharper than ~0.3 m/px, so a 60 m yard
is fetched at only ~200 px and upscaled to 1536 px. The result is soft and
blocky. Many **county assessors and city GIS offices publish far sharper
orthophotos** as a keyless ArcGIS `export` endpoint (often ~0.04 m/px — sharp
enough to see individual tree canopies and drip lines).

**Settings → Yard map imagery** now takes an **aerial export URL template**:

```
https://…/MapServer/export?bbox={bbox}&bboxSR=4326&imageSR=4326&size={width},{height}&format=jpg&f=image
```

Tokens: `{bbox}` (or `{west}`/`{south}`/`{east}`/`{north}`) plus `{width}` and
`{height}`. Leave it blank for the default Esri imagery, then press **Refresh
aerial** on the Yard tab. It's a generic template, so any ArcGIS-style service
works — nothing region-specific is baked in.

Details that matter:

- **The Esri sharpness cap is now Esri-only.** A custom source is fetched at
  full display resolution instead of being downscaled and upscaled back, which
  would have thrown away exactly the detail you switched for.
- **The bbox is unchanged**, so swapping imagery does **not** move your plant
  markers.
- **Bad templates are rejected at the config boundary** (must be http(s), must
  place the bbox, must carry `{width}`/`{height}`) with an actionable error —
  otherwise the map would silently fetch the wrong ground area.
- Substitution uses `str.replace`, not `str.format`, so a template can't reach
  attributes (`{width.__class__…}`) — no format-string surface.

## v1.41.4 — 2026-07-14 — patch

**Photo uploads can no longer fail silently.** Every rejection path in
`add_plant_photo` logged a warning and then **returned** — so the service call
reported success, the panel's error handler never fired, and the photo simply
vanished with no explanation. All six paths now **raise** with an actionable
message ("payload is not a recognized image (accepted: JPEG, PNG, GIF, WEBP,
BMP)", "decoded image is too small (N bytes)", "could not write the image: …"),
so the panel shows the real reason.

Also fixed on the PNG path:

- **Whitespace-tolerant base64** — `validate=True` hard-rejected line-wrapped
  base64 (exactly what CLI `base64 file.png` produces), a silent, baffling
  failure. Whitespace is now stripped before decoding.
- **The vision request now declares the ACTUAL image type.** Identify hard-coded
  `data:image/jpeg;base64,…` for every stored photo, so a PNG or WEBP was
  announced to the provider as JPEG — a mismatch some vision APIs reject
  outright. New `_image_mime()` reads the magic bytes and labels the data URI
  correctly (and backs the upload validator, so there's one source of truth).
- Added a `debug` log line at decode with the plant id, byte count, and header
  bytes, so any future upload issue leaves a trace.

## v1.41.3 — 2026-07-14 — patch

**Reasoning models no longer truncate (Gemini identify was broken).** Empirical
testing against real yard photos showed reasoning models (Gemini 2.5, Claude,
grok reasoning variants) spend hidden "thinking" tokens from the same completion
budget — with the old `max_tokens: 400`, Gemini's reply cut off mid-JSON
(`finish_reason: length`) and every identify failed with "could not identify the
plant", even though the model had the right species at 0.9+ confidence. Raised
the identify/research budget to 4000 (no extra cost when unused). The **Test
connection** probe had the same bug worse — `max_tokens: 5` returns an EMPTY
reply from a reasoning model, falsely reporting a working endpoint as failed;
now 512 with a longer timeout.

Also verified empirically (6 known-species yard photos, exact-species scoring):
grok-4.3 and gemini-2.5-flash both identify 5/6 correctly with clean JSON —
prompt variants (location context, botanist rewrite) did not change accuracy, so
the production prompt stays.

## v1.41.2 — 2026-07-13 — patch

**"Test connection" now confirms the external AI too.** Three fixes so the
Anthropic/Grok/Gemini connection can actually be verified:

- **Test saves the form first**, then probes — so it checks the key/model/
  provider you just typed, not only the previously-saved endpoint. (Before, you
  had to Save, then Test; entering a key and hitting Test showed only the local
  model.)
- **Test probes every configured endpoint regardless of mode** — so it confirms
  your external key works even while the mode is still "Local", letting you
  verify before switching to fallback.
- **The external provider fields are always visible**, so the key can be
  entered, saved, and tested without first changing the mode.

Result: pick Anthropic (Claude), paste your key, hit **Test connection**, and you
get `local: OK … ; Anthropic (Claude): OK …`. The key is still stored only on
your server and never returned to the browser or logged.

## v1.41.1 — 2026-07-13 — patch

**Today's plan now shows what actually ran.** A planned run stayed on its
forward-looking "🟢 On track — run as scheduled" even after it had already
watered. Each item on the **Today's plan** card now flips to its real outcome
once the run fires, matched against run history by schedule (then zone) for
today:

- **✅ Ran on schedule** — the scheduled run completed.
- **💧 Running now…** — the run is in progress.
- **🟠 Stopped early** — the run was aborted.
- **⏭️ Skipped today** — a gate (rain / moisture / wind) skipped it.

The card also refreshes run history whenever you open the Today tab and once a
minute while it's open, so the state updates without a manual reload.

## v1.41.0 — 2026-07-13 — minor

**Attach an external AI for plant identification.** The local vision model
(qwen on your LAN) is private and free but small — it often can't tell species
apart or returns garbled JSON. You can now attach a stronger **external** model —
**Anthropic (Claude)**, **xAI (Grok)**, **Google (Gemini)**, or any
OpenAI-compatible endpoint — and pick how it engages:

- **Local model only** — unchanged default.
- **Local, with external fallback** — try the local model first; only call the
  external AI when the local one fails or can't identify the plant. Cheapest.
- **External model only** — always use the external AI.

Set it up in **Settings → Plant identification**: pick a mode and provider (the
endpoint URL auto-fills), enter the model and your API key, and hit **Test
connection** to probe each configured model. The key is stored on your Home
Assistant server and is **never** sent back to the browser or written to the
logs. All four providers speak the same OpenAI chat API, so one setting covers
them; "Custom" lets you point at any other server.

## v1.40.12 — 2026-07-13 — minor

**Curated care beats the LLM's blind spot.** A small vision model (qwen2.5vl:7b)
reliably fails to *differentiate* water-use — it labels essentially every species
"moderate / full_sun", which is exactly the value that drives the irrigation math.
New `plant_care_db.py` ships a deterministic, curated care table for ~37 common
Southwest / low-desert landscape species (WUCOLS water-use category, sun class,
frost/heat range, care-plan preset, water + fertilize cadences). The species-ID
rail now consults this table **first** — so once identification gets the *name*
right (oleander, Texas ranger, sissoo, citrus, rose, rosemary…), the plant is
seeded with accurate low-desert care instead of the model's flat "moderate". The
model is only a fallback for species the table doesn't cover, and every curated
value is still bounded by `validate_suggestion` before it reaches a record.

## v1.40.11 — 2026-07-12 — minor

**Duplicate a plant.** Each plant now has a **Duplicate** button (next to
Edit/Delete) that creates a copy with the same species, water-use, canopy, zone,
drips, and care attributes — **minus the photos, map position, and health** — then
opens the copy in the editor so you can add a fresh photo and tweak the name.
Fast when you have many identical plants (a row of oleanders, lantanas, etc.).
New `duplicate_plant` service returns the new plant's id.

## v1.40.10 — 2026-07-12 — patch

**Plant photos open in a pop-up lightbox.** Tapping a plant's photo thumbnail now
opens the full-size image in an in-panel modal (dark backdrop, close button, tap
outside to dismiss) instead of navigating away to a new browser tab. Cmd/Ctrl-click
still opens it in a new tab if you prefer.

## v1.40.9 — 2026-07-12 — minor

**Research a plant's details by name.** When the vision model misidentifies a
plant, correct the **Plant species** field to the right name and click the new
**🔬 Research details** button — the LLM looks up that species by name (no photo)
and fills sun exposure, temperature tolerance, water-use category, watering /
fertilizing cadence, and a care plan. Your species text and canopy are kept.

- By-name lookup is far more accurate than a photo guess: verified live —
  "Nerium oleander" returned Oleander / full sun / 20–110 °F / moderate water-use
  / shrub, where the photo ID had guessed the wrong genus.
- New `research_plant_species` service (`plant_id` + optional `species`); reuses
  the same repair-aware JSON parsing and the configured vision endpoint in text
  mode. Applies the researched attributes and seeds the care plan.

## v1.40.8 — 2026-07-12 — patch

**Fix: species identification failed on a clear photo with a working endpoint.**
Root cause: small local vision models (e.g. qwen2.5vl:7b) echoed the prompt's
inline hints into their JSON — e.g. `"fertilize_every_days": 30 (0 = not
necessary)` and `"sunlight_class": "full_sun|bright_shade"` — producing invalid
JSON, so the reply never parsed and identification "failed."

- **Rewrote the vision prompt** to a valid-JSON skeleton with the enum choices
  described in prose, so the model can't copy pipe-lists or parenthetical notes
  into its output. Verified live against qwen2.5vl:7b — it now returns clean JSON.
- **Added a repair layer** (`extract_suggestion_json`): strips code fences /
  surrounding prose, `//` comments, a parenthetical annotation echoed after a
  numeric value, and trailing commas — belt-and-suspenders for any small model.
- **Enum robustness**: a `"a|b"` echo is now read as its first token, so
  sunlight/water-use/care-preset survive instead of being dropped.
- Note: identification now **succeeds** (returns a full suggestion you accept or
  edit). A 7B vision model's *species guess* can still be off — correct it in the
  **Plant species** field; the sun/temp/water-use/canopy/care attributes still fill.
- **Fix: saving a plant edit failed with "enter a valid number" on canopy.** The
  canopy input was `min="0.1" step="1"`, so the browser rejected every real canopy
  value (20, 12, 2.5 …) as a step mismatch. Changed to `step="any"` — any positive
  area saves. (Affected the manual add form too; photo-add was unaffected.)

## v1.40.7 — 2026-07-12 — minor

**Capture every attribute the plant ID returns, and turn the multi-schedule
warning into an informational section.**

- **Full identified-attribute set is now persisted.** The vision model returns
  common name, sunlight class, temperature tolerance (°F), care preset, water &
  fertilize cadence, a one-line note, plus ID confidence / model / timestamp —
  but the plant record only kept species, water-use, canopy, and light range.
  All of it is now stored on the plant and shown in a read-only **Identified
  attributes** panel in the plant editor. Old records load with empty defaults;
  `add_plant_from_photo` / **Identify species** fill them.
- **"Scheduled for this loop" section replaces the warning.** A loop watered by
  more than one schedule showed a ⚠ *"Also watered by N other schedule(s)"*
  warning. That's now a plain **Scheduled for this loop** list in the loop's
  design card — every schedule with its runtime and runs/week, the biggest one
  marked *primary*. (A loop with **no** schedule still warns — that's actionable.)
- Note on identification: a plant added **before** the vision endpoint was
  connected saves as a provisional stub (species blank); use **Identify species**
  on it to fill the species and all the attributes above.

## v1.40.6 — 2026-07-12 — patch

**Edit plants easily — the plant list is now a mobile-friendly card list.**
Editing a plant after creation already existed (Yard tab → each plant's **Edit**
button → change name, species, zone/loop, water-use, canopy, drips, light
range), but the list was a wide 5-column table whose Edit/Delete buttons
scrolled off-screen on a phone. It's now a stacked card per plant — name +
species + zone + category + area, with **Edit** and **Delete** always visible
and full-width on mobile.

## v1.40.5 — 2026-07-12 — patch

**Plant add: separate "Plant species" and "Friendly name" fields.**

- The photo-add card's single "Name" field is now two: **Plant species**
  (what it is — auto-identified from the photo, or type your own) and
  **Friendly name** (what you call it — e.g. "Front-yard lemon"). The manual
  add form uses the same two labels.
- A typed **species is kept** over the vision guess (and survives an identify
  failure) — you still get the vision care plan / water-use category / canopy.
  `add_plant_from_photo` now accepts an optional `species`.
- Backend note (not a bug): a plant added while the vision endpoint is
  unreachable saves correctly with its photo on the chosen zone, but stays at
  provisional defaults (species blank, moderate / 20 sqft) until identified —
  configure the vision endpoint or use **Identify species** to fill it.

## v1.40.4 — 2026-07-12 — patch

**Plant photo-add flow: clearer, confirmable, and camera-vs-library aware.**

- **Thumbnail + explicit "Add plant" submit.** Taking or choosing a photo used
  to auto-submit with only a subtle busy line — so if a camera capture silently
  returned no file (e.g. the HA app lacking camera permission), it looked like
  nothing happened. Now the photo is staged with a **thumbnail** (a small icon
  copy so you can see it took), and you tap **Add plant** to submit. The
  thumbnail stays visible with a "⏳ Submitting…" tag while the add runs.
- **Take photo vs Choose photo.** Two distinct buttons: **📷 Take photo** opens
  the camera (`capture`); **🖼 Choose photo** opens your photo library (no
  `capture`). A library photo keeps its **GPS EXIF**, so the plant auto-places on
  the yard map — the upload pipeline reads location from the original bytes
  before downsizing (a camera capture usually has no location metadata).
- The **zone picker** already lists only configured controller zones (v1.40.3).

**Rain-lockout override + the ceiling now truly reads the forecast.** Follows
v1.40.2; multi-model regression gated.

- **Override button on the Today and Scheduling tabs.** When a rain lockout is
  active, both tabs now show an **Override** button that ends the current lockout
  immediately so watering resumes — the next rain re-arms it normally. Previously
  this only existed on the Weather tab (all three now read "Override" for
  consistency). One tap, self-limiting — nothing to leave switched on by accident.
- **Ceiling responds to the forecast high, not just the current temp.** Rain
  usually falls during a cool storm cell, so the heat-graduated ceiling was being
  set from an 85–90°F reading even when the day's high was 112°F. The coordinator
  now caches the near-term forecast daily high (today + tomorrow, from the ETo
  forecast it already fetches) and feeds the **hottest of {current temp, weather
  temp, forecast high}** into the ceiling. A big rain now resumes on the schedule
  the *heat* dictates, not the storm's momentary chill.
- **Unit-safe temperature.** All three heat signals are normalized to °F
  (Celsius/Kelvin converted) — a latent mis-scale for metric weather entities.
- **Test coverage for the coordinator glue.** Added coordinator-level tests for
  the exact wiring the earlier bug lived in — unit-safe rainfall (mm→in), the
  config floor, the F-normalized heat signal, rising-edge arming, and the
  forecast-high cache — plus pure tests for `rain_to_inches` / `temp_to_fahrenheit`.
- **Fixed: the plant "Zone / loop" picker listed every switch in HA.** When
  adding a plant (from a photo or the manual form), the zone dropdown offered
  *all* `switch.*` entities — lights, plugs, fans — instead of just the
  configured irrigation-controller zones. It now lists only the controller zones.

## v1.40.2 — 2026-07-12 — minor

**Rain lockout reworked for the desert** — brief monsoon cells no longer strand
plants in the heat, and the lockout now adapts to temperature two ways. 4-model
agronomy + implementation gated (Grok + Gemini + Qwen external panel).

- **ET-scaled lockout duration.** The lockout length is now
  `effective_rain / daily_ETo`, using the integration's own live FAO-56 ETo,
  instead of fixed rainfall tiers. `effective_rain = rain − 0.10"` interception
  (canopy + arid surface evaporation). Because ETo rises with temperature, a
  hotter forecast automatically produces a **shorter** lockout — the same 0.25"
  locks out ~12 h in summer vs 48 h in cool winter.
- **Temperature-graduated ceiling.** The maximum lockout is no longer a fixed
  cap — it shrinks smoothly with the day's heat (the hotter of the current temp
  and the forecast high): ~48 h when mild (≤85 °F), 24 h at 105 °F, 18 h in
  extreme heat (≥115 °F). So a big rain never strands the yard more than about a
  day when it's very hot, while a cool-weather rain can hold up to two days. If
  the temperature signal is missing, the ceiling fails safe to 24 h (assume it
  may be hot — never default a blind sensor to the longest lockout).
- **Configurable rain floor.** New `rain_lockout_min_inches` (default 0.10")
  — rainfall below it never pauses watering. Raise it (e.g. 0.20") outside
  monsoon so passing cells that drop a fraction of an inch don't lock out.
  Exposed in the Weather tab and via `set_weather_config`.
- **Unit-safe rainfall reading.** The rain sensor's `unit_of_measurement` is now
  honored (mm/cm → inches). Fixes spurious lockouts where a millimetre reading
  was treated as inches (e.g. a Tempest reporting 0.25 mm ≈ 0.01").

## v1.40.1 — 2026-07-12 — patch

- **Integration brand icon (HA 2026.3+).** Ships `brand/icon.png` +
  `brand/icon@2x.png` so the integration's own icon shows in the UI (the
  home-assistant/brands repo no longer accepts custom-integration icons —
  local brand images are served directly and take priority over the CDN).

## v1.40.0 — 2026-07-12 — minor

**Scheduling power + hardware verification** (features inspired by a review of
Irrigation Unlimited). 4-model reviewed (Grok + Gemini + Qwen external panel
raised 7 concerns; Claude's adversarial verification refuted ALL 7 against the
real code — each was already guarded — so the gate shipped clean).

- **Check-back valve verification.** After the integration commands a zone
  on or off, it re-reads the physical switch ~30 s later; on mismatch it
  retries the command once, and on a second failure raises a CRITICAL alert
  ("water may not be flowing" on-fail, "valve may be STUCK OPEN" off-fail) and
  records the run aborted. Hardens against Rachio-cloud/Wi-Fi command loss —
  software answer to "did the valve actually actuate?". Configurable
  (`verify_switch_seconds`, 0 disables; default 30). The verify decision
  re-reads live run-state at fire time, so it can never re-open a legitimately
  stopped valve, and never fires for externally-detected offs.
- **Sunrise / sunset anchored schedules.** A schedule can start at sunrise or
  sunset ± an offset, and can be **finish-at** anchored (the run COMPLETES at
  the anchor — e.g. "finish watering by sunrise"), with correct multi-block
  span back-up across midnight. Falls back to the fixed time when sun data is
  unavailable. Fully guarded for polar day/night and DST.
- **Seasonal month windows.** A schedule can be limited to a range of months
  (e.g. water only May–September).
- **`tools/LLM_OPERATIONS_PROMPT.md`** — a living, light-model-friendly
  operations prompt encoding every learned ground truth and failure signature
  (block chunking, independent zones, gap insertion, skip-don't-backfire,
  plant-id vs zone-id, check-back semantics); the advisor job can load it via
  `WA_PROMPT_FILE`.

## v1.39.3 — 2026-07-11 — patch

- **CI fix (no functional change):** a new test file imported `voluptuous` at
  top level instead of via `pytest.importorskip`, breaking test collection on
  the CI runner (which has no HA installed). The shipped integration was
  unaffected. Matched the repo's skip-in-bare-env test convention.

## v1.39.2 — 2026-07-11 — patch — CRITICAL setup fix

**Fixes a setup crash introduced in v1.39.1 — the integration failed to load.**
A stray extra argument in the `dismiss_watering_advice` service registration
raised `TypeError: async_register() got multiple values for 'schema'` during
setup, so everything registered after it (the WebSocket API, health.json view,
and the sidebar panel) never came up — the sidebar entry disappeared and the
panel/API 404'd. (The watering coordinator itself still started, so schedules
kept running.) Fixed the registration; added an AST regression test that fails
the build if ANY `services.async_register` call ever has the wrong number of
positional arguments again. If you were on v1.39.1: update to v1.39.2 and
restart; the sidebar returns.

## v1.39.1 — 2026-07-11 — patch

- **"Test connection" for the vision endpoint** (Settings) — probes the
  configured endpoint with a tiny request and shows ✓ Connected / ✗ error
  inline, so a bad URL or model name surfaces before your first Identify.
  New response-returning service `test_vision_endpoint`.
- **README: "Local AI setup"** — accurate walkthroughs for all three local-AI
  surfaces (species-ID endpoint, vision-health job, watering-advisor job).

## v1.39.0 — 2026-07-10 — minor — the "app complete" release

**The full smart-watering loop, closed.** Gap-aware scheduling, real delivered-
water math, and the approval-gated LLM watering advisor — plus a chained-run
loss fix. 4-model reviewed (Grok + Gemini clean; Claude's adversarial gate
found 4 watering-critical defects in the new restart/insertion interplay, all
fixed pre-release with regression tests proven to fail against the old code).

- **Gap-aware short-run insertion** — a short scheduled run now slots into a
  long chunked run's idle inter-block gap instead of deferring for hours.
  One-valve-at-a-time is enforced with margins on both sides, proven
  minute-by-minute in simulation; restart-ghost plans, over-cap runs, rain
  lockout, and concurrent resumes are all explicitly guarded (the 4 gate fixes).
- **Chained-run loss fix** — the second of two short runs deferred behind a
  big-gap chunked run is no longer silently lost (rescue via displaced-
  occurrence ledger; skip-don't-backfire preserved through rain lockout).
- **Delivered-water math** — installed drips (count × GPH × runtime) now show
  what each plant actually receives vs its need (OK/UNDER/OVER) in the yard
  report, alongside the recommended set.
- **LLM watering advisor** — an external job (your LLM host; Qwen on the mini)
  reads health.json and proposes at most 6 items in exactly two shapes: move a
  schedule's start time, or resize a plant's drip set toward its real need. A
  server-side rail bounds everything (unknown ids dropped, HH:MM enforced,
  values clamped); the panel's 🤖 advisor card applies each item ONLY when you
  tap it, through the same validated services you use manually.
- 58 new tests since v1.38.1 (624 total).

## v1.38.1 — 2026-07-10 — patch — IMPORTANT watering fix

**Chunked-run blocks 2..n never fired on modern HA (2024.5+).** The block timer
callback ran in a worker thread; HA's thread-safety guard raised RuntimeError
before the block could dispatch — so a long run delivered only its FIRST 58-min
block of water, and run history only ever showed "(block 1/N)" (the symptom
that surfaced this). Confirmed in the live HA log. The same defect silently
disabled the restart-resume path and the post-install reminder. All four call
sites are now proper event-loop callbacks; every block dispatches, waters, and
records its own "(block i/n)" history row, closed by its own auto-stop.
+3 regression tests incl. a job-type lock (572 total).

## v1.38.0 — 2026-07-09 — minor

**Photo-first plants: take a picture, get a plant.** (Also ships the unreleased
v1.37.1 ✓-Saved fix below.) "📷 Add from photo" is now the primary Yard action:
pick the zone it's watered by (plus optionally its drip emitters — count × GPH),
snap or choose a photo (phones open the camera), and the vision model fills the
rest — name, species, water-use category, a canopy estimate from the photo,
light range — and seeds the starter care plan, all auto-applied on the new
plant and all editable afterwards. EXIF GPS still auto-places the map marker.

- **Installed drip emitters on every plant** (count × GPH, both-or-neither,
  clearable) — the ground truth for delivered-water math; shown on the plant
  ("Drips: N × X GPH") and editable in the form.
- Species suggestions now include a photo-based **canopy estimate**;
  `apply_species_suggestion` gains `apply_canopy` (off by default — applying a
  suggestion never clobbers a user-entered canopy; the photo-first flow opts in).
- 4-model review (Grok/Gemini/Claude) — fixed pre-release: a duplicated
  schema/registration that silently dropped the emitter fields (critical),
  one-sided emitter input crashing instead of validating (high), photo-store
  failure stranding a photo-less guess-record with a false success notice
  (medium), no way to clear emitters, and a name-length mismatch.

## v1.37.1 — 2026-07-09 — patch

- **Vision-endpoint save now confirms visibly** — the Save button flips to
  "✓ Saved" for a moment after a successful save (it previously saved silently,
  which read as doing nothing).

## v1.37.0 — 2026-07-09 — minor

**"Plant Brain": photo → species identification + one-tap care sheet, on your
own GPU.** Point the integration at a local OpenAI-compatible vision endpoint
(Settings → Vision endpoint; e.g. Ollama on a LAN box), tap 🔍 Identify on any
plant with a photo, and a bounded SUGGESTION lands on the plant — species +
common name, confidence, sunlight class, temperature tolerance, WUCOLS category,
care-plan preset, watering/fertilizing cadence. Apply sets species + optimal-lux
range + WUCOLS and seeds the starter care plan in one tap; Dismiss discards.
Nothing applies without you. New rail `species_id.py` bounds every field
(enum/isinstance guards, control-char + bidi stripping, finite-number checks);
a tampered store degrades to "no suggestion", never a crash. Also: new official
icon (smart-home + water drop). 4-model review (Grok/Gemini/Claude; Qwen
timed out) — both HIGH gate findings fixed pre-release (vision endpoint
persistence; unhashable-enum load crash), plus response-size cap, path
containment, and text-sanitizer hardening. 569 tests.

## v1.36.0 — 2026-07-08 — minor

**Stress triangulation + one-tap care plans.** (Also carries the v1.35.1
yard-map fix below — released together as one tag.)

- **Light verdicts join the watering diagnosis** as corroborating signs: a
  plant surveyed at MORE light than optimal raises water demand (and scorch
  can mimic underwatering); LESS light means slower-drying soil and
  corroborates overwatering. Light alone never trips a verdict — soil
  evidence stays in charge. Fresh verdicts (<=120 days) only.
- **Vision job context**: health.json now carries each plant's species, lux
  range, and latest light verdict; the NAS vision job appends them to its
  prompt so health assessments account for the plant's light situation.
- **One-tap care plans**: `seed_care_plan` service + panel row — pick
  tree / shrub / flower / cactus & succulent / grass and the starter
  fertilize/prune/mulch/inspect reminders are created (idempotent).

## v1.35.1 — 2026-07-08 — patch

**Fixes "unable to fetch" on yard-map setup.** Esri's World Imagery export
service changed server-side: it now returns HTTP 500 for any request sharper
than its imagery cache (~0.3 m/px) instead of upsampling — a ~60 m residential
yard at 1536 px asked for 0.04 m/px, so every fetch failed. The service now
fetches at the sharpest scale Esri will serve (`safe_export_size`, floor
0.3 m/px — verified live against the measured 0.25-works/0.22-fails cliff) and
upscales locally with Pillow for crisp display. The stored bbox is unchanged,
so existing plant-marker positions and GPS auto-placement are unaffected.

## v1.35.0 — 2026-07-08 — minor

**Plant-care bundle: light surveys with a roaming lux sensor, recurring care-task
reminders, species on plant records, and an advisory over/under-watering diagnosis
card.** Feature set modeled on the best of the consumer plant-care apps
(Picture This / SmartyPlants), adapted to an irrigation controller that can act on
its own data. All new surfaces are advisory — nothing here changes watering.

- **Light surveys (roaming lux sensor).** Each plant can carry an optimal
  illuminance range (`set_plant_light_range`, or presets in the panel). Place a
  portable lux sensor (e.g. an ESP32/VEML7700 Zigbee stake) at the plant and
  `start_light_survey` samples it once a minute for a timed window (default
  10 min), then stores min/avg/max + a verdict — too little / optimal / too much
  light — on the plant (bounded history, newest-first) and notifies the result.
  New rail `light_survey.py` bounds every stored value; a flaky sensor degrades
  to a failed-survey notice, never a stored lie.
- **Care-task reminders.** Recurring non-watering care (fertilize / prune / mulch /
  inspect / custom) per plant or zone with last-done tracking (`add_care_task`,
  `update_care_task`, `delete_care_task`, `complete_care_task` + a panel card).
  Due tasks notify and re-nag weekly until marked done; completing re-arms the
  interval from today. New pure module `care_tasks.py` + its own storage key.
- **Species on plants.** `add_plant`/`update_plant` accept a free-text `species`
  (common or scientific name) shown in the plant editor.
- **Watering diagnosis card.** New `watering_diagnosis.py` rail cross-checks a
  zone's current moisture vs thresholds, its 14-day run history (completed /
  already-moist skips / aborted), and vision-health concern keywords, and renders
  a Signs → How to confirm → Suggestions card (🩺 Diagnose on each zone row).
  Soil evidence outranks keywords — vision concerns alone never trip a verdict;
  conflicting evidence reports "unknown" with a sensor sanity-check prompt.
  Advisory only: it suggests schedule changes, it never applies them.
- New WS commands: `list_care_tasks`, `watering_diagnosis`; `list_plants` now also
  returns live light-survey progress. All admin-gated like the rest of the API.

## v1.34.0 — 2026-07-07 — minor

**Fixes a real watering outage: after an app update restarted HA mid-run, short
schedules (a birdbath on its own water line) silently stopped firing.**

- **Independent-supply zones.** A zone can now be marked as being on its own water
  line (config `independent_zones`) — it is exempt from one-zone-at-a-time
  serialization, so it fires on schedule, concurrently with any other zone, and
  never blocks (or is blocked by) the shared controller. This is the correct model
  for a birdbath fill that doesn't share the drip manifold's pressure; its midday
  runs were being deferred behind the multi-hour Citrus/Trees runs and dropped.
- **Orphaned-session self-heal.** A chunked run interrupted before its final block
  (e.g. an HA restart mid-sequence) never cleared its run session; the stale record
  then *phantom-reserved* the one-zone controller for its whole original window,
  silently blocking other zones. Finished sessions are now pruned every tick (and on
  the next tick after a restart), so an interrupted run can no longer starve the yard.
  This is the direct cause of the birdbath outage after the HACS update to v1.33.

Also rolls up the watering-core + vision-job hardening from the 4-model loop review
(Claude + Grok + Gemini + Qwen, adversarially verified) — no regressions, every
prior guard re-verified intact:

- **Fixed: auto-soak could truncate a live same-zone run.** The soak *re-cycle*
  branch was missing the "this zone's valve is already on → let the run finish"
  guard that the first-cycle branch has, so a soak cycle-2 firing during the soak
  wait could supersede and cut short a scheduled/manual run on the same zone
  (under-watering). Added the matching guard; both soak branches now agree.
- **Fixed: hot-weather boost could silently drop a run on the hottest days.** A
  long base run × a large boost could exceed the 480-minute cap; because the run
  is dispatched fire-and-forget, the boundary's rejection was raised in a detached
  task and swallowed — the run just vanished. The boost is now clamped to the cap
  before dispatch. `MAX_SCHEDULE_DURATION_MIN` moved to `const.py` so the boundary
  and the boost share one ceiling.
- **Hardened the external vision-health job** (`tools/vision_health_job.py`):
  rejects any `/local/` photo path containing `..` (defense-in-depth path-traversal
  guard, matching the job's "never trust health.json" design), and a non-numeric
  `VH_MAX_PLANTS` now falls back to the default instead of crashing at import.
- +4 regression tests driving the real coordinator paths (511 total).

## v1.33.2 — 2026-07-05 — patch

- **Fixed: the Today screen showed the wrong version (stuck at "v1.19.0").** The panel's
  on-screen version was a hardcoded JS constant that was never bumped past v1.19.0, so a
  correctly-installed newer version still displayed 1.19. Now shows the real version, and
  `release.sh` gates on it so it can't drift again.
- Rolls up the packaging/CI fixes that landed after 1.33.1: `hacs.json` reduced to the
  form current HACS accepts (dropped `render_readme`), all number-selector `step`s use
  `any` (hassfest), and the vision-health actuation filter broadened + NFKC-normalized.

## v1.33.1 — 2026-07-03 — patch

- **Vision-health: a NaN/Inf confidence can no longer be stored.** A model returning a
  non-finite confidence used to slip past the clamp and get written to `.storage` as
  invalid JSON (`NaN`), which could corrupt the plant store. It now falls back to the
  default, mirroring the codebase's existing `math.isfinite` discipline. (Found by an
  independent Claude review pass; the external Grok/Gemini/Qwen panel had missed it.)
- Broadened the advisory actuation-phrase filter (open/enable/trigger/begin/energize/
  engage) — cosmetic; the "advisory only" guarantee is structural, not regex-based.
- **CI:** trimmed `hacs.json` to the fields the current `hacs/action` schema accepts
  (dropped `country`, bumped the min-HA hint) so HACS validation on `main`/tags passes.

## v1.33.0 — 2026-07-03 — plant vision-health + full-app hardening

### Added — biannual plant vision-health (advisory)

- **Plants can be checked by a local vision model over time.** A new
  `set_plant_health` service stores a structured health verdict on a plant (state,
  confidence, changes-since-last, concerns, suggested care); the plant editor shows
  the latest verdict, and a concern fires an "important" notification. The health feed
  (`health.json`) now lists each plant's prior verdict, whether it's **due for review**,
  and the exact photos to compare — so an external job knows what to assess.
- **Safety rail.** The verdict is bounded server-side (`vision_health.validate_verdict`)
  before storage: an out-of-range state becomes "unknown", confidence is clamped, text
  is truncated + list lengths capped, and any care/concern item that reads like a
  control instruction (turn on / run_zone / a service call) is **stripped**. A
  hallucinating vision model can inform you; it can never smuggle in an action.
- **`tools/vision_health_job.py`** — a stdlib-only companion (deploy on your GPU/LLM
  host) that reads the feed, asks a local vision model (e.g. Qwen2.5-VL on the RTX
  5060) to compare each due plant's latest photo to a baseline, and posts the verdict
  back. Advisory only; never touches watering. See `tools/README.md`.

### Hardened — full-app multi-model review (security + stability)

A whole-app review (Claude multi-agent + Grok/Gemini/Qwen, adversarially verified)
found and fixed: **auto-soak now respects one-zone-at-a-time** (it could open a second
valve while another zone watered); **the schedule + run-history stores tolerate a
corrupt record** instead of failing the whole integration load; **moisture/weather
gates reject NaN/Inf** readings (they were silently over-watering); **quiet-hours is
validated** so a bad value can't suppress critical alerts or break startup; the
**health/calendar HTTP feeds require admin** (parity with the WS commands); a
**restart-resume freshness guard** stops it force-closing a newer run; the
**rain-lockout arms on a rising edge** so a daily-total sensor can't pin it on; plus a
frontend timer-leak fix and smaller cleanups.

## v1.32.0 — 2026-06-29 — photo DB, security hardening, one-zone serialization, daily plan

### Added — daily plan (advisory "Today's Plan", groundwork for the LLM scheduler)

- **A prioritized daily briefing of the day's watering.** Each day's planned runs
  are ranked by urgency — combining each zone's weekly water deficit, the current ET
  demand, and live moisture — so the driest / most heat-stressed zones surface first,
  and a saturated zone is flagged to **skip today**. It's **advisory only**: nothing
  about what actually fires changes (the scheduler, moisture/weather gates, and the
  one-zone resolver still own watering) — the plan is guidance, shown as a **"Today's
  plan" card** on the Today tab and exposed in the health feed for the LLM advisor.
- **A safety rail for the LLM advisor.** The local model may re-order the day by its
  own reasoning, but only within bounds: it must keep the same set of zones and can
  never un-skip a saturated zone or invent a run — otherwise the deterministic order
  stands. The model can make the plan smarter; it can't make it unsafe. 16 new tests.

### Added — one-zone-at-a-time across LIVE runs

- **A scheduled run now waits for a run already in progress instead of firing a
  second zone into it.** Rachio (and most controllers) water one zone at a time;
  the conflict resolver already serialized *scheduled* runs, but a **manual run**,
  or a run **resumed after a restart**, was invisible to it. Those in-progress runs
  are now fed to the resolver as fixed "committed" blockers (from the live run
  registry), so a due schedule is **deferred past them** — never overlapped. The
  block honors the inter-zone buffer at the boundary (a run scheduled right as a
  live one ends still lands a couple minutes later, not the same second), and a
  committed run is never re-fired even if it started moments ago. A run record with
  corrupt timestamps fails safe (it can't freeze all watering) but is now logged so
  the rare unsafe state is visible. 11 new tests; reviewed by a 3-model panel.

### Fixed — schedule editor number inputs no longer clip 2-digit values

- The compact hour/minute and per-zone duration boxes in the schedule editor were
  cutting off two-digit numbers ("30" showed as "3C") — the browser's number-spinner
  arrows plus padding left no room for the digits, especially in the HA macOS app's
  WKWebView. The spinner arrows are now hidden (the min/max/step already constrain the
  value) and the boxes are sized so the full number is always visible.

### Added — per-plant photo history (groundwork for biannual vision health)

- **Plants can carry a photo history** for monitoring health over time. A new
  `add_plant_photo` service stores an image (base64) under
  `www/complete_irrigation/plants/<id>/`, newest-first, capped per plant; the
  plant's first photo with embedded GPS can auto-place its map marker (EXIF-GPS),
  and every later update is tied to the **selected** plant (selection owns
  identity, manual drag owns position).
- **Photo upload + gallery in the Yard tab.** Editing a plant now shows an "Add
  photo" button and a thumbnail gallery of its history. Pick or snap a photo and
  the panel reads its GPS (if present), downsizes it client-side (longest edge
  1280 px, JPEG) to keep the upload small, and calls `add_plant_photo`. If the
  plant isn't placed on the map yet and the photo carries location data, it drops
  the marker for you — drag to fine-tune. The downsize re-encodes through a canvas,
  so the stored image carries no embedded EXIF/GPS.

### Security — recursive multi-model audit (Grok + Gemini + Qwen + Claude)

- **Access control, secure-by-default.** Services that mutate configuration,
  delete data, write files, or make outbound requests now require an **admin**
  user unconditionally (schedule/plant CRUD, the `set_*_config` setters,
  `start_establishment`, `clear_run_history`, `add_plant_photo`, `set_yard_map`).
  Operational controls a household member legitimately uses (`run_zone`,
  `stop_zone`, `run_schedule`, `set_schedule_enabled`, `set_zone_moisture`,
  `clear_rain_lockout`, `test_notification`) stay on the opt-in
  `admin_only_services` gate. The admin check **passes system/automation
  context**, so no Home Assistant automation is affected — only non-admin *users*
  are blocked from reconfiguring or destroying data.
- **Path-traversal hardening.** A plant `id` is used as a filesystem path
  segment, so it is now constrained to a safe slug (`[A-Za-z0-9_-]{1,64}`) at
  record construction *and* on `.storage` load — a tampered store entry with
  `../` / slashes / an absolute path is rejected (dropped on load), and
  `add_plant_photo` adds a realpath-containment check at the write itself.
- **Upload validation.** `add_plant_photo` (and the fetched yard aerial) now
  verify image **magic bytes** (JPEG/PNG/GIF/WEBP/BMP) before writing, so a
  crafted SVG/HTML payload can't be stored as a `.jpg` and served from `/local`
  (stored-XSS / content-sniffing vector).
- 11 new security tests; the audit ran three adversarial rounds to a clean
  consensus (all engines `secure`) and passed the HA Docker smoke test.

## v1.31.0 — 2026-06-27

### Added — 2D yard map with draggable plant markers

- **A new aerial yard map in the Yard tab.** "Set up yard map" fetches a high-resolution
  aerial photo of your property — **Esri World Imagery, no API key**, centered on your Home
  Assistant location — and caches it locally as the backdrop. Place each plant as a marker
  on the image and **drag it to its real spot**; positions persist.
- **Plants gain a map position.** `PlantRecord` now carries normalized `map_x` / `map_y`
  (each 0–1, independent of screen size); pre-v1.31 records load as "unplaced." Drag a
  marker (or tap an unplaced plant to drop it at center) and `update_plant` saves it.
- **New `set_yard_map` service** (center defaults to your HA latitude/longitude; optional
  `span_m`, default 60 m). The fetch is server-side and degrades gracefully — a network or
  service error leaves the previous map untouched and never crashes.
- **Georeferencing groundwork:** a pure, unit-tested `yard_map.py` converts between GPS
  coordinates and normalized map positions (exact + linear at yard scale). This is the same
  math future EXIF-GPS auto-placement will reuse to drop a marker from a photo's embedded
  location. The integration stays **dependency-free** (no imaging libraries).
- 12 new tests (georeferencing + plant coordinates).

## v1.30.0 — 2026-06-25

### Added — restart fail-over (resume an interrupted run)

- **If Home Assistant restarts mid-run, the run now resumes until its scheduled
  end** instead of being lost. Each in-progress run persists a session (its full
  duration + planned end); on startup the integration waits ~30 s for switch
  integrations to come back, then for each session: if it's still within its
  window, it resumes the **remaining** time (re-chunking a long run correctly,
  not just the current block); if it's already past its end, it closes the run
  out and forces the valve off. This also clears any "zombie" running record.
  Fails safe — a session with bad/missing data is closed (valve off), never
  resumed on a guess. A switch that's slow to reconnect is retried (bounded), not
  dropped; a zone waiting to resume shows as idle, never a false "Running".

### Fixed — run-state display fidelity

- **Today zone card no longer shows "Idle" while the schedule shows "Running
  now."** A chunked run's 30 s inter-block gaps (and Rachio state-poll lag) read
  the switch as off; the card now uses the active run/session — the same truth the
  calendar uses — so the two agree (and a rain/moisture/wind-gated run that never
  fired is not shown as running).
- **History triggers column de-cluttered.** It listed every gate on every row
  ("moisture, wind, hot_weather"), including disabled / no-effect breadcrumbs.
  Now only triggers that actually gated or adjusted the run are shown; the full
  blob is still available on expand.
- **Chunked runs collapse into one History row with a progress bar.** A long run
  delivered as N blocks ("Citrus (block 1/5)") is now one session row showing
  completed / total blocks, instead of N separate rows.

### Changed — CI

- HACS validation is scoped to pushes on `main` + tags (plus the daily schedule
  and manual dispatch). It no longer red-X's on transient feature-branch pushes
  whose ref is deleted at squash-merge.

## v1.29.0 — 2026-06-25

### Added — per-plant top-up recommendations on shared loops

- **The Yard report now recommends supplemental short runs for a plant that the
  loop's main schedule leaves under-watered** — the classic "thirsty plant on a
  shared loop" (e.g. a poor-soil potted plant that wants ~1 min/day sitting on the
  Shrubs loop). The fix for that plant is watering more *often*, not more emitters,
  so a top-up adds short whole-loop runs up to a daily cadence to close its weekly
  deficit.
- **Honest about the cost:** because running the loop waters *every* plant on it, each
  top-up reports the extra water its co-plants receive (e.g. "also waters Rosemary
  +25%"), so you can weigh a top-up against splitting the loop. When frequency alone
  can't close the deficit (the plant already runs daily, or the gap is too large even
  at a max-length top-up), it says so and points you to a dedicated loop / longer main
  run instead of inventing an absurd runtime.
- **Advisory by design:** top-ups are *computed and surfaced* (Yard tab + `yard_report`
  WS + `health.json`), not auto-fired — execution stays on the proven schedule path.
  Materializing a top-up as a real supplemental schedule is a planned follow-up.
- Pure logic in `hydraulics.recommend_topups()` (HA-free, unit-tested): 6 new tests
  (403 total).

## v1.28.0 — 2026-06-23

### Added — automatic reference ET from the weather forecast (FAO-56)

- **Reference ET (ETo) can now be computed automatically from your weather
  entity's daily forecast** instead of being entered by hand. Turn on
  *Auto reference ET from weather forecast* in the Yard tab (or pass
  `eto_auto: true` to `complete_irrigation.set_weather_config`) and the
  integration recomputes the weekly ETo daily at 03:00 — before the morning
  watering window — plus immediately when you toggle it on.
- **Physics:** full **FAO-56 Penman-Monteith** when the forecast carries humidity
  and wind; a temperature-only **Hargreaves** estimate when it doesn't (solar
  radiation is estimated from the daily temperature range when not measured). So
  it yields a sane ETo even on a sparse forecast. Computation is unit-aware
  (handles °F/°C and mph / km/h / kn / etc.) and uses your HA latitude + elevation.
- **Graceful by design:** `effective_eto()` falls back to your manual `eto_in_week`
  whenever auto is off, has never produced a value, is stale (older than 36 h — so
  a weather feed going dark can't strand watering on a days-old number), or is
  **outside the sane 0–10 in/week envelope** the manual field already enforces (so a
  flaky forecast — a provider field-swap or unit glitch — can never over-water the
  yard). The design math always gets a positive number; it never raises. The manual
  field becomes the labeled fallback when auto is on. A forecast spanning year-end
  is handled (day-of-year wraps 1–366 instead of tripping the ETo range check).
- **New `set_weather_config` fields:** `eto_auto` (bool) and `weather_entity`
  (which `weather.*` entity to read; defaults to the first available). The
  `health.json` feed gains an `eto` block (source / manual / auto value +
  timestamp / weather entity) for the LLM monitor.
- **Attribution:** bundles a trimmed copy of **PyETO** (FAO-56 / Hargreaves
  equations) by Mark Richards, BSD-3-Clause — see
  `custom_components/complete_irrigation/pyeto/LICENSE.txt`.

## v1.27.0 — 2026-06-22

### Fixed — run-history stays bounded between restarts

- **The 1000-record hard cap is now enforced on every insert**, not only at load.
  `prune()` (which also does age-based retention) runs only at coordinator startup,
  so between restarts `run_history` could grow past the cap — a slow leak that also
  made the new `health.json` scans O(n) in record count. `start_run` /
  `record_skipped` now trim the oldest records beyond `HARD_RECORD_CAP` on insert,
  so the list is always bounded. (Surfaced as a LOW finding by the v1.26
  health-endpoint security gate; the stale "pruned on each tick" comment is
  corrected.)

## v1.26.0 — 2026-06-22

### Added — health.json status feed (foundation for the LLM monitor)

- **New read-only endpoint `GET /api/complete_irrigation/health.json`** exposing
  everything a watchdog needs to enforce "every plant gets its water, every time":
  the schedules + cadence + each schedule's next planned run; the plants on each
  loop with their drips / volume (WUCOLS x ETo design); recent run outcomes + what
  is running now; and a **pre-computed list of misses** (aborted / skipped / short
  runs in the last 24 h) so a consumer has a deterministic alarm signal even when
  the LLM is unavailable.
- `requires_auth=True` (same as the iCal feed) — schedule / plant / occupancy data
  leaks landscaping patterns, so the feed is not reachable unauthenticated; a
  monitor authenticates with a long-lived access token.
- Pure helpers `health_view._detect_misses` / `_cadence_summary` covered by
  `test_health_view.py`. This is the first half of the LLM irrigation monitor; the
  mini-side watchdog (Qwen reasoning against the prime directive) consumes it.

### CI

- HACS validation no longer runs on `pull_request` events. `hacs/action` re-fetches
  the PR head branch, which 404s ("branch removed / not compliant") if the PR was
  merged + branch-deleted while the job was queued — a spurious red on the closed
  PR. Push/main/tag runs still validate the structure.

## v1.25.0 — 2026-06-21

### Added — long runs delivered in controller-cap blocks (batch runs)

- **Runs longer than the controller's per-activation cap are now split into
  back-to-back blocks.** Rachio (and similar cloud controllers) cap each zone
  activation at a fixed number of minutes (~60); v1.24 stopped rejecting long
  runs, but a single >60-min activation is still truncated by the controller. A
  long run is now delivered as cap-sized **blocks** with a short **gap** between
  each (off -> gap -> on = a fresh activation the controller accepts, with its
  manual-run timer reset). Example: Trees (300 min) -> `[58, 58, 58, 58, 58, 10]`,
  six blocks, ~302 min wall-clock. The run history records each as
  *"Trees (block 3/6)"*.
- **Chunking lives in `run_zone`** — the single service both scheduled
  (`_fire_run`) *and* manual runs funnel through — so a manual "Run Now" of a
  long duration chunks identically. Each block re-uses the normal single-
  activation path (auto-stop + external-off monitor per block); a run within the
  cap takes that path unchanged.
- **Default block size is 58 min**, two minutes under Rachio's 60-min limit so
  our auto-stop ends each block before Rachio's own cutoff (no boundary race).
  Tunable per install via two new `set_general_config` keys:
  `controller_max_run_minutes` (block size) and `block_gap_seconds` (gap).
- **Schedule editor notice:** when a schedule's duration exceeds the controller
  cap, the editor now shows how many blocks it will be split into and why
  (Rachio's per-zone limit).
- **Manual "Run Now" cap raised to 8 h** in the panel (was 60 min), so a manual
  deep-watering run can be requested at full duration and chunked.
- **Stop / delete / reload truly stop a chunked run.** Each block timer is tracked
  and the sequence is tagged with a per-zone generation; pressing Stop, deleting
  the schedule, or reloading the integration cancels every pending block (and a
  block that already slipped onto the loop re-checks the generation before
  firing), so the valve can never re-open after you stop a long run. A new run on
  a zone supersedes any still-pending sequence.

## v1.24.0 — 2026-06-21

### Fixed — long schedules never fired (the bug starving the deep-watering zones)

- **CRITICAL: any scheduled run longer than 60 minutes was silently rejected
  and never ran.** `run_zone` — the single service every run (manual *and*
  scheduled) dispatches through — capped `minutes` at a 60-minute "manual safety
  cap" (both the voluptuous schema and `validate_run_duration`). Because
  `coordinator._fire_run` fires scheduled runs through that same service, every
  schedule over 60 min was rejected *before it could start*: **Shrubs (135),
  Citrus (240), and Trees (300) produced zero run records and delivered no
  water**, while the short zones (grass, garden, 60-min Flowers) ran fine. Plants
  starved silently. The cap is now the schedule maximum (`MAX_SCHEDULE_DURATION_MIN`
  = 480 min / 8 h), so long deep-watering schedules fire. (Rachio's separate
  60-min *per-activation* hardware cap is handled by the v1.22 external-off
  ride-through.) Regression tests added for both the schema and the duration
  validator.

## v1.23.0 — 2026-06-18

### Added — plant-aware irrigation (the "Yard" tab)

A new **🪴 Yard** tab turns the integration from a scheduler into a drip-design
assistant: tell it what plants are on each zone and it sizes the emitters so
every plant gets the right amount of water — even when they share a loop.

- **Plants.** Add/edit/delete plants (name, **WUCOLS** water-use category,
  canopy area, and the zone/loop they're on) via new `add_plant` /
  `update_plant` / `delete_plant` services. Persisted in `.storage`.
- **Reference ET.** `set_weather_config` now takes `eto_in_week` (+ optional
  `drip_efficiency`) — the climate driver for the water math. Manual for now.
- **Per-loop design report.** For each loop the Yard tab shows every plant's
  weekly need, the **recommended emitter set** (e.g. "2×2 GPH"), delivered
  water, and an OK / UNDER / OVER badge — using the standard landscape formula
  `need = ETo × plant_factor × area × 0.623 / drip_efficiency`, then sizing
  emitters to the loop's shared runtime.
- **Honest warnings.** It flags what emitter tuning *can't* fix: plants too
  mismatched to share a loop ("split the loop"), a loop whose total flow
  exceeds the line capacity, and a zone that has plants but **no schedule
  watering it** — instead of emitting a confident-but-wrong config.
- New websocket reads `list_plants` and `yard_report` back the panel.

All new logic is pure + unit-tested (hydraulics core, plant store, design
bridge); the storage load path rejects non-finite/oversized values and skips a
single corrupt record rather than failing the whole load. Pre-publish security
gate run (privacy scrub + adversarial audit): zero blockers.

## v1.22.0 — 2026-06-16

### Fixed — long runs survive the Rachio per-zone cap

- **A run no longer dies at the controller's manual-run cap.** Rachio stops
  a zone at its configured "manual run minutes" (e.g. 60), so a long
  Complete Irrigation run (Trees 270, Citrus 240, Shrubs 135) used to abort
  the moment Rachio cut it. The external-off guard now distinguishes a
  **healthy cap-stop** (the zone ran at least `EXTERNAL_OFF_HEALTHY_RUN_SECONDS`
  = 120 s before stopping) from a quick flap/fault: on a healthy stop it
  **re-asserts the switch on AND refills the re-assert budget**, so the run
  rides cap after cap all the way to its full CI duration. A zone that
  *can't* stay on past the threshold still spends the bounded budget and
  aborts quickly — no infinite hammering of a genuinely dead valve, and a
  run that reaches its deadline always stops (no overrun).
- **Why this matters with your Rachio setting:** Rachio rejects a
  manual-run value above its own max (~180), so you can't just raise it to
  cover a 270-minute zone — setting it to 400 makes the *start command fail*
  outright. With this change you can leave it at a safe value (60) and CI
  re-asserts through the cap to deliver the full run. (You can also raise it
  to Rachio's ceiling, e.g. 120/180, to reduce the number of re-asserts.)
  Best paired with Rachio **Cycle & Soak off** for those zones, so CI owns
  the timing instead of fighting Rachio's pauses.

## v1.21.0 — 2026-06-16

### Fixed — no more bogus "switch turned off externally" aborts

- **A zone reporting "off" mid-run is now debounced, not instantly aborted.**
  Root cause (confirmed from the recorder): cloud integrations like Rachio
  flap a zone "off" for 2–3 seconds right after we turn it on — a stale
  cloud poll racing our optimistic state update. The zone is *physically
  running*; the "off" is a lie. The old monitor aborted on that first off
  event, so runs died at 0–3 minutes (weeks of Shrubs/Flowers/Back-Grass
  aborts). Now a mid-run off waits `EXTERNAL_OFF_DEBOUNCE_SECONDS` (90 s),
  re-reads the live state, and:
  - **back on** → the flap self-corrected, the run continues untouched;
  - **still off, attempts left, before deadline** → **re-assert** the switch
    on (up to `EXTERNAL_OFF_MAX_REASSERTS` = 2) to recover a genuine drop;
  - **still off, out of attempts / past deadline** → abort with an
    actionable "Run remainder / Open Logbook" alert.
- Decision logic extracted to a pure, unit-tested `run_guard` module. The
  run's auto-stop deadline still governs total runtime, so re-asserts can't
  extend a run. **Note:** to stop a CI-managed run, use CI's Stop button —
  a manual off elsewhere may be re-asserted while the deadline stands.

## v1.20.0 — 2026-06-16

### Changed — scheduling never drops a run

- **No more silently dropped runs.** When too many schedules overlap for
  one-zone-at-a-time, the conflict resolver used to mark the squeezed run
  `skipped: cascade-cap` and drop it entirely (this is what stranded
  "Garden Morning" on a multi-giant morning). It now **defers the run late
  and still fires it** — a run is never dropped, only delayed. A run that
  lands past the cascade cap is tagged `deferred-late`.
- **Planning window now spans the longest run.** The resolver's look-back
  was a fixed 2 hours, so it was blind to a 4–5 hour Trees/Citrus cycle
  that began earlier and was still running — and would let another zone
  fire into a valve the controller still had open. The window is now sized
  to the longest enabled run (`max(2 h, longest run + buffer)`) on both
  sides, so long runs are seen and everything serializes around them.
- **Late-run alert.** When a run is deferred past the cap, a notification
  fires ("running late — the schedule is oversubscribed; consider spacing
  your start times"), honoring `notify_on_missed`. The run still waters.

### Added (engine — staged, not yet enabled)

- The resolver can **compress** the long runs (down to a `compress_floor_pct`
  floor, default 70%) to keep a squeezed run closer to on-time, and treats
  already-firing runs (`REASON_COMMITTED`) as fixed busy intervals to route
  around. This is fully built and covered by a 4 000-scenario property
  fuzz plus a multi-tick firing simulation (no run lost, no double-booking),
  but is **held off in v1.20.0** (`compress_floor_pct=100`) until in-progress
  run tracking lands in v1.21 — shrinking a run that has already started
  could otherwise fire a zone into a still-running one.

## v1.19.0 — 2026-05-31

### Added

- **Auto-soak recovery.** Per-zone closed loop (Sensors editor → "Water
  automatically when below Min %"): when effective moisture drops below
  `min_pct`, run the zone for *Run (min)* (default 10), wait *Soak wait*
  (default 30) for absorption, re-read the sensors, and repeat until
  moisture recovers — capped at *Max cycles* (default 4). On give-up:
  notification + 6 h cooldown, so a stuck-low sensor can't water all
  day. Paused during rain lockout; skips zones already running; runs
  appear in History as "Auto-soak cycle n/N" with a triggers blob.
  Abandoned (safely) across HA restarts.
- **Per-sensor "in avg" toggle.** Each selected moisture sensor in the
  Sensors editor gets an "in avg" mini-checkbox. Unchecked = the
  reading stays visible everywhere (chips, tiles, tooltips — marked
  "excluded from analysis") but is filtered out of the combine/average
  used by the moisture gate and auto-soak. For sensors that
  consistently read wrong and skew the math. Excluding *all* sensors
  is blocked in the editor (use "Ignore moisture" instead). New
  `moisture_excluded` field on `set_zone_moisture`.

## v1.18.4 — 2026-05-31

### Added

- **Per-zone "Ignore moisture for watering decisions" toggle** (Sensors
  editor). When on, the moisture gate is a no-op for that zone: no
  saturated-skip, no runtime boost/reduction, and "Skip run if no
  moisture reading" is moot. Sensors stay bound, so the Zones-tab chips
  and Today tile keep showing live readings — now with a "· gate off"
  badge (and the low-moisture red flag is suppressed, since the gate
  won't act on it). History records `moisture: {disabled_by_config}`
  in the triggers blob so bypassed gates stay auditable. New
  `moisture_disabled` field on `set_zone_moisture`.

## v1.18.3 — 2026-05-31

### Fixed

- **Mobile: page no longer snaps to the top while reading.** Every
  render rebuilds the shadow DOM via `innerHTML`, resetting all scroll
  containers to 0. Background renders (HA state updates, the 60s
  now-line tick on Today) were yanking scrolled users back to the top
  — most visible on mobile. Now: (a) scroll positions of `main`, the
  day-calendar columns, modals, and other internal scrollers are
  captured before each render and restored after; (b) background
  renders are deferred while the user is actively scrolling so
  momentum isn't killed mid-flick; (c) tab switches still land at the
  top (restore is keyed to the section in the DOM).

## v1.18.2 — 2026-05-31

### Fixed

- **Sensor search filter actually hides rows.** The v1.17.7 filter set
  `row.hidden = true`, but the author rule `.sensor-pick{display:flex}`
  overrode the UA `[hidden]{display:none}` rule, so rows never hid.
  Added `.sensor-pick[hidden]{display:none}`.

## v1.18.1 — 2026-05-30

### Added

- **Moisture min/avg/max on the Today zone tiles.** Multi-sensor
  zones: `💧 33% avg · 22 min · 41 max · 3 sensors`; single-sensor:
  `💧 33% (min 21%)`. Red when avg is below the zone's configured
  `min_pct`. Hover shows the per-sensor breakdown.

## v1.18.0 — 2026-05-30

### Added

- **Schedule color-coding.** Each schedule can be assigned a color from
  a 12-swatch palette in the editor. Surfaces: left-edge stripe on the
  Schedules tab, tinted pills on the day calendar. Color flows to the
  calendar via the `list_planned_runs` WS endpoint. `Schedule.color`
  field (hex string or None).
- **Fail-closed moisture option.** Per-zone "Skip run if no moisture
  reading" toggle (Sensors editor). When on, a scheduled run is
  skipped if *every* moisture sensor for the zone is offline, instead
  of watering blind. Default off (legacy fail-open). Individual
  offline sensors were already excluded from the combined reading;
  this governs the all-dark case.

## v1.17.14 — 2026-05-30

### Fixed

- **Missing notify target logs at WARNING, not ERROR.** When a
  configured `notify.<service>` no longer exists (uninstalled
  integration), `_push_now` now catches `ServiceNotFound` and logs a
  helpful warning instead of an ERROR traceback. Genuine delivery
  failures still log ERROR.

## v1.17.13 — 2026-05-30

### Added

- **"▶ Run" button on each schedule row.** Executes the schedule's
  full run sequence on demand (multi-zone chains fire zone-by-zone
  with the inter-zone buffer). Bypasses weather gates (manual
  override). New `run_schedule` service. Honors the admin-only-services
  guard.

## v1.17.12 — 2026-05-24

### Fixed

- **Sticky Cancel/Save in modals actually visible.** v1.17.9 set
  `bottom: -24px` on the sticky footer, which pushed it 24px *below*
  the visible scroll viewport — buttons went offscreen on tall modals
  (Schedule editor). Now `bottom: 0` + `padding-bottom: 0` on the
  modal. Applies to every modal.

## v1.17.11 — 2026-05-24

### Security

- **Opt-in admin-only services (G3).** New `admin_only_services` flag
  (Settings → Security, default off). When on, all 15 hardware /
  CRUD service handlers require an admin caller; system-initiated
  calls (our own notification action handlers) always pass through.

## v1.17.10 — 2026-05-24

### Security

- **Admin-only guard on 3 WS commands (G1+G2).** `list_planned_runs`
  (added v1.16.0, missed the guard), `list_schedules`, and
  `get_active_runs` are now `@require_admin` — consistent with the
  admin-only panel.

## v1.17.9 — 2026-05-24

### Fixed

- **Tall modals scroll.** `.modal` capped at 90vh with internal
  scroll. (Sticky-footer positioning was corrected in v1.17.12.)

## v1.17.8 — 2026-05-23

### Added

- **Cut-short notifications.** When a scheduled run is turned off
  externally at <90% of planned duration, send a notification with
  "Run remainder" + "Open Logbook" actions. New `notify_on_aborted`
  toggle.

## v1.17.7 — 2026-05-23

### Added

- **Live search above each sensor list** (soil / temperature /
  humidity) in the Sensors editor. Filters by friendly name + entity
  id as you type; no re-render so checkbox state + focus persist.

## v1.17.6 — 2026-05-23

### Fixed

- **Info-bubble (ⓘ) tooltips work on touch + show instantly.**
  Replaced the native `title` attribute (delayed on desktop, silent
  on touch) with a custom popover shown on hover / focus / tap.

## v1.17.5 — 2026-05-23

### Fixed

- **update_schedule accepts empty weekdays** for interval /
  interval_hours modes. The strict `vol.Length(min=1)` blocked editing
  non-weekdays schedules (e.g. saving Bird Bath with the new
  ignore-gates toggles).

## v1.17.4 — 2026-05-23

### Fixed

- **WS `list_planned_runs` had the same UTC bug as v1.17.1.** The day
  calendar display showed schedules at the wrong time even after the
  coordinator firing was fixed. Now converts to local before planning.

## v1.17.3 — 2026-05-23

### Added

- **Per-schedule "ignore weather gates" toggles** (`ignore_wind`,
  `ignore_hot_weather`, `ignore_rain_lockout`). Useful for fixed-fill
  zones like a bird bath. Default off.

## v1.17.2 — 2026-05-24

### Improved

- **Clearer "now" line on the day calendar.** Was a 2px red line with
  hover-only tooltip; now a 3px line with a pinned `8:34 AM` label chip
  on the left edge, a subtle 2.4s pulse for visibility, and an
  auto-tick that re-renders Today every 60 s so the line drifts down
  on its own (the tick runs only while Today is open and stops itself
  on tab change / panel disconnect).

## v1.17.1 — 2026-05-24

### Fixed (critical)

- **Scheduled runs fired ~UTC-offset hours early.** Coordinator's
  `_tick` callback receives `now` from `async_track_time_interval` as
  a UTC datetime. The pure-logic planner used `from_dt.tzinfo` to
  localize each schedule's `start_time`, so a user-entered "14:30"
  became "14:30 UTC" — which fires at 07:30 in MST/PDT (UTC−7),
  exactly the 7-hour offset users reported. Fix: convert `now` to
  local via `dt_util.as_local()` at the top of `_tick`, and convert
  the persisted `_last_tick` on startup so post-fix restarts don't
  reintroduce the offset. Bug has existed since v0.x; only became
  visible when daytime-anchored schedules were created. Added
  `test_planner_localizes_start_time_to_from_dt_tzinfo` regression
  test (existing tests used naive datetimes and couldn't catch it).

## v1.17.0 — 2026-05-23

### Added

- **Missed-run recovery via actionable "Run now?" notifications.**
  When a scheduled run is skipped (conflict resolver, moisture / wind /
  rain gate, or HA was down at the firing minute), the integration
  sends a notification with a "Run now (X min)" action button. Tapping
  it runs the zone with the schedule's original planned duration.
  Mechanism: action payload packed into the Companion notification's
  `data.actions`; `mobile_app_notification_action` event listener
  catches the tap and calls `run_zone` with the original parameters.
  Non-Companion notify targets (Telegram, etc.) get plain text — no
  buttons but the notification still arrives. New
  `notify_on_missed` setting (Notifications tab → toggle, default on).
- **Restart-missed runs are now caught.** `_last_tick` persists to the
  config blob every minute. On startup, if the saved tick is ≤5 min
  old, the coordinator resumes from there instead of "now" — runs in
  the gap get processed normally. Long outages (>5 min) still fall
  back to "now" so a half-day outage doesn't burst-fire every missed
  run.
- **Today screen "N runs skipped today" banner.** Soft-yellow banner
  at the top of Today when any of today's history records are SKIPPED.
  Click → History tab pre-filtered to today's skips.

## v1.16.2 — 2026-05-23

### Added

- **Copy button on each schedule row.** Edit / Copy / Delete. Copy
  opens the editor pre-filled with a clone of the source: id cleared
  (save creates a new schedule), name suffixed `" (copy)"`, all
  fields copied (zone_steps, weekdays, mode, interval settings,
  active period). Two-click flow for second daily runs.
- **Conflict-resolver skips now recorded in History.** Previously the
  tick loop just `_LOGGER.info`'d when the resolver dropped a run
  (e.g. `skipped:cascade-cap`); now those drops also write a SKIPPED
  record so they're visible in the History tab like any other skip.
  Closes the gap that hid silent drops.

## v1.16.1 — 2026-05-23

### Fixed

- **`_panel_version` no longer blocks the event loop.** Was reading
  `manifest.json` synchronously during `async_setup_entry`, which
  HA 2025+ flags as a blocking call. Replaced with
  `async_get_integration(hass, DOMAIN).version` — no file I/O, just
  a dict lookup against HA's loader cache.

## v1.16.0 — 2026-05-23

### Fixed (correctness)

- **Frontend planner dedup via new WS endpoint.** Today calendar +
  Zones strip re-implemented schedule expansion in JS, ignoring
  `start_date`, `repeat_annually`, configurable `zone_buffer_seconds`,
  and conflict resolution — so the panel could show runs that
  wouldn't fire (or miss runs that would). New
  `complete_irrigation/list_planned_runs` WS endpoint returns
  server-side `next_runs() → resolve_conflicts()` output, cached
  client-side by local date. Schedule mutations invalidate
  automatically.

### Refactored

- `_fire_run` (158 lines) split into 3 gate-evaluator helpers
  (`_evaluate_moisture_gate`, `_evaluate_wind_gate`,
  `_evaluate_hot_weather_gate`).
- `Schedule.__post_init__` (60 lines) split into per-mode validators.
- 4 pure-logic helpers extracted from `coordinator.py` into new
  `coordinator_logic.py` (shrinks the HA-coupled file).
- `handle_run_zone` extracted `_notify_zone_failed` and
  `_record_run_start_to_history`.
- `conflict_resolver`: extracted shared `_apply_defer` (was
  copy-pasted in 3 policies); `DEFAULT_CASCADE_CAP_MINUTES` derived
  from `DEFAULT_CASCADE_CAP_HOURS` in const.py.
- `set_general_config` switched from if-arm junk-drawer to
  `_GENERAL_CONFIG_FIELDS` table.
- `notifications.update_config` got an explicit allowlist + warning
  on unknown keys.
- `calendar.event` cached for 60 s — was running 30-day expansion on
  every HA poll.
- Inline imports promoted in `run_planner.py`; type annotations added.
- `DEFAULT_ZONE_{MIN,TARGET,MAX}_PCT` constants in const.py.
- Dead `due_runs` method + its tests removed.
- `PANEL_VERSION` constant (was duplicated in 10+ render sites).
- `fmtTimeOfDay` hoisted to module level (was inline-defined twice).
- `_stateSignature` now tracks every per-zone bound sensor + global
  weather sensors — Zones chips refresh on manually-bound sensors.
- `_renderExtraStepRow` no longer regex-mutates rendered HTML.

## v1.15.0 — 2026-05-23

### Added

- **Notification target editor.** Each notify target gets its own row
  with a dropdown of available `notify.*` services. + Add target /
  × remove. Stale targets (unloaded integrations) still appear with
  "(not loaded)" label so they can be removed cleanly.
- **Auto-discover sibling temp/humidity sensors.** When a zone's
  bound moisture sensor has companion entities on the same device
  (entity_ids differing only by "moisture" → "temperature" or
  "humidity"), the climate chips appear automatically with a dashed
  border + "(auto-detected)" tooltip. Vanishes once the user binds
  temp/humidity explicitly in the Sensors editor.

### Security (review batch — see below for context)

- **S1**: iCal feed now `requires_auth=True` + `_ics_escape` strips
  control chars, so user-controlled schedule names can't CRLF-inject
  into the VCALENDAR seen by external calendar subscribers.
- **S2**: WS commands `get_config` + `list_run_history` now
  `@websocket_api.require_admin` — read-only HA users can no longer
  dump notify_targets, sensor entity_ids, or 90 days of history.
- **S3**: Panel registered with `require_admin=True`. Hardware control
  (run/stop) and schedule edits are admin-only.
- **S4**: `notify_targets` rejects anything not in the `notify.*`
  domain (both voluptuous schema + dispatcher's coerce loop).
  Prevents installing arbitrary `domain.service` callouts via
  `set_notification_config`.
- **S5**: Theme value injection into `<style>` sanitized — keys must
  match `/^[a-zA-Z0-9_-]+$/`, values strip CSS-syntactic chars.
- **S6**: run-history `triggers` keys escaped via `escapeHtml` in the
  History table button label.
- **S7**: Repository link gets `rel="noopener noreferrer"` (reverse
  tab-nabbing) + `escapeAttr` on href.
- **S8**: Dead `_renderTodaysTimeline` (which called undefined
  `_renderTomorrowList`) removed entirely. 65 lines deleted.

### Refactored

- `Schedule.with_changes(**overrides)` helper — collapses the
  field-by-field rebuild in `handle_set_schedule_enabled` /
  `handle_update_schedule` from 30+ lines to ~5. Eliminates a real
  bug class (adding a Schedule field, forgetting to copy in the
  handler).
- `_find_coordinator` deduped into `__init__.py.find_coordinator`.
  ws_api / services / ical_view all use the single source of truth.

## v1.14.1 — 2026-05-23

### Added

- **Daily-window cap for `interval_hours` schedules.** Optional "Stop
  firing after" time. When set, the schedule fires every N hours
  starting at `start_time` EACH DAY, capped at the stop-after time
  (inclusive). E.g. "every 2h from 06:00 to 20:00" → 06, 08, 10, 12,
  14, 16, 18, 20 each day; nothing overnight. When unset, legacy
  continuous-across-days behavior preserved. New `interval_end_time`
  field on `Schedule` (`time | None`).

## v1.14.0 — 2026-05-23

### Added

- **Run History tab.** Every completed / skipped / aborted / manual
  run recorded with: date/time, zone, schedule, requested vs actual
  duration, status badge + reason, expandable triggers blob
  (moisture readings, wind, hot-weather decisions).
- New `custom_components/complete_irrigation/run_history.py` — pure
  logic, 22 unit tests covering the lifecycle.
- Persistent JSON store under HA's `.storage/`, 90-day rolling
  retention, hard cap of 1000 records to keep WS payload reasonable.
- Coordinator hooks: scheduled-run starts stash trigger metadata for
  the service handler; skips record directly to history with full
  reason.
- `services.py`: `run_zone` records the start, auto-stop records
  completion, external switch-off records abort, `stop_zone` records
  abort with reason "user pressed Stop".
- New WS command `complete_irrigation/list_run_history`.
- New service `complete_irrigation.clear_run_history`.
- Frontend: zone / schedule / status / date-range filters and
  expandable triggers panel per row; auto-refresh after run_zone /
  stop_zone when the History tab is currently open.

## v1.13.5 — 2026-05-23

### Added

- **2-day calendar window** on the Today screen. Side-by-side columns
  (today + tomorrow); ← / → shifts the window by one day; "Today"
  snaps back. Mobile stacks them vertically.
- **Hover-expand pills.** Mouse over any pill and it grows to ~78 px
  with full zone + schedule name + meta visible instantly. Click
  still opens the schedule editor.

## v1.13.4 — 2026-05-23

### Fixed

- **Mobile: default sidebar to collapsed.** On phone-width viewports
  (≤700 px), the panel's expanded sidebar was a `position: fixed`
  overlay covering the whole main column — first-time mobile users
  opened the app and saw only the sidebar. Now defaults `_collapsed`
  to true when `matchMedia("(max-width: 700px)")` matches AND no
  preference is stored. User toggles still persist.

## v1.13.3 — 2026-05-23

### Added

- **Day calendar 24-hour time grid.** Today calendar became a true
  time-grid (1 px = 1 min, 24 h tall, 600 px scrollable viewport)
  instead of a list of rows. Solid 1 px line at the top of each
  hour, 50%-opacity ::after pseudo at the half-hour. Each scheduled
  run rendered as an absolutely-positioned `.day-cal-pill` at top =
  `start_minutes`, height = `max(18, duration_minutes)`.

## v1.13.2 — 2026-05-23

### Fixed

- **Multi-zone schedules show on every bound zone's 7-day strip.**
  `_schedulesFiringOn` only matched the primary `zone_entity_id`;
  now also matches `zone_steps[i].zone_entity_id`. Verified live:
  both zones in a multi-zone schedule show 7/7 days with fires.

## v1.13.1 — 2026-05-23

### Added

- **Vertical day calendar with prev/next navigation.** Replaces the
  old horizontal timeline + tomorrow list on the Today screen.
  Vertical list of the selected day's runs; ← / → buttons navigate
  by day; "Today" button appears once offset ≠ 0; click any row to
  edit the underlying schedule.

---

## Earlier releases

For v1.12.x and earlier, see the [GitHub Releases](https://github.com/HL-Apprentice/ha-complete-irrigation/releases)
page. Highlights from prior work:

- **v1.12** — schedule active period (start_date / end_date /
  repeat_annually)
- **v1.11** — "every N hours" scheduling mode
- **v1.10** — provenance tracking, configurable zone buffer, weekly
  stats, snooze, deep-links
- **v1.9** — sticky sidebar, dark theme readability, various fixes
- **v1.8** — multi-zone schedules, HA theme picker
- **v1.7-v1.6** — refinements + dark theme polish
- **v1.5** — sidebar navigation
- **v1.4** — interval scheduling mode, hours+minutes durations
- **v1.3-v1.0** — initial release through Slice 17 (establishment +
  iCal), full schedule engine + storage + CRUD services
