"""The eye a view looks from, for shading that depends on it (no GL).

In Play the renderer is handed the *player* as ``camera_pos``
(qt_game_view): the fog, the terrain's detail and the culling follow the
player. In the overhead view that point is far below the eye, so the water
and the falls off the world's edge -- whose look depends on the direction
they are seen from -- are shaded from the eye the view matrix holds. Shaded
from the player, a lake by the edge showed no fall while the player stood on
land, and turned to a plain mirror of the sky while they stood in it.
"""

import glm
import pytest

from engine.renderer import RenderStats
from engine.renderer.core.visibility import VisibilityMixin
from engine.renderer.forward.passes import PassesMixin


def _close(a, b, tol=0.05):           # float32 at 40 000 units out
    return all(abs(float(x) - float(y)) <= tol for x, y in zip(a, b))


@pytest.mark.parametrize("eye, target", [
    ((7650.0, 1040.0, -41120.0), (7650.0, 220.0, -40830.0)),    # overhead, tilted
    ((-23650.0, 1000.0, 41200.0), (-23650.0, 240.0, 40820.0)),  # beyond the edge
    ((0.0, 50.0, 0.0), (300.0, 40.0, -200.0)),                  # first person
])
def test_the_eye_is_where_the_view_looks_from(eye, target):
    view = glm.lookAt(glm.vec3(*eye), glm.vec3(*target), glm.vec3(0, 1, 0))
    assert _close(VisibilityMixin._view_eye(view, (0.0, 0.0, 0.0)), eye)


def test_without_a_view_the_frames_centre_is_used():
    assert _close(VisibilityMixin._view_eye(None, (1.0, 2.0, 3.0)), (1.0, 2.0, 3.0))


class _Held:
    falls_sides = 0

    def __init__(self):
        self.calls = []

    def draw_falls(self, falls, projection, view, camera_pos, **kwargs):
        self.calls.append(camera_pos)


class _Terrain:
    enabled = True
    skirt = (-1000.0, 1000.0, -1000.0, 1000.0, -500.0)
    key = "terrain"


class _Renderer(PassesMixin, VisibilityMixin):
    DEFAULT_SKY_STATE = (0.0, 0.0, 0.0, 0.0)

    def __init__(self, held):
        self.render_stats = RenderStats()
        self._terrain_gl_state = ("terrain", held)

    def env_uniform_values(self):
        return {}


def test_the_falls_are_drawn_as_seen_from_the_eye_not_the_player(monkeypatch):
    monkeypatch.setattr(PassesMixin, "edge_falls_of",
                        staticmethod(lambda terrain, table: ["a fall"]))
    held = _Held()
    eye = (-23650.0, 1000.0, 41200.0)
    player = glm.vec3(-23650.0, 240.0, 40820.0)
    view = glm.lookAt(glm.vec3(*eye), player, glm.vec3(0, 1, 0))
    _Renderer(held).draw_edge_falls(glm.mat4(1.0), view, player,
                                    {"terrain": _Terrain(), "time": 1.0}, table=object())
    (seen_from,) = held.calls
    assert _close(seen_from, eye)
