# MiniWind → Fio 3.6 migration record (3.6.0.0)

MiniWind's engine moved from Fio 3.5.2.2411 (`Canary` at `580e7aed`, see
[`MIGRATION_FIO_3.5.md`](MIGRATION_FIO_3.5.md)) to **Fio 3.6.0.0**
(`3.6.0.0_Latest`): the 116 commits after `580e7aed`. The rule is the one
Milestone 11 used: **Fio is definitive unless the code is RPG-specific.**
Where MiniWind and Fio had each solved the same engine problem, Fio's solution
was taken; MiniWind keeps only what its game needs, re-applied onto Fio's code
with the least glue.

## Pinned sources

| | Ref | Commit |
|---|---|---|
| MiniWind (start) | `main` | `0fb272d` |
| Fio (base: what MiniWind last took) | `Canary` | `580e7aedaf3ff0001b51bf0b3d3d04282ea7bc29` (3.5.2.2411) |
| Fio (now) | `3.6.0.0_Latest` | `19ce1e8e201fa32833a4da24471033b1c30880a0` (version 3.6.0.0) |

## Method

A three-way merge of `main` and `3.6.0.0_Latest` against `580e7aed`
(`git merge-recursive`): 41 files edited on both sides and 30 deleted on one
side were resolved by hand. Three groups of files
MiniWind had already taken a later Fio commit into were re-merged against
that commit instead, so Fio's later work was neither doubled nor reverted:

* the strata walls at the world's edge (Fio `74ab1c31`), which MiniWind
  backported and then extended with the falls off the edge and the world's
  underside: `engine/renderer/core/terrain_gl.py`, `engine/shaders.py`,
  `engine/terrain.py`, `engine/terrain_frame.py` and `engine/terrain_style.py`
  were each re-merged against `74ab1c31`. Every one agreed with the
  hand-resolved merge, and `terrain_gl.py` went from 17 conflicts to 3;
* the collector held off for undo, redo and checkpoints (`engine/gc_policy.py`
  `paused`): MiniWind's copy is kept, Fio's duplicate dropped;
* shading from the view's eye (`VisibilityMixin._view_eye`): Fio's, which
  extends MiniWind's own (water and the falls) to glass, fog volumes and wet
  decals.

## What it brings

Fio's own words are in its commit log; the large items:

* **Physics**: Soma has two modes, *Basic* (light, the default on low-power
  hardware) and *Advanced* (contact solver, overlap recovery, a fixed 30 Hz
  step drawn between steps). *Settings > Gameplay > Physics* is a dropdown
  (Off / Soma Basic / Soma Advanced), saved as `[Settings] physics_mode`
  (the old `physics` switch is still written); the console has `phys_mode`.
  `PROP_Physics` is now the one thing physics simulates: a plain Prop never
  moves by physics. A `prop` record with `physics_enabled` that was not
  migrated still loads as a `PROP_Physics`; `tools/migrate_prop_physics.py
  --check` finds no such record in MiniWind's maps. Explosions shake the
  screen and knock barrels over; shots jolt physics barrels.
* **Water**: caustics (Off, Top, Side or Both; strength and reach sliders in
  the water panel; on terrain too; Classic draws the simpler pattern),
  touching water brushes meet without a seam and reflect one probe, and
  water, glass, fog volumes and wet decals are shaded from the view's eye.
  **Sprites are drawn after water**, so a monster over a pool keeps its legs.
* **Lighting**: light volumes light their box from their source; the terrain
  is lit as brushes are, by the map's ambient and lights, with a *Fixed
  Lighting* toggle for its old fixed sun and sky. Maps saved before 3.6 --
  every MiniWind map -- load with Fixed Lighting on, so they look as they did.
  Light budgets: 48 lights on low-power GPUs.
