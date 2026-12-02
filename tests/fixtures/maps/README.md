# Fio's example maps, for tests only

MiniWind does not ship Fio's example maps (its `maps/` folder is the game's
own world). These, from Fio 3.5.0.1111 (`9b2dca95`), are kept here
because Fio's renderer, decal, damage-indicator and brush-semantics tests are
written against them. Nothing in the game loads them.

`Angled_Brush_Test.json` and `Simple_Map_Test_Extended.json` are Fio
3.6.0.0's re-saves (`19ce1e8e`): Fio's 3.6 tests are written against those
(`Simple_Map_Test_Extended` is version 5, and its water has caustics).

Fio's `_SHOWCASE.json` is not kept. The Fio tests written against it read
`Simple_Map_Test_Extended.json` instead (its pool for the water tests, with an
orb or a shadow-casting light added in the test where the showcase had one),
`Angled_Brush_Test.json` (convex brushes) or one of MiniWind's caves.

`Reel_To_Reel_Test.json` is from Fio 3.5.2.2411 (`580e7ae`): the rotating
models test map (`tests/persistence/test_reel_to_reel_map.py`); its models are
in Fio's bundled `assets/bundled_reel_to_reel.fiopak`.
