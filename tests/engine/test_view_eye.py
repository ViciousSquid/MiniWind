"""The eye a view looks from, for shading that depends on it (no GL).

In Play the renderer is handed the *player* as ``camera_pos``
(qt_game_view): the fog, the terrain's detail and the culling follow the
player. In the overhead view that point is far below the eye, so the water
and the falls off the world's edge -- whose look depends on the direction
they are seen from -- are shaded from the eye the view matrix holds. Shaded
from the player, a lake by the edge showed no fall while the player stood on
land, and turned to a plain mirror of the sky while they stood in it.

In Play ``camera_pos`` is the player's position (logic_render: ``player.pos``,
the middle of the hull). In first person the eye is 40 units higher; glass,
fog volumes and wet decals are shaded from the eye too.
"""

import math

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


def _first_person(player_pos, angle, pitch, view_height=40.0):
    """The first-person view matrix, built as logic_render builds it."""
    cam = player_pos + glm.vec3(0.0, view_height, 0.0)
    direction = glm.vec3(math.sin(angle) * math.cos(pitch), math.sin(pitch),
                         math.cos(angle) * math.cos(pitch))
    return cam, glm.lookAt(cam, cam + direction, glm.vec3(0, 1, 0))


@pytest.mark.parametrize("angle, pitch", [(0.0, 0.0), (1.2, -0.6), (-2.5, 0.4)])
def test_first_person_the_eye_is_40_above_the_hulls_middle(angle, pitch):
    player = glm.vec3(320.0, 50.0, -75.0)
    cam, view = _first_person(player, angle, pitch)
    eye = VisibilityMixin._view_eye(view, player)
    assert _close(eye, cam)
    assert _close(eye, (320.0, 90.0, -75.0))                 # not the hull's middle


def test_ducked_the_eye_is_where_the_view_is():
    player = glm.vec3(0.0, 25.0, 0.0)
    cam, view = _first_person(player, 0.3, 0.0, view_height=-3.5)
    assert _close(VisibilityMixin._view_eye(view, player), cam)


@pytest.mark.parametrize("orientation, tilt", [("north", 0.0), ("north", 35.0),
                                               ("player", 50.0)])
def test_overhead_the_eye_is_the_overhead_camera_far_above_the_player(orientation, tilt):
    pytest.importorskip("PyQt5")
    from editor.editor_state import EditorState
    from engine.logic_thread import LogicThread
    from engine.threaded_game_state import ThreadedGameState
    logic = LogicThread(ThreadedGameState(), EditorState())
    try:
        camera = logic.camera
        camera.overhead_orientation = orientation
        camera.overhead_tilt = tilt
        player = glm.vec3(500.0, 50.0, -200.0)
        cam_pos, direction, up = camera._overhead_camera(player, 0.7)
        view = glm.lookAt(cam_pos, cam_pos + direction, up)
        eye = VisibilityMixin._view_eye(view, player)
        assert _close(eye, cam_pos, tol=0.1)
        assert eye.y - player.y > 100.0                       # far above the player
    finally:
        logic.stop()


def test_a_cutscene_camera_is_its_own_eye():
    cam = glm.vec3(-40.0, 300.0, 900.0)
    view = glm.lookAt(cam, glm.vec3(0.0, 0.0, 0.0), glm.vec3(0, 1, 0))
    assert _close(VisibilityMixin._view_eye(view, cam), cam)


def test_a_view_with_no_inverse_falls_back_to_the_frames_centre():
    assert _close(VisibilityMixin._view_eye(None, (1.0, 2.0, 3.0)), (1.0, 2.0, 3.0))
    broken = glm.mat4(0.0)                                     # no inverse
    assert _close(VisibilityMixin._view_eye(broken, glm.vec3(4.0, 5.0, 6.0)), (4.0, 5.0, 6.0))


def test_classic_has_the_eye():
    pytest.importorskip("PyQt5")
    from engine.renderer.forward.renderer import ForwardRenderer
    _cam, view = _first_person(glm.vec3(0.0, 50.0, 0.0), 0.0, 0.0)
    assert _close(ForwardRenderer._view_eye(view, glm.vec3(0.0, 50.0, 0.0)), (0.0, 90.0, 0.0))