* **Speed**: the entity half of a frame is derived by change, as the brush
  half was (`engine/renderer/core/entity_rows.py`); a still frame derives
  nothing it derived last frame; the entity table sorts a battle's changes
  with NumPy (`CHANGES_VECTOR_FROM`) and re-reads a turn's heading alone
  (`FACING`); monsters' wall slide is batched; 2D views patch their cull index
  from the editor's journal; a streamed map's undo checkpoint serialises its
  brushes once and Big World copies only the changed records of a cell it
  unloads (`EditorCellStream(..., owned=True)`).
* **Editor**: Toolbar Zoom (`[Display] ToolbarZoom`, icons swell under the
  cursor), floating panels stay floating (Shift docks them), FACE beside
  INSPECT in the Asset Browser, Debug > PLAY, the console's `play`, `stop`,
  `pick` (freeze, click a monster, door or mover and act on it) and
  `spawn playerstart`, door and mover labels and travel arrows in the 2D views,
  a 2D click selects and does not edit, a 2D drag is one undo step, renaming
  an object re-texts its hierarchy row, texturing a face changes that face.
* **Tools**: `tools/trace_play.py` (a digest of what Play computes, tick by
  tick), `tools/verify_identical.py` (frames and Debug Tables' export of two
  checkouts compared), `tools/bench_entity_rows.py`,
  `tools/migrate_prop_physics.py`; `docs/engine_layout.md`.

## Where MiniWind differs from Fio in what was merged

| Fio 3.6.0.0 | MiniWind |
|---|---|
| HD_High: its renderer, environment, sky openness (`hd_high/openness.py`) and every HD_High test | Not shipped, as before: Classic is the only renderer. Fio's new tests that compare both renderers run Classic alone. `r_renderer` no longer turns `[Kiosk] native_surface` on and off with HD_High, and *Settings* has no renderer box to drive it (`test_native_surface_follows_renderer.py` not taken). |
| The Android player, Tidy, demo maps, `before-after-hardware.yml`, `editor-screenshots.yml`, `tools/frames_dump.py` (HD_High frames) | Not shipped, as before. |
| `tools/trace_play.py` traces Fio's stock maps and `monster_angle` | Traces three caves and `miniwind_world`, and `sprite_spin` (MiniWind's entity table has no `monster_angle`: its actors are single-facing). |
| `tools/verify_identical.py` draws Classic and HD_High from `maps/` | Classic by default; a golden map built in code (the pool) is built for it. |
| Fio's example and test maps (`_SHOWCASE`, `Simple_Map_Test_Extended`, `Office_Corridor`, `Angled_Brush_Test`, `Reel_To_Reel_Test`, `BigWorld_streaming_test` ...), which its tests, tools and golden frames read, and their 3.6 re-saves | None kept: MiniWind's maps are its own (`miniwind_world`, the caves). Its earlier copies (`tests/fixtures/maps`, and `maps/BigWorld_streaming_test.json`) are removed. The tests that read them build the level in code (`tests/helpers/scenes.py`: a room, a pool with caustics, glass, fog and an orb, the angled brushes, the reel-to-reel room from `tools/make_reel_to_reel_test_map.py`, a sculpted terrain), or read `miniwind_world` (`tests/helpers/shipped_world.py`) or a cave. The prop-physics count test is not taken. The Classic golden frames are `cave01`, `cave06` and the pool. The benchmark and probe tools default to a cave or `miniwind_world`. Fio's maps browser still pins a `_SHOWCASE.json` when there is one; MiniWind has none. |
| Caustic lights pack their mode in the light block's `indices.w` (and its half depth in `indices.y`) | MiniWind's terrain-shadow-only lights had their strength in `indices.w`, so with caustics compiled in every light read as caustic and added no ordinary light. Their flag and strength move to `indices.y` (1 + strength in thousandths), read only for a light that is not caustic. |
| A Prop may carry, collect, collide, and be a model or a sprite; PROP_Physics is the one the physics simulates | A Prop is a model, nothing more: its collision is Off, AABB or Mesh (the default), on its Properties tab (no Physics tab). Everything else is a PROP_Physics: simulated, carried, collected, or a sprite. A Prop record that is any of those (an older map, a Fio map) loads as a PROP_Physics, keeping what it says, and `tools/migrate_prop_physics.py` rewrites such records in a file. The generator's and the console's pickups, and the game's prison signs, are PROP_Physics. |
| The entity table's `FACING` re-reads `monster_angle` | Re-reads MiniWind's `sprite_spin` (a head actor's spin), and bumps `draw_version` so the kept sprite batch sees the turn. |
| The sprite pass keeps its packed rows (`_sprite_batch`) | The same, with MiniWind's spin and tint columns in each row (seven instance attributes, not five, in every kept and spare vertex array). Reflections of actors in water (`mirror`) are packed afresh each time and leave the shared buffer marked, so the next kept batch uploads again. |
| Sprites after water | The same; the edge falls are drawn with the water, before the sprites, and actors are still mirrored in it (`_reflect_source` is set before the water pass). |
| The actor pick: `brushes`, `verb`, `on_cancel` | The same, plus MiniWind's `find(mx, my)` (the game's finder: containers to unlock). The hint reads "*Verb* (paused): click one" while a finder is armed. |
| The HUD shows the console pick's label | The same; the camera-focus hint (HOME) shows when no pick label does. |
| The terrain's lights quantised by Light Bands | The same; MiniWind's terrain-shadow-only lights still add no light, on the ground or on the strata wall. |
| The strata wall shades against the chunk's own height range | Against the terrain's (`uHeightRange`), as MiniWind's ground does. |
| The sprite layers are warmed for every thing slot, then culled | Warmed for what is within the view distance in Play (`_warm_sprite_layers(..., near=)`), as MiniWind's renderer did before the merge. |
| Debug > PLAY is the Debug menu's first item, then a separator | The same; MiniWind's alphabetical Debug menu sorts the rest (`editor/menu_order.py` keeps a leading item and its separator in place). |
| `EditorCellStream.for_level(..., owned=True)` | Fio's name; MiniWind's own `adopt=` (the same idea) is gone, and `refile_brushes` is kept. |

