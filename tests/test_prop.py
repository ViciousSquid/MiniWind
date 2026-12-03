"""Core ``Prop`` entity contract.

A Prop (MiniWind) is a model, solid or not: its collision is Off, AABB or
Mesh (the default). Everything else -- physics, carrying, collecting, a
sprite -- is a PROP_Physics, and a Prop record that asks for any of it loads
as one.
"""
import pytest

pytest.importorskip('PyQt5')

pytestmark = pytest.mark.qt
from editor.things import Thing, Prop  # noqa: E402
from engine.prop_entity import (DEFAULT_MODEL_PATH, PHYSICS_ONLY_KEYS,  # noqa: E402
                                PROP_Physics, prop_collision,
                                set_prop_collision)


def test_a_new_prop_is_a_model_colliding_as_its_mesh():
    prop = Prop(pos=[1, 2, 3])
    props = prop.properties
    assert type(prop) is Prop and props['type'] == 'prop'
    assert props['render_mode'] == 'model'
    assert props['model_path'] == DEFAULT_MODEL_PATH
    assert props['physics_enabled'] is False
    assert props['no_collision'] is False and props['collision_shape'] == 'mesh'
    assert prop_collision(props) == 'mesh'
    assert not PHYSICS_ONLY_KEYS & set(props)

    restored = Thing.from_dict(prop.to_dict())
    assert type(restored) is Prop
    assert restored.pos == [1, 2, 3]
    assert restored.properties == props


@pytest.mark.parametrize("choice, no_collision, shape", [
    ('off', True, 'mesh'), ('aabb', False, 'aabb'), ('mesh', False, 'mesh')])
def test_a_props_collision_is_off_aabb_or_mesh(choice, no_collision, shape):
    prop = Prop(pos=[0, 0, 0])
    set_prop_collision(prop.properties, choice)
    assert prop.properties['no_collision'] is no_collision
    assert prop.properties['collision_shape'] == shape
    again = Thing.from_dict(prop.to_dict())
    assert type(again) is Prop and prop_collision(again.properties) == choice


def test_a_saved_prop_keeps_its_collision_and_loses_what_only_a_prop_physics_has():
    record = {'type': 'prop', 'pos': [0, 0, 0], 'properties': {
        'type': 'prop', 'render_mode': 'model', 'model_path': 'assets/models/x.obj',
        'no_collision': False, 'collision_shape': 'aabb', 'mass': 4.0,
        'carry_enabled': False, 'collect_enabled': False, 'gravity': False,
        'collision_size': [0, 0, 0], 'sprite_path': 'assets/sprites/pickup.png'}}
    prop = Thing.from_dict(record)
    assert type(prop) is Prop
    assert prop_collision(prop.properties) == 'aabb'
    assert prop.properties['model_path'] == 'assets/models/x.obj'
    assert not PHYSICS_ONLY_KEYS & set(prop.properties)


@pytest.mark.parametrize("extra", [
    {'carry_enabled': True},
    {'collect_enabled': True},
    {'physics_enabled': True},
    {'render_mode': 'billboard'},
    {'sprite_path': 'assets/sprites/health.png'},          # no model: a sprite
])
def test_anything_more_than_a_model_is_a_prop_physics(extra):
    prop = Prop(pos=[0, 0, 0], properties=dict(extra))
    assert type(prop) is PROP_Physics
    assert prop.properties['type'] == 'prop_physics'
    for key, value in extra.items():
        assert prop.properties[key] == value          # kept as it was said
    restored = Thing.from_dict(prop.to_dict())
    assert type(restored) is PROP_Physics


def test_a_converted_record_is_not_given_what_it_did_not_say():
    """A collectible sprite becoming a PROP_Physics is not made carryable or
    solid (a PROP_Physics placed as one is)."""
    pickup = Prop(pos=[0, 0, 0], properties={
        'collect_enabled': True, 'collect_type': 'health'})
    assert type(pickup) is PROP_Physics
    assert pickup.properties['carry_enabled'] is False
    assert pickup.properties['no_collision'] is True
    assert pickup.properties['render_mode'] == 'billboard'
    placed = PROP_Physics(pos=[0, 0, 0])
    assert placed.properties['carry_enabled'] is True
    assert placed.properties['no_collision'] is False


def test_a_prop_physics_can_be_a_billboard_without_a_model():
    body = PROP_Physics(properties={
        'render_mode': 'billboard',
        'sprite_path': 'assets/sprites/health.png',
        'sprite_size': [48, 64],
    })
    assert body.properties['render_mode'] == 'billboard'
    assert body.properties['model_path'] == ''
    assert body.get_sprite_path() == 'assets/sprites/health.png'


def _drawn_as(prop):
    import numpy as np
    from engine.entity_table import EntityTable, classify_slots

    table = EntityTable()
    hidden = table.begin_frame([prop], epoch=1)
    models, sprites = classify_slots(
        table, np.asarray([0], dtype=np.int32), hidden,
        is_play=True, show_sprites=False,
    )
    return {'model' if len(models) else None, 'sprite' if len(sprites) else None} - {None}


def test_a_bare_prop_is_drawable():
    """What the editor's right-click "Prop" action produces: the barrel."""
    prop = Prop(pos=[0, 0, 0])
    assert _drawn_as(prop) == {'model'}, "a freshly placed Prop is rendered by nothing"
    assert _drawn_as(Thing.from_dict(prop.to_dict())) == {'model'}


def test_a_prop_asked_for_a_model_with_no_path_gets_the_barrel():
    prop = Prop(pos=[0, 0, 0], properties={'render_mode': 'model', 'model_path': ''})
    assert type(prop) is Prop
    assert prop.properties['model_path'] == DEFAULT_MODEL_PATH


def test_a_prop_physics_mode_follows_its_assets():
    """A PROP_Physics with no saved mode is a model with a model, and a sprite
    without one; a saved mode is never second-guessed."""
    assert PROP_Physics(pos=[0, 0, 0], properties={
        'model_path': 'assets/models/prop_book.obj'}).properties['render_mode'] == 'model'
    sprite = PROP_Physics(pos=[0, 0, 0], properties={
        'carry_enabled': False, 'sprite_path': 'assets/sprites/health.png'})
    assert sprite.properties['render_mode'] == 'billboard'
    assert _drawn_as(sprite) == {'sprite'}
    explicit = PROP_Physics(pos=[0, 0, 0], properties={
        'model_path': 'm.obj', 'render_mode': 'billboard'})
    assert explicit.properties['render_mode'] == 'billboard'
    assert _drawn_as(explicit) == {'sprite'}


@pytest.mark.parametrize("path", ['assets/models/Oak_Barrel.obj',
                                  'assets/models/catwalk_corner_right_160.obj',
                                  'models/anything_else.obj'])
def test_a_placed_model_is_solid_scenery(path):
    """A model from the Asset Browser: a solid Prop -- it stays where it is
    put and blocks the player."""
    prop = Prop.for_model(path)
    assert type(prop) is Prop
    assert prop.properties['no_collision'] is False
    assert prop.properties['physics_enabled'] is False
    assert not PHYSICS_ONLY_KEYS & set(prop.properties)


def test_a_placed_ball_still_falls_and_rolls():
    """The Ball brings its own settings: a PROP_Physics, with gravity."""
    from engine.prop_entity import BALL_MODEL_PATH
    ball = Prop.for_model(BALL_MODEL_PATH)
    props = ball.properties
    assert type(ball) is PROP_Physics
    assert props['physics_enabled'] is True and props['gravity'] is True
    assert props['no_collision'] is False and props['rolls'] is True
