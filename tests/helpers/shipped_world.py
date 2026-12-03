"""MiniWind's own world (``maps/miniwind_world.json``), for tests that need a
real, shipped map: a streamed Big World level with sculpted terrain, many
thousands of box brushes, a few convex ones and its PlayerStarts.

Fio's suite reads its ``BigWorld_streaming_test.json`` map for these; MiniWind
keeps no Fio map.
"""

import copy
import functools
import json

from tests.helpers.paths import repo_path

#: The world's file, and the name the brush-semantics helpers list it under.
NAME = "miniwind_world.json"
PATH = repo_path("maps", NAME)


def level():
    """The whole saved level (a fresh copy: about 0.1 s to read)."""
    with open(PATH, encoding="utf-8") as handle:
        return json.load(handle)


@functools.lru_cache(maxsize=1)
def _terrain_data():
    return level()["terrain_data"]


def terrain_data():
    """The world's ``terrain_data`` (a copy the caller may change)."""
    return copy.deepcopy(_terrain_data())


def terrain():
    """The world's :class:`engine.terrain.Terrain`, loaded (no GL)."""
    from engine.terrain import Terrain
    t = Terrain()
    t.from_dict(terrain_data())
    return t
