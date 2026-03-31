"""
Cambridge Battlecode - Pure Titanium Strategy (v2)
===================================================
Economy:
  - Mine titanium only.  No axionite, no foundry, no conversion.
  - Each miner bot is assigned one of the four cardinal lanes from the core.
    It walks outward, finds the nearest unclaimed Ti ore, builds a harvester,
    then lays a tight conveyor chain (cardinal conveyors, bridges for diagonals)
    back to the core — replacing the roads it paved on the way out.
  - After connecting, the miner continues outward looking for the next ore
    deposit in its lane, repeating the cycle indefinitely.

Attack:
  - Assault bots navigate via a local BFS flow-field toward the enemy core
    (guessed via 180°/reflection symmetry, confirmed on sight).
  - They break out of the home base in a diverse set of exit directions
    (assigned by bot-id % 8) to avoid traffic jams.
  - Once the enemy core is sighted, assault bots claim slots in a tight
    Chebyshev-2 ring around the enemy core and build gunners facing inward.
  - Gunners sit at distance 2 from the core centre → distance² ≤ 8 to the
    core tiles, well inside their attack range (r²=13).
  - Each assault bot that builds a gunner also builds a single conveyor on a
    valid input side of that gunner, pointed from the nearest Ti harvester
    toward the gunner, so it fires every single round (2 Ti/shot, 1-rnd reload).
  - Launchers catapult builder bots over wall clusters when stuck.

Key numbers (from docs):
  - Starting Ti: 1000   Builder: 50 Ti base (+20% scale)
  - Harvester: 80 Ti (+10%)   Conveyor: 3 Ti (+1%)   Road: 1 Ti (+0.5%)
  - Gunner: 10 Ti (+10%)  fires every 1 round, uses 2 Ti ammo / shot
  - Gunner vision/attack r²=13 (~3.6 tile radius)
  - Launcher: 20 Ti (+10%)  throw range r²=26
  - MAX_TEAM_UNITS=50 (incl. core) → 49 extra bots max
"""

from __future__ import annotations

from collections import deque

from cambc import (
    Controller,
    Direction,
    EntityType,
    Environment,
    GameConstants,
    GameError,
    Position,
)

# ---------------------------------------------------------------------------
# Direction helpers
# ---------------------------------------------------------------------------

ALL_8: list[Direction] = [d for d in Direction if d != Direction.CENTRE]
CARDINALS: list[Direction] = [
    Direction.NORTH, Direction.EAST, Direction.SOUTH, Direction.WEST,
]

WALKABLE = frozenset({
    EntityType.CONVEYOR,
    EntityType.ARMOURED_CONVEYOR,
    EntityType.ROAD,
    EntityType.BRIDGE,
})


def dirs_toward(src: Position, dst: Position) -> list[Direction]:
    """All 8 directions sorted best-first toward dst by dot product."""
    dx = dst.x - src.x
    dy = dst.y - src.y
    return sorted(ALL_8, key=lambda d: -(d.delta()[0] * dx + d.delta()[1] * dy))


def cardinal_toward(src: Position, dst: Position) -> Direction:
    dx = dst.x - src.x
    dy = dst.y - src.y
    if abs(dx) >= abs(dy):
        return Direction.EAST if dx >= 0 else Direction.WEST
    return Direction.SOUTH if dy >= 0 else Direction.NORTH


def in_bounds(pos: Position, w: int, h: int) -> bool:
    return 0 <= pos.x < w and 0 <= pos.y < h


def on_core(pos: Position, core: Position) -> bool:
    return abs(pos.x - core.x) <= 1 and abs(pos.y - core.y) <= 1


def adj_cardinals(pos: Position) -> list[Position]:
    return [pos.add(d) for d in CARDINALS]


def symmetry_guesses(core: Position, w: int, h: int) -> list[Position]:
    """180°, horizontal-flip, vertical-flip guesses for enemy core."""
    candidates = [
        Position(w - 1 - core.x, h - 1 - core.y),
        Position(w - 1 - core.x, core.y),
        Position(core.x, h - 1 - core.y),
    ]
    return [p for p in candidates if p != core]


# ---------------------------------------------------------------------------
# Resource helpers
# ---------------------------------------------------------------------------

def ti(ct: Controller) -> int:
    return ct.get_global_resources()[0]


def can_afford(ct: Controller, cost: int, reserve: int = 0) -> bool:
    return ti(ct) >= cost + reserve


# ---------------------------------------------------------------------------
# Tuning knobs
# ---------------------------------------------------------------------------

OPENING_MINERS   = 4     # miners to spawn before any assault
TARGET_ASSAULT   = 16   # assault bots to keep alive
ECO_RESERVE      = 120  # Ti always kept in bank during economy
ASSAULT_RESERVE  = 60   # Ti kept in bank during assault
ASSAULT_SURPLUS  = 100  # Ti above reserves required to spawn assault bot
OFFENSE_MIN_RND  = 70   # earliest round to consider offense
ASSAULT_COOLDOWN = 5    # rounds between assault spawns
STALL_LAUNCHER   = 7    # stall rounds before building an emergency launcher
GUNNER_RING_R    = 2    # Chebyshev radius for gunner ring