Game layer changes: none. Engine provenance is `editor/version.txt`
(`Fio 3.6.0.0`); MiniWind stays at `MiniWind 0.5.0`. Runtime pins are
unchanged (Pillow stays at 13.0.0).

## Verification

On Linux (Python 3.13, Mesa llvmpipe under Xvfb):

* **The suite without a GPU** (`-m "not gl and not benchmark"`, as CI runs
  it): every file that failed in a parallel run was run again serially on
  the merged tree and on `main` before the merge. Both fail the same nine
  tests and no others. Those nine fail on `main` too and are not part of
  this migration: two gzip GLB loader tests, three shipped-world content
  checks (`test_ember_tome`, `test_first_hour_content`, `test_windmills`),
  `test_local_frame`, the version-5 semantics snapshot, `test_archive_startup`,
  and `miniwind_world`'s `ROAD_*` path nodes in `test_release_final_pass`.
  The rest of the parallel run's failures were from running in parallel (Qt
  and freelook sessions under xdist workers), as in the 3.5 record.
* **Classic lock**: `tools/classic_golden.py --lock-sources` re-recorded
  (39 files), and the golden frames and shader sources re-recorded with
  `--update`; `--check` then draws them identically. Before re-recording,
  Fio's `Office_Corridor` drew identically, and Fio's re-saved showcase
  matched its editor frame exactly (its Play frames differed in about 400
  pixels, largest step 13, on the glass that Fio 3.6 shades from the view's
  eye). With Fio's maps gone, the golden set is two caves and the pool built
  in code.
* The tests moved off Fio's maps pass: water reflects effects, flow, wave
  spacing, caustics panel, caustics (GL; it waits for the sky's cloud bake,
  which MiniWind's water reflects), edit/undo/save/reload, raw uniform
  uploads, textures on demand, brush semantics (GL), effect emitter, the
  reel-to-reel map and rotate/carry state, terrain parity, textures, grass
  and tables, the sculpt save, map compatibility, AABB budgets and the
  final audit.
* `tools/migrate_prop_physics.py --check`: no `prop` record with physics in
  MiniWind's maps.
