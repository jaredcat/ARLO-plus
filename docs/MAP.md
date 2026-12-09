# In-game map pins

ARLO caches Metaforge ARC Raiders map markers and basemap imagery locally, then projects filtered pins onto the **open in-game MAP** (click-through overlay, same stack as the tooltip).

**Data source:** [Metaforge ARC Raiders](https://metaforge.app/arc-raiders) (community data, not from Embark). Public projects must credit Metaforge and link that page. Cache responses — do not hammer the live API mid-raid. ARLO syncs maps with the normal DB update (and via `--maps-only`).

## How to use it

| Action | How |
|--------|-----|
| Show pins in-game | Open the raid **MAP** tab — status becomes `MAP` and ARLO registers the viewport ~2×/sec |
| Search / filters | **F8** — global (evdev on Wayland / GetAsyncKeyState on Windows); opens the filter window |
| Track last hovered item | **F9** **appends** that item to the tracked list (`MAP_FIND_HOTKEY`) |
| Leave map | Close the in-game MAP — pin overlay hides |

Status-pill clicks do **not** reach ARLO while a Wayland game has focus — use **F8**. While MAP is open the status pill expands downward to list tracked items (with pin colors).

**Menu mode vs pin registration are separate.** Map vs inventory is decided only from UI chrome (map footer `PLACE WAYPOINT` / `PAN`+`ZOOM` / `SWITCH LAYER`, or a calibrated MAP-tab region). The top nav still shows the word `INVENTORY` as an inactive tab on the MAP screen, so that word alone must not win. Failing to register the viewport (`no match` / ORB miss) only hides pins — it does **not** leave map mode or switch to inventory.

### What appears in-game

- With **tracked items** (F8 Add / F9): matching pins for **all** targets (capped, budget split per target), colored by a stable hash of each item id/name.
- With **free-text search** (type 3+ chars without Add): marker-name hits; category checkboxes still post-filter.
- With **nothing tracked/searched**: a capped sample of the checked F8 categories (same dots as the filter preview; in-game cap `INGAME_PIN_CAP` = 300).
- Pins clear while you pan/zoom, then redraw once the map stops. Leave the MAP tab to hide.

Item search merges two Metaforge sources (works even when an item has **no** `loot_area` tags — e.g. Insulation Roll):

1. **Loose spawn clusters** — the same item-view Dots feed as [Metaforge’s map](https://metaforge.app/arc-raiders/map) (e.g. Radial Press ≈308 raw spots on Pendola → ~24 clusters within ~40 world units). Cached lazily on first search (or bulk via `update_db.py --maps-only --loose-spots`).
2. **Tagged map markers** — containers / rooms whose `lootAreas` intersect the item’s loot tags (when present).

The local item index stores **all** Metaforge items (not only loot-tagged ones) so search can resolve ids/names before fetching spots.

The F8 window (Qt) is for adding tracked items, toggling categories, and previewing results — ongoing raid use stays on the game map. Typeahead uses the local Metaforge item index. Double-click a tracked row (or Remove selected) to drop one target; **Clear all** wipes targets and free-text search.

### Performance notes

Metaforge’s browser map draws dots on a GPU canvas. ARLO’s F8 preview is a Qt `QGraphicsView` (pan/zoom the basemap + ellipses). In-game pins use one translucent click-through surface (Qt/xcb on Linux, including Wayland via XWayland).

Basemaps are stitched from Metaforge’s interactive map tiles on `static.metaforge.app` (`…/maps/{layer}/{z}/…`). Ingest tries `{x}/{y}.webp` first, then falls back to `{x}_{y}.webp`. Metaforge maps marker `worldExtent` onto a `tileExtent` rectangle in Leaflet zoom-0 CRS (axis-aligned affine) — ARLO uses that same transform so pins land on the stitched tile grid. Tiles often leave empty margins, so ingest **crops** those and remaps CRS to the painted pixels. Pins are drawn at true CRS positions inside that cropped image only — never edge-clamped. Some API markers sit past `worldExtent` but still on painted tiles (e.g. Spaceport Taking Stock); those stay visible. When a tile pyramid is missing, ingest falls back to `static.metaforge.app/.../custom/{map_id}.png`.

## What the pins mean

Markers come from `GET /api/game-map-data?tableID=arc_map_data&mapID=…`:

- **containers** — crates, lockers, computers, caches (tagged with loot areas such as Industrial / Medical)
- **nature** — plants and collectibles (often exact pins)
- **arc** — enemy / husk style markers
- **quests** / **locations** / **events**

Searching an **item** (e.g. Radial Press, Steel Spring) highlights every pin whose place `lootAreas` intersect that item’s Metaforge `loot_area` — containers, locked/breach rooms, and other tagged open-world spots — plus nature/quest pins whose name matches the item. Metaforge’s `ARC` tag is a drop *source*, not a map zone, so it is skipped (otherwise random Fireball/Pop pins tagged `ARC` would show for every ARC part). Enemy-named parts (e.g. Bully Fragmenter) pin that enemy instead. That is approximate drop affinity, not a guarantee.

## Position / viewport registration

1. Open the raid **MAP** screen (any zoom/pan).
2. A fast loop (~6 Hz) watches a deep-inset grayscale thumbnail of the viewport for movement (hover tooltips alone should not clear pins).
3. Sustained pan/zoom hides pins. After the map settles (~400 ms debounce), ARLO runs upright ORB once against **one** basemap (title OCR → F8 map combo → Dam) — scale and pan only; the raid map never rotates — then draws pins.

Limitations (same class as Metaforge’s overlay):

- Needs the map UI open — no tracking while the map is closed
- Extreme zoom / heavy UI occlusion can fail registration
- Calibrate at your native resolution for best results

### Calibration (`.env`)

```env
MAP_HOTKEY=F8
MAP_FIND_HOTKEY=F9

# Optional: OCR region covering the selected MAP tab
MAP_TRIGGER_REGION_X=0
MAP_TRIGGER_REGION_Y=0
MAP_TRIGGER_REGION_WIDTH=1
MAP_TRIGGER_REGION_HEIGHT=1

# Optional: center terrain only (exclude quests + legend sidebars)
MAP_VIEWPORT_X=0
MAP_VIEWPORT_Y=0
MAP_VIEWPORT_WIDTH=1
MAP_VIEWPORT_HEIGHT=1
```

If viewport width/height stay at `1`, ARLO uses a heuristic crop (~22% left/right margins).

## Topside Event Timer HUD

While the **Play → map-select** screen is open (not in-raid), ARLO can show a click-through **Event Timer HUD** with MetaForge map-condition rotations for your region — **active now** and **next up** per map (~60-minute windows). Data: `GET /api/arc-raiders/events-schedule?region=…`, cached under `data/events-schedule.json` and refreshed about every 5 minutes.

Detection uses **fixed-position crops only** (no full-screen OCR): calibrated `TOPSIDE_TRIGGER_REGION_*`, else the top-left **DESTINATIONS** title strip (tolerates pill clipping / `ESTINATIONS`), else the bottom-left **LOCATION LIST** / region label. Zoom/pan does not move that chrome. In-raid MAP detection ignores Destinations (no longer keys off PAN+ZOOM alone). Inventory still uses the mouse for its ROI.

While a destination is selected, ARLO first checks right-card chrome (`SELECT DESTINATION` / `INSPECT` / `DIFFICULTY`) so corkboard map labels are not treated as focus, then OCRs the **name stack**. Layout note: with no modifier the **large** title is the map; with a modifier the **small** line is the map and the **large** title is the condition (e.g. `SPACEPORT` + `HARVESTER`).

Place the HUD on the left corkboard via `EVENTS_HUD_X/Y` (defaults `24,120`). Overview uses stacked boxes: **FOCUSED** (when a destination card is open), **ACTIVE**, and **NEXT · 12H**, grouped by condition (maps nested under each event). The schedule **region** is read from the Destinations **LOCATION LIST** label when open; until then `EVENTS_REGION=auto` (default) infers from the system timezone (no geolocation). Pin a region with `EVENTS_REGION=north-america` (or `europe` / `brazil` / `east-asia` / `oceania`). Disable with `EVENTS_HUD=false`.

This is **not** an in-raid clock and does not cover Harvester fire purges or Pendola Flash Freeze waves (those need a future sync-button cycle timer).

## Refreshing map data

```bash
uv run python update_db.py --maps-only
uv run python update_db.py --maps-only --force-map-assets  # re-stitch basemaps
uv run python update_db.py --maps-only --loose-spots       # prefill item spawn clusters
```

Stitched basemaps (`data/maps/*/reference.png`, `overview.webp`) and `data/maps/MANIFEST.json` are committed so clones work offline. Intermediate `tiles_z*` caches stay gitignored. Ingest skips re-download when the manifest’s layer signatures still match `MAP_TILE_CONFIGS`; CI only re-stitches when those signatures change (or a reference is missing). Markers in `arlo.db` still refresh on the normal update.

## Follow-ups (not built yet)

- Sync-button **in-match cycle timers** (Harvester ~45s fire, Pendola storm clock presets)
- Needed-items / favorites HUD
- Advanced map UX (minimap, heatmap, player chevron)