# ---------------------------------------------------------------------------
# Player
# ---------------------------------------------------------------------------

class Player:
    """Single shared class; each unit runs its own isolated instance."""

    def __init__(self) -> None:
        # ── Map info (filled on first run) ─────────────────────────────
        self.w: int | None = None
        self.h: int | None = None
        self.my_team = None
        self.core_pos: Position | None = None
        self.enemy_guesses: list[Position] = []

        # ── Role ───────────────────────────────────────────────────────
        self.role: str = "unset"

        # ── Core state ─────────────────────────────────────────────────
        self.core_miners_spawned: int = 0
        self.core_assault_spawned: int = 0
        self.core_last_assault_rnd: int = -999

        # ── Miner state ─────────────────────────────────────────────────
        self.min_init: bool = False
        self.min_lane: Direction = Direction.NORTH
        self.min_slot: Position | None = None        # 1 step out from core
        self.min_state: str = "to_slot"             # to_slot|search|to_ore|build|connect
        self.min_ore: Position | None = None
        self.min_stand: Position | None = None
        self.min_trail: list[Position] = []          # breadcrumb from slot outward
        self.min_cidx: int = 0                      # conveyor chain index

        # ── Assault state ───────────────────────────────────────────────
        self.ass_init: bool = False
        self.enemy_core: Position | None = None
        self.ass_guess_idx: int = 0
        self.ass_stall: int = 0
        self.ass_exit: Direction | None = None       # break-out direction
        self.my_gunner: Position | None = None       # claimed gunner slot
        self.ammo_done: bool = False
        # BFS cache
        self._flow_tgt: Position | None = None
        self._flow: dict[tuple[int, int], int] | None = None

    # =======================================================================
    # Top-level dispatch
    # =======================================================================

    def run(self, ct: Controller) -> None:
        try:
            self._run(ct)
        except GameError:
            pass
        except Exception:
            pass

    def _run(self, ct: Controller) -> None:
        if self.w is None:
            self.w = ct.get_map_width()
            self.h = ct.get_map_height()
            self.my_team = ct.get_team()

        if self.core_pos is None:
            self._locate_own_core(ct)

        et = ct.get_entity_type()

        if et == EntityType.CORE:
            self.role = "core"
            self._run_core(ct)

        elif et == EntityType.BUILDER_BOT:
            self._resolve_role(ct)
            if self.role == "miner":
                self._run_miner(ct)
            else:
                self._run_assault(ct)

        elif et == EntityType.GUNNER:
            self._run_gunner(ct)

        elif et == EntityType.LAUNCHER:
            self._run_launcher(ct)

    # -----------------------------------------------------------------------
    # Shared helpers
    # -----------------------------------------------------------------------

    def _locate_own_core(self, ct: Controller) -> None:
        for eid in ct.get_nearby_buildings():
            try:
                if ct.get_entity_type(eid) == EntityType.CORE and \
                        ct.get_team(eid) == self.my_team:
                    self.core_pos = ct.get_position(eid)
                    self.enemy_guesses = symmetry_guesses(
                        self.core_pos, self.w, self.h)
                    return
            except GameError:
                pass
        try:
            if ct.get_entity_type() == EntityType.CORE:
                self.core_pos = ct.get_position()
                self.enemy_guesses = symmetry_guesses(
                    self.core_pos, self.w, self.h)
        except GameError:
            pass

    def _scan_enemy_core(self, ct: Controller) -> None:
        for eid in ct.get_nearby_buildings():
            try:
                if ct.get_entity_type(eid) == EntityType.CORE and \
                        ct.get_team(eid) != self.my_team:
                    self.enemy_core = ct.get_position(eid)
                    return
            except GameError:
                pass

    def _tile_type(self, ct: Controller, pos: Position) -> EntityType | None:
        bid = ct.get_tile_building_id(pos)
        if bid is None:
            return None
        try:
            return ct.get_entity_type(bid)
        except GameError:
            return None

    def _tile_team(self, ct: Controller, pos: Position):
        bid = ct.get_tile_building_id(pos)
        if bid is None:
            return None
        try:
            return ct.get_team(bid)
        except GameError:
            return None

    # ── Movement primitives ─────────────────────────────────────────────────

    def _try_move(self, ct: Controller, d: Direction) -> bool:
        if ct.get_move_cooldown() != 0:
            return False
        if ct.can_move(d):
            ct.move(d)
            return True
        return False

    def _step_or_pave(self, ct: Controller, d: Direction, reserve: int) -> bool:
        """Move in d; if blocked by empty tile, pave a road then move."""
        if ct.get_move_cooldown() != 0:
            return False
        if ct.can_move(d):
            ct.move(d)
            return True
        dest = ct.get_position().add(d)
        if not in_bounds(dest, self.w, self.h):
            return False
        env = ct.get_tile_env(dest)
        if env in (Environment.WALL, Environment.ORE_TITANIUM, Environment.ORE_AXIONITE):
            return False
        if ct.get_tile_building_id(dest) is not None:
            return False
        if not can_afford(ct, ct.get_road_cost()[0], reserve):
            return False
        if ct.can_build_road(dest):
            ct.build_road(dest)
            if ct.can_move(d):
                ct.move(d)
                return True
        return False

    def _nav(self, ct: Controller, target: Position, reserve: int) -> bool:
        """Greedy 8-dir navigation, paving roads as needed."""
        if ct.get_move_cooldown() != 0:
            return False
        pos = ct.get_position()
        if pos == target:
            return False
        for d in dirs_toward(pos, target):
            if self._step_or_pave(ct, d, reserve):
                return True
        return False

    # =======================================================================
    # CORE
    # =======================================================================

    def _run_core(self, ct: Controller) -> None:
        assert self.core_pos is not None
        rnd = ct.get_current_round()
        titanium = ti(ct)

        # Count live Ti harvesters in vision
        ti_harv = sum(
            1 for eid in ct.get_nearby_buildings()
            if self._safe_type(ct, eid) == EntityType.HARVESTER
            and self._safe_team(ct, eid) == self.my_team
            and ct.get_tile_env(ct.get_position(eid)) == Environment.ORE_TITANIUM
        )

        # ── Phase 1: opening miners ────────────────────────────────────
        if self.core_miners_spawned < OPENING_MINERS:
            self._spawn_miner(ct)
            return

        # ── Re-spawn dead miners (keep at least 1 per harvester-less lane) ─
        if ti_harv < min(self.core_miners_spawned, OPENING_MINERS) \
                and can_afford(ct, ct.get_builder_bot_cost()[0], ECO_RESERVE):
            self._spawn_miner(ct)
            return

        # ── Phase 2: assault bots ─────────────────────────────────────
        n = ct.get_unit_count()
        surplus = titanium - ECO_RESERVE - ct.get_builder_bot_cost()[0]
        eco_ok = ti_harv >= 2 or rnd >= OFFENSE_MIN_RND
        if (eco_ok
                and surplus >= ASSAULT_SURPLUS
                and n < GameConstants.MAX_TEAM_UNITS
                and self.core_assault_spawned < TARGET_ASSAULT
                and rnd - self.core_last_assault_rnd >= ASSAULT_COOLDOWN):
            if self._spawn_assault(ct):
                self.core_last_assault_rnd = rnd

    def _safe_type(self, ct: Controller, eid: int) -> EntityType | None:
        try:
            return ct.get_entity_type(eid)
        except GameError:
            return None

    def _safe_team(self, ct: Controller, eid: int):
        try:
            return ct.get_team(eid)
        except GameError:
            return None

    def _spawn_miner(self, ct: Controller) -> bool:
        assert self.core_pos is not None
        if not can_afford(ct, ct.get_builder_bot_cost()[0], ECO_RESERVE):
            return False
        # Prefer lane direction for this miner index
        lane = CARDINALS[self.core_miners_spawned % 4]
        preferred = [self.core_pos.add(lane)] + [self.core_pos.add(d) for d in ALL_8]
        for pos in preferred:
            if not in_bounds(pos, self.w, self.h):
                continue
            if ct.can_spawn(pos):
                if ct.can_place_marker(pos):
                    ct.place_marker(pos, 1)   # 1 = miner
                ct.spawn_builder(pos)
                self.core_miners_spawned += 1
                return True
        return False

    def _spawn_assault(self, ct: Controller) -> bool:
        assert self.core_pos is not None
        if not can_afford(ct, ct.get_builder_bot_cost()[0], ASSAULT_RESERVE):
            return False
        for d in ALL_8:
            pos = self.core_pos.add(d)
            if not in_bounds(pos, self.w, self.h):
                continue
            if ct.can_spawn(pos):
                if ct.can_place_marker(pos):
                    ct.place_marker(pos, 2)   # 2 = assault
                ct.spawn_builder(pos)
                self.core_assault_spawned += 1
                return True
        return False

    # =======================================================================
    # BUILDER: role resolution
    # =======================================================================

    def _resolve_role(self, ct: Controller) -> None:
        if self.role not in ("unset", "unknown"):
            return
        pos = ct.get_position()
        bid = ct.get_tile_building_id(pos)
        if bid is not None:
            try:
                if ct.get_entity_type(bid) == EntityType.MARKER:
                    val = ct.get_marker_value(bid)
                    self.role = "miner" if val == 1 else "assault"
                    return
            except GameError:
                pass
        # Fallback: first bots are miners
        self.role = "miner" if self.core_miners_spawned < OPENING_MINERS else "assault"

    # =======================================================================
    # MINER
    # =======================================================================
    #
    # States:
    #   to_slot  – walk from spawn to the lane slot (1 tile out from core)
    #   search   – walk outward in lane, looking for unclaimed Ti ore
    #   to_ore   – move to miner_stand (tile adjacent to ore)
    #   build    – build harvester
    #   connect  – walk trail back, place conveyors pointing toward core
    #
    # The trail records every tile visited outward from the slot.
    # During "connect" we walk from trail[-1] back to trail[0], replacing
    # roads with correctly-directed conveyors / bridges at each step.
    # =======================================================================

    def _run_miner(self, ct: Controller) -> None:
        if not self.min_init:
            self._miner_init(ct)

        s = self.min_state
        if s == "to_slot":
            self._miner_to_slot(ct)
        elif s == "search":
            self._miner_search(ct)
        elif s == "to_ore":
            self._miner_to_ore(ct)
        elif s == "build":
            self._miner_build(ct)
        elif s == "connect":
            self._miner_connect(ct)

    def _miner_init(self, ct: Controller) -> None:
        assert self.core_pos is not None
        bot_id = ct.get_id()
        self.min_lane = CARDINALS[bot_id % 4]
        self.min_slot = self.core_pos.add(self.min_lane)
        self.min_init = True

    # ── to_slot ─────────────────────────────────────────────────────────────

    def _miner_to_slot(self, ct: Controller) -> None:
        pos = ct.get_position()
        if self.min_slot is None or pos == self.min_slot or on_core(pos, self.core_pos):
            self.min_trail = [pos]
            self.min_state = "search"
            return
        self._nav(ct, self.min_slot, ECO_RESERVE)

    # ── search ───────────────────────────────────────────────────────────────

    def _miner_search(self, ct: Controller) -> None:
        pos = ct.get_position()
        self._trail_append(pos)

        ore = self._nearest_unclaimed_ore(ct, Environment.ORE_TITANIUM)
        if ore is not None:
            self.min_ore = ore
            self.min_stand = self._find_stand(ct, ore)
            self.min_state = "to_ore"
            return

        # Walk outward in lane
        if not self._step_or_pave(ct, self.min_lane, ECO_RESERVE):
            # Lane blocked — try perpendicular
            for d in dirs_toward(pos, pos.add(self.min_lane)):
                if self._step_or_pave(ct, d, ECO_RESERVE):
                    break

    # ── to_ore ───────────────────────────────────────────────────────────────

    def _miner_to_ore(self, ct: Controller) -> None:
        pos = ct.get_position()
        self._trail_append(pos)

        if self.min_ore is None:
            self.min_state = "search"
            return

        # Check ore still unclaimed
        if ct.is_in_vision(self.min_ore):
            bid = ct.get_tile_building_id(self.min_ore)
            if bid is not None:
                try:
                    if ct.get_entity_type(bid) == EntityType.HARVESTER:
                        self.min_ore = None
                        self.min_stand = None
                        self.min_state = "search"
                        return
                except GameError:
                    pass

        if self.min_stand is None:
            self.min_stand = self._find_stand(ct, self.min_ore)

        target = self.min_stand or self.min_ore

        if pos.distance_squared(self.min_ore) <= GameConstants.ACTION_RADIUS_SQ:
            # Ensure we're on a cardinal-adjacent tile to the ore for clean
            # conveyor routing (diagonal stand means a bridge is needed there)
            dx = abs(pos.x - self.min_ore.x)
            dy = abs(pos.y - self.min_ore.y)
            if dx + dy == 1:   # strictly cardinal adjacent
                self.min_state = "build"
                return
            # Try to step to a cardinal neighbour
            for d in CARDINALS:
                adj = self.min_ore.add(d)
                if in_bounds(adj, self.w, self.h) and ct.is_tile_passable(adj):
                    if self._step_or_pave(ct, pos.direction_to(adj), ECO_RESERVE):
                        return
            # Give up and build from here anyway
            self.min_state = "build"
            return

        self._nav(ct, target, ECO_RESERVE)

    # ── build ─────────────────────────────────────────────────────────────────

    def _miner_build(self, ct: Controller) -> None:
        pos = ct.get_position()
        self._trail_append(pos)

        if self.min_ore is None:
            self.min_state = "search"
            return

        if pos.distance_squared(self.min_ore) > GameConstants.ACTION_RADIUS_SQ:
            self.min_state = "to_ore"
            return

        # Already harvested?
        bid = ct.get_tile_building_id(self.min_ore)
        if bid is not None:
            try:
                if ct.get_entity_type(bid) == EntityType.HARVESTER:
                    self.min_cidx = len(self.min_trail) - 1
                    self.min_state = "connect"
                    return
            except GameError:
                pass

        if ct.get_action_cooldown() != 0:
            return
        if not can_afford(ct, ct.get_harvester_cost()[0], ECO_RESERVE):
            return
        if ct.can_build_harvester(self.min_ore):
            ct.build_harvester(self.min_ore)
            self.min_cidx = len(self.min_trail) - 1
            self.min_state = "connect"

    # ── connect ───────────────────────────────────────────────────────────────
    #
    # Walk back along min_trail, converting each road to a conveyor/bridge
    # pointing toward the core (i.e., toward trail[idx-1]).
    # After reaching trail[0], reset and go search again.
    #
    # We can build AND move in the same round (independent cooldowns).

    def _miner_connect(self, ct: Controller) -> None:
        trail = self.min_trail
        idx = self.min_cidx

        if idx <= 0 or not trail:
            # Done — reset and look for more ore
            pos = ct.get_position()
            self.min_ore = None
            self.min_stand = None
            self.min_trail = [pos]
            self.min_state = "search"
            return

        waypoint = trail[idx]
        prev = trail[idx - 1]   # one step closer to core
        pos = ct.get_position()

        # Navigate to waypoint if not there
        if pos != waypoint:
            self._nav(ct, waypoint, ECO_RESERVE)
            return

        # We're at waypoint — place conveyor/bridge pointing toward prev
        if ct.get_action_cooldown() == 0:
            self._lay_link(ct, pos, prev)

        # Move toward prev regardless of action outcome
        moved = self._nav(ct, prev, ECO_RESERVE)
        if moved:
            self.min_cidx -= 1

    def _lay_link(self, ct: Controller, pos: Position, dest: Position) -> bool:
        """
        Place a conveyor at pos pointing toward dest, or a bridge if diagonal/far.
        Destroys an existing road/marker first if needed.
        Returns True if link is already correct or was placed.
        """
        is_diag = (pos.x != dest.x and pos.y != dest.y)
        dsq = pos.distance_squared(dest)
        want_bridge = is_diag or dsq > 1

        bid = ct.get_tile_building_id(pos)
        if bid is not None:
            try:
                etype = ct.get_entity_type(bid)
                if want_bridge and etype == EntityType.BRIDGE:
                    if ct.get_bridge_target(bid) == dest:
                        return True   # already correct
                elif not want_bridge and etype == EntityType.CONVEYOR:
                    try:
                        if ct.get_direction(bid) == pos.direction_to(dest):
                            return True  # already correct
                    except GameError:
                        pass
                # Destroy wrong building
                if etype in WALKABLE or etype == EntityType.MARKER:
                    if ct.can_destroy(pos):
                        ct.destroy(pos)
                return False
            except GameError:
                return False

        if want_bridge:
            if dsq > GameConstants.BRIDGE_TARGET_RADIUS_SQ:
                # Fall back to cardinal conveyor
                d = cardinal_toward(pos, dest)
                if can_afford(ct, ct.get_conveyor_cost()[0], 0):
                    if ct.can_build_conveyor(pos, d):
                        ct.build_conveyor(pos, d)
                        return True
                return False
            if can_afford(ct, ct.get_bridge_cost()[0], 0):
                if ct.can_build_bridge(pos, dest):
                    ct.build_bridge(pos, dest)
                    return True
        else:
            d = pos.direction_to(dest)
            if d == Direction.CENTRE:
                return False
            if can_afford(ct, ct.get_conveyor_cost()[0], 0):
                if ct.can_build_conveyor(pos, d):
                    ct.build_conveyor(pos, d)
                    return True
        return False

    # ── Ore / stand helpers ──────────────────────────────────────────────────

    def _nearest_unclaimed_ore(self, ct: Controller, env: Environment) -> Position | None:
        pos = ct.get_position()
        best: Position | None = None
        best_d = 10 ** 9
        for tile in ct.get_nearby_tiles():
            if ct.get_tile_env(tile) != env:
                continue
            bid = ct.get_tile_building_id(tile)
            if bid is not None:
                try:
                    if ct.get_entity_type(bid) == EntityType.HARVESTER:
                        continue
                except GameError:
                    pass
            d = pos.distance_squared(tile)
            if d < best_d:
                best_d, best = d, tile
        return best

    def _find_stand(self, ct: Controller, ore: Position | None) -> Position | None:
        """Nearest passable tile cardinal-adjacent to ore."""
        if ore is None:
            return None
        pos = ct.get_position()
        cands = []
        for d in CARDINALS:
            adj = ore.add(d)
            if not in_bounds(adj, self.w, self.h):
                continue
            if ct.get_tile_env(adj) in (Environment.WALL, Environment.ORE_TITANIUM,
                                         Environment.ORE_AXIONITE):
                continue
            cands.append(adj)
        if not cands:
            # Fall back to diagonals
            for d in ALL_8:
                adj = ore.add(d)
                if in_bounds(adj, self.w, self.h) and \
                        ct.get_tile_env(adj) not in (Environment.WALL,):
                    cands.append(adj)
        cands.sort(key=lambda p: p.distance_squared(pos))
        return cands[0] if cands else None

    def _trail_append(self, pos: Position) -> None:
        if not self.min_trail or self.min_trail[-1] != pos:
            self.min_trail.append(pos)
            if len(self.min_trail) > 200:
                self.min_trail = self.min_trail[-200:]

    # =======================================================================
    # ASSAULT
    # =======================================================================
    #
    # Each assault bot:
    #   1. Breaks out of home base in its assigned exit direction.
    #   2. Navigates via BFS flow-field toward the enemy core / siege ring.
    #   3. Claims an open slot in the Chebyshev-2 ring around enemy core.
    #   4. Builds a gunner there facing inward.
    #   5. Connects a single Ti conveyor from the nearest Ti harvester to the
    #      gunner's valid input side (not the facing side).
    #   6. Attacks any enemy building it's standing on (builder-bot attack).
    # =======================================================================

    def _run_assault(self, ct: Controller) -> None:
        if not self.ass_init:
            self._assault_init(ct)

        pos = ct.get_position()
        self._scan_enemy_core(ct)

        # Builder-bot attack: damage enemy building we're standing on
        if ct.get_action_cooldown() == 0:
            bid = ct.get_tile_building_id(pos)
            if bid is not None:
                try:
                    if ct.get_team(bid) != self.my_team and can_afford(ct, 2) and ct.can_fire(pos):
                        ct.fire(pos)
                        return
                except GameError:
                    pass

        target = self.enemy_core or self._guess()

        # ── Break out of home base ─────────────────────────────────────────
        if self.core_pos and pos.distance_squared(self.core_pos) <= 25:
            if self._assault_breakout(ct):
                return

        # ── Siege actions (only when enemy located) ────────────────────────
        if self.enemy_core is not None:
            if self._assault_siege(ct):
                return

        # ── Flow-field advance ─────────────────────────────────────────────
        moved = self._flow_step(ct, target)
        if moved:
            self.ass_stall = 0
            return

        self.ass_stall += 1
        if self.ass_stall >= STALL_LAUNCHER:
            if self._build_launcher_nearby(ct, target):
                self.ass_stall = 0
                return

        # Last resort: raw greedy move
        d = pos.direction_to(target)
        if self._step_or_pave(ct, d, ASSAULT_RESERVE):
            self.ass_stall = 0

    def _assault_init(self, ct: Controller) -> None:
        bot_id = ct.get_id()
        self.ass_exit = ALL_8[bot_id % len(ALL_8)]
        self.ass_init = True

    def _guess(self) -> Position:
        if not self.enemy_guesses:
            return Position(self.w // 2, self.h // 2)
        return self.enemy_guesses[self.ass_guess_idx % len(self.enemy_guesses)]

    def _assault_breakout(self, ct: Controller) -> bool:
        """Move away from core in the assigned exit direction."""
        assert self.core_pos is not None and self.ass_exit is not None
        # Target 8 steps in exit direction (clamped to map)
        target = self.core_pos
        for _ in range(8):
            nxt = target.add(self.ass_exit)
            if not in_bounds(nxt, self.w, self.h):
                break
            target = nxt
        pos = ct.get_position()
        d = pos.direction_to(target)
        return self._step_or_pave(ct, d, ASSAULT_RESERVE)

    # ── Siege ring ────────────────────────────────────────────────────────────

    def _ring_tiles(self) -> list[Position]:
        """Chebyshev-distance GUNNER_RING_R tiles around enemy core."""
        assert self.enemy_core is not None
        r, cx, cy = GUNNER_RING_R, self.enemy_core.x, self.enemy_core.y
        tiles = []
        for dx in range(-r, r + 1):
            for dy in range(-r, r + 1):
                if max(abs(dx), abs(dy)) != r:
                    continue
                p = Position(cx + dx, cy + dy)
                if in_bounds(p, self.w, self.h):
                    tiles.append(p)
        return tiles

    def _assault_siege(self, ct: Controller) -> bool:
        """
        Claim a gunner slot, build the gunner, and feed it Ti.
        Returns True if an action was taken.
        """
        assert self.enemy_core is not None
        pos = ct.get_position()
        ring = self._ring_tiles()

        # ── Claim a slot if we don't have one ─────────────────────────────
        if self.my_gunner is None:
            for tile in sorted(ring, key=lambda p: pos.distance_squared(p)):
                if not ct.is_in_vision(tile):
                    self.my_gunner = tile
                    break
                bid = ct.get_tile_building_id(tile)
                if bid is None:
                    self.my_gunner = tile
                    break
                try:
                    etype = ct.get_entity_type(bid)
                    if etype in WALKABLE or etype == EntityType.MARKER:
                        self.my_gunner = tile
                        break
                    # Slot occupied by a gunner — skip
                except GameError:
                    self.my_gunner = tile
                    break
            if self.my_gunner is None:
                return False

        gpos = self.my_gunner

        # ── Navigate to action radius of slot ─────────────────────────────
        if pos.distance_squared(gpos) > GameConstants.ACTION_RADIUS_SQ:
            d = pos.direction_to(gpos)
            return self._step_or_pave(ct, d, ASSAULT_RESERVE)

        # ── Check current state of the slot ───────────────────────────────
        bid = ct.get_tile_building_id(gpos)
        gunner_up = False
        if bid is not None:
            try:
                etype = ct.get_entity_type(bid)
                if etype == EntityType.GUNNER and ct.get_team(bid) == self.my_team:
                    gunner_up = True
                elif etype in WALKABLE or etype == EntityType.MARKER:
                    if ct.can_destroy(gpos):
                        ct.destroy(gpos)
                    return True
                else:
                    # Occupied by something else — abandon slot
                    self.my_gunner = None
                    return False
            except GameError:
                self.my_gunner = None
                return False

        # ── Build gunner ──────────────────────────────────────────────────
        if not gunner_up:
            if ct.get_action_cooldown() != 0:
                return False
            face = gpos.direction_to(self.enemy_core)
            if face == Direction.CENTRE:
                face = Direction.NORTH
            cost = ct.get_gunner_cost()[0]
            if can_afford(ct, cost, ASSAULT_RESERVE):
                if ct.can_build_gunner(gpos, face):
                    ct.build_gunner(gpos, face)
                    return True
            return False

        # ── Build ammo feed ───────────────────────────────────────────────
        if not self.ammo_done:
            result = self._connect_gunner_ammo(ct, gpos)
            if result:
                return True
            self.ammo_done = True  # give up or done

        return False

    def _connect_gunner_ammo(self, ct: Controller, gpos: Position) -> bool:
        """
        Place exactly one conveyor on a valid input side of the gunner,
        pointing from harvester direction toward the gunner.

        Gunners accept Ti from any side except the side they face.
        We iterate the three non-facing cardinal sides and place a conveyor
        on whichever is empty (or has a replaceable building) and closest to
        a Ti harvester.

        Returns True if an action was taken this round.
        """
        pos = ct.get_position()

        # Get gunner's facing direction
        gunner_bid = ct.get_tile_building_id(gpos)
        gunner_face: Direction | None = None
        if gunner_bid is not None:
            try:
                gunner_face = ct.get_direction(gunner_bid)
            except GameError:
                pass

        # Find nearest Ti harvester in vision
        best_harv: Position | None = None
        best_dsq = 10 ** 9
        for eid in ct.get_nearby_buildings():
            try:
                if ct.get_entity_type(eid) != EntityType.HARVESTER:
                    continue
                if ct.get_team(eid) != self.my_team:
                    continue
                epos = ct.get_position(eid)
                if ct.get_tile_env(epos) != Environment.ORE_TITANIUM:
                    continue
                d = epos.distance_squared(gpos)
                if d < best_dsq:
                    best_dsq, best_harv = d, epos
            except GameError:
                pass

        if best_harv is None:
            return False

        # Find the best input side for the gunner
        face_tile = gpos.add(gunner_face) if gunner_face else None
        feed_pos: Position | None = None
        for adj in adj_cardinals(gpos):
            if not in_bounds(adj, self.w, self.h):
                continue
            if face_tile is not None and adj == face_tile:
                continue  # can't input from facing side
            # Check if tile is usable (empty or replaceable)
            bid = ct.get_tile_building_id(adj)
            if bid is None:
                feed_pos = adj
                break
            try:
                etype = ct.get_entity_type(bid)
                if etype in WALKABLE or etype == EntityType.MARKER:
                    feed_pos = adj
                    break
            except GameError:
                pass

        if feed_pos is None:
            return False

        # Move to feed_pos if needed
        if pos.distance_squared(feed_pos) > GameConstants.ACTION_RADIUS_SQ:
            return self._step_or_pave(ct, pos.direction_to(feed_pos), ASSAULT_RESERVE)

        if ct.get_action_cooldown() == 0:
            return self._lay_link(ct, feed_pos, gpos)

        return False

    # ── BFS flow field ────────────────────────────────────────────────────────

    def _build_flow(self, ct: Controller, target: Position) -> dict[tuple[int, int], int]:
        """
        BFS from seeds near target outward.  Unknown tiles (not in vision) are
        treated as passable (cost 1), so the bot explores toward the target even
        when it can't see ahead.
        """
        flow: dict[tuple[int, int], int] = {}
        queue: deque[Position] = deque()

        # Seed from ring around enemy core (passable tiles) + target itself
        def add_seed(p: Position, cost: int) -> None:
            k = (p.x, p.y)
            if k not in flow and in_bounds(p, self.w, self.h):
                flow[k] = cost
                queue.append(p)

        if self.enemy_core is not None:
            for d in ALL_8:
                adj = self.enemy_core.add(d)
                if ct.is_in_vision(adj) and ct.is_tile_passable(adj):
                    add_seed(adj, 0)
        add_seed(target, 0)

        while queue:
            p = queue.popleft()
            cost = flow[(p.x, p.y)]
            for d in ALL_8:
                nxt = p.add(d)
                k = (nxt.x, nxt.y)
                if k in flow:
                    continue
                if not in_bounds(nxt, self.w, self.h):
                    continue
                if ct.is_in_vision(nxt):
                    env = ct.get_tile_env(nxt)
                    if env == Environment.WALL:
                        continue
                    if not ct.is_tile_passable(nxt):
                        # Blocked by non-walkable building — can pave if empty
                        bid = ct.get_tile_building_id(nxt)
                        if bid is not None:
                            try:
                                etype = ct.get_entity_type(bid)
                                if etype not in WALKABLE and etype != EntityType.MARKER:
                                    continue
                            except GameError:
                                continue
                flow[k] = cost + 1
                queue.append(nxt)

        return flow

    def _flow_step(self, ct: Controller, target: Position) -> bool:
        """Move one step downhill in BFS flow toward target."""
        if ct.get_move_cooldown() != 0:
            return False

        if self._flow_tgt != target or self._flow is None:
            self._flow = self._build_flow(ct, target)
            self._flow_tgt = target

        pos = ct.get_position()
        cur_cost = self._flow.get((pos.x, pos.y))
        if cur_cost is None:
            # We're off the flow map — rebuild
            self._flow = None
            return False

        # Pick best downhill direction (lower cost = closer to enemy)
        options: list[tuple[int, int, Direction]] = []
        for d in dirs_toward(pos, target):
            nxt = pos.add(d)
            if not in_bounds(nxt, self.w, self.h):
                continue
            nc = self._flow.get((nxt.x, nxt.y))
            if nc is None or nc >= cur_cost:
                continue
            # Penalise currently occupied tiles (bots collide)
            occupied = (
                ct.is_in_vision(nxt)
                and ct.get_tile_builder_bot_id(nxt) is not None
            )
            options.append((nc, 1 if occupied else 0, d))

        for _, _, d in sorted(options):
            if self._step_or_pave(ct, d, ASSAULT_RESERVE):
                return True

        self._flow = None   # stale — rebuild next round
        return False

    def _build_launcher_nearby(self, ct: Controller, target: Position) -> bool:
        """Build a launcher on an adjacent empty tile to help cross walls."""
        pos = ct.get_position()
        for d in dirs_toward(pos, target):
            bpos = pos.add(d)
            if not in_bounds(bpos, self.w, self.h):
                continue
            if ct.get_tile_env(bpos) == Environment.WALL:
                continue
            if ct.get_tile_building_id(bpos) is not None:
                continue
            cost = ct.get_launcher_cost()[0]
            if can_afford(ct, cost, ASSAULT_RESERVE) and ct.can_build_launcher(bpos):
                ct.build_launcher(bpos)
                return True
        return False

    # =======================================================================
    # GUNNER
    # =======================================================================

    def _run_gunner(self, ct: Controller) -> None:
        if ct.get_action_cooldown() != 0:
            return
        try:
            target = ct.get_gunner_target()
        except GameError:
            return
        if target is None:
            return
        # Do not shoot allies
        for getter in (ct.get_tile_builder_bot_id, ct.get_tile_building_id):
            eid = getter(target)
            if eid is not None:
                try:
                    if ct.get_team(eid) == self.my_team:
                        return
                except GameError:
                    pass
        if ct.can_fire(target):
            ct.fire(target)

    # =======================================================================
    # LAUNCHER
    # =======================================================================

    def _run_launcher(self, ct: Controller) -> None:
        if ct.get_action_cooldown() != 0:
            return
        self._scan_enemy_core(ct)
        target = self.enemy_core or self._guess()
        launcher_pos = ct.get_position()

        # Find adjacent allied builder bots
        bots: list[Position] = []
        for eid in ct.get_nearby_units(dist_sq=2):
            try:
                if ct.get_entity_type(eid) == EntityType.BUILDER_BOT and \
                        ct.get_team(eid) == self.my_team:
                    bpos = ct.get_position(eid)
                    if launcher_pos.distance_squared(bpos) <= 2:
                        bots.append(bpos)
            except GameError:
                pass

        if not bots:
            return

        # Find the passable tile closest to target within throw range
        candidates = sorted(
            [
                p for p in ct.get_nearby_tiles(dist_sq=GameConstants.LAUNCHER_VISION_RADIUS_SQ)
                if ct.is_tile_passable(p)
                and ct.get_tile_builder_bot_id(p) is None
                and p.distance_squared(target) < launcher_pos.distance_squared(target)
            ],
            key=lambda p: p.distance_squared(target),
        )

        for bot_pos in bots:
            for dest in candidates:
                if ct.can_launch(bot_pos, dest):
                    ct.launch(bot_pos, dest)
                    return
