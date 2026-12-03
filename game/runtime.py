"""
Runtime session for the Miniwind RPG.

Qt-free and player-safe: this is the per-play-session brain that ties the pure
:mod:`rpg` game to the live Fio scene. It owns the player
:class:`~game.rpg.game_state.GameState`, the game clock, NPC schedule
& combat AI, and the *verbs* the input/HUD layer calls (attack, cast, interact,
use item). The Qt-side wiring (drawing, key input) lives in the native game host
``host.py``; the screens live in ``ui/``.

Player defence is routed through the RPG: a damage filter installed on the logic
thread turns raw incoming damage into a post-armour/-resistance amount, and the
player's health/magicka/stamina live on the character (mirrored into the engine's
``player_health`` so the engine's death check and any fallback HUD stay correct).
"""

from __future__ import annotations

import collections
import contextlib
import copy
import functools
import json
import math
import threading
import os
import random
import uuid
import time
from itertools import chain as _chain
from typing import Dict, List, Optional

import numpy as np

from . import controls, corpse_sprites, fio
from .facing import face_heading, heading
from engine.change_journal import touch as _journal
from engine.spatial import (TIER_NEAR, TIER_ACTIVE, TIER_DISTANT,
                                TIER_DORMANT)
from .rpg import factions
from .rpg import gib
from .rpg import schedule as sched
from .rpg import combat as rpg_combat
from .rpg import character as rpg_character
from .rpg import equipment as eq
from .rpg import classes as rpg_classes
from .rpg import items as rpg_items
from . import library
from . import warrior_fist
from . import held_weapons
from . import farm_work
from . import party
from . import unlocking
from .rpg import magic as rpg_magic
from .rpg import guilds
from .rpg import training as rpg_training
from . import burning as burning_mod
from .rpg import disposition as disp
from .rpg import needs as rpg_needs
from .rpg import heads
from .rpg.head_registry import (HeadPoolExhausted, WorldHeadRegistry,
                                identity as head_identity, npc as is_head_npc)
from .rpg import attributes as attr
from .rpg import charisma as rpg_cha
from .rpg import fortune as rpg_fortune
from .rpg import alignment as rpg_align
from .ui.arrows import arrow_sprite
from .stuck_arrows import AMMO_KEY, DEFAULT_AMMO, StuckArrows
from .rpg import daily as rpg_daily
from .rpg import quests as _quests
from .rpg.gametime import DEFAULT_MINUTES_PER_DAY, GameClock
from .world_index import WorldIndex
from .law import SettlementLaw
from .sim.law import Writs
from . import sim
from .sim import appraisal as sim_appraisal
from .sim import crime as sim_crime
from .sim import knowledge as sim_knowledge
from .sim import ownership as sim_own
from .sim import perception as sim_perception
from .sim import production as sim_prod
from .sim.director import Director, PLAYER_KEY, actor_key
from .rpg.dialogue import DialogueRunner
from .rpg import inventory as inv
from .rpg import skills as sk
from .rpg.game_state import GameState
from .diceroll import describe_roll
from . import chatter
from . import mental_state
from .diceroll_anim import SHAKE_DURATION, ROLL_DURATION, FADE_DURATION
from . import npc_archery
from . import npc_stamina
from . import strafe

_current_session = None


def _feet(thing):
    """The ground under an actor: Fio keeps a monster's origin at the middle
    of its sprite."""
    p = thing.properties
    try:
        half = float(p.get("sprite_height", 112) or 112) / 2.0
    except (TypeError, ValueError):
        half = 56.0
    return [float(thing.pos[0]), float(thing.pos[1]) - half, float(thing.pos[2])]


def _scatter(dx, dz, rng, degrees):
    """(*dx*, *dz*) turned by a random angle of up to *degrees* either way."""
    a = math.radians(rng.uniform(-degrees, degrees))
    ca, sa = math.cos(a), math.sin(a)
    return dx * ca - dz * sa, dx * sa + dz * ca


def _bolt_landed(_pos, _target) -> None:
    """A spell bolt's impact hook: nothing to do, but having one tags the bolt
    (Fio tags only hooked projectiles), so its light and trail can follow it."""

#: The editor's live settings (settings.ini), handed over by the editor
#: integration as the 3D view is built (game/integration.py). The logic thread
#: has no way back to the window, so this is how a session reads the GAME
#: settings; None outside the editor (tools, tests).
_editor_config = None


def set_editor_config(config) -> None:
    """Give sessions the editor's live settings (see :data:`_editor_config`)."""
    global _editor_config
    _editor_config = config

#: Below this many actors the vectorised index costs more to build than the
#: scalar scans it replaces, so the session leaves it unbuilt and every query
#: takes its scalar route. MiniWind's authored settlement sits under it; a
#: crowd, a streamed world or a spawner-fed map goes over.
WORLD_INDEX_MIN_ACTORS = 32

DECISION_INTERVAL = 0.4
#: When Big World's tiers are fitted to the overhead camera, ACTIVE means "off
#: screen": such an NPC decides on one decision pass in this many and moves on
#: one tick in this many, carrying the ticks it skipped.
OFFSCREEN_STRIDE = 4
#: The world's proximity checks (pickups, books, triggers, locations, quest
#: conditions) run this often rather than every tick.
PROXIMITY_INTERVAL = 0.1
NPC_WALK_SPEED = 90.0
#: The arrival cover (_update_arrival): a jump is a move this far in one tick;
#: the cover gives up waiting after this long; and fades out over this long.
ARRIVAL_JUMP = 600.0
#: Fast travel (fast_travel): the walking pace the journey's hours are counted
#: at, the distance within which you are already there, and how near a
#: hostile must be to forbid it.
FAST_TRAVEL_PACE = 200.0
FAST_TRAVEL_NEAR = 900.0
FAST_TRAVEL_DANGER = 1500.0


def _hours_text(hours: float) -> str:
    """'Under an hour', 'About an hour', 'About 3 hours'."""
    if hours < 0.75:
        return "Under an hour"
    if hours < 1.5:
        return "About an hour"
    return f"About {int(round(hours))} hours"
ARRIVAL_MAX_SECONDS = 8.0
ARRIVAL_FADE_SECONDS = 0.35
#: The overhead camera's view radius per unit of camera height: the half-
#: diagonal of a 16:9 view at a 90-degree field of view (~2.04), plus a margin.
ARRIVAL_VIEW_SCALE = 2.2
#: What a kill counts as, for a quest's "kill" aim: the victim's name, role,
#: kind and faction -- so "bandits" counts the archers and the chief as well
#: as the plain bandits, as the player would expect.
KILL_FIELDS = ("name", "npc_role", "monster_type", "faction")

#: A provoked fighter remembers its opponent well beyond initial perception.
#: Only retaliation applies this limit; ordinary detection stays at 1024.
RETALIATION_PURSUIT_RANGE = 3200.0
ARRIVE_RADIUS = 48.0
#: How high an actor steps up onto a brush (a kerb, a floor, a low step);
#: anything taller over it is a roof or a wall, not its ground.
GROUND_STEP_UP = 24.0
#: Mouse-wheel zoom of the top-down camera: the nearest and furthest it goes
#: above the player (never above Big World's ceiling), how much one wheel
#: notch changes the height, and how quickly the camera eases there.
ZOOM_MIN_HEIGHT = 300.0
ZOOM_MAX_HEIGHT = 1600.0
ZOOM_STEP = 1.15
ZOOM_EASE_SECONDS = 0.12
#: Slack added to the zoomed-out view's ground reach when Big World is asked
#: to cover it.
ZOOM_REACH_MARGIN = 256.0
#: How far an actor moves across the ground before its height is worked out
#: again.
GROUND_RECHECK_DIST = 4.0
#: Every actor, animals included, has its ground worked out again at least
#: this often (ticks) even standing still -- staggered, so a tick asks for a
#: sliver of the cast. A grazing sheep, terrain that streamed in or was
#: sculpted under it, a head sprite that changed size: none of those move it,
#: and any of them left it floating.
GROUND_RECHECK_TICKS = 60
#: How close a walking NPC may come to a wall. Close to the player's own half
#: width (TILE_SIZE/2 = 25) rather than the combat AI's much fatter monster
#: margin, so a villager fits through any doorway the player does.
NPC_WALL_MARGIN = 28.0
#: Ticks an NPC may spend jammed against a brush before it gives up on its
#: destination and lets the next decision pass choose a reachable one. About two
#: seconds at 30Hz — long enough to slide along a wall to a door, short enough
#: that nobody stands pressed into a corner for a whole day.
NPC_BLOCKED_GIVE_UP_TICKS = 60
#: How close the player must be to talk. Comfortably larger than a billboard so
#: walking up to an NPC (whose speech bubble is showing) and pressing E works.
TALK_RADIUS = 140.0
#: No talking in a fight: after any blow struck or taken the player is in
#: combat this long (seconds), and while a foe this near has its eyes on them.
COMBAT_GRACE = 6.0
COMBAT_SIGHT = 900.0
#: The inventory strip's width in slots: always nine, one per number key.
STRIP_SIZE = 9
#: A strip slot holding a spell keeps ``"spell:<spell id>"`` (item ids never
#: have the colon), so spells and carried things share the nine number keys.
STRIP_SPELL = "spell:"
#: Slots in the pack (the player's inventory) before a satchel's: each one
#: holds a stack, or a single weapon (a pair to dual wield takes two).
PACK_SLOTS = 20
#: How far from the player something dropped lands (world units).
DROP_DISTANCE = (45.0, 75.0)
#: How near a talkable NPC must be for its speech bubble to appear. Kept a short
#: step beyond the interaction range so a bubble means "you are close enough to
#: talk", rather than floating over every NPC across the settlement — the cue
#: should only show when the player is genuinely near a character with dialogue.
BUBBLE_RADIUS = 190.0
DEFEND_SIGHT = 700.0
#: A follow_player companion tries to stay within this distance of the
#: player when it isn't fighting (see _follow_player_dest / _decide).
FOLLOW_DISTANCE = 220.0
#: How far a companion will look for a target the *player* just struck
#: before joining in (see _provoke's follower-alert pass).
FOLLOW_ASSIST_RADIUS = 900.0
#: Raised followers defend this close circle, with a larger return leash and
#: an inner circle they keep clear so the caster can move freely.
RAISED_DEFEND_RADIUS = 380.0
RAISED_LEASH = 480.0
RAISED_PERSONAL_SPACE = 110.0
#: Guards notice a wanted player when the player enters this radius.
BOUNTY_NOTICE_RADIUS = 700.0
#: Maximum distance the player may get from the escort guard before resisting arrest.
ESCORT_BREAKAWAY_DISTANCE = 320.0
#: Nearby guards who join the pursuit after an escort escape.
GUARD_PURSUIT_RADIUS = 1200.0
#: The sign over a prison marker in play: how far above the marker it floats
#: and its billboard size (world units).
PRISON_SIGN_RISE = 70.0
PRISON_SIGN_SIZE = (56.0, 56.0)
#: A surrendered player is considered delivered when close to the prison marker.
PRISON_ARRIVE_RADIUS = 96.0
PRISON_MARKER_NAME = "prison"
#: How close a hostile must be before a non-combatant NPC breaks off and flees.
FLEE_SIGHT = 480.0
#: How near a witness must stand to a guard to give their account (mirrors the
#: director's own TELL_RADIUS, which is what actually resolves the report).
REPORT_ARRIVE_RADIUS = 200.0
_RALLY_THRESHOLD = 0.5
_FLEE_THRESHOLD = -0.2
#: Seconds a struck actor flashes red (mirrors engine MONSTER_HIT_FLASH_TIME).
HIT_FLASH_TIME = 0.18
#: How far a melee swing reaches / a shot can pick a target.
MELEE_REACH = 170.0
BOW_REACH = 2400.0
#: Holding left mouse with a bow draws it: how long a full draw takes, and
#: how far an arrow flies loosed with the bow barely drawn and fully drawn.
BOW_FULL_DRAW_SECONDS = npc_archery.BOW_FULL_DRAW_SECONDS
#: The player's bow, heard (assets/sounds; cut from bowsounds.mp3, a real bow
#: drawn and loosed, by tools/split_bow_sounds.py): the draw while the bow is
#: drawn and the charge pie is up, the release the moment the arrow is loosed.
#: Both are heard from the archer -- centred on whoever holds the bow.
#: A body blown apart by an overkill (assets/sounds), heard from where it stood.
GIB_SOUND = "gib.mp3"
BOW_DRAW_SOUND = "bow_draw.mp3"
BOW_RELEASE_SOUND = "bow_release.mp3"
#: The draw plays on this channel, so loosing or lowering the bow cuts it off.
BOW_DRAW_CHANNEL = "player_bow_draw"
BOW_MIN_RANGE = npc_archery.BOW_MIN_RANGE
BOW_MAX_RANGE = npc_archery.BOW_MAX_RANGE
#: How fast an arrow flies.
ARROW_SPEED = npc_archery.ARROW_SPEED
#: Frontal cone (dot threshold) for auto-target selection.
AIM_DOT = 0.55
# Melee is close-quarters and forgives a wider stance than ranged aiming —
# ~106 degrees full cone vs the ~67 degrees ranged weapons get.
MELEE_AIM_DOT = 0.30

#: Screens that deliberately refuse Escape (see game/ui/screens.py): character
#: creation walks back a step and then sits still, and the level-up screen makes
#: you choose. Escape inside them is *not* a way out, so whoever hosts the game
#: — the editor's play mode above all — must not hand Escape to the screen and
#: assume it will be consumed, or the player is trapped with no way to stop
#: playing. :meth:`MiniwindSession.escape_closes_modal` is that question.
ESCAPE_LOCKED_SCREENS = frozenset({"charcreate", "levelup"})

DICE_ANIMATION_SHAKE = SHAKE_DURATION
DICE_ANIMATION_ROLL = ROLL_DURATION
DICE_ANIMATION_FADE = FADE_DURATION
DICE_DISPLAY_DURATION = DICE_ANIMATION_SHAKE + DICE_ANIMATION_ROLL + DICE_ANIMATION_FADE + 1.0
DICE_TYPES = ("d4", "d6", "d8", "d10", "d12", "d20")
#: How long an explained roll stays in the HUD's roll log, and how many it keeps.
ROLL_LOG_SECONDS = 8.0
ROLL_LOG_MAX = 6
#: A search's dice (game/rpg/loot.py): every "Roll to find ..." of one search
#: in one box; the special and how-many rolls that come with them.
LOOT_FIND_SOURCE = "loot.drop"
LOOT_SOURCES = (LOOT_FIND_SOURCE, "loot.rarity", "loot.quantity")
#: A roll that waits for the player's box (a search made with the killing
#: blow) takes it once the roll before has been thrown this long: every die
#: has landed (no roll lasts past 1.2 s) and its verdict has been read.
QUEUED_ROLL_AFTER = 2.2

#: Probability an NPC/creature with no authored handedness is left-handed. Left
#: handedness is deliberately rare, so most actors wield on the right.
LEFT_HANDED_CHANCE = 0.2

#: A carried torch floats a warm dynamic light on its holder. Height above the
#: holder's feet, and the fallback light params a torch item may override.
TORCH_LIGHT_HEIGHT = 70.0
TORCH_DEFAULT_RADIUS = 380.0
TORCH_DEFAULT_INTENSITY = 1.5
TORCH_DEFAULT_COLOUR = [255, 170, 80]
#: How far a flame's brightness and reach waver around their base (fractions).
TORCH_FLICKER_INTENSITY = 0.18
TORCH_FLICKER_RADIUS = 0.06
#: Hostile factions whose members can be put off a fight by a repulsive
#: face, how near the player they must be to judge it, and for how many game
#: hours they stay put off.
REPEL_RADIUS = 520.0
REPEL_HOURS = 3.0
REPELLABLE_FACTIONS = frozenset({"bandits", "cultists"})
#: How long a quest's arrow target / guidance is reused before it is looked
#: up again (the HUD asks every frame).
QUEST_LOOKUP_SECONDS = 0.25
#: How near the player must come to their map waypoint for it to be reached
#: (and cleared), world units.
WAYPOINT_REACHED = 160.0
#: How often (seconds) the roads are compared with the graph built from them.
ROAD_CHECK_SECONDS = 2.0
#: How near a walker must come to a road node to go on to the next.
ROAD_NODE_REACH = 96.0
#: A walker's road leg is planned again when its goal moves this far, or when
#: it is this far from the road node it was heading for (knocked off it).
ROAD_GOAL_SLACK = 200.0
ROAD_LOST = 2600.0
#: Walking on a road -- within this distance of it -- is quicker than
#: across country.
ROAD_SPEED = 1.15
ROAD_WIDTH = 120.0
#: States in which a walker has something more pressing than a good road:
#: a fight, a fright, a chase, an errand that cannot wait, a leader to keep up
#: with.
ROAD_SKIP_STATES = frozenset((sched.COMBAT, sched.FLEE, sched.ALERT, sched.RALLY,
                              sched.REPORT, sched.CONFRONT, sched.FOLLOW, "PURSUE",
                              "SEARCH", "INVESTIGATE", "ARREST_APPROACH",
                              "ARREST_READY", "AWAKENED"))
#: An NPC drinks a healing potion from its pack at or below this share of
#: its health -- a caster a magicka potion at or below this share of its
#: magicka -- and not again for this many seconds.
NPC_DRINK_HEALTH = 0.35
NPC_DRINK_MAGICKA = 0.2
NPC_DRINK_SECONDS = 4.0
#: How long the shield takes to swing up into a block, or back down (s).
BLOCK_TWEEN_SECONDS = 0.06
#: How long a guard's "!" shows when he reacts to something.
MARK_FLASH_SECONDS = 1.6
#: A brawler at or below this fraction of their health has had enough.
SUBDUE_FRACTION = 0.45
#: How long a spoken line hangs over a head, and how near the player it must
#: be said to be shown.
BARK_SECONDS = 3.0
BARK_RADIUS = 1800.0
#: A civilian's confidence from the most charismatic guard in sight: nothing
#: at or below this Charisma, and this much per point above it.
CHARISMA_LEAD_FROM = 40
CHARISMA_LEAD_PER_POINT = 0.006
# ------------------------------------------------------------ screen shake
#: How hits shake the screen, in the manner of the Infinity Engine games: a
#: choppy rattle (the view jumps to a new random spot SHAKE_STEPS_PER_SECOND
#: times a second) rather than a smooth wobble, the hardest jump first,
#: dying away -- and only the world shakes, never the HUD (host.HUD_SHAKE).
#: Each is (how far, as a fraction of the camera's height; seconds).
SHAKE_STEPS_PER_SECOND = 28.0
CRIT_SHAKE = (0.024, 0.40)        # your critical hit
KILL_SHAKE = (0.018, 0.32)        # your killing blow
GIB_SHAKE = (0.032, 0.48)         # your overkill: the body blown apart
#: How wide (world units) the player's picture is when it is blown apart.
PLAYER_GIB_BODY = 96.0
CRIT_KILL_SHAKE = (0.044, 0.60)   # your critical killing blow: the hardest of all
#: A heavy blow taken: starts at HURT_SHAKE_FROM of the player's health and
#: peaks at half of it.
HURT_SHAKE = 0.012
HURT_SHAKE_FROM = 0.2
#: How near the terrain's surface the ground under blood must be for it to be
#: stamped into the terrain (further, and it is lying on something built).
STAMP_GROUND_TOLERANCE = 8.0
#: A blow taken for this share of the player's health puts their blood on
#: the screen's edge.
HURT_SCREEN_BLOOD = 0.08
#: How near townsfolk must be for a slain monster to count as defending them.
DEFEND_RADIUS = 600.0
#: How long a thought (what an NPC is thinking, not saying) hangs over a head.
THOUGHT_SECONDS = 3.5
#: What the player says to a teacher (game/rpg/training.py).
TRAIN_PROMPT = "I'd like some training."
TUTOR_PROMPT = "What spells can you teach me?"
JOIN_CIRCLE_PROMPT = "I wish to join the Arcane Circle."
#: What floats up over a caster -- the player or anyone else -- whose spell
#: fizzles, and for how long.
FIZZLE_TEXT = "*fizzled*"
FIZZLE_SECONDS = 1.6


def _is_knock(spell) -> bool:
    """Whether *spell* is Knock (its effect opens a lock)."""
    return spell is not None and any(e.get("kind") == "knock" for e in (spell.effects or []))
#: Over every attacker in a fight -- the player, an NPC, an animal -- as its
#: d20 to-hit roll lands or misses (game/rpg/armour_class.py).
HIT_TEXT = "HIT"
MISS_TEXT = "MISS"
ATTACK_FLOAT_SECONDS = 1.0
#: Anticipation: a result is never told before its die has landed, and then
#: only after this beat -- HIT / MISS / Crit!, the damage number, the blood,
#: the shake, the target's health bar (see _present_player_blow).
REVEAL_PAUSE = 0.08
#: Over the player when their blow is a critical hit: it replaces HIT, and
#: any speech bubble, bark or thought over the player gives way to it.
CRIT_TEXT = "Crit!"
CRIT_FLOAT_SECONDS = 1.4
#: Two townsfolk talking: how long a rumour's opener is up (longer than an
#: ordinary bark: it says more), how close they must be to pass the time of
#: day, how long before either does so again (s), and the chance per decision
#: pass that some nearby pair does. A reply comes as the opener fades, so the
#: two lines read in turn rather than at once.
GOSSIP_SECONDS = 4.5
BARK_FADE = 0.4
CHAT_RADIUS = 160.0
CHAT_COOLDOWN = 60.0
CHAT_CHANCE = 0.04
#: A resident volunteering to the player something they believe
#: (game/sim/rumours.py): how close the player must be, how long the line is
#: up, the chance per decision pass (more at an inn: tavern talk), and how
#: long before that resident volunteers again (s).
VOLUNTEER_RADIUS = 220.0
VOLUNTEER_SECONDS = 5.5
VOLUNTEER_CHANCE = 0.03
TAVERN_FACTOR = 3.0
VOLUNTEER_COOLDOWN = 90.0
#: Grass parting (engine Terrain.set_grass_pushers): the player's push
#: radius, how far from the player actors still part the grass, and the
#: most actors reported. An actor's radius follows its sprite's width.
PLAYER_GRASS_RADIUS = 46.0
GRASS_PUSH_REACH = 1400.0
GRASS_PUSHERS = 20
#: The routines in which somebody has time to chat.
CHAT_STATES = frozenset(("", "IDLE", "WANDER", "WORKING", "GOING_TO_WORK",
                         "GOING_HOME", "PATROL"))
STOP_SHOUTS = ("Stop right there!", "Halt! In the name of the law!",
               "You there! Stop!", "That's far enough, criminal.")
BREAK_UP_SHOUTS = ("Break it up!", "Oi! Enough of that!", "Stop this at once!",
                   "Hands off him!")
SUBDUED_SHOUTS = ("That's enough! Go home, the both of you.",
                  "Any more of that and it's the cells.", "Settle down. Now.")
CHARGE_SHOUTS = ("To arms!", "Raiders! With me!", "Not in my town!",
                 "Steel out, lads!")
#: A guard struck down calls the watch: every guard of his town this near
#: (world units) comes running to overpower whoever did it.
GUARD_AID_RADIUS = 1600.0
AID_SHOUTS = ("Guards! To me!", "Guard down! Take them!", "Help! The watch is attacked!",
              "Seize them, lads!")
#: A shield raised towards an explosion as it goes off: the damage taken and
#: the push, as fractions of the full blast.
BLAST_BLOCK_DAMAGE = 0.95
BLAST_BLOCK_PUSH = 0.80
# Slow Time (game.rpg.magic "slow_time"): its rule and its numbers live in
# game/slow_time.py, one record per world; the session draws it.
from .slow_time import (  # noqa: F401,E402
    SLOW_TIME_SCALE, SLOW_TIME_SECONDS, SLOW_TIME_PER_LEVEL, SLOW_TIME_FROM_LEVEL,
    SLOW_TIME_FADE, SLOW_TIME_COLOUR, SLOW_TIME_LIGHT_RADIUS, SLOW_TIME_LIGHT_INTENSITY,
    SLOW_TIME_LIGHT_HEIGHT, SLOW_TIME_FLICKER_FLOOR, SLOW_TIME_BUBBLE_SCALE,
    SLOW_TIME_BUBBLE_LENS, SLOW_TIME_BUBBLE_PULSE, SLOW_TIME_BUBBLE_PULSE_HZ,
    SLOW_TIME_BUBBLE_RIM, SLOW_TIME_BUBBLE_SHIMMER, SLOW_TIME_BUBBLE_FILL,
    SLOW_TIME_CASTER_HEIGHT, slow_time_seconds, slow_time_flicker)
from . import slow_time as slow_time_mod


def cast_icon_alpha(age):
    """A cast icon's opacity *age* seconds after the cast: fading in, held,
    fading out; None once it is over."""
    if age < 0.0:
        return 0.0
    if age < CAST_ICON_FADE_IN:
        return age / CAST_ICON_FADE_IN
    age -= CAST_ICON_FADE_IN
    if age < CAST_ICON_HOLD:
        return 1.0
    age -= CAST_ICON_HOLD
    if age < CAST_ICON_FADE_OUT:
        return 1.0 - age / CAST_ICON_FADE_OUT
    return None


#: A fall of more than this many world units kills outright (the backstop
#: for a map's hurt trigger at the edge of the world).
FATAL_FALL = 2000.0
#: A move of more than this between two ticks is a teleport (fast travel, a
#: portal, a respawn), never part of a fall.
FALL_TELEPORT_STEP = 400.0
FALL_DEATH = "Fell to their death"
EDGE_DEATH = "Fell off the edge of the world"
#: How fast an over-encumbered player moves, as a fraction of normal.
ENCUMBERED_SPEED = 0.33
#: Light Fingers practice (skill-use difficulty) each theft earns.
THEFT_PRACTICE = 1.0
#: Spawn points' actors are given ids from this namespace and their spawner
#: and slot, so each keeps the same uuid every time its map is entered.
SPAWN_ID_NAMESPACE = uuid.UUID("6f1c2a8e-3b7d-4e59-9a0c-5d2e8b7f4a11")
#: The light a spell bolt carries with it, in the spell's colour.
BOLT_LIGHT_RADIUS = 420.0
BOLT_LIGHT_INTENSITY = 2.2
#: A lingering bolt light (a spell's ``linger``, Flare's) holds where the
#: bolt landed for its time, then fades out over this many seconds.
BOLT_LINGER_FADE = 3.0

#: Wisp companion light — how far it may wander from the player, and its four
#: possible hues (RGB 0-255). One is picked at cast time and never changes.
WISP_LEASH = 150.0
WISP_COLOURS = [
    [220, 235, 255],   # cool white
    [150, 190, 255],   # light blue
    [250, 240, 170],   # pale yellow
    [255, 180, 215],   # pink
]

# ---------------------------------------------------------------------------
# The reaper. One death in four is attended: Death fades in a little way off,
# walks over to the body, takes it with a stroke of his scythe and is gone
# again. He is pure spectacle — he damages nothing, cannot be attacked or
# talked to, is invisible to the simulation and leaves nothing behind. See
# _maybe_send_the_reaper.
# ---------------------------------------------------------------------------
#: How often a fallen NPC is visited at all: one death in eight.
REAPER_CHANCE = 1.0 / 8.0
#: He appears this far off -- beyond the edge of the overhead view -- on the
#: far side of the body from the player, and walks in.
REAPER_ARRIVE_DIST = (1150.0, 1400.0)
#: The most of him that is ever seen: he is never more than a shade.
REAPER_MAX_OPACITY = 0.7
#: Seconds to fade in on arrival, and to fade out on leaving.
REAPER_FADE_IN = 1.0
REAPER_FADE_OUT = 0.9
#: He glides — no pathfinding, no collision, no gravity.
REAPER_SPEED = 180.0
#: How close he comes before he swings.
REAPER_REACH = 70.0
#: The stroke of the scythe, and the very short pause after it before he goes.
REAPER_SWING = 0.5
REAPER_LINGER = (0.15, 0.8)
#: An approach that cannot finish (the body moved, or is walled off) gives up
#: and reaps from where it stands rather than gliding forever.
REAPER_APPROACH_TIMEOUT = 14.0
#: However bloody it gets, no more than this many at once.
REAPER_MAX = 3
#: His head and his weapon. He is drawn at the one head size, like everyone.
REAPER_HEAD = "reaper"
REAPER_WEAPON = "scythe"


_ARCHIVED_SOUNDS = None


def sound_available(name: str) -> bool:
    """Whether an interface sound *name* ships with the game: in any mounted
    ``assets/*.fiopak`` (sounds.fiopak, sounds2.fiopak, ...) or loose under
    ``assets/sounds``. (Checking only the loose folder silenced every
    interface sound once they were archived.)"""
    if os.path.isfile(os.path.join(SOUND_DIR, name)):
        return True
    if _ARCHIVED_SOUNDS is not None:          # pinned by a test
        return name in _ARCHIVED_SOUNDS
    from engine import asset_archives
    return asset_archives.in_archive(f"assets/sounds/{name}")


class _PlayerActor:
    """The player, wearing the same shape every other simulation actor has.

    :mod:`game.sim` reasons about anything with ``.pos`` and ``.properties``.
    Giving the player that shape is what lets an NPC witness the player, form a
    belief about the player, gossip about the player and appraise the player
    through exactly the same code paths it uses for a bandit — instead of the
    game carrying a parallel "what the player did" system.

    The properties dict is refreshed from the live character/session rather than
    copied once, so sneaking, the carried torch and the player's name are always
    current when perception asks.
    """

    def __init__(self, session):
        self._session = session
        self.properties = {"is_player": True, "faction": "player",
                           "team": "player", "display_name": "You",
                           "name": "player", "combatant": True, "courage": 1.0}

    @property
    def pos(self):
        return self._session._player_pos()

    def refresh(self):
        s = self._session
        p = self.properties
        try:
            char = s.game.character
            p["display_name"] = str(getattr(char, "name", "") or "You")
            p["alignment"] = float(getattr(char, "alignment", 0.0))
        except Exception:
            pass
        p["sneaking"] = bool(getattr(s.game, "sneaking", False))
        # Sneak skill: a sneaking player is harder to see still.
        try:
            p["stealth"] = sim_perception.sneak_stealth(
                s.game.character.skill("sneak"), p["sneaking"])
        except Exception:
            p["stealth"] = 0.0
        # Light Fingers: a theft is harder to see done.
        try:
            p["sleight"] = sim_perception.sleight(s.game.character.skill("light_fingers"))
        except Exception:
            p["sleight"] = 0.0
        p["dead"] = bool(getattr(s.logic, "player_dead", False))
        return self


#: Where interface sounds live (the engine's sound folder), and the one a
#: purchase or sale makes.
SOUND_DIR = os.path.join("assets", "sounds")
TRANSACTION_SOUND = "transaction.mp3"
#: Heard whenever a potion is drunk (assets/sounds).
DRINK_SOUND = "drink.mp3"
#: Heard whenever the player casts a spell that works (assets/sounds).
SPELLCAST_SOUND = "spellcast.mp3"
#: Heard when a spell fizzles: the player's, or a caster's near enough.
FIZZLE_SOUND = "sizzle.mp3"
#: Resurrection's own sound, in place of SPELLCAST_SOUND (silent until the
#: file is in assets/sounds).
RESURRECTION_SOUND = "resurrection.mp3"
#: Heard everywhere when Slow Time is cast (silent until the file is in
#: assets/sounds).
SLOW_TIME_SOUND = "slowtime.wav"
#: A spell cast shows its icon over the caster's head: fading in, held, then
#: fading out (seconds, real time).
CAST_ICON_FADE_IN = 0.3
CAST_ICON_HOLD = 1.5
CAST_ICON_FADE_OUT = 0.25
#: The pad's shake when a lock pick finds a pin's sweet spot: (low motor,
#: high motor, milliseconds).
LOCKPICK_SWEET_RUMBLE = (0.25, 0.7, 140)
#: Heard when the player discovers a place (assets/sounds).
DISCOVER_SOUND = "discover.mp3"
#: A guard stopping the player to arrest them says one of these, at random.
ARREST_SOUNDS = ("arrest1.mp3", "arrest2.mp3")

#: Marks an NPC can show above its head: "!" heightened (alarmed, startled,
#: coming for you), "?" puzzled (searching, unsure). game/ui/hud.py draws them.
HEAD_MARKS = ("!", "?")


def _segment_distance(p, a, b) -> float:
    """Ground distance from *p* to the segment *a*-*b* (each ``(x, z)``)."""
    dx, dz = b[0] - a[0], b[1] - a[1]
    seg2 = dx * dx + dz * dz
    t = 0.0 if seg2 <= 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dz) / seg2))
    return math.hypot(p[0] - (a[0] + dx * t), p[1] - (a[1] + dz * t))


class SessionMemory:
    """A plain in-memory stand-in for the plugin ``GlobalStore``.

    Everything an NPC knows -- what they witnessed, their opinion of the
    player, the writs against them, the quests' flags -- lives in the store.
    Without one, every write was silently dropped and the world forgot each
    thing the instant it happened: no witness, no grudge, no comrade
    rallying. A session started without the host's store (a test, a tool,
    a launch path that did not connect the plugin host) keeps its memory here
    instead. It lives as long as the session and is not written to disk."""

    def __init__(self):
        self._data: Dict = {}

    def get(self, key, default=None, store="plugins"):
        return self._data.get(store, {}).get(str(key), default)

    def set(self, key, value, store="plugins"):
        self._data.setdefault(store, {})[str(key)] = None if value is None else str(value)

    def all(self, store="plugins"):
        return dict(self._data.get(store, {}))

    def delete(self, key, store="plugins"):
        self._data.get(store, {}).pop(str(key), None)


class StateStore:
    """Adapter presenting a plugin ``GlobalStore`` as a string KV store."""

    def __init__(self, globals_store, store_name: str = "miniwind"):
        if globals_store is None:
            globals_store = SessionMemory()
        self._g = globals_store
        self._name = store_name
        # The registry Fio's GlobalStore reads, resolved once: the quest log,
        # the HUD and the dialogue read this store dozens of times a frame,
        # and GlobalStore.get looks the registry up (an import) on each.
        self._registry = None
        try:
            from plugins.api import GlobalStore
            if type(globals_store) is GlobalStore:
                self._registry = globals_store._registry()
        except Exception:
            self._registry = None

    def get(self, key, default="false"):
        if self._g is None:
            return default
        registry = self._registry
        if registry is not None:
            # GlobalStore.get, read straight from the registry it would use.
            data = registry.get(self._name)
            if data is None:
                return default
            key = str(key)
            if key not in data:
                return default
            value = data[key]
            if value is None or type(value) is str:
                return value
        try:
            return self._g.get(key, default, store=self._name)
        except Exception:
            return default

    def set(self, key, value):
        if self._g is None:
            return
        try:
            self._g.set(key, value, store=self._name)
        except Exception:
            pass

    def all(self):
        if self._g is None:
            return {}
        try:
            return self._g.all(store=self._name)
        except Exception:
            return {}

    def clear(self):
        """Delete every key in this store (used by 'Reset All Progress')."""
        if self._g is None:
            return
        try:
            for k in list(self._g.all(store=self._name).keys()):
                self._g.delete(k, store=self._name)
        except Exception:
            pass



@functools.lru_cache(maxsize=65536)
def _slug_text(text: str) -> str:
    """``MiniwindSession._slug``: memoised, as every Play start slugs the
    same few thousand names again."""
    return "".join(ch.lower() if ch.isalnum() else "_" for ch in text).strip("_")

_NUMBER_WORDS = ("Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven",
                 "Eight", "Nine", "Ten")


def _number_word(n) -> str:
    """"One" for 1 ... "Ten" for 10; the digits past that."""
    n = int(n)
    return _NUMBER_WORDS[n] if 0 <= n < len(_NUMBER_WORDS) else str(n)


class MiniwindSession(SettlementLaw):
    """Owns the clock, the player character, NPC AI and dialogue state."""

    #: The number keys pick inventory strip slots (game/host.py), so the
    #: engine leaves 1-4 alone rather than reading them as its weapon slots.
    owns_number_keys = True

    @property
    def player_key(self):
        coop = getattr(self,"coop",None)
        return "player:" + self.player_id if coop is not None else PLAYER_KEY

    def __init__(self, logic, cfg: Dict = None, globals_store=None):
        self.logic = logic
        cfg = cfg or {}
        # Per-frame item classifications are memoised for a session's life.
        MiniwindSession.overhead_weapon_kind.cache_clear()
        held_weapons.two_handed.cache_clear()
        mins_per_day = (float(cfg.get("minutes_per_day", DEFAULT_MINUTES_PER_DAY))
                        or DEFAULT_MINUTES_PER_DAY)
        self.clock = GameClock(
            hour=float(cfg.get("start_hour", 8.0)),
            day=int(cfg.get("start_day", 1)),
            hours_per_second=24.0 / (mins_per_day * 60.0),
        )
        self.show_clock = bool(cfg.get("show_clock", True))
        self.difficulty = str(cfg.get("difficulty", "normal"))
        #: Spell ids the map author grants the player at creation (Game Settings
        #: → "Player Spells"). Accepts a list or a comma-separated string.
        _ps = cfg.get("player_spells", [])
        if isinstance(_ps, str):
            _ps = [s.strip() for s in _ps.split(",") if s.strip()]
        self._player_start_spells = list(_ps) if isinstance(_ps, list) else []
        self.region_name = str(cfg.get("region_name", "The Vale of Miniwind"))
        #: A cave or dungeon (Game Settings): it has cave music (game/music.py).
        self.underground = bool(cfg.get("underground", False))
        self.store = StateStore(globals_store, str(cfg.get("state_store", "miniwind")))
        self.head_registry = WorldHeadRegistry(self.store)

        self.rng = random.Random()
        self.game = GameState(self.store, rng=self.rng)
        self._true_dice()
        self.law = Writs(self.store)
        self._arrest_region = ""
        self.needs_char_creation = str(cfg.get("start_scenario", "prompt")) == "prompt"
        #: The key hints a new character is shown (game/key_hints.py): armed
        #: by begin_new_character only, so never for a loaded save.
        self.key_hints = None
        #: Which map this is, for what it remembers (game/map_memory.py): the
        #: map's own settings entity, else its region's name.
        self._map_key = str(cfg.get("id") or cfg.get("region_name") or "")

        # Register quests. Precedence (later wins): built-ins < legacy map quests
        # < external .quest files. Quests now live as human-readable .quest files
        # in the project's quests/ folder (game.rpg.quest_files); any list still
        # authored on an old GameSettings entity is honoured first for backward
        # compatibility, then the folder overrides it.
        import game.rpg.quests as _quests
        import game.rpg.quest_files as quest_files
        map_quests = cfg.get("quests")
        if isinstance(map_quests, list):
            _quests.load_definitions(map_quests)
        try:
            file_defs = quest_files.load_quest_defs()
            if file_defs:
                _quests.load_definitions(file_defs)
        except Exception:
            pass

        self._decision_accum = 0.0
        self._last_hour_int = -1
        #: In-game day last seen by the tick, so a day rollover triggers the
        #: off-screen daily resolution (merchant restock, debts, mourning fade,
        #: harvest — see game.rpg.daily) exactly once per day.
        self._last_day = None
        self._attack_cooldown = 0.0
        #: The off hand's own swing timer, when dual wielding: each hand
        #: strikes on its own button and its own rhythm.
        self._offhand_cooldown = 0.0
        self._cast_cooldown = 0.0
        #: Waiting for a click to say where the spell goes (cast mode "aimed").
        self.spell_aiming = False
        #: The aim is Knock's: a hand cursor, and a click picks a container.
        self.knock_aiming = False
        #: The facing to cast along, in "aimed" mode once clicked: set for the
        #: one cast it was clicked for.
        self._cast_aim = None
        #: Live combat actors (NPCs/creatures), refreshed once per decision pass
        #: so per-NPC threat lookups iterate a short cached list instead of
        #: re-scanning the whole scene (markers, lights, brushes…) for each NPC.
        self._actors: List = []
        #: Recently dead actors, refreshed alongside _actors so the confidence
        #: calculation can penalise for visible casualties without a global scan.
        self._dead_actors: List = []
        #: Names of NPCs already reaped, so a death is turned into a settlement
        #: consequence exactly once (even across the low-frequency tick).
        self._deaths_seen = set()

        #: PERF: per-tick the runtime used to scan the whole ``logic.things``
        #: list ~8 times (pickups, spellbooks, triggers, locations, arrest,
        #: reap, movement, attack-anim), each time re-normalising every thing's
        #: type string. Instead we build one normalised type -> [things] index
        #: and reuse it, rebuilding only when the things list actually changes
        #: (membership add/remove changes its length; a whole-list swap changes
        #: its identity — both are caught by the cheap ``(id, len)`` token).
        self._type_index: Dict[str, list] = {}
        self._type_index_token = None

        #: Says when an autosave is due; the host makes it (game/autosave.py).
        from .autosave import Autosaver
        self.autosave = Autosaver(self)

        # transient UI state (driven by plugin/input, read by overlays)
        self.interact_prompt = ""       # e.g. "Press E to talk to Thalen"
        self.dialogue: Optional[DialogueRunner] = None
        self.dialogue_npc = None
        self.dialogue_options = []      # for merchant/persuade extra options
        self.container_thing = None     # the world Container the player has open
        self.lockpick_attempt = None
        self.lockpick_thing = None
        self.open_screen = None         # None | 'inventory' | 'character' | 'journal' | 'spells' | 'charcreate' | 'map' | 'levelup' | 'container'
        #: The full map was asked for (M, a quest's *Show on map*): "player"
        #: or (x, z, label); the host opens the pause menu's MAP page on it.
        self.map_request = None
        self.notifications: List[Dict] = []   # timed toast messages
        self.floaters: List[Dict] = []         # floating combat text
        self._blocking = False
        self._player_flash = 0.0               # red-flash timer when hurt
        self.merchant_npc = None
        #: Active arrest flow: one guard approaches, escorts, or starts pursuit.
        self._arrest_guard = None
        self._arrest_state = ""
        self._arrest_notice_sent = False
        #: Fights in progress, as (actor, who it is swinging at) pairs. Rebuilt
        #: once per decision pass by _refresh_actor_cache.
        self._fights = []
        #: The live watch, rebuilt alongside _actors. See _refresh_actor_cache.
        self._guards: List = []
        #: Markers grouped by their authored kind, rebuilt only when the scene
        #: changes. See _markers_of_kind.
        self._marker_kinds: Dict[str, list] = {}
        self._marker_kinds_token = None
        #: MiniWind's actor index (game/world_index.py), rebuilt at the top of
        #: every tick by _rebuild_world_index and resolved once per tick
        #: through _world_index. Fio decides relevance (Big World's _sim_tier
        #: stamps); this only snapshots positions/teams/liveness for queries.
        self.world_index = WorldIndex()
        self._wi_live = False
        self._wi_cache = None
        #: Alternates 0/1 each decision pass. TIER_ACTIVE NPCs decide on the
        #: pass matching their row parity, so half of the near world re-plans
        #: each pass and the cost is spread instead of spiking.
        self._decision_phase = 0
        self._offscreen_tick = 0
        #: id(actor) -> (x, z, y) where it was last stood on the ground.
        self._grounded = {}
        #: The fights worth remembering, and where everyone in them came from
        #: (game/encounters.py, game/provenance.py).
        from .encounters import EncounterRecorder
        # On the world's own clock (the tick deltas the archers and spells
        # time by): a pause, a screen or the inventory is not a quiet spell.
        self.encounters = EncounterRecorder(
            self, clock=lambda: float(self.__dict__.get("_archery_clock", 0.0)))
        #: Routes round walls for every walker (game/navigation.py).
        from .navigation import Navigator, PlanningBudget
        budget = getattr(logic, '_miniwind_navigation_budget', None)
        if budget is None:
            budget = logic._miniwind_navigation_budget = PlanningBudget()
        self.nav = Navigator(self._blocked_by_wall, revision=self._navigation_revision,
                             planning_budget=budget)
        #: The map's ROAD_* nodes as a prebuilt navigation graph
        #: (game/road_nav.py), rebuilt only when the roads change; and each
        #: walker's current road leg, by id.
        from .road_nav import RoadCache
        self.roads = RoadCache()
        self._road_graph = None
        self._road_plans: Dict[int, Dict] = {}
        self._roads_checked = -1e9
        #: type name -> (bucket, len, frozenset of ids); see _type_ids.
        self._type_id_cache = {}
        #: The camera height the wheel asked for (None: never zoomed).
        self.zoom_height = None
        #: How far the bow is drawn (0..1) while left mouse is held, else
        #: None; the HUD draws it as a filling pie.
        self.bow_charge = None
        #: Right-mouse presses and releases from the view ("press", "release",
        #: "cancel"), handled on the logic thread by _update_bow_draw.
        self._bow_input = collections.deque()
        #: One-off effects (a fist's burst) and when each is cleared away.
        self._transient_effects = []
        #: Fio projectile tag -> sprite, for the arrows in flight: the game
        #: draws these itself, as arrows (see :meth:`_split_projectiles`).
        self._arrow_tags = {}
        #: Every NPC / creature archer mid-draw: they draw a bow by the
        #: player's own rules (game/npc_archery.py).
        self.archery = npc_archery.NpcArchery(self)
        #: Arrows that struck a barrel stay in it, to be pulled out with the
        #: interact key (game/stuck_arrows.py).
        self.stuck_arrows = StuckArrows(self)
        #: An arrow that flies past the player's head, missing by inches,
        #: whooshes (game/near_miss.py).
        from .near_miss import NearMiss
        self.near_miss = NearMiss(self)
        import game.npc_magic as npc_magic
        self.npc_magic = npc_magic.NpcMagic(self)
        # What magic looks like: casts, bolts, impacts, wards (game/magic_fx.py),
        # drawn by game/ui/magic_gl.py and game/ui/magic_overlay.py.
        from .magic_fx import MagicFX
        self.magic_fx = MagicFX(player_pos=self._player_pos)
        self.magic_fx.wards = self._magic_wards
        self.magic_fx.hands = self._magic_hands
        self._fx_tints = ()
        # Casters and archers keep their distance, but can be run down
        # (game/combat_tactics.py); everyone else is routed round walls.
        from .combat_tactics import CombatTactics
        from engine.monster_constants import MONSTER_WALL_MARGIN
        self.tactics = CombatTactics(lambda: getattr(self, "_archery_clock", 0.0), self.nav,
                                     self._tier_of, busy=lambda t: id(t) in self.archery.drawing,
                                     blocked=lambda x, y, z: self._blocked_by_wall(
                                         x, y, z, MONSTER_WALL_MARGIN))
        from .held_weapons import HeldWeapons
        self.held = HeldWeapons(self)
        #: Farmers reaping with a scythe and tending livestock by day.
        self.farm_work = farm_work.FarmWork(on_collect=self.float_item_gain)
        from .dragon_fire import DragonFire
        from .wildlife import Wildlife
        from .map_memory import MapMemory
        from .rewind import Rewind
        self.rewind = Rewind(self)
        self.memory = MapMemory(self)
        self.wildlife = Wildlife(self)
        self.dragon_fire = DragonFire(self)
        from .windmills import Windmills
        self.windmills = Windmills(self.logic)
        from .flour_supply import FlourSupply
        self.flour_supply = FlourSupply(self)
        #: Flare's fires: who is burning, and fires on the ground (game/burning.py).
        from .burning import Burning
        self.burning = Burning(self)
        #: The wind, and fire running through the long grass before it
        #: (game/wind.py, game/grass_fire.py).
        from .wind import Wind
        from .grass_fire import GrassFire
        self.wind = Wind(random.Random())
        from .weather import Weather
        from .lens_water import LensWater
        self.weather = Weather(random.Random())
        #: Rain on the camera's glass (game/lens_water.py).
        self.lens_water = LensWater(random.Random())
        self.grass_fire = GrassFire(self._grass_fuel, height=self._fire_ground,
                                    wind=self.wind.vector, rng=random.Random())
        #: A storm's lightning strikes and their thunder (game/lightning.py).
        from .lightning import Lightning
        self.lightning = Lightning(random.Random(), ground=self._fire_ground)
        self._fire_clock = 0.0
        self._scorch_clock = 0.0
        self._aftermath_clock = 0.0
        #: What a fire leaves: the news, the lost wheat, the farmers, the
        #: ground recovering (game/fire_aftermath.py).
        from .fire_aftermath import FireAftermath
        self.fire_aftermath = FireAftermath(self)
        self.grass_fire.on_burnt = self.fire_aftermath.burnt
        self.grass_fire.weather = self._fire_weather
        #: Grass fire's flames: FIRE Effects spawned where it burns
        #: (game/flame_spawner.py).
        from .flame_spawner import FlameSpawner
        self.flame_spawner = FlameSpawner(self)
        #: Spell bolts in flight that carry a light: Fio tag -> Light, and
        #: where each lit bolt was last published (tag -> (x, y, z)).
        self._bolt_lights = {}
        self._bolt_positions = {}
        self._lingering_lights = []     # [{light, hold, fade, base}], see _update_bolt_lights
        #: ``((x, y, z), (vx, vy, vz), sprite)`` per arrow in flight, as last
        #: published for the renderer (read by game/ui/arrows.py).
        self.arrows_in_flight = ()
        #: ``(start, end, loosed_at, reached_at)`` of each arrow's flight so
        #: far -- from where it was loosed to where it is (reached at
        #: *reached_at*), or to what it hit -- drawn as a dotted trail behind
        #: it, each dot fading as the arrow leaves it (game/ui/arrows.py).
        self.arrow_paths = ()
        #: projectile tag -> ``[start, end, loosed_at, reached_at]``: the traces behind
        #: :attr:`arrow_paths`, each end following its arrow until it lands.
        self._arrow_traces = {}
        #: Arrows are loosed from the combat AI's thread as well as the tick.
        self._arrow_trace_lock = threading.Lock()
        self._proximity_accum = 0.0
        #: Guards currently running the player down (see _start_arrest_pursuit).
        self._arrest_pursuers = []
        #: NPCs given a mark above their head by set_head_mark: id -> npc.
        self._head_marked = {}
        #: Active Wisp companion light, or None. See _spawn_wisp / _update_wisp.
        self._wisp = None
        #: Reaper visits currently playing out, one per attended corpse. See
        #: _maybe_send_the_reaper / _update_reapers.
        self._reapers: List[Dict] = []
        #: Live torch lights, keyed by holder ("player" or an NPC's id): a
        #: dynamic Light that follows whoever carries a lit torch. See
        #: _update_torch_lights.
        self._torch_lights: Dict = {}
        self._torch_flicker_t = 0.0
        self.dice_type_index = len(DICE_TYPES) - 1
        self.dice_animation: Optional[Dict] = None
        #: Roll boxes over everyone else who rolls (game/ui/hud.py
        #: draw_roll_boxes): ``{id(actor): box}``; the player's own roll is
        #: :attr:`dice_animation`, drawn over the player.
        self.roll_boxes: Dict[int, Dict] = {}
        #: The target panel, bottom right (game/ui/target_panel.py): who the
        #: player is fighting, told of every blow by note_combat().
        from .ui.target_panel import TargetTracker
        self.target_panel = TargetTracker()
        #: Recent explained rolls ("Roll to hit: 7 (need 14+) — FAILED"),
        #: newest last, for the HUD's roll log; "success" is whether the roll
        #: went the player's way.
        self.roll_log: List[Dict] = []
        #: The blood in the world: sprays, splats, pools, gibs (game/gore_fx.py).
        from .gore_fx import GoreFX
        self.gore = GoreFX()
        # Crabs come out of the water for gibs (game/crab_frenzy.py).
        from .crab_frenzy import CrabFrenzy
        self.crab_frenzy = CrabFrenzy(self.rng)
        self.gore.stamp = self._stamp_blood
        # Blood not stamped lies on the floor it fell on, built or not.
        self.gore.ground = lambda x, y, z: fio.ground_height(self.logic, x, z, below=y + 80.0)
        self.game.add_roll_listener(self._on_dice_roll)
        self.game.add_xp_listener(self._on_xp)
        self.game.add_drink_listener(self._on_drink)
        self._attack_anim_time = 0.0   # player stab animation remaining (seconds)
        self._offhand_anim_time = 0.0  # the off hand's, when dual wielding

        # ------------------------------------------------------------------
        # The reactive simulation (game.sim). Everything notable the player or
        # the world does is emitted here as a WorldEvent; the director runs
        # perception → knowledge → interpretation and hands back ranked intents
        # that _decide honours above the daily schedule. The session injects the
        # game's real faction matrix, opinion model and bounty purse so the sim
        # package itself stays engine- and rules-agnostic.
        self.director = Director(
            store=self.store, clock=self.clock, rng=self.rng,
            hostile=factions.is_hostile,
            disposition=self._sim_disposition,
            on_bounty=self._sim_on_bounty,
            on_message=self.game.message,
            on_witness=lambda event, seen: self._after_dice(
                self._notice_wait(), lambda: self.notify(
                    "Someone witnessed your crime." if seen else
                    "Someone heard the disturbance.", 4.0)),
            sight_test=self._witness_sees, region_for=self._law_region,
            on_gossip=self._on_gossip)
        self.director.rumour_decay = self._rumour_decay
        # How much noise the player makes (game/noise.py): footsteps, blows,
        # deeds -- heard by anyone within their hearing, shown on request.
        from .noise import PlayerNoise
        self.player_noise = PlayerNoise()
        self.director.on_player_noise = lambda loudness: self.make_noise(
            self._player_pos(), loudness, "deed", player=True)
        # The player's crimes and kindnesses move their alignment.
        self.director.bus.subscribe(self._alignment_event)
        #: Accumulated game-hours since the last simulation tick, so rumour
        #: propagation and production advance on world time rather than frames.
        self._sim_hours = 0.0
        self._sim_last_hour = float(self.clock.hour)
        #: The roads' population (game/living/world.py): travellers simulated
        #: as data far away and as actors near the player. Built at install.
        self.living = None

        # The simulation's long-lived subsystems. The director owns their
        # lifecycle: each ticks after the pipeline on world time and resets,
        # persists and restores with the event history.
        from .sim.storyteller import Storyteller
        from .storyteller_session import SessionStorytellerHooks
        self.storyteller = self.director.attach(Storyteller(
            self.store, self.director, SessionStorytellerHooks(self)))
        from .sim.factions import FactionSpine
        self.faction_spine = self.director.attach(FactionSpine(
            self.store, self.director, enabled=lambda: self.storyteller.enabled))
        self.director.mood_context = self.faction_spine.mood
        self.director.mood_context_key = self.faction_spine.context_key
        self.director.fact_reader = self.faction_spine.facts
        self.director.ctx.goodwill = lambda a, b: (self.faction_spine.goodwill(a, b)
                                                  if self.faction_spine.enabled() else 0.0)

    def _editor_config(self):
        """The editor's live settings (settings.ini), or None without an editor."""
        return _editor_config

    def _visualise_dice_rolls_enabled(self) -> bool:
        """Read the live editor setting controlling automatic dice visuals."""
        try:
            config = self._editor_config()
            if config is None:
                return False
            return config.getboolean("GAME", "visualise_dice_rolls", fallback=False)
        except (AttributeError, TypeError, ValueError):
            return False

    def _game_flag(self, key, default=True) -> bool:
        try:
            config = self._editor_config()
            if config is None:
                return default
            return config.getboolean("GAME", key, fallback=default)
        except (AttributeError, TypeError, ValueError):
            return default

    def game_mode(self) -> str:
        """``normal`` or ``dynamic`` (``[GAME] game_mode``; pause menu ›
        Options › Game mode). Normal unless set to Dynamic."""
        try:
            config = self._editor_config()
            value = config.get("GAME", "game_mode", fallback="normal") if config is not None else "normal"
        except (AttributeError, TypeError, ValueError):
            return "normal"
        return "dynamic" if str(value).strip().lower() == "dynamic" else "normal"

    def dynamic_mode_enabled(self) -> bool:
        """Dynamic mode: a director stages scenes on the roads
        (game/living/scenarios.py). Off in Normal mode."""
        return self.game_mode() == "dynamic"

    def stack_dialogs_enabled(self) -> bool:
        """Roll boxes too close together join one stack (GAME → "Stack
        dialogs"). On unless turned off."""
        return self._game_flag("stack_dialogs")

    def gore_enabled(self) -> bool:
        """Blood and gibs (GAME → "Gore"). On unless turned off."""
        return self._game_flag("gore")

    def screen_shake_enabled(self) -> bool:
        """Killing blows and crits jolt the screen (GAME → "Screen shake")."""
        return self._game_flag("screen_shake")

    def weather_enabled(self) -> bool:
        """Rain and cloud (``[GAME] weather``, Settings > Game); on by
        default. Off, the sky stays clear and nothing is ever wet."""
        return self._game_flag("weather")

    def storming(self) -> bool:
        """Whether it storms (with the weather on): no one travels."""
        return self.weather_enabled() and self.weather.storming()

    def _fire_weather(self):
        """``(douse, dryness)`` for grass fire: rain fighting it and how dry
        the ground is (game/weather.py); none of it with the weather off."""
        if not self.weather_enabled():
            return 0.0, 1.0
        return self.weather.douse(), self.weather.dryness()

    def grass_fire_enabled(self) -> bool:
        """Fire spreads through long grass and scorches the ground
        (``[GAME] grass_fire``, Settings > Game); on by default. Off, a fire
        on the ground burns where it fell and goes no further."""
        return self._game_flag("grass_fire")

    # -- grass fire (game/grass_fire.py) ---------------------------------------
    #: A man caught in burning grass: how hard it bites and for how long.
    GRASS_BURN_DPS = 4.0
    GRASS_BURN_SECONDS = 4.0
    #: Heat at which burning grass sets someone in it alight.
    GRASS_CATCH_HEAT = 0.35
    #: How often the ground behind the fire is blackened, and how many cells
    #: at a time (each is a stamp into the terrain's paint).
    SCORCH_EVERY = 0.25
    SCORCH_BATCH = 8
    #: The charred-ground stamps (game/tools/make_scorch_art.py).
    SCORCH_ART = tuple(f"assets/sprites/miniwind/scorch/scorch_{i}.png" for i in range(4))

    def _grass_fuel(self, xs, zs):
        """How much will burn at each point (0..1), read from the terrain:
        tall tundra heath and wheat burn hot, ordinary meadow a little; no
        fuel where the ground is painted (roads, floors, scorch, blood),
        in the swamp, on sand or snow."""
        xs = np.asarray(xs, np.float32)
        zs = np.asarray(zs, np.float32)
        ter = fio.terrain(self.logic) if self.logic is not None else None
        if ter is None or not len(xs):
            return np.zeros(len(xs), np.float32)
        try:
            from engine import terrain_biomes as tb
            w = np.asarray(ter.biome_weights_batch(xs, zs), np.float32)
            tall = w[:, tb.WHEAT]
            if w.shape[1] > tb.TUNDRA:
                tall = np.maximum(tall, w[:, tb.TUNDRA])
            meadow = 0.12 if getattr(ter, "meadow_grass", False) else 0.0
            fuel = tall + meadow * (1.0 - tall)
            fuel = fuel * tb.bare_keep(w) * np.clip(1.0 - w[:, tb.SWAMP] * 2.0, 0.0, 1.0)
            paint = np.asarray(ter._paint_alpha_batch(xs, zs), np.float32)
            fuel = np.where(paint < getattr(ter, "GRASS_PAINT_CLEAR", 0.25), fuel, 0.0)
            return np.clip(fuel, 0.0, 1.0).astype(np.float32)
        except Exception:
            return np.zeros(len(xs), np.float32)

    def _fire_ground(self, x, z) -> float:
        g = fio.ground_height(self.logic, x, z) if self.logic is not None else None
        if g is None:
            ter = fio.terrain(self.logic) if self.logic is not None else None
            g = ter.get_height_at_safe(x, z) if ter is not None else 0.0
        return float(g or 0.0)

    def ignite_grass(self, pos, by=None) -> bool:
        """Set the grass at *pos* alight, if grass fires are on and anything
        there will burn."""
        if pos is None or not self.grass_fire_enabled():
            return False
        lit = self.grass_fire.ignite(float(pos[0]), float(pos[2]), by=by)
        if lit:
            self.fire_aftermath.ignited(float(pos[0]), float(pos[2]))
        return lit

    def _update_grass_fire(self, delta) -> None:
        """Advance the wind and any grass fire; set alight whoever stands in
        it; blacken the ground behind it."""
        hours = float(delta) * float(getattr(self.clock, "hours_per_second", 1 / 60.0))
        from . import calendar
        # Snow for rain, blizzards for storms, when it is cold (game/weather.py).
        self.weather.update(hours, cold=calendar.coldness(self.clock))
        # A storm blows a gale in gusts and throws lightning (rarely in a
        # blizzard); with the weather off there is none.
        weather_on = self.weather_enabled()
        storm = self.weather.storm if weather_on else 0.0
        self.wind.update(hours, delta, storm)
        self.lens_water.update(delta, self.weather.rain if weather_on else 0.0,
                               self._lens_motion(delta))
        self._update_lightning(delta, self.weather.lightning() if weather_on else 0.0)
        self._update_storm_howl(delta, storm)
        self._check_tutorial_tips(delta)
        self._update_player_noise(delta)
        # The clouds the water reflects ride the wind (game/sky.py).
        import game.sky as sky
        wx, wz = self.wind.vector()
        dx, dz = getattr(self, "sky_drift", (0.0, 0.0))
        self.sky_drift = (dx + wx * sky.DRIFT_SPEED * delta, dz + wz * sky.DRIFT_SPEED * delta)
        self._aftermath_clock += delta
        if self._aftermath_clock >= 0.25:
            self._aftermath_clock = 0.0
            self.fire_aftermath.update()
        fire = self.grass_fire
        spawner = self.flame_spawner
        if not fire.burning and not fire.scorch_due:
            if spawner.flames:
                spawner.update(fire, None, delta)       # the last of it burnt out
            return
        if not self.grass_fire_enabled():
            fire.extinguish()
            spawner.clear()
            return
        fire.update(delta)
        ppos = self._player_pos()
        spawner.update(fire, (ppos[0], ppos[2]) if ppos is not None else None, delta)
        self._fire_clock += delta
        if self._fire_clock >= 0.25 and fire.burning:
            self._fire_clock = 0.0
            self._catch_in_grass_fire()
        self._scorch_clock += delta
        if self._scorch_clock >= self.SCORCH_EVERY and fire.scorch_due:
            self._scorch_clock = 0.0
            self._scorch(fire.take_scorch(self.SCORCH_BATCH))

    def _update_lightning(self, delta, storm) -> None:
        """Lightning strikes by chance while it storms; a near one in dry
        grass sets it alight; each one's thunder is heard when it arrives
        (game/lightning.py)."""
        lightning = self.lightning
        if storm <= 0.0 and not lightning.strikes:
            lightning.clock += max(0.0, float(delta))
            return
        ppos = self._player_pos()
        origin = (ppos[0], ppos[2]) if ppos is not None else None
        for strike in lightning.update(delta, storm, origin, self.weather.dryness()):
            if strike.ignites:
                self.ignite_grass((strike.x, strike.y, strike.z))
        from .lightning import THUNDER_SOUND
        for _strike, volume in lightning.thunder_due():
            self.play_ui_sound(THUNDER_SOUND, volume)

    #: The camera's speed (world units a second) that counts as fast for the
    #: rain on its glass, and above which a move is a jump (a teleport or
    #: fast travel), not movement.
    LENS_FAST_SPEED = 400.0
    LENS_JUMP_SPEED = 1500.0

    def _lens_motion(self, delta):
        """The camera's movement across the screen for the drops on its
        glass: ``(x, y)``, length 1 at LENS_FAST_SPEED (world x is screen x,
        world z screen y, as the rain's wind lean is)."""
        pos = self._player_pos()
        last = self.__dict__.get("_lens_last_pos")
        self._lens_last_pos = pos
        if pos is None or last is None or delta <= 1e-6:
            return (0.0, 0.0)
        vx, vz = (pos[0] - last[0]) / delta, (pos[2] - last[2]) / delta
        if math.hypot(vx, vz) > self.LENS_JUMP_SPEED:
            return (0.0, 0.0)
        return (vx / self.LENS_FAST_SPEED, vz / self.LENS_FAST_SPEED)

    # ------------------------------------------------------------- noise
    def make_noise(self, pos, radius: float, source: str, player: bool = False) -> None:
        """A noise at *pos* that a standard ear hears *radius* away: Fio's
        monster AI hears it within each monster's own hearing range scaled
        to it (waking a sleeper, sending an awake one to look), and the debug
        circles show it. *player*: the player made it."""
        if pos is None or not radius or radius <= 0:
            return
        from .noise import STANDARD_EAR
        if player:
            self.player_noise.hear(radius)
        else:
            import time as _time
            rings = self.__dict__.setdefault("noise_rings", [])
            rings.append((tuple(float(c) for c in pos[:3]), float(radius), _time.monotonic()))
            del rings[:-24]
        combat = getattr(self.logic, "combat_runtime", None)
        emit = getattr(combat, "_emit_noise_event", None)
        if emit is not None:
            try:
                emit(list(pos[:3]), source, float(radius) / STANDARD_EAR)
            except Exception:
                pass

    #: How long a hearer's "!" stays up (seconds).
    HEARD_MARK_SECONDS = 2.0

    def _heard_noise(self, monster) -> None:
        """Fio's monster AI: *monster* has just heard something (woken to a
        noise, or turned to look where it came from): an "!" over its head,
        as a guard shows on seeing something."""
        self.flash_head_mark(monster, "!", self.HEARD_MARK_SECONDS)

    def _update_player_noise(self, delta) -> None:
        """Footsteps: louder running, muffled sneaking, none standing still,
        softer on grass and earth than on a built floor (game/noise.py). Each
        step is a noise others can hear."""
        from . import noise
        pos = self._player_pos()
        last = self.__dict__.get("_noise_last_pos")
        self._noise_last_pos = pos
        if pos is None or last is None or delta <= 1e-6:
            self.player_noise.update(delta, 0.0)
            return
        speed = math.hypot(pos[0] - last[0], pos[2] - last[2]) / delta
        if speed > 1500.0:                       # a teleport, not a step
            speed = 0.0
        sneaking = bool(getattr(self.game, "sneaking", False))
        sprinting = bool(getattr(self, "sprint_held", False)) and not sneaking
        steps = noise.footstep_noise(speed, sneaking=sneaking, sprinting=sprinting)
        if steps > 0.0:
            steps *= self._underfoot(pos)
        self.player_noise.update(delta, steps)
        if steps <= 0.0:
            self._step_clock = 0.0
            return
        self._step_clock = self.__dict__.get("_step_clock", 0.0) + delta
        every = noise.SPRINT_STEP_SECONDS if sprinting else noise.STEP_SECONDS
        if self._step_clock >= every:
            self._step_clock = 0.0
            self.make_noise(pos, steps, "footstep", player=True)

    def _underfoot(self, pos) -> float:
        """How the ground carries a step: a built floor (a brush standing
        above the terrain) loud, grass and earth soft."""
        from . import noise
        ter = fio.terrain(self.logic)
        try:
            soil = ter.get_height_at_safe(float(pos[0]), float(pos[2])) if ter is not None else None
        except Exception:
            soil = None
        top = fio.ground_height(self.logic, pos[0], pos[2], below=pos[1] + 40.0)
        if top is not None and (soil is None or top > soil + 1.0):
            return noise.HARD_FLOOR
        return noise.SOFT_GROUND

    TIP_CHECK_SECONDS = 0.5

    def _check_tutorial_tips(self, delta) -> None:
        """Tips, once each, for a player who left "Show tutorial" ticked
        (game/tutorial.py): the first time a witness to their crime sets out
        to tell the watch, a box says so and shows the eye that marks them on
        the minimap."""
        clock = self.__dict__.get("_tip_clock", 0.0) + max(0.0, float(delta))
        if clock < self.TIP_CHECK_SECONDS:
            self._tip_clock = clock
            return
        self._tip_clock = 0.0
        import game.tutorial as tutorial
        store = self.store
        if (str(store.get(tutorial.ON_KEY, "")) != "1" or self.needs_char_creation
                or self.open_screen is not None or self.dialogue is not None):
            return
        key = tutorial.SHOWN_KEY.format("witness")
        if str(store.get(key, "")) == "1" or not self.tutorial_enabled():
            return
        try:
            seen = self.witness_markers()
        except Exception:
            return
        if seen:
            store.set(key, "1")
            import game.ui.screens as screens
            screens.open_tutorial_tip(self, "witness")

    def _update_storm_howl(self, delta, storm) -> None:
        """The storm's wind howls while it lasts: the wind ambience loop,
        rising and falling with the gale and its gusts (game/wind.py)."""
        from .wind import HOWL_SOUND, StormHowl
        howl = self.__dict__.get("storm_howl")
        if howl is None:
            howl = self.storm_howl = StormHowl()
        requests = howl.update(delta, storm, self.wind.gust)
        if not requests or not sound_available(HOWL_SOUND):
            return
        queue = getattr(getattr(self.logic, "game_state", None), "queue_sound", None)
        if queue is not None:
            for request in requests:
                queue(request)

    def _catch_in_grass_fire(self) -> None:
        from .burning import PLAYER
        fire, burning = self.grass_fire, self.burning
        box = fire.bounds()
        if box is None:
            return
        x0, z0, x1, z1 = box

        def inside(p):
            return x0 <= p[0] <= x1 and z0 <= p[2] <= z1

        ppos = self._player_pos()
        if ppos is not None and inside(ppos) and not burning.burning(PLAYER):
            if fire.heat_at(ppos[0], ppos[2]) >= self.GRASS_CATCH_HEAT:
                burning.ignite(PLAYER, self.GRASS_BURN_DPS, self.GRASS_BURN_SECONDS,
                               fire.starter(ppos[0], ppos[2]))
        for actor in (*self._things_of_type("npc"), *self._things_of_type("creature")):
            p = actor.properties
            if p.get("dead") or p.get("hidden") or not inside(actor.pos):
                continue
            if burning.burning(actor):
                continue
            if fire.heat_at(actor.pos[0], actor.pos[2]) >= self.GRASS_CATCH_HEAT:
                burning.ignite(actor, self.GRASS_BURN_DPS, self.GRASS_BURN_SECONDS,
                               fire.starter(actor.pos[0], actor.pos[2]))

    def _scorch(self, cells) -> int:
        """Blacken the ground where *cells* (``(x, z, fuel)``) burnt out: a
        charred stamp baked into the terrain's paint, which also clears the
        grass there for good. Returns how many took."""
        ter = fio.terrain(self.logic) if self.logic is not None else None
        if ter is None or not cells:
            return 0
        from .grass_fire import CELL
        done = 0
        for x, z, fuel in cells:
            self.fire_aftermath.before_scorch(x, z, CELL)
            seed = (int(x) * 73856093) ^ (int(z) * 19349663)
            art = self.SCORCH_ART[seed % len(self.SCORCH_ART)]
            try:
                if ter.paint_texture_at(x, z, CELL * 0.9, art, feather=0.55,
                                        opacity=1.0,
                                        angle=(seed % 628) / 100.0):
                    done += 1
            except Exception:
                pass
        return done

    #: Debug overlays (game/ui/debug_overlays.py), each on from settings.ini
    #: ``[developer] <key> = true`` or toggled in the console: never in the
    #: game's own settings.
    DEBUG_OVERLAYS = {"view_cones": "viewcone", "show_sound": "showsound"}

    def debug_overlay(self, key: str) -> bool:
        """Whether a debug overlay (``view_cones``, ``show_sound``) is on: the
        console's toggle this session, else settings.ini's ``[developer]``."""
        over = self.__dict__.get("_debug_" + key)
        if over is not None:
            return bool(over)
        cached = self.__dict__.setdefault("_debug_config", {})
        if key not in cached:
            value = False
            try:
                config = self._editor_config()
                for section in ("developer", "Developer", "DEVELOPER"):
                    if config is not None and config.has_option(section, key):
                        value = config.getboolean(section, key, fallback=False)
                        break
            except Exception:
                value = False
            cached[key] = value
        return cached[key]

    def toggle_debug_overlay(self, key: str) -> bool:
        """Flip a debug overlay for this session; returns whether it is on."""
        on = not self.debug_overlay(key)
        self.__dict__["_debug_" + key] = on
        return on

    def tutorial_enabled(self) -> bool:
        """The experimental tutorial after character creation: only when
        settings.ini has ``[developer] enable_tutorial = true``."""
        import game.tutorial as tutorial
        try:
            return tutorial.enabled(self._editor_config())
        except Exception:
            return False

    def camera_rotation_enabled(self) -> bool:
        """Allow right-stick and bracket-key camera rotation; on by default."""
        return self._game_flag("camera_rotation")

    def motivational_quotes_enabled(self) -> bool:
        """Whether the level-up page opens with a line of encouragement
        (``[GAME] motivational_quotes`` in settings.ini; deliberately not in
        the in-game settings). Defaults to on when unset."""
        try:
            config = self._editor_config()
            if config is None:
                return True
            return config.getboolean("GAME", "motivational_quotes", fallback=True)
        except (AttributeError, TypeError, ValueError):
            return True

    def dialogue_heads_enabled(self) -> bool:
        """Whether to show the character head beside the conversation window
        (GAME → "Show dialogue heads"). Defaults to on when unset."""
        try:
            config = self._editor_config()
            if config is None:
                return True
            return config.getboolean("GAME", "show_dialogue_heads", fallback=True)
        except (AttributeError, TypeError, ValueError):
            return True

    def _on_dice_roll(self, result: Dict, _source: str, context: Dict) -> None:
        """Animate the human's own rolls; other actors only enter the log."""
        context = context or {}
        coop = getattr(self, "coop", None)
        owner = getattr(coop, "players", {}).get(getattr(self, "player_id", None))
        companion = owner is not None and owner.bot
        npc = bool(context.get("npc"))
        loot = _source in LOOT_SOURCES
        # A search lists in the log only what it finds: a find, or a special,
        # that fails is shown in the search's roll box alone (RULES.md §12).
        unlogged = loot and result.get("success") is False
        shown = not (companion or npc or context.get("quiet")) \
            and self._visualise_dice_rolls_enabled()
        if loot and shown:
            # Gathered into one box for the whole search (_show_search), and
            # logged when its dice land.
            self.__dict__.setdefault("_loot_search", []).append(
                (_source, result, context, not unlogged))
            return
        if (result.get("label") or companion or npc) and not unlogged:
            line = describe_roll(result)
            if companion and not npc and not line.startswith(owner.profile["name"] + ":"):
                line = owner.profile["name"] + ": " + line
            good = result.get("success")
            if good is not None and context.get("against_player"):
                good = not good          # their roll succeeding is bad news
            sinks = {id(self): self}
            if companion or npc:
                for member in getattr(coop, "players", {}).values():
                    if member.connected and not member.bot:
                        sinks[id(member.session)] = member.session
            for session in sinks.values():
                session._log_roll(line, result, good)
        if companion:
            self.dice_animation = None
            return
        if not shown:
            return
        current = self.dice_animation
        if current is not None and current.get("elapsed", 0.0) == 0.0:
            if context.get("damage_die") and "companion" not in current:
                # A hit's damage die tumbles beside its d20 (game/ui/dice3d.py).
                current["companion"] = result
                return
            # Rolled in the same instant as the one about to be shown (a hit
            # and its critical): kept with it, not shown over it.
            current.setdefault("followups", []).append(result)
            return
        if current is not None:
            # Attacking again before the last roll has landed: it is told at
            # once, and the new roll takes its place. Nobody waits on dice.
            self._hurry_dice()
        against = None
        if context.get("against_name"):
            against = (str(context["against_name"]), str(context.get("against_side") or "foe"))
        self.dice_animation = self._own_roll_box(result, against)
        return

    def _log_roll(self, line, result, good) -> None:
        """Put an explained roll in the message log and the HUD's roll log."""
        self.game.message(line)
        self.roll_log.append({"text": line, "why": str(result.get("why", "")),
                              "success": good, "t": ROLL_LOG_SECONDS})
        del self.roll_log[:-ROLL_LOG_MAX]

    def log_line(self, text, good=None, prominent=False) -> None:
        """A line in the HUD's roll log (the list on the left), in the colour
        of *good* (None: neutral); *prominent* draws it bold and gold on its
        own plate, apart from the rolls around it."""
        self.roll_log.append({"text": str(text), "why": "", "success": good,
                              "t": ROLL_LOG_SECONDS, "prominent": bool(prominent)})
        del self.roll_log[:-ROLL_LOG_MAX]

    def _show_own_box(self, box) -> None:
        """*box* takes the player's roll box now; a search's log lines are
        told when its dice land."""
        self.dice_animation = box
        lines = box.pop("_log", None)
        if lines:
            def tell():
                for line, result in lines:
                    self._log_roll(line, result, result.get("success"))
            self._after_dice(self._reveal_delay(self.player_actor, every_die=True), tell)

    def _show_search(self) -> None:
        """Put the search just made (its "Roll to find ..." dice, gathered by
        _on_dice_roll) in one roll box over the player: a d20 for every find,
        the misses dimmed once landed, "FOUND 2 OF 15" and what was found.
        If the player's box is busy (the killing blow's dice) it waits its
        turn (QUEUED_ROLL_AFTER)."""
        search = self.__dict__.get("_loot_search")
        if not search:
            return
        self._loot_search = []
        log = [(describe_roll(r), r) for _src, r, _ctx, logged in search if logged]
        finds = [(r, ctx) for src, r, ctx, _logged in search if src == LOOT_FIND_SOURCE]
        if not finds:
            for line, r in log:
                self._log_roll(line, r, r.get("success"))
            return
        amounts = {ctx.get("item_id"): int(ctx.get("low", 1)) + int(r.get("roll_result", 1)) - 1
                   for src, r, ctx, _logged in search if src == "loot.quantity"}
        special = {ctx.get("item_id") for src, r, ctx, _logged in search
                   if src == "loot.rarity" and r.get("success")}
        found, names = [], []
        for r, ctx in finds:
            found.append(bool(r.get("success")))
            if not r.get("success"):
                continue
            name = str(r.get("label", "")).replace("Roll to find ", "", 1)
            item = ctx.get("item_id")
            if item in special:
                name = "special " + name
            if item in amounts:
                name += f" ×{amounts[item]}"
            names.append(name)
        n, k = len(found), sum(found)
        result = {
            "label": "Roll to find loot",
            "dice_notation": f"{n}d20",
            "components": [{"notation": "1d20", "roll_details": [int(r["roll_result"])],
                            "roll_result": int(r["roll_result"])} for r, _ctx in finds],
            "roll_details": [int(r["roll_result"]) for r, _ctx in finds],
            "roll_result": k,
            "success": k > 0,
            "finds": found,
            "verdict": f"FOUND {k} OF {n}" if k else "NOTHING FOUND",
            "found_items": names,
        }
        box = self._own_roll_box(result)
        box["_log"] = log
        current = self.dice_animation
        if current is None or current.get("actor") is None:
            self._show_own_box(box)
            return
        older = self.__dict__.get("_queued_roll")
        for line, r in (older or {}).get("_log", ()):
            self._log_roll(line, r, r.get("success"))     # replaced unseen: told now
        self._queued_roll = box

    def _own_roll_box(self, result, against=None) -> Dict:
        """The player's own roll box for *result*: shown over the player
        (draw_roll_boxes); *against* is ``(name, side)`` of whom it is
        rolled against, named in their side's colour."""
        return {
            "result": result,
            "elapsed": 0.0,
            "duration": DICE_DISPLAY_DURATION,
            "actor": self.player_actor, "side": "you", "kind": "party",
            "against": against,
            # Whose roll it is in co-op: "you" only on that player's own machine.
            "player_id": getattr(self, "player_id", None),
            # The dice's tumble and finishes come from this, so every co-op
            # client sees the same throw (never from a memory address).
            "seed": self.rng.randint(1, 1 << 15),
        }

    # ------------------------------------------------------------ roll boxes
    def side_of(self, thing) -> str:
        """Whose side *thing* is on, for a roll box's colours: "you", an
        "ally" (a follower, or anyone not set against you) or a "foe"."""
        if thing is None or thing is self.player_actor:
            return "you"
        props = getattr(thing, "properties", None) or {}
        if props.get("is_player"):
            return "you"
        if props.get("follow_player") or props.get("companion"):
            return "ally"
        hostile = str(props.get("aggression", "")).lower() == "hostile"
        faction = str(props.get("faction") or props.get("team") or "").lower()
        if hostile or faction in ("bandits", "cultists", "monsters") \
                or props.get("_aggro_target") == id(self.player_actor):
            return "foe"
        return "ally"

    def rolls_dice(self, actor) -> bool:
        """Whether *actor* rolls dice where they can be seen: only in the NEAR
        simulation tier, and never while Big World has them parked."""
        props = getattr(actor, "properties", None) or {}
        if "_bw_parked_hidden" in props or "_bw_parked_disabled" in props:
            return False
        return self._tier_of(actor) <= TIER_NEAR

    def show_roll_box(self, actor, result, *, kind: str = "party", side=None,
                      against=None) -> Optional[Dict]:
        """Show *result* (a d20 check) in a small box over *actor*: the one
        rolling. *kind* "party" is a roll involving the player or a companion,
        "npc" a fight between NPCs alone (drawn on another background).
        *against* is ``(name, side)`` of whom it is rolled against. Only near
        enough to be on screen; one box per actor, the newest."""
        if actor is None or not result or getattr(actor, "pos", None) is None:
            return None
        if not self.rolls_dice(actor):
            return None
        ppos = self._player_pos()
        if ppos is not None and self._dist2d(actor.pos, ppos) > BARK_RADIUS:
            return None
        box = {"result": result, "elapsed": 0.0, "duration": DICE_DISPLAY_DURATION,
               "actor": actor, "kind": kind, "side": side or self.side_of(actor),
               "against": against, "seed": self.rng.randint(1, 1 << 15),
               "player_id": getattr(self, "player_id", None)}
        self.__dict__.setdefault("roll_boxes", {})[id(actor)] = box
        if result.get("fate"):
            self._tell_fate(actor, result)
        return box

    def _notice_wait(self) -> float:
        """Seconds until the last of the notice rolls on screen lands (what
        they saw is told then), 0 with none."""
        boxes = (self.__dict__.get("roll_boxes") or {}).values()
        return max([self._reveal_delay(b["actor"]) for b in boxes
                    if (b.get("result") or {}).get("notice")], default=0.0)

    def _witness_sees(self, observer, pos) -> bool:
        """The director's sight test: a clear line from *observer* to *pos*;
        and, for a crime of the sneaking player's, noticing them."""
        if not self._law_visible(observer, pos):
            return False
        event = getattr(self.director, "dispatching", None)
        if event is not None and event.is_crime and event.actor == self.player_key:
            return self.notices_sneaking_player(observer)
        return True

    def _tell_fate(self, actor, roll) -> None:
        """Luck turned *actor*'s saving throw (game/rpg/luck.py): once its
        dice have landed, LUCK! or UNLUCKY! floats over it and the player is
        told what happened -- in a toast and the log, never left guessing."""
        from .rpg import luck as luck_rules
        word = (luck_rules.LUCK_TEXT if roll.get("fate") == "lucky"
                else luck_rules.UNLUCKY_TEXT)
        if self.__dict__.get("encounters") is not None:
            self.encounters.fate(word)
        after = self._reveal_delay(actor, every_die=True)
        self.float_text(actor, word, CRIT_FLOAT_SECONDS, after=after)
        props = getattr(actor, "properties", None) or {}
        mine = actor is self.player_actor
        who = "" if mine else str(props.get("display_name") or props.get("name") or "")
        text = f"{word} " + (f"{who}: " if who else "") + str(roll.get("fate_line") or "")
        if roll.get("fate") == "lucky":
            text += "" if not mine else " The blow misses you entirely."
        elif mine:
            text += " The whole blow lands."

        def tell():
            self.notify(text, 4.0)
            self.game.message(text)
        self._after_dice(after, tell)

    def _tell_damage(self, res) -> None:
        """Put the damage actually dealt under the player's roll box -- the
        die's real face and the final number, the same one that floats over
        the target ("Iron Longsword d12+10: rolled 9 → 23 damage"). Never an
        earlier or estimated figure: a roll box shows only what happened."""
        anim = self.dice_animation
        companion = anim.get("companion") if anim else None
        if not companion or res.get("damage_face") is None:
            return
        face = int(companion.get("roll_result", res["damage_face"]))
        flat = round(float(res.get("damage_flat", 0.0)), 1)
        bonus = f"{flat:+g}" if flat else ""          # exact, not rounded off
        line = f"{res.get('damage_name', 'Weapon')} d{res.get('damage_die')}{bonus}: rolled {face}"
        if res.get("hit"):
            line += f" → {int(res.get('damage', 0))} damage"
        companion["detail"] = line

    # ------------------------------------------------------------------ dice
    @property
    def dice_rng(self):
        """Where every die this session rolls gets its randomness
        (game/dice_rng.py): the OS's cryptographic source, unless a developer
        has set a dice seed in settings.ini (GAME -> dice_seed)."""
        rng = self.__dict__.get("_dice_rng")
        if rng is None:
            import game.dice_rng as dice_rng
            seed = ""
            try:
                config = self._editor_config()
                if config is not None:
                    seed = config.get("GAME", dice_rng.SEED_KEY, fallback="")
            except Exception:
                seed = ""
            rng = self.__dict__["_dice_rng"] = dice_rng.source(seed)
        return rng

    def _true_dice(self) -> None:
        """Point the game's dice at :attr:`dice_rng` (after it is made)."""
        try:
            self.game.dice.rng = self.dice_rng
        except Exception:
            pass

    def note_combat(self, foe, by_player: bool) -> None:
        """A blow between the player and *foe* (by_player: the player struck
        or swung at it; else it struck the player): the target panel shows it,
        and the player is in combat a while -- no talking (a conversation
        under way breaks off)."""
        if foe is None or foe is self.player_actor:
            return
        self._combat_until = time.monotonic() + COMBAT_GRACE
        self._break_off_talk()
        recorder = self.__dict__.get("encounters")
        if recorder is not None:
            recorder.engage(foe)
        panel = self.__dict__.get("target_panel")
        if panel is None:
            return
        try:
            panel.note(foe, by_player)
        except Exception:
            pass

    # -- no talking in a fight ---------------------------------------------------------
    def player_in_combat(self) -> bool:
        """Whether the player is fighting: a blow struck or taken in the last
        :data:`COMBAT_GRACE` seconds, or a foe within :data:`COMBAT_SIGHT`
        with its eyes on them."""
        if time.monotonic() < self.__dict__.get("_combat_until", 0.0):
            return True
        me = id(self.player_actor)
        ppos = self._player_pos()
        if ppos is None:
            return False
        for t in fio.monster_things(self.logic):
            p = getattr(t, "properties", None) or {}
            if (p.get("_aggro_target") == me and not p.get("dead") and not p.get("hidden")
                    and not p.get("triggered", False)
                    and self._dist2d(t.pos, ppos) <= COMBAT_SIGHT):
                return True
        return False

    def behind(self, target, pos=None) -> bool:
        """Whether *pos* (the player, by default) is in *target*'s blind spot:
        behind it, outside its view cone (engine.monster_facing)."""
        from engine import monster_facing
        pos = pos if pos is not None else self._player_pos()
        if pos is None or getattr(target, "pos", None) is None:
            return False
        return monster_facing.in_blind_spot(
            monster_facing.heading(target), monster_facing.view_cone(target),
            float(pos[0]) - float(target.pos[0]), float(pos[2]) - float(target.pos[2]))

    def player_behind(self, attacker) -> bool:
        """Whether *attacker* stands in the player's own blind spot: the
        player's head faces the way the engine player is turned."""
        from engine import monster_facing
        from .entities import VIEW_CONE_DEGREES
        player = fio.player(self.logic)
        if player is None or getattr(attacker, "pos", None) is None:
            return False
        return monster_facing.in_blind_spot(
            float(getattr(player, "angle", 0.0) or 0.0), VIEW_CONE_DEGREES,
            float(attacker.pos[0]) - float(player.pos[0]),
            float(attacker.pos[2]) - float(player.pos[2]))

    def has_noticed_you(self, actor) -> bool:
        """Whether *actor* has noticed the player, so a sneak attack on it
        is no sneak attack (combat.has_noticed): it is fleeing, fighting
        you, or a hostile that is awake and hunting you."""
        props = getattr(actor, "properties", None) or {}
        you = (id(self.player_actor), id(fio.player(self.logic)))
        return rpg_combat.has_noticed(props, you)

    @staticmethod
    def actor_in_combat(actor) -> bool:
        """Whether *actor* is in a fight: swinging at someone (a live mark the
        combat AI keeps; a parked actor's is only a memory), or fighting or
        fleeing by its schedule."""
        p = getattr(actor, "properties", None) or {}
        if p.get("dead"):
            return False
        if p.get("sched_state") in (sched.COMBAT, sched.FLEE):
            return True
        return bool(p.get("_aggro_target")) and not p.get("triggered", False)

    def talk_block(self, npc) -> str:
        """Why the player cannot talk to *npc* now ('' if they can): not in
        the middle of a fight, nor with anyone who is in one."""
        if self.player_in_combat():
            return "You can't talk in the middle of a fight."
        if npc is not None and self.actor_in_combat(npc):
            name = npc.properties.get("display_name") or npc.properties.get("name", "They")
            return f"{name} is fighting: no time to talk."
        return ""

    def _check_talk_partner(self) -> None:
        """Every tick: a conversation partner drawn into a fight stops talking."""
        if self.dialogue is not None and self.dialogue_npc is not None \
                and self.actor_in_combat(self.dialogue_npc):
            self._break_off_talk()

    def _break_off_talk(self) -> None:
        """A fight ends a conversation under way (never a notice board, nor an
        arrest order the guard is giving)."""
        npc = self.dialogue_npc
        if self.dialogue is None or npc is None or npc is self._arrest_guard:
            return
        if str(npc.properties.get("type", "")).replace("_", "").lower() == "noticeboard":
            return
        self.end_dialogue()
        self.notify("The fight breaks off the conversation.")

    def has_roll_box(self, thing) -> bool:
        """Whether *thing* has a roll box over its head right now (its speech
        bubbles give way to it)."""
        if thing is None:
            return False
        if id(thing) in (self.__dict__.get("roll_boxes") or {}):
            return True
        own = self.dice_animation
        return own is not None and own.get("actor") is thing

    def live_roll_boxes(self):
        """Every roll box on screen: the player's own roll and everyone
        else's, ``[box]``."""
        out = [b for b in (self.__dict__.get("roll_boxes") or {}).values()
               if getattr(b.get("actor"), "pos", None) is not None]
        own = self.dice_animation
        if own is not None and own.get("actor") is not None:
            out.append(own)
        return out

    def reset_progress(self) -> None:
        """Erase all saved progress and return the session to a clean slate.

        Wipes the persistent KV store (character, quests, inventory, world
        flags), rebuilds a fresh game state, and re-arms character creation so
        the next moment of play starts a brand-new game."""
        try:
            self.store.clear()
        except Exception:
            pass
        self.rng = random.Random()
        self._clear_arrest()
        self._arrest_region = ""
        self.law = Writs(self.store)
        self.game = GameState(self.store, rng=self.rng)
        self._true_dice()
        self.director.invalidate()
        self.game.add_roll_listener(self._on_dice_roll)
        self.game.add_xp_listener(self._on_xp)
        self.game.add_drink_listener(self._on_drink)
        self.needs_char_creation = True
        self.key_hints = None
        self.open_screen = "charcreate"
        self.dialogue = None
        self.dialogue_npc = None
        self.merchant_npc = None
        #: Whoever is teaching the player on the "training" / "tutor" screen.
        self.trainer_npc = None
        self.show_loadout = False
        #: The inventory strip along the bottom of the screen
        #: (game/ui/inventory_strip.py): always up in free play. Kept for
        #: saves and tools that still ask.
        self.show_strip = True
        #: Its selected slot (a click or a number key picks it).
        self.strip_selected = 0
        self._remove_wisp()
        self._banish_reapers()
        self.notifications = []
        self.floaters = []
        self.dice_animation = None
        self._queued_roll = None
        self._loot_search = []
        self.roll_log = []
        self.gore.clear()
        self._deaths_seen = set()
        # A new game means a world with no history and nobody who remembers
        # anything: the store wipe above already erased every actor's knowledge,
        # so only the in-memory event log, intent cache and the simulation's
        # subsystems (pacing, factions) remain.
        self.director.reset()
        self._sim_hours = 0.0
        if self.logic is not None:
            try:
                fio.set_world_paused(self.logic, "miniwind.screen", True)
            except Exception:
                pass

    # -- difficulty scaling -------------------------------------------------
    @property
    def incoming_mult(self) -> float:
        return {"easy": 0.6, "normal": 1.0, "hard": 1.5}.get(self.difficulty, 1.0)

    # ================================================================= setup
    def install(self) -> None:
        corpse_sprites.ACTIVE = True       # actors built in Play get their corpse image
        """Attach the RPG to the logic thread (damage filter, faction model)."""
        global _current_session
        _current_session = self
        logic = self.logic
        logic._player_damage_filter = self._mitigate_incoming
        logic.player_blast_guard = self.blast_guard
        # Both mouse fire buttons are the engine's shooting: it queues the
        # press and hands it here, and the bow's arrows and the spell bolts
        # fly through its projectile pipeline.
        logic.player_fire_handler = self.fire_player_weapon
        # MiniWind has no jumping (Space still swims, in water).
        fio.set_jump_enabled(logic, False)
        # Arrows are drawn as arrows, by the game, not as Fio's projectile orb.
        fio.set_projectile_split(logic, self._split_projectiles)
        # An arrow that strikes a barrel sticks in it (game/stuck_arrows.py).
        self.stuck_arrows.install()
        # Wound decals use MiniWind's gore art.
        try:
            logic.blood_stain_sprites = tuple(gib.stain_paths(magical=False))
        except Exception as exc:
            print(f"[MiniWind] blood stain art unavailable: {exc}")
        # Teach the engine's MonsterAI MiniWind's faction relationships and
        # who hunts the player (game/faction_ai.py), so wild animals stay
        # neutral to villagers while bandits are hostile to both, instead of
        # "every different team is an enemy, everyone hunts the player".
        import game.faction_ai as faction_ai
        faction_ai.install(logic)
        # Archers draw their bows over time, as the player does, rather than
        # the engine's instant hit-scan (game/npc_archery.py).
        from engine.monster_ai import MonsterAI
        MonsterAI.install_shot_hook(self.archery.shot_hook)
        # NPC shields save against physical blows; wards soak what remains.
        MonsterAI.install_damage_filter(self.npc_magic.damage_filter, damage_kinds=True)
        MonsterAI.set_hear_hook(self._heard_noise)
        fio.set_projectile_deflector(logic, self._deflect_missile)
        # Chasers route round walls rather than pressing into them
        # (game/navigation.py); schedule walking uses the same routes.
        MonsterAI.install_steer_hook(self.tactics.steer_many)
        self.memory.load(self._map_key)
        self.spawn_creature_points()   # materialise CreatureSpawn points once
        self.memory.apply()            # the dead stay dead; lairs refill after a day
        self.fire_aftermath.restore()  # scorch and bare fields from fires before
        self.crab_frenzy.purge(self)   # a feast saved mid-way is simply over
        try:
            self.weather.restore(json.loads(self.store.get("weather", "") or "{}"))
        except (TypeError, ValueError):
            pass
        self._party_due = True         # raised followers arrive with the player (update)
        self._assign_npc_handedness()  # random handedness (left rare) where unset
        self._arm_fighters()           # a bow for the swordsman, a blade for the archer
        self.dragon_fire.install(fio.things(self.logic))
        self.windmills.install()
        self.windmills.produce_until(float(self.clock.day) * 24.0 + self.clock.hour)
        self.flour_supply.install()
        self._show_prison_signs()      # the gaol is marked in the world
        self._refresh_roads(force=True)  # the road graph, built before anyone walks
        self._update_season()          # the wheat at its stage before grass is grown
        self._install_districts()      # the overworld's districts and their borders
        self._assign_npc_stats()       # STRENGTH / ENDURANCE / CHARISMA for everyone
        self._wire_quest_givers()      # make quest givers offer their quests
        self._name_index()             # built now, not on the first quest's frame
        try:
            from .living.world import LivingWorld
            self.living = LivingWorld(self)
            if not self.living.build():
                self.living = None
            else:
                self.flour_supply.connect_roads(self.living)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            print(f"[MiniWind] living world unavailable: {exc}")
            self.living = None
        self._sync_engine_health(full=True)

    def uninstall(self) -> None:
        corpse_sprites.ACTIVE = False
        global _current_session
        _current_session = None
        self._restore_district_borders()    # the map's paint as its file has it
        self.end_slow_time()        # the next map runs at the world's own speed
        fio.clear_actor_time_rate(self.logic)   # and nobody's clock is left altered
        self.nav.invalidate()
        self.windmills.clear()
        if self.living is not None:
            try:
                self.living.persist()
                self.living.shutdown()
            except Exception:
                pass
        self._remove_wisp()
        self._remove_prison_signs()
        self._remove_all_torch_lights()
        self.magic_fx.clear()
        self._bolt_positions = {}
        self._update_bolt_lights()          # no bolt is live: every light goes out
        self._clear_lingering_lights()
        if getattr(self, "burning", None) is not None:
            self.burning.clear()
        if getattr(self, "grass_fire", None) is not None:
            self.fire_aftermath.persist()
            self.grass_fire.clear()
            self.flame_spawner.clear()
        if getattr(self.logic, "_player_damage_filter", None) is self._mitigate_incoming:
            self.logic._player_damage_filter = None
        if getattr(self.logic, "player_blast_guard", None) == self.blast_guard:
            self.logic.player_blast_guard = None
        if getattr(self.logic, "player_fire_handler", None) == self.fire_player_weapon:
            self.logic.player_fire_handler = None
        fio.set_jump_enabled(self.logic, True)
        fio.set_projectile_split(self.logic, None)
        self.stuck_arrows.uninstall()
        fio.clear_projectile_deflector(self.logic, self._deflect_missile)
        try:
            from engine.monster_ai import MonsterAI
            MonsterAI.clear_steer_hook(self.tactics.steer_many)
            self.tactics.clear()
        except Exception:
            pass
        self.arrows_in_flight = ()
        import game.faction_ai as faction_ai
        faction_ai.uninstall(self.logic)
        from engine.monster_ai import MonsterAI
        MonsterAI.clear_shot_hook(self.archery.shot_hook)
        MonsterAI.clear_damage_filter(self.npc_magic.damage_filter)
        MonsterAI.clear_hear_hook(self._heard_noise)
        self.archery.clear()

    def _deflect_missile(self, projectiles, row, target):
        coop = getattr(self, "coop", None)
        if coop is not None and not coop.authority:
            return False
        from .missile_deflection import deflect
        return deflect(self, projectiles, row, target)

    def _mitigate_incoming(self, raw_damage, damage_kind="physical") -> float:
        c = self.game.character
        if getattr(fio.player_runtime(self.logic), "god_mode", False):
            return 0.0
        if self._environmental_harm():
            # A map's hurt trigger (a fall off the edge of the world, lava) is
            # not a blow: no difficulty scaling, armour, block, deflection or
            # lucky escape. It deals what the map author set.
            final = max(0.0, float(raw_damage))
            c.damage(final)
            self._player_hurt(c, final, None)
            return final
        raw_damage = float(raw_damage) * self.incoming_mult
        attacker = self._attacker()
        if attacker is not None and damage_kind == "physical":
            # Every living thing has a Strength: a bear hits harder than a hen.
            raw_damage *= rpg_combat.strength_factor(
                rpg_cha.core(attacker.properties, attr.STRENGTH))
        import game.rpg.armour_class as rpg_ac
        # An explosion is not a blow a block saves against: a shield raised
        # towards it softens it (blast_guard), nothing more.
        res = rpg_combat.resolve_incoming(c, raw_damage,
                                          damage_kind=damage_kind,
                                          blocking=self._blocking and not self._harm_is("explosion"),
                                          rng=self.dice_rng,
                                          dice=self.game.dice,
                                          attacker=self._attacker_name(),
                                          attack_bonus=rpg_ac.npc_attack_bonus(
                                              attacker.properties) if attacker is not None
                                          else None,
                                          attacker_props=attacker.properties
                                          if attacker is not None else None)
        final = res["final"]
        if attacker is not None:
            self.note_combat(attacker, False)
        if attacker is not None and "ac" in res:
            # The attacker's to-hit roll against the player's Armour Class:
            # HIT / MISS (or Crit! on a natural 20) and its dice over the
            # attacker; a critical against the player shakes the screen.
            if res.get("defence_roll"):
                self.show_roll_box(attacker, res["defence_roll"],
                                   against=("YOU", "you"))
            self.attack_outcome(attacker, not res.get("deflected"), crit=bool(res.get("crit")))
            if res.get("crit"):
                self.shake(*CRIT_SHAKE)
                if self.__dict__.get("encounters") is not None:
                    self.encounters.crit(False)
        if res.get("fate") and res.get("block_roll"):
            self._tell_fate(self.player_actor, res["block_roll"])    # LUCK! / UNLUCKY!
        # armour training whenever armour is tested -- a deflected blow too
        worn = res["armor_class"]
        if worn == "heavy":
            c.use_skill("heavy_armor", 1.0)
        elif worn == "light":
            c.use_skill("light_armor", 1.0)
        elif worn == "medium":
            c.use_skill("heavy_armor", 0.5)
            c.use_skill("light_armor", 0.5)
        if attacker is not None:
            from .noise import FIGHT_NOISE
            self.make_noise(list(attacker.pos), FIGHT_NOISE, "fight")
        if res.get("deflected"):
            self.add_floater("Deflected", kind="miss")
            return 0.0
        if attacker is not None and self.player_behind(attacker):
            # Struck from the player's blind spot: a roll for double damage,
            # in the attacker's roll box.
            from .rpg.combat import BEHIND_DAMAGE, roll_from_behind
            hit, roll = roll_from_behind(self.game.dice, self.dice_rng, "you", quiet=True,
                                         detail=True)
            if roll is not None:
                self.show_roll_box(attacker, roll, against=("YOU", "you"))
            if hit:
                final *= BEHIND_DAMAGE
        final = self._lucky_escape(c, final)
        c.damage(final)
        self._player_hurt(c, final, attacker)
        return final

    def _harm_is(self, cause) -> bool:
        """Whether the damage being taken has *cause*, as the engine recorded
        it (``last_damage`` = source, cause, kind)."""
        last = getattr(fio.player_runtime(self.logic), "last_damage", None)
        return isinstance(last, tuple) and len(last) > 1 and last[1] == cause

    def blast_guard(self, centre):
        """``(damage, push)`` scales for an explosion going off at *centre*
        (the engine asks, engine/explosions.py): a shield raised towards it
        takes :data:`BLAST_BLOCK_DAMAGE` of the damage and
        :data:`BLAST_BLOCK_PUSH` of the push; otherwise the whole blast."""
        if self._shield_faces(centre):
            return BLAST_BLOCK_DAMAGE, BLAST_BLOCK_PUSH
        return 1.0, 1.0

    def _shield_faces(self, point) -> bool:
        """Whether the player is blocking with a shield turned towards
        *point*: the same shield, stamina and front arc a ricochet needs
        (game/missile_deflection.py)."""
        c = self.game.character
        if (c.is_dead or not self._blocking or c.stamina <= 0
                or eq.shield(c) is None or eq.is_two_handed(eq.weapon(c))):
            return False
        player = fio.player(self.logic)
        if player is None:
            return False
        import math
        facing = float(player.angle)
        nx, nz = math.sin(facing), math.cos(facing)
        dx, dz = float(point[0]) - float(player.pos[0]), float(point[2]) - float(player.pos[2])
        flat = math.hypot(dx, dz)
        return flat > 1e-3 and (dx * nx + dz * nz) > 0.25 * flat

    def _environmental_harm(self) -> bool:
        """Whether the damage being taken is from a hurt trigger in the map,
        as the engine recorded it (``last_damage`` = source, cause, kind)."""
        last = getattr(fio.player_runtime(self.logic), "last_damage", None)
        return isinstance(last, tuple) and len(last) > 1 and last[1] in ("trigger", "fall")

    def _death_by_falling(self) -> bool:
        """Whether the harm being taken is a fall: the fall checks' own
        (cause "fall"), or a hurt trigger that caught the player in the air,
        dropping (the trigger under the edge of the world). A fall kills; it
        never blows the body apart."""
        last = getattr(fio.player_runtime(self.logic), "last_damage", None)
        cause = last[1] if isinstance(last, tuple) and len(last) > 1 else None
        if cause == "fall":
            return True
        if cause != "trigger":
            return False
        p = fio.player(self.logic)
        try:
            return (p is not None and not p.on_ground and not p.in_water
                    and float(p.velocity[1]) < 0.0)
        except (AttributeError, TypeError, IndexError):
            return False

    def _player_hurt(self, c, final, attacker) -> None:
        """What *final* damage, already taken by *c*, does on screen and to
        the game: blood, the red flash, the death screen's cause."""
        if final > 0:
            if not (c.is_dead and not self._death_by_falling()
                    and self._gib_player(c, final, attacker)):
                self._gore_player_hurt(final, attacker)
            # A lethal hit can stop engine ticks before the next UI update.
            # Release the lock UI here too, so it cannot cover the death flow.
            if self.open_screen == "lockpicking":
                self.close_lockpicking()
            self._player_flash = HIT_FLASH_TIME   # brief red flash on the head
            # Who or what did it, as the engine recorded (for the death screen).
            c._last_harm = getattr(fio.player_runtime(self.logic), "last_damage", None)
            if c.is_dead:
                # The same: the engine stops ticking the game once it sees the
                # death, so the per-tick encounter watch never hears of it.
                self._watch_encounter()
        self.add_floater(f"-{int(round(final))}", kind="hurt")

    # -- falling ------------------------------------------------------------
    def _watch_fall(self, delta) -> None:
        """Kill a player who has fallen more than :data:`FATAL_FALL`, and
        claim the engine's fall out of the world (``Player.void_handler``) so
        it is a death, not a trip back to the start. Standing, swimming,
        noclip and teleports (fast travel, portals) start a fall afresh."""
        player = fio.player(self.logic)
        if player is None:
            return
        if getattr(player, "void_handler", None) != self._fell_out_of_world:
            try:
                player.void_handler = self._fell_out_of_world
            except AttributeError:           # a player that takes no handler
                pass
        if self.game.character.is_dead:
            self._fall_top = None
            return
        pos = (float(player.pos[0]), float(player.pos[1]), float(player.pos[2]))
        last = self.__dict__.get("_fall_last")
        self._fall_last = pos
        step = max(FALL_TELEPORT_STEP, 1600.0 * float(delta or 0.0))
        teleported = last is not None and (
            abs(pos[0] - last[0]) > step or abs(pos[2] - last[2]) > step
            or abs(pos[1] - last[1]) > step)
        top = self.__dict__.get("_fall_top")
        if (teleported or top is None or pos[1] > top
                or getattr(player, "on_ground", True)
                or getattr(player, "in_water", False)
                or not getattr(player, "physics_enabled", True)):
            self._fall_top = pos[1]
            return
        if top - pos[1] > FATAL_FALL:
            self._kill_by_fall(player)

    def _fell_out_of_world(self, player) -> bool:
        """The engine's player has dropped below the level (leave_void): a
        death, held where it fell, never a trip back to the start."""
        if not self.game.character.is_dead:
            self._kill_by_fall(player)
        return self.game.character.is_dead

    def _kill_by_fall(self, player) -> None:
        """Kill the player by falling, through the engine's own damage path
        (death screen, sounds, events), with the death screen's words. A
        fatal fall is a rule of the world: god and buddha mode do not save
        anyone from it (``ignore_god_mode``)."""
        c = self.game.character
        message = EDGE_DEATH if self._beyond_terrain(player) else FALL_DEATH
        self._fall_top = None
        source = {"death_message": message, "ignore_god_mode": True}
        amount = float(c.health) + float(c.max_health) + 1.0
        runtime = getattr(self.logic, "trigger_runtime", None)
        if runtime is not None:
            runtime._apply_player_damage(amount, source=source, cause="fall")
            return
        # No engine damage path (a bare logic): the character directly.
        fio.player_runtime(self.logic).last_damage = (source, "fall", "physical")
        c.damage(amount)
        self._player_hurt(c, amount, None)
        self._sync_engine_health()

    def _beyond_terrain(self, player) -> bool:
        """Whether *player* is past the edge of the map's terrain."""
        ter = fio.terrain(self.logic)
        if ter is None or not getattr(ter, "enabled", False):
            return False
        try:
            (x0, x1), (z0, z1) = ter.get_terrain_bounds()
        except Exception:
            return False
        x, z = float(player.pos[0]), float(player.pos[2])
        return not (x0 <= x <= x1 and z0 <= z <= z1)

    def _gib_player(self, c, final, attacker) -> bool:
        """Blow the player apart on an overkill, by the one rule every NPC
        and creature dies by (game.rpg.gore.should_gib: a killing blow of at
        least GIB_DAMAGE_FRACTION x max health): their picture in pieces,
        blood, and no body left standing. True when it did."""
        import game.rpg.gore as _gore
        if not _gore.should_gib({"max_health": c.max_health}, final, c.health):
            return False
        self._player_gibbed = True
        ppos = self._player_pos()
        self.play_sound_at(GIB_SOUND, ppos)        # the body explodes
        if ppos is not None and self.gore_enabled():
            feet = [ppos[0], ppos[1] - 56.0, ppos[2]]
            src = getattr(attacker, "pos", None)
            away = (ppos[0] - src[0], ppos[2] - src[2]) if src is not None else None
            self.gore.gib(feet, final, away,
                          sprite=getattr(self.logic, "player_head_sprite", None),
                          body=PLAYER_GIB_BODY)
            self.crab_frenzy.gibbed(self, feet, 1.0)
        self.shake(*GIB_SHAKE)
        self.gore.flash_red(0.55)
        return True

    def _fade_corpse_crosses(self) -> None:
        """Each new corpse's cross fades out a few seconds after the death
        (game/corpse_sprites.py). Walks the dead rows only."""
        fader = self.__dict__.get("_corpse_fader")
        if fader is None:
            fader = self._corpse_fader = corpse_sprites.CorpseFader()
        wi = self._world_index()
        if wi is None:
            corpses = [t for kind in ("npc", "creature", "monster")
                       for t in self._things_of_type(kind) if t.properties.get("dead")]
        else:
            actors = wi.actors
            corpses = [actors[i] for i in np.flatnonzero(wi.dead[:wi.n]).tolist()]
        if corpses or fader._dying:
            fader.update(corpses, touch=_journal)

    def overhead_player_corpse(self):
        """The player's corpse for the overhead view, or None while alive (or
        blown apart): ``(grey head path, cross path, cross opacity)`` -- the
        head gone grey with the cross over it, fading after a few seconds."""
        c = self.game.character
        if not c.is_dead or self.player_body_gone():
            self.__dict__.pop("_player_died_at", None)
            return None
        import time as _time
        now = _time.monotonic()
        died = self.__dict__.setdefault("_player_died_at", now)
        look = getattr(self.logic, "player_head_sprite", None) or ""
        grey = corpse_sprites.corpse_sprite(look, corpse_sprites.FADE_STEPS) if look else None
        if grey is None:
            return None
        return grey, corpse_sprites.CROSS, corpse_sprites.cross_alpha(now - died)

    def player_body_gone(self) -> bool:
        """Whether the player was blown apart: the overhead view draws no
        body (nor what it held) while they stay dead."""
        return bool(self.__dict__.get("_player_gibbed")) and self.game.character.is_dead

    def _lucky_escape(self, c, final):
        """A blow that would kill may, once a day, leave the fortunate on a
        sliver of health instead (rpg_fortune.lucky_escape_chance) -- a
        labelled roll, so the player sees that Luck and Charisma did it."""
        if final < c.health or c.health <= 1:
            return final
        chance = rpg_fortune.lucky_escape_chance(c)
        day = str(self.clock.day)
        if chance <= 0 or self.store.get("fortune.escape_day", "") == day:
            return final
        from .diceroll import roll_check
        roll = roll_check(self.game.dice, chance, "Lucky escape from a killing blow",
                          source="fortune.escape", why=rpg_fortune.why(c),
                          context={"quiet": True})
        if not roll["success"]:
            return final
        self.store.set("fortune.escape_day", day)
        self.notify("Fortune smiles: the killing blow glances off. "
                    "(Luck and Charisma; once a day)", 5.0)
        return max(0.0, c.health - 1.0)

    # ----------------------------------------------------------------- gore
    #: Creatures with no blood to spill: bone and spirit.
    BLOODLESS_ROLES = ("skeleton", "skeleton_archer", "wraith")

    def _feet(self, thing):
        p = thing.properties
        half = float(p.get("sprite_height", 112) or 112) * 0.5
        return [float(thing.pos[0]), float(thing.pos[1]) - half, float(thing.pos[2])]

    @staticmethod
    def _body_picture(target):
        """The picture *target* was drawn with alive (its head, its own
        sprite or its role's art), for the pieces it is blown into."""
        try:
            from .entities import _actor_2d_sprite_path
            return _actor_2d_sprite_path(target) or None
        except Exception:
            return None

    def _gore_hit(self, target, damage, *, crit=False, killed=False, magical=False,
                  source=None, by_player=True, crit_kill=False) -> None:
        """Blood for a blow that landed on *target*, and -- for the player's
        killing blows and criticals -- a jolt of the screen and a red flash.
        Flung away from *source* (the player, unless said)."""
        if target is None or float(damage or 0) <= 0:
            return
        p = target.properties
        if source is None:
            source = self._player_pos() if by_player else None
        away = None
        if source is not None:
            away = (target.pos[0] - source[0], target.pos[2] - source[2])
        gibbed = bool(p.get("gibbed"))
        if gibbed and not magical and not p.get("_gib_heard"):
            # The body explodes: heard once, from where it stood (a magical
            # overkill disintegrates instead -- no explosion).
            p["_gib_heard"] = True
            self.play_sound_at(GIB_SOUND, target.pos)
        role = str(p.get("npc_role") or p.get("creature_role") or "").lower()
        if self.gore_enabled() and role not in self.BLOODLESS_ROLES:
            import game.rpg.gore as _gore
            feet = self._feet(target)
            top = _gore.max_health(p) if not killed else max(
                float(p.get("_max_health", 0) or 0), _gore.max_health(p), float(damage))
            from .rpg.bestiary import body_mass
            mass = body_mass(p)                 # how big a body, not how tough
            if gibbed and not magical:
                # Blown apart: the body's own picture in pieces, and blood.
                self.gore.gib(feet, damage, away, sprite=self._body_picture(target),
                              body=float(p.get("sprite_width", 96) or 96), mass=mass)
                # Near water (blue) or on sand (red), crabs come for the pieces.
                self.crab_frenzy.gibbed(self, feet, mass)
                if crit_kill:
                    # A critical killing blow: blown apart, and then some.
                    self.gore.gib(feet, damage, away, mass=mass)
                    self.gore.wound(feet, damage, top, away, crit=True, mass=mass)
                    self.gore.kill(feet, top * 1.6, mass=mass)
            elif not (gibbed and magical):      # a disintegration leaves nothing
                self.gore.wound(feet, damage, top, away, crit=crit, mass=mass)
                if killed:
                    self.gore.kill(feet, top, mass=mass)
        if by_player and (killed or crit):
            strength, seconds = ((CRIT_KILL_SHAKE if crit_kill else
                                  GIB_SHAKE if gibbed else KILL_SHAKE) if killed
                                 else CRIT_SHAKE)
            self.shake(strength, seconds)
            self.gore.flash_red(0.55 if killed else 0.35)

    def _stamp_blood(self, splat) -> bool:
        """Bake a splat of blood into the terrain under it -- the ground's own
        paint, so it is part of the surface and cannot z-fight. Only where the
        ground there *is* the terrain: on a floor, a bridge or a step (a brush)
        it is left for the HUD to draw. True when it took."""
        ter = fio.terrain(self.logic)
        if ter is None or not getattr(ter, "enabled", False):
            return False
        x, y, z = splat["x"], splat["y"], splat["z"]
        try:
            surface = ter.get_height_at_safe(x, z)
        except Exception:
            surface = None
        if surface is None:
            return False
        ground = fio.ground_height(self.logic, x, z, below=y + 60.0)
        if ground is None or abs(float(ground) - float(surface)) > STAMP_GROUND_TOLERANCE:
            return False                     # standing on something built
        import game.gore_fx as gore_fx
        path = gore_fx.stamp_image(splat["kind"], splat.get("seed", 0.0))
        if path is None:
            return False
        try:
            return bool(ter.paint_texture_at(
                x, z, max(2.0, float(splat["size"]) * 0.5), path, feather=0.2,
                opacity=gore_fx.STAMP_OPACITY, angle=float(splat.get("rot", 0.0))))
        except Exception:
            return False

    def _gore_player_hurt(self, final, attacker=None) -> None:
        """The player's own blood: a spray, blood on the screen's edge for a
        real wound, and a jolt for a heavy one."""
        c = self.game.character
        frac = float(final) / max(1.0, float(c.max_health))
        ppos = self._player_pos()
        if ppos is None:
            return
        if self.gore_enabled():
            src = getattr(attacker, "pos", None)
            away = (ppos[0] - src[0], ppos[2] - src[2]) if src is not None else None
            self.gore.wound([ppos[0], ppos[1] - 56.0, ppos[2]], final, c.max_health, away)
            if frac >= HURT_SCREEN_BLOOD:
                self.gore.hurt(frac)
        if frac >= HURT_SHAKE_FROM:
            self.shake(HURT_SHAKE * min(1.0, frac / 0.5), 0.3)

    def gore_npc_hit(self, victim, damage, attacker=None) -> None:
        """A blow between creatures (Fio's damage filter): they bleed too."""
        props = getattr(victim, "properties", None)
        if not isinstance(props, dict) or victim is fio.player(self.logic):
            return
        try:
            killed = float(props.get("health", 1)) - float(damage) <= 0
        except (TypeError, ValueError):
            killed = False
        src = getattr(attacker, "pos", None)
        self._gore_hit(victim, damage, killed=killed, by_player=False,
                       source=list(src) if src is not None else None)

    def shake(self, strength, seconds=0.3) -> None:
        """Jolt the screen (GAME → screen_shake turns it off)."""
        if not self.screen_shake_enabled():
            return
        cam = fio.camera(self.logic)
        jolt = getattr(cam, "shake", None)
        if jolt is not None:
            try:
                jolt(strength, seconds, SHAKE_STEPS_PER_SECOND)
            except TypeError:               # an older camera: a smooth shake
                jolt(strength, seconds)

    def _attacker(self):
        """Who dealt the blow the player is taking, as the engine recorded
        it -- an actor, or None for a trap, a fall or a spell with no caster."""
        last = getattr(fio.player_runtime(self.logic), "last_damage", None)
        source = last[0] if isinstance(last, tuple) and last else None
        return source if isinstance(getattr(source, "properties", None), dict) else None

    def _attacker_name(self) -> str:
        source = self._attacker()
        if source is None:
            return ""
        props = source.properties
        return str(props.get("display_name") or props.get("name") or "")

    def _sync_engine_health(self, full=False) -> None:
        c = self.game.character
        if getattr(self, "coop", None) is not None:
            # A downed character never invokes Fio's global death/menu gate.
            fio.player_runtime(self.logic).player_dead = False
        try:
            fio.player_runtime(self.logic).player_max_health = int(round(c.max_health))
            # The character is authoritative; mirror it into the engine's
            # whole-number pool. The engine calls the player dead at 0, so a
            # living character (any health above 0) is never mirrored as 0:
            # rounding 0.4 down used to freeze the world on a death the game
            # did not know about, with no death screen and no way back.
            fio.player_runtime(self.logic).player_health = rpg_character.whole_health(c.health)
        except Exception:
            pass

    # -- character creation result -----------------------------------------
    def begin_new_character(self, name, race_id, class_id, birthsign_id="none",
                            gender="male", custom_class=None, head="",
                            handed="right", rolls=None) -> None:
        self.game = GameState.new_game(self.store, name, race_id, class_id,
                                       birthsign_id, gender, custom_class, self.rng,
                                       head=head)
        # Opening flour is granted only on a fresh character, never on restore.
        self.windmills.seed_starting_stock()
        if rolls:
            # STRENGTH, ENDURANCE and CHARISMA as the player rolled them.
            rpg_cha.apply_rolls(self.game.character, rolls)
        self.game.character.handed = "left" if str(handed).lower() == "left" else "right"
        self._true_dice()
        self.game.add_roll_listener(self._on_dice_roll)
        self.game.add_xp_listener(self._on_xp)
        self.game.add_drink_listener(self._on_drink)
        # Author-granted starting spells (Game Settings → Player Spells).
        c = self.game.character
        for sid in (self._player_start_spells if c.can_use_magic() else ()):
            sid = rpg_magic.awarded(sid, c.known_spells, self.rng)
            if rpg_magic.get(sid) and sid not in c.known_spells:
                c.known_spells.append(sid)
        if c.known_spells and not c.active_spell:
            c.active_spell = c.known_spells[0]
        # A Warrior's fists are a weapon of their own, in quick slot 1.
        warrior_fist.ensure_fist(self)
        if getattr(self, "_npc_heads_preassigned", False):
            # This world's faces were handed out as play started
            # (preassign_npc_heads): reserving the player's chosen head moves
            # only the NPC that held it, if any.
            self._npc_heads_preassigned = False
        else:
            # New character, new world identity ledger; an old save cannot
            # own faces.
            self.head_registry.reset()
        # The player is the chosen head; record it so NPCs never reuse it.
        self._ensure_player_head()
        # Give every NPC/creature a head that is never the player's.
        self._assign_npc_heads()
        self.needs_char_creation = False
        self.open_screen = None
        self._sync_engine_health(full=True)
        self.notify(f"Welcome to {self.region_name}, {name}.", 5.0)
        self._start_opening_quests()
        # "I: Inventory" in the middle of the screen, then (for a character
        # who starts with spells) "P: Spellbook" -- a new character only (game/key_hints.py).
        import game.key_hints as key_hints
        key_hints.arm(self)

    def _start_opening_quests(self) -> None:
        """Start every quest marked ``starts_on_new_game``: a new character
        always has somewhere to begin (its first objective is on the HUD and
        the arrow points at it)."""
        log = self.game.quests
        for q in list(_quests.QUESTS.values()):
            if q.starts_on_new_game and not log.state_of(q.id):
                if log.start(q.id):
                    obj = log.current_objective(q.id)
                    self.notify(f"{q.name}: {obj}" if obj else q.name, 6.0)
                    self._stage_begun(q, delay=2.0)

    def _stage_begun(self, q, delay: float = 0.6) -> None:
        """*q* has just reached its current stage: the one it sends the
        player to calls out its ``call`` line, if near enough to be heard."""
        st = q.stage(self.game.quests.stage_of(q.id))
        if st is None or not st.call or st.condition_kind() != _quests.COND_TALK:
            return
        target = self._slug(st.condition_target())
        for npc in self.npcs():
            if self._is_named(npc, target) and not npc.properties.get("dead"):
                self.bark_later(npc, self._quest_line(st.call, npc), delay)
                return

    def _quest_completed(self, q) -> None:
        """*q* is done: a chapter of the main story shows its card."""
        if q is None or not getattr(q, "chapter", 0):
            return
        import time as _time
        self.title_card = {"kicker": f"Chapter {_number_word(q.chapter)} complete",
                           "title": q.chapter_title or q.name, "t0": _time.monotonic()}

    def preassign_npc_heads(self) -> None:
        """Give every NPC its face as play starts, under the loading bar,
        while the player is still to choose theirs.

        Faces belong to identities, not to the order they are handed out
        (``WorldHeadRegistry.assign``), so the character made afterwards
        (:meth:`begin_new_character`) only re-heads the NPC whose face the
        player chose, if one has it. Their pictures are loaded with the first
        frames drawn under the loading bar, not all at once in the first frame
        after character creation (170 heads, ~0.75 s on the shipped world).
        """
        self.head_registry.reset()
        self._assign_npc_heads()
        self._npc_heads_preassigned = True

    def _ensure_player_head(self) -> str:
        """Make sure the player is a head, and show it; returns the head id.

        Character creation always picks one, but a character without a valid
        head (an older save) is given a random regular head rather than being
        drawn as the stock player sprite. The head is recorded in the store and
        the player's overhead sprite pointed at it.
        """
        c = self.game.character
        head = str(getattr(c, "head", "") or "")
        if not heads.is_head(head):
            saved = str(self.store.get("player_head", "") or "")
            head = saved if heads.is_head(saved) else heads.random_head(self.rng)
            c.head = head
        try:
            self.store.set("player_head", head)
        except Exception:
            pass
        self.head_registry.set_player(head)
        self._apply_player_head(head)
        return head

    def _assign_npc_heads(self) -> None:
        """Reconcile faces across the *whole* world, not per spawn.

        People (including parked and dead authored NPCs) and journey-board
        members reserve one image per stable identity. Resident travellers are
        another representation of their resident, not an extra person. Existing
        saves are repaired deterministically and assignments are persisted.
        Animal and monster species sprites remain independent of NPC identity.
        """
        import game.rpg.heads as heads
        from .rpg.head_registry import member_identity
        from .living.world import ACTOR_ROLES
        player_head = str(getattr(self.game.character, "head", "") or "")
        registry = self.head_registry
        registry.set_player(player_head)
        things = list(fio.things(self.logic))
        changed = False
        deck = {}
        overflow = {"regular": 0, "guard": 0}
        from .entities import sprite_for

        def authored_first(thing):
            p = getattr(thing, "properties", None)
            if not is_head_npc(p):
                return 2
            cur = str(p.get("head", "") or "")
            return 0 if (heads.is_any_head(cur) and cur != player_head
                         and (heads.is_guard_head(cur) == heads.is_guard(p))) else 1

        # Claim all valid authored faces first. Otherwise an earlier anonymous
        # grain carrier could take a later named character's chosen portrait.
        # Stable sort preserves authored scene order for legacy duplicates.
        for t in sorted(things, key=authored_first):
            p = getattr(t, "properties", None)
            if not isinstance(p, dict):
                continue
            if p.get("multiplayer_player"):
                continue
            ttype = str(p.get("type", "")).replace("_", "").lower()
            if ttype not in ("npc", "creature", "monster"):
                continue
            cur = str(p.get("head", "") or "")
            # An animal can be marked either way (a spawned one carries
            # npc_role; one placed by hand may carry only creature_role).
            role = str(p.get("npc_role", "") or p.get("creature_role", "") or "").lower()
            guard = heads.is_guard(p)
            if is_head_npc(p):
                owner = head_identity(p)
                if not owner:
                    owner = p["_head_identity"] = str(uuid.uuid4())
                try:
                    head = registry.assign(owner, cur, guard=guard)
                except HeadPoolExhausted:
                    # There are more world identities than portrait images.
                    # Even reuse cannot help an empty/unavailable pool.
                    head = ""
                    overflow["guard" if guard else "regular"] += 1
            else:
                # Beasts share species images, not human identities. Existing
                # authored monster art remains intact when it isn't the player.
                stand_in = cur == heads.PLACEHOLDER_HEAD and role in heads.ANIMAL_ROLES
                fits = cur.lower().startswith("guard") == guard
                if (heads.is_any_head(cur) and cur != player_head and
                        not stand_in and fits):
                    head = cur
                elif role in heads.ANIMAL_ROLES:
                    head = heads.animal_head(role, self.rng, deck)
                elif guard:
                    head = heads.random_guard_head(self.rng)
                else:
                    head = heads.random_head(self.rng, exclude={player_head})
            path = heads.any_head_path(head) if head else sprite_for(role)
            size = heads.size_for(p, head)
            if (p.get("head") != head or p.get("custom_idle") != path or
                    p.get("custom_shoot") != path or
                    p.get("sprite_width") != size or
                    p.get("sprite_height") != size):
                p["head"] = head
                p["custom_idle"] = path
                p["custom_shoot"] = path
                p["sprite_width"] = p["sprite_height"] = size
                p.pop("custom_dead", None)
                _journal(t)
                changed = True
            # A corpse is this look with the cross on it (game/corpse_sprites.py).
            if corpse_sprites.mark(p):
                _journal(t)

        # The board holds real people even when they are not materialised.
        # Reserve them *now*, before an unrelated NPC can claim their face.
        living = getattr(self, "living", None)
        if living is not None and living.board is not None:
            for journey in sorted(living.board.journeys.values(), key=lambda j: str(j.id)):
                for index, member in enumerate(journey.members):
                    role = str(member.get("role", "")).lower()
                    if role in heads.ANIMAL_ROLES or role in ("wolf", "greenskin"):
                        continue
                    owner = member_identity(member)
                    if not owner:
                        owner = f"journey:{journey.id}:{index}"
                    member.setdefault("_head_identity", owner)
                    actor_role = ACTOR_ROLES.get(role, ("villager",))[0]
                    is_guard = actor_role in heads.GUARD_ROLES
                    try:
                        head = registry.assign(owner, member.get("head", ""),
                                               guard=is_guard)
                    except HeadPoolExhausted:
                        # Board members are people too, even while off-screen.
                        # An empty/unavailable pool has no portrait to reuse;
                        # use role art if/when the traveller materialises.
                        head = ""
                        overflow["guard" if is_guard else "regular"] += 1
                    member["head"] = head

        if any(overflow.values()):
            print("[MiniWind] Unique NPC head images exhausted: "
                  f"{overflow['regular']} regular and {overflow['guard']} guard "
                  "characters are using non-head role sprites. "
                  "No usable portraits are available for those pools.")

        if changed:
            try:
                from editor.things import Monster
                Monster.clear_sprite_cache()
            except Exception:
                pass
            self._rebuild_entity_caches()

    def _assign_npc_stats(self) -> None:
        """Give every person in the world STRENGTH, ENDURANCE and CHARISMA.

        The same 3d6 the player rolls, seeded by name so a person always rolls
        the same, and leaning by trade (game.rpg.bios.ROLE_LEAN). They are
        ordinary properties -- ``strength`` / ``endurance`` / ``charisma``,
        3..18 -- so they save, show in the inspector, and are authorable. The
        first time they are given, they shape the body: Strength scales how
        hard the person hits and Endurance how much they can take (by up to
        about a quarter either way). Beasts and the undead have no such
        numbers.
        """
        import game.rpg.bios as bios
        for t in fio.things(self.logic):
            p = getattr(t, "properties", None)
            if not isinstance(p, dict):
                continue
            if str(p.get("type", "")) not in ("npc", "creature"):
                continue
            if p.get("monster_type", "human") != "human":
                continue
            role = str(p.get("npc_role", "") or "")
            if role in heads.ANIMAL_ROLES or role in ("skeleton", "skeleton_archer",
                                                      "wraith", "shroomling"):
                continue
            if not all(k in p for k in ("strength", "endurance", "charisma")):
                st, en, ch = bios.npc_rolls(str(p.get("name", "")), role)
                p.setdefault("strength", st)
                p.setdefault("endurance", en)
                p.setdefault("charisma", ch)
            if p.get("body_from_stats"):
                continue
            p["body_from_stats"] = True
            try:
                st = int(p["strength"])
                en = int(p["endurance"])
                p["damage"] = max(1, int(round(float(p.get("damage", 6))
                                               * (1.0 + (st - 10.5) * 0.03))))
                hp_scale = 1.0 + (en - 10.5) * 0.03
                p["max_health"] = max(1, int(round(float(p.get("max_health",
                                                               p.get("health", 60))) * hp_scale)))
                p["health"] = max(1, int(round(float(p.get("health", 60)) * hp_scale)))
            except (TypeError, ValueError):
                pass

    def _arm_fighters(self) -> None:
        from .held_weapons import arm_fighters
        try:
            arm_fighters(fio.things(self.logic), self.rng,
                         lambda iid: rpg_items.make(iid, 1))
        except Exception as exc:
            print(f"[MiniWind] arming fighters failed: {exc}")

    def overhead_actor_weapons(self):
        """What every actor near the player holds, for the viewport (see
        game/held_weapons.py)."""
        held = self.held.overhead()
        coop = getattr(self, "coop", None)
        if coop is not None:
            held.extend(coop.overhead_weapons())
        return held

    def _assign_npc_handedness(self) -> None:
        """Give every NPC/creature a handedness where none was authored.

        A hand explicitly set in the editor (``handed`` = 'left'/'right') is
        always respected; only an unset (or '(random)') hand is rolled here, and
        left handedness is deliberately rare (see LEFT_HANDED_CHANCE). Stored on
        ``properties`` so it round-trips through save/load and the overhead
        renderer can draw the weapon on the correct side."""
        for t in fio.things(self.logic):
            p = getattr(t, "properties", None)
            if not isinstance(p, dict):
                continue
            ttype = str(p.get("type", "")).replace("_", "").lower()
            if ttype not in ("npc", "creature", "monster"):
                continue
            cur = str(p.get("handed", "") or "").lower()
            if cur in ("left", "right"):
                continue
            p["handed"] = "left" if self.rng.random() < LEFT_HANDED_CHANCE else "right"

    def _apply_player_head(self, head_id) -> None:
        """Force the player's overhead sprite to the chosen head image, with
        the helmet worn drawn over it (game/head_gear.py)."""
        try:
            import game.rpg.heads as heads
            import game.head_gear as head_gear
            helmet = head_gear.helmet_id(self.game.character)
            path = head_gear.sprite_path(heads.head_path(head_id), helmet)
            self._head_gear_shown = (str(head_id), helmet)
            # The viewport reads this to point its overhead sprite renderer at
            # the head (a single static frame, no animation).
            setattr(self.logic, "player_head_sprite", path)
        except Exception:
            pass

    # ================================================================= tick
    def _rebuild_world_index(self) -> None:
        """Snapshot this tick's actors into :attr:`world_index`.

        The actor list is the engine's precomputed monster list; parked actors
        stay in it and are marked not-alive by the index itself, from Big
        World's parking markers. Below :data:`WORLD_INDEX_MIN_ACTORS` nothing
        is built and :meth:`_world_index` answers None.
        """
        actors = fio.monster_things(getattr(self, "logic", None))
        if len(actors) < WORLD_INDEX_MIN_ACTORS:
            self._wi_live = False
            return
        self.world_index.rebuild(list(actors))
        self._wi_live = True

    def _sync_head_gear(self) -> None:
        """Put on or take off a helmet and the overhead sprite follows: one
        comparison a tick, the sprite rebuilt only when head or helmet
        changes."""
        c = self.game.character
        equipment = getattr(c, "equipment", None) or {}
        now = (str(getattr(c, "head", "") or ""), equipment.get("head") or None)
        if now[0] and now != self.__dict__.get("_head_gear_shown"):
            self._apply_player_head(now[0])

    def tick(self, delta: float) -> None:
        # Rebuild the actor index once, then resolve it once here rather than
        # through an attribute chain at each of the tens of thousands of asks a
        # settlement tick makes.
        self._sync_head_gear()
        self._run_reveals()
        self._rebuild_world_index()
        self._wi_cache = None
        self._world_index()
        self._ground_actors()
        self._ease_zoom(delta)
        self._update_arrival()
        # Actors whose own clock is altered (engine/actor_time.py): a Slow
        # Time caster runs at its normal speed while the world is slowed, so
        # its timers here take its rate times the tick -- the player's
        # cooldowns, swings, bow draw, stamina and regeneration as much as its
        # steps (those on Fio's player tick and the monster AI's).
        rates = fio.actor_time_rates(self.logic)
        pdelta = delta
        if rates:
            pdelta = delta * fio.actor_time_rate(self.logic, fio.player(self.logic))
        self._update_bow_draw(pdelta)
        self._check_waypoint()
        self._refresh_roads()
        self.archery.update(delta)
        warrior_fist.clear_spent(self)
        self.held.update()
        self.dragon_fire.update(delta)
        self.windmills.update(delta)
        self.burning.update(delta)
        self._update_grass_fire(delta)
        self.wildlife.update(delta)
        import game.key_hints as key_hints
        key_hints.watch_spells(self)        # a first spell gained: the P hint
        self._check_talk_partner()
        if self.__dict__.get("_party_due") and self._player_pos() is not None:
            self._party_due = False
            party.arrive(self)
        self.memory.update(delta)
        self._watch_fall(delta)
        self._update_slow_time()
        self._check_pack()
        self.autosave.tick(delta)
        self.rewind.tick(delta)
        self._update_bolt_lights(delta)
        self.stuck_arrows.update()
        self.near_miss.update()
        self._fade_corpse_crosses()
        if self.arrows_in_flight and not fio.projectile_count(self.logic):
            # Fio does not publish an empty store, so the last arrow to land
            # is cleared here.
            self.arrows_in_flight = ()
            self._arrow_tags.clear()
        self.clock.advance(delta)
        if not self.clock.paused:
            self.windmills.produce_until(float(self.clock.day) * 24.0 + self.clock.hour,
                                         initial_hours=delta * self.clock.hours_per_second)
        self._update_grass()
        self.game.tick(pdelta, self._sprint(pdelta))
        self._announce_skill_raises()
        self._update_encumbrance()
        self._update_visibility()
        if self._attack_cooldown > 0:
            self._attack_cooldown -= pdelta
        if self._offhand_cooldown > 0:
            self._offhand_cooldown -= pdelta
        if self._cast_cooldown > 0:
            self._cast_cooldown -= pdelta
        if self._player_flash > 0:
            self._player_flash = max(0.0, self._player_flash - pdelta)

        # Bounty enforcement runs independently of normal NPC schedules so a guard
        # can approach, arrest, escort, or pursue the player immediately.
        self._update_arrest()

        # ---- decisions + movement, under simulation LOD --------------------
        # Fio's Big World has already stamped every actor with a tier by how
        # near the player it is (read through _tier_of). What each tier
        # costs per tick:
        #
        #   TIER_NEAR    full — decide every pass, move every tick
        #   TIER_ACTIVE  decide every other pass (staggered by row so the work
        #                spreads evenly), still move every tick so nothing the
        #                player can see stutters -- unless Big World's tiers are
        #                fitted to the camera (sim_tiers_fit_view), when ACTIVE
        #                is off screen: decide one pass in OFFSCREEN_STRIDE and
        #                move one tick in OFFSCREEN_STRIDE, carrying the rest
        #   TIER_DISTANT no per-tick work at all — one coarse movement step per
        #                decision pass, carrying the whole elapsed interval
        #   TIER_DORMANT nothing; the streamer has parked it
        #
        # Observable behaviour is unchanged: everything inside the overhead
        # camera's view moves every tick (NEAR when fitted, else NEAR or ACTIVE).
        hour_int = int(self.clock.hour)
        # The NPCs worth ticking at all: the engine's live actor set, which
        # already excludes anything the streamer has parked. On a streamed world
        # that is a handful of townsfolk rather than the whole population, and
        # the difference never reaches any of the loops below.
        npcs = self._live_npcs()
        # Tiers are fixed for the tick (the world index set them just before
        # this call), so read each actor's once and share it with every pass
        # below rather than asking again per pass per actor.
        tier_of = self._tier_of
        npc_tiers = [tier_of(n) for n in npcs]
        # Fitted to the camera, ACTIVE is off screen, and nobody can see an
        # off-screen NPC think or step less often.
        offscreen = bool(fio.sim_tiers_fit_view(self.logic))
        stride = OFFSCREEN_STRIDE if offscreen else 1
        self._offscreen_tick = (self._offscreen_tick + 1) % OFFSCREEN_STRIDE
        self._decision_accum += delta
        decided = (self._decision_accum >= DECISION_INTERVAL
                   or hour_int != self._last_hour_int)
        if decided:
            coarse_delta = max(self._decision_accum, delta)
            self._refresh_actor_cache()
            self._repel_hostiles()
            self._decision_accum = 0.0
            self._last_hour_int = hour_int
            self._decision_phase ^= 1
            phase = self._decision_phase
            pass_no = getattr(self, "_decision_pass", 0) + 1
            self._decision_pass = pass_no
            for i, npc in enumerate(npcs):
                tier = npc_tiers[i]
                if tier >= TIER_DORMANT:
                    continue
                if tier == TIER_DISTANT:
                    # Distant world: no perception, no combat reactions, no
                    # reactive-simulation appraisal — only the transitions that
                    # a clock or an event can cause. Then one coarse step that
                    # covers the whole interval since the last pass, still
                    # collision-checked so nobody walks into a wall off-screen.
                    self._decide_distant(npc)
                    self._move(npc, coarse_delta)
                    continue
                if tier == TIER_ACTIVE:
                    if offscreen:
                        if (i + pass_no) % OFFSCREEN_STRIDE:
                            continue
                    elif (i & 1) != phase:
                        continue
                self._decide(npc)
            self._update_thoughts()
            self._update_small_talk()
            self._update_volunteering()
            self._update_food_talk()
            self.flour_supply.refresh()
        for i, npc in enumerate(npcs):
            if npc.properties.get("resurrection_used") and npc.properties.get("follow_player"):
                self._guard_raised_follower(npc)
                self._move(npc, delta)
                continue
            tier = npc_tiers[i]
            if tier >= TIER_DISTANT:
                continue          # moved coarsely on the decision pass above
            if tier == TIER_ACTIVE and stride > 1:
                if (i + self._offscreen_tick) % stride:
                    continue
                self._move(npc, delta * stride)
                continue
            if rates:
                self._move(npc, delta * fio.actor_time_rate(self.logic, npc))
                continue
            self._move(npc, delta)

        # The roads: journeys advance off-screen on the clock, and parties
        # inside Big World's live region walk as actors (game/living).
        if self.living is not None:
            self.living.tick(delta)

        # Turn any NPC deaths (from player or engine combat) into persistent
        # settlement consequences — cheap: it walks the same cached actor list.
        self._reap_dead()

        # At each in-game day boundary, resolve one day of off-screen settlement
        # life (merchant restock, debts, mourning fade, harvest, memory decay)
        # and log it — the world moves on between the player's visits.
        self._resolve_day_rollover()

        # The reactive simulation: rumours spread on foot traffic, witnesses
        # reach the watch, and producing objects (a cow, a hen, a well) make
        # their goods; then its subsystems (the storyteller's pacing) sample
        # the result. Runs on game hours, so it is unaffected by frame rate.
        self._tick_sim(delta)

        # world placeables: item pickups, spellbooks and quest triggers --
        # proximity checks, so a tenth of a second is soon enough.
        self._proximity_accum += delta
        if self._proximity_accum >= PROXIMITY_INTERVAL:
            self._proximity_accum = 0.0
            self._tick_pickups()
            self._tick_spellbooks()
            self._tick_triggers()
            self._tick_locations()
            self._tick_quests()

        # Decay player stab animation
        if self._attack_anim_time > 0:
            self._attack_anim_time = max(0.0, self._attack_anim_time - pdelta)
        if self._offhand_anim_time > 0:
            self._offhand_anim_time = max(0.0, self._offhand_anim_time - pdelta)

        # Detect NPC/creature attacks by watching the engine's is_shooting flag.
        # When it flips from False -> True we start a 0.2 s stab animation.
        # PERF: iterate only the actor buckets (npc/creature/monster) from the
        # cached type index instead of scanning + normalising the whole scene —
        # and only those the player could actually watch swing. An attack
        # animation is a 0.2 s decay; running it for an actor
        # outside the camera's reach changes nothing anyone sees.
        for t in self._live_actors():
            tp = t.properties
            if tp.get("_sim_tier", TIER_NEAR) > TIER_ACTIVE:
                continue
            if tp.get("_farm_work"):
                self.farm_work.update(delta, (t,), fio.terrain(self.logic))
            was = tp.get("_was_shooting", False)
            now = tp.get("is_shooting", False)
            if now and not was:
                tp["_attack_anim"] = 0.2
            adelta = delta * fio.actor_time_rate(self.logic, t) if rates else delta
            if tp.get("_attack_anim", 0.0) > 0:
                tp["_attack_anim"] = max(0.0, tp["_attack_anim"] - adelta)
            if tp.get("_offhand_anim", 0.0) > 0:
                tp["_offhand_anim"] = max(0.0, tp["_offhand_anim"] - adelta)
            tp["_was_shooting"] = now

        # keep the engine's health pool in step with the character
        self._sync_engine_health()
        self._watch_encounter()

        # the wandering Wisp companion light
        self._update_wisp(delta)

        # Death, coming for whoever has just died
        self._update_reapers(delta)

        # carried torches (player + NPCs) float a warm light on their holder
        self._update_torch_lights(delta, npcs, npc_tiers)

        # age transient UI
        self._age_lists(delta)

        # What everyone near holds, finished for the viewport's next frames.
        self.held.publish()

    # ------------------------------------------------------------------ wisp
    def _spawn_wisp(self, spell) -> None:
        """Conjure a fairy-light companion that flits about the player. Only one
        exists at a time; its colour is chosen once here and never changes."""
        try:
            from editor.things import Light
        except Exception:
            self.notify("A wisp flickers, then fades")
            return
        self._remove_wisp()
        ppos = self._player_pos()
        if ppos is None:
            return
        colour = list(self.rng.choice(WISP_COLOURS))
        light = Light(pos=[ppos[0] + 40.0, ppos[1] + 90.0, ppos[2] + 40.0],
                      properties={
                          "colour": colour,
                          "intensity": 1.3,
                          "radius": 360.0,
                          "state": "on",
                          "casts_shadows": False,
                          "hidden_in_game": False,
                          "_wisp": True,
                      })
        try:
            fio.things(self.logic).append(light)
            self._rebuild_entity_caches()
        except Exception:
            return
        dur = 120.0
        for e in (spell.effects or []):
            if e.get("kind") == "wisp":
                dur = float(e.get("duration", 120) or 120)
        # target = the point the wisp is drifting toward; retimer picks a new one.
        self._wisp = {"light": light, "colour": colour, "life": dur,
                      "tx": ppos[0], "tz": ppos[2], "retarget": 0.0, "t": 0.0}
        self.notify("A wisp appears at your side")

    def _update_wisp(self, delta: float) -> None:
        w = self._wisp
        if not w:
            return
        w["life"] -= delta
        c = self.game.character
        ppos = self._player_pos()
        if w["life"] <= 0.0 or ppos is None or c.is_dead:
            self._remove_wisp()
            return
        light = w["light"]
        # Occasionally choose a new wander target — a random point near the
        # player — so the wisp drifts about rather than tracking rigidly.
        w["retarget"] -= delta
        if w["retarget"] <= 0.0:
            ang = self.rng.uniform(0.0, 2.0 * math.pi)
            rad = self.rng.uniform(30.0, WISP_LEASH * 0.75)
            w["tx"] = ppos[0] + math.cos(ang) * rad
            w["tz"] = ppos[2] + math.sin(ang) * rad
            w["retarget"] = self.rng.uniform(0.8, 2.2)
        # Ease toward the target; keep a gentle vertical bob.
        pos = light.pos
        ease = min(1.0, delta * 2.2)
        pos[0] += (w["tx"] - pos[0]) * ease
        pos[2] += (w["tz"] - pos[2]) * ease
        w["t"] += delta
        pos[1] = ppos[1] + 90.0 + math.sin(w["t"] * 2.0) * 18.0
        # Hard leash: never let it stray beyond WISP_LEASH of the player.
        dx, dz = pos[0] - ppos[0], pos[2] - ppos[2]
        dist = math.hypot(dx, dz)
        if dist > WISP_LEASH and dist > 1e-3:
            k = WISP_LEASH / dist
            pos[0] = ppos[0] + dx * k
            pos[2] = ppos[2] + dz * k
            w["retarget"] = 0.0   # pick a fresh inward target next tick
        # Assigned, not only changed in place: the renderer is told it moved.
        light.pos = pos

    def _remove_wisp(self) -> None:
        w = self._wisp
        self._wisp = None
        if not w:
            return
        light = w.get("light")
        try:
            things = fio.things(self.logic)
            if things is not None and light in things:
                things.remove(light)
                self._rebuild_entity_caches()
        except Exception:
            pass

    # ------------------------------------------------------------ the gaol
    def _show_prison_signs(self) -> None:
        """Mark each prison in the world while the game runs: a billboard of
        the prison marker's own pin over it. Markers are authoring aids the
        renderer draws only in the editor, so the sign is a separate Prop,
        added for play and taken away again when play stops -- the marker
        itself, which the editor keeps after play, is never changed."""
        self._remove_prison_signs()
        try:
            from engine.prop_entity import PROP_Physics
            from .entities import marker_sprite
        except Exception:
            return
        things = fio.things(self.logic)
        if things is None:
            return
        for marker in self._markers_of_kind("prison"):
            # A sprite is a PROP_Physics (a Prop is only a model); a sprite
            # has no body, so it stays where it is put.
            sign = PROP_Physics(
                pos=[float(marker.pos[0]), float(marker.pos[1]) + PRISON_SIGN_RISE,
                     float(marker.pos[2])],
                properties={"name": f"{marker.properties.get('name', 'prison')}_sign",
                            "carry_enabled": False,
                            "render_mode": "billboard",
                            "sprite_path": marker_sprite("prison"),
                            "sprite_size": list(PRISON_SIGN_SIZE),
                            "_prison_sign": True})
            things.append(sign)
        self._rebuild_entity_caches()

    def _remove_prison_signs(self) -> None:
        """Take the prison signs out of the world (play stopping) -- and any
        a save made during play brought back with it."""
        try:
            things = fio.things(self.logic)
        except Exception:
            return
        if not things:
            return
        signs = [t for t in things
                 if (getattr(t, "properties", None) or {}).get("_prison_sign")]
        for sign in signs:
            things.remove(sign)
        if signs:
            self._rebuild_entity_caches()

    # ------------------------------------------------------------- the reaper
    def _maybe_send_the_reaper(self, body) -> None:
        """One death in four is attended: Death comes to collect it -- never a
        body blown apart (gibbed), as there is nothing left to collect.

        Called once per NPC death (see :meth:`_reap_dead`), so a townsperson cut
        down by a wolf is as likely to be visited as one the player kills. He is
        a piece of theatre and nothing else: he does no damage, cannot be
        attacked or spoken to, the combat AI never sees him (``disabled``), and
        when he is finished he takes himself out of the scene again.
        """
        props = getattr(body, "properties", None) or {}
        if props.get("gibbed"):
            return              # blown apart: there is nothing left to collect
        if self.rng.random() >= REAPER_CHANCE:
            return
        if len(self._reapers) >= REAPER_MAX:
            return
        reaper = self._make_reaper(body)
        if reaper is None:
            return
        things = fio.things(self.logic)
        if things is None:
            return
        try:
            things.append(reaper)
        except Exception:
            return
        self._rebuild_entity_caches()
        self._reapers.append({
            "thing": reaper,
            "body": body,
            "phase": "arrive",
            "t": 0.0,
            "linger": self.rng.uniform(*REAPER_LINGER),
        })

    def _make_reaper(self, body):
        """Build the reaper actor, standing off a random way from *body*.

        Returns None where the entity types are unavailable (a headless build
        without them), which simply means no visit.
        """
        try:
            from .entities import Creature
        except Exception:
            return None
        try:
            bpos = [float(body.pos[0]), float(body.pos[1]), float(body.pos[2])]
        except (TypeError, ValueError, IndexError):
            return None
        # From beyond the edge of the view: on the far side of the body from
        # the player (give or take), and far enough out to be off screen.
        ppos = self._player_pos()
        if ppos is not None and (bpos[0] - ppos[0] or bpos[2] - ppos[2]):
            away = math.atan2(bpos[0] - ppos[0], bpos[2] - ppos[2])
            bearing = away + self.rng.uniform(-0.9, 0.9)
        else:
            bearing = self.rng.uniform(0.0, 2.0 * math.pi)
        distance = self.rng.uniform(*REAPER_ARRIVE_DIST)
        pos = [bpos[0] + math.sin(bearing) * distance,
               bpos[1],
               bpos[2] + math.cos(bearing) * distance]
        try:
            reaper = Creature(pos=pos, properties={
                "name": "Death",
                "display_name": "Death",
                "npc_role": "wraith",
                "head": REAPER_HEAD,
                "is_head": True,           # drawn like any other head actor
                "sprite_width": heads.HEAD_SIZE,
                "sprite_height": heads.HEAD_SIZE,
                "equipped_weapon": REAPER_WEAPON,
                "inventory": [],
                "aggression": "passive",
                "roam": False,
                "respawn": False,
                "persistent": False,
                # The core combat AI skips a disabled actor outright, so he is
                # never targeted, never targets, and is never moved by anything
                # but _advance_reaper below.
                "disabled": True,
                "health": 1,
                "max_health": 1,
                "_reaper": True,
                "_opacity": 0.0,
                # Already looking at the body (degrees, game.facing's heading).
                "angle": math.degrees(bearing + math.pi) % 360.0,
            })
        except Exception:
            return None
        reaper._respawn_fade_alpha = 0.0      # unseen until he fades in
        return reaper

    def _update_reapers(self, delta: float) -> None:
        """Advance every reaper visit; drop the ones that have finished."""
        if not self._reapers:
            return
        remaining = []
        for visit in self._reapers:
            try:
                alive = self._advance_reaper(visit, delta)
            except Exception:
                alive = False
            if alive:
                remaining.append(visit)
            else:
                self._despawn_reaper(visit)
        if len(remaining) != len(self._reapers):
            self._reapers = remaining
            self._rebuild_entity_caches()

    def _advance_reaper(self, visit, delta: float) -> bool:
        """One visit, one tick. False once he is gone and can be removed.

        The whole visit in order: fade in where he appeared, glide to the body,
        one stroke of the scythe, a very short pause, then fade out.
        """
        reaper = visit["thing"]
        props = reaper.properties
        visit["t"] += delta
        phase = visit["phase"]

        # The body is what he came for. If it is gone — resurrected, gibbed away,
        # streamed out — there is nothing to take, so he simply leaves.
        if phase in ("arrive", "approach", "reap") and not self._reaper_body_ok(visit["body"]):
            return self._reaper_phase(visit, "leave")

        if phase == "arrive":
            # Fading in as he starts toward the body, still off screen.
            self._set_reaper_opacity(reaper, visit["t"] / REAPER_FADE_IN)
            self._reaper_glide(visit, delta)
            if visit["t"] >= REAPER_FADE_IN:
                return self._reaper_phase(visit, "approach")
            return True

        if phase == "approach":
            self._set_reaper_opacity(reaper, 1.0)
            arrived = self._reaper_glide(visit, delta)
            if arrived or visit["t"] >= REAPER_APPROACH_TIMEOUT:
                return self._reaper_phase(visit, "reap")
            return True

        if phase == "reap":
            # The stroke goes through the same is_shooting / _attack_anim pair
            # every actor's weapon overlay animates from, so the scythe swings
            # exactly the way any other melee weapon does. Both are set here
            # rather than left to the shared decay pass, which only visits
            # actors the world index knows about — and it has never heard of him.
            swinging = visit["t"] < REAPER_SWING * 0.5
            props["is_shooting"] = swinging
            if swinging:
                props["_attack_anim"] = 0.2
            else:
                props.pop("_attack_anim", None)
            self._reaper_face_body(visit)
            if visit["t"] >= REAPER_SWING:
                props["is_shooting"] = False
                return self._reaper_phase(visit, "linger")
            return True

        if phase == "linger":
            if visit["t"] >= visit["linger"]:
                return self._reaper_phase(visit, "leave")
            return True

        # leave: he turns from the body and walks off, fading to nothing.
        props["is_shooting"] = False
        props.pop("_attack_anim", None)
        self._set_reaper_opacity(reaper, 1.0 - visit["t"] / REAPER_FADE_OUT)
        self._reaper_walk_off(visit, delta)
        return visit["t"] < REAPER_FADE_OUT

    @staticmethod
    def _set_reaper_opacity(reaper, fraction: float) -> None:
        """Show *reaper* at *fraction* of his full presence, which is itself
        at most REAPER_MAX_OPACITY. Drawn through the engine's per-entity
        render alpha, and journalled so the renderer re-reads it."""
        alpha = REAPER_MAX_OPACITY * max(0.0, min(1.0, float(fraction)))
        reaper.properties["_opacity"] = alpha
        if getattr(reaper, "_respawn_fade_alpha", None) != alpha:
            reaper._respawn_fade_alpha = alpha
            _journal(reaper)

    def _reaper_phase(self, visit, phase: str) -> bool:
        """Move a visit into *phase*, restarting its clock. Always still alive."""
        visit["phase"] = phase
        visit["t"] = 0.0
        return True

    def _reaper_body_ok(self, body) -> bool:
        """Whether the corpse he came for is still there to be taken."""
        props = getattr(body, "properties", None)
        if not isinstance(props, dict):
            return False
        return bool(props.get("dead")) and not props.get("gibbed")

    def _reaper_face_body(self, visit) -> None:
        reaper, body = visit["thing"], visit["body"]
        face_heading(reaper,
                     float(body.pos[0]) - float(reaper.pos[0]),
                     float(body.pos[2]) - float(reaper.pos[2]))

    def _reaper_glide(self, visit, delta: float) -> bool:
        """Slide the reaper toward the body. True once he is close enough to reap.

        He glides: no collision, no gravity, no path. Death is not obstructed by
        a fence, and giving him the NPC mover would put him in queues for doors.
        """
        reaper, body = visit["thing"], visit["body"]
        dx = float(body.pos[0]) - float(reaper.pos[0])
        dz = float(body.pos[2]) - float(reaper.pos[2])
        distance = math.hypot(dx, dz)
        if distance <= REAPER_REACH:
            return True
        step = min(distance - REAPER_REACH, REAPER_SPEED * max(0.0, delta))
        # A new list, not an in-place edit: assigning pos is what tells the
        # renderer he moved. Ride at the body's height rather than the ground
        # he set out from, so he does not walk through another storey's floor.
        reaper.pos = [float(reaper.pos[0]) + dx / distance * step,
                      float(body.pos[1]),
                      float(reaper.pos[2]) + dz / distance * step]
        face_heading(reaper, dx, dz)
        return distance - step <= REAPER_REACH

    def _reaper_walk_off(self, visit, delta: float) -> None:
        """Leaving: glide away from the body, the way he came."""
        reaper, body = visit["thing"], visit["body"]
        dx = float(reaper.pos[0]) - float(body.pos[0])
        dz = float(reaper.pos[2]) - float(body.pos[2])
        distance = math.hypot(dx, dz) or 1.0
        step = REAPER_SPEED * max(0.0, delta)
        reaper.pos = [float(reaper.pos[0]) + dx / distance * step,
                      float(reaper.pos[1]),
                      float(reaper.pos[2]) + dz / distance * step]
        face_heading(reaper, dx, dz)

    def _despawn_reaper(self, visit) -> None:
        """Take one reaper out of the scene."""
        reaper = visit.get("thing")
        things = fio.things(self.logic)
        if reaper is None or things is None:
            return
        try:
            if reaper in things:
                things.remove(reaper)
        except Exception:
            pass

    def _banish_reapers(self) -> None:
        """Remove every reaper at once (a world reset mid-visit)."""
        if not self._reapers:
            return
        for visit in self._reapers:
            self._despawn_reaper(visit)
        self._reapers = []
        self._rebuild_entity_caches()

    # ------------------------------------------------------------ torches
    def _make_light(self, pos, props):
        """Create a Light entity for the scene (a torch/wisp light).

        Uses the engine ``Light`` in the real game; falls back to the Qt-free
        ``plugins.entitybase.Thing`` (tagged ``type='light'``) where PyQt is
        unavailable — the same fallback the entity module uses — so the runtime's
        light handling is exercisable headlessly. Returns None if neither exists."""
        try:
            from editor.things import Light
            return Light(pos=list(pos), properties=dict(props))
        except Exception:
            pass
        try:
            from plugins.entitybase import Thing
            t = Thing(pos=list(pos), properties=dict(props))
            if isinstance(getattr(t, "properties", None), dict):
                t.properties.setdefault("type", "light")
            return t
        except Exception:
            return None

    def _torch_light_props(self, item_def) -> Dict:
        """Light properties for a carried torch, from the item's own light fields
        (falling back to the defaults) — a warm, non-shadowing point light."""
        radius = intensity = None
        colour = None
        if item_def is not None:
            radius = item_def.get("light_radius")
            intensity = item_def.get("light_intensity")
            colour = item_def.get("light_color")
        base_intensity = float(intensity if intensity is not None else TORCH_DEFAULT_INTENSITY)
        return {
            "colour": list(colour) if colour else list(TORCH_DEFAULT_COLOUR),
            "intensity": base_intensity,
            "radius": float(radius if radius is not None else TORCH_DEFAULT_RADIUS),
            "state": "on",
            "casts_shadows": False,
            "hidden_in_game": False,
            "_torch": True,
            "_torch_base_intensity": base_intensity,
        }

    def _player_torch_def(self):
        """The torch item the player currently has equipped in the light slot,
        or None."""
        c = self.game.character
        if c.is_dead:
            return None
        return eq.light_source(c)

    def _npc_torch_def(self, props: Dict, night: bool):
        """The torch item an NPC is currently holding lit, or None.

        ``torch_always`` burns day and night; ``torch`` lights only after dark —
        so authoring ``torch: true`` gives the lovely "guards carry torches at
        night" behaviour with no schedule work. The specific item can be named
        via ``torch_item`` (defaults to the generic ``torch``). And anyone who
        simply *carries* a light (a torch in their inventory) holds it lit
        after dark too."""
        if props.get("dead") or props.get("hidden"):
            return None
        if props.get("torch_always") or (props.get("torch") and night):
            tid = props.get("torch_item") or "torch"
            return rpg_items.get(tid) or rpg_items.get("torch")
        if night:
            return self._carried_light(props)
        return None

    @staticmethod
    def _carried_light(props: Dict):
        """The first light source (torch, lantern) in *props*' inventory."""
        carried = props.get("inventory")
        if not isinstance(carried, list):
            return None
        for stack in carried:
            if not isinstance(stack, dict) or int(stack.get("qty", 1) or 0) <= 0:
                continue
            d = rpg_items.get(stack.get("id", ""))
            if d is not None and d.category == rpg_items.LIGHT:
                return d
        return None

    def torch_shadows_enabled(self) -> bool:
        """GAME → "Torch shadows": torches near the player cast shadows.
        Off unless set (shadow-casting point lights are costly)."""
        try:
            config = self._editor_config()
            if config is None:
                return False
            return config.getboolean("GAME", "torch_shadows", fallback=False)
        except (AttributeError, TypeError, ValueError):
            return False

    @staticmethod
    def _torch_flicker(t: float, phase: float):
        """(intensity, radius) multipliers for a torch flame at time *t*.

        Three incommensurate waves and a fast shimmer, offset per torch by
        *phase*, so neighbouring torches never pulse in step and none of them
        settles into an obvious rhythm."""
        a = math.sin(t * 7.3 + phase)
        b = math.sin(t * 12.9 + phase * 1.7)
        c = math.sin(t * 3.1 + phase * 0.6)
        d = math.sin(t * 23.0 + phase * 2.3)
        wave = 0.45 * a + 0.25 * b + 0.2 * c + 0.1 * d        # -1..1
        return 1.0 + TORCH_FLICKER_INTENSITY * wave, 1.0 + TORCH_FLICKER_RADIUS * (0.6 * a + 0.4 * c)

    def _update_torch_lights(self, delta: float, npcs=None, tiers=None) -> None:
        """Spawn / move / remove the dynamic lights carried by torch holders.

        Cheap and allocation-light: one pass builds the set of holders that
        should have a lit torch right now (the player if a torch is equipped,
        plus any NPC whose flags say so, or who carries one after dark),
        existing lights are moved onto their holder, new ones
        are spawned and vanished ones removed, and the engine caches are
        rebuilt only when the light set actually changes (a spawn/despawn),
        never on a mere reposition. Each flame flickers, and with GAME →
        "Torch shadows" on, the torches in the NEAR simulation tier cast
        shadows."""
        night = not self.clock.is_daytime
        shadows = self.torch_shadows_enabled()
        # holder key -> (holder position, torch item def, casts shadows)
        desired = {}
        ppos = self._player_pos()
        pdef = self._player_torch_def()
        if pdef is not None and ppos is not None:
            desired["player"] = (ppos, pdef, shadows)
        if npcs is None:
            npcs = self.npcs()
            tiers = [self._tier_of(n) for n in npcs]
        for i, npc in enumerate(npcs):
            p = npc.properties
            # A torch is a dynamic light. One carried beyond the player's
            # vicinity illuminates nothing the camera can see, and each costs a
            # Light entity plus a renderer light slot, so distant holders simply
            # do not carry a lit one. It relights the moment they come near.
            tdef = None if tiers[i] > TIER_ACTIVE else self._npc_torch_def(p, night)
            if tdef is not None and held_weapons.two_handed(
                    p.get("_active_weapon") or p.get("equipped_weapon")):
                tdef = None          # a bow takes both hands: no torch with it
            if tdef is not None:
                desired[id(npc)] = (list(npc.pos), tdef, shadows and tiers[i] == TIER_NEAR)
                if p.get("_torch_lit") != tdef.id:
                    p["_torch_lit"] = tdef.id       # drawn in the off hand
            elif "_torch_lit" in p:
                p.pop("_torch_lit", None)

        changed = False
        for key in list(self._torch_lights):
            if key not in desired:
                self._remove_torch_light(key)
                changed = True

        self._torch_flicker_t += delta
        t = self._torch_flicker_t
        for key, (pos, tdef, cast) in desired.items():
            light = self._torch_lights.get(key)
            if light is None:
                start = [pos[0], pos[1] + TORCH_LIGHT_HEIGHT, pos[2]]
                props = self._torch_light_props(tdef)
                props["casts_shadows"] = bool(cast)
                light = self._make_light(start, props)
                if light is None:
                    continue
                try:
                    fio.things(self.logic).append(light)
                except Exception:
                    continue
                self._torch_lights[key] = light
                changed = True
            else:
                # Assigned, not edited in place: assigning pos is what journals
                # the move (an in-place edit leaves every table's copy stale).
                at = (float(pos[0]), float(pos[1]) + TORCH_LIGHT_HEIGHT, float(pos[2]))
                lp = light.pos
                if (lp[0], lp[1], lp[2]) != at:
                    light.pos = list(at)
            lprops = light.properties
            lprops["casts_shadows"] = bool(cast)
            phase = lprops.get("_torch_phase")
            if phase is None:
                phase = lprops["_torch_phase"] = (hash(str(key)) % 6283) / 1000.0
            k_int, k_rad = self._torch_flicker(t, float(phase))
            base = float(lprops.get("_torch_base_intensity", TORCH_DEFAULT_INTENSITY))
            base_r = lprops.get("_torch_base_radius")
            if base_r is None:
                base_r = lprops["_torch_base_radius"] = lprops.get(
                    "radius", TORCH_DEFAULT_RADIUS)
            base_r = float(base_r)
            lprops["intensity"] = base * k_int
            lprops["radius"] = base_r * k_rad
            # The renderer copies a light's intensity, radius and shadow flag
            # into its tables; say they changed, or the flame holds still.
            _journal(light)
        if changed:
            self._rebuild_entity_caches()

    def _remove_torch_light(self, key) -> None:
        light = self._torch_lights.pop(key, None)
        if light is None:
            return
        try:
            things = fio.things(self.logic)
            if things is not None and light in things:
                things.remove(light)
        except Exception:
            pass

    def _remove_all_torch_lights(self) -> None:
        for key in list(self._torch_lights):
            self._remove_torch_light(key)
        self._rebuild_entity_caches()

    def _rebuild_entity_caches(self) -> None:
        try:
            fio.rebuild_entity_caches(self.logic)
        except Exception:
            pass
        # Force the type index to rebuild on next use — the scene membership
        # just changed (spawn/despawn). The (id,len) token catches this too,
        # but invalidating here keeps it correct even for a same-length swap.
        self._type_index_token = None

    # ---------------------------------------------------------- world placeables
    def _rebuild_type_index(self, things) -> None:
        """(Re)build the normalised-type -> [things] index in scene order."""
        idx: Dict[str, list] = {}
        for x in things:
            tt = str(x.properties.get("type", "")).replace("_", "").lower()
            bucket = idx.get(tt)
            if bucket is None:
                idx[tt] = [x]
            else:
                bucket.append(x)
        self._type_index = idx
        self._type_index_token = (id(things), len(things))

    def _type_buckets(self) -> Dict[str, list]:
        """Return the current normalised-type index, rebuilding it only when the
        things list has changed (see the token comment in __init__)."""
        things = fio.things(self.logic)
        if (id(things), len(things)) != self._type_index_token:
            self._rebuild_type_index(things)
        return self._type_index

    def _things_of_type(self, type_name):
        # Returns the cached bucket (scene order preserved). Callers only read
        # it; the list must not be mutated in place.
        tt = type_name.replace("_", "").lower()
        return self._type_buckets().get(tt, ())

    def spawn_creature_points(self) -> int:
        """Materialise actors from spawn points (once, at play start).

        A spawn point (the 'logicspawner', type ``creaturespawn``) can create a
        single actor or a whole same-faction GROUP of them, of either kind — a
        Creature (monster/animal) or an NPC (townsperson / guard / bandit) —
        with full authored control over role/appearance, faction and starting
        inventory. Spawned actors are appended to the scene and the engine's
        monster cache is rebuilt so the core AI drives them — MiniWind only says
        *what* to spawn; the engine does the rest."""
        try:
            from .entities import Creature, NPC
        except Exception:
            return 0
        made = 0
        for sp in self._things_of_type("creaturespawn"):
            p = sp.properties
            if p.get("_spawned"):
                continue
            role = p.get("creature_role", "wolf")
            cls = NPC if str(p.get("spawn_kind", "creature")).lower() == "npc" else Creature
            count = int(p.get("count", 1))
            radius = float(p.get("spawn_radius", 0.0))
            faction = str(p.get("faction", "") or "").strip()
            inventory = self._spawn_inventory(p.get("inventory"))
            for slot in range(max(0, count)):
                ox = self.rng.uniform(-radius, radius) if radius else 0.0
                oz = self.rng.uniform(-radius, radius) if radius else 0.0
                pos = [sp.pos[0] + ox, sp.pos[1], sp.pos[2] + oz]
                spawner = str(p.get("id") or p.get("name") or "")
                props = {"npc_role": role,
                         # The same uuid every time the map is entered, as
                         # everything authored in it keeps its own.
                         "id": str(uuid.uuid5(SPAWN_ID_NAMESPACE, f"{spawner}#{slot}")),
                         # Remembered by spawner and slot (game/map_memory.py):
                         # killed today, back in about a day.
                         "_spawner": spawner,
                         "_spawn_slot": slot,
                         "_spawner_respawn": p.get("respawn", True) is not False}
                if faction:
                    # Force the whole group onto one team (relationships/combat).
                    props["faction"] = faction
                    props["team"] = faction
                if inventory:
                    # Each member gets its own copy so looting one member's
                    # corpse never empties the rest of the group.
                    props["inventory"] = [dict(it) for it in inventory]
                try:
                    fio.things(self.logic).append(cls(pos=pos, properties=props))
                    made += 1
                except Exception:
                    pass
            p["_spawned"] = True
        if made:
            try:
                fio.rebuild_entity_caches(self.logic)
            except Exception:
                pass
        return made

    @staticmethod
    def _spawn_inventory(spec) -> list:
        """Build a list of item stacks from a spawn point's ``inventory``.

        Accepts either a compact ``"id:qty, id:qty"`` string (``qty`` optional,
        defaulting to 1) or an authored list of ``{"id","qty"}`` shorthands /
        already-built stacks. Ids are expanded through the item DB; unknown ids
        are skipped so a typo can never crash a spawn."""
        if not spec:
            return []
        raw = []
        if isinstance(spec, str):
            for part in spec.split(","):
                part = part.strip()
                if not part:
                    continue
                iid, sep, qty = part.partition(":")
                iid = iid.strip()
                if not iid:
                    continue
                try:
                    qty = int(qty.strip()) if sep else 1
                except ValueError:
                    qty = 1
                raw.append((iid, qty))
        elif isinstance(spec, (list, tuple)):
            for e in spec:
                if isinstance(e, dict) and e.get("name") and e.get("type"):
                    raw.append(dict(e))          # already a full stack
                elif isinstance(e, dict) and e.get("id"):
                    raw.append((e["id"], int(e.get("qty", 1))))
        out = []
        for e in raw:
            if isinstance(e, dict):
                out.append(e)
                continue
            iid, qty = e
            stack = rpg_items.make(iid, qty)
            if stack:                             # unknown id -> skipped
                out.append(stack)
        return out

    def _tick_pickups(self) -> None:
        ppos = self._player_pos()
        if ppos is None:
            return
        for it in self._things_of_type("itempickup"):
            p = it.properties
            if p.get("dead"):
                continue
            radius = float(p.get("pickup_radius", 60.0))
            near = self._dist2d(ppos, it.pos) <= radius
            if p.get("_await_away"):
                # Just dropped: not picked straight back up while the player
                # still stands on it; walking off and back takes it.
                if self._dist2d(ppos, it.pos) > radius * 1.4:
                    p.pop("_await_away", None)
                continue
            if near:
                iid = p.get("item_id", "gold")
                qty = int(p.get("quantity", 1))
                kept = p.get("_stack")
                stack = (dict(kept, qty=qty) if isinstance(kept, dict)
                         else rpg_items.make(iid, qty) or inv.make_item(iid, qty=qty))
                name = stack.get("name", iid)
                if not self.pack_has_room(iid, qty):
                    self._pack_full_note()
                    p["_await_away"] = True   # walk off and back to try again
                    continue
                # Taking an *owned* item is a theft, with everything that
                # follows: witnesses, a report, a bounty, an owner who
                # remembers. Taking an unowned one is just picking it up. One
                # call decides which, so no item needs special handling.
                event = self.director.take(
                    p, self.player_actor, target_thing=self._sim_actor_by_key(
                        sim_own.owner_of(p)),
                    observers=self._sim_observers(), item_id=iid, item_name=name,
                    value=int(stack.get("value", 0) or 0) * max(1, qty),
                    pos=list(it.pos))
                if event is not None and event.kind == "theft":
                    sim_own.mark_stolen(stack, sim_own.owner_of(p),
                                        sim_own.owner_name_of(p))
                    self.notify(f"Stole {name}")
                    self._practise_theft()
                elif iid != rpg_items.GOLD:
                    self.notify(f"Picked up {name}")
                if iid == rpg_items.GOLD:
                    self._credit_found_gold(qty, "Picked up")   # to the purse
                else:
                    inv.add_item(self.game.character.inventory, stack)
                # Let a producer know one of its outstanding yields was taken so
                # it starts making the next one.
                producer = self._sim_producer_of(p)
                if producer is not None:
                    sim_prod.note_collected(producer.properties, 1)
                elif not p.get("respawn"):
                    self.memory.taken(it)       # gone for good from this map
                p["dead"] = True
                p["hidden"] = True
                _journal(it)

    def _tick_spellbooks(self) -> None:
        """Reading a world Spellbook (walking over it) teaches its spell."""
        ppos = self._player_pos()
        if ppos is None:
            return
        c = self.game.character
        for bk in self._things_of_type("spellbook"):
            p = bk.properties
            if p.get("dead"):
                continue
            if self._dist2d(ppos, bk.pos) > float(p.get("pickup_radius", 70.0)):
                continue
            spell_id = str(p.get("spell", "") or "")
            spell = rpg_magic.get(spell_id)
            title = p.get("title") or (spell.name if spell else spell_id)
            if spell is None:
                self.notify("The book's script is unreadable")
            elif not c.can_use_magic():
                self.notify("The arcane script means nothing to a warrior")
            elif spell_id in c.known_spells:
                self.notify(f"You already know {spell.name}")
            else:
                # Flare is now and then Wisp instead (rpg_magic.awarded).
                spell_id = rpg_magic.awarded(spell_id, c.known_spells, self.rng)
                spell = rpg_magic.get(spell_id)
                c.known_spells.append(spell_id)
                if not c.active_spell:
                    c.active_spell = spell_id
                self.notify(f"Learned {spell.name} from {title}")
            # A quest book: the reader carries it off as the quest item.
            quest_item = str(p.get("quest_item", "") or "").strip()
            if quest_item and not inv.has_item(c.inventory, quest_item, 1):
                self.game.pick_up(quest_item, 1)
            if not p.get("respawn"):
                p["dead"] = True
                p["hidden"] = True
                _journal(bk)

    def _tick_triggers(self) -> None:
        ppos = self._player_pos()
        if ppos is None:
            return
        for tr in self._things_of_type("miniwindtrigger"):
            p = tr.properties
            if p.get("_fired") and p.get("once", True):
                continue
            if self._dist2d(ppos, tr.pos) <= float(p.get("trigger_radius", 120.0)):
                flag = str(p.get("set_flag", "")).strip()
                if "=" in flag:
                    k, v = flag.split("=", 1)
                    self.store.set(k.strip(), v.strip())
                quest = str(p.get("start_quest", "")).strip()
                if quest:
                    self.game.start_quest(quest)
                p["_fired"] = True

    # ---- discoverable locations & quest objectives -----------------------
    def _tick_locations(self) -> None:
        """Announce a place the first time the player walks into its marker.

        A *location* Marker (``marker_kind == 'location'``) carries a place name
        and a discovery radius; entering it once shows 'Location X discovered'
        and records ``visited.<location>`` so a quest 'visit' objective can use
        it. Locations also drive the quest compass (nearest active target)."""
        ppos = self._player_pos()
        if ppos is None:
            return
        for mk in self._things_of_type("marker"):
            p = mk.properties
            if str(p.get("marker_kind", "")).lower() != "location":
                continue
            name = str(p.get("place_name") or p.get("name") or "").strip()
            if not name or p.get("_discovered"):
                continue
            if self.store.get(f"visited.{self._slug(name)}", "0") == "1":
                p["_discovered"] = True
                continue
            if self._dist2d(ppos, mk.pos) <= float(p.get("discover_radius", 200.0)):
                p["_discovered"] = True
                self.store.set(f"visited.{self._slug(name)}", "1")
                self.notify(f"{name} discovered", 4.0)
                self.play_ui_sound(DISCOVER_SOUND)
                self.autosave.discovered(name)

    @staticmethod
    def _slug(text) -> str:
        return _slug_text(str(text))

    @staticmethod
    def _thing_id(thing) -> str:
        """The entity's stable UUID (``properties['id']``), or ``''``."""
        p = getattr(thing, "properties", None)
        if isinstance(p, dict) and p.get("id"):
            return str(p.get("id"))
        return str(getattr(thing, "id", "") or "")

    def _wire_quest_givers(self) -> None:
        """Make every quest's giver actually offer that quest in play.

        This is the *easy way to assign a quest to a giver*: a quest names its
        ``giver`` — an NPC's stable **entity id (UUID)**, or its name, display
        name or role — and, at play start, the matching NPC in the scene
        automatically gains a dialogue branch that offers and starts the quest.
        Matching by id is unambiguous (two NPCs can share the name "Guard"), so
        it is preferred where the author picked a specific entity; the readable
        name/role matching still works for hand-written quests. No manual
        dialogue editing is needed — which is what previously left quest givers
        un-talkable and quests impossible to accept. Idempotent (a giver that
        already offers a quest is untouched), so an author who *did* wire
        dialogue by hand keeps their version.
        """
        import game.rpg.quests as _quests
        # Two lookups: by slugged name/display/role, and by exact entity id.
        givers_by_key: Dict[str, list] = {}
        givers_by_id: Dict[str, list] = {}
        for quest in _quests.QUESTS.values():
            g = str(getattr(quest, "giver", "") or "").strip()
            if not g:
                continue
            # The giver string may be an id or a name/role; register it under
            # both so whichever the scene matches resolves the quest.
            givers_by_key.setdefault(self._slug(g), []).append(quest)
            givers_by_id.setdefault(g.lower(), []).append(quest)
        if not givers_by_key and not givers_by_id:
            return
        for npc in self.npcs():
            p = npc.properties
            keys = {self._slug(p.get("name", "")),
                    self._slug(p.get("display_name", "")),
                    self._slug(p.get("npc_role", ""))}
            keys.discard("")
            matches = []
            for key in keys:
                matches.extend(givers_by_key.get(key, []))
            npc_id = self._thing_id(npc).lower()
            if npc_id:
                matches.extend(givers_by_id.get(npc_id, []))
            seen = set()
            for quest in matches:
                if quest.id in seen:
                    continue
                seen.add(quest.id)
                dlg = p.get("dialogue")
                dlg, _changed = _quests.offer_dialogue_branch(
                    dlg if isinstance(dlg, dict) else None,
                    quest.id, quest.name, quest.desc)
                p["dialogue"] = dlg

    def record_talk(self, npc) -> None:
        """Note that the player has spoken with *npc* (for quest 'talk' aims).

        Records the NPC's name, display name and role, and also its entity id,
        so a 'talk' objective whose target was assigned by id (UUID) completes
        the same as one assigned by name."""
        p = getattr(npc, "properties", {}) or {}
        coop = getattr(self, "coop", None)
        if coop is not None:
            coop.party_quests.record("talk", [p.get(k) for k in ("id","name","display_name","npc_role")],
                                     self._thing_id(npc), self.player_id)
        for field in ("name", "display_name", "npc_role"):
            v = str(p.get(field, "") or "").strip()
            if v:
                self.store.set(f"talked.{self._slug(v)}", "1")
        npc_id = self._thing_id(npc)
        if npc_id:
            self.store.set(f"talked.{self._slug(npc_id)}", "1")
        # A 'talk' stage is met by a conversation held while on it, not one
        # from before the quest began.
        for q, st in self._talk_stages_for(npc):
            self.store.set(f"quest.{q.id}.talked.{st.index}", "1")
        # A first introduction warms an NPC to the player a touch (once).
        disp.remember(self.store, getattr(npc, "properties", {}) or {}, "greeted")

    def record_kill(self, target) -> None:
        """Bump per-identity kill counters (for quest 'kill' objectives).

        Also flags a named victim as *killed by the player*, so that when the
        death is reaped into a settlement consequence, the victim's kin can tell
        an honest bandit-slaying apart from a murder at the player's own hand and
        remember the player accordingly (see :meth:`_on_npc_death`)."""
        p = getattr(target, "properties", {}) or {}
        if self.__dict__.get("encounters") is not None:
            self.encounters.kill(target)
        coop = getattr(self, "coop", None)
        if coop is not None:
            coop.party_quests.record("kill", [p.get(k) for k in ("id",) + KILL_FIELDS],
                                     self._thing_id(target), self.player_id)
            return
        for field in KILL_FIELDS:
            v = str(p.get(field, "") or "").strip()
            if not v:
                continue
            key = f"kills.{self._slug(v)}"
            try:
                n = int(self.store.get(key, "0"))
            except (TypeError, ValueError):
                n = 0
            self.store.set(key, n + 1)
        name = str(p.get("name", "") or "").strip()
        if name:
            self.store.set("killed_by_player." + name, "1")

    def _is_named(self, npc, target: str) -> bool:
        """True when *npc* answers to *target* (a slug): its name, display
        name, role or entity id."""
        p = getattr(npc, "properties", {}) or {}
        return bool(target) and target in (
            self._slug(p.get("name", "")), self._slug(p.get("display_name", "")),
            self._slug(p.get("npc_role", "")), self._slug(self._thing_id(npc)))

    def _talk_stages_for(self, npc):
        """``(quest, stage)`` for every active quest whose current stage is
        'talk to *npc*'."""
        log = getattr(getattr(self, "game", None), "quests", None)
        if log is None:
            return []
        out = []
        for q in list(log.active_quests()):
            st = q.stage(log.stage_of(q.id))
            if st is not None and st.condition_kind() == _quests.COND_TALK \
                    and self._is_named(npc, self._slug(st.condition_target())):
                out.append((q, st))
        return out

    def _with_quest_lines(self, tree, npc):
        """*tree* opening with what *npc* has to tell the player for a quest
        on a 'talk to me' stage with a ``say`` line -- a copy; the line's
        tokens read the world (:meth:`_quest_line`)."""
        lines = [self._quest_line(self._stage_say(st, npc), npc)
                 for _q, st in self._talk_stages_for(npc) if st.say]
        if not lines or not isinstance(tree, dict):
            return tree
        start = tree.get("start")
        if start not in (tree.get("nodes") or {}):
            return tree
        import copy
        tree = copy.deepcopy(tree)
        nodes = tree["nodes"]
        key = start
        for i, line in reversed(list(enumerate(lines))):
            node_id = f"_quest_say_{i}"
            nodes[node_id] = {"text": line, "responses": [{"text": "Go on.", "goto": key}]}
            key = node_id
        tree["start"] = key
        return tree

    def _stage_say(self, st, npc) -> str:
        """*st*'s line for *npc*: its ``heard`` line if the death it names
        has reached them (they saw it or were told), else its ``say``."""
        heard = getattr(st, "heard", None)
        if heard and heard.get("death"):
            name = str(heard["death"]).strip().casefold()
            for fact in sim_knowledge.facts(self.store, actor_key(npc)):
                if (fact.get("kind") == "death"
                        and str(fact.get("target_name", "")).strip().casefold() == name):
                    return str(heard["say"])
        return st.say

    def _quest_line(self, text: str, npc) -> str:
        """*text* with its tokens filled from the world as it is now:
        ``{shelf_flour}`` (flour on *npc*'s own shelf), ``{mill_wheat}`` and
        ``{mill_flour}`` (in the working windmill nearest *npc*)."""
        from .windmills import item_stock

        def amount(n, one, many):
            n = max(0, int(n or 0))
            return "no" if n == 0 else f"{n} {one if n == 1 else many} of"

        tokens = {}
        if "{shelf_flour}" in text:
            n = item_stock(npc, "flour")
            tokens["shelf_flour"] = "no flour" if n == 0 else (
                "one sack of flour" if n == 1 else f"{n} sacks of flour")
        if "{mill_wheat}" in text or "{mill_flour}" in text:
            mills = getattr(self, "windmills", None)
            mill = mills.nearest(npc.pos) if mills is not None else None
            wheat = item_stock(mill, "wheat") if mill is not None else 0
            flour = item_stock(mill, "flour") if mill is not None else 0
            tokens["mill_wheat"] = amount(wheat, "measure", "measures")
            tokens["mill_flour"] = amount(flour, "sack", "sacks")
        for k, v in tokens.items():
            text = text.replace("{" + k + "}", v)
        return text

    def _condition_met(self, stage, qid: Optional[str] = None) -> bool:
        """True when *stage*'s completion condition is satisfied right now."""
        kind = stage.condition_kind()
        if kind == _quests.COND_NONE:
            return False
        target = self._slug(stage.condition_target())
        if kind == _quests.COND_ROLL:
            if not qid:
                return False
            saved = self.game.quests.last_roll(qid)
            try:
                saved_stage = int(saved.get("stage", -1)) if saved else -1
            except (TypeError, ValueError):
                return False
            if not saved or saved_stage != self.game.quests.stage_of(qid):
                return False
            result = saved.get("result") or {}
            if str(result.get("dice_notation", "")).strip() != stage.condition_notation():
                return False
            threshold = stage.condition_target_value()
            if threshold is None:
                return bool(result.get("success", False))
            try:
                return int(result.get("roll_result", 0)) >= threshold
            except (TypeError, ValueError):
                return False
        if not target:
            return False
        count = stage.condition_count()
        if kind == _quests.COND_FETCH:
            raw = str(stage.condition_target()).strip()
            return inv.has_item(self.game.character.inventory, raw, count)
        if kind == _quests.COND_TALK:
            if qid:
                key = f"quest.{qid}.talked.{stage.index}"
                return str(self.store.get(key, "")) in ("1", "true")
            return str(self.store.get(f"talked.{target}", "")) in ("1", "true")
        if kind == _quests.COND_VISIT:
            return str(self.store.get(f"visited.{target}", "")) in ("1", "true")
        if kind == _quests.COND_KILL:
            try:
                return int(self.store.get(f"kills.{target}", "0")) >= count
            except (TypeError, ValueError):
                return False
        return False

    def quest_arrow_target(self):
        """World position the quest compass arrow should point at, or None.

        Resolves the *first active quest* to a world position (see
        :meth:`_arrow_destination`). Returns ``(pos, quest_name)`` or ``None``.
        Any active quest yields a destination — the objective when it resolves,
        otherwise the quest giver — so the arrow appears as soon as a quest is
        received and keeps pointing somewhere useful through every stage."""
        active = self.game.quests.active_quests()
        if not active:
            return None
        q = active[0]
        pos = self._arrow_destination(q)
        if pos is None:
            return None
        return (list(pos), q.name)

    def quest_arrow_targets(self):
        """Destinations for the orbiting arrows — one per active quest.

        The player can carry several quests at once; each gets its own arrow
        ringing the head (the HUD colours them apart). Returns a list of
        ``(pos, quest_id, quest_name)`` in the quests' active order, skipping
        any quest whose current stage resolves to no world position. The
        stable ``quest_id`` lets the HUD assign each quest a consistent
        colour regardless of how many are active.

        When the player has pinned one quest as *tracked* (see
        :meth:`set_tracked_quest`), only that quest's arrow is returned, so the
        other quests' arrows are hidden — unless the tracked quest is no longer
        active, in which case all active quests' arrows show again."""
        import time as _time
        now = _time.monotonic()
        active = self.game.quests.active_quests()
        tracked = self.tracked_quest_id()
        log = self.game.quests
        key = (tracked, tuple((q.id, log.stage_of(q.id)) for q in active))
        memo = getattr(self, "_arrow_memo", None)
        if (memo is not None and memo[2] == key
                and now - memo[0] < QUEST_LOOKUP_SECONDS):
            return list(memo[1])
        if tracked:
            focused = [q for q in active if q.id == tracked]
            if focused:
                active = focused
        out = []
        for q in active:
            pos = self._arrow_destination(q)
            if pos is not None:
                out.append((list(pos), q.id, q.name))
        # The HUD, the map and the quest panel ask every frame; where a quest
        # points cannot change faster than the things in it walk.
        self._arrow_memo = (now, out, key)
        return list(out)

    def tracked_quest_id(self) -> str:
        """The quest id the player pinned as active (only its arrow shows), or
        ``''`` when none is pinned (every active quest shows its arrow)."""
        try:
            v = self.store.get("quest.tracked", "")
        except Exception:
            v = ""
        return "" if v in (None, "", "false") else str(v)

    def set_tracked_quest(self, qid) -> str:
        """Pin *qid* as the tracked quest so only its arrow shows. Passing a
        falsy id — or the id that is already tracked — clears the pin, so every
        active quest's arrow shows again. Returns the new tracked id (``''``
        when cleared)."""
        qid = str(qid or "")
        new = "" if (not qid or qid == self.tracked_quest_id()) else qid
        try:
            self.store.set("quest.tracked", new)
        except Exception:
            pass
        return new

    # -------------------------------------------------------------- waypoint
    # The one place the player has marked on the map (a click on it): an
    # orange arrow rings the head pointing there until it is reached, cleared
    # (a click on it again) or moved (a click elsewhere). Kept on the
    # character (Character.waypoint), so it is saved with the game.
    def waypoint(self):
        """The map waypoint as ``(x, z)`` in world units, or None."""
        here = getattr(getattr(self.game, "character", None), "waypoint", None)
        return (float(here[0]), float(here[1])) if here else None

    def set_waypoint(self, x, z) -> None:
        """Put the waypoint at world ``(x, z)``: the only one, so any other
        goes."""
        self.game.character.waypoint = [float(x), float(z)]

    def clear_waypoint(self) -> None:
        self.game.character.waypoint = None

    def toggle_waypoint(self, x, z, pick=0.0):
        """A click on the map at world ``(x, z)``: on (within *pick* world
        units of) the waypoint, it is taken away; anywhere else the waypoint
        moves there. Returns the waypoint now, or None."""
        here = self.waypoint()
        if here is not None and math.hypot(here[0] - float(x), here[1] - float(z)) <= float(pick):
            self.clear_waypoint()
            return None
        self.set_waypoint(x, z)
        return self.waypoint()

    def _check_waypoint(self) -> None:
        """Reached: the waypoint is cleared, and the player told."""
        here = self.waypoint()
        ppos = self._player_pos() if here is not None else None
        if ppos is None:
            return
        if math.hypot(here[0] - ppos[0], here[1] - ppos[2]) <= WAYPOINT_REACHED:
            self.clear_waypoint()
            self.notify("Waypoint reached", 2.0)

    def _arrow_destination(self, q):
        """Best-effort world position for *q*'s current stage, for the arrow.

        Priority: the stage's machine-readable objective (kill/fetch/visit/talk,
        via :meth:`_objective_world_pos`); then the stage's navigational
        ``waypoint`` hint; then the quest giver. Purely navigational — it never
        advances the quest, so a stage with no condition (e.g. "clear the mill",
        "return to the giver") still gets an arrow without changing progression.
        """
        pos = self._objective_world_pos(q)
        if pos is not None:
            return pos
        st = q.stage(self.game.quests.stage_of(q.id))
        wp = getattr(st, "waypoint", "") if st is not None else ""
        if wp:
            pos = self._resolve_world_target(wp)
            if pos is not None:
                return pos
        if getattr(q, "giver", ""):
            pos = self._resolve_world_target(q.giver)
            if pos is not None:
                return pos
        return None

    def _resolve_world_target(self, name):
        """World position of the nearest live thing matching *name*, or None.

        Matches *name* (slugged) against a marker place/name, an NPC
        name/display_name/role, a monster type, an item-pickup id or a thing id
        — so one call resolves quest givers, foes, visit markers and fetch
        items. Prefers the closest match to the player."""
        target = self._slug(name)
        if not target:
            return None
        ppos = self._player_pos()
        best, best_pos = None, None
        living = getattr(self, "living", None)
        if living is not None:
            # Someone on the roads (a gang leader with a price on his head)
            # is somewhere even while he is only a journey on the board.
            far = living.locate(target)
            if far is not None and ppos is not None:
                best, best_pos = self._dist2d(ppos, far), list(far)
        seen = set()
        for t, _field in self._name_index().get(target, ()):
            if id(t) in seen:
                continue
            seen.add(id(t))
            p = getattr(t, "properties", {}) or {}
            if p.get("dead"):
                continue
            pos = getattr(t, "pos", None)
            if pos is None:
                continue
            if ppos is None:
                return list(pos)
            d = self._dist2d(ppos, pos)
            if best is None or d < best:
                best, best_pos = d, list(pos)
        return best_pos

    def _objective_world_pos(self, q):
        """World position of *q*'s current-stage objective, or None.

        Resolves the objective to the named location marker (visit), the named
        NPC (talk), the nearest matching foe (kill) or the nearest matching item
        pickup (fetch). ``roll``/``none`` objectives have no world target."""
        log = self.game.quests
        st = q.stage(log.stage_of(q.id))
        if st is None:
            return None
        kind = st.condition_kind()
        target = self._slug(st.condition_target())
        if kind == _quests.COND_NONE and not st.finishes:
            # A stage with no condition is advanced in conversation with the
            # quest's giver ("Return to Aldric"): the arrow points at them,
            # however far away they are.
            kind, target = _quests.COND_TALK, self._slug(getattr(q, "giver", ""))
        if kind == _quests.COND_NONE or not target:
            return None
        pos = None
        if kind == _quests.COND_VISIT:
            for mk in self._things_of_type("marker"):
                nm = mk.properties.get("place_name") or mk.properties.get("name") or ""
                if self._slug(nm) == target:
                    pos = mk.pos
                    break
        elif kind == _quests.COND_TALK:
            for npc in self.npcs():
                p = npc.properties
                if target in (self._slug(p.get("name", "")),
                              self._slug(p.get("display_name", "")),
                              self._slug(p.get("npc_role", "")),
                              self._slug(self._thing_id(npc))):
                    pos = npc.pos
                    break
        elif kind == _quests.COND_KILL:
            pos = self._nearest_matching_pos(target)
        elif kind == _quests.COND_FETCH:
            raw = self._slug(st.condition_target())
            best = None
            ppos = self._player_pos()
            # A pickup of the item, or a book that hands it over when read.
            sources = [(it, it.properties.get("item_id", ""))
                       for it in self._things_of_type("itempickup")]
            sources += [(bk, bk.properties.get("quest_item", ""))
                        for bk in self._things_of_type("spellbook")]
            for it, item_id in sources:
                if it.properties.get("dead"):
                    continue
                if self._slug(item_id) == raw:
                    if ppos is None:
                        pos = it.pos
                        break
                    d = self._dist2d(ppos, it.pos)
                    if best is None or d < best:
                        best, pos = d, it.pos
        return list(pos) if pos is not None else None

    def quest_guidance(self, q=None):
        """A plain-language summary of how to complete a quest's current stage.

        Used by the quest panel (Q) and the on-screen quest arrow so the player
        can see *what* to do, *how far* the objective is and *which way* to go.
        Defaults to the first active quest. Returns a dict, or ``None`` when
        there is no active quest::

            {"quest": Quest, "name", "objective", "detail",
             "action",           # short imperative, e.g. "Defeat 5 wolves"
             "progress",         # "2 / 5" or "" when not countable
             "target_pos",       # [x,y,z] or None (roll/return objectives)
             "distance",         # world units to target, or None
             "complete": bool}
        """
        log = self.game.quests
        if q is None:
            active = log.active_quests()
            if not active:
                return None
            q = active[0]
        st = q.stage(log.stage_of(q.id))
        objective = st.objective if st else ""
        detail = st.journal if st else q.desc
        complete = log.is_complete(q.id)
        action, progress = self._objective_action(st) if st else ("", "")
        target_pos = None if complete else self._objective_pos_memo(q, log.stage_of(q.id))
        distance = None
        if target_pos is not None:
            ppos = self._player_pos()
            if ppos is not None:
                distance = self._dist2d(ppos, target_pos)
        return {
            "quest": q,
            "name": q.name,
            "objective": objective,
            "detail": detail,
            "action": action,
            "progress": progress,
            "target_pos": target_pos,
            "distance": distance,
            "complete": complete,
        }

    def _objective_pos_memo(self, q, stage):
        """:meth:`_objective_world_pos`, reused for :data:`QUEST_LOOKUP_SECONDS`
        per quest and stage (the HUD and the quest panel ask every frame)."""
        import time as _time
        now = _time.monotonic()
        memo = self.__dict__.setdefault("_objective_memo", {})
        key = (q.id, stage)
        got = memo.get(key)
        if got is not None and now - got[0] < QUEST_LOOKUP_SECONDS:
            return got[1]
        pos = self._objective_world_pos(q)
        if len(memo) > 64:
            memo.clear()
        memo[key] = (now, pos)
        return pos

    def _objective_action(self, st):
        """Build a short imperative + progress string from a stage's condition.

        Falls back to the authored objective text for objectives with no
        machine-readable condition (roll checks, or 'return to giver' stages)."""
        kind = st.condition_kind()
        target = st.condition_target()
        tslug = self._slug(target)
        count = st.condition_count()
        name = self._objective_target_name(kind, tslug, target)
        if kind == _quests.COND_KILL:
            have = self._safe_int(self.store.get(f"kills.{tslug}", "0"))
            plural = name if count == 1 else self._pluralise(name)
            return (f"Defeat {count} {plural}", f"{min(have, count)} / {count}")
        if kind == _quests.COND_FETCH:
            import game.rpg.inventory as inv
            have = inv.quantity(self.game.character.inventory, target)
            return (f"Gather {count}× {name}", f"{min(have, count)} / {count}")
        if kind == _quests.COND_TALK:
            return (f"Speak with {name}", "")
        if kind == _quests.COND_VISIT:
            return (f"Travel to {name}", "")
        if kind == _quests.COND_ROLL:
            note = st.condition_notation()
            thr = st.condition_target_value()
            tail = f" (need {thr}+)" if thr is not None else ""
            return (f"Pass a {note} check{tail}", "")
        # No structured condition — lean on the authored objective line.
        return (st.objective or "Return to the quest giver", "")

    def _objective_target_name(self, kind, tslug, raw):
        """Best display name for an objective target (NPC/marker/foe/item)."""
        if kind in (_quests.COND_TALK, _quests.COND_KILL):
            for t in fio.things(self.logic):
                p = getattr(t, "properties", {}) or {}
                if tslug in (self._slug(p.get("name", "")),
                             self._slug(p.get("display_name", "")),
                             self._slug(p.get("npc_role", "")),
                             self._slug(p.get("monster_type", ""))):
                    return (p.get("display_name") or p.get("name")
                            or p.get("npc_role") or p.get("monster_type")
                            or str(raw))
        if kind == _quests.COND_VISIT:
            for mk in self._things_of_type("marker"):
                nm = mk.properties.get("place_name") or mk.properties.get("name") or ""
                if self._slug(nm) == tslug:
                    return nm
        if kind == _quests.COND_FETCH:
            import game.rpg.items as rpg_items
            item = rpg_items.get(str(raw).strip())
            if item is not None and item.name:
                return item.name
        # Fall back to a de-slugged, title-cased version of the raw target.
        return str(raw).replace("_", " ").strip() or "the objective"

    @staticmethod
    def _pluralise(word):
        w = str(word)
        if not w:
            return w
        if w.endswith(("s", "x", "z", "ch", "sh")):
            return w + "es"
        if w.endswith("y") and len(w) > 1 and w[-2] not in "aeiou":
            return w[:-1] + "ies"
        return w + "s"

    @staticmethod
    def _safe_int(v, default=0):
        try:
            return int(v)
        except (TypeError, ValueError):
            return default

    #: Fields a quest target may be named by, and the subset that names an
    #: actor for a 'kill' objective.
    _NAME_FIELDS = ("name", "display_name", "npc_role", "monster_type",
                    "item_id", "place_name", "faction")
    _ACTOR_FIELDS = KILL_FIELDS

    def _name_index(self):
        """slug -> [(thing, field)] for every thing in the scene.

        Quest arrows, the quest panel and the map ask "where is the nearest
        wolf / Elowen / the Old Mill?" every frame. Answering that by walking
        and re-slugging the whole world (over a thousand things on the shipped
        map) cost several milliseconds per ask, several times a frame --
        the stutter felt as soon as a far-off quest became the tracked one.
        The index is rebuilt only when the scene's thing list changes (the
        same ``(id, len)`` token the type index uses), so a lookup visits only
        the handful of things that actually carry the name.
        """
        things = fio.things(self.logic)
        token = (id(things), len(things))
        cached = getattr(self, "_name_index_cache", None)
        if cached is not None and cached[0] == token:
            return cached[1]
        index: Dict[str, list] = {}
        slug = self._slug
        # Slugs per thing are kept between rebuilds, keyed by the raw values
        # they came from, so a rebuild after a torch light comes or goes only
        # slugs what actually changed.
        known = self.__dict__.setdefault("_name_slugs", {})
        fresh = {}
        fields = self._NAME_FIELDS
        for t in list(things):
            p = getattr(t, "properties", None)
            if not isinstance(p, dict):
                continue
            raw = tuple(p.get(f) for f in fields) + (p.get("id"),)
            got = known.get(id(t))
            if got is None or got[0] != raw:
                pairs = [(slug(v), f) for v, f in zip(raw, fields + ("id",)) if v]
                got = (raw, pairs)
            fresh[id(t)] = got
            for key, field in got[1]:
                index.setdefault(key, []).append((t, field))
        self._name_slugs = fresh
        self._name_index_cache = (token, index)
        return index

    def _nearest_matching_pos(self, target_slug):
        """Nearest alive actor whose type/role/name matches *target_slug*."""
        ppos = self._player_pos()
        best, best_pos = None, None
        seen = set()
        for t, field in self._name_index().get(target_slug, ()):
            if field not in self._ACTOR_FIELDS or id(t) in seen:
                continue
            seen.add(id(t))
            p = t.properties
            if p.get("dead"):
                continue
            ttype = str(p.get("type", "")).replace("_", "").lower()
            if ttype not in ("npc", "creature", "monster"):
                continue
            if ppos is None:
                return list(t.pos)
            d = self._dist2d(ppos, t.pos)
            if best is None or d < best:
                best, best_pos = d, list(t.pos)
        return best_pos

    def _next_stage_index(self, q, cur: int):
        """The index of the stage after *cur*, or None if *cur* is the last."""
        for s in sorted(q.stages, key=lambda s: s.index):
            if s.index > cur:
                return s.index
        return None

    def _tick_quests(self) -> None:
        """Auto-advance any active quest whose current stage's condition is met.

        Meeting a stage's condition moves the quest to the next stage; if that
        stage (or the current one, when it is the last) *finishes* the quest,
        rewards are granted through the game so gold/items/rep are paid out."""
        coop = getattr(self, "coop", None)
        if coop is not None:
            coop.party_quests.tick()
            return
        log = self.game.quests
        for q in list(log.active_quests()):
            cur = log.stage_of(q.id)
            st = q.stage(cur)
            if st is None or st.condition_kind() == _quests.COND_NONE:
                continue
            if not self._condition_met(st, q.id):
                continue
            nxt = self._next_stage_index(q, cur)
            nxt_stage = q.stage(nxt) if nxt is not None else None
            finishing = (nxt is None) or (nxt_stage is not None and nxt_stage.finishes) \
                or st.finishes
            if finishing:
                # Grant rewards while still active, then move the journal pointer.
                self.game.complete_quest(q.id)
                if nxt is not None:
                    log.set_stage(q.id, nxt)
                self.notify(f"Quest complete: {q.name}", 5.0)
                self._quest_completed(q)
            elif nxt is not None:
                log.set_stage(q.id, nxt)
                obj = log.current_objective(q.id)
                self.notify(f"{q.name}: {obj}" if obj else f"{q.name} updated", 4.0)
                self._stage_begun(q)

    @property
    def selected_dice_type(self) -> str:
        """Return the die type selected for the next keyboard roll."""
        return DICE_TYPES[self.dice_type_index]

    def cycle_dice_type(self) -> str:
        """Advance the keyboard dice selector and announce the new die type."""
        self.dice_type_index = (self.dice_type_index + 1) % len(DICE_TYPES)
        selected = self.selected_dice_type
        self.notify(f"Selected {selected}", 1.5)
        return selected

    def request_roll(self, dice_notation: str, target: Optional[int] = None,
                     event: str = "gameplay", context: Optional[Dict] = None) -> Dict:
        """Request a gameplay roll from the session's shared dice service."""
        return self.game.roll_for_event(dice_notation, target=target,
                                         event=event, context=context)

    def roll_dice(self, dice_notation: Optional[str] = None) -> Dict:
        """Roll dice and show them in the player's roll box."""
        notation = dice_notation or f"1{self.selected_dice_type}"
        result = self.game.roll_dice(notation)
        self.dice_animation = self._own_roll_box(result)
        return result

    def _tick_dice_animation(self, delta: float) -> None:
        """Advance and expire the transient dice presentation."""
        boxes = self.__dict__.get("roll_boxes") or {}
        for key, box in list(boxes.items()):
            box["elapsed"] += max(0.0, float(delta))
            if box["elapsed"] >= box["duration"]:
                del boxes[key]
        self._show_search()
        if self.dice_animation is not None:
            self.dice_animation["elapsed"] += max(0.0, float(delta))
            if self.dice_animation["elapsed"] >= self.dice_animation["duration"]:
                self.dice_animation = None
        queued = self.__dict__.get("_queued_roll")
        if queued is not None and (self.dice_animation is None
                                   or self.dice_animation["elapsed"] >= QUEUED_ROLL_AFTER):
            self._queued_roll = None
            self._show_own_box(queued)

    def escape_closes_modal(self) -> bool:
        """Would Escape close whatever the game currently has on screen?

        The host (the editor's play mode) asks this before handing Escape to the
        plugin. A conversation and most screens close on Escape, so the key
        belongs to the game. Character creation and the level-up screen do not
        (see :data:`ESCAPE_LOCKED_SCREENS`) — giving them the key would swallow
        it silently and leave the player with no way to stop play mode.
        """
        if self.dialogue is not None or getattr(self, "spell_aiming", False):
            return True                # Escape stops aiming a spell
        if self.open_screen is None:
            return False
        return self.open_screen not in ESCAPE_LOCKED_SCREENS

    def modal_input_active(self) -> bool:
        """Whether MiniWind currently owns keyboard input for a modal UI.

        Fio uses this capability to leave number keys available to dialogue
        choices and screens instead of treating them as engine shortcuts.
        The engine does not need to know MiniWind's screen names.
        """
        return bool(
            self.needs_char_creation
            or self.open_screen is not None
            or self.dialogue is not None
        )

    def tick_ui(self, delta: float) -> None:
        """Age only the transient HUD (toasts/floaters) while the world is paused
        (a menu or character creation is open). No clock, NPC or combat sim.
        A roll made there (talking someone round) is still told once its die
        lands."""
        self._announce_skill_raises()
        self._run_reveals()
        self._age_lists(delta)
        self._check_pack()          # a satchel sold over the counter
        self._update_slow_time()

    def _update_encumbrance(self) -> None:
        """Your pace: Speed sets it (Character.move_speed_factor), and
        carrying more than you can bear slows you to a third of that. The
        game says so -- once when it happens, again every few seconds while
        you stay overloaded, and once more when you are free of it."""
        c = getattr(getattr(self, "game", None), "character", None)
        player = fio.player(self.logic)
        if c is None or player is None:
            return
        try:
            heavy = bool(c.is_overencumbered)
        except Exception:
            heavy = False
        try:
            pace = float(c.move_speed_factor)
        except Exception:
            pace = 1.0
        player.move_speed_scale = pace * (ENCUMBERED_SPEED if heavy else 1.0)
        was = getattr(self, "_encumbered", False)
        now = self.clock.day * 24.0 + self.clock.hour
        if heavy and (not was or now - getattr(self, "_encumbered_told", -99.0) > 0.08):
            self.notify("You are encumbered!", 2.5)
            self._encumbered_told = now
        elif was and not heavy:
            self.notify("You can move freely again.", 2.0)
        self._encumbered = heavy

    def _update_visibility(self) -> None:
        """How near a sleeping monster must be to see the player and wake:
        the engine's sight range times the same stealth factor witnesses and
        guards use (sneaking, and the Sneak skill)."""
        player = fio.player(self.logic)
        if player is None:
            return
        try:
            player.visibility_scale = sim_perception.stealth_factor(
                self.player_actor.properties)
        except Exception:
            player.visibility_scale = 1.0

    def _announce_skill_raises(self) -> None:
        """Toast each skill that rose through use ("Offensive increased to
        12"), so learning by doing is something the player sees happen, and
        say so when the rises have earned a level."""
        c = getattr(getattr(self, "game", None), "character", None)
        pop = getattr(c, "pop_skill_raises", None)
        if pop is None:
            return
        raised = pop()
        if not raised:
            return
        import game.rpg.skills as _sk
        for skill_id, value in raised[-3:]:
            sd = _sk.SKILLS.get(skill_id)
            label = sd.label if sd is not None else str(skill_id).replace("_", " ").title()
            self.notify(f"{label} increased to {value}", 3.5)
            self.game.message(f"Your {label} skill increased to {value}.")
        if c.can_level_up and not getattr(self, "_level_up_announced", False):
            self._level_up_announced = True
            self.notify("You feel more experienced. Press L to level up.", 6.0)
        elif not c.can_level_up:
            self._level_up_announced = False

    # -- Slow Time --------------------------------------------------------------
    def slow_time_record(self):
        """This world's one Slow Time record (game/slow_time.py), shared by
        every session on the world: the root's and each co-op player's."""
        return slow_time_mod.registry(self.logic)

    def slow_time(self, level, caster=None) -> float:
        """Slow Time cast by *caster* (this session's own player when None)
        at *level* (game/slow_time.py has the rule): for
        :func:`slow_time_seconds` (real seconds) the world runs at
        :data:`SLOW_TIME_SCALE` -- once, however many cast it -- and the
        caster's own clock at the speed it ran before, so they move twice as
        fast as the world round them until their own spell ends. Each caster
        wears a violet fisheye bubble (:meth:`slow_time_lenses`) and gives off
        a flickering violet light meanwhile, and the screen's edges take a
        violet tint while any lasts.

        Cast again by the same caster it lasts the longer of the two; cast by
        someone else meanwhile, both are exempt, each for their own spell, and
        the world stays slow until the last one ends. Returns how long the
        caster's own spell now lasts."""
        import time as _time
        now = _time.monotonic()
        record = self.slow_time_record()
        me = fio.player(self.logic)
        if caster is None:
            caster = me
        if record.remote:
            # A network client's record is the host's: the host casts it.
            return record.left(caster, now)
        mine = caster is me
        cast = record.cast(caster, level, owner=self if mine else None, player=mine, now=now)
        self.play_ui_sound(SLOW_TIME_SOUND)
        self.notify("Time slows…", 2.0)
        self._update_slow_time_lights()
        return cast.until - now

    def slow_time_caster(self):
        """Who cast the newest Slow Time running now (a player's body, or an
        NPC or creature), or None."""
        casters = self.slow_time_record().casters()
        return casters[-1] if casters else None

    def slow_time_casters(self) -> list:
        """Everyone whose Slow Time is running now, oldest cast first."""
        return self.slow_time_record().casters()

    def slow_time_left(self, caster=None) -> float:
        """Real seconds of Slow Time left: until the last spell ends, or
        (given) of *caster*'s own (0: none)."""
        return self.slow_time_record().left(caster)

    def slow_time_tint(self) -> float:
        """How strong the screen's violet edge and the greyscale are now
        (0..1): fading in from the first cast, held, fading out to the end of
        the last. Each caster's bubble and light fade with their own spell."""
        return self.slow_time_record().tint()

    def _update_slow_time(self) -> None:
        """While any Slow Time lasts: hold the world slowed and each caster
        not, and carry each caster's light with them. A spell ends when its
        seconds are up, or its caster falls; when the last ends the world runs
        as before."""
        record = self.slow_time_record()
        if not record.casts:
            return
        ended = record.update()
        self._put_out_slow_time_lights(ended)
        self._update_slow_time_lights()

    def end_slow_time(self) -> None:
        """Every Slow Time is over (the map is left): the world runs at its
        own speed, every caster's clock is back in step, and their lights go
        out."""
        self._put_out_slow_time_lights(self.slow_time_record().end_all())

    def _put_out_slow_time_lights(self, casts) -> None:
        dropped = False
        for cast in casts:
            light, cast.light = cast.light, None
            if light is not None:
                self._drop_light(light)
                dropped = True
        if dropped:
            self._rebuild_entity_caches()

    def _slow_time_centre(self, cast):
        """The middle of the caster's body (world units), or None."""
        pos = getattr(cast.caster, "pos", None)
        if pos is None:
            return None
        x, y, z = float(pos[0]), float(pos[1]), float(pos[2])
        if cast.player:
            return (x, y + SLOW_TIME_CASTER_HEIGHT * 0.5, z)   # a player's origin: its feet
        return (x, y, z)                                       # an actor's: mid-sprite

    @staticmethod
    def _slow_time_height(cast) -> float:
        props = getattr(cast.caster, "properties", None)
        if isinstance(props, dict) and not cast.player:
            try:
                return float(props.get("sprite_height") or SLOW_TIME_CASTER_HEIGHT)
            except (TypeError, ValueError):
                pass
        return SLOW_TIME_CASTER_HEIGHT

    def _update_slow_time_lights(self) -> None:
        """Each caster's violet light: it hangs over them wherever they go,
        flickers (:func:`slow_time_flicker`) and fades in and out with their
        own spell. The authority's lights are world entities, so a network
        client sees them as it sees every other light; its replica record
        makes none of its own."""
        record = self.slow_time_record()
        if record.remote:
            return
        import time as _time
        now = _time.monotonic()
        flicker = slow_time_flicker(now)
        added = False
        for cast in record.casts:
            centre = self._slow_time_centre(cast)
            if centre is None:
                continue
            feet_y = centre[1] - self._slow_time_height(cast) * 0.5
            at = (centre[0], feet_y + SLOW_TIME_LIGHT_HEIGHT, centre[2])
            intensity = SLOW_TIME_LIGHT_INTENSITY * cast.envelope(now) * flicker
            radius = SLOW_TIME_LIGHT_RADIUS * (0.94 + 0.06 * flicker)
            light = cast.light
            if light is None:
                light = self._make_light(at, {
                    "colour": list(SLOW_TIME_COLOUR), "intensity": intensity,
                    "radius": radius, "state": "on", "casts_shadows": False,
                    "hidden_in_game": False, "_slow_time": True})
                if light is None:
                    continue
                try:
                    fio.things(self.logic).append(light)
                except Exception:
                    continue
                cast.light = light
                added = True
                continue
            lp = light.pos
            if (lp[0], lp[1], lp[2]) != at:
                light.pos = list(at)          # assigned, so the renderer hears of it
            light.properties["intensity"] = intensity
            light.properties["radius"] = radius
            _journal(light)
        if added:
            self._rebuild_entity_caches()

    def slow_time_light(self):
        """The newest caster's light while Slow Time lasts, or None."""
        lights = self.slow_time_lights()
        return lights[-1] if lights else None

    def slow_time_lights(self) -> list:
        """Every caster's light while their Slow Time lasts."""
        return [c.light for c in self.slow_time_record().casts if c.light is not None]

    def slow_time_lenses(self):
        """Every caster's fisheye bubble as a lens for the GL pass
        (:func:`game.ui.magic_gl.draw_lenses`): ``[(x, y, z, strength,
        radius, rim, colour, shimmer, fill)]``, one per caster whose spell is
        running, or ``[]`` when none is. Everyone sees every bubble. Each
        radius is its caster's height times :data:`SLOW_TIME_BUBBLE_SCALE`,
        gently pulsing larger and smaller (:data:`SLOW_TIME_BUBBLE_PULSE`);
        each swells in and out with its caster's own spell."""
        record = self.slow_time_record()
        if not record.casts:
            return []
        import time as _time
        now = _time.monotonic()
        wave = math.sin(now * math.tau * SLOW_TIME_BUBBLE_PULSE_HZ)
        breathe = 1.0 + SLOW_TIME_BUBBLE_PULSE * wave        # gently larger, smaller
        lens = SLOW_TIME_BUBBLE_LENS * (1.0 + 0.5 * SLOW_TIME_BUBBLE_PULSE * wave)
        colour = tuple(c / 255.0 for c in SLOW_TIME_COLOUR)
        out = []
        for cast in record.casts:
            env = cast.envelope(now)
            centre = self._slow_time_centre(cast) if env > 0.0 else None
            if centre is None:
                continue
            radius = self._slow_time_height(cast) * SLOW_TIME_BUBBLE_SCALE * breathe
            radius *= 0.6 + 0.4 * env                  # it swells out as it fades in
            out.append((centre[0], centre[1], centre[2], lens * env, radius,
                        SLOW_TIME_BUBBLE_RIM, colour, SLOW_TIME_BUBBLE_SHIMMER,
                        SLOW_TIME_BUBBLE_FILL * env))
        return out

    def played_cutscenes(self):
        """The ids of the "play once" cutscenes this save has seen play."""
        try:
            played = json.loads(self.store.get("cutscenes_played", "") or "[]")
        except (TypeError, ValueError):
            return set()
        return {str(cid) for cid in played} if isinstance(played, list) else set()

    def remember_cutscene(self, cutscene_id) -> None:
        """A "play once" cutscene played: remembered with the save."""
        if not cutscene_id:
            return
        played = self.played_cutscenes()
        played.add(str(cutscene_id))
        self.store.set("cutscenes_played", json.dumps(sorted(played)))

    def cutscene_tick(self, delta) -> None:
        """A cutscene battle's tick (Fio's ``cutscene.tick``): the game's
        combat runs -- bows draw and loose, spells and fires burn, blood
        lands, words float -- but not its world: no clock, schedules or
        player, all held while the cutscene plays."""
        self._run_reveals()
        self._age_lists(delta)
        self._update_slow_time()
        self.archery.update(delta)
        self.held.update()
        self.burning.update(delta)
        self._update_bolt_lights(delta)
        self.stuck_arrows.update()
        if self.arrows_in_flight and not fio.projectile_count(self.logic):
            self.arrows_in_flight = ()
            self._arrow_tags.clear()
        # Those a rule sent fleeing run for refuge on the game's own legs.
        for actor in list((self.__dict__.get("_cutscene_fleeing") or {}).values()):
            if actor.properties.get("dead"):
                self._cutscene_fleeing.pop(id(actor), None)
                continue
            self._move(actor, delta)

    def _age_lists(self, delta):
        for n in self.notifications:
            n["t"] -= delta
        self.notifications = [n for n in self.notifications if n["t"] > 0]
        for f in self.floaters:
            f["t"] -= delta
            f["y"] -= 30 * delta
        self.floaters = [f for f in self.floaters if f["t"] > 0]
        # Blood lands, and what has settled is stamped into the ground.
        self.gore.update()
        self.crab_frenzy.update(self, delta)
        for r in self.roll_log:
            r["t"] -= delta
        self.roll_log = [r for r in self.roll_log if r["t"] > 0]
        self._tick_dice_animation(delta)

    # ------------------------------------------------------------ fast travel
    def _location_markers(self):
        """``{place name: marker}`` for every named location in this map."""
        out = {}
        for m in self._markers_of_kind("location"):
            name = str(m.properties.get("place_name") or "").strip()
            if name and name not in out:
                out[name] = m
        return out

    def _travel_hours(self, x, z) -> float:
        """Game hours a walk from the player to (x, z) takes: along the roads
        where they help, at walking pace, on the game's own clock."""
        ppos = self._player_pos()
        if ppos is None:
            return 0.0
        distance = math.hypot(x - ppos[0], z - ppos[2]) * 1.25
        graph = getattr(self, "_road_graph", None)
        if graph is not None:
            try:
                route = graph.plan((ppos[0], ppos[2]), (x, z))
            except Exception:
                route = None
            if route:
                points = [(ppos[0], ppos[2]), *route, (x, z)]
                distance = sum(math.hypot(b[0] - a[0], b[1] - a[1])
                               for a, b in zip(points, points[1:]))
        return distance / FAST_TRAVEL_PACE * float(self.clock.hours_per_second)

    def fast_travel_check(self, name):
        """``(may_travel, what_to_tell_the_player)`` for travelling to the
        place called *name*: only somewhere already discovered."""
        if getattr(self, "coop", None) is not None:
            return False, "A party travels together, on foot."
        marker = self._location_markers().get(str(name))
        if marker is None:
            return False, "There is no such place on this map."
        if not marker.properties.get("_discovered"):
            return False, "You haven't discovered that location yet."
        c = self.game.character
        if c.is_dead:
            return False, "You cannot travel now."
        ppos = self._player_pos()
        if ppos is None:
            return False, "You cannot travel now."
        if math.hypot(marker.pos[0] - ppos[0], marker.pos[2] - ppos[2]) < FAST_TRAVEL_NEAR:
            return False, f"You are already at {name}."
        if self.storming():
            from .weather import NO_TRAVEL_TEXT
            return False, NO_TRAVEL_TEXT
        if self._arrest_state or int(c.bounty or 0) and self._arrest_pursuers:
            return False, "You cannot fast travel while the watch is after you."
        if c.is_overencumbered:
            return False, "You cannot fast travel while carrying too much."
        if self.hostile_near(FAST_TRAVEL_DANGER):
            return False, "You cannot fast travel with enemies nearby."
        hours = self._travel_hours(marker.pos[0], marker.pos[2])
        return True, f"Fast travel to {name}? {_hours_text(hours)} on the road."

    def hostile_near(self, radius) -> bool:
        """Whether a living hostile actor stands within *radius* of the player
        (Big World's parked actors are not there to be feared)."""
        ppos = self._player_pos()
        if ppos is None:
            return False
        for t in list(self._things_of_type("creature")) + list(self._things_of_type("npc")):
            p = t.properties
            if (p.get("dead") or p.get("hidden") or "_bw_parked_hidden" in p
                    or str(p.get("aggression")) != "hostile"):
                continue
            if math.hypot(t.pos[0] - ppos[0], t.pos[2] - ppos[2]) < radius:
                return True
        return False

    def fast_travel(self, name) -> bool:
        """Travel to the discovered place called *name*: arrive there with the
        hours of the journey gone (the world's clock, the mills and the
        settlements catch up as they do after a night in the gaol), followers
        beside you. The arrival cover hides the ground streaming in."""
        ok, text = self.fast_travel_check(name)
        if not ok:
            self.notify(text, 4.0)
            return False
        marker = self._location_markers()[str(name)]
        hours = self._travel_hours(marker.pos[0], marker.pos[2])
        spot = self._open_spot_near(marker.pos[0], marker.pos[2])
        ground = fio.ground_height(self.logic, spot[0], spot[1])
        y = (ground if ground is not None else float(marker.pos[1])) + 60.0
        self.teleport_player([spot[0], y, spot[1]])
        followers = [t for t in self._things_of_type("npc")
                     if t.properties.get("follow_player") and not t.properties.get("dead")]
        for i, t in enumerate(followers):
            a = 2.0 * math.pi * i / max(1, len(followers))
            t.pos = [spot[0] + math.cos(a) * 120.0, y, spot[1] + math.sin(a) * 120.0]
            t.properties.pop("_dest", None)
        total = self.clock.hour + hours
        self.clock.set_time(total % 24, self.clock.day + int(total // 24))
        self._sim_last_hour = float(self.clock.hour)
        passed = _hours_text(hours)
        verb = "pass" if passed.endswith("hours") else "passes"
        self.notify(f"You travel to {name}. {passed} {verb}.", 5.0)
        return True

    def _open_spot_near(self, x, z):
        """The nearest point to (x, z) with room to stand: a place's marker can
        sit in a market's middle, among stalls."""
        y = fio.ground_height(self.logic, x, z) or 0.0
        if not self._blocked_by_wall(x, y + 40.0, z):
            return (float(x), float(z))
        for r in (80, 160, 240, 360, 480, 640):
            for k in range(12):
                a = 2.0 * math.pi * k / 12
                px, pz = x + math.cos(a) * r, z + math.sin(a) * r
                gy = fio.ground_height(self.logic, px, pz) or y
                if not self._blocked_by_wall(px, gy + 40.0, pz):
                    return (float(px), float(pz))
        return (float(x), float(z))

    def _watch_encounter(self) -> None:
        """Tell the encounter recorder how the player stands (game/encounters.py)."""
        recorder = self.__dict__.get("encounters")
        if recorder is None or recorder.current is None:
            return
        c = self.game.character
        if c.is_dead:
            recorder.fell()
            return
        recorder.health(c.health / max(1.0, float(c.max_health)))
        recorder.tick()

    # ---------------------------------------------------------- arrival cover
    def _update_arrival(self) -> None:
        """Cover the view after a jump until the ground under it is built.

        A loaded save, a death's restore, a cave mouth or play starting puts
        the player somewhere the terrain has not streamed in yet, and for a
        few frames the camera saw straight through the world to the clear
        colour (a dark blue void with the actors floating in it). A jump is
        any move of more than :data:`ARRIVAL_JUMP` in one tick; the cover
        holds until the terrain says every chunk the camera can see is built
        (``Terrain.view_ready``), then fades out. The world keeps running."""
        import time as _time
        ppos = self._player_pos()
        if ppos is None:
            return
        arrival = self.__dict__.get("_arrival")
        last = self.__dict__.get("_arrival_pos")
        self._arrival_pos = (ppos[0], ppos[2])
        jumped = last is not None and math.hypot(ppos[0] - last[0], ppos[2] - last[1]) > ARRIVAL_JUMP
        if arrival is None or jumped:
            arrival = self._arrival = {"since": _time.monotonic(), "ready_at": None, "checks": 0}
        if arrival["ready_at"] is not None:
            return
        arrival["checks"] += 1
        if arrival["checks"] % 3:
            return                          # a few times a second is plenty
        terrain = fio.terrain(self.logic)
        ready = terrain is None or terrain.view_ready(ppos[0], ppos[2], self._view_radius())
        if ready or _time.monotonic() - arrival["since"] > ARRIVAL_MAX_SECONDS:
            arrival["ready_at"] = _time.monotonic()

    def _view_radius(self) -> float:
        """How far from the player the overhead camera can see, in world units:
        the half-diagonal of a 16:9 view at a 90-degree field of view, from the
        camera's height (the zoom), with a margin."""
        cam = fio.camera(self.logic)
        height = getattr(cam, "effective_overhead_height", None)
        try:
            h = float(height()) if callable(height) else 800.0
        except Exception:
            h = 800.0
        return h * ARRIVAL_VIEW_SCALE

    def fade_alpha(self) -> float:
        """The full-screen cover's opacity, 0-255 (game/ui/hud.draw_fade): opaque
        while the ground is still streaming in after a jump, then fading."""
        import time as _time
        arrival = self.__dict__.get("_arrival")
        if arrival is None:
            return 0.0
        if arrival["ready_at"] is None:
            return 255.0
        gone = (_time.monotonic() - arrival["ready_at"]) / ARRIVAL_FADE_SECONDS
        return max(0.0, 255.0 * (1.0 - gone))

    def notify(self, text, seconds=3.0):
        # The same message again while it is still up is the same news:
        # keep it up longer rather than stacking copies ("No healing potions"
        # four deep when the key was pressed in a fight).
        for note in self.notifications:
            if note.get("text") == text and note.get("t", 0) > 0:
                note["t"] = max(float(note["t"]), float(seconds))
                return
        self.notifications.append({"text": text, "t": seconds})
        if len(self.notifications) > 6:
            self.notifications = self.notifications[-6:]

    def add_floater(self, text, kind="dmg", y=0.0):
        self.floaters.append({"text": text, "t": 1.2, "y": float(y), "kind": kind})

    def _npc_drink(self, npc) -> bool:
        """*npc* drinks a potion it carries when it needs one: a healing
        potion at or below :data:`NPC_DRINK_HEALTH` of its health, a magicka
        potion (a caster) at or below :data:`NPC_DRINK_MAGICKA` of its
        magicka -- the one that best makes good what it has lost. It costs the
        potion from its pack, is heard (drink.mp3) and seen (the shimmer,
        green or a magicka potion's blue) where it stands, and is not done again for
        :data:`NPC_DRINK_SECONDS`. True if it drank."""
        import time as _time
        import game.npc_magic as npc_magic
        p = npc.properties
        carried = p.get("inventory")
        if p.get("dead") or not isinstance(carried, list) or not carried:
            return False
        if p.get("asleep") or str(p.get("sched_state", "")).upper() == "SLEEPING":
            return False
        now = _time.monotonic()
        if now - float(p.get("_drank_at", -1e9) or -1e9) < NPC_DRINK_SECONDS:
            return False
        try:
            health = float(p.get("health", 0) or 0)
            top = float(p.get("max_health", health) or health)
        except (TypeError, ValueError):
            return False
        if top > 0 and 0 < health <= top * NPC_DRINK_HEALTH:
            kind, lost = "restore_health", top - health
        elif npc_magic.casts(p) and npc_magic.magicka(p) <= (
                npc_magic.max_magicka(p) * NPC_DRINK_MAGICKA):
            kind, lost = "restore_magicka", npc_magic.max_magicka(p) - npc_magic.magicka(p)
        else:
            return False
        choices = []
        for stack in carried:
            d = rpg_items.get(stack.get("id")) if isinstance(stack, dict) else None
            if not rpg_items.is_potion(d) or int(stack.get("qty", 1) or 0) <= 0:
                continue
            amount = sum(float(e.get("magnitude", 0) or 0) for e in d.get("effects", ())
                         if e.get("kind") == kind)
            if amount > 0:
                choices.append((amount, stack, d))
        if not choices:
            return False
        # The smallest that makes good the loss, else the strongest there is.
        enough = [c for c in choices if c[0] >= lost]
        amount, stack, d = (min(enough, key=lambda c: c[0]) if enough
                            else max(choices, key=lambda c: c[0]))
        stack["qty"] = int(stack.get("qty", 1) or 1) - 1
        if stack["qty"] <= 0:
            carried.remove(stack)
        if kind == "restore_health":
            p["health"] = min(top, health + amount)
        else:
            npc_magic.restore(p, amount)
        p["_drank_at"] = now
        _journal(npc)
        self.play_sound_at(DRINK_SOUND, npc.pos)
        fx = getattr(self, "magic_fx", None)
        if fx is not None:
            from .magic_fx import drink_colour
            fx.drink(npc.pos, drink_colour(d))
        return True

    def _on_drink(self, item) -> None:
        """A potion drunk, however it was -- a strip slot's number key, the
        heal key, the pack: the sound of it, and the shimmer round the player
        -- green, blue for magicka (game/magic_fx.py MagicFX.drink). Food is
        eaten, and neither."""
        self.play_ui_sound(DRINK_SOUND)
        pos = self._player_pos()
        fx = getattr(self, "magic_fx", None)
        if pos is not None and fx is not None:
            from .magic_fx import drink_colour
            fx.drink(pos, drink_colour(item))

    def _on_xp(self, amount) -> None:
        """Experience earned (a kill, a quest): "+N XP" over the player, a
        line above the "SLAIN" a kill shows at the same moment."""
        self.add_floater(f"+{int(amount)} XP", kind="xp", y=-26.0)

    # ============================================================= NPC AI
    def npcs(self) -> List:
        # PERF: iterate the cached "npc" bucket instead of scanning + string-
        # normalising the whole scene; only the live (not-dead) ones are returned.
        return [t for t in self._things_of_type("npc")
                if not t.properties.get("dead", False)]

    @staticmethod
    def _is_combatant(npc) -> bool:
        """Whether an NPC can and will fight — a capability that is deliberately
        *separate* from its faction (who counts as an enemy) and from the
        civilian flee reaction. A guard is a combatant; a merchant is not, even
        though both share the villagers/guards side. Authored via the
        ``combatant`` property (defaulted from aggression/role by the entity).

        The rule itself lives in :func:`game.sim.appraisal.is_combatant` so the
        settlement AI and the reactive simulation cannot drift apart on who
        counts as a fighter."""
        return sim_appraisal.is_combatant(npc.properties)

    def _reap_dead(self) -> None:
        """Turn NPC deaths into persistent settlement consequences, once each.

        Deaths are caught by watching the ``dead`` flag rather than hooking every
        kill path, so a townsperson cut down by the engine's MonsterAI (a bandit,
        a wolf) counts the same as one the player kills. The consequence lives in
        the persistent KV store, so it survives save/load and dialogue can read
        it — the town remembers who is gone.
        """
        # PERF: only dead NPCs matter here. With the index that is its corpse
        # rows (a few) rather than every NPC; without it, the "npc" bucket.
        wi = self._world_index()
        if wi is None:
            pool = self._things_of_type("npc")
        else:
            npc_ids = self._type_ids("npc")
            actors = wi.actors
            pool = [actors[i] for i in np.flatnonzero(wi.dead[:wi.n]).tolist()
                    if id(actors[i]) in npc_ids]
        for t in pool:
            tp = t.properties
            if tp.get("multiplayer_player"):
                continue
            if not tp.get("dead"):
                continue
            if tp.get("resurrection_used") and tp.get("follow_player"):
                tp["follow_player"] = False
                tp.pop("_dest", None)
                _journal(t)
            name = str(tp.get("name", ""))
            if name in self._deaths_seen:
                continue
            self._deaths_seen.add(name)
            if tp.get("_death_noted"):
                continue          # already recorded before a save/load
            tp["_death_noted"] = True
            self._on_npc_death(t)
            # Death may come for a fallen NPC (never for a creature).
            self._maybe_send_the_reaper(t)

    def _on_npc_death(self, npc) -> None:
        if npc.properties.get("multiplayer_player"):
            return
        """Record the durable, save/load-persistent fallout of one NPC's death."""
        p = npc.properties
        name = str(p.get("name", ""))
        disp_name = p.get("display_name") or name or "Someone"
        already = str(self.store.get("dead." + name, "false")).lower() not in (
            "false", "", "none")
        if name:
            self.store.set("dead." + name, "1")
        self.game.message(f"{disp_name} has died.")
        self.notify(f"{disp_name} has died.", 5.0)
        if not already:
            try:
                n = int(self.store.get("town.deaths", "0"))
            except (TypeError, ValueError):
                n = 0
            self.store.set("town.deaths", n + 1)
        self.store.set("town.last_death", disp_name)
        self.store.set("town.mourning", "1")
        # Stamp the day of the death so the daily resolution can let active
        # mourning fade a couple of days later (game.rpg.daily._fade_mourning).
        try:
            self.store.set("town.last_death_day", int(self.clock.day))
        except Exception:
            pass
        # A fallen guard leaves the settlement less protected — a durable flag
        # other systems and dialogue can key off.
        if str(p.get("npc_role", "")).lower().startswith("guard"):
            self.store.set("town.unprotected", "1")
        # Emit the death into the reactive simulation. This is the same call
        # whoever did the killing — the player, a bandit, a wolf — so grief,
        # witnesses, rumour and the murder charge all fall out of one event
        # instead of a per-killer branch. Whether it is *murder* depends on
        # whether the victim was at war with the killer.
        by_player = str(self.store.get("killed_by_player." + name, "false")).lower() \
            in ("1", "true", "yes")
        # For a death the player had no hand in, attribute it to whoever was
        # standing over the body: the nearest actor hostile to the victim. It is
        # a heuristic rather than damage bookkeeping, but it is the same one a
        # bystander would use, and it is what lets a settlement blame the right
        # bandit without the engine tracking every blow.
        killer = (self.player_actor if by_player
                  else self._sim_actor_by_key(self._slug(p.get("_killed_by", "")))
                  or self._nearest_hostile(npc, DEFEND_SIGHT))
        crime = (self._sim_is_crime_against(npc) if by_player else
                 bool(killer is not None and self._sim_is_crime_against(npc)))
        self.director.emit(
            "death", actor=killer, target=npc, pos=list(npc.pos),
            observers=self._sim_observers(), crime=crime)
        if by_player:
            # A guard cut down: the rest of the watch nearby comes for the
            # killer (as for any blow struck at one, see _provoke).
            self._rally_the_watch(npc)
        # What the killing makes of the killer (game/rpg/alignment.py).
        self._alignment_kill(killer, npc, by_player, crime)
        # The kin-grief wound stays: it is the *authored relationship* reacting,
        # which the settlement already models, and it applies even to relatives
        # who were nowhere near and only hear of it later.
        if by_player:
            self._remember_kin_grief(name)

    def _remember_kin_grief(self, dead_name: str) -> None:
        """Drop the disposition of the slain NPC's living relatives toward the
        player (memory of a murder at the player's hand)."""
        if not dead_name:
            return
        for npc in self.npcs():
            rels = npc.properties.get("relationships")
            if isinstance(rels, dict) and dead_name in rels:
                disp.remember(self.store, npc.properties, "kin_slain")

    def _resolve_day_rollover(self) -> None:
        """On an in-game day boundary, resolve one day of off-screen settlement
        life and surface its event log. Cheap: only fires when the day integer
        actually changes, and the resolution is a single pass over the townsfolk
        property dicts (see :mod:`game.rpg.daily`)."""
        try:
            day = int(self.clock.day)
        except Exception:
            return
        if self._last_day is None:
            # First tick of this session: establish the baseline day without
            # resolving retroactively (resolve_pending records it and returns []).
            self._last_day = day
            rpg_daily.resolve_pending(self.store, day, [], self.rng)
            return
        if day == self._last_day:
            return
        self._last_day = day
        actors = [npc.properties for npc in self.npcs()]
        events = rpg_daily.resolve_pending(self.store, day, actors, self.rng)
        for line in events:
            self.game.message(line)
        if events:
            self.notify(events[-1], 5.0)
        self._announce_calendar()

    def _announce_calendar(self) -> None:
        """Tell the player what today is: a new year, a new season, Leap Day
        and its eve (game/calendar.py) -- in the message log, and the big
        ones as a toast. Leap Day's toast stays up longest."""
        from . import calendar
        for text, toast in calendar.announcements(self.clock):
            self.game.message(text)
            if toast:
                self.notify(text, 10.0 if calendar.festival(self.clock) else 6.0)

    def _is_arrest_guard(self, thing) -> bool:
        """Return whether *thing* is a living, non-hostile guard available for arrest duty."""
        if thing is None:
            return False
        p = getattr(thing, "properties", {})
        return (self._is_guard(thing) and not p.get("dead")
                and str(p.get("aggression", "")) != "hostile")

    def _prison_marker(self):
        """The map's prison marker, or None.

        A prison is a Marker with ``marker_kind = "prison"`` — that is what the
        editor authors and what the arrest flow watches for. This used to look
        the marker up by *name* instead, which almost never matched, so the
        escort fell through to the nearest guardpost: the guard walked you to
        his post and stood there. Name is still accepted as a fallback for maps
        that authored a plain entity called "prison".
        """
        region = self._arrest_region or self._law_region()
        prisons = [m for m in self._markers_of_kind("prison")
                   if self._law_region(m.pos, m) == region]
        if prisons:
            return min(prisons, key=lambda m: self._dist2d(m.pos, self._player_pos()))
        named = self._find_named(PRISON_MARKER_NAME)
        if named is not None and self._law_region(named.pos, named) == region:
            return named
        return None

    def _prison_position(self):
        """Where an escorted prisoner is being taken, or None if the map has no
        prison. Never a guardpost: a guardpost is where the guard works, not
        where a prisoner goes."""
        prison = self._prison_marker()
        return list(prison.pos) if prison is not None else None

    def _update_arrest(self) -> None:
        """Drive bounty detection, guard approach, escort delivery, and escape."""
        player_pos = self._player_pos()
        if player_pos is None or self.game.character.is_dead:
            return

        self._law_sync()
        region = self._law_region(player_pos)
        if self._arrest_region and self._arrest_region != region:
            self.law.abandon_search(self._arrest_region)
            self._clear_arrest()
            self._arrest_region = ""

        guard = self._arrest_guard
        state = self._arrest_state

        # A chase runs on its own: it needs no prison, because nobody is being
        # delivered anywhere. Handled before the prison check so refusing arrest
        # on a map with no gaol still gets you run down.
        if state == "pursuit":
            self._update_arrest_pursuit()
            return

        # Resolve the prison once, through the same lookup the escort uses so
        # the two can never disagree about where the player is being taken.
        # A map with no prison still has a watch: the guard still comes for a
        # wanted player and still takes a fine or a fight -- only the escort
        # to a cell is off the table (see _arrest_tree).
        prison_pos = self._prison_position()

        if state == "escorting" and prison_pos is None:
            self._clear_arrest()
            return
        if state == "escorting":
            if not self._is_arrest_guard(guard):
                self._start_arrest_pursuit()
                return
            distance = self._dist2d(guard.pos, player_pos)
            if distance > ESCORT_BREAKAWAY_DISTANCE:
                self._start_arrest_pursuit()
                return
            prison_distance = self._dist2d(guard.pos, prison_pos)
            if prison_distance <= PRISON_ARRIVE_RADIUS:
                if self._dist2d(player_pos, prison_pos) <= PRISON_ARRIVE_RADIUS:
                    self._complete_escort(prison_pos)
                else:
                    self._start_arrest_pursuit()
            return

        bounty = self.law.bounty(region)
        if bounty <= 0:
            if state:
                self._clear_arrest()
            return

        if state in ("approach", "ready") and self._is_arrest_guard(guard):
            if not self._guard_sees_player(guard):
                self.law.sighted(region, guard.properties.get("_law_last_pos", player_pos), self._law_now())
                self._start_arrest_pursuit()
                return
            guard.properties["_law_last_pos"] = list(player_pos)
            if state == "approach" and self._dist2d(guard.pos, player_pos) <= TALK_RADIUS:
                self._arrest_state = "ready"
                guard.properties["_arrest_state"] = "ready"
                guard.properties.pop("_dest", None)
                self.notify("The guard stops you: you are wanted for a crime.", 4.0)
                self.play_ui_sound(self.rng.choice(ARREST_SOUNDS))
                player = fio.player(self.logic)
                if player is not None:
                    self.start_dialogue(guard, player)
            return

        self._arrest_guard = None
        self._arrest_state = ""
        candidates = []
        radius2 = BOUNTY_NOTICE_RADIUS * BOUNTY_NOTICE_RADIUS
        for candidate in self.npcs():
            # Distance first: it rules out nearly everyone for two subtractions,
            # before the guard test reads five properties.
            dx = candidate.pos[0] - player_pos[0]
            dz = candidate.pos[2] - player_pos[2]
            d = dx * dx + dz * dz
            if d > radius2 or not self._is_arrest_guard(candidate):
                continue
            if (self._law_region(candidate.pos, candidate) != region
                    or not self._guard_knows_writ(candidate, region)
                    or not self._guard_sees_player(candidate)):
                continue
            candidates.append((d, candidate))
        if candidates:
            _, guard = min(candidates, key=lambda item: item[0])
            self._arrest_guard = guard
            self._arrest_region = region
            guard.properties["_law_last_pos"] = list(player_pos)
            self._arrest_state = "approach"
            guard.properties["_arrest_state"] = "approach"
            guard.properties["triggered"] = True
            guard.properties["awake"] = False
            self.flash_head_mark(guard, "!")
            self.bark(guard, self.rng.choice(STOP_SHOUTS))
            # The law has it in hand now: whoever the player was fighting
            # stands down rather than brawling on round the guard.
            self._calm_player_brawl()

    def _calm_player_brawl(self) -> None:
        """Townsfolk who were fighting the player stop once a guard steps in.
        Real enemies (bandits, monsters) do not: they are not the watch's to
        calm, they are the watch's to fight."""
        player_id = id(self.player_actor)
        for t in self._actors:
            p = t.properties
            if p.get("triggered", True) or p.get("dead"):
                continue
            if self._is_guard(t) or p.get("_journey_hostile"):
                continue
            # Wolves, bears, monsters, bandits: hostile by nature, not
            # because of a brawl, so not the watch's to calm.
            if self._natively_hostile(p):
                continue
            # Only those actually fighting the player.
            if not (p.get("_aggro_target") == player_id
                    or str(p.get("aggression")) == "hostile"):
                continue
            p["triggered"] = True
            p["awake"] = False
            p.pop("_aggro_target", None)
            base = p.pop("_base_aggression", None)
            p["aggression"] = base if base else ("defensive" if p.get("combatant")
                                                 else "passive")

    @staticmethod
    def _natively_hostile(p) -> bool:
        """Hostile by nature (a wolf, a bandit) rather than provoked into it.
        Provocation records the aggression an actor had before
        (``_base_aggression``); without that, hostility toward the player is
        native for the factions at war with the player and for beasts and
        monsters."""
        if str(p.get("aggression")) != "hostile":
            return False
        base = p.get("_base_aggression")
        if base is not None:
            return str(base) == "hostile"
        team = str(p.get("faction") or p.get("team") or "")
        return factions.is_hostile("player", team) or team in ("wildlife", "monsters")

    @staticmethod
    def _remember_aggression(p) -> None:
        """Remember an actor's own aggression before it turns hostile, so it
        can be restored when the fight is called off."""
        if str(p.get("aggression")) != "hostile":
            p.setdefault("_base_aggression", str(p.get("aggression") or "passive"))

    def nearest_arrest_guard(self, player_pos, radius: float = TALK_RADIUS):
        """Return the guard currently waiting to discuss the player's arrest."""
        guard = self._arrest_guard
        if self._arrest_state != "ready" or not self._is_arrest_guard(guard):
            return None
        if self._dist2d(guard.pos, player_pos) <= radius:
            return guard
        return None

    def _arrest_tree(self, guard):
        """A watchman can receive a writ's full payment or accept surrender."""
        region = self._law_region(guard.pos, guard)
        bounty = self.law.bounty(region)
        name = guard.properties.get("display_name", "Watchman")
        responses = []
        if self.game.character.gold >= bounty:
            responses.append({"text": f"Settle the writ ({bounty} gold).",
                              "goto": "END", "actions": [{"op": "pay_bounty"}]})
        if self._prison_position() is not None:
            responses.append({"text": "I yield. Take me to the gaol.", "goto": "END",
                              "actions": [{"op": "begin_escort"}]})
        responses.append({"text": "I refuse and run.", "goto": "END",
                          "actions": [{"op": "resist_arrest"}]})
        writ = "blood writ" if self.law.blood_writ(region) else "writ"
        return {"start": "arrest", "nodes": {"arrest": {
            "text": f"{name}: The watch of {region} holds a {writ} against you: "
                    f"{bounty} gold. Settle your debt or answer before the reeve.",
            "responses": responses}}}

    def _clear_arrest(self) -> None:
        """Release the arrest guard back to normal settlement AI."""
        if getattr(self, "_arrest_pursuers", None):
            self._end_arrest_pursuit()
        guard = self._arrest_guard
        if guard is not None:
            p = guard.properties
            p.pop("_arrest_state", None)
            p.pop("_dest", None)
            if str(p.get("aggression", "")) != "hostile":
                p["triggered"] = True
                p["awake"] = False
        self._arrest_guard = None
        self._arrest_state = ""
        self._arrest_notice_sent = False

    def _pay_bounty(self) -> None:
        """Only a living settlement guard takes payment, for their own writs."""
        guard = self.dialogue_npc or self._arrest_guard
        if (guard is None or not self._is_arrest_guard(guard)
                or self._arrest_state == "pursuit"
                or self._dist2d(guard.pos, self._player_pos()) > TALK_RADIUS):
            return
        region = self._law_region(guard.pos, guard)
        amount = self.law.bounty(region)
        if amount <= 0:
            return
        if self.game.character.gold < amount:
            self.notify("The watch requires the full sum. Your writ still stands.")
            return
        self.game.add_gold(-amount)
        self.law.settle(region)
        self.game.character.bounty = self.law.total
        self.director.invalidate()
        self.notify(f"You pay {amount} gold to the watch of {region}. Your writ is sealed.", 4.0)
        self._player_deed("atone")
        self._clear_arrest()

    def _begin_escort(self) -> None:
        """Put the active guard into the authored prison escort state."""
        guard = self._arrest_guard
        if not self._is_arrest_guard(guard):
            return
        if self._prison_position() is None:
            self.notify("There is no gaol here. Settle your writ with the watch.")
            return
        self._arrest_state = "escorting"
        guard.properties["_arrest_state"] = "escorting"
        guard.properties["triggered"] = True
        guard.properties["awake"] = False
        guard.properties["sched_state"] = "ESCORT"
        self.notify("You are being escorted to prison. Stay with the guard.", 5.0)

    def _start_arrest_pursuit(self) -> None:
        """The local watch rallies. Losing sight freezes the last known position."""
        player_pos = self._player_pos()
        if player_pos is None:
            return
        region = self._arrest_region or self._law_region(player_pos)
        self._arrest_region = region
        row = self.law.record(region)
        leader = self._arrest_guard
        if row["last_pos"] is None or (leader is not None and self._guard_sees_player(leader)):
            self.law.sighted(region, player_pos, self._law_now())
        rally_pos = row["last_pos"]
        pursuers = []
        for guard in self.npcs():
            if not self._is_guard(guard):
                continue
            if (self._law_region(guard.pos, guard) != region
                    or (self._dist2d(guard.pos, rally_pos) > GUARD_PURSUIT_RADIUS
                        and guard.properties.get("_arrest_state") != "pursuit")):
                continue
            # The refusing offender is pointed out by the arresting watchman.
            if leader is not None:
                for fact in sim_knowledge.facts(self.store, actor_key(leader)):
                    if str(fact.get("e")) in row["charges"]:
                        sim_knowledge.tell(self.store, actor_key(leader), actor_key(guard), fact, decay=0)
            elif not self._guard_knows_writ(guard, region):
                continue
            p = guard.properties
            p.setdefault("_law_restore", {k: p.get(k) for k in
                         ("aggression", "triggered", "awake", "wake_on_sight")})
            if "_base_aggression" in p:
                p["_law_restore"].update(aggression=p["_base_aggression"],
                                         triggered=True, awake=False)
            p["_arrest_state"] = "pursuit"
            p["_dest"] = list(row["last_pos"])
            p["aggression"] = "hostile"
            p["triggered"] = False
            p["awake"] = True
            p["wake_on_sight"] = True
            pursuers.append(guard)
        self._arrest_guard = None
        self._arrest_state = "pursuit" if pursuers else ""
        if not pursuers:
            self.law.abandon_search(region)
        self._arrest_pursuers = pursuers
        self._arrest_notice_sent = False
        self.notify("The watch raises the hue and cry. Break sight and leave the search area!", 5.0)

    def _update_arrest_pursuit(self) -> None:
        alive = [g for g in self._arrest_pursuers
                 if not g.properties.get("dead")
                 and g.properties.get("_arrest_state") == "pursuit"]
        self._arrest_pursuers = alive
        region = self._arrest_region
        if self.law.bounty(region) <= 0:
            self._end_arrest_pursuit()
            return
        now = self._law_now()
        visible = any(self._guard_sees_player(g) for g in alive)
        if visible:
            self.law.sighted(region, self._player_pos(), now)
        elif not alive or self.law.search(region, self._player_pos(), now):
            self.law.abandon_search(region)
            self._end_arrest_pursuit()
            self.notify("The hue and cry dies away. The writ against you still stands.", 4.5)
            return
        searching = self.law.record(region)["phase"] == "search"
        for guard in alive:
            p = guard.properties
            # Park the engine's hostile AI while searching: it otherwise gets
            # the live player's position independently of this search.
            p["aggression"] = "defensive" if searching else "hostile"
            p["triggered"] = searching
            p["awake"] = not searching

    def _end_arrest_pursuit(self) -> None:
        """Call off the chase and send the guards back to their posts."""
        for guard in getattr(self, "_arrest_pursuers", []) or []:
            p = getattr(guard, "properties", None)
            if not isinstance(p, dict):
                continue
            p.pop("_arrest_state", None)
            p.pop("_dest", None)
            for key, value in p.pop("_law_restore", {}).items():
                if value is None:
                    p.pop(key, None)
                else:
                    p[key] = value
            p.pop("_base_aggression", None)
        self._arrest_pursuers = []
        self._arrest_state = ""
        self._arrest_notice_sent = False

    def _complete_escort(self, prison_pos) -> None:
        """Deliver a player who stayed with the guard to the prison marker."""
        player = fio.player(self.logic)
        if player is not None:
            try:
                player.pos.x = float(prison_pos[0])
                player.pos.y = float(prison_pos[1])
                player.pos.z = float(prison_pos[2])
            except Exception:
                pass
        region = self._arrest_region or self._law_region(prison_pos)
        hours = max(1, min(72, math.ceil(self.law.bounty(region) / 100)))
        total = self.clock.hour + hours
        self.clock.set_time(total % 24, self.clock.day + int(total // 24))
        self._sim_last_hour = float(self.clock.hour)
        self.law.settle(region)
        self.game.character.bounty = self.law.total
        self.director.invalidate()
        self.notify(f"You serve {hours} hours in the gaol. The local writ is discharged.", 5.0)
        self._clear_arrest()

    # ==================================================== reactive simulation
    # The seam between the live scene and :mod:`game.sim`. Everything below is
    # glue: identity, who can observe, emitting events at the points where the
    # game already knows something happened, and turning the director's ranked
    # intents into the same movement/combat handles the schedule already uses.
    # No scenario logic lives here — a new event kind or a new reaction needs
    # no change to this file beyond the one line that emits it.

    def _sim_disposition(self, observer_props: Dict, other_key: str) -> int:
        """How *observer_props* feels about another actor, for appraisal.

        Reuses the existing opinion model (:mod:`game.rpg.disposition`) rather
        than inventing a second one; only the player has a modelled standing, so
        anyone else reads as neutral."""
        coop = getattr(self,"coop",None)
        other = coop.context_by_key(other_key) if coop is not None else None
        if other is not None and other.session is not self:
            return other.session._sim_disposition(observer_props,other_key)
        if other_key == self.player_key:
            try:
                return disp.of(self.game.character, observer_props, self.store)
            except Exception:
                return 50
        return 50

    def _sim_on_bounty(self, amount: int, event, reporter_key: str) -> None:
        """Testimony, including delayed rumours, opens a local writ -- dearer
        for the wicked, cheaper for the good (rpg_align.bounty_mult)."""
        amount = max(0, int(round(int(amount) * rpg_align.bounty_mult(
            self.game.character.alignment))))
        if amount <= 0 or event is None:
            return
        self._law_sync()
        region = event.data.get("law_region") or self._law_region(event.pos)
        grave = event.kind == "death"
        was_curfew = self.law.curfew(region, self._law_now())
        if not self.law.charge(region, event.id, amount, self._law_now(), grave=grave):
            return
        self.game.character.bounty = self.law.total
        writ = (f"Word reaches the watch of {region}: a writ for {amount} gold "
                f"({event.kind}).")
        # Seen sneaking? Told once their roll to notice has landed.
        self._after_dice(self._notice_wait(), lambda: self.notify(writ, 5.0))
        self.game.message(f"The watch of {region} records the {event.kind}: +{amount} gold.")
        if grave:
            self._raise_hue_and_cry(region, reporter_key, event)
        victim = self._sim_actor_by_key(event.target)
        reporter = self._sim_actor_by_key(reporter_key)
        if (victim is not None and sim_crime.is_lawful(victim.properties)
                and reporter is not None and self._law_region() == region
                and self._law_region(reporter.pos, reporter) == region
                and self._guard_sees_player(reporter)):
            self._arrest_region = region
            self.law.sighted(region, self._player_pos(), self._law_now())
            self._start_arrest_pursuit()
        if not was_curfew and self.law.curfew(region, self._law_now()):
            self.notify(f"{region} is under curfew. The market shutters for six hours.", 5.0)

    @property
    def player_actor(self):
        """The player as an ordinary simulation actor.

        Wrapping the engine player in the same ``.pos`` / ``.properties`` shape
        every other actor has is what lets NPCs witness, remember and gossip
        about the player with no player-specific branch anywhere in
        :mod:`game.sim`."""
        coop = getattr(self, "coop", None)
        if coop is not None:
            actor = coop.avatar(self.player_id)
            if actor is not None:
                return actor
        actor = getattr(self, "_player_actor", None)
        if actor is None:
            actor = _PlayerActor(self)
            self._player_actor = actor
        actor.refresh()
        return actor

    def _sim_actors(self) -> List:
        """Everyone the simulation considers: living NPCs, creatures, the player.

        Built from the same cached type index the rest of the tick uses, so it
        costs no extra scan of the scene."""
        buckets = self._type_buckets()
        out = [t for t in _chain(buckets.get("npc", ()), buckets.get("creature", ()),
                                 buckets.get("monster", ()))
               if not t.properties.get("dead", False)]
        player = self.player_actor
        if player.pos is not None and player not in out:
            out.append(player)
        return out

    def _sim_observers(self) -> List:
        """Who could perceive an event right now.

        The dead are excluded by ``_sim_actors``, and so are the DORMANT --
        actors the world streamer has parked are not there to see anything;
        perception itself decides who was near enough, awake enough and
        sighted enough."""
        tier_of = self._tier_of
        return [t for t in self._sim_actors() if tier_of(t) < TIER_DORMANT]

    def _sim_by_tier(self):
        """``(near, distant)``: the reactive simulation's two levels of detail.

        NEAR and ACTIVE actors (and the player, always) are simulated in full;
        DISTANT ones get the director's coarse pass; DORMANT ones -- parked by
        the streamer -- are in neither and catch up when they come back."""
        near, distant = [], []
        tier_of = self._tier_of
        player = self.player_actor
        for thing in self._sim_actors():
            tier = TIER_NEAR if thing is player else tier_of(thing)
            if tier <= TIER_ACTIVE:
                near.append(thing)
            elif tier == TIER_DISTANT:
                distant.append(thing)
        return near, distant

    def _sim_producer_of(self, item_props: Dict):
        """The producing object an item pickup came from, if it is still there.

        Used to tell a cow its milk was collected so it starts on the next one —
        the only coupling between production and the world item it made."""
        pid = item_props.get("_produced_by")
        if not pid:
            return None
        for thing in self._sim_actors():
            if id(thing) == pid:
                return thing
        return None

    def _sim_actor_by_key(self, key: str):
        """Resolve an identity key back to a live actor, or None if they are
        gone — which is exactly how a vendetta against a dead man expires."""
        if not key:
            return None
        coop = getattr(self, "coop", None)
        if coop is not None:
            context = coop.context_by_key(key)
            if context is not None:
                return context.actor
        if key == self.player_key:
            return self.player_actor
        for thing in self._sim_actors():
            if actor_key(thing) == key:
                return thing
        return None

    def _sim_is_crime_against(self, target) -> bool:
        """Whether harming *target* is an offence rather than legitimate combat.

        One rule for every attacker: hurting somebody your side is not at war
        with is a crime. A guard cutting down a bandit is not; the player
        cutting down a farmer is. No list of protected characters, no quest
        flags."""
        tp = getattr(target, "properties", {}) or {}
        if self._natively_hostile(tp):
            return False
        team = tp.get("team") or tp.get("faction")
        return not factions.is_hostile("player", team)

    def emit_event(self, kind: str, actor=None, target=None, **data):
        """Emit a world event through the director (the one public entry point).

        Console commands, the editor's *Simulate Event* tool and the runtime's
        own choke points all come through here, so an injected event is
        indistinguishable from one the game produced."""
        if actor is None:
            actor = self.player_actor
        return self.director.emit(kind, actor=actor, target=target,
                                  observers=self._sim_observers(), **data)

    def _tick_sim(self, delta: float) -> None:
        """Advance rumour propagation, crime reporting and production.

        Driven by *game hours* rather than frames so the world's information
        network runs at the same pace whatever the frame rate or time scale."""
        hour = float(self.clock.hour)
        elapsed = hour - self._sim_last_hour
        if elapsed < 0:
            elapsed += 24.0          # midnight wrap
        self._sim_last_hour = hour
        self._sim_hours += elapsed
        if self._sim_hours < 0.01:
            return
        hours, self._sim_hours = self._sim_hours, 0.0
        near, distant = self._sim_by_tier()
        self.director.tick(near, hours, distant=distant)
        for producer, yielded in self.director.drain_yields():
            self._place_yield(producer, yielded)

    def _place_yield(self, producer, yielded) -> None:
        """Put a produced item into the world as an ordinary Item pickup.

        The yield is a normal MiniWind ``ItemPickup`` carrying the producer's
        owner, so from here on it is just an item: it can be taken, and taking
        it is a theft if it was not yours. No special "milk" handling exists
        anywhere in the game."""
        into = str(producer.properties.get("produce_into", sim_prod.INTO_WORLD))
        if into == sim_prod.INTO_SELF:
            stack = rpg_items.make(yielded.item_id, yielded.quantity) or \
                inv.make_item(yielded.item_id, qty=yielded.quantity)
            inv.add_item(inv.get_inventory(producer), stack)
            sim_prod.note_collected(producer.properties, 1)
            return
        try:
            from .entities import ItemPickup
        except Exception:
            return
        try:
            offset = self.rng.uniform(-40.0, 40.0)
            pos = [producer.pos[0] + offset, producer.pos[1],
                   producer.pos[2] + self.rng.uniform(-40.0, 40.0)]
            item = ItemPickup(pos)
            item.properties.update({
                "item_id": yielded.item_id,
                "quantity": yielded.quantity,
                "display_name": yielded.item_id.replace("_", " ").title(),
                "_produced_by": id(producer),
            })
            sim_own.set_owner(item.properties, yielded.owner, yielded.owner_name,
                              yielded.owner_faction)
            fio.things(self.logic).append(item)
            self._type_index_token = None      # force the type index to rebuild
        except Exception:
            return
        self.director.emit("produce", actor=producer, pos=list(producer.pos),
                           observers=self._sim_observers(),
                           item=yielded.item_id,
                           item_name=item.properties["display_name"])

    def collect_produce(self, collector, producer, item_id) -> int:
        """Collect one available yield beside a tended producer and show it.

        Taking a world yield frees its production slot, just as a player
        pickup does. Producers configured to keep goods in their inventory
        can also hand over one item at a time.
        """
        if (collector.pos is None or producer.pos is None
                or producer.properties.get("dead") or producer.properties.get("hidden")
                or self._dist2d(collector.pos, producer.pos) > farm_work.TEND_DISTANCE):
            return 0
        if producer.properties.get("produce_into") == sim_prod.INTO_SELF:
            qty = inv.transfer(inv.get_inventory(producer), inv.get_inventory(collector), item_id, 1)
            if qty:
                self.float_item_gain(collector, item_id, qty)
            return qty
        for pickup in self._things_of_type("itempickup"):
            p = pickup.properties
            if (p.get("dead") or p.get("hidden") or p.get("item_id") != item_id
                    or p.get("_produced_by") != id(producer) or pickup.pos is None
                    or self._dist2d(pickup.pos, producer.pos) > farm_work.TEND_DISTANCE):
                continue
            qty = int(p.get("quantity", 1))
            if qty <= 0:
                continue
            kept = p.get("_stack")
            stack = (dict(kept, qty=qty) if isinstance(kept, dict)
                     else rpg_items.make(item_id, qty) or inv.make_item(item_id, qty=qty))
            inv.add_item(inv.get_inventory(collector), stack)
            sim_prod.note_collected(producer.properties, 1)
            p["dead"] = p["hidden"] = True
            _journal(pickup)
            self.float_item_gain(collector, item_id, qty)
            return qty
        return 0

    # -- turning intents into behaviour --------------------------------------
    def _apply_sim_intent(self, npc, *, fresh_assault=False) -> bool:
        """Let what this NPC *knows* override its daily schedule.

        Returns True when the intent claimed this decision tick. Every branch
        reuses a movement/combat handle the settlement AI already has
        (``_aggro_target``, ``_dest``, ``aggression``, ``sched_state``), so the
        simulation never needs its own mover or its own combat."""
        p = npc.properties
        if p.get("resurrection_used") and p.get("follow_player"):
            return False  # the raised follower's loyalty outlasts old grudges
        intent = self.director.top_intent(npc)
        if intent is None:
            p.pop("_sim_reason", None)
            p.pop("_sim_intent", None)
            return False
        # Always publish the reasoning, even for intents that do not seize
        # control — this is what the Live Simulation Inspector reads.
        p["_sim_intent"] = intent.reaction
        p["_sim_reason"] = intent.reason
        p["_sim_target"] = intent.target_name

        if intent.reaction == sim_appraisal.REPORT:
            return self._sim_go_report(npc)
        if intent.reaction == sim_appraisal.INVESTIGATE:
            stamp = p.setdefault("_investigate_since", {})
            started = stamp.setdefault(str(intent.event_id), self._law_now())
            if self._law_now() - started >= 0.25:
                return False
            p["sched_state"] = "INVESTIGATE"
            p["_dest"] = list(intent.fact["pos"])
            return True
        offender = self._sim_actor_by_key(intent.target)
        if offender is None:
            return False

        if intent.reaction in (sim_appraisal.FIGHT, sim_appraisal.ARREST):
            # The watch owns its criminal response, including self-defence.
            # Replaying an old assault fact through ordinary combat would
            # restart a chase after escape or even after accepting payment.
            if (not fresh_assault and offender is self.player_actor
                    and self._is_guard(npc) and sim_crime.is_crime(intent.fact)):
                return False
            return self._sim_engage(npc, offender)

        if intent.reaction == sim_appraisal.FLEE:
            # Park the combat AI before giving the schedule mover a refuge.
            # A victim who first fought can still panic after being wounded.
            p["triggered"] = True
            p["awake"] = False
            p.pop("_aggro_target", None)
            p.pop("_pursuit_range", None)
            base = p.pop("_base_aggression", None)
            if base is not None:
                p["aggression"] = base
            p["sched_state"] = sched.FLEE
            p["_flee"] = True
            self._set_rally(npc, False)
            p["_dest"] = self._refuge_point(npc, offender)
            return True

        if intent.reaction == sim_appraisal.CONFRONT:
            if (offender is self.player_actor and intent.fact
                    and not intent.fact.get("reported")
                    and not sim_crime.settled(self.store, intent.event_id)):
                return self._sim_go_report(npc)
            if offender is self.player_actor or offender.properties.get("dead"):
                return False
            p["sched_state"] = sched.CONFRONT
            p["_dest"] = list(offender.pos)
            return True

        # MOURN / WARM / IGNORE colour how an NPC feels and reads in the
        # inspector, but they do not seize the body — grief should not freeze a
        # town for a week, and gratitude is expressed through disposition.
        return False

    def _sim_engage(self, npc, offender) -> bool:
        """Send *npc* after *offender* using the engine's live combat AI."""
        p = npc.properties
        p["awake"] = True
        p["triggered"] = False
        p["sched_state"] = sched.COMBAT
        p.pop("_flee", None)
        self._set_rally(npc, False)
        if offender is self.player_actor:
            # The engine MonsterAI hunts the player when an actor is hostile.
            self._remember_aggression(p)
            p["aggression"] = "hostile"
            p["wake_on_sight"] = True
            p["_pursuit_range"] = RETALIATION_PURSUIT_RANGE
            p.pop("_aggro_target", None)
        else:
            p["_aggro_target"] = id(offender)
        return True

    def _sim_go_report(self, npc) -> bool:
        """Walk a witness to the nearest guard so they can give their account.

        The report itself is resolved by the director when the two are close
        enough — so a witness cut down on the way never testifies, and one who
        makes it does. That is the whole mechanism."""
        p = npc.properties
        guard = self._nearest_guard(npc)
        if guard is None:
            p["sched_state"] = sched.REPORT
            post = self._nearest_in(self._markers_of_kind("guardpost"), npc)
            if post is not None:
                p["_dest"] = list(post.pos)
            else:
                p.pop("_dest", None)
            return True
        if self._dist2d(npc.pos, guard.pos) <= REPORT_ARRIVE_RADIUS:
            p["sched_state"] = sched.REPORT
            p.pop("_dest", None)
            return True
        p["sched_state"] = sched.REPORT
        p["_dest"] = list(guard.pos)
        return True

    def _decide(self, npc) -> None:
        if npc.properties.get("multiplayer_player"):
            return
        p = npc.properties
        if p.get("resurrection_used") and p.get("follow_player"):
            self._guard_raised_follower(npc)
            return
        if (p.get("_journey") and not p.get("_flour_driving")
                and not p.get("_arrest_state") and self.living is not None):
            return          # a traveller: its party is driven by game/living
        if p.get("away_on_journey"):
            return          # away on a trip; a stand-in walks the road
        # Wounded (or a caster run dry) with a potion in the pack: drink it,
        # in a fight as much as out of one. It takes no turn of its own.
        drink = getattr(self, "_npc_drink", None)
        if drink is not None:
            drink(npc)

        # Arrest movement is owned by the runtime, not the normal schedule or
        # MonsterAI. The guard remains visible and walks to the player/prison.
        arrest_state = p.get("_arrest_state")
        if arrest_state in ("approach", "ready", "escorting") and self._is_combatant(npc):
            # A real enemy outranks a warrant: a guard on his way to arrest
            # the player still cuts down the bandits chasing them first, and
            # picks the arrest up again afterwards.
            enemy = self._nearest_hostile(npc, self._defend_sight(p))
            if enemy is not None:
                if p.get("sched_state") != sched.COMBAT:
                    self.flash_head_mark(npc, "!")
                self._engage(npc, enemy)
                return
        if arrest_state == "pursuit":
            row = self.law.record(self._arrest_region)
            if row["last_pos"] is not None:
                p["_dest"] = list(row["last_pos"])
            p["sched_state"] = "SEARCH" if row["phase"] == "search" else "PURSUE"
            return
        if arrest_state in ("approach", "ready", "escorting"):
            p["triggered"] = True
            p["awake"] = False
            p["sched_state"] = ("ARREST_APPROACH" if arrest_state == "approach"
                                  else "ARREST_READY" if arrest_state == "ready"
                                  else "ESCORT")
            if arrest_state == "approach":
                last_pos = p.get("_law_last_pos")
                if last_pos is not None:
                    p["_dest"] = list(last_pos)
            elif arrest_state == "ready":
                p.pop("_dest", None)
            else:
                prison_pos = self._prison_position()
                if prison_pos is not None:
                    p["_dest"] = prison_pos
            return

        # (a) FACTION + COMBAT CAPABILITY: an actively hostile combatant is the
        #     engine MonsterAI's job (it is live), so leave it be.
        if str(p.get("aggression")) == "hostile" and not p.get("triggered", False):
            p["sched_state"] = sched.COMBAT
            return

        combatant = self._is_combatant(npc)

        # (b) A defending combatant (e.g. a guard) un-parks into the core AI when
        #     a faction-hostile enemy is near, and re-parks to its post after.
        if combatant:
            defend_sight = self._defend_sight(p)
            subduing = p.get("_subduing")
            if subduing is not None:
                target = next((t for t in self._actors if id(t) == subduing), None)
                if target is None or self._subdued(target):
                    if target is not None:
                        self._break_up(npc, target)
                    else:
                        p.pop("_subduing", None)
                    return
            enemy = self._nearest_hostile(npc, defend_sight)
            brawler = None
            if enemy is None:
                # Nothing his faction calls an enemy — but a fight happening in
                # front of a guard is still his business, whoever is in it.
                brawler = enemy = self._fight_to_break_up(npc, defend_sight)
            if brawler is not None and self._is_guard(npc) and \
                    not factions.is_hostile(p.get("faction") or p.get("team"),
                                            brawler.properties.get("faction")
                                            or brawler.properties.get("team")):
                # One of his own townsfolk in a scuffle: he breaks it up --
                # wades in, and once the fight is knocked out of them, stops.
                # A watchman does not kill a man for a brawl.
                opponent_id = brawler.properties.get("_aggro_target")
                opponent = next((t for t in self._actors if id(t) == opponent_id), None)
                if self._subdued(brawler) or (opponent is not None
                                              and self._subdued(opponent)):
                    # Somebody is already down: the brawl is over.
                    self._break_up(npc, brawler)
                    return
                p["_subduing"] = id(brawler)
            else:
                p.pop("_subduing", None)
            if enemy is not None:
                # Give the core MonsterAI the exact intruder found by the
                # settlement scan. This avoids waiting for a second perception
                # pass and makes a returning bandit immediately actionable.
                if p.get("sched_state") != sched.COMBAT and self._is_guard(npc):
                    self.flash_head_mark(npc, "!")
                    self.bark(npc, self.rng.choice(
                        BREAK_UP_SHOUTS if brawler is not None else CHARGE_SHOUTS))
                self._engage(npc, enemy)
                return
            elif p.get("sched_state") == sched.COMBAT:
                p.pop("_aggro_target", None)
                p.pop("_subduing", None)
                p["triggered"] = True
                p["awake"] = False
        else:
            # (c) CIVILIAN CONFIDENCE: a non-combatant's response to threats
            #     is driven by a per-NPC confidence score, not a binary guard
            #     check.  Confidence depends on courage, nearby friendlies,
            #     guards, already-rallied civilians, hostiles, and casualties.
            threat = self._nearest_hostile(npc, FLEE_SIGHT)
            if threat is not None:
                conf = self._civilian_confidence(npc, threat)
                was_rallied = p.get("_rally", False)
                rally_thresh = _RALLY_THRESHOLD - (0.15 if was_rallied else 0.0)
                if conf >= rally_thresh:
                    p["triggered"] = False
                    p["awake"] = True
                    p["sched_state"] = sched.RALLY
                    self._set_rally(npc, True)
                    p.pop("_flee", None)
                    return
                if conf >= _FLEE_THRESHOLD:
                    p["sched_state"] = sched.ALERT
                    self._set_rally(npc, False)
                    p.pop("_flee", None)
                    p.pop("_dest", None)
                    return
                p["sched_state"] = sched.FLEE
                p["_flee"] = True
                self._set_rally(npc, False)
                p["_dest"] = self._refuge_point(npc, threat)
                return
            if p.get("_rally"):
                p["triggered"] = True
                p["awake"] = False
                self._set_rally(npc, False)
            p.pop("_flee", None)

        # (c.7) REACTIVE SIMULATION: nothing physically urgent is happening —
        #     no arrest, no enemy in reach, nothing to flee from. Now what this
        #     actor *knows* gets its say. A witness walks to the watch; a
        #     grieving brother goes after the killer; a coward stays hidden.
        #     Deliberately placed after the immediate combat/flee reactions (a
        #     bandit in the square outranks a week-old grudge) and before the
        #     schedule, because a person with a reason does not go to work.
        if self._apply_sim_intent(npc):
            return

        # (b.5) COMPANION FOLLOW: nothing more urgent above claimed this tick
        #     (not arrested, not itself hostile, no nearby enemy to defend
        #     against/flee from) — a follow_player NPC walks to keep pace
        #     with the player instead of running its normal schedule. This is
        #     deliberately placed *after* the combat/flee returns above so a
        #     fight or flight response always wins, and *before* the normal
        #     schedule evaluation below so it isn't overridden by e.g. a
        #     work/home schedule entry.
        if p.get("follow_player", False):
            self._follow_player_dest(npc)
            return

        entry = self._schedule_entry(npc)
        if entry is None:
            self._idle_or_wander(npc)
            return
        state = entry.get("state", sched.IDLE)
        loc_key = entry.get("location", "home")

        # (c.5) NEEDS: for civilian townsfolk, advance persistent fatigue/hunger
        #     with the hours that have passed and let a strong need bend the
        #     authored plan — an exhausted farmer naps, a hungry worker slips
        #     home to eat — so no two days play out identically. Combatants
        #     (guards on duty) are exempt: they hold their posts. The base state
        #     is re-read from the schedule every tick, so an override lapses on
        #     its own once the need is met.
        if not self._is_combatant(npc):
            self._advance_needs(npc, state)
            new_state, reason = rpg_needs.apply(p, state, self.clock.hour)
            if reason:
                state = new_state
                loc_key = "home"
                p["_need_reason"] = reason
            else:
                p.pop("_need_reason", None)

        # Food and supply errands are work goals. All immediate reactions,
        # remembered intentions, companionship and urgent needs above still win.
        if p.get("flour_dependent") and self._is_combatant(npc):
            self._advance_needs(npc, state)
        if ((p.get("flour_dependent") or p.get("flour_target") or p.get("flour_job"))
                and self.flour_supply.drive(npc, state)):
            return

        if ((state == sched.WORKING or farm_work.sowing_late(self, npc))
                and farm_work.is_farmer(p)):
            if self.farm_work.drive(self, npc):
                return
        elif p.get("_farm_tool") or p.get("_farm_delivery"):
            farm_work.stop(p)

        # (d) PATROL: an on-duty guard/combatant with an authored patrol circuit
        #     walks between its markers rather than standing at one work spot, so
        #     the town has a visibly moving watch. Combat (b) pre-empts this; the
        #     guard resumes the circuit afterwards from where it left off.
        if state in (sched.WORKING, sched.GOING_TO_WORK) and p.get("patrol_markers"):
            if self._patrol(npc):
                return
        p["sched_state"] = state
        dest = self._resolve_location(npc, loc_key)
        if state == sched.IDLE:
            # At an idle point: allow a little local wandering so the town looks
            # alive rather than frozen in place.
            p["_anchor"] = list(dest) if dest is not None else list(npc.pos)
            self._idle_or_wander(npc)
        elif dest is not None:
            p["_dest"] = list(dest)
            p.pop("_wander_dest", None)
        else:
            p.pop("_dest", None)

    @staticmethod
    def _defend_sight(p) -> float:
        try:
            return max(DEFEND_SIGHT, float(p.get("sight_range", DEFEND_SIGHT)))
        except (TypeError, ValueError):
            return DEFEND_SIGHT

    def _engage(self, npc, enemy) -> None:
        """Send a combatant at *enemy* through the core combat AI."""
        p = npc.properties
        p["_aggro_target"] = id(enemy)
        p["triggered"] = False
        p["awake"] = True
        p["sched_state"] = sched.COMBAT
        p.pop("_flee", None)

    @staticmethod
    def _subdued(actor) -> bool:
        """Whether a brawler has had the fight knocked out of them."""
        p = actor.properties
        if p.get("dead"):
            return True
        if p.get("health") is None:
            return False
        try:
            hp = float(p.get("health"))
            top = float(p.get("max_health") or hp or 1)
        except (TypeError, ValueError):
            return False
        return hp <= top * SUBDUE_FRACTION

    def _break_up(self, guard, brawler) -> None:
        """End a brawl: the brawler and whoever they were fighting stand down,
        and so does the guard. Nobody dies of it."""
        calm = [brawler]
        target_id = brawler.properties.get("_aggro_target")
        for t in self._actors:
            if id(t) == target_id or t.properties.get("_aggro_target") == id(brawler):
                calm.append(t)
        for t in calm:
            tp = t.properties
            if tp.get("dead") or t is self.player_actor:
                continue
            tp.pop("_aggro_target", None)
            if not self._natively_hostile(tp):
                tp["triggered"] = True
                tp["awake"] = False
                base = tp.pop("_base_aggression", None)
                tp["aggression"] = base if base else (
                    "defensive" if tp.get("combatant") else "passive")
        gp = guard.properties
        gp.pop("_aggro_target", None)
        gp.pop("_subduing", None)
        gp["triggered"] = True
        gp["awake"] = False
        gp["sched_state"] = sched.IDLE
        self.bark(guard, self.rng.choice(SUBDUED_SHOUTS))

    # ---------------------------------------------------------------- barks
    def bark(self, thing, text, seconds: float = BARK_SECONDS) -> None:
        """Have *thing* say *text* aloud for a moment, over its head. Only
        those near enough to be on screen bother; the HUD draws them."""
        if thing is None or not text:
            return
        ppos = self._player_pos()
        if ppos is not None and self._dist2d(thing.pos, ppos) > BARK_RADIUS:
            return
        import time as _time
        barks = self.__dict__.setdefault("barks", {})
        barks[id(thing)] = (thing, str(text), _time.monotonic() + float(seconds))
        # A shout ("Get them!", "Help me!") carries: anyone who can hear it
        # within earshot comes to look (game/noise.py), once in a while.
        if str(text).rstrip().endswith("!") and thing is not self.player_actor:
            now = _time.monotonic()
            props = getattr(thing, "properties", None)
            if isinstance(props, dict) and now >= props.get("_yelled_at", 0.0) + 3.0:
                props["_yelled_at"] = now
                from .noise import YELL_NOISE
                make_noise = getattr(self, "make_noise", None)
                if make_noise is not None:
                    make_noise(list(thing.pos), YELL_NOISE, "yell")

    def cutscene_line(self, kind, thing, text, seconds=None) -> None:
        """A cutscene's SAY or THINK keyframe (Fio's ``cutscene.line``): the
        line over *thing*'s head wherever it stands -- the camera, not the
        player, is what is watching -- and ahead of anyone's own chatter."""
        if thing is None or not text:
            return
        import time as _time
        think = str(kind or "").lower() == "think"
        default = THOUGHT_SECONDS if think else BARK_SECONDS
        try:
            seconds = float(seconds) if seconds is not None else default
        except (TypeError, ValueError):
            seconds = default
        store = self.__dict__.setdefault("thoughts" if think else "barks", {})
        store[id(thing)] = (thing, str(text), _time.monotonic() + max(0.1, seconds))
        self.__dict__.setdefault("_scripted_lines", set()).add(id(thing))

    def cutscene_started(self) -> None:
        """A cutscene begins (Fio's ``cutscene.started``): the chatter that
        was up -- said, thought or about to be said -- is dropped, so the
        scene opens on its own lines only."""
        for store in ("barks", "thoughts", "_bark_queue", "_scripted_lines"):
            self.__dict__.pop(store, None)

    def _scripted_first(self, lines):
        """*lines* (``[(thing, text, left)]``) with a cutscene's own first, so
        the HUD's cap on how many it shows never drops one. An actor is
        forgotten as scripted once it has nothing said or thought left up."""
        scripted = self.__dict__.get("_scripted_lines")
        if not scripted:
            return lines
        up = set(self.__dict__.get("barks") or ()) | set(self.__dict__.get("thoughts") or ())
        scripted &= up
        return sorted(lines, key=lambda line: id(line[0]) not in scripted)

    def bark_later(self, thing, text, delay: float) -> None:
        """Have *thing* say *text* after *delay* seconds -- the reply in an
        exchange, so the two lines are not said at once."""
        import time as _time
        self.__dict__.setdefault("_bark_queue", []).append(
            (_time.monotonic() + float(delay), thing, str(text)))

    def live_barks(self):
        """``[(thing, text, seconds_left)]`` still being said."""
        import time as _time
        now = _time.monotonic()
        queue = self.__dict__.get("_bark_queue")
        if queue:
            due = [q for q in queue if q[0] <= now]
            self._bark_queue = [q for q in queue if q[0] > now]
            for _at, thing, text in due:
                if not thing.properties.get("dead"):
                    self.bark(thing, text)
        barks = self.__dict__.get("barks") or {}
        out = []
        for key, (thing, text, until) in list(barks.items()):
            if until <= now or thing.properties.get("dead"):
                barks.pop(key, None)
                continue
            out.append((thing, text, until - now))
        return self._scripted_first(out)

    # -------------------------------------------------------------- floats
    def float_item_gain(self, thing, item_id, qty=1) -> None:
        """Show an item collection as ``+N <item>`` over its collector's head."""
        if qty <= 0:
            return
        item = rpg_items.get(item_id)
        name = item.name if item is not None else str(item_id).replace("_", " ")
        self.float_text(thing, f"+{int(qty)} {name.lower()}")

    def float_text(self, thing, text, seconds: float = FIZZLE_SECONDS,
                   after: float = 0.0) -> None:
        """Float *text* up from *thing*'s head and let it fade: a word about
        what just happened to it (an item collected or a fizzled spell) --
        *after* seconds from now, when that is the moment it becomes true
        (a dice result, once its die has landed). Like :meth:`bark`, only for
        those near enough to be on screen."""
        if thing is None or not text or getattr(thing, "pos", None) is None:
            return
        ppos = self._player_pos()
        if ppos is not None and self._dist2d(thing.pos, ppos) > BARK_RADIUS:
            return
        import time as _time
        if after > 0.0:
            pending = self.__dict__.setdefault("pending_floats", {})
            pending[id(thing)] = (thing, str(text), _time.monotonic() + float(after),
                                  float(seconds))
            return
        self.__dict__.get("pending_floats", {}).pop(id(thing), None)
        floats = self.__dict__.setdefault("floats", {})
        floats[id(thing)] = (thing, str(text), _time.monotonic() + float(seconds),
                             float(seconds))

    def attack_outcome(self, attacker, hit: bool, crit: bool = False) -> None:
        """*attacker*'s to-hit roll landed or missed: HIT or MISS floats over
        its head, the player's as much as any NPC's or animal's -- or, for a
        critical hit, "Crit!" (see :meth:`shows_crit`). It appears when the
        to-hit die in the attacker's roll box lands, never before: a result
        is not told ahead of its dice."""
        after = self._reveal_delay(attacker)
        if crit and hit:
            self.float_text(attacker, CRIT_TEXT, CRIT_FLOAT_SECONDS, after=after)
            return
        self.float_text(attacker, HIT_TEXT if hit else MISS_TEXT, ATTACK_FLOAT_SECONDS,
                        after=after)

    def _reveal_delay(self, actor, every_die: bool = False) -> float:
        """Seconds until the to-hit die in *actor*'s roll box lands -- or,
        *every_die*, the last of its dice (the damage die) -- plus
        REVEAL_PAUSE, the beat before a result is told; 0 with no box on
        screen."""
        box = self.dice_animation if actor is self.player_actor else \
            (self.__dict__.get("roll_boxes") or {}).get(id(actor))
        if not box or box.get("actor") is not actor:
            return 0.0
        try:
            from .ui import hud
            visuals = hud._prepare_dice_animation(box, box.get("result") or {})
            dice = visuals if every_die else visuals[:1]
            land = max(d["motion"]["delay"] + d["motion"]["duration"] for d in dice)
            return max(0.0, land + REVEAL_PAUSE - float(box.get("elapsed", 0.0)))
        except Exception:
            return 0.0

    def shows_crit(self, thing) -> bool:
        """Whether "Crit!" is floating over *thing* now: its speech bubble,
        bark and thought give way to it."""
        import time as _time
        now = _time.monotonic()
        entry = (self.__dict__.get("floats") or {}).get(id(thing))
        big = (CRIT_TEXT, "LUCK!", "UNLUCKY!")       # these hush its speech too
        if entry and entry[1] in big and entry[2] > now:
            return True
        waiting = (self.__dict__.get("pending_floats") or {}).get(id(thing))
        return bool(waiting) and waiting[1] in big

    def fizzled(self, thing) -> None:
        """*thing*'s spell fizzled: say so over its head, and let it be heard
        from where it stands."""
        self.float_text(thing, FIZZLE_TEXT, FIZZLE_SECONDS)
        self._spell_sound(thing, FIZZLE_SOUND)

    def cast_sound(self, thing, spell=None) -> None:
        """A caster's spell (an NPC's) worked: heard where it stands, and its
        icon shown over the caster's head."""
        self._spell_sound(thing, SPELLCAST_SOUND)
        if spell is not None:
            self.show_cast(thing, spell)

    def show_cast(self, thing, spell) -> None:
        """*thing* cast *spell*: its icon over *thing*'s head for a moment
        (:func:`cast_icon_alpha`). A new cast replaces the one shown."""
        sid = getattr(spell, "id", spell)
        if thing is None or not sid:
            return
        import time as _time
        self.__dict__.setdefault("cast_icons", {})[id(thing)] = (
            thing, str(sid), _time.monotonic())

    def live_cast_icons(self, now=None):
        """``[(thing, spell_id, alpha)]``: the cast icons up now."""
        icons = self.__dict__.get("cast_icons")
        if not icons:
            return []
        import time as _time
        now = _time.monotonic() if now is None else now
        out = []
        for key, (thing, sid, start) in list(icons.items()):
            alpha = cast_icon_alpha(now - start)
            if alpha is None or (getattr(thing, "properties", None) or {}).get("dead"):
                icons.pop(key, None)
                continue
            if alpha > 0.0:
                out.append((thing, sid, alpha))
        return out

    def _spell_sound(self, thing, sound) -> bool:
        """A spell's sound, from where its caster stands -- the player's as
        much as anyone's."""
        if thing is self.player_actor or (getattr(thing, "properties", None) or {}).get(
                "is_player"):
            return self.play_sound_at(sound, self._player_pos())
        return self.play_sound_at(sound, getattr(thing, "pos", None))

    def play_sound_at(self, name: str, pos, volume: float = 1.0,
                      radius: float = 900.0) -> bool:
        """Play a sound from ``assets/sounds`` at world *pos*: louder the
        nearer it is, nothing beyond *radius*. Skipped, as interface sounds
        are, when the file is not there. Returns whether it was queued."""
        if pos is None:
            return False
        game_state = getattr(self.logic, "game_state", None)
        queue = getattr(game_state, "queue_sound", None)
        if queue is None or not sound_available(name):
            return False
        queue({"file": name, "volume": float(volume), "radius": float(radius),
               "position": [float(pos[0]), float(pos[1]), float(pos[2])]})
        return True

    def live_floats(self):
        """``[(thing, text, seconds_left, seconds_total)]`` still floating."""
        import time as _time
        now = _time.monotonic()
        floats = self.__dict__.setdefault("floats", {})
        pending = self.__dict__.get("pending_floats") or {}
        for key, (thing, text, start, total) in list(pending.items()):
            if start <= now:                     # its moment has come
                del pending[key]
                floats[key] = (thing, text, start + total, total)
        out = []
        for key, (thing, text, until, total) in list(floats.items()):
            if until <= now or getattr(thing, "pos", None) is None:
                floats.pop(key, None)
                continue
            out.append((thing, text, until - now, total))
        return out

    # ---------------------------------------------------------- conversation
    # ------------------------------------------------------------ alignment
    def _player_deed(self, deed, note=""):
        """Move the player's alignment by *deed*; a big shift is announced."""
        c = self.game.character
        before = rpg_align.tier(c.alignment)
        delta = rpg_align.player_deed(c, deed, self.clock.day, note)
        if not delta:
            return 0.0
        text = rpg_align.DEEDS[deed][1]
        self.game.message(f"Alignment {delta:+.1f}: you {text}.")
        after = rpg_align.tier(c.alignment)
        if after != before:
            self.notify(f"You are now {after}.", 5.0)
        elif abs(delta) >= 3:
            self.notify(f"Alignment {delta:+.0f}: you {text}.", 3.0)
        return delta

    def _alignment_event(self, event) -> None:
        """The simulation's record of what the player did (theft, assault,
        healing, gifts) moves their alignment. Killings are judged in
        :meth:`_alignment_kill`, where both bodies are to hand."""
        if event.actor != self.player_key:
            return
        deed = {"theft": "theft", "lockpick": "lockpick", "attack": "assault"}.get(event.kind)
        if deed is not None and not event.is_crime:
            deed = None
        if event.kind == "heal" and event.target and event.target != self.player_key:
            deed = "heal_other"
        elif event.kind == "gift":
            deed = "gift"
        if deed is not None:
            self._player_deed(deed)

    def _alignment_kill(self, killer, victim, by_player, crime) -> None:
        """A death moves its killer's alignment -- the player's or an NPC's
        -- by what the victim was. Killing something that was menacing the
        defenceless counts double, and an NPC who sinks far enough falls from
        grace and turns outlaw."""
        vp = victim.properties
        hostile = str(vp.get("aggression")) == "hostile"
        if by_player:
            deed = rpg_align.kill_deed(vp, hostile_to_killer=hostile, crime=crime)
            if deed:
                self._player_deed(deed)
            if deed in ("slay_brigand", "slay_monster") and self._menaced_innocents(victim):
                self._player_deed("defend")
            return
        kp = getattr(killer, "properties", None)
        if not isinstance(kp, dict):
            return
        enemy = factions.is_hostile(kp.get("faction") or kp.get("team"),
                                    vp.get("faction") or vp.get("team"))
        deed = rpg_align.kill_deed(vp, hostile_to_killer=enemy or hostile)
        if not deed:
            return
        _value, fell = rpg_align.npc_deed(kp, deed)
        if fell:
            self._fall_from_grace(killer)

    def _menaced_innocents(self, victim) -> bool:
        """Whether *victim* fell among townsfolk it threatened."""
        for t in self.npcs():
            tp = t.properties
            if (t is victim or tp.get("dead") or self._is_combatant(t)
                    or str(tp.get("aggression")) == "hostile"
                    or str(tp.get("type", "")).lower() != "npc"):
                continue
            if self._dist2d(t.pos, victim.pos) <= DEFEND_RADIUS:
                return True
        return False

    def _fall_from_grace(self, npc) -> None:
        """An NPC whose deeds have made them evil leaves their people and
        turns outlaw: a brigand from now on, hostile to their old friends."""
        p = npc.properties
        p["faction"] = p["team"] = "bandits"
        p["aggression"] = "hostile"
        p["combatant"] = True
        p["triggered"] = False
        p["awake"] = True
        _journal(npc)        # who is a guard, and whose side it is on, changed
        name = p.get("display_name") or p.get("name") or "Someone"
        self.bark(npc, "No more pretending.")
        ppos = self._player_pos()
        if ppos is not None and self._dist2d(npc.pos, ppos) <= BARK_RADIUS:
            self.notify(f"{name} has fallen from grace and turned outlaw.", 5.0)

    def _with_reputation(self, tree, npc):
        """*tree* with what this NPC has heard of the player's deeds before its
        opening line -- a copy; nothing for an unremarkable reputation."""
        line = rpg_align.greeting(self.game.character.alignment,
                                  rpg_align.of_npc(npc.properties))
        if not line or not isinstance(tree, dict):
            return tree
        start = tree.get("start")
        node = (tree.get("nodes") or {}).get(start)
        if not isinstance(node, dict):
            return tree
        import copy
        tree = copy.deepcopy(tree)
        node = tree["nodes"][start]
        node["text"] = f"{line} {node.get('text', '')}".strip()
        return tree

    def _rumour_decay(self, fact):
        """How fast talk about the player fades, by the player's Charisma:
        people doubt ill of the charming and repeat their kindnesses, and
        believe the worst of the repulsive. News nobody doubts (an event kind
        tagged ``certain``: a fire) loses nothing in the telling."""
        import game.sim.events as sim_events
        if "certain" in sim_events.kind_spec(fact.get("kind", ""))["tags"]:
            return 0.0
        if fact.get("actor") != self.player_key:
            return None
        mult = rpg_fortune.RUMOUR_CHARM.get(
            rpg_cha.tier(rpg_cha.charisma_of(self.game.character)), 1.0)
        tags = sim_events.kind_spec(fact.get("kind", ""))["tags"]
        if "crime" in tags:
            return sim_knowledge.TELL_DECAY * mult
        if "social" in tags:
            return sim_knowledge.TELL_DECAY / mult
        return None

    def _on_gossip(self, speaker, listener, fact) -> None:
        """The simulation just had *speaker* tell *listener* something new:
        say it aloud, and the reply after it, when the player is near."""
        if self.__dict__.get("barks", {}).get(id(speaker)):
            return                          # already mid-sentence
        if not (self._chats(speaker) and self._chats(listener)):
            # The simulation passes knowledge to and from everyone near (the
            # player, a wolf, a dragon in its cave); only townsfolk say it
            # aloud. The player used to tell rumours in their own voice, and
            # a dragon to answer "In broad daylight? I'll keep my distance."
            return
        names = [str(t.properties.get("display_name") or t.properties.get("name") or "")
                 for t in (speaker, listener)]
        opener, reply = chatter.gossip_lines(fact, *names)
        self.bark(speaker, opener, GOSSIP_SECONDS)
        if id(speaker) in self.__dict__.get("barks", {}):
            self.bark_later(listener, reply, GOSSIP_SECONDS - BARK_FADE)

    def _chats(self, actor) -> bool:
        """Whether *actor* talks with its neighbours aloud: a townsperson
        (an NPC, not hostile), never the player -- as small talk chooses."""
        p = getattr(actor, "properties", None) or {}
        return (not p.get("is_player")
                and str(p.get("type", "")).replace("_", "").lower() == "npc"
                and str(p.get("aggression")) != "hostile" and not p.get("dead"))

    def _update_small_talk(self) -> None:
        """Now and then two townsfolk near the player who pass each other,
        with nothing more pressing on, pass the time of day."""
        rng = self.__dict__.setdefault("_chat_rng", random.Random())
        if rng.random() >= CHAT_CHANCE:
            return
        import time as _time
        now = _time.monotonic()
        talking = self.__dict__.get("barks") or {}
        free = []
        for npc in self._things_of_type("npc"):
            p = npc.properties
            if (p.get("dead") or p.get("_sim_tier", TIER_NEAR) > TIER_NEAR
                    or str(p.get("aggression")) == "hostile"
                    or str(p.get("sched_state", "")).upper() not in CHAT_STATES
                    or p.get("_chat_until", 0.0) > now or id(npc) in talking):
                continue
            free.append(npc)
        rng.shuffle(free)
        for i, a in enumerate(free):
            for b in free[i + 1:]:
                if self._dist2d(a.pos, b.pos) > CHAT_RADIUS:
                    continue
                names = [str(t.properties.get("display_name")
                             or t.properties.get("name") or "friend") for t in (a, b)]
                from . import calendar
                opener, reply = chatter.small_talk(names[0], names[1], self.clock.hour,
                                                   festival=calendar.festival(self.clock))
                self.bark(a, opener)
                if id(a) not in self.__dict__.get("barks", {}):
                    return                  # too far from the player to be heard
                self.bark_later(b, reply, BARK_SECONDS - BARK_FADE)
                a.properties["_chat_until"] = b.properties["_chat_until"] = now + CHAT_COOLDOWN
                return

    #: What a hungry resident says when they cannot get bread, by the reason
    #: the flour supply gives (game/flour_supply.py ``_food_reason``).
    FOOD_LINES = {
        "The local shop has run out of flour.": (
            "No flour at the shop again. I've had nothing but turnips for days.",
            "The shelf's bare. Not a sack of flour in the place."),
        "The local flour shop is closed.": (
            "Shop's shut, and there's nothing in my larder.",
            "Closed again. I'll go to bed hungry, then."),
        "Cannot afford flour.": (
            "Flour at that price? I can't buy it.",
            "Bread's dearer every week, and my purse isn't."),
    }
    FOOD_TALK_RADIUS = 600.0

    def _update_food_talk(self) -> None:
        """A hungry resident near the player says why they cannot get bread
        -- the shop's run dry, it's shut, it costs too much -- once for each
        reason each day. What they say is the flour supply's own reason, so the
        mill's trouble reaches the player as an empty belly in Millbrook."""
        ppos = self._player_pos()
        if ppos is None or self.dialogue is not None:
            return
        talking = self.__dict__.get("barks") or {}
        for npc in self._things_of_type("npc"):
            p = npc.properties
            reason = p.get("_food_reason")
            if (not reason or p.get("dead") or npc.pos is None or id(npc) in talking
                    or self._dist2d(npc.pos, ppos) > self.FOOD_TALK_RADIUS):
                continue
            said = f"{reason}|{self.clock.day}"
            if p.get("_food_said") == said:
                continue
            p["_food_said"] = said
            lines = self.FOOD_LINES.get(str(reason)) or (str(reason),)
            self.bark(npc, lines[(self.clock.day + len(str(p.get("name", "")))) % len(lines)],
                      VOLUNTEER_SECONDS)
            return                                 # one at a time

    def _update_volunteering(self) -> None:
        """Now and then the resident nearest the player, with nothing more
        pressing on, volunteers something they have heard -- three times as
        often at an inn. Only what they themselves believe, each thing once
        (game/sim/rumours.py); narration that changes no one's knowledge."""
        living = getattr(self, "living", None)
        if living is None or living.board is None or self.dialogue is not None:
            return
        ppos = self._player_pos()
        if ppos is None:
            return
        rng = self.__dict__.setdefault("_chat_rng", random.Random())
        here = living.board.nearest_place(ppos[0], ppos[2])
        tavern = living.board.places.get(here, {}).get("kind") == "inn"
        if rng.random() >= VOLUNTEER_CHANCE * (TAVERN_FACTOR if tavern else 1.0):
            return
        import time as _time
        now = _time.monotonic()
        talking = self.__dict__.get("barks") or {}
        best = None
        for npc in self._things_of_type("npc"):
            p = npc.properties
            if (p.get("dead") or npc.pos is None or p.get("_sim_tier", TIER_NEAR) > TIER_NEAR
                    or str(p.get("aggression")) == "hostile"
                    or str(p.get("sched_state", "")).upper() not in CHAT_STATES
                    or p.get("_rumour_until", 0.0) > now or id(npc) in talking):
                continue
            d = self._dist2d(npc.pos, ppos)
            if d <= VOLUNTEER_RADIUS and (best is None or d < best[0]):
                best = (d, npc)
        if best is None:
            return
        npc = best[1]
        npc.properties["_rumour_until"] = now + VOLUNTEER_COOLDOWN
        told = npc.properties.setdefault("_told_player", [])
        said = living.rumours(npc, 1, skip=told)
        if not said:
            return
        eid, text = said[0]
        self.bark(npc, text, VOLUNTEER_SECONDS)
        if id(npc) in self.__dict__.get("barks", {}):
            told.append(eid)

    # ---------------------------------------------------------- notice boards
    def nearest_notice_board(self, player_pos, radius: float = TALK_RADIUS):
        """The nearest ``notice_board`` thing within *radius*, or None."""
        best, best_d = None, radius * radius
        for board in self._things_of_type("notice_board"):
            if board.pos is None or board.properties.get("hidden"):
                continue
            dx, dz = board.pos[0] - player_pos[0], board.pos[2] - player_pos[2]
            if dx * dx + dz * dz < best_d:
                best, best_d = board, dx * dx + dz * dz
        return best

    def notice_board_posts(self, board) -> List[str]:
        """What is pinned to *board*: the writ on the player's head in this
        jurisdiction, the watch's appeals over reported crimes, who has set out
        from this town and why, and news travellers brought. Every post is
        something already true; reading them changes nothing."""
        posts = []
        try:
            bounty = int(self.law.bounty(self._law_region(board.pos, board)) or 0)
        except Exception:
            bounty = 0
        if bounty > 0:
            name = getattr(self.game.character, "name", "") or "the stranger"
            posts.append(f"WANTED: {name}, for crimes against this town. "
                         f"{bounty} gold to whoever brings them to the watch.")
        flour = getattr(self, "_flour_notices", None)
        if flour is not None:
            posts += flour(board)
        living = getattr(self, "living", None)
        if living is not None and living.board is not None:
            place = living.board.nearest_place(board.pos[0], board.pos[2])
            posts += living.notices(place, 3)
            posts += living.departures(place, 2)
            posts += living.board.news_at(place, 3)
        return posts

    #: How far from a notice board a flour shop posts its shelf there.
    BOARD_SHOP_RADIUS = 2500.0

    def _flour_notices(self, board) -> List[str]:
        """The flour on each nearby shop's shelf, as the shopkeeper chalks it
        up: the real stock and the real price, or none."""
        from .flour_supply import shelf_price
        from .windmills import item_stock
        out = []
        supply = getattr(self, "flour_supply", None)
        for shop in (supply.shops.values() if supply is not None else ()):
            if shop.pos is None or shop.properties.get("dead") or (
                    self._dist2d(shop.pos, board.pos) > self.BOARD_SHOP_RADIUS):
                continue
            name = shop.properties.get("display_name") or shop.properties.get("name")
            n = item_stock(shop, "flour")
            if n <= 0:
                out.append(f"FLOUR at {name}'s: none today.")
            else:
                sacks = "1 sack" if n == 1 else f"{n} sacks"
                out.append(f"FLOUR at {name}'s: {sacks}, {shelf_price(shop)} gold each.")
        return out

    def _notice_board_tree(self, board) -> Dict:
        posts = self.notice_board_posts(board)
        text = "\n\n".join(posts) if posts else "The board is bare but for old nail holes."
        return {"start": "board", "nodes": {"board": {
            "text": text, "responses": [{"text": "Step away.", "goto": "END"}]}}}

    # ----------------------------------------------------------------- grass
    def _update_grass(self) -> None:
        """Tell the terrain who walks through its grass, so the blades part
        round them and close again behind, and how far into the farming year
        the clock has come, so the wheat grows with the seasons."""
        ter = fio.terrain(self.logic)
        if ter is None or not hasattr(ter, "set_grass_pushers"):
            return
        ppos = self._player_pos()
        pushers = []
        if ppos is not None:
            pushers.append(("player", ppos[0], ppos[2], PLAYER_GRASS_RADIUS))
            near = []
            for t in self._live_actors():
                p = t.properties
                if p.get("dead") or p.get("hidden") or t.pos is None:
                    continue
                d = self._dist2d(t.pos, ppos)
                if d <= GRASS_PUSH_REACH:
                    try:
                        width = float(p.get("sprite_width", 90) or 90)
                    except (TypeError, ValueError):
                        width = 90.0
                    near.append((d, (id(t), t.pos[0], t.pos[2], max(28.0, width * 0.42))))
            near.sort(key=lambda n: n[0])
            pushers += [row for _d, row in near[:GRASS_PUSHERS - 1]]
        ter.set_grass_pushers(pushers)
        self._update_season(ter)

    # -------------------------------------------------------------- districts
    def _install_districts(self) -> None:
        """The overworld's districts (game/districts.py), when this map is
        the one they divide. Their borders are already in the map's paint
        (``python -m game.tools.bake_districts``): with them shown there is
        nothing to do. Switched off, the recorded texels are put back."""
        self.districts = None
        self._district_drawing = None
        self._district_lifted = False
        try:
            from . import districts
            state = getattr(self.logic, "editor_state", None)
            ter = fio.terrain(self.logic) if self.logic is not None else None
            found = districts.load(
                biome_weights=getattr(ter, "biome_weights_batch", None) if ter is not None else None,
                water=districts.water_boxes(getattr(state, "brushes", None) or []))
            if found.fits(getattr(state, "terrain_data", None)):
                self.districts = found
                if not self.district_borders_enabled():
                    self.set_district_borders(False)
                elif self.border_glow_enabled():
                    found.border_lines()      # traced now, under the loading bar
        except Exception as exc:              # never take the session down
            print(f"[MiniWind] districts unavailable: {exc}")

    def district_borders_enabled(self) -> bool:
        """District borders shown on the ground (GAME → "District borders",
        or the console's ``districts on|off`` this session). On by default."""
        over = self.__dict__.get("_district_borders")
        return bool(over) if over is not None else self._game_flag("district_borders")

    def _district_record(self, ter):
        """The drawing baked into this map's paint (its record), or None."""
        drawing = self.__dict__.get("_district_drawing")
        if drawing is None:
            from . import districts
            found = self.__dict__.get("districts")
            if found is not None and found.map:
                drawing = districts.Drawing.load(districts.record_path(found.map),
                                                 int(ter.TERRAIN_PAINT_RESOLUTION))
            self._district_drawing = drawing
        return drawing

    def set_district_borders(self, on: bool) -> None:
        """Show or hide the borders for this session: lift the baked ink out
        of the paint (put back exactly as it was), or lay it in again. The
        only time the borders cost anything."""
        self._district_borders = bool(on)
        ter = fio.terrain(self.logic) if self.logic is not None else None
        if ter is None or self.__dict__.get("districts") is None:
            return
        drawing = self._district_record(ter)
        if drawing is None:
            return
        lifted = bool(self.__dict__.get("_district_lifted"))
        if not on and not lifted:
            drawing.lift(ter)
            self._district_lifted = True
        elif on and lifted:
            drawing.lay(ter)
            self._district_lifted = False

    def border_glow_enabled(self) -> bool:
        """The glow along a border as the player nears it (GAME → "Border
        glow", ``[GAME] border_glow``; the console's ``districts glow on|off``
        this session). On by default; never without the borders."""
        over = self.__dict__.get("_border_glow")
        on = bool(over) if over is not None else self._game_flag("border_glow")
        return on and self.district_borders_enabled()

    def district_glow(self):
        """The border glow, updated for where the player is now, or None
        when there is nothing to draw (game/district_glow.py). Away from a
        border this is only a distance check, a few times a second."""
        found = self.__dict__.get("districts")
        if found is None or not self.border_glow_enabled():
            return None
        glow = self.__dict__.get("_district_glow")
        if glow is None:
            ter = fio.terrain(self.logic) if self.logic is not None else None
            if ter is None or not hasattr(ter, "_get_heights_batch"):
                return None
            from .district_glow import Glow
            glow = self._district_glow = Glow(found, lambda xs, zs: ter._get_heights_batch(
                np.asarray(xs, np.float32), np.asarray(zs, np.float32)))
        pos = self._player_pos()
        if pos is None:
            return None
        import time as _time
        return glow if glow.update(float(pos[0]), float(pos[2]), _time.monotonic()) > 0.0 else None

    def _restore_district_borders(self) -> None:
        """As the session ends: the map's paint as its file has it."""
        if self.__dict__.get("_district_lifted"):
            self.set_district_borders(True)

    def district_at(self, pos):
        """The district at *pos* (x, y, z), or None off the overworld."""
        found = self.__dict__.get("districts")
        if found is None or pos is None:
            return None
        return found.at(float(pos[0]), float(pos[2]))

    def _update_season(self, ter=None) -> None:
        """Grow the terrain's wheat to the clock's point in the farming year.

        Also called as the session installs, under the loading bar: the grass
        is then first grown at the right stage, rather than full-grown and
        regrown on the first tick of play (four chunks, ~0.3 s of the frame
        the world first appears in)."""
        ter = ter if ter is not None else fio.terrain(self.logic)
        if ter is None or not hasattr(ter, "set_season"):
            return
        from . import calendar
        ter.set_season(calendar.year_fraction(self.clock))

    # -------------------------------------------------------------- thoughts
    def _npc_thoughts_enabled(self) -> bool:
        """Whether to show what nearby NPCs are thinking (GAME → "Show NPC
        thoughts"). Defaults to on when unset."""
        try:
            config = self._editor_config()
            if config is None:
                return True
            return config.getboolean("GAME", "show_npc_thoughts", fallback=True)
        except (AttributeError, TypeError, ValueError):
            return True

    def think(self, thing, text, seconds: float = THOUGHT_SECONDS) -> None:
        """Show what *thing* is thinking for a moment, in a thought bubble
        over its head. Like :meth:`bark`, only those near enough to be on
        screen bother."""
        if thing is None or not text:
            return
        ppos = self._player_pos()
        if ppos is not None and self._dist2d(thing.pos, ppos) > BARK_RADIUS:
            return
        import time as _time
        thoughts = self.__dict__.setdefault("thoughts", {})
        thoughts[id(thing)] = (thing, str(text), _time.monotonic() + float(seconds))

    def live_thoughts(self):
        """``[(thing, text, seconds_left)]`` still being thought."""
        import time as _time
        now = _time.monotonic()
        thoughts = self.__dict__.get("thoughts") or {}
        out = []
        for key, (thing, text, until) in list(thoughts.items()):
            if until <= now or thing.properties.get("dead"):
                thoughts.pop(key, None)
                continue
            out.append((thing, text, until - now))
        return self._scripted_first(out)

    def _update_thoughts(self) -> None:
        """Give each actor near the player a thought whenever its reason for
        what it is doing changes: the farmer heading home because he is
        hungry, the witness going to the watch, the coward running.

        Runs on the decision pass, after the decisions it explains. An actor
        first seen mid-routine keeps quiet until something changes; one first
        seen in the middle of something urgent says so at once."""
        if not self._npc_thoughts_enabled():
            return
        for actor in self._live_actors():
            p = actor.properties
            if p.get("_sim_tier", TIER_NEAR) > TIER_NEAR or p.get("dead"):
                continue
            key, _text = mental_state.thought(p)
            previous = p.get("_thought_key")
            if key == previous:
                continue
            p["_thought_key"] = key
            if previous is None and key.split(":", 1)[0] not in mental_state.URGENT_THOUGHTS:
                continue
            target = None
            tid = p.get("_aggro_target")
            if tid is not None:
                other = next((t for t in self._actors if id(t) == tid), None)
                if other is not None:
                    op = other.properties
                    target = op.get("display_name") or op.get("name")
            _key, text = mental_state.thought(p, target)
            self.think(actor, text)

    def _decide_distant(self, npc) -> None:
        if npc.properties.get("multiplayer_player"):
            return
        """The reduced decision path for an actor outside the player's vicinity.

        What a distant townsperson still does is what the *clock* makes them do:
        their schedule turns over, their needs advance with the hours, and they
        walk to wherever that puts them. What they no longer do is look around —
        no threat scan, no confidence calculation, no fight to break up, no
        appraisal of what they know. None of that can produce anything the
        player is in a position to observe, and all of it is per-actor work that
        scales with the size of the settlement.

        Deliberately *not* skipped: an arrest in progress (the flow owns those
        actors wherever they are) and a patrol circuit (a guard who stopped
        patrolling would be found standing still on arrival). Both are cheap.

        The moment the player comes near, the actor is promoted to a live tier
        and the full path resumes from whatever state this left them in — the
        state is the same state, only reached more coarsely.
        """
        p = npc.properties
        if p.get("_journey") or p.get("away_on_journey"):
            return

        if p.get("_arrest_state"):
            self._decide(npc)              # the arrest flow owns this one
            return

        # A witness already carrying testimony keeps walking off screen. This
        # only follows existing knowledge; it performs no distant perception.
        if p.get("sched_state") == sched.REPORT:
            if self._apply_sim_intent(npc):
                return

        if str(p.get("aggression")) == "hostile" and not p.get("triggered", False):
            p["sched_state"] = sched.COMBAT
            return

        entry = self._schedule_entry(npc)
        if entry is None:
            # Nothing authored: leave them where they are rather than paying for
            # a wander nobody can see.
            p.pop("_dest", None)
            return
        state = entry.get("state", sched.IDLE)
        loc_key = entry.get("location", "home")

        if not self._is_combatant(npc):
            self._advance_needs(npc, state)
            new_state, reason = rpg_needs.apply(p, state, self.clock.hour)
            if reason:
                state = new_state
                loc_key = "home"
                p["_need_reason"] = reason
            else:
                p.pop("_need_reason", None)

        # Food and supply errands are work goals. All immediate reactions,
        # remembered intentions, companionship and urgent needs above still win.
        if p.get("flour_dependent") and self._is_combatant(npc):
            self._advance_needs(npc, state)
        if ((p.get("flour_dependent") or p.get("flour_target") or p.get("flour_job"))
                and self.flour_supply.drive(npc, state)):
            return

        if ((state == sched.WORKING or farm_work.sowing_late(self, npc))
                and farm_work.is_farmer(p)):
            # Farm work and wheat deliveries continue outside the camera too.
            if self.farm_work.drive(self, npc):
                return
        elif p.get("_farm_tool") or p.get("_farm_delivery"):
            farm_work.stop(p)
        if state in (sched.WORKING, sched.GOING_TO_WORK) and p.get("patrol_markers"):
            if self._patrol(npc):
                return
        p["sched_state"] = state
        dest = self._resolve_location(npc, loc_key)
        if dest is not None:
            p["_dest"] = list(dest)
            p.pop("_wander_dest", None)
        else:
            # An idle actor with nowhere authored simply stands: the local
            # wander exists to make the town look alive, and nobody is looking.
            p.pop("_dest", None)

    def _schedule_entry(self, npc):
        """The NPC's schedule entry in effect, cached until it can change.

        A schedule is a table of timestamps, so its answer only moves when the
        clock crosses the next entry's hour — but it used to be re-derived (and
        the table re-sorted) for every NPC on every decision pass. The entry and
        the window it holds for are cached on the NPC and re-asked only when the
        clock leaves that window, which is the difference between a schedule
        that transitions on events and one that is continuously recalculated.
        """
        p = npc.properties
        schedule = p.get("schedule") or ()
        hour = self.clock.hour
        cached = p.get("_sched_entry_cache")
        if (cached is not None and cached[3] == len(schedule)
                and sched.window_holds(hour, cached[1], cached[2])):
            return cached[0]
        entry, start, end = sched.evaluate_window(schedule, hour)
        p["_sched_entry_cache"] = (entry, start, end, len(schedule))
        return entry

    def _follow_player_dest(self, npc) -> None:
        """Set (or clear) a follow_player companion's destination so it keeps
        pace with the player. Called from _decide once combat/flee checks
        for this tick have already run and found nothing to react to.

        Walks to just inside its leash (``follow_distance``) rather than
        exactly onto the player's position, so a companion settles beside
        the player instead of jostling for the same spot.
        """
        p = npc.properties
        coop=getattr(self,"coop",None)
        owner=coop.context_by_key(p.get("resurrected_by","")) if coop is not None else None
        if owner is not None and owner.session is not self:
            return owner.session._follow_player_dest(npc)
        p["sched_state"] = sched.FOLLOW
        ppos = self._player_pos()
        if ppos is None:
            p.pop("_dest", None)
            return
        leash = float(p.get("follow_distance", FOLLOW_DISTANCE))
        dx = ppos[0] - npc.pos[0]
        dz = ppos[2] - npc.pos[2]
        dist = math.hypot(dx, dz)
        if p.get("resurrection_used") and dist < RAISED_PERSONAL_SPACE:
            if dist < 1e-3:
                forward = self._player_forward()
                ux, uz = -forward[0], -forward[2]
            else:
                ux, uz = -dx / dist, -dz / dist
            p["_dest"] = [ppos[0] + ux * RAISED_PERSONAL_SPACE * 1.6,
                          npc.pos[1], ppos[2] + uz * RAISED_PERSONAL_SPACE * 1.6]
            return
        if dist <= leash:
            p.pop("_dest", None)
            return
        ux, uz = dx / dist, dz / dist
        stop_at = leash * 0.6
        p["_dest"] = [ppos[0] - ux * stop_at, npc.pos[1], ppos[2] - uz * stop_at]

    def _guard_raised_follower(self, npc) -> None:
        """Defend the caster's immediate area and break off any distant chase."""
        p = npc.properties
        pos = self._player_pos()
        if pos is None or p.get("dead"):
            return
        distance = self._dist2d(pos, npc.pos)
        enemy, best = None, RAISED_DEFEND_RADIUS
        if RAISED_PERSONAL_SPACE <= distance <= RAISED_LEASH:
            for actor in self._actors or fio.things(self.logic):
                ap = actor.properties
                if actor is npc or ap.get("dead") or ap.get("hidden"):
                    continue
                attacks_caster = (ap.get("aggression") == "hostile" or
                                  ap.get("_aggro_target") in
                                  (id(fio.player(self.logic)), id(self.player_actor), id(npc)))
                hostile = factions.is_hostile(factions.PLAYER,
                                              ap.get("team") or ap.get("faction"))
                if not (attacks_caster or hostile):
                    continue
                near = self._dist2d(pos, actor.pos)
                if near < best:
                    enemy, best = actor, near
        if enemy is not None:
            self._engage(npc, enemy)
            return
        p.pop("_aggro_target", None)
        p.pop("_subduing", None)
        p.pop("_pursuit_range", None)
        p["triggered"], p["awake"] = True, False
        self._follow_player_dest(npc)

    def _advance_needs(self, npc, current_state) -> None:
        """Advance a civilian NPC's persistent needs by the in-game hours passed
        since its last decision, using the state it was actually in.

        The last-advanced timestamp is a transient underscore field (dropped by
        the serializer), so a loaded save simply re-baselines on its first tick
        while the *needs themselves* — ``need_fatigue`` / ``need_hunger`` — persist
        as ordinary properties. Per-NPC appetite/stamina are seeded once here."""
        p = npc.properties
        rpg_needs.seed(p, self.rng)
        abs_now = float(self.clock.day) * 24.0 + float(self.clock.hour)
        last = p.get("_need_t")
        p["_need_t"] = abs_now
        if last is None:
            return
        try:
            hours = abs_now - float(last)
        except (TypeError, ValueError):
            return
        if hours <= 0.0:
            return
        # What the NPC has been doing since the last decision (this call runs
        # before p["sched_state"] is updated for the new decision).
        prev_state = str(p.get("sched_state") or current_state)
        rpg_needs.advance(p, hours, prev_state)

    def _idle_or_wander(self, npc) -> None:
        """Pick a nearby stroll target around the NPC's idle anchor (autonomy)."""
        p = npc.properties
        p["sched_state"] = p.get("sched_state", sched.IDLE)
        if not p.get("autonomy", True):
            p.pop("_dest", None)
            return
        anchor = p.get("_anchor") or p.get("home") or list(npc.pos)
        radius = float(p.get("wander_radius", 220.0))
        cur = p.get("_wander_dest")
        # Re-pick only when we have arrived (or have no target), so NPCs amble
        # instead of jittering — expensive decisions stay low-frequency.
        if cur is not None and self._dist2d(npc.pos, cur) > ARRIVE_RADIUS:
            p["_dest"] = list(cur)
            p["sched_state"] = sched.WANDER
            return
        ang = self.rng.uniform(0, 2 * math.pi)
        r = self.rng.uniform(0.2, 1.0) * radius
        dest = [anchor[0] + math.cos(ang) * r, npc.pos[1], anchor[2] + math.sin(ang) * r]
        p["_wander_dest"] = dest
        p["_dest"] = dest
        p["sched_state"] = sched.WANDER

    def _patrol_points(self, npc) -> List[List[float]]:
        """Resolve (and cache) an NPC's ``patrol_markers`` to world points.

        Markers are static, so the resolved circuit is cached on the NPC after
        the first lookup — no per-decision name scan of the scene. The cache
        travels in ``properties`` (a couple of coords), so it round-trips through
        save/load like any other authored state.
        """
        p = npc.properties
        cached = p.get("_patrol_pts")
        if cached:
            return cached
        pts: List[List[float]] = []
        for nm in (p.get("patrol_markers") or []):
            ent = self._find_named(str(nm))
            if ent is not None:
                pts.append([ent.pos[0], npc.pos[1], ent.pos[2]])
        if pts:
            p["_patrol_pts"] = pts
        return pts

    def _patrol(self, npc) -> bool:
        """Advance a guard along its patrol circuit; True if it set the dest.

        The waypoint index only advances on *arrival*, so the choice of where to
        walk is made once per leg — not reconsidered every decision tick — which
        keeps patrolling a low-frequency decision and stops the guard dithering.
        """
        p = npc.properties
        pts = self._patrol_points(npc)
        if not pts:
            return False
        i = int(p.get("_patrol_i", 0)) % len(pts)
        if self._dist2d(npc.pos, pts[i]) <= ARRIVE_RADIUS * 1.25:
            i = (i + 1) % len(pts)
            p["_patrol_i"] = i
        p["_dest"] = list(pts[i])
        p["sched_state"] = sched.PATROL
        p.pop("_wander_dest", None)
        return True

    def _refuge_point(self, npc, threat) -> List[float]:
        """Where a fleeing civilian runs to: the safest *real* refuge — its home,
        the nearest guard, or the nearest guard post — chosen to put the most
        distance between it and the threat. This keeps flight spatially bounded
        (a refuge inside the settlement) instead of an unbounded run away.

        If no refuge is safer than standing still (threat sits on every refuge),
        it steps a short, capped distance directly away as a last resort.
        """
        tx, tz = threat.pos[0], threat.pos[2]

        def _away(c):
            return (c[0] - tx) ** 2 + (c[2] - tz) ** 2

        home = npc.properties.get("home")
        candidates: List[List[float]] = []
        if isinstance(home, (list, tuple)) and len(home) == 3:
            candidates.append([home[0], npc.pos[1], home[2]])
        guard = self._nearest_guard(npc)
        if guard is not None:
            candidates.append([guard.pos[0], npc.pos[1], guard.pos[2]])
        post = self._nearest_in(self._markers_of_kind("guardpost"), npc)
        if post is not None:
            candidates.append([post.pos[0], npc.pos[1], post.pos[2]])

        here = _away([npc.pos[0], npc.pos[1], npc.pos[2]])
        safe = [c for c in candidates if _away(c) >= here]
        if safe:
            return max(safe, key=_away)

        # Last resort: a short, capped step away (still bounded, ~1 tile).
        px, pz = npc.pos[0], npc.pos[2]
        dx, dz = px - tx, pz - tz
        d = math.hypot(dx, dz) or 1.0
        step = min(200.0, FLEE_SIGHT)
        return [px + dx / d * step, npc.pos[1], pz + dz / d * step]

    @staticmethod
    def _is_guard(thing) -> bool:
        """A living actor who acts on crime — the settlement's law.

        Recognised by :func:`game.sim.crime.is_lawful` (guard role, the guards
        faction, or an authored ``lawful`` flag), so an authored bailiff or a
        modded temple warden is a guard everywhere at once: refuge-seeking,
        arrests and crime reporting all ask the same question."""
        p = thing.properties
        return (sim_crime.is_lawful(p) and not p.get("dead")
                and not (p.get("resurrection_used") and p.get("follow_player")))

    @staticmethod
    def _marker_kind(thing) -> str:
        p = thing.properties
        if str(p.get("type", "")).replace("_", "").lower() != "marker":
            return ""
        return str(p.get("marker_kind", "")).lower()

    def _markers_of_kind(self, kind: str) -> list:
        """Markers with the given authored ``marker_kind``, grouped and cached.

        Markers are static scenery: their kinds only change when the scene does.
        Grouping them once turns "where is the nearest guard post" from a walk
        of every entity in the world — re-normalising each one's type string —
        into a lookup plus a short list, which matters because a panicking
        townsperson asks it every decision pass.
        """
        markers = self._things_of_type("marker")
        token = (id(markers), len(markers))
        if token != self._marker_kinds_token:
            groups: Dict[str, list] = {}
            for m in markers:
                k = str(m.properties.get("marker_kind", "")).lower()
                groups.setdefault(k, []).append(m)
            self._marker_kinds = groups
            self._marker_kinds_token = token
        return self._marker_kinds.get(kind, ())

    @staticmethod
    def _nearest_in(pool, npc):
        """Nearest thing in *pool* (2D XZ), excluding *npc* itself."""
        best, best_d = None, float("inf")
        npos = npc.pos
        for t in pool:
            if t is npc:
                continue
            dx = t.pos[0] - npos[0]
            dz = t.pos[2] - npos[2]
            d = dx * dx + dz * dz
            if d < best_d:
                best, best_d = t, d
        return best

    def _nearest_guard(self, npc):
        """The nearest member of the watch, from the decision pass's snapshot."""
        return self._nearest_in((g for g in self._guards
                                 if not g.properties.get("dead")), npc)

    def _nearest_of(self, npc, predicate):
        """Nearest live thing (2D) satisfying *predicate*, excluding *npc*.

        The general form, kept for callers with a one-off predicate. The two
        that ran every decision pass — "nearest guard" and "nearest guard post"
        — have their own indexed versions above and no longer come through here.
        """
        best, best_d = None, float("inf")
        npos = npc.pos
        for t in fio.things(self.logic):
            if t is npc:
                continue
            try:
                if not predicate(t):
                    continue
            except Exception:
                continue
            dx = t.pos[0] - npos[0]
            dz = t.pos[2] - npos[2]
            d = dx * dx + dz * dz
            if d < best_d:
                best, best_d = t, d
        return best

    @staticmethod
    def _dist2d(a, b) -> float:
        return math.hypot(a[0] - b[0], a[2] - b[2])

    def _resolve_location(self, npc, key: str) -> Optional[List[float]]:
        p = npc.properties
        key = str(key or "").lower()
        if key == "home":
            home = p.get("home")
            return list(home) if isinstance(home, (list, tuple)) and len(home) == 3 else list(npc.pos)
        target = p.get("work_location") if key in ("work", "market") else key
        if isinstance(target, (list, tuple)) and len(target) == 3:
            return list(target)
        if isinstance(target, str) and target:
            ent = self._find_named(target)
            if ent is not None:
                return list(ent.pos)
        home = p.get("home")
        return list(home) if isinstance(home, (list, tuple)) and len(home) == 3 else list(npc.pos)

    def _find_named(self, name: str):
        """The first thing called exactly *name*, or None.

        Schedules ask this for every NPC on every decision pass (work places,
        patrol markers), so it reads a name -> thing dict rebuilt only when the
        scene's thing list changes, not a walk of the whole world per ask. A
        renamed thing is caught by checking the hit still carries the name."""
        things = fio.things(self.logic)
        token = (id(things), len(things))
        cached = getattr(self, "_exact_name_cache", None)
        if cached is None or cached[0] != token:
            index = {}
            for t in list(things):
                props = getattr(t, "properties", None)
                if isinstance(props, dict):
                    index.setdefault(str(props.get("name", "")), t)
            cached = self._exact_name_cache = (token, index)
        hit = cached[1].get(str(name))
        if hit is not None and str(hit.properties.get("name", "")) == str(name):
            return hit
        if hit is not None:
            self._exact_name_cache = None            # stale: a rename; rebuild next ask
        for t in things:
            if str(t.properties.get("name", "")) == name:
                return t
        return None

    def _refresh_actor_cache(self) -> None:
        """Snapshot live and dead combat actors once per decision pass.

        Also indexes the fights currently going on. An actor swinging at another
        actor carries ``_aggro_target`` — the engine sets it both when the AI
        picks a target and when a struck actor rounds on whoever hit it — so the
        fights in a settlement are already written down; this just reads them
        into pairs. Done here, once, rather than per guard: with several guards
        on duty a per-guard scan would multiply the same walk.
        """
        actors = []
        dead = []
        by_id = {}
        # PERF: walk only the actor buckets from the cached type index.
        buckets = self._type_buckets()
        for t in _chain(buckets.get("npc", ()), buckets.get("creature", ()),
                        buckets.get("monster", ())):
            tp = t.properties
            if tp.get("hidden"):
                continue
            if tp.get("dead"):
                dead.append(t)
            else:
                actors.append(t)
                by_id[id(t)] = t
        fights = []
        for t in actors:
            tp = t.properties
            # Parked actors are not run by the combat AI, so a mark left on one
            # is a memory of a fight rather than a fight. Only live ones count.
            if tp.get("triggered", False):
                continue
            target = by_id.get(tp.get("_aggro_target"))
            if target is not None:
                fights.append((t, target))
        self._actors = actors
        #: (the list above, id -> actor over it), for per-tick passes that
        #: resolve an ``_aggro_target`` id without building their own map.
        self._actors_by_id = (actors, by_id)
        self._dead_actors = dead
        self._fights = fights
        # The watch, indexed once. A frightened villager looks for the nearest
        # guard to shelter behind and a witness looks for one to report to, and
        # both used to walk every entity in the scene to find one.
        self._guards = [t for t in actors if self._is_guard(t)]

    def _fight_to_break_up(self, npc, radius: float):
        """Whom a guard should take on to stop a fight near him, or None.

        A guard only ever engaged actors his *own faction* counts as enemies, so
        two NPCs could brawl in the street right in front of two guards and
        neither would move — nothing in the fight was an enemy of the watch, so
        as far as the guards were concerned nothing was happening. This is the
        missing rule: a fight within a guard's sight is his business, whatever
        the combatants' factions.

        Who he grabs, in order: never one of the watch — guards do not wade in
        against each other — then a stranger over one of his own, so a wolf or
        an unaligned thug mauling a townsman is the one who gets it. Between two
        of his own townsfolk neither is more guilty than the other as far as the
        state here can tell (a struck actor and a deliberate attacker both carry
        the same aggro mark), so he goes for whoever is nearer, which is what
        wading into a brawl looks like anyway.

        A fight the player is in is left alone: that belongs to the arrest flow,
        which arrests rather than lynches.
        """
        fights = getattr(self, "_fights", None)
        if not fights:
            return None
        my_faction = npc.properties.get("faction") or npc.properties.get("team")
        player = self.player_actor
        npos = npc.pos

        def _dist2(actor):
            dx = actor.pos[0] - npos[0]
            dz = actor.pos[2] - npos[2]
            return dx * dx + dz * dz

        best, best_d = None, radius * radius
        for first, second in fights:
            if first is npc or second is npc:
                continue                    # he is already in this one
            if first is player or second is player:
                continue                    # the player's fights are the arrest flow's
            # Distance first: a brawl across the settlement is not this guard's
            # business, and finding that out with two subtractions is far
            # cheaper than reasoning about who is lawful and whose faction is
            # whose. With several guards on duty that reasoning was being redone
            # for every fight in the world, per guard, every decision pass.
            if _dist2(first) > best_d and _dist2(second) > best_d:
                continue
            candidates = [a for a in (first, second)
                          if not sim_crime.is_lawful(a.properties)]
            if not candidates:
                continue                    # two guards: already being handled
            if len(candidates) > 1:
                strangers = [a for a in candidates if not factions.is_friendly(
                    my_faction, a.properties.get("faction") or a.properties.get("team"))]
                candidates = strangers if len(strangers) == 1 else candidates
            offender = min(candidates, key=_dist2)
            d = _dist2(offender)
            if d < best_d:
                best, best_d = offender, d
        return best

    # ------------------------------------------------- spatial relevance
    @staticmethod
    def _tier_of(actor) -> int:
        """This actor's simulation tier.

        Read straight off the actor, where the world index stamped it during
        this tick's rebuild: a single dict get, rather than hashing ``id(actor)``
        into the index and indexing a NumPy array — which matters because the
        tick asks this once or twice for every actor in the world.

        An actor the index has not classified (a headless unit test, the very
        first tick, LOD switched off) reads TIER_NEAR — fully simulated, the
        pre-LOD behaviour — so nothing ever silently loses simulation.
        """
        return actor.properties.get("_sim_tier", TIER_NEAR)

    def _world_index(self):
        """This tick's actor index, or None.

        None when the cast is too small to be worth indexing, or when a headless
        test pokes the session through a stub with no index: the scalar scans
        below then run exactly as they would without one. A built index that
        holds no live actors is the opposite answer, and means nothing in the
        world is currently relevant.

        Resolved once per tick and cached on the session: this is asked tens of
        thousands of times a second, and a ``getattr`` chain per ask is real
        money at settlement scale.
        """
        wi = self._wi_cache
        if wi is not None:
            return wi
        if not getattr(self, "_wi_live", False):
            return None
        wi = getattr(self, "world_index", None)
        if wi is None:
            return None
        self._wi_cache = wi
        return wi

    def _rel_mask(self, wi, my_faction, want):
        """Per-row boolean: live actors whose team is *want* to *my_faction*.

        The faction predicate runs once per distinct team name in the world
        (a handful), never once per candidate pair — that collapse is why the
        settlement AI stopped spending 40% of its budget in
        :func:`game.rpg.factions.relationship`.
        """
        import numpy as _np
        key = ("rel", want, my_faction)

        def _build():
            pred = factions.is_hostile if want == "hostile" else factions.is_friendly
            tbl = wi.team_relation_table(
                lambda name: 1 if pred(my_faction, name) else 0)
            n = wi.n
            return wi.alive[:n] & (tbl[wi.team_ids[:n]] == 1)
        return wi.derived(key, _build)

    def _combatant_mask(self, wi):
        """Per-row boolean: this actor can and will fight. Game policy
        (:func:`game.sim.appraisal.is_combatant`) evaluated once per actor per
        tick and shared by every query, instead of per candidate per NPC."""
        import numpy as _np

        def _build():
            return _np.fromiter(
                (sim_appraisal.is_combatant(a.properties) for a in wi.actors),
                dtype=bool, count=wi.n)
        return wi.derived("combatant", _build)

    def _live_actors(self):
        """Every actor the engine still considers part of the live world.

        The world index is built from exactly that set, so its rows *are* the
        answer — no second walk of the scene, and nothing the streamer has
        parked is ever visited. With no index (a small world, or a headless
        test) it falls back to the cached type buckets, which is what the code
        did before tiers existed.
        """
        wi = self._world_index()
        if wi is not None:
            return wi.actors
        buckets = self._type_buckets()
        return list(_chain(buckets.get("npc", ()), buckets.get("creature", ()),
                           buckets.get("monster", ())))

    def _live_npcs(self) -> List:
        """The live actors that are NPCs and not dead — what the tick drives."""
        wi = self._world_index()
        if wi is None:
            return self.npcs()
        return self._live_of_type(wi, "npc")

    def _type_ids(self, type_name) -> frozenset:
        """``id()`` of every thing in the *type_name* bucket, cached until the
        bucket changes, so membership is one set lookup per actor rather than a
        set built per tick."""
        bucket = self._type_buckets().get(type_name, ())
        cache = self._type_id_cache
        cached = cache.get(type_name)
        if cached is None or cached[0] is not bucket or cached[1] != len(bucket):
            cached = cache[type_name] = (bucket, len(bucket),
                                         frozenset(id(t) for t in bucket))
        return cached[2]

    def _live_of_type(self, wi, type_name) -> List:
        """The index's alive rows of one type, in row order.

        The alive mask already excludes the dead and whatever Big World has
        parked, so only the resident rows are visited."""
        ids = self._type_ids(type_name)
        actors = wi.actors
        return [actors[i] for i in np.flatnonzero(wi.alive[:wi.n]).tolist()
                if id(actors[i]) in ids]

    def _rally_mask(self, wi):
        """Per-row boolean: this actor has rallied. Built once per tick, so the
        social-contagion term costs one array read per candidate rather than a
        dict probe per candidate per frightened villager."""
        import numpy as _np

        def _build():
            return _np.fromiter(
                (bool(a.properties.get("_rally")) for a in wi.actors),
                dtype=bool, count=wi.n)
        return wi.derived("rally", _build)

    def _set_rally(self, npc, rallied: bool) -> None:
        """Set/clear an NPC's rallied flag and keep the cached mask in step.

        Rally is socially contagious *within* a decision pass — a villager who
        stands his ground emboldens the next one the loop reaches — so the mask
        cannot simply be frozen at the start of the tick. Patching the one row
        keeps that immediacy at O(1) instead of rebuilding the array.
        """
        p = npc.properties
        if rallied:
            p["_rally"] = True
        else:
            p.pop("_rally", None)
        wi = self._world_index()
        if wi is None:
            return
        mask = wi._derived.get("rally")
        if mask is None:
            return
        row = wi.row_of(npc)
        if row >= 0:
            mask[row] = rallied

    def _nearest_hostile(self, npc, radius: float):
        my_faction = npc.properties.get("faction") or npc.properties.get("team")
        npos = npc.pos
        wi = self._world_index()
        if wi is not None:
            row = wi.nearest(npos[0], npos[2], radius,
                             mask=self._rel_mask(wi, my_faction, "hostile"),
                             exclude_row=wi.row_of(npc))
            return wi.actors[row] if row >= 0 else None
        best, best_d = None, radius * radius
        # Prefer the cached actor list; fall back to a full scan if a caller runs
        # outside the decision pass (e.g. a unit test poking a single tick).
        pool = self._actors or (fio.things(self.logic))
        for t in pool:
            if t is npc:
                continue
            tp = t.properties
            if tp.get("dead") or tp.get("hidden"):
                continue
            other = tp.get("team") or tp.get("faction")
            if not factions.is_hostile(my_faction, other):
                continue
            dx = t.pos[0] - npos[0]
            dz = t.pos[2] - npos[2]
            d = dx * dx + dz * dz
            if d < best_d:
                best, best_d = t, d
        return best

    def _nearest_friendly_combatant(self, npc, radius: float):
        """Find the nearest living friendly combatant (e.g. a guard) that could
        protect this NPC.  Returns None if no protector is within *radius*."""
        my_faction = npc.properties.get("faction") or npc.properties.get("team")
        npos = npc.pos
        wi = self._world_index()
        if wi is not None:
            mask = self._rel_mask(wi, my_faction, "friendly") & self._combatant_mask(wi)
            row = wi.nearest(npos[0], npos[2], radius, mask=mask,
                             exclude_row=wi.row_of(npc))
            return wi.actors[row] if row >= 0 else None
        best, best_d = None, radius * radius
        pool = self._actors or (fio.things(self.logic))
        for t in pool:
            if t is npc:
                continue
            tp = t.properties
            if tp.get("dead") or tp.get("hidden"):
                continue
            if not self._is_combatant(t):
                continue
            other = tp.get("team") or tp.get("faction")
            if not factions.is_friendly(my_faction, other):
                continue
            dx = t.pos[0] - npos[0]
            dz = t.pos[2] - npos[2]
            d = dx * dx + dz * dz
            if d < best_d:
                best, best_d = t, d
        return best

    def _civilian_confidence(self, npc, threat) -> float:
        """Per-NPC confidence score that drives flee / alert / rally decisions."""
        p = npc.properties
        my_faction = p.get("faction") or p.get("team")
        nx, nz = npc.pos[0], npc.pos[2]
        sight2 = FLEE_SIGHT * FLEE_SIGHT

        courage = float(p.get("courage", 0.3))
        dist = self._dist2d(npc.pos, threat.pos)
        distance_factor = min(dist / FLEE_SIGHT, 1.0) * 0.25

        wi = self._world_index()
        if wi is not None:
            # One radius query over the shared index, then five vectorised
            # tallies over the candidate rows — instead of a full Python walk
            # of every actor in the world per frightened villager.
            import numpy as _np
            rows = wi.rows_near(nx, nz, FLEE_SIGHT)
            self_row = wi.row_of(npc)
            if self_row >= 0 and rows.size:
                rows = rows[rows != self_row]
            hostile = self._rel_mask(wi, my_faction, "hostile")[rows]
            friendly = self._rel_mask(wi, my_faction, "friendly")[rows]
            n_hostile = int(_np.count_nonzero(hostile))
            n_friendly = int(_np.count_nonzero(friendly))
            guard_rows = rows[friendly & self._combatant_mask(wi)[rows]]
            n_guards = int(guard_rows.size)
            guards = [wi.actors[r] for r in guard_rows.tolist()]
            n_rallied = int(_np.count_nonzero(friendly & self._rally_mask(wi)[rows]))
            # Casualties are corpses of his own side in sight — `alive` excludes
            # them, so they need the dead mask and their own friendliness test.
            dead_rows = rows[wi.dead[rows]]
            if dead_rows.size:
                tbl = wi.team_relation_table(
                    lambda name: 1 if factions.is_friendly(my_faction, name) else 0)
                n_casualties = int(_np.count_nonzero(tbl[wi.team_ids[dead_rows]] == 1))
            else:
                n_casualties = 0
        else:
            n_guards = 0
            n_rallied = 0
            n_friendly = 0
            n_hostile = 0
            guards = []
            pool = self._actors or []
            for t in pool:
                if t is npc:
                    continue
                tp = t.properties
                dx = t.pos[0] - nx
                dz = t.pos[2] - nz
                if dx * dx + dz * dz > sight2:
                    continue
                other = tp.get("team") or tp.get("faction")
                if factions.is_hostile(my_faction, other):
                    n_hostile += 1
                elif factions.is_friendly(my_faction, other):
                    n_friendly += 1
                    if self._is_combatant(t):
                        n_guards += 1
                        guards.append(t)
                    if tp.get("_rally"):
                        n_rallied += 1

            n_casualties = 0
            for t in self._dead_actors:
                tp = t.properties
                other = tp.get("team") or tp.get("faction")
                if not factions.is_friendly(my_faction, other):
                    continue
                dx = t.pos[0] - nx
                dz = t.pos[2] - nz
                if dx * dx + dz * dz <= sight2:
                    n_casualties += 1

        # Group bonus is based on total nearby friendlies only. Rallied NPCs
        # are already counted in n_friendly, so adding n_rallied here would
        # double-count them; their extra influence is applied separately below
        # via the explicit n_rallied social-contagion term.
        group_bonus = min(n_friendly * 0.1, 0.45) if n_friendly >= 2 else 0.0
        # A guard people look up to steadies them more: the most charismatic
        # fighter in sight lends up to +0.36 at Charisma 100.
        lead = max((rpg_cha.core(g.properties, attr.PERSONALITY) for g in guards),
                   default=CHARISMA_LEAD_FROM)
        leadership = max(0, lead - CHARISMA_LEAD_FROM) * CHARISMA_LEAD_PER_POINT

        # The player's reputation: a hero steadies people, a butcher unnerves.
        hearten = 0.0
        ppos = self._player_pos()
        if ppos is not None and self._dist2d(npc.pos, ppos) <= FLEE_SIGHT:
            hearten = rpg_align.heartens(self.game.character.alignment)

        return (courage
                + leadership
                + hearten
                + distance_factor
                + n_guards * 0.35
                + n_rallied * 0.2
                + group_bonus
                - n_hostile * 0.55
                - n_casualties * 0.25)

    def _move(self, npc, delta: float) -> None:
        if npc.properties.get("multiplayer_player"):
            return
        p = npc.properties
        # An un-parked NPC (triggered False) is being driven by the core combat
        # AI; the runtime doesn't also push it around.
        if p.get("triggered") is False:
            return
        dest = p.get("_dest")
        if not dest:
            return
        pos = npc.pos
        if math.hypot(dest[0] - pos[0], dest[2] - pos[2]) <= ARRIVE_RADIUS:
            return
        speed = float(p.get("move_speed", NPC_WALK_SPEED)) or NPC_WALK_SPEED
        # A long walk takes the road where one helps: head for its next node
        # instead (_road_target), a little quicker once on it.
        road = (self._road_target(npc, pos, dest)
                if getattr(self, "_road_graph", None) is not None else None)
        if road is not None:
            dest, on_road = road
            if on_road:
                speed *= ROAD_SPEED
        dx = dest[0] - pos[0]
        dz = dest[2] - pos[2]
        dist = math.hypot(dx, dz)
        if dist <= 1e-3:
            return
        # A frightened villager runs while its stamina lasts, then walks
        # winded (game/npc_stamina.py). FLEE is re-decided every tick and
        # dropped once no hostile is in sight, so the run ends with the fright.
        fleeing = p.get("sched_state") == sched.FLEE
        if fleeing or p.get("_running"):
            speed *= npc_stamina.pace(p, getattr(self, "_archery_clock", 0.0), fleeing)
        # Round a wall rather than into it: once a step has been blocked (or a
        # route is being followed) head for the next corner of a route.
        nav = getattr(self, "nav", None)
        key = id(npc)
        routed = False
        if nav is not None and (p.get("_blocked_ticks") or nav.has_route(key)):
            way = nav.steer_actor(npc, pos, dest)
            wx, wz = way[0] - pos[0], way[2] - pos[2]
            wd = math.hypot(wx, wz)
            if wd <= 1e-3:
                return          # planning is queued, or the safe endpoint is reached
            dx, dz, dist = wx, wz, wd
            routed = True
        # Something small in the way is stepped round sideways (game/strafe.py),
        # facing the goal all the while; a route is the fallback, not the first
        # resort. A route being followed is left to steer.
        resting = strafe.resting(p, delta) if p.get(strafe.REST) else False
        if p.get(strafe.STATE) is not None:
            if routed:
                p.pop(strafe.STATE, None)
            elif self._strafe_tick(npc, dx, dz, dist, speed, delta):
                return
        step = min(speed * delta, dist)
        nx = pos[0] + dx / dist * step
        nz = pos[2] + dz / dist * step
        y = pos[1]
        if not self._blocked_by_wall(nx, y, nz):
            moved = True
            npc.pos = [nx, y, nz]
        elif routed or resting:
            moved = self._slide_to(npc, nx, nz)
        else:
            moved = self._glance_or_strafe(npc, nx, nz, dx / dist, dz / dist, speed, delta)
            if moved is None:
                return          # it has begun a strafe
        if not moved:
            # Nose against a wall with no way round it. Drop the destination so
            # the next decision pass picks something reachable instead of
            # grinding into the brush forever.
            blocked = int(p.get("_blocked_ticks", 0)) + 1
            p["_blocked_ticks"] = blocked
            if blocked >= NPC_BLOCKED_GIVE_UP_TICKS:
                p.pop("_dest", None)
                p.pop("_wander_dest", None)
                p["_blocked_ticks"] = 0
            return
        p["_blocked_ticks"] = 0
        # Turn to face the way it is walking (game.facing: the one heading
        # the head billboard, the weapon overlay and the 2D map all read).
        face_heading(npc, dx, dz, delta)

    # ================================================================ roads
    def _refresh_roads(self, force=False) -> None:
        """Keep the road graph true to the map's ROAD_* nodes: compared every
        :data:`ROAD_CHECK_SECONDS`, and replaced -- with every walker's road
        leg -- only when the roads differ from what it was built from."""
        import time as _time
        now = _time.monotonic()
        if not force and now - self._roads_checked < ROAD_CHECK_SECONDS:
            return
        self._roads_checked = now
        try:
            graph = self.roads.graph(self._things_of_type("path_node"))
        except Exception:
            graph = None
        if graph is not self._road_graph:
            self._road_graph = graph
            self._road_plans.clear()
        elif len(self._road_plans) > 4 * max(64, len(self._actors)):
            self._road_plans.clear()        # walkers long gone: start afresh

    def _road_target(self, npc, pos, dest):
        """Where a walker on its way to *dest* should head along the road,
        as ``((x, y, z), on_road)``; or None to walk to *dest* by itself.

        The road is taken only where it helps (game/road_nav.RoadGraph.plan),
        only in an unhurried walk -- anything in :data:`ROAD_SKIP_STATES`, a
        flight or a run leaves it at once -- and is left again at the node
        nearest the goal. Joining at a node already behind the walker is
        skipped: it heads on to the next."""
        graph = self._road_graph
        key = id(npc)
        if graph is None or len(graph) < 2:
            return None
        p = npc.properties
        if (p.get("sched_state") in ROAD_SKIP_STATES or p.get("_flee")
                or p.get("_running") or p.get("_aggro_target") is not None):
            self._road_plans.pop(key, None)
            return None
        here = (float(pos[0]), float(pos[2]))
        goal = (float(dest[0]), float(dest[2]))
        plan = self._road_plans.get(key)
        if plan is not None and plan["points"] and plan["i"] < len(plan["points"]):
            ahead = plan["points"][plan["i"]]
            if math.hypot(ahead[0] - here[0], ahead[1] - here[1]) > ROAD_LOST:
                plan = None                  # knocked well off the road
        if plan is None or math.hypot(plan["goal"][0] - goal[0],
                                      plan["goal"][1] - goal[1]) > ROAD_GOAL_SLACK:
            plan = {"goal": goal, "points": graph.plan(here, goal) or (), "i": 0}
            self._road_plans[key] = plan
        points, i = plan["points"], plan["i"]
        while i < len(points):
            node = points[i]
            gap = math.hypot(node[0] - here[0], node[1] - here[1])
            nxt = points[i + 1] if i + 1 < len(points) else None
            if gap <= ROAD_NODE_REACH or (
                    nxt is not None and math.hypot(nxt[0] - here[0], nxt[1] - here[1])
                    < math.hypot(nxt[0] - node[0], nxt[1] - node[1])):
                i += 1                       # reached it, or already past it
                continue
            break
        plan["i"] = i
        if i >= len(points):
            return None                      # off the road, on to the goal
        node = points[i]
        # On the road (and quicker for it) while within a road's width of the
        # stretch being walked.
        a = points[i - 1] if i > 0 else node
        on_road = _segment_distance(here, a, node) <= ROAD_WIDTH
        return (node[0], float(dest[1]), node[1]), on_road

    # ============================================================ bow draw
    def fist_in_hand(self) -> bool:
        """Whether the weapon in hand is a warrior's fist (game/warrior_fist.py)."""
        c = getattr(getattr(self, "game", None), "character", None)
        return c is not None and eq.equipped_id(c, rpg_items.SLOT_WEAPON) == warrior_fist.FIST

    def charge_in_hand(self, hand=None) -> bool:
        """Whether the mouse button for *hand* (``"main"``/``"off"``; None:
        either) charges what is in it: a bow's draw, which takes both hands,
        or a fist's gathered blow in the main hand (hold for the pie, release
        to loose)."""
        if self.bow_in_hand():
            return True
        return self.fist_in_hand() and hand in (None, "main")

    def bow_in_hand(self) -> bool:
        """Whether the weapon in hand is a bow."""
        c = getattr(getattr(self, "game", None), "character", None)
        w = eq.weapon(c) if c is not None else None
        return bool(w) and w.get("kind") == rpg_items.KIND_BOW

    def bow_draw_input(self, what) -> None:
        """The view's left mouse, for the bow: "press" starts drawing it,
        "release" looses the arrow, "cancel" lowers it. Handled next tick."""
        self._bow_input.append(str(what))

    def _cancel_bow_draw(self) -> None:
        if self.bow_charge is not None:
            self._bow_draw_sound(False)     # lowered without loosing: the draw stops
        self.bow_charge = None

    def _bow_draw_sound(self, start: bool) -> None:
        """Start the bow's draw sound (*start*), from the archer, or cut it off."""
        game_state = getattr(self.logic, "game_state", None)
        queue = getattr(game_state, "queue_sound", None)
        if queue is None:
            return
        if not start:
            queue({"action": "stop", "entity_id": BOW_DRAW_CHANNEL})
            return
        pos = self._player_pos()
        if pos is not None and sound_available(BOW_DRAW_SOUND):
            self._bow_sound_at = tuple(pos)
            queue({"file": BOW_DRAW_SOUND, "volume": 1.0, "radius": 900.0,
                   "position": [float(pos[0]), float(pos[1]), float(pos[2])],
                   "entity_id": BOW_DRAW_CHANNEL, "stoppable": True})

    def _update_bow_draw(self, delta) -> None:
        """Draw the bow while left mouse is held; loose on release.

        The longer it is held (up to BOW_FULL_DRAW_SECONDS) the further the
        arrow flies. Switching weapons, opening a screen or a conversation, or
        dying lowers the bow without loosing.
        """
        while self._bow_input:
            what = self._bow_input.popleft()
            if what == "press":
                if self.bow_charge is None and self._can_draw_bow():
                    self.bow_charge = 0.0
                    if not self.fist_in_hand():
                        self._bow_draw_sound(True)      # the pie is up: drawing
            elif what == "release":
                charge = self.bow_charge
                self.bow_charge = None
                if charge is not None:
                    if self.fist_in_hand():
                        warrior_fist.strike(self, charge)
                    else:
                        self._bow_draw_sound(False)
                        if self._loose_drawn_arrow(charge):
                            # From the archer, like the draw.
                            self.play_sound_at(BOW_RELEASE_SOUND, self._player_pos())
            else:
                self._cancel_bow_draw()
        if self.bow_charge is None:
            return
        c = self.game.character
        if (not self.charge_in_hand() or c.is_dead or self.open_screen is not None
                or self.dialogue is not None):
            self._cancel_bow_draw()
            return
        full = (warrior_fist.FULL_CHARGE_SECONDS if self.fist_in_hand()
                else BOW_FULL_DRAW_SECONDS)
        self.bow_charge = min(1.0, self.bow_charge + max(0.0, float(delta)) / full)
        if not self.fist_in_hand():
            self._follow_bow_draw_sound()

    def _follow_bow_draw_sound(self) -> None:
        """Keep the draw's sound on the archer as they walk while drawing."""
        pos = self._player_pos()
        last = getattr(self, "_bow_sound_at", None)
        if pos is None or (last is not None and math.dist(pos, last) < 4.0):
            return
        self._bow_sound_at = tuple(pos)
        queue = getattr(getattr(self.logic, "game_state", None), "queue_sound", None)
        if queue is not None:
            queue({"action": "move", "entity_id": BOW_DRAW_CHANNEL,
                   "position": [float(pos[0]), float(pos[1]), float(pos[2])]})

    def _can_draw_bow(self) -> bool:
        c = self.game.character
        if c.is_dead:
            return False
        if self.fist_in_hand():
            return True
        if not self.bow_in_hand():
            return False
        if eq.ammo_for(c, eq.weapon(c)) is None:
            self.notify("Out of arrows!")
            return False
        return True

    def _loose_drawn_arrow(self, charge) -> bool:
        """Loose an arrow from a bow drawn to *charge* (0..1): the further it
        was drawn, the further the arrow flies."""
        c = self.game.character
        if c.is_dead or self._attack_cooldown > 0:
            return False
        if c.stamina < 4:
            self.notify("Too exhausted to attack")
            return False
        w = eq.weapon(c)
        speed = float(w.get("speed", 1.0)) if w else 1.0
        if not self.game.fire_arrow():
            return False
        self._attack_cooldown = max(0.25, 1.0 / max(0.4, speed))
        self._attack_anim_time = 0.2
        charge = min(1.0, max(0.0, float(charge)))
        self._spawn_player_arrow_projectile(
            BOW_MIN_RANGE + (BOW_MAX_RANGE - BOW_MIN_RANGE) * charge)
        return True

    # ================================================================ zoom
    def _zoom_ceiling(self) -> float:
        cam = fio.camera(self.logic)
        limit = getattr(cam, "overhead_height_limit", None)
        top = ZOOM_MAX_HEIGHT
        if limit is not None and float(limit) > 0.0:
            top = min(top, float(limit))
        return max(ZOOM_MIN_HEIGHT, top)

    def zoom(self, notches) -> None:
        """Zoom the top-down camera by *notches* of the mouse wheel: positive
        closer to the player's head, negative further away. The camera follows
        the player, so the zoom is always centred on them."""
        if getattr(self, "coop", None) is not None:
            return  # A party's shared camera fits every connected character.
        cam = fio.camera(self.logic)
        if cam is None or not notches:
            return
        current = self.zoom_height
        if current is None:
            current = float(getattr(cam, "overhead_height", 800.0) or 800.0)
        target = current / (ZOOM_STEP ** float(notches))
        self.zoom_height = min(self._zoom_ceiling(), max(ZOOM_MIN_HEIGHT, target))

    def _ease_zoom(self, delta) -> None:
        """Glide the camera toward the height the wheel asked for, and have
        Big World cover what the camera will see from there."""
        target = self.zoom_height
        cam = fio.camera(self.logic)
        if target is None or cam is None:
            return
        if target != getattr(self, "_reach_for", None):
            self._reach_for = target
            self._fit_bigworld_reach(cam, target)
        target = min(target, self._zoom_ceiling())
        height = float(getattr(cam, "overhead_height", target) or target)
        if abs(target - height) < 0.5:
            nxt = target
        else:
            blend = 1.0 - math.exp(-max(0.0, float(delta)) / ZOOM_EASE_SECONDS)
            nxt = height + (target - height) * blend
        if nxt > height and not self._ground_ready_for(nxt):
            return      # rise only as far as the ground is built: never the void
        cam.overhead_height = nxt

    def _ground_ready_for(self, height) -> bool:
        """Whether the terrain the camera would see from *height* is built.
        Zooming out widens the view onto chunks that stream in over a few
        frames; until they are built the edges of the screen showed the void."""
        import time as _time
        terrain = fio.terrain(self.logic)
        ppos = self._player_pos()
        if terrain is None or ppos is None or not hasattr(terrain, "view_ready"):
            return True
        radius = float(height) * ARRIVAL_VIEW_SCALE
        streaming = bool(getattr(terrain, "streaming", False))
        if streaming and radius > float(getattr(terrain, "stream_radius", radius)):
            # Big World widens the stream for the zoom on its next update;
            # until then the outer ring is not even asked for. Never wait
            # for good on a map that cannot stream that far.
            since = self.__dict__.setdefault("_zoom_wait_since", _time.monotonic())
            return _time.monotonic() - since > 2.0
        self.__dict__.pop("_zoom_wait_since", None)
        return terrain.view_ready(ppos[0], ppos[2], radius)

    def _fit_bigworld_reach(self, cam, height) -> None:
        """Size Big World's resident area for the camera at *height*: the
        ground the view reaches scales with the camera's height, so it is read
        off the current footprint and scaled. Back to the map's own radius when
        that covers it."""
        try:
            fp = cam.overhead_ground_footprint()
            now = float(cam.effective_overhead_height())
        except Exception:
            return
        if not fp or now <= 0.0:
            return
        reach = float(fp[2]) if len(fp) > 2 else math.hypot(fp[0], fp[1])
        fio.set_bigworld_reach(self.logic,
                               reach * float(height) / now + ZOOM_REACH_MARGIN)

    def _ground_actors(self) -> None:
        """Stand every walking actor on the ground under it.

        The engine's AI finds the ground through brushes only, and neither it
        nor :meth:`_move` changes an actor's height on terrain: an actor kept
        the height it was placed or spawned at, so one that walked downhill,
        or stood where the ground was sculpted after it was placed, floated.
        Each actor's feet are put on :func:`fio.ground_height` -- a ray cast
        down from just above its feet onto the terrain or a floor on it --
        whenever it has moved or changed size since last time, and every
        :data:`GROUND_RECHECK_TICKS` regardless. Where nothing is found yet
        (terrain not streamed in) it is asked again next tick. Flyers are left
        in the air.
        """
        logic = self.logic
        # The index's rows are this tick's resident actors (and corpses): a
        # parked actor is hidden and still, and is grounded when it comes back.
        wi = self._world_index()
        actors = wi.actors if wi is not None else fio.monster_things(logic)
        if not actors:
            return
        seen = self._grounded
        near = GROUND_RECHECK_DIST
        tick = self._ground_tick = getattr(self, "_ground_tick", 0) + 1
        period = GROUND_RECHECK_TICKS
        with fio.monster_lock(logic) or contextlib.nullcontext():
            for t in actors:
                p = t.properties
                if p.get("monster_type") == "flying":
                    continue
                pos = t.pos
                x, y, z = float(pos[0]), float(pos[1]), float(pos[2])
                half = float(p.get("sprite_height", 128) or 128) * 0.5
                key = id(t)
                last = seen.get(key)
                if (last is not None and abs(last[0] - x) < near
                        and abs(last[1] - z) < near and abs(last[2] - y) < 0.5
                        and last[3] == half and (tick + (key >> 4)) % period):
                    continue
                ground = fio.ground_height(logic, x, z,
                                           below=y - half + GROUND_STEP_UP)
                if ground is None:
                    seen.pop(key, None)       # nothing under it yet: ask again
                    continue
                y = ground + half
                if abs(y - float(pos[1])) > 0.5:
                    t.pos = [pos[0], y, pos[2]]
                seen[key] = (x, z, y, half)

    def _navigation_revision(self):
        """Static grid and moving-obstacle revisions, without a brush scan."""
        ai = getattr(self.logic, 'monster_ai', None)
        grid = getattr(ai, '_grid', None)
        runtime = getattr(self.logic, 'mover_runtime', None)
        table = getattr(runtime, '_mover_table', None)
        groups = () if table is None else (table.movers, table.doors)
        return (id(grid), getattr(grid, 'navigation_revision', 0),
                tuple((g.version, g.position_revision) for g in groups))

    def _blocked_by_wall(self, x, y, z, margin=None) -> bool:
        """Whether an NPC-sized body at (x, y, z) would be inside a solid brush.

        Answered by the engine's spatial grid — the same one the combat AI and
        the player's own physics use, so it is a cell lookup rather than a scan
        over every brush, cheap enough to run per walking NPC per tick. With no
        grid (no play session) nothing is solid, which keeps the schedule
        testable off a live map. *margin* overrides the walker's
        :data:`NPC_WALL_MARGIN` (the combat chase asks at the engine's own).
        """
        ai = getattr(self.logic, "monster_ai", None)
        if ai is None:
            return False
        try:
            return ai._monster_overlaps_wall(float(x), float(y), float(z),
                                             NPC_WALL_MARGIN if margin is None
                                             else float(margin))
        except Exception:
            return False

    def _step_to(self, npc, nx, nz) -> bool:
        """Move *npc* to (nx, nz) if it can get there. True if it moved at all.

        Schedule-driven NPCs used to walk straight through walls: this mover set
        a position with no collision test at all, so a villager heading home cut
        through the house rather than round to the door. The step now mirrors
        what the combat AI does — take it whole if it is clear, otherwise slide
        along whichever axis is, which is what carries an actor along a wall to
        a doorway instead of sticking it to the brush.
        """
        pos = npc.pos
        y = pos[1]
        if not self._blocked_by_wall(nx, y, nz):
            npc.pos = [nx, y, nz]
            return True
        return self._slide_to(npc, nx, nz)

    def _slide_to(self, npc, nx, nz) -> bool:
        """The slide half of :meth:`_step_to`, for a step to (nx, nz) already
        found blocked: along whichever axis is clear. True if it moved."""
        pos = npc.pos
        y = pos[1]
        # Only count a slide if that axis actually changes position. When an
        # NPC heads straight into a wall, one of these candidates can be its
        # current position; treating that no-op as success clears _blocked_ticks
        # every frame, so the Navigator never gets called.
        if abs(nx - pos[0]) > 1e-6 and not self._blocked_by_wall(nx, y, pos[2]):
            npc.pos = [nx, y, pos[2]]
            return True
        if abs(nz - pos[2]) > 1e-6 and not self._blocked_by_wall(pos[0], y, nz):
            npc.pos = [pos[0], y, nz]
            return True
        return False

    def _glance_or_strafe(self, npc, nx, nz, fx, fz, speed, delta):
        """A step to (nx, nz) along unit heading (fx, fz) was stopped. A
        glancing contact slides on along the face, as before; one nearly
        head-on probes for a strafe round the obstacle (game/strafe.py).

        True if it slid; None if a strafe has begun (and taken its first
        sidestep); False if neither side is open -- the caller falls back on
        a route, and no new probe is made for a while.
        """
        pos = npc.pos
        x, y, z = pos[0], pos[1], pos[2]
        enough = strafe.STRAFE_SLIDE_FRACTION
        if (fx * fx >= enough and abs(nx - x) > 1e-6
                and not self._blocked_by_wall(nx, y, z)):
            npc.pos = [nx, y, z]
            return True
        if (fz * fz >= enough and abs(nz - z) > 1e-6
                and not self._blocked_by_wall(x, y, nz)):
            npc.pos = [x, y, nz]
            return True
        p = npc.properties
        final = p.get("_dest") or (nx, y, nz)
        prefer = strafe.prefer_side(p, fx, fz, final[0] - x, final[2] - z)
        choice = strafe.probe(self._blocked_by_wall, x, y, z, fx, fz,
                              NPC_WALL_MARGIN, prefer)
        if choice is None:
            strafe.rest(p)
            return False
        strafe.begin(p, *choice, fx, fz)
        self._strafe_tick(npc, fx, fz, 1.0, speed, delta)
        return None

    def _strafe_tick(self, npc, dx, dz, dist, speed, delta) -> bool:
        """One tick of *npc*'s strafe, heading (dx, dz)/dist toward its goal.
        True if the tick is spent (it sidestepped, or failed and falls back
        on a route next tick); False if the strafe is over and it walks on."""
        p = npc.properties
        pos = npc.pos
        spot = strafe.advance(p, self._blocked_by_wall, pos[0], pos[1], pos[2],
                              dx / dist, dz / dist, speed * strafe.STRAFE_PACE * delta,
                              delta, NPC_WALL_MARGIN)
        if spot is True:
            return False
        if spot is False:
            # Shut in that way too: a route round it from the next tick.
            p["_blocked_ticks"] = int(p.get("_blocked_ticks", 0)) + 1
            return True
        npc.pos = [spot[0], pos[1], spot[1]]
        p["_blocked_ticks"] = 0
        # Sideways, but still looking where it is going.
        face_heading(npc, dx, dz, delta)
        return True

    # ============================================================== teleport
    def cave_entrances(self):
        """``[(name, (x, y, z))]`` for every cave mouth in the loaded world,
        in cave order: where the cave's exit start stands, just outside it."""
        things = fio.things(self.logic)
        token = (id(things), len(things))
        cached = self.__dict__.get("_cave_entrances")
        if cached is not None and cached[0] == token:
            return cached[1]
        names, starts = {}, {}
        for t in things:
            p = getattr(t, "properties", None) or {}
            slug = p.get("_cave")
            if not slug:
                continue
            ttype = str(p.get("type", "")).replace("_", "").lower()
            if ttype == "marker" and p.get("place_name"):
                names[slug] = str(p["place_name"])
            elif ttype == "playerstart" or str(p.get("name", "")) == f"{slug}_exit":
                starts[slug] = (float(t.pos[0]), float(t.pos[1]), float(t.pos[2]))
        out = [(names.get(slug, slug), starts[slug]) for slug in sorted(starts)]
        self._cave_entrances = (token, out)
        return out

    def teleport_player(self, pos) -> bool:
        """Put the player at *pos* (x, y, z) at once, standing still."""
        import glm
        player = fio.player(self.logic)
        if player is None:
            return False
        player.pos = glm.vec3(float(pos[0]), float(pos[1]), float(pos[2]))
        player.velocity = glm.vec3(0, 0, 0)
        portals = getattr(self.logic, "portal_runtime", None)
        if portals is not None and hasattr(portals, "note_player_teleported"):
            portals.note_player_teleported()
        self._cancel_bow_draw()
        return True

    # ========================================================= player combat
    def _player_pos(self):
        p = fio.player(self.logic)
        if p is None:
            return None
        return [float(p.pos[0]), float(p.pos[1]), float(p.pos[2])]

    def simulation_focus(self):
        coop=getattr(self,"coop",None)
        return coop.simulation_focus() if coop is not None else self._player_pos()

    def _player_forward(self):
        p = fio.player(self.logic)
        if p is None:
            return (0.0, 0.0, 1.0)
        a = getattr(p, "angle", 0.0)
        return (math.sin(a), 0.0, math.cos(a))

    def _projectile_aim_point(self, start):
        """Where a projectile fired from *start* is sent: straight ahead, the
        way the player is facing, level with the ground (the game is played
        top-down). With mouse control on the player already faces the pointer,
        so this is the pointer's direction too. Damage resolves where the
        projectile actually lands.
        """
        fwd = self._player_forward()
        return (start[0] + fwd[0] * 1500.0, start[1], start[2] + fwd[2] * 1500.0)

    def _attackable(self, thing) -> bool:
        tp = thing.properties
        if tp.get("multiplayer_player"):
            return False
        coop = getattr(self, "coop", None)
        if coop is not None:
            context = coop.players.get(self.player_id)
            if context is not None and context.bot and context.bot_target is not thing:
                return False
        if tp.get("dead") or tp.get("hidden"):
            return False
        if tp.get("_reaper"):
            return False      # you do not get to swing at Death
        t = str(tp.get("type", "")).replace("_", "").lower()
        if t not in ("npc", "creature", "monster"):
            return False
        team = tp.get("team") or tp.get("faction")
        # Don't auto-target friends unless they've turned hostile.
        if factions.is_friendly("player", team) and str(tp.get("aggression")) != "hostile":
            # still allow if the player is deliberately aiming right at them:
            return True
        return True

    def _acquire_target(self, reach: float, aim_dot: float = AIM_DOT):
        """Nearest attackable creature within *reach* and the frontal cone.

        Deliberately ground-plane only: distance and facing are both computed
        from (x, z) alone. Camera pitch (looking up/down) never enters this
        check, so tilting the view can't affect who is targetable.
        """
        ppos = self._player_pos()
        if ppos is None:
            return None
        fwd = self._player_forward()
        best, best_d = None, reach
        px, pz = ppos[0], ppos[2]
        reach2 = reach * reach
        # Only actors can be attackable, and the HUD asks this every frame:
        # walk the resident actors, not the whole scene, and measure before
        # asking who they are.
        for t in self._live_actors():
            pos = t.pos
            dx = pos[0] - px
            dz = pos[2] - pz
            d2 = dx * dx + dz * dz
            if d2 > reach2 or not self._attackable(t):
                continue
            dist = math.sqrt(d2)
            if dist < 1e-3:
                continue
            # frontal cone (horizontal only — see docstring)
            dot = (fwd[0] * dx + fwd[2] * dz) / dist
            if dot < aim_dot:
                continue
            # rank by distance, tighter cone breaks ties toward the aim
            score = dist * (1.2 - dot * 0.2)
            if score < best_d:
                best_d = score
                best = t
        return best

    def fire_player_weapon(self, logic, mode: str) -> bool:
        """The engine's fire buttons, given MiniWind meaning.

        One button per hand, by the hand itself: the left button uses the
        left hand, the right button the right hand (see :meth:`mouse_hand`).
        The main hand's weapon strikes -- a bow looses an arrow, a crossbow a
        bolt, a staff channels its spell, a blade swings; the off hand uses
        the weapon in the shield slot, or a worn shield's bash. A two-handed
        weapon is in both hands, so either button uses it. An equipped spell
        casts from its own hand instead of using that hand's weapon.
        Returns True: MiniWind always owns the shot, so Fio's hitscan weapon
        path never runs underneath it.
        """
        c = self.game.character
        if self.modal_input_active():
            return True
        if getattr(c, "is_dead", False):
            return True
        hand = self.mouse_hand(mode)
        if eq.hand_spell(c, hand) is not None:
            self.do_cast(aim="facing", hand=hand)
            return True
        if hand == "off":
            if eq.offhand_weapon(c) is not None:
                self.do_attack("off")
            elif eq.equipped_id(c, rpg_items.SLOT_SHIELD):
                self.shield_bash()
            elif eq.is_two_handed(eq.weapon(c)):
                self.do_attack()             # both hands are on it
        else:
            self.do_attack()
        return True

    def mouse_hand(self, mode) -> str:
        """The hand a mouse button uses, ``"main"`` or ``"off"``: the left
        button (``"primary"``) the left hand, the right button the right
        hand -- whichever of them is the main hand (``Character.handed``)."""
        c = self.game.character
        return eq.relative_hand(c, "right" if mode == "secondary" else "left")

    #: A shield bash: its damage (plus a share of the shield's armour rating),
    #: stamina and recovery.
    BASH_DAMAGE = 3.0
    BASH_ARMOUR_SHARE = 0.5
    BASH_STAMINA = 8.0
    BASH_COOLDOWN = 0.9

    def shield_bash(self) -> bool:
        """The off hand's attack with a shield worn: a short, heavy shove of
        the shield into whoever is in front, trained as Block."""
        c = self.game.character
        if c.is_dead or self._offhand_cooldown > 0:
            return False
        d = eq.equipped_def(c, rpg_items.SLOT_SHIELD)
        if d is None:
            return False
        self._offhand_cooldown = self.BASH_COOLDOWN
        self._offhand_anim_time = 0.25
        if c.stamina < self.BASH_STAMINA:
            self.notify("Too exhausted to bash")
            return False
        c.spend_stamina(self.BASH_STAMINA)
        target = self._acquire_target(MELEE_REACH, aim_dot=MELEE_AIM_DOT)
        if target is None:
            return True
        damage = self.BASH_DAMAGE + float(d.get("armor_rating", 0) or 0) * self.BASH_ARMOUR_SHARE
        # A bash is an attack: d20 + attack bonus (Block skill, Strength)
        # against the target's Armour Class.
        import game.rpg.armour_class as rpg_ac
        from .diceroll import roll_check as _roll_check
        target_ac = rpg_ac.of(target.properties)
        bonus = rpg_ac.player_attack_bonus(
            c, c.skill(sk.BLOCK), melee=True,
            fatigue=c.stamina / c.max_stamina if c.max_stamina else 1.0)
        chance = rpg_ac.to_hit(bonus, target_ac)
        name = str(target.properties.get("display_name") or target.properties.get("name") or "")
        roll = _roll_check(self.game.dice, chance, f"Shield bash {name}".strip(),
                           source="combat.hit",
                           why=f"d20 {bonus:+d} (Block {c.skill(sk.BLOCK)}) vs Armour Class "
                               f"{target_ac} — {chance * 100:.0f}%",
                           context={"attack_bonus": bonus, "armour_class": target_ac})
        res = self.game._apply_hit(target.properties, {
            "hit": bool(roll["success"]), "damage": damage, "skill": sk.BLOCK,
            "difficulty": 1.0, "sneak": False, "crit": False})
        self._land_player_hit(target, res, heavy=True)
        return True

    def do_attack(self, hand: str = "main") -> bool:
        """Strike with the weapon in *hand* ("main", or "off" when dual
        wielding): swing a blade, loose an arrow or a crossbow bolt, or
        channel a staff.

        Each hand is its own attack -- its own cooldown, hit roll and damage.
        A lone weapon's swing at a close, faced target always connects; a dual
        wielder's two blades each roll to hit, so an unpractised fighter can
        land one and miss with the other."""
        from .noise import FIGHT_NOISE
        self.make_noise(self._player_pos(), FIGHT_NOISE * 0.6, "fight", player=True)
        c = self.game.character
        if eq.hand_spell(c, hand) is not None:
            return self.do_cast(aim="facing", hand=hand)
        off = hand == "off"
        cooldown = self._offhand_cooldown if off else self._attack_cooldown
        if c.is_dead or cooldown > 0:
            return False
        w = eq.hand_weapon(c, hand)
        if off and w is None:
            return False
        kind = w.get("kind", rpg_items.KIND_MELEE) if w else rpg_items.KIND_MELEE
        speed = float(w.get("speed", 1.0)) if w else 1.2
        reach = MELEE_REACH
        if kind in rpg_items.RANGED_KINDS:
            reach = BOW_REACH
        elif kind == rpg_items.KIND_STAFF:
            # a staff channels its bound spell
            return self._staff_attack(w)
        wait = max(0.25, 1.0 / max(0.4, speed))
        if off:
            self._offhand_cooldown = wait
            self._offhand_anim_time = 0.2
        else:
            self._attack_cooldown = wait
            self._attack_anim_time = 0.2   # quick forward stab, independent of cooldown
        if c.stamina < 4:
            self.notify("Too exhausted to attack")
            return False

        if kind in rpg_items.RANGED_KINDS:
            # A bow (from the keyboard) or a crossbow looses a real, physical
            # shot (see _spawn_player_arrow_projectile) rather than resolving
            # instantly: it flies, can miss by sailing past a moving target,
            # gets stopped by walls, and lands (and its damage is rolled) only
            # once it actually strikes something. A crossbow needs no draw.
            if not self.game.fire_arrow(hand=hand):
                return False   # out of ammunition: fire_arrow already said so
            self._spawn_player_arrow_projectile(hand=hand)
            return True

        # Melee gets a more forgiving cone than ranged weapons: close-quarters
        # aiming is fiddly (especially while adjusting camera pitch), so being
        # near an enemy and roughly facing them should be enough to engage.
        target = self._acquire_target(reach, aim_dot=MELEE_AIM_DOT)
        if target is None:
            # a swing at nothing still trains the weapon a touch (and costs stamina)
            c.spend_stamina(4.0)
            return True
        # Target acquisition confirmed "near + facing"; the swing then rolls
        # d20 + attack bonus against the target's Armour Class, like every
        # attack. Two weapons are two attacks, each rolling for itself.
        res = self.game.attack_creature(target.properties, hand=hand,
                                        noticed=self.has_noticed_you(target),
                                        from_behind=self.behind(target))
        self._land_player_hit(target, res)
        return True

    def attack_with_both(self) -> bool:
        """The attack key: strike with the main hand, then -- dual wielding --
        with the off hand as well, each a separate attack."""
        struck = self.do_attack()
        if (eq.offhand_weapon(self.game.character) is not None
                or eq.hand_spell(self.game.character, "off") is not None):
            struck = self.do_attack("off") or struck
        return struck

    def _land_player_hit(self, target, res, heavy=False) -> None:
        """What a landed (or missed) melee blow does: the number over the
        target, the blood, the target's anger, a kill."""
        _journal(target)     # a kill/gib changes how the target is drawn
        self._present_player_blow(target, res, heavy=heavy)

    def _present_player_blow(self, target, res, heavy=False) -> None:
        """What the player's blow does, in the order its dice tell it.

        The rules have already happened (health is down, the target is
        angry, a kill is a kill). What the player *sees* waits for the dice:
        HIT / MISS / Crit! when the to-hit die lands; the damage number, the
        blood, the jolt of the screen and the target panel's bar when the
        damage die lands too. With dice not shown, all at once."""
        hit = bool(res.get("hit"))
        self._tell_damage(res)
        self.note_combat(target, True)
        if hit and res.get("crit") and self.__dict__.get("encounters") is not None:
            self.encounters.crit(True)
        self.attack_outcome(self.player_actor, hit, crit=bool(res.get("crit")))
        if res.get("block_roll"):
            self.show_roll_box(target, res["block_roll"])     # their shield save
        told_hit = self._reveal_delay(self.player_actor)
        told_damage = self._reveal_delay(self.player_actor, every_die=True)
        if hit:
            panel = self.__dict__.get("target_panel")
            if panel is not None and res.get("health_before") is not None:
                panel.hold(target, float(res["health_before"]), told_damage)
            tag = ("sneak" if res.get("sneak")
                   else "crit" if (res.get("crit") or heavy) else "dmg")
            damage = res.get("damage", 0.0)

            def tell():
                self._gore_hit(target, damage, crit=bool(res.get("crit") or heavy),
                               killed=bool(res.get("killed")),
                               crit_kill=bool(res.get("crit_kill")))
                self.add_floater(f"-{int(damage)}", kind=tag)
            self._after_dice(told_damage, tell)
            self._provoke(target)
            if res.get("killed"):
                self._on_creature_killed(target)
        else:
            self._after_dice(told_hit, lambda: self.add_floater("miss", kind="miss"))

    def _after_dice(self, delay: float, show) -> None:
        """Run *show* (something the player sees of their own blow) *delay*
        seconds from now -- when its dice land -- or at once; sooner still if
        the player attacks again first (:meth:`_hurry_dice`)."""
        if delay <= 0.0:
            show()
            return
        import time as _time
        self.__dict__.setdefault("_reveals", []).append((_time.monotonic() + delay, show))

    def _hurry_dice(self) -> None:
        """Tell everything the player's last roll was still holding back --
        HIT / MISS / Crit!, the damage, the blood, the shake, the target's
        health bar -- now, rather than when its dice would have landed: the
        player has attacked again and the new roll is replacing it. The rules
        already happened at the blow; only the telling is brought forward."""
        reveals = self.__dict__.get("_reveals") or []
        self._reveals = []
        for _at, show in sorted(reveals, key=lambda r: r[0]):
            try:
                show()
            except Exception:
                pass
        pending = self.__dict__.get("pending_floats") or {}
        waiting = pending.pop(id(self.player_actor), None)
        if waiting is not None:
            thing, text, _start, total = waiting
            self.float_text(thing, text, total)
        panel = self.__dict__.get("target_panel")
        if panel is not None:
            panel.release()

    def _run_reveals(self) -> None:
        """Show what is due (from the game tick)."""
        reveals = self.__dict__.get("_reveals")
        if not reveals:
            return
        import time as _time
        now = _time.monotonic()
        due = [r for r in reveals if r[0] <= now]
        if not due:
            return
        self._reveals = [r for r in reveals if r[0] > now]
        for _at, show in sorted(due, key=lambda r: r[0]):
            try:
                show()
            except Exception:
                pass

    def _spawn_player_arrow_projectile(self, max_dist=BOW_MAX_RANGE, hand="main") -> None:
        """Loose a physical arrow the way the player is facing, to fly up to
        *max_dist*. Travels and collides through the same engine
        projectile pipeline a spell bolt uses, but — unlike a spell bolt —
        embeds where it lands (``embeds=True``) and resolves its own RPG
        damage on impact via an ``on_hit`` callback instead of a flat number
        baked in at fire time, so the roll happens at the moment of the
        actual physical hit."""
        lt = self.logic
        ppos = self._player_pos()
        if lt is None or ppos is None:
            return
        max_dist = float(max_dist)
        c = self.game.character
        shot = rpg_items.get(self.game._fired_ammo.get(hand)) or eq.ammo_for(c, eq.hand_weapon(c, hand))
        loosed = shot.id if shot is not None else eq.equipped_id(c, "ammo")
        sprite = arrow_sprite(loosed)
        ammo_id = loosed or DEFAULT_AMMO     # what it is, if it sticks in a barrel

        start = [ppos[0], ppos[1] + fio.projectile_body_lift(), ppos[2]]
        aim = self._projectile_aim_point(start)

        dx, dy, dz = aim[0] - start[0], aim[1] - start[1], aim[2] - start[2]
        if eq.dual_wielding(c):
            # A crossbow in each hand: neither is aimed well.
            dx, dz = _scatter(dx, dz, self.rng, rpg_combat.DUAL_WIELD_SPREAD)
        dlen = math.sqrt(dx * dx + dy * dy + dz * dz) or 1.0
        vel = [dx / dlen * ARROW_SPEED, dy / dlen * ARROW_SPEED, dz / dlen * ARROW_SPEED]

        game = self.game

        def _on_hit(hit_monster):
            res = game.resolve_arrow_hit(hit_monster.properties, hand=hand,
                                         noticed=self.has_noticed_you(hit_monster),
                                         from_behind=self.behind(hit_monster))
            _journal(hit_monster)
            self._present_player_blow(hit_monster, res)

        # A player-owned arrow: it flies past the archer, stops at its own
        # range, and resolves its RPG damage at the moment it actually hits.
        row = fio.spawn_projectile(lt, start, vel,
                                   damage=rpg_combat.base_ranged_damage(c, hand=hand, ammo=shot)
                                          * rpg_classes.damage_mult(c),
                                   lifetime=max_dist / ARROW_SPEED,
                                   max_dist=max_dist, on_hit=_on_hit,
                                   metadata={AMMO_KEY: ammo_id})
        tag = fio.projectile_tag(lt, row)
        if tag:
            self._arrow_tags[tag] = sprite
            self.trace_arrow(tag, start)

    def trace_arrow(self, tag, start) -> None:
        """Start tracing the arrow *tag*, loosed from *start*: a dotted line
        from there to wherever the arrow gets -- what it hits, or its range --
        that fades as it flies (game/ui/arrows.py)."""
        import time as _time
        start = tuple(float(v) for v in start)
        with self._arrow_trace_lock:
            now = _time.perf_counter()
            self._arrow_traces[int(tag)] = [start, start, now, now]
            self._publish_arrow_paths()

    def _publish_arrow_paths(self) -> None:
        """Drop faded traces and hand the rest to the renderer, as a new tuple
        (it reads the last one from its own thread). Caller holds
        ``_arrow_trace_lock``."""
        import time as _time
        from .ui.arrows import PATH_FADE_SECONDS, MAX_PATHS
        now = _time.perf_counter()
        traces = self._arrow_traces
        for tag in [t for t, tr in traces.items() if now - tr[3] >= PATH_FADE_SECONDS]:
            del traces[tag]
        while len(traces) > MAX_PATHS:
            del traces[next(iter(traces))]
        self.arrow_paths = tuple(tuple(tr) for tr in traces.values())

    def _split_projectiles(self, store, count):
        """Which projectiles Fio draws: all but the arrows, which the game
        draws itself. Publishes the arrows in flight as it goes.

        Called by Fio, under the monster lock, when it publishes a frame's
        projectiles (fio.set_projectile_split).
        """
        arrows = self._arrow_tags
        tags = store.tag[:count]
        bolts = self._bolt_lights
        if bolts:
            lit = np.flatnonzero(np.isin(
                tags, np.fromiter(bolts, dtype=np.int64, count=len(bolts)))).tolist()
            self._bolt_positions = {int(tags[r]): tuple(store.pos[r].tolist())
                                    for r in lit}
        # Spell bolts are drawn by the game too: a lit orb with a trail.
        bolts_drawn = self._track_spell_bolts(store, tags)
        if not arrows:
            self.arrows_in_flight = ()
            return None if bolts_drawn is None else ~bolts_drawn
        is_arrow = np.isin(tags, np.fromiter(arrows, dtype=np.int64, count=len(arrows)))
        rows = np.flatnonzero(is_arrow).tolist()
        self.arrows_in_flight = tuple(
            (tuple(store.pos[r].tolist()), tuple(store.vel[r].tolist()),
             arrows[int(tags[r])])
            for r in rows)
        # Each traced arrow's line runs on to where the arrow now is; once it
        # has hit something (or spent its range) the line ends where it was.
        traces = self._arrow_traces
        if traces:
            import time as _time
            now = _time.perf_counter()
            with self._arrow_trace_lock:
                for r in rows:
                    trace = traces.get(int(tags[r]))
                    if trace is not None:
                        trace[1] = tuple(store.pos[r].tolist())
                        trace[3] = now
                self._publish_arrow_paths()
        live = set(int(t) for t in tags[rows])
        for tag in [t for t in arrows if t not in live]:
            del arrows[tag]
        return ~(is_arrow | bolts_drawn) if bolts_drawn is not None else ~is_arrow

    def _track_spell_bolts(self, store, tags):
        """Hand the spell bolts in flight to the magic effects, which lay
        their trails and burst the ones that are gone; the mask of their rows
        (None with no bolts known)."""
        fx = self.magic_fx
        known = fx.bolt_tags()
        if not known:
            return None
        is_bolt = np.isin(tags, np.asarray(known, dtype=np.int64))
        fx.track_bolts({int(tags[r]): (tuple(store.pos[r].tolist()),
                                       tuple(store.vel[r].tolist()))
                        for r in np.flatnonzero(is_bolt).tolist()})
        return is_bolt

    # ------------------------------------------------------------ magic looks
    def spell_look(self, spell):
        """How *spell* looks (game/magic_fx.py), its editor overrides included."""
        from .magic_fx import look_for
        return look_for(getattr(spell, "id", ""), getattr(spell, "color", None),
                        getattr(spell, "element", "magic"),
                        getattr(spell, "visuals", None))

    def _magic_hands(self):
        """Live spell glows at the same physical hands as held weapons."""
        c = self.game.character
        pos = self._player_pos()
        if c.is_dead or pos is None or fio.cutscene_active(self.logic):
            return []
        from engine.overhead_sprite import WEAPON_RIGHT_OFFSET
        player = fio.player(self.logic)
        angle = float(getattr(player, "angle", 0.0))
        forward = (math.sin(angle), math.cos(angle))
        overhead = fio.is_overhead(self.logic)
        # From above the hands lie where the weapons are drawn: at the actor,
        # never lifted toward the camera (engine/overhead_sprite.py).
        height = 0.0 if overhead else \
            float(getattr(player, "camera_height", 48.0)) - 16.0
        advance = 0.0 if overhead else 60.0
        out = []
        for hand in ("main", "off"):
            spell = eq.hand_spell(c, hand)
            if spell is None:
                continue
            physical = c.handed if hand == "main" else ("left" if c.handed == "right" else "right")
            side = -1.0 if physical == "left" else 1.0
            at = (pos[0] + forward[1] * side * WEAPON_RIGHT_OFFSET + forward[0] * advance,
                  pos[1] + height,
                  pos[2] - forward[0] * side * WEAPON_RIGHT_OFFSET + forward[1] * advance)
            out.append((at, self.spell_look(spell)))
        return out + self._npc_magic_hands(pos)

    #: How far from the player an NPC's readied spells are drawn in its hands.
    NPC_HAND_GLOW_RADIUS = 2400.0

    def _npc_magic_hands(self, ppos):
        """The spells fighting NPCs hold ready, glowing in their hands as the
        player's do (game/npc_magic.py)."""
        from engine.overhead_sprite import WEAPON_RIGHT_OFFSET
        import game.npc_magic as npc_magic
        out = []
        r2 = self.NPC_HAND_GLOW_RADIUS ** 2
        for t in self._actors or ():
            p = t.properties
            if p.get("dead") or p.get("hidden") or not p.get("spells"):
                continue
            if (t.pos[0] - ppos[0]) ** 2 + (t.pos[2] - ppos[2]) ** 2 > r2:
                continue
            glows = npc_magic.hand_glows(p)
            if not glows:
                continue
            facing = heading(t)
            forward = (math.sin(facing), math.cos(facing))
            handed = str(p.get("handed", "right") or "right")
            for hand, spell in glows:
                physical = handed if hand == "main" else ("left" if handed == "right" else "right")
                side = -1.0 if physical == "left" else 1.0
                at = (t.pos[0] + forward[1] * side * WEAPON_RIGHT_OFFSET, t.pos[1],
                      t.pos[2] - forward[0] * side * WEAPON_RIGHT_OFFSET)
                out.append((at, self.spell_look(spell)))
        return out

    #: Ward effects drawn as a fresnel bubble round the player: kind -> colour.
    WARD_COLOURS = {"shield": (110, 190, 255), "fire_shield": (255, 130, 40),
                    "berserk": (255, 50, 40), "invisibility": (220, 230, 255)}

    def _magic_wards(self):
        """``[(feet, colour, kind)]``: the wards worn right now, the player's
        and every NPC caster's."""
        out = list(self.npc_magic.ward_bubbles())
        c = self.game.character
        pos = self._player_pos()
        if c.is_dead or pos is None:
            return out
        return out + [(pos, colour, kind) for kind, colour in self.WARD_COLOURS.items()
                      if c.effect_magnitude(kind) > 0]

    def _magic_cast_fx(self, spell, target=None) -> None:
        """The visible side of a cast the player just made -- and the sound
        of it, from the player, and its icon over the player's head."""
        self._spell_sound(self.player_actor, SPELLCAST_SOUND)
        self.show_cast(self.player_actor, spell)
        pos = self._player_pos()
        if pos is None:
            return
        fx = self.magic_fx
        look = self.spell_look(spell)
        fx.cast(pos, look)
        kinds = {e.get("kind") for e in (spell.effects or ())}
        if spell.delivery == rpg_magic.SELF:
            if kinds & {"restore_health", "cure_disease", "restore_magicka"}:
                fx.heal(pos, spell.color)
            if kinds & {"summon", "bound_weapon", "wisp"}:
                fx.summon(pos, spell.color)
        elif target is not None:
            fx.impact(list(target.pos), look)

    #: Out of breath, the player walks until this share of stamina is back.
    SPRINT_RECOVER_AT = 0.3

    def _sprint(self, delta: float) -> bool:
        """Whether the player is sprinting this tick (Shift held while moving,
        set by the host as ``sprint_held``): it costs stamina, and run dry the
        player is winded and held to a walk until some of it is back. Running
        trains Athletics."""
        c = self.game.character
        player = fio.player(self.logic)
        if c.stamina <= 0.0:
            self._winded = True
        elif getattr(self, "_winded", False) and c.stamina >= c.max_stamina * self.SPRINT_RECOVER_AT:
            self._winded = False
        winded = getattr(self, "_winded", False)
        if player is not None:
            player.sprint_allowed = not winded
        sprinting = bool(getattr(self, "sprint_held", False)) and not winded and not c.is_dead
        if sprinting:
            c.use_skill(sk.ATHLETICS, 0.08 * delta)
        return sprinting

    def _staff_attack(self, w) -> bool:
        """Channel a staff's bound spell (called from do_attack for KIND_STAFF)."""
        c = self.game.character
        spell_id = w.get("staff_spell", "flare")
        spell = rpg_magic.get(spell_id)
        if spell is None:
            return False
        self._attack_cooldown = 0.8
        if rpg_magic.metal_blocks(c):
            # A staff channels a spell, and metal stops that too.
            self.notify(rpg_magic.METAL_INTERFERES)
            return False
        target = self._acquire_target(BOW_REACH)
        cost = rpg_magic.cast_cost(c, spell) * 0.5   # staves are cheaper
        if not c.spend_magicka(cost):
            self.notify("Not enough magicka")
            return False
        c.use_skill(sk.OFFENSIVE, 1.0)
        self._magic_cast_fx(spell, target)
        if target is not None:
            r = self.game.resolve_spell_on_creature(spell, target.properties)
            _journal(target)
            self.note_combat(target, True)
            self._gore_hit(target, r.get("damage", 0.0), killed=bool(r.get("killed")),
                           magical=True)
            self.add_floater(f"-{int(r['damage'])}", kind="fire")
            self._provoke(target)
            if r.get("killed"):
                self._on_creature_killed(target)
        return True

    # -------------------------------------------------------------- casting
    #: Legacy programmatic aiming modes. Gameplay casts from equipped hands;
    #: there is no separate keyboard cast binding.
    CAST_AIMED = "aimed"
    CAST_FACING = "facing"

    def cast_mode(self) -> str:
        try:
            config = self._editor_config()
            mode = config.get("GAME", "cast_mode", fallback=self.CAST_AIMED) if config else None
        except (AttributeError, TypeError, ValueError):
            mode = None
        return mode if mode in (self.CAST_AIMED, self.CAST_FACING) else self.CAST_AIMED

    def cast_key(self) -> bool:
        """The cast key: cast now along the facing, or start aiming (and,
        pressed again while aiming, stop)."""
        if self.spell_aiming:
            self.cancel_spell_aim()
            return False
        c = self.game.character
        if not c.can_use_magic():
            return False                # a class without magic: K does nothing
        if not eq.spell_equipped(c, c.active_spell):
            self.notify("Equip a spell to a hand first", 2.0)
            return False
        if self.cast_mode() == self.CAST_FACING:
            return self.do_cast(aim="facing")
        spell = rpg_magic.get(c.active_spell) if c.active_spell else None
        if not c.can_use_magic() or c.is_dead or spell is None:
            return self.do_cast(aim="facing")      # says why not, as ever
        if spell.delivery == rpg_magic.SELF:
            return self.do_cast()                  # nothing to aim
        if _is_knock(spell):
            return self.arm_knock()
        self.spell_aiming = True
        return True

    def cancel_spell_aim(self) -> None:
        self.spell_aiming = False
        self.knock_aiming = False

    def cast_at(self, point, target=None, container=None) -> bool:
        """The aimed cast's click: the spell goes to *point* (a world point
        under the cursor) or at *target* (the creature clicked). Knock's
        click names the *container* under the cursor (else the one nearest
        *point*)."""
        knock = self.knock_aiming
        self.spell_aiming = False
        self.knock_aiming = False
        if knock:
            if container is None:
                where = list(target.pos) if target is not None else point
                container = unlocking.nearest_to(self, where)
            return self.do_cast(knock_pick=True, container=container)
        return self.do_cast(aim=list(target.pos) if target is not None else point,
                            target=target)

    # -- Knock: a click on a container near you, twice a day ----------------
    def _knock_key(self) -> str:
        return f"knock.uses.{self._resurrect_day()}"

    def knock_uses_today(self) -> int:
        try:
            return int(self.store.get(self._knock_key(), "0") or 0)
        except (TypeError, ValueError):
            return 0

    def arm_knock(self) -> bool:
        """Ready Knock: the cursor becomes a hand, and the next click picks
        the container (``cast_at``). Worked out for the day, it says so."""
        if self.knock_uses_today() >= unlocking.KNOCK_PER_DAY:
            self.float_text(self.player_actor, unlocking.NOT_AGAIN, 2.5)
            return False
        self.spell_aiming = True
        self.knock_aiming = True
        return True

    def _knock(self, spell, thing) -> bool:
        """Knock's click on *thing* (a container, or None): too far, not
        locked, or -- the spell worked -- unlocked through the console's
        ``unlock`` (game/unlocking.py). Missing keeps the hand up."""
        if thing is None:
            self.spell_aiming = self.knock_aiming = True      # pick again
            return False
        ppos = self._player_pos()
        if ppos is None or self._dist2d(thing.pos, ppos) > unlocking.KNOCK_REACH:
            self.float_text(self.player_actor, unlocking.TOO_FAR, 2.0)
            self.spell_aiming = self.knock_aiming = True
            return False
        if not unlocking.is_locked(thing):
            self.notify("That is not locked.", 2.5)
            self.spell_aiming = self.knock_aiming = True
            return False
        self._cast_cooldown = 0.7
        res = self.game.cast_active_spell()
        if not res.cast:
            if res.reason == "not enough magicka":
                self.notify("Not enough magicka")
            elif res.reason == "fizzle":
                self.fizzled(self.player_actor)
            return False
        jammed = bool(thing.properties.get("lock_jammed"))
        unlocking.unlock(self, thing)
        uses = self.knock_uses_today() + 1
        self.store.set(self._knock_key(), str(uses))
        left = unlocking.KNOCK_PER_DAY - uses
        self.float_text(self.player_actor,
                        unlocking.ONCE_MORE if left == 1 else unlocking.NOT_AGAIN
                        if left <= 0 else f"Can be used {left} more times", 2.5)
        self.notify("Knock clears the sheared pick and opens the lock." if jammed
                    else "Knock opens the lock.", 4.0)
        self._spell_sound(self.player_actor, SPELLCAST_SOUND)
        self.show_cast(self.player_actor, spell)
        return True

    def _face(self, point) -> None:
        """Turn the player toward *point*: one casts where one looks."""
        player = fio.player(self.logic)
        ppos = self._player_pos()
        if player is None or ppos is None or point is None:
            return
        dx, dz = float(point[0]) - ppos[0], float(point[2]) - ppos[2]
        if dx or dz:
            player.angle = math.atan2(dx, dz)

    def _cast_point(self, aim, start, reach):
        """Where a bolt cast with *aim* goes: along the facing ("facing"), at
        a point, or (None) the old auto-aim."""
        if aim == "facing":
            fwd = self._player_forward()
            if fwd is None:
                return None
            return [start[0] + fwd[0] * reach, start[1], start[2] + fwd[2] * reach]
        if aim is not None:
            return [float(aim[0]), start[1], float(aim[2])]   # level flight
        return None

    def do_cast(self, aim=None, target=None, hand=None, knock_pick=False,
                container=None) -> bool:
        """Cast the active spell. PROJECTILE spells launch a visible bolt that
        flies from the player and damages the first creature it strikes;
        TARGET/TOUCH spells resolve instantly on the aimed creature; SELF spells
        are applied to the caster by ``cast_active_spell``.

        *aim* is where it goes: ``"facing"`` (straight out ahead), a world
        point (clicked), or None (the nearest creature in front, as before);
        *target* a creature clicked on. Knock is readied first (a hand
        cursor) and cast by the click, with *knock_pick* and the *container*
        clicked (``cast_at``)."""
        c = self.game.character
        if hand is not None:
            held = eq.hand_spell(c, hand)
            if held is None:
                return False
            c.active_spell = held.id
        if not eq.spell_equipped(c, c.active_spell):
            self.notify("Equip a spell to a hand first", 2.0)
            return False
        if not c.can_use_magic():
            # A Warrior works no magic: the right hand does nothing.
            return False
        if c.is_dead or self._cast_cooldown > 0 or not c.active_spell:
            return False
        if not knock_pick and _is_knock(rpg_magic.get(c.active_spell)):
            return self.arm_knock()
        self._cast_cooldown = 0.7
        # Worn metal stops every spell, Resurrection and Knock included,
        # before any magicka is spent.
        if rpg_magic.metal_blocks(c):
            self.notify(rpg_magic.METAL_INTERFERES)
            return False
        # At the level the player has raised it to (rpg_magic.for_caster).
        spell = rpg_magic.for_caster(c, c.active_spell)
        # Resurrection is special: it targets a *fallen* character, drains all
        # magicka and can be worked only once per in-game day.
        if spell is not None and any(e.get("kind") == "resurrect"
                                     for e in (spell.effects or [])):
            return self._do_resurrect(spell, target=target, aim=aim)
        if _is_knock(spell):
            self._cast_cooldown = 0.0             # set by the cast itself
            return self._knock(spell, container)
        res = self.game.cast_active_spell()
        if not res.cast:
            if res.reason == "not enough magicka":
                self.notify("Not enough magicka")
            elif res.reason == "fizzle":
                self.fizzled(self.player_actor)
                roll = res.roll or {}
                if roll:
                    self.notify(
                        f"{spell.name if spell else 'Spell'} fizzles: "
                        f"rolled {roll.get('roll_result', '?')} "
                        f"(need {roll.get('target', '?')} or higher)")
                else:
                    self.notify("The spell fizzles")
            return False
        if spell is None:
            return True
        # A "wisp" effect conjures the wandering companion light (a SELF spell).
        if any(e.get("kind") == "wisp" for e in (spell.effects or [])):
            self._magic_cast_fx(spell)
            self._spawn_wisp(spell)
            return True
        if any(e.get("kind") == "slow_time" for e in (spell.effects or [])):
            self._magic_cast_fx(spell)
            self.slow_time(c.level)
            return True
        if spell.delivery == rpg_magic.SELF:
            self._magic_cast_fx(spell)
        if aim is not None and aim != "facing":
            self._face(aim)
        if spell.delivery == rpg_magic.PROJECTILE:
            self._magic_cast_fx(spell)
            self._spawn_player_spell_projectile(spell, aim)
            return True
        if spell.delivery in (rpg_magic.TARGET, rpg_magic.TOUCH):
            reach = BOW_REACH if spell.delivery != rpg_magic.TOUCH else MELEE_REACH
            if target is not None:
                ppos = self._player_pos()
                if ppos is None or self._dist2d(ppos, target.pos) > reach:
                    self.notify("Too far away", 1.5)
                    target = None
            elif aim is not None and aim != "facing":
                target = self._creature_near(aim, 140.0)
            else:
                target = self._acquire_target(reach)
            self._magic_cast_fx(spell, target)
            if target is not None:
                r = self.game.resolve_spell_on_creature(spell, target.properties)
                _journal(target)
                self.note_combat(target, True)
                if r.get("damage"):
                    self._gore_hit(target, r["damage"], killed=bool(r.get("killed")),
                                   magical=True)
                    self.add_floater(f"-{int(r['damage'])}", kind=spell.element)
                self._apply_nondamage_spell(spell, target)
                self._provoke(target)
                if r.get("killed"):
                    self._on_creature_killed(target)
        return True

    def _resurrect_day(self) -> int:
        """The current in-game day (for the once-per-day resurrection limit)."""
        try:
            return int(getattr(self.game.clock, "day", 0))
        except Exception:
            return 0

    def _nearest_dead_actor(self, reach: float, aim=None):
        """The nearest slain (revivable) NPC/creature within *reach*.

        A gibbed body is destroyed — blown apart or disintegrated — so it is
        never a resurrection target."""
        ppos = self._player_pos()
        if ppos is None:
            return None
        best, best_d = None, reach
        for t in fio.things(self.logic):
            tp = t.properties
            if not tp.get("dead"):
                continue
            if tp.get("gibbed") or tp.get("resurrection_used"):
                continue          # gibbed corpses cannot be resurrected
            ttype = str(tp.get("type", "")).replace("_", "").lower()
            if ttype not in ("npc", "creature", "monster"):
                continue
            d = self._dist2d(ppos, t.pos)
            if aim == "facing" and d > 0:
                forward = self._player_forward()
                if forward is not None and ((t.pos[0] - ppos[0]) * forward[0]
                        + (t.pos[2] - ppos[2]) * forward[2]) / d < AIM_DOT:
                    continue
            if d < best_d:
                best_d = d
                best = t
        return best

    def _do_resurrect(self, spell, target=None, aim=None) -> bool:
        """Cast Resurrection: revive the nearest fallen character.

        Special rules (not the normal cast pipeline): it drains ALL of the
        caster's magicka and may be worked only once per in-game day. Each
        body can be raised once; it remains red and loyal until its next death."""
        c = self.game.character
        # Once per day.
        today = self._resurrect_day()
        try:
            last = int(self.store.get("resurrect.last_day", "-1"))
        except (TypeError, ValueError):
            last = -1
        if last == today:
            self.notify("You cannot resurrect again today")
            return False
        if c.magicka < 1.0:
            self.notify("Not enough magicka to resurrect")
            return False
        if target is not None:
            p = target.properties
            if (not p.get("dead") or p.get("gibbed") or p.get("resurrection_used")
                    or self._player_pos() is None
                    or self._dist2d(self._player_pos(), target.pos) > BOW_REACH):
                self.notify("That soul cannot be resurrected", 2.5)
                return False
        else:
            target = self._nearest_dead_actor(BOW_REACH, aim)
        if target is None:
            self.notify("No fallen soul is close enough to resurrect")
            return False
        if not self._revive_actor(target):
            # Defensive: _nearest_dead_actor already skips gibbed bodies.
            self.notify("The body is too destroyed to resurrect")
            return False
        c.magicka = 0.0
        self.store.set("resurrect.last_day", today)
        self._spell_sound(self.player_actor, RESURRECTION_SOUND)   # its own, not the cast's
        self.show_cast(self.player_actor, spell)
        c.use_skill(spell.school, 1.0 + spell.base_cost / 40.0)
        p = target.properties
        if p.get("multiplayer_player"):
            self.magic_fx.resurrection(_feet(target))
            self.notify(f"{p.get('name', 'Your companion')} rises!")
            self._player_deed("resurrect")
            return True
        self._restore_living_kit(p)
        if getattr(self, "coop", None) is not None:
            p["resurrected_by"] = self.player_key
        self._bind_raised(p)
        # The map forgets it among its dead and remembers it was raised
        # (game/map_memory.py): its second life holds when the map is left.
        memory = getattr(self, "memory", None)
        if memory is not None:
            memory.raised(target)
        self._deaths_seen.discard(str(p.get("name", "")))
        if p.get("name"):
            self.store.set("dead." + str(p["name"]), "false")
        _journal(target)
        self._rebuild_entity_caches()
        name = target.properties.get("name") or target.properties.get("npc_role") \
            or target.properties.get("monster_type") or "The fallen"
        # The whole screen sinks into dark red as light pours up from the body.
        self.magic_fx.resurrection(_feet(target))
        self.notify(f"{name} rises and follows you!")
        self._player_deed("resurrect")
        self.add_floater("RAISED", kind="heal")
        return True

    # -- NPC resurrection: a necromancer's raised dead fight for it --------
    def raisable_body(self, caster, reach):
        """The nearest fallen NPC or creature *caster* could raise within
        *reach*: not blown apart, never raised before, not a player."""
        best, best_d = None, float(reach)
        for t in fio.things(self.logic):
            tp = t.properties
            if t is caster or not tp.get("dead") or tp.get("gibbed") or tp.get("resurrection_used"):
                continue
            if tp.get("multiplayer_player"):
                continue
            if str(tp.get("type", "")).replace("_", "").lower() not in ("npc", "creature", "monster"):
                continue
            d = self._dist2d(caster.pos, t.pos)
            if d <= best_d:
                best, best_d = t, d
        return best

    def raise_for(self, caster, body) -> bool:
        """Raise *body* as *caster*'s: alive, red-tinted, on *caster*'s team
        and fighting its foe -- the player's resurrection, cast by an NPC."""
        p = body.properties
        if p.get("gibbed") or p.get("resurrection_used") or not self._revive_actor(body):
            return False
        self._restore_living_kit(p)
        cp = caster.properties
        team = str(cp.get("team") or cp.get("faction") or "")
        p.update(resurrection_used=True, resurrected_by=str(cp.get("id") or ""),
                 sprite_tint=[1.0, 0.30, 0.30], combatant=True, aggression="hostile",
                 team=team, faction=str(cp.get("faction") or team), triggered=False,
                 awake=True, follow_player=False, away_on_journey=False,
                 _ward_rolled=True, _second_weapon_rolled=True, _caster_sidearm_rolled=True)
        for key in ("_aggro_target", "_base_aggression", "_flee", "_dest",
                    "_arrest_state", "_journey", "_death_noted"):
            p.pop(key, None)
        if cp.get("_aggro_target"):
            p["_aggro_target"] = cp["_aggro_target"]       # straight at its master's foe
        self._deaths_seen.discard(str(p.get("name", "")))
        if p.get("name"):
            self.store.set("dead." + str(p["name"]), "false")
        _journal(body)
        self._rebuild_entity_caches()
        self.magic_fx.resurrection(_feet(body))
        self._spell_sound(caster, RESURRECTION_SOUND)
        self.float_text(body, "RAISED")
        # Mid-cutscene, the raised turns on its old side in the battle too.
        runtime = getattr(self.logic, "cutscene_runtime", None)
        if runtime is not None and getattr(runtime, "state", None):
            try:
                runtime.join_side(body, caster)
            except Exception:
                pass
        return True

    # -- what a cutscene asks of the game (Fio's cutscene.* events) ----------
    def cutscene_cast(self, caster, spell_id, target=None):
        """A cutscene's CAST (or a rule's): *caster* casts *spell_id*. The
        actors it raised."""
        return self.npc_magic.cast_spell(caster, spell_id, target)

    def cutscene_flee(self, actor, threat=None) -> None:
        """A cutscene rule's FLEE: *actor* runs for refuge from *threat*, as a
        frightened villager does (the schedule mover walks it there)."""
        p = actor.properties
        p["triggered"] = True
        p["awake"] = False
        p.pop("_aggro_target", None)
        p.pop("_pursuit_range", None)
        p["sched_state"] = sched.FLEE
        p["_flee"] = True
        if threat is not None:
            p["_dest"] = self._refuge_point(actor, threat)
        else:
            p["_dest"] = list(p.get("home") or actor.pos)
        self.__dict__.setdefault("_cutscene_fleeing", {})[id(actor)] = actor

    def prepare_cutscene_actors(self, actors) -> None:
        """Actors a cutscene spawned, readied as a map's are at its start: a
        handedness, their core stats, and a blade for an archer's close
        quarters (game/held_weapons.py)."""
        self._assign_npc_handedness()
        self._assign_npc_stats()
        self._arm_fighters()

    def leave_map(self) -> None:
        """The player leaves this map (play stops for a level change): its
        living raised followers go with them (game/party.py)."""
        try:
            party.depart(self)
        except Exception as exc:
            print(f"[MiniWind] followers could not leave with the player: {exc}")

    @staticmethod
    def _restore_living_kit(p) -> None:
        """Give the raised body *p* back what it carried in life, less what the
        player took from its corpse: the loot rolled onto it at death
        (``stock_corpse``) was never its own and goes. Its spells were never
        lost. A weapon it held that was looted is no longer in its hand."""
        living = p.pop("living_inventory", None)
        if not isinstance(living, list):
            return                      # never stocked: its pack is untouched
        carried = p.get("inventory")
        left = {}
        for st in carried if isinstance(carried, list) else ():
            if isinstance(st, dict):
                iid = str(st.get("id", ""))
                left[iid] = left.get(iid, 0) + int(st.get("qty", 1) or 0)
        kept = []
        for st in living:
            iid = str(st.get("id", ""))
            if warrior_fist.innate(iid):
                kept.append(copy.deepcopy(st))   # fists never leave a body
                continue
            n = min(int(st.get("qty", 1) or 0), left.get(iid, 0))
            if n <= 0:
                continue
            left[iid] -= n
            stack = copy.deepcopy(st)
            if "qty" in stack or n != 1:
                stack["qty"] = n
            kept.append(stack)
        p["inventory"] = kept
        had = {str(st.get("id", "")) for st in living}
        have = {str(st.get("id", "")) for st in kept}
        disarmed = False
        for field in ("equipped_weapon", "offhand_weapon"):
            wid = str(p.get(field) or "")
            if wid and wid in had and wid not in have:
                p.pop(field, None)
                disarmed = True
        p.pop("_active_weapon", None)
        import game.npc_magic as npc_magic
        if disarmed and not any(p.get(f"hand_spell_{h}") for h in npc_magic.HANDS):
            p.pop("hand_spells", None)   # readied again for the hands now free

    @staticmethod
    def _bind_raised(p, player_key=None) -> None:
        """Make the raised body *p* the caster's: tinted red, on the player's
        side, following and defending them (see _guard_raised_follower)."""
        p.update(resurrection_used=True, resurrected_by=player_key or p.get("resurrected_by") or "player",
                 sprite_tint=[1.0, 0.30, 0.30], follow_player=True,
                 combatant=True, aggression="defensive", team=factions.PLAYER,
                 faction=factions.PLAYER, triggered=True, awake=False,
                 away_on_journey=False,
                 # It has what it had in life, no more: the map's arming
                 # rolls (game/held_weapons.py) never add to it again.
                 _ward_rolled=True, _second_weapon_rolled=True,
                 _caster_sidearm_rolled=True)
        for key in ("_aggro_target", "_base_aggression", "_flee", "_dest",
                    "_arrest_state", "_journey", "_death_noted"):
            p.pop(key, None)

    def _revive_actor(self, thing) -> bool:
        coop=getattr(self,"coop",None)
        if coop is not None and thing.properties.get("multiplayer_player"):
            context=coop.players[thing.properties["player_id"]]
            character=context.session.game.character
            character.health=max(1.,character.max_health*.3)
            context.session._sync_engine_health()
            coop._sync_actor(context)
            return True
        """Bring a slain actor back to life: clear death flags, restore health
        and its living (head) sprite, and rebuild the engine caches.

        A gibbed body (blown apart / disintegrated) cannot be revived — the flag
        is never cleared and the actor stays dead. Returns whether it revived."""
        p = thing.properties
        if p.get("gibbed"):
            return False
        p["dead"] = False
        p["hidden"] = False
        # Its own size and colour again, and its next death has a cross
        # (game/corpse_sprites.py).
        p.pop("_cross_faded", None)
        corpse_sprites.restore_size(p)
        corpse_sprites.mark(p)
        p["is_shooting"] = False
        _journal(thing)
        try:
            mh = float(p.get("max_health", p.get("health", 100)) or 100)
        except (TypeError, ValueError):
            mh = 100.0
        p["health"] = mh
        # Living sprite follows the head again (custom_idle set at spawn/authoring).
        try:
            from editor.things import Monster
            Monster.clear_sprite_cache()
        except Exception:
            pass
        self._rebuild_entity_caches()
        return True

    def _creature_near(self, point, radius):
        """The living creature nearest *point* within *radius*, or None."""
        best, best_d = None, radius
        for t in fio.things(self.logic):
            tp = t.properties
            if tp.get("dead") or tp.get("hidden"):
                continue
            if str(tp.get("type", "")).replace("_", "").lower() not in ("npc", "creature", "monster"):
                continue
            d = self._dist2d(point, t.pos)
            if d < best_d:
                best, best_d = t, d
        return best

    def _spawn_player_spell_projectile(self, spell, aim=None) -> None:
        """Launch a visible spell bolt from the player toward the aim point (a
        creature in front, else straight ahead). It reuses the engine's
        projectile pipeline — flagged as player-owned so it flies past the
        caster and strikes creatures with the spell's damage and element tint."""
        lt = self.logic
        ppos = self._player_pos()
        if lt is None or ppos is None:
            return
        from engine.monster_constants import (
            MONSTER_PROJECTILE_SPEED, MONSTER_PROJECTILE_MAX_DIST)

        start = [ppos[0], ppos[1] + fio.projectile_body_lift(), ppos[2]]
        aim = self._cast_point(aim, start, MONSTER_PROJECTILE_MAX_DIST) \
            or self._projectile_aim_point(start)

        dx, dy, dz = aim[0] - start[0], aim[1] - start[1], aim[2] - start[2]
        dlen = math.sqrt(dx * dx + dy * dy + dz * dz) or 1.0
        speed = float(getattr(spell, "projectile_speed", 0) or MONSTER_PROJECTILE_SPEED)
        vel = [dx / dlen * speed, dy / dlen * speed, dz / dlen * speed]

        # A player-owned bolt: it flies past the caster and strikes creatures
        # with the spell's damage.
        # A no-op impact hook gives the bolt a tag, so its light and its
        # trail can follow it.
        # A bolt that burns (Flare) sets alight what it strikes, or the
        # ground where it lands (game/burning.py).
        on_impact = _bolt_landed
        if burning_mod.burn_of(spell) is not None:
            def on_impact(pos, target, spell=spell):
                self.burning.landed(spell, list(pos), target, by=None)
        row = fio.spawn_projectile(lt, start, vel,
                                   lifetime=MONSTER_PROJECTILE_MAX_DIST / speed,
                                   damage=int(getattr(spell, "damage", 0) or 0),
                                   on_impact=on_impact,
                                   metadata={"damage_kind": spell.element or "magic", "spell": spell})
        self._attach_bolt_light(row, start, spell)
        if row is not None:
            self.magic_fx.bolt(fio.projectile_tag(lt, row), self.spell_look(spell))

    def _attach_bolt_light(self, row, start, spell) -> None:
        """Give a spell bolt its own moving light, in the spell's colour.

        The light rides the bolt (see :meth:`_split_projectiles`, which reads
        where every lit bolt is as Fio publishes the projectiles). When the
        bolt strikes or fizzles out of range the light goes out with it, or,
        for a spell that lingers (Flare), stays where the bolt landed for the
        spell's ``linger`` seconds and then fades. A higher level reaches a
        little further and burns brighter (``Spell.light_scale``)."""
        if row is None:
            return
        tag = fio.projectile_tag(self.logic, row)
        if not tag:
            return
        try:
            colour = list(spell.color)
        except Exception:
            colour = list(rpg_magic.DEFAULT_SPELL_COLOR)
        try:
            k_radius, k_bright = spell.light_scale()
        except Exception:
            k_radius = k_bright = 1.0
        light = self._make_light(start, {
            "colour": colour, "intensity": BOLT_LIGHT_INTENSITY * k_bright,
            "radius": BOLT_LIGHT_RADIUS * k_radius, "state": "on",
            "casts_shadows": False, "hidden_in_game": False, "_bolt": True,
            "_linger": float(getattr(spell, "linger", 0.0) or 0.0)})
        if light is None:
            return
        try:
            fio.things(self.logic).append(light)
        except Exception:
            return
        self._bolt_lights[tag] = light
        self._rebuild_entity_caches()

    def _update_bolt_lights(self, delta: float = 0.0) -> None:
        """Move each spell bolt's light onto its bolt; put out the spent ones,
        or leave a lingering one where its bolt landed, and fade those out."""
        changed = self._update_lingering_lights(delta)
        lights = self._bolt_lights
        live = self._bolt_positions if lights and fio.projectile_count(self.logic) else {}
        for tag in list(lights):
            light = lights[tag]
            pos = live.get(tag)
            if pos is None:
                del lights[tag]
                linger = float(light.properties.get("_linger", 0.0) or 0.0)
                if linger > 0.0:
                    # Burning where it landed (it already stands there).
                    self._lingering_lights.append({
                        "light": light, "hold": linger, "fade": BOLT_LINGER_FADE,
                        "base": float(light.properties.get("intensity",
                                                           BOLT_LIGHT_INTENSITY))})
                    continue
                self._drop_light(light)
                changed = True
                continue
            # Assigned, not changed in place: the renderer is told it moved.
            light.pos = [pos[0], pos[1], pos[2]]
        if changed:
            self._rebuild_entity_caches()

    def _update_lingering_lights(self, delta: float) -> bool:
        """Count down each lingering bolt light: it holds, then fades out and
        is put out. True if any went out."""
        gone = False
        for entry in list(self._lingering_lights):
            light = entry["light"]
            if entry["hold"] > 0.0:
                entry["hold"] -= delta
                continue
            entry["fade"] -= delta
            if entry["fade"] <= 0.0:
                self._lingering_lights.remove(entry)
                self._drop_light(light)
                gone = True
                continue
            light.properties["intensity"] = entry["base"] * entry["fade"] / BOLT_LINGER_FADE
            _journal(light)
        return gone

    def _drop_light(self, light) -> None:
        try:
            things = fio.things(self.logic)
            if light in things:
                things.remove(light)
        except Exception:
            pass

    def _clear_lingering_lights(self) -> None:
        for entry in self._lingering_lights:
            self._drop_light(entry["light"])
        if self._lingering_lights:
            self._lingering_lights = []
            self._rebuild_entity_caches()

    def _block_pose(self, now) -> float:
        """How far the shield is raised (0..1), easing toward the block held
        or let go over :data:`BLOCK_TWEEN_SECONDS` -- a very fast tween,
        smoothed at both ends. Asked once a frame by the view."""
        last = self.__dict__.get("_block_at")
        raw = self.__dict__.get("_block_raw", 0.0)
        self._block_at = now
        if last is not None:
            step = max(0.0, now - last) / BLOCK_TWEEN_SECONDS
            target = 1.0 if self._blocking else 0.0
            raw = min(target, raw + step) if target > raw else max(target, raw - step)
        self._block_raw = raw
        return raw * raw * (3.0 - 2.0 * raw)        # smoothstep

    def overhead_player_weapon(self):
        """What the player holds, for the viewport's overhead overlay:
        ``[(item_id, side, attacking)]``, one per hand.

        The weapon on the wielding side; on the other side the second weapon
        when dual wielding, else a lit torch. Each hand animates its own
        attacks."""
        c = self.game.character
        handed = str(getattr(c, "handed", "right") or "right")
        other = "left" if handed == "right" else "right"
        # Each hand trails a turn on its own spring (game/weapon_sway.py): the
        # fourth field is that hand's offset from the head's facing.
        import time as _time
        sway = self.__dict__.get("_weapon_sway")
        if sway is None:
            from .weapon_sway import WeaponSway
            sway = self._weapon_sway = WeaponSway()
        player = fio.player(self.logic)
        facing = float(getattr(player, "angle", 0.0) or 0.0)
        now = _time.perf_counter()
        held = [(eq.equipped_id(c, "weapon") or "", handed,
                 self._attack_anim_time > 0.0
                 or getattr(self, "_cast_cooldown", 0.0) > 0.05,
                 sway.offset("main", facing, now))]
        off_lag = sway.offset("off", facing, now)
        off = eq.offhand_weapon(c)
        shield = eq.equipped_id(c, rpg_items.SLOT_SHIELD)
        if off is not None:
            held.append((off.id, other, self._offhand_anim_time > 0.0, off_lag))
        elif shield:
            # A worn shield is on the off arm. Blocking, it swings in front of
            # the head and turns edge-on (engine.overhead_sprite's block pose),
            # tweened very fast each way (_block_pose).
            held.append((shield, other, False, off_lag, self._block_pose(now)))
        else:
            torch = self._player_torch_def()
            if torch is not None:
                held.append((torch.id, other, False, off_lag))
        return held

    @staticmethod
    @functools.lru_cache(maxsize=1024)
    def overhead_weapon_kind(weapon_id) -> str:
        """``"melee"``, ``"bow"`` or ``"staff"``: how the viewport animates a
        held weapon's attack, from the item database's own classification
        (asked per weapon per frame; cleared when a session starts)."""
        import game.combat_loadout as combat_loadout
        style = combat_loadout._item_style(weapon_id)
        if style == combat_loadout.MAGIC:
            return "staff"
        if style in (combat_loadout.MELEE, combat_loadout.BOW):
            return style
        return ""

    def overhead_player_flash(self) -> float:
        """Seconds left of the player's red hurt flash (0 when none)."""
        return float(self._player_flash or 0.0)

    def overhead_pose(self):
        c = self.game.character
        armed = bool(eq.equipped_id(c, "weapon")) or any(
            eq.hand_spell(c, hand) is not None for hand in ("main", "off"))
        attacking = (getattr(self, "_attack_anim_time", 0.0) > 0.0
                     or getattr(self, "_offhand_anim_time", 0.0) > 0.0
                     or getattr(self, "_cast_cooldown", 0.0) > 0.05)
        return armed, attacking

    def on_actor_attack(self, actor) -> None:
        """Explicit hook for the engine to call when any actor begins an attack."""
        p = getattr(actor, "properties", None)
        if p is not None:
            p["_attack_anim"] = 0.2

    def get_actor_attack_anim(self, actor):
        """Return (is_attacking, progress) for any actor.
        
        progress is 0.0 at rest, rises to 1.0 at full thrust, then falls back
        to 0.0 — a single quick stab. The overhead renderer should sample this
        every frame to offset the weapon sprite forward from the head.
        """
        # Player
        player = fio.player(self.logic)
        if actor is player:
            t = getattr(self, "_attack_anim_time", 0.0)
            if t > 0:
                prog = 1.0 - (t / 0.2)
                # 0.0 -> 1.0 in first half of window, 1.0 -> 0.0 in second half
                if prog < 0.5:
                    return True, prog * 2.0
                else:
                    return True, 2.0 - prog * 2.0
            return False, 0.0

        # NPC / creature
        p = getattr(actor, "properties", {})
        t = p.get("_attack_anim", 0.0)
        if t > 0:
            prog = 1.0 - (t / 0.2)
            if prog < 0.5:
                return True, prog * 2.0
            else:
                return True, 2.0 - prog * 2.0
        return False, 0.0


    def get_actor_weapon_draw_info(self, actor):
        """
        For a given actor (NPC/Creature), find the first weapon in its inventory
        and return (sprite_path, is_attacking, thrust_progress).
        Returns (None, False, 0.0) if no weapon.
        """
        # Get the inventory list; for players, we could handle separately, but we focus on NPCs/creatures.
        inv = actor.properties.get("inventory", [])
        if not inv:
            return None, False, 0.0

        # Resolve the first weapon
        import game.rpg.items as rpg_items
        import os

        for stack in inv:
            item_id = stack.get("id")
            if not item_id:
                continue
            item_def = rpg_items.get(item_id)
            if not item_def:
                continue
            # Check if it's a weapon
            if item_def.category != rpg_items.WEAPON:
                continue
            kind = item_def.get("kind", "melee")
            kind_to_filename = {
                "melee": "sword.png",
                "bow": "bow.png",
                "staff": "staff.png",
            }
            filename = kind_to_filename.get(kind)
            if not filename:
                continue
            # Build absolute path
            base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            path = os.path.join(base_dir, "assets", "sprites", "items", filename)
            # Check attack state for this actor
            is_attacking, progress = self.get_actor_attack_anim(actor)
            return path, is_attacking, progress
        return None, False, 0.0

    def _apply_nondamage_spell(self, spell, target):
        coop=getattr(self,"coop",None)
        if coop is not None and target.properties.get("multiplayer_player"):
            context=coop.players[target.properties["player_id"]]
            harmful={"damage_health","calm","command","resurrect","paralyze","soultrap"}
            rpg_magic.apply_effects_to_character(context.session.game.character,
                [e for e in spell.effects if e.get("kind") not in harmful])
            coop._sync_actor(context)
            return
        for e in spell.effects:
            k = e.get("kind")
            if k == "calm":
                target.properties["triggered"] = True
                target.properties["awake"] = False
            elif k == "command":
                target.properties["team"] = "player"
                target.properties["faction"] = "player"
                _journal(target)

    def _provoke(self, target):
        """Record the assault and act on the victim's own fight-or-flight intent.

        The director decides whether courage, combat capability and wounds
        produce retaliation or flight. Nearby player companions may still
        defend the player against a surviving target.
        """
        tp = target.properties
        if tp.get("multiplayer_player"):
            return
        tp["_hit_flash"] = HIT_FLASH_TIME    # red flash on a landed player hit
        # The strike is emitted as a world event rather than being punished on
        # the spot: whether it costs a bounty now depends on who saw it and
        # whether word reaches the watch (game.sim.crime). The victim's own
        # memory of the assault is written by the director when they perceive
        # it — which they always do, being the one who was hit.
        self.director.emit("attack", actor=self.player_actor, target=target,
                           observers=self._sim_observers(),
                           crime=self._sim_is_crime_against(target))
        if not tp.get("dead"):
            # The event made the victim's belief dirty; the director now
            # returns its current considered response rather than a forced
            # hostility flag. A second blow can change FIGHT into FLEE.
            intent = self.director.top_intent(target)
            if intent is not None and intent.reaction in (
                    sim_appraisal.FIGHT, sim_appraisal.FLEE, sim_appraisal.ARREST):
                self._apply_sim_intent(target, fresh_assault=True)
            elif self._natively_hostile(tp):
                self._sim_engage(target, self.player_actor)
        self._rally_the_watch(target)
        self._alert_followers(target)

    def _rally_the_watch(self, victim) -> list:
        """The player has attacked (or killed) a guard: his comrades do not
        wait for testimony. Every guard of the same town within
        :data:`GUARD_AID_RADIUS` hears the cry and turns on the player at
        once -- the watch overpowers by numbers. Returns the guards called
        (none when the victim is no guard, or the blow was no crime)."""
        tp = getattr(victim, "properties", None) or {}
        if not sim_crime.is_lawful(tp) or not self._sim_is_crime_against(victim):
            return []
        region = self._law_region(victim.pos, victim)
        rallied = []
        for guard in self.npcs():
            if guard is victim or not self._is_guard(guard):
                continue
            p = guard.properties
            if p.get("_arrest_state") == "pursuit":
                continue                 # already hunting the player
            if (self._law_region(guard.pos, guard) != region
                    or self._dist2d(guard.pos, victim.pos) > GUARD_AID_RADIUS):
                continue
            already = (str(p.get("aggression")) == "hostile" and not p.get("triggered", True))
            if p.get("_arrest_state"):
                # The arrest is off: this is a fight now.
                if guard is self._arrest_guard:
                    self._arrest_guard = None
                    self._arrest_state = ""
                p.pop("_arrest_state", None)
                p.pop("_dest", None)
            p["asleep"] = False
            self._sim_engage(guard, self.player_actor)
            if not already:
                self.flash_head_mark(guard, "!")
                self.bark_later(guard, self.rng.choice(CHARGE_SHOUTS),
                                0.3 + 0.4 * len(rallied))
            rallied.append(guard)
        if rallied and not tp.get("dead"):
            self.bark(victim, self.rng.choice(AID_SHOUTS))
        elif rallied:
            self.bark(rallied[0], self.rng.choice(AID_SHOUTS))
        return rallied

    def _alert_followers(self, target) -> None:
        """Un-park every follow_player companion near the player and send it
        after *target* — the same thing the player just struck.

        Reuses the exact hand-off the settlement defend logic already uses
        (``_aggro_target`` + ``triggered=False`` + ``awake=True``) to give
        the engine MonsterAI's live combat/movement to the companion, so
        chasing and attacking *target* needs no new engine-side code. The
        companion re-parks itself the usual way once ``target`` is dead or
        out of range (see the combatant branch in ``_decide``) — which is
        why a follower should generally also be authored ``combatant=True``.
        """
        if target.properties.get("dead", False):
            return
        ppos = self._player_pos()
        if ppos is None:
            return
        target_id = id(target)
        for npc in self.npcs():
            p = npc.properties
            if npc is target or not p.get("follow_player", False):
                continue
            if p.get("resurrection_used"):
                self._guard_raised_follower(npc)
                continue
            if self._dist2d(ppos, npc.pos) > FOLLOW_ASSIST_RADIUS:
                continue
            p["_aggro_target"] = target_id
            p["triggered"] = False
            p["awake"] = True
            p["sched_state"] = sched.COMBAT
            p.pop("_flee", None)
            self._set_rally(npc, False)

    def _on_creature_killed(self, target):
        self.add_floater("SLAIN", kind="kill")
        # The kill's experience (its xp_value), shown as "+N XP" by _on_xp.
        try:
            xp = int(float(target.properties.get("xp_value", 0) or 0))
        except (TypeError, ValueError, AttributeError):
            xp = 0
        if xp > 0:
            self.game.award_xp(xp)
        # Count the kill so a quest 'kill' objective can complete.
        self.record_kill(target)
        # guards react to murder of innocents nearby handled by faction hostility

    # ========================================================= interaction
    def toggle_block(self, down: bool):
        self._blocking = bool(down)

    def toggle_sneak(self):
        self.game.sneaking = not self.game.sneaking
        self.notify("Sneaking" if self.game.sneaking else "Standing")

    def next_spell(self):
        s = self.game.select_next_spell()
        if s:
            spell = rpg_magic.get(s)
            self.notify(f"Spell: {spell.name if spell else s}")

    # -- weapon slots -------------------------------------------------------
    def _carried_weapons(self) -> List[Dict]:
        """Every distinct weapon in the pack, in pack order, as slot entries."""
        character = getattr(self.game, "character", None)
        if character is None:
            return []
        out, seen = [], set()
        for stack in getattr(character, "inventory", []) or []:
            item_id = stack.get("id")
            if not item_id or item_id in seen:
                continue
            category = stack.get("type") or stack.get("category")
            if category is None:
                definition = rpg_items.get(item_id)
                category = definition.category if definition else None
            if str(category).lower() != rpg_items.WEAPON:
                continue
            seen.add(item_id)
            out.append({
                "id": item_id,
                "name": stack.get("name") or item_id.replace("_", " ").title(),
                "stack": stack,
            })
        return out

    def quick_weapon_slots(self) -> List[Optional[Dict]]:
        """The four quick-weapon slots, each a slot entry or None.

        Kept honest against the pack every time it is asked: a weapon no
        longer carried (sold, dropped) leaves its slot, and a weapon picked up
        for the first time drops into the first free slot by itself — the
        convenience of the old "every weapon is a slot" — while one the player
        deliberately took out of the slots stays out.
        """
        character = getattr(self.game, "character", None)
        if character is None:
            return [None] * 4
        quick = getattr(character, "quick_weapons", None)
        if not isinstance(quick, list):
            quick = character.quick_weapons = [None] * 4
        seen = getattr(character, "_quick_seen", None)
        if seen is None:
            seen = character._quick_seen = set()
        carried = {e["id"]: e for e in self._carried_weapons()}
        for i, iid in enumerate(quick):
            if iid and iid not in carried:
                quick[i] = None
        for iid in carried:
            if iid in seen:
                continue
            seen.add(iid)
            if iid in quick:
                continue
            try:
                quick[quick.index(None)] = iid
            except ValueError:
                pass                     # every slot is taken: it waits in the pack
        return [carried.get(iid) if iid else None for iid in quick]

    def weapon_slots(self) -> List[Dict]:
        """The filled quick-weapon slots, in slot order (what 1-4 draw)."""
        return [e for e in self.quick_weapon_slots() if e]

    def set_quick_weapon(self, index: int, item_id) -> bool:
        """Put *item_id* (a carried weapon) in quick slot *index* (0-3), or
        empty the slot with None. A weapon already in another slot moves."""
        character = self.game.character
        self.quick_weapon_slots()                # sync first
        quick = character.quick_weapons
        if not 0 <= int(index) < len(quick):
            return False
        if item_id is None:
            quick[index] = None
            return True
        d = rpg_items.get(item_id)
        if d is None or d.category != rpg_items.WEAPON:
            return False
        if not inv.has_item(character.inventory, item_id, 1):
            return False
        if item_id in quick:
            quick[quick.index(item_id)] = quick[index]
        quick[index] = item_id
        character._quick_seen.add(item_id)
        return True

    def select_weapon_slot(self, number: int) -> bool:
        """Draw the weapon in quick slot *number* (1-4). True if anything changed.

        Pressing the slot a weapon is already in puts it away, so the same key
        both draws and sheathes and you can go unarmed without opening
        anything. The weapon in hand changes on the spot.
        """
        slots = self.quick_weapon_slots()
        index = int(number) - 1
        if index < 0 or index >= len(slots) or slots[index] is None:
            self.notify(f"Nothing in weapon slot {int(number)}", 1.5)
            return False
        entry = slots[index]
        character = self.game.character
        self._cancel_bow_draw()
        if eq.equipped_id(character, rpg_items.SLOT_WEAPON) == entry["id"]:
            eq.unequip(character, rpg_items.SLOT_WEAPON)
            self.notify("Unarmed", 1.5)
            return True
        self.game.equip(entry["id"])
        self.notify(f"{entry['name']} ({int(number)})", 1.5)
        return True

    # ------------------------------------------------- inventory window verbs
    # Called from the game tick with what the inventory window queued
    # (game/ui/inventory_window.py), so the character only ever changes on
    # the logic thread.
    def inventory_move(self, source, target, item_id) -> bool:
        """Carry out one drag and drop: *source* and *target* are the window's
        ``(kind, key, ...)`` tuples. Only what fits goes in a slot. A change
        of Armour Class is announced."""
        before = eq.armour_class(self.game.character)
        done = self._inventory_move(source, target, item_id)
        self._announce_ac(before)
        return done

    def _announce_ac(self, before) -> None:
        after = eq.armour_class(self.game.character)
        if after != before:
            arrow = "▲" if after > before else "▼"
            self.notify(f"Armour Class {before} → {after} {arrow}", 2.5)

    def _inventory_move(self, source, target, item_id) -> bool:
        c = self.game.character
        if source[0] in ("spell", "spell_hand"):
            if target[0] == "hand":
                return self.equip_hand_spell(item_id, target[1], source)
            if target[0] == "equip" and target[1] in ("weapon", "shield"):
                return self.equip_hand_spell(item_id,
                    "off" if target[1] == "shield" else "main", source)
            if source[0] == "spell_hand" and target[0] in ("pack", "spells"):
                held = eq.hand_spell(c, source[1])
                if held is None or held.id != item_id:
                    return False
                changed = eq.unequip_spell(c, source[1])
                self.cancel_spell_aim()
                return changed
            return False
        if target[0] == "hand":
            hand = eq.relative_hand(c, target[1])
            target = ("equip", eq.hand_slot(hand))
        d = rpg_items.get(item_id)
        if d is None or not inv.has_item(c.inventory, item_id, 1):
            return False
        import game.ui.inventory_window as iw
        kind, key = target[0], target[1]
        if not iw.fits((kind, key), d):
            self.notify(iw.why_not((kind, key), d), 2.5)
            return False
        if kind == "equip":
            if key == rpg_items.SLOT_WEAPON:
                # In hand: it rides a quick slot too, so a number key finds it.
                if item_id not in [e["id"] for e in self.weapon_slots()]:
                    self.inventory_assign_quick(item_id)
                self._cancel_bow_draw()
            if key == rpg_items.SLOT_SHIELD and d.category == rpg_items.WEAPON:
                # A second weapon in the off hand: dual wielding.
                self._cancel_bow_draw()
                if self.game.equip(item_id, rpg_items.SLOT_SHIELD):
                    self.notify(f"{d.name} in your off hand", 1.5)
                    return True
                if eq.equipped_id(c, rpg_items.SLOT_WEAPON) == item_id:
                    self.notify(f"You carry only one {d.name}", 2.5)
                return False
            if self.game.equip(item_id):
                self.notify(f"Equipped {d.name}", 1.5)
                return True
            return False
        if kind == "quick":
            # Between quick slots the two weapons swap (set_quick_weapon
            # moves whatever was there into the slot the dragged one left).
            return self.set_quick_weapon(int(key), item_id)
        # Back to the pack: take it off, or out of its quick slot.
        if source[0] == "equip":
            if not self.pack_has_room(item_id, 1):
                self._pack_full_note()
                return False
            if source[1] == rpg_items.SLOT_WEAPON:
                self._cancel_bow_draw()
            self.game.unequip(source[1])
            self.notify(f"Took off {d.name}", 1.5)
            return True
        if source[0] == "quick":
            if warrior_fist.innate(item_id):
                self.notify("Your fists stay in your first weapon slot", 2.0)
                return False
            self.set_quick_weapon(int(source[1]), None)
            if eq.equipped_id(c, rpg_items.SLOT_WEAPON) == item_id:
                eq.unequip(c, rpg_items.SLOT_WEAPON)
                self._cancel_bow_draw()
            return True
        return False

    def equip_hand_spell(self, spell_id, hand, source=None) -> bool:
        """Equip a spell atomically; displaced equipment must fit in the pack."""
        c = self.game.character
        hand = eq.relative_hand(c, hand)
        if source is not None and source[0] == "spell_hand":
            held = eq.hand_spell(c, source[1])
            if held is None or held.id != spell_id:
                return False
        if source is None or source[0] != "spell_hand":
            # Worn metal armour greys spells out: they cannot be readied
            # (moving one already in hand to the other hand is not readying).
            import game.ui.spell_lock as spell_lock
            if spell_lock.refuse(self, c):
                return False
        worn = dict(c.equipment)
        spells = dict(c.hand_spells)
        active, kind = c.active_spell, c.active_weapon_kind
        used = self.pack_used()
        if not eq.equip_spell(c, spell_id, hand):
            return False
        if self.pack_used() > max(self.pack_capacity(), used):
            c.equipment = worn
            c.hand_spells = spells
            c.active_spell, c.active_weapon_kind = active, kind
            self._pack_full_note()
            return False
        if source is not None and source[0] == "spell_hand":
            old_hand = eq.relative_hand(c, source[1])
            if old_hand != hand:
                eq.unequip_spell(c, old_hand)
        self._cancel_bow_draw()
        self.cancel_spell_aim()
        physical = c.handed if hand == "main" else ("left" if c.handed == "right" else "right")
        mouse = "left" if physical == "left" else "right"
        self.notify(f"{rpg_magic.get(spell_id).name} in your {physical} hand "
                    f"({mouse} click casts)", 2.0)
        return True

    def inventory_use(self, item_id) -> bool:
        """Double-click / Use: wear or take off what is worn, draw a weapon,
        drink a potion, read a book."""
        before = eq.armour_class(self.game.character)
        done = self._inventory_use(item_id)
        self._announce_ac(before)
        return done

    def _inventory_use(self, item_id) -> bool:
        c = self.game.character
        d = rpg_items.get(item_id)
        if d is None:
            return False
        worn = {v: k for k, v in c.equipment.items() if v}
        if item_id in worn:
            if not self.pack_has_room(item_id, 1):
                self._pack_full_note()
                return False
            self.game.unequip(worn[item_id])
            if worn[item_id] == rpg_items.SLOT_WEAPON:
                self._cancel_bow_draw()
            self.notify(f"Took off {d.name}", 1.5)
            return True
        if d.category == rpg_items.WEAPON:
            if item_id not in [e["id"] for e in self.weapon_slots()]:
                self.inventory_assign_quick(item_id)
            self._cancel_bow_draw()
        if d.get("slot") or d.category in (rpg_items.WEAPON, rpg_items.AMMO):
            if self.game.equip(item_id):
                self.notify(f"Equipped {d.name}", 1.5)
                return True
            return False
        used = bool(self.game.use_item(item_id))
        if used and d.category == rpg_items.BOOK and d.get("book"):
            self.open_book(item_id)
        return used

    # ============================================================== books
    def open_book(self, item_id) -> bool:
        """Open a book item to read it (game/ui/book_window.py), from
        whatever screen the player was on, which comes back when it closes."""
        import game.books as lib
        book = lib.book_of_item(item_id)
        if book is None:
            self.notify("The pages are blank", 2.0)
            return False
        d = rpg_items.get(item_id)
        self.reading = {"item": item_id, "book": book.id, "spread": 0, "spreads": 1,
                        # A note is a loose sheet, not a bound book (book_window.py).
                        "note": bool(d is not None and d.get("note"))}
        self._book_return = self.open_screen if self.open_screen != "book" else None
        self.open_screen = "book"
        self.play_ui_sound("page")
        return True

    def turn_book(self, step) -> None:
        r = getattr(self, "reading", None)
        if not r:
            return
        spread = max(0, min(int(r.get("spreads", 1)) - 1, int(r.get("spread", 0)) + int(step)))
        if spread != r.get("spread"):
            r["spread"] = spread
            self.play_ui_sound("page")

    def close_book(self) -> None:
        self.reading = None
        self.open_screen = getattr(self, "_book_return", None)
        self._book_return = None

    # ------------------------------------------------------ inventory strip
    # The Minecraft-style bar along the bottom of the screen (I, and
    # game/ui/inventory_strip.py). Its slots hold carried item ids, like the
    # quick-weapon slots: nine of them, one per number key.
    def strip_size(self) -> int:
        return STRIP_SIZE

    # ------------------------------------------------------------- the pack
    # The player's inventory: PACK_SLOTS slots, more with a satchel. A slot
    # holds a stack -- or one weapon, so a pair of the same blade takes two.
    # What is worn or in hand is on the body, not in the pack.
    def pack_capacity(self) -> int:
        """Slots in the pack: :data:`PACK_SLOTS`, plus the best satchel's
        (an item's ``pack_slots``; carrying two does not double it)."""
        bonus = 0
        for stack in self.game.character.inventory or ():
            d = rpg_items.get(stack.get("id")) if isinstance(stack, dict) else None
            if d is not None and int(stack.get("qty", 1) or 0) > 0:
                bonus = max(bonus, int(d.get("pack_slots") or 0))
        return PACK_SLOTS + bonus

    def pack_stacks(self) -> List[Dict]:
        """What the pack holds, slot by slot, in the order things came: every
        carried stack not worn, at most :data:`inventory.MAX_STACK` to a slot
        (twelve potions are 5, 5 and 2), and each copy of a weapon not in hand
        on its own (as a stack of one). Coin is in the purse."""
        c = self.game.character
        worn = [v for v in (c.equipment or {}).values() if v]
        out = []
        for stack in c.inventory or ():
            if not isinstance(stack, dict):
                continue
            iid = stack.get("id")
            qty = int(stack.get("qty", 1) or 0)
            if not iid or qty <= 0 or iid == rpg_items.GOLD:
                continue
            d = rpg_items.get(iid)
            if d is not None and d.category == rpg_items.WEAPON:
                if d.get("innate"):
                    continue                     # fists are not carried
                loose = qty - worn.count(iid)
                if loose == 1 and qty == 1:
                    out.append(stack)
                else:
                    out.extend(dict(stack, qty=1) for _ in range(max(0, loose)))
            elif iid not in worn:
                sizes = inv.slot_sizes(iid, qty)
                if len(sizes) == 1:
                    out.append(stack)
                else:
                    out.extend(dict(stack, qty=n) for n in sizes)
        return out

    def pack_used(self) -> int:
        return len(self.pack_stacks())

    def pack_has_room(self, item_id, qty: int = 1, freed: int = 0) -> bool:
        """Whether *qty* of *item_id* fit in the pack (with *freed* slots
        about to be emptied): a weapon needs a slot per copy, anything else
        a slot unless it joins a stack already there."""
        if item_id == rpg_items.GOLD:
            return True
        d = rpg_items.get(item_id)
        if d is not None and d.category == rpg_items.WEAPON:
            need = max(1, int(qty))
        else:
            # A slot for each stack of five it fills that it did not before.
            worn = item_id in [v for v in (self.game.character.equipment or {}).values() if v]
            have = 0 if worn else inv.quantity(self.game.character.inventory, item_id)
            need = (len(inv.slot_sizes(item_id, have + int(qty)))
                    - len(inv.slot_sizes(item_id, have)))
        return self.pack_used() - int(freed) + need <= self.pack_capacity()

    def _credit_found_gold(self, amount: int, verb: str = "Found") -> int:
        """Put *amount* gold found in the world in the purse -- more of it for
        the lucky (game.rpg.fortune.lucky_gold) -- and say how much."""
        c = self.game.character
        got = rpg_fortune.lucky_gold(c, amount)
        c.gold += got
        if got > amount:
            self.notify(f"{verb} {got} gold  (+{got - amount} by luck)")
        elif got:
            self.notify(f"{verb} {got} gold")
        return got

    def _pack_full_note(self) -> None:
        import time as _time
        now = _time.monotonic()
        if now - getattr(self, "_pack_full_at", -10.0) > 2.0:
            self._pack_full_at = now
            self.notify("Your pack is full", 2.0)

    def _check_pack(self) -> None:
        """Keep the pack within its slots.

        When it loses slots (a satchel sold, stored or dropped) what no
        longer fits falls to the floor, from the last slot back; so does
        anything that arrives in a full pack some way that could not ask
        first (a quest reward). A pack already over-full -- from before
        packs had a size -- is left as it is, but cannot grow."""
        c = getattr(self.game, "character", None)
        if c is None:
            return
        cap, used = self.pack_capacity(), self.pack_used()
        seen = getattr(self, "_pack_seen", None)
        self._pack_seen = (cap, used)
        if seen is None or used <= cap:
            return
        was_cap, was_used = seen
        limit = cap if cap < was_cap else max(cap, min(was_used, used))
        if used <= limit:
            return
        for stack in self.pack_stacks()[limit:][::-1]:
            self.drop_item(stack.get("id"), int(stack.get("qty", 1) or 1), quiet=True)
        self.notify("Your pack can't hold everything: some of it fell to the floor", 3.0)
        self._pack_seen = (cap, self.pack_used())

    def drop_item(self, item_id, qty=None, quiet=False) -> bool:
        """Put carried *item_id* on the floor beside the player: one copy of
        a weapon, else the whole stack (or *qty* of it). Taken off the body
        first if that was the last of it. It can be picked up again once the
        player has stepped away and comes back."""
        c = self.game.character
        stack = inv.find(c.inventory, item_id)
        d = rpg_items.get(item_id)
        if stack is None or warrior_fist.innate(item_id):
            return False
        have = int(stack.get("qty", 1) or 0)
        if qty is None:
            qty = 1 if (d is not None and d.category == rpg_items.WEAPON) else have
        qty = max(1, min(int(qty), have))
        before = eq.armour_class(c)
        left = have - qty
        if left <= 0:
            self._forget_in_slots(item_id)
        else:
            # Fewer copies than hands holding it: the off hand lets go first.
            for slot in (rpg_items.SLOT_SHIELD, rpg_items.SLOT_WEAPON):
                if list((c.equipment or {}).values()).count(item_id) > left \
                        and c.equipment.get(slot) == item_id:
                    if slot == rpg_items.SLOT_WEAPON:
                        self._cancel_bow_draw()
                    self.game.unequip(slot)
        kept = {k: v for k, v in stack.items() if k != "qty"}
        removed = inv.remove_item(c.inventory, item_id, qty)
        if removed <= 0:
            return False
        self._place_dropped(item_id, removed, kept)
        self._announce_ac(before)
        if not quiet:
            name = stack.get("name") or (d.name if d else item_id)
            self.notify(f"Dropped {name}" + (f" ({removed})" if removed > 1 else ""), 1.5)
        return True

    def _place_dropped(self, item_id, qty, stack) -> None:
        """An ordinary Item pickup on the ground beside the player."""
        ppos = self._player_pos()
        if ppos is None:
            return
        try:
            from .entities import ItemPickup
        except Exception:
            return
        ang = self.rng.uniform(0.0, math.tau)
        dist = self.rng.uniform(*DROP_DISTANCE)
        pos = [ppos[0] + math.cos(ang) * dist, ppos[1], ppos[2] + math.sin(ang) * dist]
        item = ItemPickup(pos)
        d = rpg_items.get(item_id)
        item.properties.update({
            "item_id": item_id,
            "quantity": int(qty),
            "display_name": stack.get("name") or (d.name if d else item_id),
            "_stack": dict(stack),
            "_await_away": True,
            "_dropped": True,
        })
        fio.things(self.logic).append(item)
        self._type_index_token = None      # force the type index to rebuild

    @staticmethod
    def _strip_copies(stack) -> int:
        """How many strip slots a carried *stack* may take: one per copy of a
        weapon -- each blade is drawn from a slot of its own, so a pair to
        dual wield costs two -- and one per stack of five of anything else
        (:func:`inventory.slot_sizes`; its count shows)."""
        if not stack:
            return 0
        return max(1, len(inv.slot_sizes(stack.get("id"), stack.get("qty", 1))))

    def strip_slots(self) -> List[Optional[Dict]]:
        """The strip's slots, each the carried stack in it or None. A weapon
        carried more than once is in a slot per copy, each shown as one.

        Kept honest on every ask, as the quick slots are: a thing no longer
        carried leaves its slot (a copy sold, the slot of the last one), and
        one picked up -- or another copy of a weapon -- takes the first free
        slot by itself."""
        c = getattr(self.game, "character", None)
        if c is None:
            return []
        size = self.strip_size()
        strip = getattr(c, "strip", None)
        if not isinstance(strip, list):
            strip = c.strip = []
        if len(strip) > size:
            del strip[size:]
        strip.extend([None] * (size - len(strip)))
        seen = getattr(c, "_strip_seen", None)
        if seen is None:
            seen = c._strip_seen = set()
        #: Copies of each item offered a slot so far (a weapon's can be more
        #: than one); an id only in *seen* (an older save) counts as one.
        offered = getattr(c, "_strip_offered", None)
        if offered is None:
            offered = c._strip_offered = {}
        carried = {}
        for stack in c.inventory or ():
            if isinstance(stack, dict) and stack.get("id") and int(stack.get("qty", 1) or 0) > 0:
                carried.setdefault(str(stack["id"]), stack)
        placed = {}
        known = set(getattr(c, "known_spells", ()) or ())
        for i, iid in enumerate(strip):
            if not iid:
                continue
            if str(iid).startswith(STRIP_SPELL):
                # A spell's slot lasts while the spell is known, one slot each.
                sid = str(iid)[len(STRIP_SPELL):]
                if sid not in known or rpg_magic.get(sid) is None or iid in strip[:i]:
                    strip[i] = None
                continue
            n = placed.get(iid, 0) + 1
            if n > self._strip_copies(carried.get(iid)):
                strip[i] = None
            else:
                placed[iid] = n
        for iid, stack in carried.items():
            want = self._strip_copies(stack)
            done = offered.get(iid, 1 if iid in seen else 0)
            while done < want:
                done += 1
                if placed.get(iid, 0) < want and None in strip:
                    strip[strip.index(None)] = iid
                    placed[iid] = placed.get(iid, 0) + 1
            offered[iid] = min(done, want)
            seen.add(iid)
        # Forget what has gone, so it is offered a slot again when it comes back.
        seen.intersection_update(carried)
        for iid in [k for k in offered if k not in carried]:
            del offered[iid]
        out, shown = [], {}
        for iid in strip:
            if iid and str(iid).startswith(STRIP_SPELL):
                spell = rpg_magic.get(str(iid)[len(STRIP_SPELL):])
                out.append({"id": iid, "spell": spell.id, "name": spell.name, "qty": 1})
                continue
            stack = carried.get(iid) if iid else None
            if stack is not None and self._strip_copies(stack) > 1:
                # One copy of a weapon per slot; five at most of anything else.
                sizes = inv.slot_sizes(iid, stack.get("qty", 1))
                k = shown.get(iid, 0)
                shown[iid] = k + 1
                stack = dict(stack, qty=sizes[min(k, len(sizes) - 1)])
            out.append(stack)
        return out

    def strip_hands(self) -> List[Optional[str]]:
        """Per strip slot, the hand its weapon copy is held in: ``"main"``,
        ``"off"`` or None. Copies of one weapon map to the hands in order --
        the first slot holding it is the main hand's copy when the main hand
        holds it, the next the off hand's. A spell readied in both hands is
        ``"both"``."""
        c = self.game.character
        main = eq.weapon(c)
        off = eq.offhand_weapon(c)
        out, seen = [], {}
        for stack in self.strip_slots():
            iid = stack.get("id") if stack else None
            hand = None
            if stack and stack.get("spell"):
                held = [h for h in ("main", "off")
                        if getattr(eq.hand_spell(c, h), "id", None) == stack["spell"]]
                hand = "both" if len(held) == 2 else held[0] if held else None
            elif iid:
                copy = seen.get(iid, 0)
                seen[iid] = copy + 1
                hands = [h for h, d in (("main", main), ("off", off))
                         if d is not None and d.id == iid]
                hand = hands[copy] if copy < len(hands) else None
            out.append(hand)
        return out

    def set_strip_slot(self, index: int, item_id, from_index=None) -> bool:
        """Put *item_id* (carried) in strip slot *index*, or empty it with
        None. Dragged from another strip slot (*from_index*), the two swap.
        From elsewhere, a copy without a slot yet takes this one; otherwise
        the slot it was in swaps with this one."""
        self.strip_slots()
        c = self.game.character
        strip = c.strip
        index = int(index)
        if not 0 <= index < len(strip):
            return False
        if item_id is None:
            strip[index] = None
            return True
        if str(item_id).startswith(STRIP_SPELL):
            sid = str(item_id)[len(STRIP_SPELL):]
            if sid not in (c.known_spells or ()) or rpg_magic.get(sid) is None:
                return False
            if item_id in strip:
                # One slot to a spell: the slot it was in takes this one's.
                strip[strip.index(item_id)] = strip[index]
            strip[index] = item_id
            return True
        if not inv.has_item(c.inventory, item_id, 1):
            return False
        if from_index is not None and 0 <= int(from_index) < len(strip) \
                and strip[int(from_index)] == item_id:
            strip[int(from_index)], strip[index] = strip[index], item_id
            return True
        if strip[index] == item_id:
            return True
        copies = self._strip_copies(inv.find(c.inventory, item_id))
        if item_id in strip and strip.count(item_id) >= copies:
            strip[strip.index(item_id)] = strip[index]
        strip[index] = item_id
        c._strip_seen.add(item_id)
        return True

    def select_strip_slot(self, index: int, hand=None) -> bool:
        """A strip slot picked, by a click or its number key: selected, and
        what is in it applied at once -- a weapon taken in hand (see
        :meth:`ready_weapon`); a spell taken up in the main hand and cast
        at once, the main hand's weapon (or spell) going into the slot the
        spell leaves (see :meth:`cast_from_strip`) -- or, given *hand* (Shift
        or a right click: ``"off"``), readied in that hand without casting
        (:meth:`ready_spell`); anything else used as a double-click would
        (:meth:`inventory_use`): a shield or armour worn, or taken off when
        already worn, a potion drunk. True if anything changed."""
        slots = self.strip_slots()
        index = int(index)
        if not 0 <= index < len(slots):
            return False
        self.strip_selected = index
        stack = slots[index]
        if not stack:
            return False
        if stack.get("spell"):
            if hand is None:
                return self.cast_from_strip(index)
            return self.ready_spell(stack["spell"], hand)
        d = rpg_items.get(stack.get("id"))
        if d is None:
            return False
        if d.category != rpg_items.WEAPON:
            return self.inventory_use(d.id)
        copy = sum(1 for st in slots[:index] if st and st.get("id") == d.id)
        c = self.game.character
        held = eq.hand_spell(c, "main")
        done = self.ready_weapon(d.id, copy)
        if done and held is not None and eq.hand_spell(c, "main") is None \
                and STRIP_SPELL + held.id not in c.strip:
            # The weapon took the hand from a spell: the spell takes the
            # weapon's slot, so the same key swaps them back again.
            c.strip[index] = STRIP_SPELL + held.id
        return done

    def _main_hand_entry(self):
        """What the main hand holds, as a strip entry: a weapon's item id,
        ``"spell:<id>"`` for a spell, or None (empty, or only the fists)."""
        c = self.game.character
        spell = eq.hand_spell(c, "main")
        if spell is not None:
            return STRIP_SPELL + spell.id
        iid = eq.equipped_id(c, rpg_items.SLOT_WEAPON)
        if not iid or warrior_fist.innate(iid) or not inv.has_item(c.inventory, iid, 1):
            return None
        return iid

    def _put_in_strip_slot(self, index: int, entry) -> None:
        """Put *entry* in strip slot *index*, out of any other slot it would
        hold one copy too many in (a spell has one slot; a weapon one per
        copy carried -- the main hand's copy is the first)."""
        strip = self.game.character.strip
        others = [k for k, v in enumerate(strip) if v == entry and k != index]
        if str(entry).startswith(STRIP_SPELL):
            room = 1
        else:
            room = self._strip_copies(inv.find(self.game.character.inventory, entry))
            self.game.character._strip_seen.add(entry)
        while others and len(others) + 1 > room:
            strip[others.pop(0)] = None
        strip[index] = entry

    def cast_from_strip(self, index: int) -> bool:
        """The number key (or a click) on a strip slot holding a spell.

        The spell is taken up in the main hand and cast at once, aimed as the
        hand's mouse button aims it (straight out along the facing). Whatever
        the main hand held -- a weapon, or another spell -- takes the spell's
        place in the slot, so the same key swaps them back. An empty main
        hand leaves the spell where it is, and a spell already in the main
        hand just casts. The spell stays in hand: its mouse button (and the
        attack key) cast it again. True if anything changed."""
        self.strip_slots()
        c = self.game.character
        strip = c.strip
        index = int(index)
        if not 0 <= index < len(strip) or not str(strip[index] or "").startswith(STRIP_SPELL):
            return False
        sid = str(strip[index])[len(STRIP_SPELL):]
        spell = rpg_magic.get(sid)
        if spell is None or sid not in (c.known_spells or ()):
            return False
        held = eq.hand_spell(c, "main")
        swapped = held is None or held.id != sid
        if swapped:
            if not c.can_use_magic():
                self.notify("You cannot use magic", 2.0)
                return False
            previous = self._main_hand_entry()
            if not self.equip_hand_spell(sid, "main"):
                return False
            if previous is not None:
                self._put_in_strip_slot(index, previous)
        cast = self.do_cast(aim="facing", hand="main")
        return swapped or bool(cast)

    def cycle_strip(self, step) -> bool:
        """Highlight the previous/next occupied quickbar slot without using it.

        A separate confirmation equips, consumes or uses the selection.
        """
        slots = self.strip_slots()
        if not any(slots):
            return False
        n = len(slots)
        i = int(self.strip_selected or 0)
        for _ in range(n):
            i = (i + (1 if step > 0 else -1)) % n
            if slots[i]:
                break
        self.strip_selected = i
        self._strip_confirm_pending = True
        return True

    def ready_spell(self, spell_id, hand="left") -> bool:
        """Ready a known spell in the physical *hand* (``"left"`` or
        ``"right"``), putting away what that hand held; or, when that hand
        already holds it, put it away. The spell then casts on that hand's
        mouse button. True if anything changed."""
        c = self.game.character
        spell = rpg_magic.get(spell_id)
        if spell is None or spell_id not in (c.known_spells or ()):
            return False
        held = eq.hand_spell(c, hand)
        if held is not None and held.id == spell_id:
            eq.unequip_spell(c, hand)
            self.cancel_spell_aim()
            self.notify(f"Put away {spell.name}", 1.5)
            return True
        if not c.can_use_magic():
            self.notify("You cannot use magic", 2.0)
            return False
        return self.equip_hand_spell(spell_id, hand)

    def ready_weapon(self, item_id, copy=None) -> bool:
        """Take a carried weapon in hand at once, or put it away if it is
        already there. *copy* is which copy of it (0, 1 ...) on the strip:
        a pair of the same blade is two copies, one per hand (see
        :meth:`strip_hands`); None means whichever is in hand.

        The main hand first. With the main hand already holding a weapon, a
        one-handed weapon goes to the off hand (the shield slot) and the two
        are dual wielded. A bow or a two-handed weapon can't be held in the
        off hand, so it takes the main hand -- and both. Neither can anything
        go beside a two-hander: the new weapon replaces it instead."""
        c = self.game.character
        d = rpg_items.get(item_id)
        if d is None or d.category != rpg_items.WEAPON \
                or not inv.has_item(c.inventory, item_id, 1):
            return False
        before = eq.armour_class(c)
        self._cancel_bow_draw()
        main = eq.weapon(c)
        off = eq.offhand_weapon(c)
        hands = [h for h, w in (("main", main), ("off", off))
                 if w is not None and w.id == item_id]
        if copy is None:
            held = hands[0] if hands else None
        else:
            held = hands[copy] if 0 <= copy < len(hands) else None
        if held is not None and not self.pack_has_room(item_id, 1):
            self._pack_full_note()          # nowhere to put it away
            return False
        if held == "main":
            eq.unequip(c, rpg_items.SLOT_WEAPON)
            if off is not None:
                # The off hand's weapon moves over: never a hand left empty
                # beside a held blade.
                eq.unequip(c, rpg_items.SLOT_SHIELD)
                self.game.equip(off.id)
            self.notify(f"Put away {d.name}", 1.5)
            self._announce_ac(before)
            return True
        if held == "off":
            eq.unequip(c, rpg_items.SLOT_SHIELD)
            self.notify(f"Put away {d.name}", 1.5)
            self._announce_ac(before)
            return True
        main_free = main is None or bool(main.get("innate"))
        if (not main_free and eq.can_dual_wield(d) and not eq.is_two_handed(main)
                and self.game.equip(item_id, rpg_items.SLOT_SHIELD)):
            self.notify(f"{d.name} in your off hand", 1.5)
        elif self.game.equip(item_id):
            self.notify(f"{d.name} in hand", 1.5)
        else:
            return False
        self._announce_ac(before)
        return True

    def _forget_in_slots(self, item_id) -> None:
        """*item_id* is leaving the pack: off the body, out of every slot."""
        c = self.game.character
        for slot, iid in list(c.equipment.items()):
            if iid == item_id:
                if slot == rpg_items.SLOT_WEAPON:
                    self._cancel_bow_draw()
                self.game.unequip(slot)
        quick = getattr(c, "quick_weapons", None) or []
        for i, iid in enumerate(quick):
            if iid == item_id:
                quick[i] = None
        strip = getattr(c, "strip", None) or []
        for i, iid in enumerate(strip):
            if iid == item_id:
                strip[i] = None

    def store_item_in_container(self, item_id, qty=None, onto=None) -> bool:
        """Put the carried stack of *item_id* in the open container -- all of
        it, or *qty* of it (half a stack split off with a right click);
        *onto* a container row holding the same thing, it joins that stack."""
        if self.container_thing is None:
            return False
        pinv = self.game.character.inventory
        index = next((i for i, st in enumerate(pinv) if st.get("id") == item_id), None)
        if index is None:
            return False
        return self.store_in_container(index, qty=qty, onto=onto)

    @staticmethod
    def _same_stack(a, b) -> bool:
        """Whether two stacks may be one: the same thing, of the same rarity,
        and stolen alike (joining must not launder stolen goods)."""
        import game.sim.ownership as own
        return (isinstance(a, dict) and isinstance(b, dict)
                and a.get("id") == b.get("id")
                and rpg_items.rarity_of(a) == rpg_items.rarity_of(b)
                and own.is_stolen(a) == own.is_stolen(b)
                and a.get(own.STOLEN_FROM) == b.get(own.STOLEN_FROM))

    def split_container_stack(self, index: int, qty: int, onto=None) -> bool:
        """Move *qty* of the open container's stack at *index* within it: onto
        the stack at row *onto* (the same thing: they join), or, with *onto*
        None, into a stack of its own. A container may hold the same thing in
        several stacks; the player's pack keeps one record per thing."""
        items = self.container_inventory()
        if not (0 <= int(index) < len(items)):
            return False
        stack = items[int(index)]
        have = int(stack.get("qty", 1) or 1)
        n = max(1, min(int(qty or 1), have))
        if isinstance(onto, int) and not isinstance(onto, bool):
            if onto == index or not (0 <= onto < len(items)):
                return False
            other = items[onto]
            if not self._same_stack(stack, other):
                return False
            other["qty"] = int(other.get("qty", 1) or 1) + n
            stack["qty"] = have - n
            if stack["qty"] <= 0:
                items.pop(int(index))
            return True
        if n >= have:
            return False                 # nothing left behind: no split
        stack["qty"] = have - n
        items.append(dict(stack, qty=n))
        return True

    def item_drop(self, source, target) -> bool:
        """One drag and drop between any of the item windows: the pack and the
        body (C), the strip, and an open container or corpse.

        *source* is ``(kind, key, item id)`` and *target* ``(kind, key)``,
        where kind is ``pack``, ``equip``, ``quick``, ``strip`` or
        ``container`` (key: a slot, a slot index, or a container row).

        A source may carry a fourth item, a count: half a stack split off
        with a right click (``(kind, key, item id, n)``). Only *n* then move
        into or out of a container (onto a container row of the same thing
        they join it; within the container they become a stack of their
        own). Within the pack and the strip a split is the whole stack again,
        as the pack keeps one record per thing (its slots of five are only
        how it is shown)."""
        skind, skey, iid = source[0], source[1], source[2]
        tkind, tkey = target[0], target[1]
        qty = int(source[3]) if len(source) > 3 and source[3] else None
        if not iid:
            return False
        if skind in ("spell", "spell_hand") and tkind == "strip":
            return self.set_strip_slot(int(tkey), STRIP_SPELL + str(iid))
        if skind == "strip" and str(iid).startswith(STRIP_SPELL):
            # A spell's slot: rearranged on the strip, taken off it, or
            # readied in a hand it is dropped on.
            if tkind == "strip":
                return self.set_strip_slot(int(tkey), iid)
            if tkind in ("hand", "equip"):
                sid = str(iid)[len(STRIP_SPELL):]
                return self.inventory_move(("spell", None, sid), target, sid)
            return self.set_strip_slot(int(skey), None)
        if skind in ("spell", "spell_hand") or tkind == "hand":
            return self.inventory_move(source, target, iid)
        if skind == "container":
            items = self.container_inventory()
            row = skey if (isinstance(skey, int) and 0 <= skey < len(items)
                           and items[skey].get("id") == iid) else next(
                (i for i, st in enumerate(items) if st.get("id") == iid), None)
            if tkind == "container":
                if qty is None or row is None:
                    return False
                return self.split_container_stack(row, qty, tkey)
            if row is None or not self.take_from_container(row, qty=qty):
                return False
            if iid == rpg_items.GOLD:
                return True                          # coin goes to the purse
            if tkind == "strip":
                return self.set_strip_slot(int(tkey), iid)
            if tkind in ("equip", "quick"):
                return self.inventory_move(("pack", None, iid), (tkind, tkey), iid)
            return True
        if tkind == "container":
            return self.store_item_in_container(
                iid, qty=qty, onto=tkey if isinstance(tkey, int) else None)
        if tkind == "strip":
            return self.set_strip_slot(int(tkey), iid,
                                       from_index=skey if skind == "strip" else None)
        if skind == "strip":
            if tkind == "pack":
                return self.set_strip_slot(int(skey), None)
            return self.inventory_move(("pack", None, iid), (tkind, tkey), iid)
        return self.inventory_move(source, (tkind, tkey), iid)

    def inventory_assign_quick(self, item_id) -> bool:
        """Assign: put a weapon in the first free quick slot."""
        slots = self.quick_weapon_slots()
        if any(e and e["id"] == item_id for e in slots):
            return True
        for i, e in enumerate(slots):
            if e is None:
                if self.set_quick_weapon(i, item_id):
                    self.notify(f"Quick slot {i + 1}", 1.5)
                    return True
                return False
        self.notify("The quick slots are full: drag it onto one to swap.", 2.5)
        return False

    def use_health_potion(self):
        """The quick-heal key: the strongest healing potion carried, or else
        something to eat. Health does not come back on its own, so a wounded
        player with no potions used to be told "No healing potions" while
        carrying bread that heals."""
        c = self.game.character
        for pid in ("potion_heal", "potion_heal_minor"):
            if inv.has_item(c.inventory, pid):
                self.game.use_item(pid)
                self.notify("Drank a healing potion")
                return True
        food = self._healing_food()
        if food is not None:
            if c.health >= c.max_health:
                self.notify("You are not hurt")
                return False
            self.game.use_item(food.id)
            self.notify(f"Ate {food.name.lower()}")
            return True
        self.notify("No healing potions or food")
        return False

    def _healing_food(self):
        """The cheapest food carried that heals, or None (eat the bread before
        the flour)."""
        best = None
        for stack in self.game.character.inventory:
            d = rpg_items.get(stack.get("id")) if isinstance(stack, dict) else None
            if d is None or not d.get("food") or int(stack.get("qty", 0) or 0) <= 0:
                continue
            if not any(e.get("kind") == "restore_health" for e in d.get("effects", []) or ()):
                continue
            if best is None or d.value < best.value:
                best = d
        return best

    # -- overhead speech bubbles -------------------------------------------
    def _quest_ids_in_dialogue(self, tree) -> List[str]:
        """Quest ids a dialogue tree can start (for the '!' available-quest cue).

        Asked for every NPC near the player every frame (the speech bubbles),
        so the walk is kept per tree object: a tree is authored data, and the
        cache holds the tree itself, so an id is never mistaken for a new one."""
        if not isinstance(tree, dict):
            return []
        memo = self.__dict__.setdefault("_dialogue_quest_ids", {})
        nodes = tree.get("nodes")
        size = len(nodes) if isinstance(nodes, dict) else 0
        hit = memo.get(id(tree))
        if hit is not None and hit[0] is tree and hit[1] == size:
            return hit[2]
        if len(memo) > 512:
            memo.clear()
        out = self._walk_quest_ids(tree)
        memo[id(tree)] = (tree, size, out)
        return out

    @staticmethod
    def _walk_quest_ids(tree) -> List[str]:
        out = []
        for node in (tree.get("nodes", {}) or {}).values():
            actions = list(node.get("on_enter", []) or [])
            for r in node.get("responses", []) or []:
                actions.extend(r.get("actions", []) or [])
            for a in actions:
                if isinstance(a, dict) and a.get("op") == "start_quest":
                    qid = a.get("quest") or a.get("value")
                    if qid:
                        out.append(str(qid))
        return out

    def bubble_kind(self, npc):
        """What speech bubble (if any) belongs over *npc*: 'quest' (an available
        quest, '!'), 'talk' (dialogue/trade, '…'), or None (nothing to say)."""
        p = npc.properties
        if str(p.get("aggression")) == "hostile":
            return None
        tree = authored_dialogue(p)
        for qid in self._quest_ids_in_dialogue(tree):
            if not self.game.quests.is_active(qid) and not self.game.quests.is_complete(qid):
                return "quest"
        if tree or p.get("merchant"):
            return "talk"
        return None

    # -- marks above heads ---------------------------------------------------
    def set_head_mark(self, npc, mark) -> None:
        """Show *mark* ("!" heightened, "?" puzzled) above *npc*'s head, or
        clear it with None. What a mood system sets; a mark set here wins
        over the ones the game derives (see :meth:`head_mark`)."""
        if npc is None:
            return
        props = npc.properties
        if mark in HEAD_MARKS:
            props["_head_mark"] = mark
            self._head_marked[id(npc)] = npc
        else:
            props.pop("_head_mark", None)
            self._head_marked.pop(id(npc), None)

    def flash_head_mark(self, npc, mark="!", seconds: float = MARK_FLASH_SECONDS) -> None:
        """Show *mark* over *npc* for a moment: the guard who has just seen
        something and is about to do something about it."""
        if npc is None or mark not in HEAD_MARKS:
            return
        import time as _time
        npc.properties["_head_mark"] = mark
        npc.properties["_head_mark_until"] = _time.monotonic() + float(seconds)
        self._head_marked[id(npc)] = npc

    def head_mark(self, npc):
        """The mark over *npc* now, or None.

        Set explicitly (:meth:`set_head_mark`), or heightened by what the NPC
        is doing: a guard coming to arrest the player, stopping them, or
        running them down shows "!". Escorting a prisoner is calm.
        """
        props = getattr(npc, "properties", None) or {}
        if props.get("dead"):
            return None
        mark = props.get("_head_mark")
        until = props.get("_head_mark_until")
        if until is not None:
            import time as _time
            if _time.monotonic() >= float(until):
                props.pop("_head_mark", None)
                props.pop("_head_mark_until", None)
                self._head_marked.pop(id(npc), None)
                mark = None
        if mark in HEAD_MARKS:
            return mark
        if npc is self._arrest_guard and self._arrest_state in ("approach", "ready"):
            return "!"
        if npc in self._arrest_pursuers:
            return "?" if props.get("sched_state") == "SEARCH" else "!"
        return None

    def head_marks(self):
        """(npc, mark) for every NPC with a mark over its head right now."""
        seen = set()
        out = []
        candidates = list(self._head_marked.values())
        candidates.append(self._arrest_guard)
        candidates.extend(self._arrest_pursuers)
        for npc in candidates:
            if npc is None or id(npc) in seen:
                continue
            seen.add(id(npc))
            mark = self.head_mark(npc)
            if mark is not None:
                out.append((npc, mark))
        return out

    def bubble_npcs(self, player_pos, radius: float = BUBBLE_RADIUS):
        """(npc, kind) for nearby NPCs that have something to say, nearest first.

        An NPC with a mark over its head (see :meth:`head_mark`) shows that
        instead of a speech bubble."""
        out = []
        r2 = radius * radius
        px, pz = player_pos[0], player_pos[2]
        for npc in self.npcs():
            # Distance first: the HUD asks every frame, and only the few NPCs
            # in reach are worth reading a dialogue tree for.
            dx = npc.pos[0] - px
            dz = npc.pos[2] - pz
            d = dx * dx + dz * dz
            if d > r2:
                continue
            kind = self.bubble_kind(npc)
            if kind is None or self.head_mark(npc) is not None:
                continue
            out.append((d, npc, kind))
        out.sort(key=lambda t: t[0])
        return [(npc, kind) for _d, npc, kind in out]

    # -- dialogue -----------------------------------------------------------
    def _actors_near(self, pos, radius: float):
        """The actors within *radius* (XZ) of *pos*, as candidates: one index
        query rather than a walk of every actor. Positions are this tick's
        snapshot, so callers re-measure the few that come back.

        Logic thread only (the index is rebuilt there); None without an index,
        when callers fall back to their full scans."""
        wi = self._world_index()
        if wi is None:
            return None
        actors = wi.actors
        return [actors[i] for i in wi.rows_near(float(pos[0]), float(pos[2]),
                                                radius).tolist()]

    def nearest_talkable(self, player_pos, radius: float = TALK_RADIUS):
        best, best_d = None, radius * radius
        near = self._actors_near(player_pos, radius)
        if near is None:
            pool = self.npcs()
        else:
            npc_ids = self._type_ids("npc")
            pool = [t for t in near
                    if id(t) in npc_ids and not t.properties.get("dead", False)]
        for npc in pool:
            if not authored_dialogue(npc.properties) and not npc.properties.get("merchant"):
                continue
            if str(npc.properties.get("aggression")) == "hostile":
                continue
            dx = npc.pos[0] - player_pos[0]
            dz = npc.pos[2] - player_pos[2]
            d = dx * dx + dz * dz
            if d < best_d:
                best, best_d = npc, d
        return best

    def start_dialogue(self, npc, player) -> bool:
        noticeboard = str(npc.properties.get("type", "")).replace("_", "").lower() == "noticeboard"
        arrest = npc is self._arrest_guard and self._arrest_state == "ready"
        if not noticeboard and not arrest:
            # No talking in a fight, nor with anyone in one.
            reason = self.talk_block(npc)
            if reason:
                self.notify(reason)
                return False
        tree = authored_dialogue(npc.properties)
        self.dialogue_selected = 0
        self.dialogue_npc = npc
        if str(npc.properties.get("type", "")).replace("_", "").lower() == "noticeboard":
            # A board has no memory of the player, no face and no topics.
            self.dialogue = DialogueRunner(self._notice_board_tree(npc), store=self.store)
            if self.dialogue.start() is None:
                self.end_dialogue()
                return False
            return True
        if (npc is self._arrest_guard and self._arrest_state == "ready"
                and int(self.game.character.bounty or 0) > 0):
            tree = self._arrest_tree(npc)
        if npc.properties.get("merchant"):
            self.merchant_npc = npc
        # Publish the partner's remembered standing under generic talk.* keys so
        # both the synthesised greeting below and authored dialogue can react to
        # this NPC's memory of the player (talk.tier / talk.wronged / …).
        disp.write_talk_keys(self.store, self.game.character, npc.properties)
        if not tree:
            # a bare merchant/greeter: synthesise a tiny greeting tree
            tree = self._default_tree(npc)
        if self._is_arrest_guard(npc) and npc is not self._arrest_guard:
            tree = self._law_payment_tree(npc, tree)
        tree = self._with_first_impression(tree, npc)
        tree = self._with_reputation(tree, npc)
        if getattr(self, "living", None) is not None:
            tree = self.living.prepare_tree(tree, npc)
        tree = self._with_mind_topic(tree, npc)
        tree = self._with_training_topics(tree, npc)
        tree = self._with_fortune_topics(tree, npc)
        tree = self._with_quest_lines(tree, npc)
        self.dialogue = DialogueRunner(
            tree, store=self.store,
            give_item=lambda item: inv.add_item(self.game.character.inventory, item),
            take_item=lambda iid, q: self._dialogue_take(iid, q, tree),
            has_item=lambda iid, q: self._dialogue_has(iid, q, tree),
            on_action=lambda a: self._dialogue_action(npc, a),
        )
        view = self.dialogue.start()
        if view is None:
            self.end_dialogue()
            return False
        # Note the conversation for any quest 'talk to X' objective.
        self.record_talk(npc)
        return True

    def _with_mind_topic(self, tree, npc):
        """*tree* with "What's on your mind?" among the opening responses -- a
        copy -- answered by the NPC explaining what it is doing and why, from
        the same state and knowledge its behaviour runs on. Not offered by
        anyone hostile, or during an arrest."""
        p = npc.properties
        if (not isinstance(tree, dict) or str(p.get("aggression")) == "hostile"
                or npc is self._arrest_guard):
            return tree
        start = tree.get("start")
        nodes = tree.get("nodes") or {}
        if start not in nodes:
            return tree
        try:
            facts = sim_knowledge.facts(self.store, actor_key(npc))
        except Exception:
            facts = []
        try:
            intents = self.director.evaluate(npc)
        except Exception:
            intents = []
        import copy
        tree = copy.deepcopy(tree)
        tree["nodes"]["_mind"] = {
            "text": mental_state.speak_mind(p, facts, intents, self.player_key),
            "responses": [{"text": "I see.", "goto": start}]}
        resp = tree["nodes"][start].setdefault("responses", [])
        resp.insert(max(0, len(resp) - 1), {"text": "What's on your mind?", "goto": "_mind"})
        return tree

    def _with_training_topics(self, tree, npc):
        """*tree* with what this NPC teaches among the opening responses -- a
        copy: training in its skills, its spells, and, for a teacher of the
        Arcane Circle, joining it. Not offered by anyone hostile, or during
        an arrest (game/rpg/training.py)."""
        p = npc.properties
        if (not isinstance(tree, dict) or str(p.get("aggression")) == "hostile"
                or npc is self._arrest_guard):
            return tree
        start = tree.get("start")
        if start not in (tree.get("nodes") or {}):
            return tree
        offers = []
        if rpg_training.is_trainer(p):
            offers.append({"text": TRAIN_PROMPT, "goto": "END",
                           "actions": [{"op": "open_training"}]})
        if rpg_training.is_tutor(p):
            offers.append({"text": TUTOR_PROMPT, "goto": "END",
                           "actions": [{"op": "open_tutor"}]})
        c = self.game.character
        if (offers and rpg_training.guild_of(p) == rpg_training.ARCANE_CIRCLE
                and c.can_use_magic() and not guilds.is_member(c, rpg_training.ARCANE_CIRCLE)):
            offers.append({"text": JOIN_CIRCLE_PROMPT, "goto": "END",
                           "actions": [{"op": "join_guild",
                                        "guild": rpg_training.ARCANE_CIRCLE}]})
        if not offers:
            return tree
        import copy
        tree = copy.deepcopy(tree)
        resp = tree["nodes"][start].setdefault("responses", [])
        resp[:0] = offers
        return tree

    def _fortune_key(self, npc, option) -> str:
        return f"fortune.{disp.mem_key(npc.properties)}.{option}"

    def _facts_about_player(self, npc):
        """What *npc* believes about the player, most certain first."""
        try:
            facts = sim_knowledge.facts(self.store, actor_key(npc))
        except Exception:
            return []
        mine = [f for f in facts if self.player_key in (f.get("actor"), f.get("target"))]
        return sorted(mine, key=lambda f: -float(f.get("certainty", 0.0)))

    def _with_fortune_topics(self, tree, npc):
        """*tree* with the Charm & Luck responses this NPC offers today (see
        game/rpg/fortune.py) among the opening ones -- a copy. Not for anyone
        hostile, during an arrest, or once used today."""
        p = npc.properties
        if (not isinstance(tree, dict) or str(p.get("aggression")) == "hostile"
                or npc is self._arrest_guard):
            return tree
        start = tree.get("start")
        if start not in (tree.get("nodes") or {}):
            return tree
        c = self.game.character
        options = rpg_fortune.available(
            c, merchant=bool(p.get("merchant")), guard=self._is_guard(npc),
            bounty=self.law.bounty(self._law_region(npc.pos, npc)),
            knows_of_player=bool(self._facts_about_player(npc)))
        today = str(self.clock.day)
        options = [o for o in options
                   if self.store.get(self._fortune_key(npc, o), "") != today]
        if not options:
            return tree
        import copy
        tree = copy.deepcopy(tree)
        tree["nodes"]["_fortune"] = {"text": "...",
                                     "responses": [{"text": "Of course.", "goto": start}]}
        resp = tree["nodes"][start].setdefault("responses", [])
        for option in options:
            pct = int(round(rpg_fortune.chance(c, option) * 100))
            resp.insert(max(0, len(resp) - 1), {
                "text": f"{rpg_fortune.TAG} {rpg_fortune.OPTIONS[option][0]}  ({pct}%)",
                "goto": "_fortune", "actions": [{"op": "fortune", "option": option}]})
        return tree

    def _scene_repay(self, npc, action) -> None:
        """Dynamic mode: the player offers the gold someone came for
        (game/living/scene_talk.py). Calm, they take it. Infuriated or
        resentful, a d20 says whether gold is enough -- told once the die has
        landed. A bad roll: they refuse it, the player keeps the gold, and
        they attack."""
        import game.living.scene_talk as scene_talk
        import game.rpg.skills as sk
        gold = int(action.get("gold", 0) or 0)
        if gold <= 0 or int(self.game.character.gold) < gold:
            self.notify(f"You haven't got {gold} gold.", 3.0)
            return
        refused_key = f"scene.{action.get('scene', '')}.repay_refused"
        if str(self.store.get(refused_key, "0")) == "1":
            self.bark(npc, scene_talk.REFUSED_AGAIN[0])
            return
        p = npc.properties
        c = self.game.character
        disposition = disp.of(c, p, self.store)
        mood = scene_talk.temper(disposition, p.get("fire_mood") == "furious")
        name = str(p.get("display_name") or p.get("name") or "They")

        def settle(grudging):
            if int(c.gold) < gold:
                self.notify(f"You haven't got {gold} gold.", 3.0)
                return
            self.game.add_gold(-gold)
            director = getattr(getattr(self, "living", None), "scenarios", None)
            if director is not None:
                director.repaid(npc, action.get("scene", ""), action.get("event", 0), gold)
            self.bark(npc, self.rng.choice(scene_talk.ACCEPTED_GRUDGINGLY if grudging
                                           else scene_talk.ACCEPTED))
            self.notify("Debt repaid.", 3.0)

        if not mood:
            settle(False)
            return
        speech = float(c.skill(sk.SPEECHCRAFT))
        chance = scene_talk.accept_chance(mood, speech)
        why = (f"{mood.capitalize()} (disposition {disposition}) "
               f"{scene_talk.ACCEPT_CHANCE[mood] * 100:.0f}% + Speechcraft {int(speech)} "
               f"× {scene_talk.SPEECH_BONUS * 100:.1f}% — {chance * 100:.0f}%")
        dice = getattr(self.game, "dice", None)
        if dice is not None:
            from .diceroll import roll_check
            roll = roll_check(dice, chance, f"{name} takes the gold", source="dialogue.repay",
                              why=why, context={"against_name": name,
                                                "against_side": self.side_of(npc)})
            took = bool(roll["success"])
        else:
            took = self.rng.random() <= chance

        def tell():
            if took:
                settle(True)
                return
            self.store.set(refused_key, "1")
            self.bark(npc, self.rng.choice(scene_talk.REFUSED))
            self.notify(f"{name} won't take your gold -- and draws on you!", 3.5)
            # A bad roll: gold is not enough, and they settle it another way.
            npc.properties["combatant"] = True
            if not npc.properties.get("dead"):
                self.end_dialogue()
                self._sim_engage(npc, self.player_actor)
            # Then a d6 + Luck: does the player keep their gold?
            self._keep_gold_roll(npc, gold, name)

        # Told once the die has landed, never before (RULES.md §1).
        self._after_dice(self._reveal_delay(self.player_actor), tell)

    def _keep_gold_roll(self, npc, gold, name) -> None:
        """An angry seeker has refused the gold: a d6 plus the player's Luck
        bonus (armour_class.luck_bonus) of at least
        scene_talk.KEEP_GOLD_TARGET keeps it; less and they take it anyway."""
        import game.living.scene_talk as scene_talk
        from .rpg.armour_class import luck_bonus
        c = self.game.character
        luck = int(c.attrs.get(attr.LUCK, 40))
        bonus = luck_bonus(luck)
        target = scene_talk.KEEP_GOLD_TARGET
        dice = getattr(self.game, "dice", None)
        notation = f"1d6{bonus:+d}" if bonus else "1d6"
        if dice is not None:
            roll = dice.request_roll(notation, target=target, source="dialogue.keep_gold",
                                     context={"label": "Keep your gold",
                                              "why": f"d6 + Luck {luck} ({bonus:+d}), need {target}+",
                                              "against_name": name,
                                              "against_side": self.side_of(npc)})
            kept = bool(roll.get("success"))
        else:
            kept = self.rng.randint(1, 6) + bonus >= target

        def tell():
            if kept:
                self.notify("You keep your gold.", 3.0)
                return
            taken = min(int(gold), int(c.gold))
            if taken <= 0:
                return
            self.game.add_gold(-taken)
            try:
                coins = rpg_items.make("gold", taken) or inv.make_item("gold", "Gold", qty=taken)
                inv.add_item(inv.get_inventory(npc), coins)
            except Exception:
                pass
            self.bark(npc, self.rng.choice(scene_talk.SNATCHED))
            self.notify(f"{name} takes {taken} gold anyway.", 3.5)

        self._after_dice(self._reveal_delay(self.player_actor), tell)

    def _fortune_action(self, npc, option) -> None:
        """Roll a Charm & Luck response, apply what it wins, and put the
        NPC's answer on the page the conversation turns to next."""
        from .diceroll import roll_check
        c = self.game.character
        p = npc.properties
        text, _difficulty, win, lose = rpg_fortune.OPTIONS[option]
        name = p.get("display_name") or p.get("name") or "them"
        # A d20 the player watches in their roll box, over them, the NPC
        # named in their side's colour (RULES.md §1).
        roll = roll_check(self.game.dice, rpg_fortune.chance(c, option),
                          rpg_fortune.roll_label(option, name), source="dialogue.fortune",
                          why=rpg_fortune.why(c),
                          context={"option": option, "against_name": name,
                                   "against_side": self.side_of(npc)})
        self.store.set(self._fortune_key(npc, option), str(self.clock.day))
        line = win if roll["success"] else lose
        told = []                       # toasts, once the die has landed
        if roll["success"]:
            if option == "haggle":
                disp.remember(self.store, p, "charmed")
            elif option == "pardon":
                region = self._law_region(npc.pos, npc)
                forgiven = self.law.forgive(region, 0.5)
                told.append((f"Bounty reduced by {forgiven} gold.", 4.0))
            elif option == "favour":
                gold = self.rng.randint(5, 25)
                c.gold += gold
                told.append((f"{name} gave you {gold} gold.", 3.5))
            elif option == "rumours":
                heard = []
                for fact in self._facts_about_player(npc)[:3]:
                    told = dict(fact)
                    for k in ("actor", "target"):
                        if told.get(k) == self.player_key:
                            told[k + "_name"] = "you"
                    heard.append(sim_knowledge.phrase(told))
                line = ("They say " + "; and that ".join(heard) + "." if heard
                        else lose)
        node = (self.dialogue.tree.get("nodes") or {}).get("_fortune") \
            if self.dialogue is not None else None
        # What they answer, and what it won, are told when the die lands --
        # never ahead of it (RULES.md §1): until then they only hesitate.
        if node is not None:
            node["text"] = "..."

        def tell():
            if node is not None:
                node["text"] = line
            for text, seconds in told:
                self.notify(text, seconds)
        self._after_dice(self._reveal_delay(self.player_actor), tell)

    def _with_first_impression(self, tree, npc):
        """*tree* with the NPC's reaction to the player's face put in front of
        its opening line -- a copy, never the authored tree itself. Plain faces
        draw no comment. Hostile-looking strangers aside, only someone meeting
        the player afresh remarks on it; an old friend has seen it before."""
        c = self.game.character
        line = rpg_cha.greeting_line(rpg_cha.charisma_of(c),
                                     npc.properties.get("name", ""))
        if not line or not isinstance(tree, dict):
            return tree
        if disp.of(c, npc.properties, self.store) >= 75:
            return tree
        start = tree.get("start")
        nodes = tree.get("nodes") or {}
        node = nodes.get(start)
        if not isinstance(node, dict):
            return tree
        import copy
        tree = copy.deepcopy(tree)
        node = tree["nodes"][start]
        node["text"] = f"{line} {node.get('text', '')}".strip()
        return tree

    def _repel_hostiles(self) -> None:
        """A truly repulsive face can end a fight before it starts: a hostile
        brigand or cultist who gets a proper look at the player may decide it
        wants no part of them, lower its weapon and back off for a few hours.
        Each actor makes that judgement once per meeting; monsters and beasts
        do not care what anyone looks like."""
        c = self.game.character
        chance = rpg_cha.repel_chance(rpg_cha.charisma_of(c))
        # An evil soul is one of their own (game/rpg/alignment.py).
        kin = rpg_align.kinship(c.alignment)
        if chance <= 0.0 and not kin:
            return
        ppos = self._player_pos()
        if ppos is None:
            return
        now = self.clock.day * 24.0 + self.clock.hour
        for t in self._actors:
            p = t.properties
            if str(p.get("aggression")) != "hostile" or p.get("triggered", False):
                continue
            if p.get("monster_type", "human") != "human":
                continue
            if str(p.get("faction") or p.get("team")) not in REPELLABLE_FACTIONS:
                continue
            if self._dist2d(t.pos, ppos) > REPEL_RADIUS:
                p.pop("_repel_judged", None)
                continue
            if p.get("_repel_judged"):
                continue
            p["_repel_judged"] = True
            kindred = kin and rpg_align.of_npc(p) <= -30
            if not kindred and (chance <= 0.0 or self.rng.random() >= chance):
                continue
            p["aggression"] = "passive"
            p["triggered"] = True
            p["awake"] = False
            p.pop("_aggro_target", None)
            p["_repelled_until"] = now + REPEL_HOURS
            name = p.get("display_name", "The brigand")
            if kindred:
                self.notify(f"{name} nods to you: one of their own.", 3.5)
            else:
                self.notify(f"{name} takes one look at your face and wants no part of you.",
                            3.5)
        # Courage returns with time.
        for t in self._actors:
            p = t.properties
            until = p.get("_repelled_until")
            if until is not None and now >= float(until):
                p.pop("_repelled_until", None)
                p.pop("_repel_judged", None)
                p["aggression"] = "hostile"
                p["triggered"] = False

    def _default_tree(self, npc):
        name = npc.properties.get("display_name", "Villager")
        # Effective disposition includes this NPC's memory of the player, so the
        # greeting reflects a history of kindness or of wrongs, not just a base.
        value = disp.of(self.game.character, npc.properties, self.store)
        if disp.has_flag(self.store, npc.properties, "wronged"):
            greeting = "You. I've not forgotten what you did. State your business and go."
        elif value >= 80:
            greeting = "Ah, it's you! Always good to see a friend of mine."
        elif value >= 55:
            greeting = "Well met, friend. What can I do for you?"
        elif value >= 30:
            greeting = "Well met, traveller."
        else:
            greeting = "What do you want?"
        responses = [{"text": "Just passing through. Farewell.", "goto": "END"}]
        if npc.properties.get("merchant"):
            responses.insert(0, {"text": "Let's trade.", "goto": "END",
                                 "actions": [{"op": "open_trade"}]})
        responses.insert(0 if not npc.properties.get("merchant") else 1,
                         {"text": "(Persuade)", "goto": "END",
                          "actions": [{"op": "persuade"}]})
        return {"start": "g", "nodes": {"g": {"text": greeting, "responses": responses}}}

    def _shop_closed_text(self, npc) -> str:
        """Why a flour shop will not trade, and when it will: "The shop is
        closed." alone left a new player at 08:00 with no idea it opens at
        half past nine."""
        p = npc.properties
        who = str(p.get("display_name") or p.get("name") or "The shopkeeper")
        opens = self.flour_supply.opening_hour(npc)
        at = f"{int(opens):02d}:{int(round((opens % 1) * 60)) % 60:02d}"
        hour = float(self.clock.hour)
        if hour < opens:
            return f"The shop is closed. {who} opens at {at}."
        entry = self._schedule_entry(npc)
        if hour >= 12.0 and (entry is None or entry.get("state") != sched.WORKING):
            return f"The shop is closed for the night. {who} opens at {at} tomorrow."
        return f"The shop is closed: {who} is away from it just now."

    def _dialogue_action(self, npc, action):
        op = action.get("op")
        if op == "fortune":
            self._fortune_action(npc, str(action.get("option", "")))
        elif op == "pay_bounty":
            self._pay_bounty()
        elif op == "begin_escort":
            self._begin_escort()
        elif op == "resist_arrest":
            self._start_arrest_pursuit()
        elif op == "open_trade":
            if (npc.properties.get("flour_target")
                    and not self.flour_supply.is_open(npc)):
                self.end_dialogue()
                self.merchant_npc = None
                self.notify(self._shop_closed_text(npc), 5.0)
                return
            region = self._law_region(npc.pos, npc)
            if self.law.curfew(region, self._law_now()):
                self.end_dialogue()
                self.merchant_npc = None
                self.notify("The shutters are barred until the watch lifts the curfew.", 4.0)
                return
            c = self.game.character
            if rpg_cha.merchant_refuses(rpg_cha.charisma_of(c),
                                        disp.of(c, npc.properties, self.store)):
                self.end_dialogue()
                self.merchant_npc = None
                name = npc.properties.get("display_name", "The merchant")
                self.notify(f"{name} won't trade with you: \"Not with that face. "
                            f"You'll scare off my real customers.\"", 4.5)
                return
            self.merchant_npc = npc
            self.end_dialogue()
            self.open_screen = "trade"
        elif op == "persuade":
            r = guilds.persuade(self.game.character, npc.properties, self.rng,
                                dice=self.game.dice, side=self.side_of(npc))
            said = "They warm to you." if r["success"] else "That didn't help."
            # Told once the die has landed, never before (RULES.md §1).
            self._after_dice(self._reveal_delay(self.player_actor),
                             lambda: self.notify(said))
        elif op == "start_quest":
            self.game.start_quest(action.get("quest", action.get("value", "")))
            disp.remember(self.store, npc.properties, "quest_accepted")
        elif op == "advance_quest":
            self.game.quests.advance(action.get("quest", ""))
        elif op == "complete_quest":
            self.game.complete_quest(action.get("quest", ""))
            self._quest_completed(_quests.get(action.get("quest", "")))
            # Finishing a quest for this NPC is a lasting good turn they remember.
            disp.remember(self.store, npc.properties, "quest_helped")
        elif op == "join_guild":
            if guilds.join(self.game.character, action.get("guild", "")):
                self.notify(f"You have joined the {guilds.get(action.get('guild','')).name}.")
        elif op in ("open_training", "open_tutor"):
            self.open_teaching(npc, "training" if op == "open_training" else "tutor")
        elif op == "scene_repay":
            self._scene_repay(npc, action)

    def _dialogue_quest_item(self, iid, tree):
        if getattr(self, "coop", None) is None:
            return False
        for qid in self._walk_quest_ids(tree):
            q = _quests.get(qid)
            if q is not None and q.coop_scope == "party" and self.game.quests.is_active(qid):
                if any(s.condition_kind() == "fetch" and s.condition_target() == iid for s in q.stages):
                    return True
        return False

    def _dialogue_has(self, iid, count, tree):
        if self._dialogue_quest_item(iid, tree):
            return self.coop.party_quests.quantity(iid) >= count
        if iid == "gold":
            # The player's gold is a purse, not a stack in the pack.
            return int(self.game.character.gold) >= int(count)
        return inv.has_item(self.game.character.inventory, iid, count)

    def _dialogue_take(self, iid, count, tree):
        if self._dialogue_quest_item(iid, tree):
            return self.coop.party_quests.take(iid, count)
        if getattr(self, "coop", None) is not None and not inv.has_item(self.game.character.inventory, iid, count):
            from .multiplayer.quests import QuestError
            raise QuestError("The required items are no longer available.")
        return inv.remove_item(self.game.character.inventory, iid, count) > 0

    def choose(self, index: int) -> None:
        if self.dialogue is None:
            return
        coop=getattr(self,"coop",None)
        if coop is not None:
            view=coop.party_quests.transaction(lambda:self.dialogue.choose(index))
        else:
            view = self.dialogue.choose(index)
        self.dialogue_selected = 0
        if view is None:
            self.end_dialogue()

    def dialogue_key(self, key):
        """Navigate the current, filtered response list with arrows and confirm."""
        if key in ("escape", "esc"):
            self.end_dialogue()
            return
        view = self.current_view()
        responses = view.get("responses", ()) if view else ()
        if not responses:
            return
        index = min(max(0, getattr(self, "dialogue_selected", 0)), len(responses) - 1)
        if key in ("up", "down"):
            index = (index + (1 if key == "down" else -1)) % len(responses)
        self.dialogue_selected = index
        if key in ("return", "enter"):
            self.choose(index)

    def end_dialogue(self) -> None:
        self.dialogue = None
        self.dialogue_npc = None

    # -- containers ---------------------------------------------------------
    def _container_things(self):
        """Stock containers, including the inventories on placed mills."""
        return _chain(self._things_of_type("container"), self.windmills.bodies())

    def nearest_container(self, player_pos, radius: float = TALK_RADIUS):
        """The nearest usable container within its own use radius.

        Asked nearly every tick (the use prompt), over every container in the
        map: the stock containers are tested as one array -- positions
        gathered in one pass, their authored use radii read once per
        container set -- and the few mill bodies after them, as before."""
        best, best_d = None, None
        px, pz = player_pos[0], player_pos[2]
        stock = self._things_of_type("container")
        n = len(stock)
        if n:
            cached = getattr(self, "_container_radii", None)
            # Held, not keyed by id(): a rebuilt bucket can reuse a freed id.
            if cached is None or cached[0] is not stock or cached[2] != n:
                cached = self._container_radii = (stock, np.array(
                    [float(c.properties.get("use_radius", math.nan)) for c in stock],
                    dtype=np.float64), n)
            try:
                xyz = np.fromiter(_chain.from_iterable([c.pos for c in stock]),
                                  dtype=np.float64, count=3 * n).reshape(n, 3)
            except ValueError:         # a position that is not exactly (x, y, z)
                xyz = np.array([(c.pos[0], c.pos[1], c.pos[2]) for c in stock],
                               dtype=np.float64).reshape(n, 3)
            r = cached[1]
            r = np.where(np.isnan(r), float(radius), r)
            d = (px - xyz[:, 0]) ** 2 + (pz - xyz[:, 2]) ** 2
            ok = np.flatnonzero((r >= 0.0) & (d <= r * r))
            if len(ok):
                i = int(ok[np.argmin(d[ok])])        # first of equals, as the loop
                best, best_d = stock[i], float(d[i])
        for c in self.windmills.bodies():
            r = float(c.properties.get("use_radius", radius))
            pos = c.pos
            dx = px - pos[0]
            dz = pz - pos[2]
            d = dx * dx + dz * dz          # squared: compared, never shown
            if r >= 0.0 and d <= r * r and (best_d is None or d < best_d):
                best, best_d = c, d
        return best

    # -- corpses ------------------------------------------------------------
    def nearest_corpse(self, player_pos, radius: float = TALK_RADIUS):
        """The nearest dead NPC or creature within *radius* with anything on
        it to take (or a loot table not yet rolled), else None."""
        best, best_d = None, radius * radius
        pool = self._actors_near(player_pos, radius)
        if pool is None:
            buckets = self._type_buckets()
            pool = _chain(buckets.get("npc", ()), buckets.get("creature", ()),
                          buckets.get("monster", ()))
        for t in pool:
            p = t.properties
            if p.get("multiplayer_player"):
                continue
            if not p.get("dead") or p.get("hidden"):
                continue
            dx = t.pos[0] - player_pos[0]
            dz = t.pos[2] - player_pos[2]
            d = dx * dx + dz * dz
            if d >= best_d or not self._corpse_has_loot(p):
                continue
            best, best_d = t, d
        return best

    @staticmethod
    def _corpse_has_loot(props) -> bool:
        if not props.get("loot_rolled"):
            return True                    # its loot table is still to be rolled
        carried = props.get("inventory")
        if isinstance(carried, str):
            return bool(carried.strip())
        return any(not warrior_fist.innate(s.get("id", "")) and int(s.get("qty", 1) or 0) > 0
                   for s in (carried or ()) if isinstance(s, dict))

    def corpse_name(self, thing) -> str:
        p = thing.properties
        return str(p.get("display_name") or p.get("name") or "the body")

    def loot_corpse(self, thing) -> bool:
        """Open a body's belongings in the container screen (E on a corpse).

        A death the player caused was stocked from its loot table at the kill;
        any other is stocked now, the first time it is searched."""
        if thing is None:
            return False
        p = thing.properties
        carried = p.get("inventory")
        if not isinstance(carried, list):
            p["inventory"] = self._spawn_inventory(carried)
        self.game.stock_corpse(p)
        # Nothing innate (a warrior's fists) is left on a body to be taken.
        p["inventory"] = [s for s in p["inventory"]
                          if isinstance(s, dict) and not warrior_fist.innate(s.get("id", ""))]
        return self.open_container(thing)

    def take_all_from_container(self) -> int:
        """Take every stack from the open container. Returns how many."""
        n = 0
        while self.container_inventory() and self.take_from_container(0):
            n += 1
        return n

    def open_container(self, thing) -> bool:
        """Open *thing*'s graphical inventory (a screen separate from the player)."""
        if thing is None:
            return False
        p = thing.properties
        if p.get("lock_jammed"):
            self.notify("A sheared pick has jammed this lock. Only the Knock spell can open it.", 5.0)
            return False
        if p.get("locked") and not p.get("dead"):
            key = str(p.get("lock_key") or p.get("key_id") or "")
            if key and inv.has_item(self.game.character.inventory, key):
                p["locked"] = False
                p.pop("lockpick_state", None)
                self.notify("Unlocked with your key")
            else:
                return self.start_lockpicking(thing)
        inv_list = p.get("inventory")
        if not isinstance(inv_list, list):
            # Accept authored shorthand ("id:qty, ...") the spawner also accepts.
            inv_list = self._spawn_inventory(inv_list)
            p["inventory"] = inv_list
        self.container_thing = thing
        self.open_screen = "container"
        return True

    def start_lockpicking(self, thing) -> bool:
        from .rpg.lockpicking import LockpickAttempt
        if not inv.has_item(self.game.character.inventory, "lockpick"):
            self.notify("Locked. You need a lockpick or its key.", 3.0)
            return False
        self.close_lockpicking()
        self.container_thing = None
        self._blocking = False
        self._cancel_bow_draw()
        self._bow_input.clear()
        self.lockpick_thing = thing
        p = thing.properties
        seed = p.get("id") or f"{p.get('name', '')}:{list(thing.pos)}"
        # Older work maps authored difficulty as 1..100, newer maps as a tier.
        difficulty = p.get("lock_difficulty", "novice")
        if isinstance(difficulty, (int, float)):
            difficulty = ("novice" if difficulty <= 20 else
                          "apprentice" if difficulty <= 40 else
                          "adept" if difficulty <= 60 else
                          "expert" if difficulty <= 80 else "master")
        self.lockpick_attempt = LockpickAttempt(
            difficulty, self.game.character.skill(sk.SECURITY),
            seed, p.get("lockpick_state"))
        self._lockpick_health = self.game.character.health
        self._lockpick_witness_timer = 0.0
        self.open_screen = "lockpicking"
        return True

    def lockpick_action(self, action, value=0.0):
        attempt = self.lockpick_attempt
        if self.open_screen != "lockpicking" or attempt is None:
            return
        if action == "cancel":
            self.close_lockpicking()
            return
        if action == "move":
            attempt.move(value)
        elif action == "mouse":
            attempt.move(value, mouse=True)
        elif action == "assist":
            attempt.assisted = not attempt.assisted
        elif action in ("tension", "tension_on", "tension_off"):
            available = inv.has_item(self.game.character.inventory, "lockpick")
            enabled = (not attempt.tension if action == "tension" else action == "tension_on")
            attempt.set_tension(available and enabled)
            if enabled and not available:
                attempt.message = "No lockpicks left. Find another pick or the key."
        self._save_lockpick_progress()

    def _save_lockpick_progress(self):
        if self.lockpick_thing is not None and self.lockpick_attempt is not None:
            self.lockpick_thing.properties["lockpick_state"] = self.lockpick_attempt.snapshot()

    def tick_lockpicking(self, delta):
        from .rpg.lockpicking import shear_chance, keep_chance
        a, thing = self.lockpick_attempt, self.lockpick_thing
        if self.open_screen != "lockpicking" or a is None or thing is None:
            return
        p = thing.properties
        if p.get("lock_jammed") or thing not in fio.things(self.logic):
            self.close_lockpicking()
            return
        if (self.game.character.is_dead or self.game.character.health < self._lockpick_health
                or self._player_pos() is None
                or self._dist2d(self._player_pos(), thing.pos) > float(p.get("use_radius", TALK_RADIUS))):
            self.close_lockpicking()
            self.notify("Lockpicking interrupted", 3.0)
            return
        if not p.get("locked"):
            self.close_lockpicking(save_progress=False)
            return
        self._lockpick_witness_timer -= max(0.0, delta)
        if self._lockpick_witness_timer <= 0:
            self._lockpick_witness_timer = 0.35
            if self._check_lockpick_witnesses(thing):
                return
        if not inv.has_item(self.game.character.inventory, "lockpick"):
            a.set_tension(False)
        # The pick has just found the pin's sweet spot: a gamepad feels it.
        aligned = bool(a.aligned) and not a.complete
        if aligned and not getattr(self, "_lockpick_aligned", False):
            controls.rumble(*LOCKPICK_SWEET_RUMBLE)
        self._lockpick_aligned = aligned
        event = a.tick(delta)
        self._save_lockpick_progress()
        if event == "pick_broke":
            inv.remove_item(self.game.character.inventory, "lockpick", 1)
            if not inv.has_item(self.game.character.inventory, "lockpick"):
                self._forget_in_slots("lockpick")
            sheared = False
            if shear_chance(a.security) and self.game.dice is not None:
                # An inexperienced hand's d20 save, in the player's roll box:
                # fail it and the tip shears off in the lock (RULES.md §12).
                from .diceroll import roll_check
                keep = keep_chance(a.security)
                save = roll_check(self.game.dice, keep, "Roll to save the snapped pick",
                                  source="lockpick.shear",
                                  why=f"Security {int(a.security)} — {keep * 100:.0f}%")
                sheared = not save["success"]
            if sheared:
                p["lock_jammed"] = True
                p["locked"] = True
                self.close_lockpicking()
                said = ("The pick sheared off. Only the Knock spell can open this container now.", 7.0)
            else:
                said = ("Lockpick snapped. Your set pins are still latched.", 3.0)
            self._after_dice(self._reveal_delay(self.player_actor),
                             lambda: self.notify(*said))
        elif event == "unlocked":
            p["locked"] = False
            p.pop("lockpick_state", None)
            self.game.character.use_skill(sk.SECURITY, 1.0 + a.lock.pins * 0.5)
            self.close_lockpicking(save_progress=False)
            self.notify("Lock opened · Security practised", 3.0)
            self.open_container(thing)

    def _check_lockpick_witnesses(self, thing):
        """Ongoing, sight-only crime: a patrol can arrive after picking starts.

        An absent owner never learns magically. Witnesses use ordinary crime
        knowledge/reporting; sleeping people and people behind walls see none.
        """
        import game.sim.perception as perception
        p = thing.properties
        if not sim_own.is_theft(p, self.player_key, "player"):
            return False
        player = self.player_actor
        observers = []
        grid = getattr(getattr(self.logic, "session_runtime", None), "spatial_grid", None)
        for npc in self._sim_observers():
            if npc is player or npc.properties.get("type") != "npc":
                continue
            seen = perception.can_perceive(npc, player.pos, 0.0, self.clock.hour, player.properties)
            if seen is None or seen.mode != "sight":
                continue
            if grid is not None:
                import glm
                eye = glm.vec3(*npc.pos) + glm.vec3(0, 48, 0)
                target = glm.vec3(*player.pos) + glm.vec3(0, 36, 0)
                if not grid.has_line_of_sight(eye, target):
                    continue
            if not self.notices_sneaking_player(npc, seen.distance):
                continue                 # sneaking: they rolled and missed you
            observers.append(npc)
        if not observers:
            return False
        self.director.emit("lockpick", actor=player, target=sim_own.owner_of(p),
                           observers=observers, pos=list(player.pos), victim_knows=False,
                           target_name=sim_own.owner_name_of(p) or "someone",
                           container=p.get("id") or p.get("name", ""))
        self.director.resolve_reports(observers)
        self.close_lockpicking()
        name = observers[0].properties.get("display_name") or "Someone"
        self._after_dice(self._notice_wait(),
                         lambda: self.notify(f"{name} caught you picking the lock!", 5.0))
        return True

    def close_lockpicking(self, save_progress=True):
        if save_progress:
            self._save_lockpick_progress()
        self.lockpick_attempt = None
        self.lockpick_thing = None
        if self.open_screen == "lockpicking":
            self.open_screen = None

    def container_inventory(self) -> list:
        t = self.container_thing
        if t is None:
            return []
        if t.properties.get("lock_jammed") or t.properties.get("locked"):
            return []
        inv_list = t.properties.get("inventory")
        if not isinstance(inv_list, list):
            inv_list = []
            t.properties["inventory"] = inv_list
        return inv_list

    def container_name(self) -> str:
        t = self.container_thing
        if t is None:
            return "Container"
        if t.properties.get("dead"):
            return f"{self.corpse_name(t)} (dead)"
        return str(t.properties.get("display_name") or "Container")

    def _practise_theft(self) -> None:
        """Every theft, seen or not, trains Light Fingers
        (:data:`THEFT_PRACTICE`)."""
        self.game.character.use_skill("light_fingers", THEFT_PRACTICE)

    def container_take_is_theft(self) -> bool:
        if self.container_thing is None:
            return False
        actor = self.player_actor
        return sim_own.is_theft(self.container_thing.properties, actor_key(actor),
                               actor.properties.get("faction", ""))

    def take_from_container(self, index: int, qty=None) -> bool:
        """Move one stack from the open container into the player's inventory
        -- or *qty* of it (half a stack split off with a right click)."""
        items = self.container_inventory()
        if not (0 <= index < len(items)):
            return False
        have = int(items[index].get("qty", 1) or 1)
        n = have if qty is None else max(1, min(int(qty), have))
        if items[index].get("id") != rpg_items.GOLD and not self.pack_has_room(
                items[index].get("id"), n):
            self._pack_full_note()
            return False
        if n < have:
            items[index]["qty"] = have - n
            stack = dict(items[index], qty=n)
        else:
            stack = items.pop(index)
        name = stack.get("name", stack.get("id", ""))
        # A chest with an owner makes emptying it a theft, exactly like a world
        # item — the container needed no code of its own to become stealable.
        props = self.container_thing.properties if self.container_thing else {}
        event = self.director.take(
            props, self.player_actor,
            target_thing=self._sim_actor_by_key(sim_own.owner_of(props)),
            observers=self._sim_observers(), item_id=str(stack.get("id", "")),
            item_name=name, value=int(stack.get("value", 0) or 0) * max(1, int(stack.get("qty", 1) or 1)),
            pos=list(self.container_thing.pos) if self.container_thing else None)
        if event is not None and event.kind == "theft":
            self.notify(f"Stole {name}")
            self._practise_theft()
        else:
            if stack.get("id") != rpg_items.GOLD:
                self.notify(f"Took {name}")
        if stack.get("id") == rpg_items.GOLD:
            # Coin is counted, not carried as an item -- and the lucky find
            # more of it than lies there.
            self._credit_found_gold(int(stack.get("qty", 1) or 0), "Took")
        else:
            received = inv.add_item(self.game.character.inventory, stack)
            if event is not None and event.kind == "theft":
                # Adding to a stack the player already carries must retain the
                # stolen brand rather than laundering the goods by stacking.
                sim_own.mark_stolen(received, sim_own.owner_of(props),
                                    sim_own.owner_name_of(props))
        return True

    def store_in_container(self, index: int, qty=None, onto=None) -> bool:
        """Move one stack from the player's inventory into the open container
        -- or *qty* of it (half a stack split off with a right click). Given
        *onto*, a container row holding the same thing, it joins that stack;
        otherwise it is a stack of its own there."""
        if self.container_thing is None:
            return False
        if self.container_thing.properties.get("lock_jammed") or self.container_thing.properties.get("locked"):
            return False
        pinv = self.game.character.inventory
        if not (0 <= index < len(pinv)):
            return False
        iid = pinv[index].get("id", "")
        if warrior_fist.innate(iid):
            self.notify("Your fists stay with you", 2.0)
            return False
        have = int(pinv[index].get("qty", 1) or 1)
        n = have if qty is None else max(1, min(int(qty), have))
        c = self.game.character
        before = eq.armour_class(c)
        if n < have:
            # Part of the stack: fewer copies than hands holding it, the off
            # hand lets go first (as dropping some does).
            left = have - n
            for slot in (rpg_items.SLOT_SHIELD, rpg_items.SLOT_WEAPON):
                if list((c.equipment or {}).values()).count(iid) > left \
                        and c.equipment.get(slot) == iid:
                    if slot == rpg_items.SLOT_WEAPON:
                        self._cancel_bow_draw()
                    self.game.unequip(slot)
            pinv[index]["qty"] = left
            stack = dict(pinv[index], qty=n)
        else:
            # Whatever is worn or slotted comes off first, so nothing points
            # at a stack that is no longer carried.
            self._forget_in_slots(iid)
            stack = pinv.pop(index)
        self._announce_ac(before)
        items = self.container_inventory()
        other = items[onto] if (isinstance(onto, int) and not isinstance(onto, bool)
                                and 0 <= onto < len(items)) else None
        if other is not None and self._same_stack(other, stack):
            other["qty"] = int(other.get("qty", 1) or 1) + n
        else:
            items.append(stack)
        name = stack.get('name', stack.get('id', ''))
        self.notify(f"Stored {name}" + (f" ({n})" if n < have else ""))
        return True

    def close_container(self) -> None:
        self.container_thing = None
        if self.open_screen == "container":
            self.open_screen = None

    def current_view(self):
        return self.dialogue.view() if self.dialogue is not None else None

    # -- merchant trade -----------------------------------------------------
    @staticmethod
    def stock_entry(npc, item_id):
        """*npc*'s own stock row for *item_id* (a dict), or None.

        A row with a ``qty`` is limited: buying takes one, at none it is sold
        out, and the daily resolution fills it back to its ``restock`` count
        (game/rpg/daily.py). A row without one -- or a plain item id -- is an
        endless supply, as all stock used to be."""
        stock = getattr(npc, "properties", {}).get("stock") if npc is not None else None
        if not isinstance(stock, list):
            return None
        for entry in stock:
            if isinstance(entry, dict) and entry.get("id") == item_id:
                return entry
        return None

    @staticmethod
    def stock_left(entry):
        """How many of a stock row are left, or None for an endless one."""
        if not isinstance(entry, dict) or "qty" not in entry:
            return None
        try:
            return max(0, int(entry.get("qty") or 0))
        except (TypeError, ValueError):
            return 0

    def buy(self, item_id: str) -> bool:
        c = self.game.character
        d = rpg_items.get(item_id)
        if not d:
            return False
        supplied = (item_id == "flour" and self.merchant_npc is not None
                    and self.merchant_npc.properties.get("flour_target"))
        if supplied:
            self.flour_supply.sync_shelf(self.merchant_npc)
        entry = self.stock_entry(self.merchant_npc, item_id)
        left = self.stock_left(entry)
        if left == 0:
            self.notify(f"{d.name}: sold out" if supplied else f"{d.name}: sold out until tomorrow")
            return False
        price = self._price(d.value, buying=True, npc=self.merchant_npc, item_id=item_id)
        if c.gold < price:
            self.notify("Not enough gold")
            return False
        if not self.pack_has_room(item_id, 1):
            self._pack_full_note()
            return False
        if left is not None:
            # The full shelf, remembered the first time one is sold.
            entry.setdefault("restock", left)
            entry["qty"] = left - 1
        c.gold -= price
        if supplied:
            from .windmills import take_stock
            take_stock(self.merchant_npc, "flour", 1)
            self.merchant_npc.properties["merchant_gold"] += price
            self.flour_supply.sync_shelf(self.merchant_npc)
        self.game.pick_up(item_id, 1)
        c.use_skill("mercantile", 0.5)
        self._remember_trade()
        self.play_ui_sound(TRANSACTION_SOUND)
        return True

    def sell(self, item_id: str) -> bool:
        c = self.game.character
        d = rpg_items.get(item_id)
        if not d or not inv.has_item(c.inventory, item_id):
            return False
        if warrior_fist.innate(item_id):
            self.notify("Your fists are not for sale")
            return False
        if not self.merchant_will_buy(item_id):
            self.notify(library.NOT_INTERESTED)
            return False
        price = self._price(d.value, buying=False, npc=self.merchant_npc, item_id=item_id)
        supplied = (item_id == "flour" and self.merchant_npc is not None
                    and self.merchant_npc.properties.get("flour_target"))
        if supplied and int(self.merchant_npc.properties.get("merchant_gold", 0)) < price:
            self.notify("The shopkeeper cannot afford that flour.")
            return False
        inv.remove_item(c.inventory, item_id, 1)
        if supplied:
            inv.add_item(inv.get_inventory(self.merchant_npc), rpg_items.make(item_id))
            self.merchant_npc.properties["merchant_gold"] -= price
            self.flour_supply.sync_shelf(self.merchant_npc)
        c.gold += price
        c.use_skill("mercantile", 0.5)
        self._remember_trade()
        self.play_ui_sound(TRANSACTION_SOUND)
        return True

    def merchant_will_buy(self, item_id) -> bool:
        """Whether the merchant being traded with will take *item_id*: not
        everyone has a shelf for books (game/library.py)."""
        npc = self.merchant_npc
        return library.will_buy(getattr(npc, "properties", None) if npc is not None
                                else None, item_id)

    def play_ui_sound(self, name: str, volume: float = 1.0) -> bool:
        """Play an interface sound from ``assets/sounds`` (heard everywhere).

        Goes through the engine's sound queue like every other effect. A file
        that is not there is skipped silently rather than reported on every
        use. Returns whether it was queued.
        """
        game_state = getattr(self.logic, "game_state", None)
        queue = getattr(game_state, "queue_sound", None)
        if queue is None or not sound_available(name):
            return False
        queue({"file": name, "volume": float(volume), "global": True})
        return True

    # -- trainers and tutors (game/rpg/training.py) ---------------------------
    def open_teaching(self, npc, screen: str) -> bool:
        """Open *npc*'s ``"training"`` or ``"tutor"`` screen. A Warrior is
        told why not, if magic is all the teacher has."""
        p = npc.properties
        c = self.game.character
        magic_only = (screen == "tutor" or all(
            s in sk.SCHOOLS for s in (rpg_training.trainer_of(p) or {}).get("skills", ())))
        self.end_dialogue()
        if magic_only and not c.can_use_magic():
            name = p.get("display_name", "The teacher")
            self.notify(f'{name}: "{rpg_training.explain("warrior")}"', 4.5)
            return False
        self.trainer_npc = npc
        self.open_screen = screen
        return True

    def close_teaching(self) -> None:
        self.open_screen = None
        self.trainer_npc = None

    def _teacher_price(self, base) -> int:
        """A teacher's fee: the merchant's price, for the merchant's reasons."""
        return self._price(int(base), buying=True, npc=self.trainer_npc)

    def train_with_teacher(self, skill_id: str) -> Dict:
        """Buy one training session in *skill_id* from :attr:`trainer_npc`."""
        npc = self.trainer_npc
        if npc is None:
            return {"ok": False, "reason": "not_taught"}
        c = self.game.character
        r = rpg_training.train(c, npc.properties, skill_id, price_of=self._teacher_price)
        if not r["ok"]:
            self.notify(rpg_training.explain(r["reason"]), 3.5)
            return r
        self.play_ui_sound(TRANSACTION_SOUND)
        disp.remember(self.store, npc.properties, "traded")
        # The rise itself is toasted as every rise is (_announce_skill_raises).
        self.notify(f"Paid {r['price']} gold for a lesson in {sk.label(r['skill'])}.", 3.0)
        self._announce_promotion(r)
        return r

    def learn_from_teacher(self, spell_id: str) -> Dict:
        """Buy *spell_id* from :attr:`trainer_npc`."""
        npc = self.trainer_npc
        if npc is None:
            return {"ok": False, "reason": "not_taught"}
        c = self.game.character
        r = rpg_training.learn(c, npc.properties, spell_id, price_of=self._teacher_price)
        if not r["ok"]:
            self.notify(rpg_training.explain(r["reason"]), 3.5)
            return r
        self.play_ui_sound(TRANSACTION_SOUND)
        disp.remember(self.store, npc.properties, "traded")
        self.notify(f"Learned {r['spell'].name}  (-{r['price']} gold)", 3.5)
        self._announce_promotion(r)
        return r

    def _announce_promotion(self, result) -> None:
        if result.get("promoted"):
            title = guilds.rank_title(self.game.character, rpg_training.ARCANE_CIRCLE)
            self.notify(f"The Arcane Circle names you {title}.", 4.5)

    def _remember_trade(self) -> None:
        """Honest business slowly warms a merchant to the player (memory), and
        is seen by whoever is in the shop — which is how an alibi works."""
        npc = self.merchant_npc
        if npc is not None:
            disp.remember(self.store, getattr(npc, "properties", {}) or {}, "traded")
            self.director.emit("trade", actor=self.player_actor, target=npc,
                               observers=self._sim_observers())

    def _price(self, base_value: int, buying: bool, npc=None, *, item_id=None) -> int:
        if buying and item_id == "flour" and npc is not None and npc.properties.get("flour_target"):
            from .flour_supply import shelf_price
            base_value = shelf_price(npc)
        c = self.game.character
        # Haggling is Mercantile alone. Charisma counts once, in *face* below
        # (it used to count here as well).
        factor = 1.0 - c.skill("mercantile") / 300.0
        # A trader who likes the player shaves coin off the asking price and
        # pays a little more for goods; a wary one does the opposite.
        like = disp.price_factor(c, npc.properties, self.store) if npc is not None else 1.0
        # What the merchant thinks of your face: Charisma's one say in prices.
        face = rpg_cha.price_multiplier(rpg_cha.charisma_of(c), buying)
        if buying:
            return max(1, int(base_value * (2.0 - factor) * like * face))
        return max(1, int(base_value * factor * 0.8 / like * face))

    # -- the death screen -----------------------------------------------------
    _death_message = None

    def death_message(self):
        """How the player died, in one line ("Stabbed to death by Kestrel
        the Guard"), from the last hit that hurt them (game/death_causes.py);
        chosen once per death. None while the player lives."""
        c = self.game.character
        if not c.is_dead:
            self._death_message = None
            return None
        if self._death_message is None:
            import game.death_causes as death_causes
            source, cause, kind = (getattr(c, "_last_harm", None) or (None, None, None))
            thing, trap = None, ""
            if isinstance(source, dict):
                # A hurt trigger's brush: the map author's own words, else
                # its name for the game's trap phrases.
                own = str(source.get("death_message") or "").strip()
                if own:
                    self._death_message = own
                    return own
                trap = str(source.get("name") or "")
            elif isinstance(source, int):
                # A projectile's owner, by id(): looked up once, at death.
                thing = next((t for t in fio.things(self.logic) if id(t) == source), None)
            elif source is not None:
                thing = source
            self._death_message = death_causes.describe(
                thing, cause, kind, rng=self.rng, trap_name=trap)
        return self._death_message

    # -- persistence --------------------------------------------------------
    _last_persist = 0.0

    def persist(self, force: bool = False) -> None:
        # Mirror clock + full character into the KV store so a mid-play save
        # captures them. The character is a JSON blob, so throttle it to ~1 Hz
        # rather than dumping every frame.
        import time as _t
        c = self.clock
        self.store.set("_clock_hour", c.hour)
        self.store.set("_clock_day", c.day)
        now = _t.monotonic()
        if force or (now - self._last_persist) >= 1.0:
            self._last_persist = now
            self.game.save_to_store()
            if force:
                self.memory.save()
            if force and getattr(self, "living", None) is not None:
                self.living.persist()
            # The world's event history rides along in the same store, so a
            # save carries what happened and what it caused — everything else
            # the simulation knows (who believes what, who was wronged, which
            # crimes were charged) already lives in the store as it is written.
            # The director persists its subsystems (pacing, factions) with it.
            self.director.persist()
            self.law.persist()
            self.fire_aftermath.persist()
            self.store.set("weather", json.dumps(self.weather.snapshot()))

    def restore(self) -> None:
        # The event history first, so anything that reads it during the rest of
        # the restore sees the world's past rather than an empty log; the
        # director restores its subsystems (pacing, factions) right after it.
        self.director.restore()
        self.director.invalidate()
        self.law.restore()
        self.encounters.restore()
        self._clear_arrest()
        if getattr(self, "living", None) is not None:
            self.living.restore()
        hour = self.store.get("_clock_hour", None)
        day = self.store.get("_clock_day", None)
        if hour not in (None, "false"):
            try:
                self.clock.hour = float(hour) % 24.0
            except Exception:
                pass
        if day not in (None, "false"):
            try:
                self.clock.day = int(float(day))
            except Exception:
                pass
        self._sim_last_hour = float(self.clock.hour)
        self._sim_hours = 0.0
        if self.game.load_from_store():
            self.needs_char_creation = False
            import game.key_hints as key_hints
            key_hints.loaded(self)          # a loaded character knows its keys
            self._law_sync()
            # A loaded chase resumes from its search record, without granting
            # any guard fresh knowledge of the player's current position.
            region = self._law_region()
            if self.law.record(region)["phase"] in ("pursuit", "search"):
                self._arrest_region = region
                self._start_arrest_pursuit()
            warrior_fist.ensure_fist(self)
            self._sync_engine_health(full=True)
            # Re-apply the saved head so the player billboard matches on load.
            self.head_registry.reload()  # a loaded save may replace the store
            self._ensure_player_head()
            self._assign_npc_heads()


def authored_dialogue(props):
    """*props*' dialogue tree, or None when it has no nodes: the editor saves
    "no dialogue" as ``{"nodes": {}}``, which is a truthy dict -- such an NPC
    showed a talk bubble and the Talk prompt, and pressing E did nothing (a
    merchant among them could never trade)."""
    tree = props.get("dialogue")
    return tree if isinstance(tree, dict) and tree.get("nodes") else None


def _watch_items():
    """Item classes are memoised per weapon id; a registry change forgets them."""
    forget = MiniwindSession.overhead_weapon_kind.cache_clear
    if forget not in rpg_items.ON_CHANGE:
        rpg_items.ON_CHANGE.append(forget)


_watch_items()
