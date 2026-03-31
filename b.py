from __future__ import annotations

"""Economy-first Battlecode bot with diagonal bridge logistics and surplus assault spawns."""

from collections import deque

from cambc import (
    Controller,
    Direction,
    EntityType,
    Environment,
    GameConstants,
    Position,
)

# ---------------------------------------------------------------------------
# Directional helpers
# ---------------------------------------------------------------------------

DIRECTIONS = [d for d in Direction if d != Direction.CENTRE]
CARDINAL_DIRECTIONS = [
    Direction.NORTH,
    Direction.EAST,
    Direction.SOUTH,
    Direction.WEST,
]
WALKABLE_BUILDINGS = {
    EntityType.CONVEYOR,
    EntityType.ARMOURED_CONVEYOR,
    EntityType.ROAD,
    EntityType.BRIDGE,
}
ROUTABLE_ENDPOINTS = {
    EntityType.CONVEYOR,
    EntityType.BRIDGE,
    EntityType.FOUNDRY,
}

# Economic / production tuning.
TARGET_FOUNDRIES = 3
OPENING_BUILDERS = 6
TARGET_ASSAULT_BUILDERS = 10
EXTRA_SPAWN_SURPLUS = 160
EXTRA_SPAWN_COOLDOWN = 10
OFFENSE_MIN_ROUND = 120
DEFENSE_MIN_ROUND = 140
STALL_FOR_LAUNCHER = 5


def in_bounds(pos: Position, width: int, height: int) -> bool:
    return 0 <= pos.x < width and 0 <= pos.y < height


def step(pos: Position, direction: Direction, amount: int = 1) -> Position:
    out = pos
    for _ in range(amount):
        out = out.add(direction)
    return out


def on_core_tile(pos: Position, core_pos: Position) -> bool:
    return abs(pos.x - core_pos.x) <= 1 and abs(pos.y - core_pos.y) <= 1


def unique_dirs(primary: Direction) -> list[Direction]:
    if primary == Direction.CENTRE:
        primary = Direction.EAST
    ordered: list[Direction] = []

    def add(direction: Direction) -> None:
        if direction != Direction.CENTRE and direction not in ordered:
            ordered.append(direction)

    add(primary)
    left = primary
    right = primary
    for _ in range(3):
        left = left.rotate_left()
        right = right.rotate_right()
        add(left)
        add(right)
    add(primary.opposite())
    for direction in DIRECTIONS:
        add(direction)
    return ordered[:8]


def cardinal_left(direction: Direction) -> Direction:
    return {
        Direction.NORTH: Direction.WEST,
        Direction.EAST: Direction.NORTH,
        Direction.SOUTH: Direction.EAST,
        Direction.WEST: Direction.SOUTH,
    }.get(direction, Direction.NORTH)


def cardinal_right(direction: Direction) -> Direction:
    return {
        Direction.NORTH: Direction.EAST,
        Direction.EAST: Direction.SOUTH,
        Direction.SOUTH: Direction.WEST,
        Direction.WEST: Direction.NORTH,
    }.get(direction, Direction.EAST)


def cardinal_opposite(direction: Direction) -> Direction:
    return {
        Direction.NORTH: Direction.SOUTH,
        Direction.EAST: Direction.WEST,
        Direction.SOUTH: Direction.NORTH,
        Direction.WEST: Direction.EAST,
    }.get(direction, Direction.SOUTH)


def cardinal_directional_preferences(
    primary: Direction, secondary: Direction | None = None
) -> list[Direction]:
    ordered: list[Direction] = []
    diagonal_map = {
        Direction.NORTHEAST: (Direction.NORTH, Direction.EAST),
        Direction.SOUTHEAST: (Direction.SOUTH, Direction.EAST),
        Direction.SOUTHWEST: (Direction.SOUTH, Direction.WEST),
        Direction.NORTHWEST: (Direction.NORTH, Direction.WEST),
    }

    def add(direction: Direction) -> None:
        if direction in CARDINAL_DIRECTIONS and direction not in ordered:
            ordered.append(direction)

    for base in (primary, secondary):
        if base is None or base == Direction.CENTRE:
            continue
        if base in CARDINAL_DIRECTIONS:
            add(base)
            add(cardinal_left(base))
            add(cardinal_right(base))
            continue
        for direction in diagonal_map.get(base, ()):
            add(direction)
    for direction in CARDINAL_DIRECTIONS:
        add(direction)
    return ordered


def slot_for(core_pos: Position, direction: Direction) -> Position:
    return step(core_pos, direction, 2)


def slot_target_for(core_pos: Position, direction: Direction) -> Position:
    return step(core_pos, direction, 1)


def ring_positions(
    core_pos: Position, radius: int, width: int, height: int
) -> list[Position]:
    positions: list[Position] = []
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            if max(abs(dx), abs(dy)) != radius:
                continue
            pos = Position(core_pos.x + dx, core_pos.y + dy)
            if in_bounds(pos, width, height):
                positions.append(pos)
    return positions


def nearby_core_id(ct: Controller) -> int | None:
    for entity_id in ct.get_nearby_buildings():
        if ct.get_entity_type(entity_id) != EntityType.CORE:
            continue
        if ct.get_team(entity_id) == ct.get_team():
            return entity_id
    return None


def building_type_at(ct: Controller, pos: Position) -> EntityType | None:
    if not ct.is_in_vision(pos):
        return None
    building_id = ct.get_tile_building_id(pos)
    if building_id is None:
        return None
    return ct.get_entity_type(building_id)


def can_afford(
    ct: Controller,
    titanium_cost: int,
    axionite_cost: int = 0,
    reserve: int = 0,
) -> bool:
    titanium, axionite = ct.get_global_resources()
    return titanium - titanium_cost >= reserve and axionite >= axionite_cost


# ---------------------------------------------------------------------------
# Reserve helpers – how much titanium to keep in the bank before spending
# ---------------------------------------------------------------------------

def reserve_direct(ct: Controller) -> int:
    return ct.get_harvester_cost()[0] + ct.get_conveyor_cost()[0] * 8 + 40


def reserve_raw(ct: Controller) -> int:
    return (
        ct.get_foundry_cost()[0]
        + ct.get_harvester_cost()[0]
        + ct.get_conveyor_cost()[0] * 8
        + ct.get_bridge_cost()[0] * 2
        + 80
    )


def reserve_defense(ct: Controller) -> int:
    return ct.get_gunner_cost()[0] * 3 + 80


def titanium_low(ct: Controller) -> bool:
    titanium, _ = ct.get_global_resources()
    return titanium < reserve_direct(ct)


def titanium_healthy_for_raw(ct: Controller) -> bool:
    titanium, _ = ct.get_global_resources()
    return titanium >= reserve_direct(ct) + 60


def titanium_ready_for_extra_builders(ct: Controller) -> bool:
    titanium, _ = ct.get_global_resources()
    return titanium >= reserve_raw(ct) + ct.get_builder_bot_cost()[0]


def titanium_surplus_for_spawn(ct: Controller) -> bool:
    """True when we have a comfortable surplus beyond all reserves."""
    titanium, _ = ct.get_global_resources()
    return titanium >= reserve_direct(ct) + ct.get_builder_bot_cost()[0] + EXTRA_SPAWN_SURPLUS


def reserve_offense(ct: Controller) -> int:
    return (
        ct.get_builder_bot_cost()[0]
        + ct.get_gunner_cost()[0]
        + ct.get_harvester_cost()[0]
        + 80
    )


def reserve_assault_path(ct: Controller) -> int:
    return max(60, reserve_direct(ct) // 2)


def transport_is_diagonal(src: Position, dest: Position) -> bool:
    return src.x != dest.x and src.y != dest.y


def transport_can_bridge(src: Position, dest: Position) -> bool:
    return src.distance_squared(dest) <= 9


def symmetry_guesses(core_pos: Position, width: int, height: int) -> list[Position]:
    guesses = [
        Position(width - 1 - core_pos.x, height - 1 - core_pos.y),
        Position(width - 1 - core_pos.x, core_pos.y),
        Position(core_pos.x, height - 1 - core_pos.y),
    ]
    unique: list[Position] = []
    for guess in guesses:
        if guess != core_pos and guess not in unique:
            unique.append(guess)
    return unique or [core_pos]


def detected_enemy_guesses(
    ct: Controller, core_pos: Position, width: int, height: int
) -> list[Position]:
    del ct
    return symmetry_guesses(core_pos, width, height)


def adjacent_cardinals(pos: Position) -> list[Position]:
    return [pos.add(direction) for direction in CARDINAL_DIRECTIONS]


def core_tiles(core_pos: Position, width: int, height: int) -> list[Position]:
    tiles: list[Position] = []
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            pos = Position(core_pos.x + dx, core_pos.y + dy)
            if in_bounds(pos, width, height):
                tiles.append(pos)
    return tiles


def direction_rank(preferred: Direction, candidate: Direction) -> int:
    if preferred == Direction.CENTRE:
        return 0
    prefs = directional_preferences(preferred)
    try:
        return prefs.index(candidate)
    except ValueError:
        return len(prefs)


def directional_preferences(
    primary: Direction, secondary: Direction | None = None
) -> list[Direction]:
    ordered: list[Direction] = []

    def add(direction: Direction) -> None:
        if direction != Direction.CENTRE and direction not in ordered:
            ordered.append(direction)

    for base in (primary, secondary):
        if base is None or base == Direction.CENTRE:
            continue
        add(base)
        left = base
        right = base
        for _ in range(3):
            left = left.rotate_left()
            right = right.rotate_right()
            add(left)
            add(right)
    for direction in DIRECTIONS:
        add(direction)
    return ordered


# ---------------------------------------------------------------------------
# Main Player class
# ---------------------------------------------------------------------------

class Player:
    def __init__(self):
        # --- shared / common state ---
        self.core_pos: Position | None = None
        self.core_id: int | None = None
        self.width: int | None = None
        self.height: int | None = None
        self.strategy_dirs: list[Direction] | None = None
        self.lane_dirs: list[Direction] | None = None
        self.extra_dirs: list[Direction] | None = None
        self.enemy_guesses: list[Position] | None = None
        self.miner_spawn_tiles: list[Position] | None = None
        self.refiner_spawn_tiles: list[Position] | None = None
        self.assault_spawn_tiles: list[Position] | None = None
        self.initial_pos: Position | None = None

        # --- builder state ---
        self.initialized = False
        self.role = "unknown"
        self.lane_index: int | None = None
        self.assault_guess_index = 0
        self.home_dir: Direction | None = None
        self.extra_dir: Direction | None = None
        self.raw_dir: Direction | None = None
        self.home_slot: Position | None = None
        self.home_target: Position | None = None
        self.raw_slot: Position | None = None
        self.refined_slot: Position | None = None
        self.extra_slot: Position | None = None
        self.extra_target: Position | None = None

        self.primary_titanium_done = False
        self.raw_axionite_done = False
        self.foundry_online = False
        self.refined_route_done = False
        self.extra_titanium_done = False

        self.mission = "idle"
        self.target_env: Environment | None = None
        self.sink_pos: Position | None = None
        self.sink_target: Position | None = None
        self.preferred_dir: Direction | None = None
        self.target_ore: Position | None = None
        self.target_stand: Position | None = None
        self.trail: list[Position] = []
        self.stall_turns = 0
        self.sweep_sign = 1

        # --- assault state ---
        self.enemy_core_pos: Position | None = None
        self.assault_stage_index = 0
        self.assault_exit_dir: Direction | None = None
        self.assault_flow_signature: tuple[int, int, int, bool] | None = None
        self.assault_flow: dict[tuple[int, int], int] | None = None

        # --- core (spawner) state ---
        self.opening_spawned = 0
        self.assault_spawn_cursor = 0
        self.last_extra_spawn_round = -999

    # -----------------------------------------------------------------------
    # Top-level dispatch
    # -----------------------------------------------------------------------

    def run(self, ct: Controller) -> None:
        if self.core_pos is None:
            self.bootstrap_common(ct)

        entity_type = ct.get_entity_type()
        if entity_type == EntityType.CORE:
            self.run_core(ct)
        elif entity_type == EntityType.BUILDER_BOT:
            self.run_builder(ct)
        elif entity_type == EntityType.GUNNER:
            self.run_gunner(ct)
        elif entity_type == EntityType.LAUNCHER:
            self.run_launcher(ct)

    # -----------------------------------------------------------------------
    # Common bootstrap (shared by core and builders)
    # -----------------------------------------------------------------------

    def bootstrap_common(self, ct: Controller) -> None:
        self.width = ct.get_map_width()
        self.height = ct.get_map_height()
        if ct.get_entity_type() == EntityType.CORE:
            self.core_pos = ct.get_position()
            self.core_id = ct.get_id()
        else:
            core_id = nearby_core_id(ct)
            if core_id is not None:
                self.core_id = core_id
                self.core_pos = ct.get_position(core_id)
            else:
                self.core_pos = ct.get_position()

        assert (
            self.width is not None
            and self.height is not None
            and self.core_pos is not None
        )
        centre = Position(self.width // 2, self.height // 2)
        ordered = unique_dirs(self.core_pos.direction_to(centre))
        usable = [
            d
            for d in ordered
            if in_bounds(slot_for(self.core_pos, d), self.width, self.height)
        ]
        for direction in DIRECTIONS:
            if direction not in usable and in_bounds(
                slot_for(self.core_pos, direction), self.width, self.height
            ):
                usable.append(direction)
        self.strategy_dirs = usable[:8]

        lanes = [
            d
            for d in CARDINAL_DIRECTIONS
            if in_bounds(slot_for(self.core_pos, d), self.width, self.height)
        ]
        lanes.sort(
            key=lambda d: (
                slot_for(self.core_pos, d).distance_squared(centre),
                direction_rank(self.core_pos.direction_to(centre), d),
            )
        )
        if not lanes:
            lanes = [Direction.NORTH]
        while len(lanes) < TARGET_FOUNDRIES:
            lanes.append(lanes[len(lanes) % len(lanes)])
        self.lane_dirs = lanes[:TARGET_FOUNDRIES]

        # Build a large spawn-tile pool: feeder slots first, then every
        # adjacent tile around the core.  No cap — the spawner cycles through
        # all of them so there is always a free slot for a new scout.
        extras = [d for d in self.strategy_dirs if d not in self.lane_dirs]
        while len(extras) < TARGET_FOUNDRIES:
            extras.extend(self.lane_dirs)
        self.extra_dirs = extras[:TARGET_FOUNDRIES]
        self.enemy_guesses = detected_enemy_guesses(
            ct,
            self.core_pos,
            self.width,
            self.height,
        )

        core_tiles = [
            Position(self.core_pos.x + dx, self.core_pos.y + dy)
            for dy in (-1, 0, 1)
            for dx in (-1, 0, 1)
            if in_bounds(
                Position(self.core_pos.x + dx, self.core_pos.y + dy),
                self.width,
                self.height,
            )
        ]
        miner_tiles = [slot_target_for(self.core_pos, direction) for direction in self.lane_dirs]
        used = set(miner_tiles)

        refiner_tiles: list[Position] = []
        for pos in sorted(
            core_tiles,
            key=lambda tile: (
                tile.distance_squared(centre),
                abs(tile.x - self.core_pos.x) + abs(tile.y - self.core_pos.y),
                tile.y,
                tile.x,
            ),
        ):
            if pos in used:
                continue
            refiner_tiles.append(pos)
            used.add(pos)
            if len(refiner_tiles) >= TARGET_FOUNDRIES:
                break

        assault_tiles = [pos for pos in core_tiles if pos not in used]
        if not assault_tiles:
            assault_tiles = miner_tiles

        self.miner_spawn_tiles = miner_tiles
        self.refiner_spawn_tiles = refiner_tiles
        self.assault_spawn_tiles = assault_tiles

    def target_foundry_count(self) -> int:
        return min(TARGET_FOUNDRIES, len(self.lane_dirs or []))

    def defense_ready(self, ct: Controller) -> bool:
        if self.count_foundries(ct) < self.target_foundry_count():
            return False
        titanium, _ = ct.get_global_resources()
        return (
            ct.get_current_round() >= DEFENSE_MIN_ROUND
            or titanium >= reserve_defense(ct) + 80
        )

    def offense_ready(self, ct: Controller) -> bool:
        titanium, _ = ct.get_global_resources()
        if self.count_active_primary_lanes(ct) < TARGET_FOUNDRIES:
            return False
        if ct.get_current_round() < OFFENSE_MIN_ROUND:
            return False
        return titanium >= reserve_direct(ct) + ct.get_builder_bot_cost()[0] + 40

    def missing_primary_lane_index(self, ct: Controller) -> int | None:
        assert self.core_pos is not None and self.lane_dirs is not None
        for index, direction in enumerate(self.lane_dirs[:TARGET_FOUNDRIES]):
            pos = slot_for(self.core_pos, direction)
            if building_type_at(ct, pos) not in ROUTABLE_ENDPOINTS:
                return index
        return None

    def first_missing_foundry(self, ct: Controller) -> int | None:
        assert self.core_pos is not None and self.lane_dirs is not None
        for index, direction in enumerate(self.lane_dirs[:TARGET_FOUNDRIES]):
            pos = slot_for(self.core_pos, direction)
            if building_type_at(ct, pos) != EntityType.FOUNDRY:
                return index
        return None

    def maybe_convert_emergency(self, ct: Controller) -> None:
        titanium, axionite = ct.get_global_resources()
        if axionite <= 0:
            return
        keep_axionite = 10
        if axionite <= keep_axionite:
            return
        floor = reserve_direct(ct) + ct.get_builder_bot_cost()[0] // 2
        if titanium >= floor:
            return
        needed = max(1, (floor - titanium + 3) // 4)
        ct.convert(min(axionite - keep_axionite, needed))

    # -----------------------------------------------------------------------
    # Core logic
    # -----------------------------------------------------------------------

    def run_core(self, ct: Controller) -> None:
        assert (
            self.core_pos is not None
            and self.miner_spawn_tiles is not None
            and self.refiner_spawn_tiles is not None
            and self.assault_spawn_tiles is not None
        )

        primary_online = self.count_active_primary_lanes(ct)
        foundries_online = self.count_foundries(ct)
        current_round = ct.get_current_round()

        if self.opening_spawned < TARGET_FOUNDRIES:
            if self.try_spawn_specific(
                ct,
                self.miner_spawn_tiles[self.opening_spawned],
                reserve=max(80, reserve_direct(ct) // 2),
            ):
                self.opening_spawned += 1
            else:
                self.maybe_convert_emergency(ct)
            return

        if (
            primary_online < TARGET_FOUNDRIES
            and current_round >= 90
            and titanium_ready_for_extra_builders(ct)
        ):
            missing = self.missing_primary_lane_index(ct)
            if missing is not None and self.try_spawn_specific(
                ct,
                self.miner_spawn_tiles[missing],
                reserve=reserve_direct(ct),
            ):
                return

        if self.opening_spawned < OPENING_BUILDERS:
            if primary_online >= TARGET_FOUNDRIES or current_round >= 150:
                target_tile = self.refiner_spawn_tiles[self.opening_spawned - TARGET_FOUNDRIES]
                if self.try_spawn_specific(ct, target_tile, reserve=reserve_raw(ct)):
                    self.opening_spawned += 1
                    return
            self.maybe_convert_emergency(ct)
            return

        if (
            foundries_online < TARGET_FOUNDRIES
            and current_round >= 150
            and titanium_ready_for_extra_builders(ct)
        ):
            missing = self.first_missing_foundry(ct)
            if missing is not None and self.try_spawn_specific(
                ct,
                self.refiner_spawn_tiles[missing],
                reserve=reserve_raw(ct),
            ):
                return

        desired_total = min(
            GameConstants.MAX_TEAM_UNITS,
            1 + OPENING_BUILDERS + TARGET_ASSAULT_BUILDERS,
        )
        if (
            self.offense_ready(ct)
            and ct.get_unit_count() < desired_total
            and titanium_surplus_for_spawn(ct)
            and current_round - self.last_extra_spawn_round >= EXTRA_SPAWN_COOLDOWN
        ):
            if self.try_spawn_assault(ct):
                self.last_extra_spawn_round = current_round
                return

        self.maybe_convert_emergency(ct)

    def try_spawn_specific(self, ct: Controller, pos: Position, reserve: int) -> bool:
        cost = ct.get_builder_bot_cost()
        if not can_afford(ct, cost[0], cost[1], reserve=reserve):
            return False
        if ct.can_spawn(pos):
            ct.spawn_builder(pos)
            return True
        return False

    def try_spawn_assault(self, ct: Controller) -> bool:
        assert self.assault_spawn_tiles is not None
        for offset in range(len(self.assault_spawn_tiles)):
            index = (self.assault_spawn_cursor + offset) % len(self.assault_spawn_tiles)
            pos = self.assault_spawn_tiles[index]
            if self.try_spawn_specific(ct, pos, reserve=reserve_direct(ct)):
                self.assault_spawn_cursor = (index + 1) % len(self.assault_spawn_tiles)
                return True
        return False

    # -----------------------------------------------------------------------
    # Builder bootstrap
    # -----------------------------------------------------------------------

    def run_builder(self, ct: Controller) -> None:
        self.bootstrap_builder(ct)

        if self.role == "assault":
            self.run_assault(ct)
            return

        if self.mission == "idle":
            self.assign_mission(ct)

        if self.mission == "idle":
            self.try_support_orbit(ct)
            return

        self.execute_mission(ct)

    def bootstrap_builder(self, ct: Controller) -> None:
        if self.initialized:
            return

        if self.core_pos is None or self.strategy_dirs is None:
            self.bootstrap_common(ct)

        assert (
            self.core_pos is not None
            and self.strategy_dirs is not None
            and self.lane_dirs is not None
            and self.extra_dirs is not None
            and self.enemy_guesses is not None
            and self.miner_spawn_tiles is not None
            and self.refiner_spawn_tiles is not None
            and self.assault_spawn_tiles is not None
        )

        self.initial_pos = ct.get_position()

        if self.initial_pos in self.miner_spawn_tiles:
            self.lane_index = self.miner_spawn_tiles.index(self.initial_pos)
            self.role = f"miner_{self.lane_index}"
            self.sweep_sign = -1 if self.lane_index % 2 == 0 else 1
        elif self.initial_pos in self.refiner_spawn_tiles:
            self.lane_index = self.refiner_spawn_tiles.index(self.initial_pos)
            self.role = f"refiner_{self.lane_index}"
            self.sweep_sign = 1 if self.lane_index % 2 == 0 else -1
        else:
            self.role = "assault"
            self.assault_guess_index = 0
            self.assault_stage_index = ct.get_id() % 8
            primary = self.core_pos.direction_to(self.enemy_guesses[0])
            exit_dirs = directional_preferences(primary)
            self.assault_exit_dir = exit_dirs[self.assault_stage_index % min(5, len(exit_dirs))]

        if self.lane_index is not None:
            self.home_dir = self.lane_dirs[self.lane_index % len(self.lane_dirs)]
            self.home_slot = slot_for(self.core_pos, self.home_dir)
            self.home_target = slot_target_for(self.core_pos, self.home_dir)
            self.raw_slot = self.choose_raw_slot(self.home_dir)
            self.refined_slot = self.choose_refined_slot(self.home_dir, self.raw_slot)
            self.extra_dir = self.extra_dirs[self.lane_index % len(self.extra_dirs)]
            self.extra_slot = slot_for(self.core_pos, self.extra_dir)
            self.extra_target = slot_target_for(self.core_pos, self.extra_dir)
            self._init_raw_dir()

        self.initialized = True

    def _init_raw_dir(self) -> None:
        if self.home_dir is None or self.core_pos is None:
            self.raw_dir = self.home_dir
            return
        assert self.width is not None and self.height is not None
        centre = Position(self.width // 2, self.height // 2)
        dx = centre.x - self.core_pos.x
        dy = centre.y - self.core_pos.y
        if abs(dx) >= abs(dy):
            primary = Direction.EAST if dx >= 0 else Direction.WEST
            second = Direction.SOUTH if self.core_pos.y >= centre.y else Direction.NORTH
        else:
            primary = Direction.SOUTH if dy >= 0 else Direction.NORTH
            second = Direction.EAST if dx > 0 else Direction.WEST
        third = cardinal_opposite(second)
        index = self.lane_index or 0
        feeder_dirs = [primary, second, third]
        self.raw_dir = feeder_dirs[index % len(feeder_dirs)]

    def raw_preferred_dir(self) -> Direction | None:
        return self.raw_dir or self.home_dir

    # -----------------------------------------------------------------------
    # Assault logic
    # -----------------------------------------------------------------------

    def run_assault(self, ct: Controller) -> None:
        assert self.enemy_guesses is not None
        current = ct.get_position()

        tile_building = ct.get_tile_building_id(current)
        if tile_building is not None and ct.get_team(tile_building) != ct.get_team():
            if ct.can_fire(current):
                ct.fire(current)
                return

        self.scan_for_enemy_core(ct)
        if self.enemy_core_pos is not None:
            if self.try_build_siege_bridge_gunner(ct):
                return
            if self.try_build_siege_ore_gunner(ct):
                return
            if self.run_siege(ct):
                return
        elif self.run_assault_breakout(ct):
            self.stall_turns = 0
            return

        target = self.enemy_core_pos or self.enemy_guesses[
            self.assault_guess_index % len(self.enemy_guesses)
        ]
        if self.enemy_core_pos is None and current.distance_squared(target) <= 20:
            self.advance_assault_guess(ct)
            target = self.enemy_guesses[self.assault_guess_index]

        moved = self.advance_assault_flow(ct, target)
        if not moved:
            moved = self._assault_step_toward(ct, target)
        if moved:
            self.stall_turns = 0
            return

        self.stall_turns += 1
        if (
            self.core_pos is not None
            and current.distance_squared(self.core_pos) >= 49
            and self.stall_turns >= STALL_FOR_LAUNCHER
            and self.try_build_path_launcher(ct)
        ):
            self.stall_turns = 0

    def run_assault_breakout(self, ct: Controller) -> bool:
        assert self.core_pos is not None
        current = ct.get_position()
        if current.distance_squared(self.core_pos) > 25:
            return False
        if self.assault_exit_dir is None:
            return False
        target = self.core_pos
        for _ in range(5):
            nxt = target.add(self.assault_exit_dir)
            if not in_bounds(nxt, self.width or 0, self.height or 0):
                break
            target = nxt
        if target == current:
            return False
        return self._assault_step_toward(ct, target)

    def advance_assault_guess(self, ct: Controller) -> None:
        assert self.enemy_guesses is not None
        if len(self.enemy_guesses) <= 1:
            return
        self.assault_guess_index = (self.assault_guess_index + 1) % len(self.enemy_guesses)
        self.assault_flow_signature = None
        self.assault_flow = None

    def assault_goal_candidates(self, ct: Controller, target: Position) -> list[Position]:
        assert self.width is not None and self.height is not None
        goals: list[Position] = []

        def extend(radius: int) -> None:
            ring = ring_positions(target, radius, self.width, self.height)
            if ring:
                offset = self.assault_stage_index % len(ring)
                ring = ring[offset:] + ring[:offset]
            for pos in ring:
                if on_core_tile(pos, target):
                    continue
                if not self.assault_navigable(ct, pos):
                    continue
                if pos not in goals:
                    goals.append(pos)

        if self.enemy_core_pos is not None:
            barrier_tiles, gunner_tiles = self.siege_positions()
            for pos in [*gunner_tiles, *barrier_tiles]:
                if self.assault_navigable(ct, pos) and pos not in goals:
                    goals.append(pos)
        for radius in (4, 3, 5, 2, 6):
            extend(radius)
        return goals

    def assault_navigable(self, ct: Controller, pos: Position) -> bool:
        assert self.core_pos is not None and self.width is not None and self.height is not None
        if not in_bounds(pos, self.width, self.height):
            return False
        if on_core_tile(pos, self.core_pos):
            return True
        if not ct.is_in_vision(pos):
            return True
        if ct.is_tile_passable(pos):
            return True
        if ct.get_tile_env(pos) != Environment.EMPTY:
            return False
        if ct.get_tile_builder_bot_id(pos) is not None:
            return False
        building_id = ct.get_tile_building_id(pos)
        if building_id is None:
            return True
        entity_type = ct.get_entity_type(building_id)
        return entity_type in WALKABLE_BUILDINGS or entity_type == EntityType.MARKER

    def ensure_assault_flow(
        self,
        ct: Controller,
        target: Position,
    ) -> dict[tuple[int, int], int] | None:
        goals = self.assault_goal_candidates(ct, target)
        if not goals:
            return None
        signature = (
            target.x,
            target.y,
            len(goals),
            self.enemy_core_pos is not None,
        )
        if self.assault_flow_signature == signature and self.assault_flow is not None:
            return self.assault_flow

        flow: dict[tuple[int, int], int] = {}
        queue: deque[Position] = deque()
        for pos in goals:
            key = (pos.x, pos.y)
            if key in flow:
                continue
            flow[key] = 0
            queue.append(pos)

        while queue:
            pos = queue.popleft()
            base = flow[(pos.x, pos.y)]
            for direction in DIRECTIONS:
                nxt = pos.add(direction)
                key = (nxt.x, nxt.y)
                if key in flow or not self.assault_navigable(ct, nxt):
                    continue
                flow[key] = base + 1
                queue.append(nxt)

        self.assault_flow_signature = signature
        self.assault_flow = flow
        return flow

    def advance_assault_flow(self, ct: Controller, target: Position) -> bool:
        flow = self.ensure_assault_flow(ct, target)
        if not flow:
            return False

        current = ct.get_position()
        current_key = (current.x, current.y)
        current_score = flow.get(current_key)
        if current_score is None:
            self.assault_flow_signature = None
            self.assault_flow = None
            flow = self.ensure_assault_flow(ct, target)
            if not flow:
                return False
            current_score = flow.get(current_key)
            if current_score is None:
                return False

        options: list[tuple[tuple[int, int, int, int], Direction]] = []
        primary = current.direction_to(target)
        for direction in directional_preferences(primary):
            dest = current.add(direction)
            key = (dest.x, dest.y)
            score = flow.get(key)
            if score is None:
                continue
            occupied_builder = (
                ct.get_tile_builder_bot_id(dest) is not None if ct.is_in_vision(dest) else False
            )
            passable = ct.is_tile_passable(dest) if ct.is_in_vision(dest) else False
            rank = (
                score,
                1 if occupied_builder else 0,
                0 if passable else 1,
                direction_rank(primary, direction),
            )
            options.append((rank, direction))

        for _, direction in sorted(options):
            if self.try_step(ct, direction):
                return True

        if self.enemy_core_pos is None and current.distance_squared(target) <= 20:
            self.advance_assault_guess(ct)
        else:
            self.assault_flow_signature = None
            self.assault_flow = None
        return False

    def scan_for_enemy_core(self, ct: Controller) -> None:
        for entity_id in ct.get_nearby_buildings():
            if ct.get_entity_type(entity_id) != EntityType.CORE:
                continue
            if ct.get_team(entity_id) == ct.get_team():
                continue
            self.enemy_core_pos = ct.get_position(entity_id)
            return

    def try_build_siege_ore_gunner(self, ct: Controller) -> bool:
        assert self.enemy_core_pos is not None and self.width is not None and self.height is not None
        current = ct.get_position()
        target_core_tiles = core_tiles(self.enemy_core_pos, self.width, self.height)
        best: tuple[int, Position, Position, Direction] | None = None

        for ore_pos in ct.get_nearby_tiles():
            if ct.get_tile_env(ore_pos) != Environment.ORE_TITANIUM:
                continue
            ore_building = ct.get_tile_building_id(ore_pos)
            ore_type = ct.get_entity_type(ore_building) if ore_building is not None else None
            if ore_building is not None and ore_type != EntityType.HARVESTER:
                continue

            for gunner_pos in adjacent_cardinals(ore_pos):
                if not in_bounds(gunner_pos, self.width, self.height):
                    continue
                if not ct.is_in_vision(gunner_pos):
                    continue
                if on_core_tile(gunner_pos, self.enemy_core_pos):
                    continue
                face = gunner_pos.direction_to(self.enemy_core_pos)
                if face == Direction.CENTRE:
                    continue
                if gunner_pos.direction_to(ore_pos) == face:
                    continue
                if not any(
                    ct.can_fire_from(gunner_pos, face, EntityType.GUNNER, core_tile)
                    for core_tile in target_core_tiles
                ):
                    continue
                score = (
                    gunner_pos.distance_squared(self.enemy_core_pos) * 8
                    + current.distance_squared(gunner_pos)
                    + current.distance_squared(ore_pos)
                )
                option = (score, ore_pos, gunner_pos, face)
                if best is None or score < best[0]:
                    best = option

        if best is None:
            return False

        _, ore_pos, gunner_pos, face = best
        ore_building = ct.get_tile_building_id(ore_pos)
        if ore_building is None:
            cost = ct.get_harvester_cost()
            if can_afford(ct, cost[0], cost[1], reserve=reserve_offense(ct)):
                if ct.can_build_harvester(ore_pos):
                    ct.build_harvester(ore_pos)
                    return True
            stand = self.find_build_stand(ct, ore_pos)
            if stand is not None:
                self._assault_step_toward(ct, stand)
                return True

        gunner_building = ct.get_tile_building_id(gunner_pos)
        if gunner_building is not None:
            gunner_type = ct.get_entity_type(gunner_building)
            if gunner_type == EntityType.GUNNER:
                return False
            if gunner_type in WALKABLE_BUILDINGS or gunner_type == EntityType.MARKER:
                if ct.can_destroy(gunner_pos):
                    ct.destroy(gunner_pos)
                    return True
            return False

        cost = ct.get_gunner_cost()
        if can_afford(ct, cost[0], cost[1], reserve=reserve_offense(ct)):
            if ct.can_build_gunner(gunner_pos, face):
                ct.build_gunner(gunner_pos, face)
                return True

        move_target = gunner_pos if current.distance_squared(gunner_pos) < current.distance_squared(ore_pos) else ore_pos
        return self._assault_step_toward(ct, move_target)

    def try_build_siege_bridge_gunner(self, ct: Controller) -> bool:
        assert self.enemy_core_pos is not None and self.width is not None and self.height is not None
        current = ct.get_position()
        target_core_tiles = core_tiles(self.enemy_core_pos, self.width, self.height)
        best: tuple[int, Position, Position, Position, Direction] | None = None

        for ore_pos in ct.get_nearby_tiles():
            if ct.get_tile_env(ore_pos) != Environment.ORE_TITANIUM:
                continue
            ore_building = ct.get_tile_building_id(ore_pos)
            ore_type = ct.get_entity_type(ore_building) if ore_building is not None else None
            if ore_building is not None and ore_type != EntityType.HARVESTER:
                continue

            for bridge_pos in adjacent_cardinals(ore_pos):
                if not in_bounds(bridge_pos, self.width, self.height):
                    continue
                if not ct.is_in_vision(bridge_pos):
                    continue
                bridge_building = ct.get_tile_building_id(bridge_pos)
                bridge_type = ct.get_entity_type(bridge_building) if bridge_building is not None else None
                if bridge_building is not None and bridge_type not in (
                    EntityType.BRIDGE,
                    EntityType.CONVEYOR,
                    EntityType.ROAD,
                    EntityType.MARKER,
                ):
                    continue

                for gunner_pos in ct.get_nearby_tiles():
                    if bridge_pos.distance_squared(gunner_pos) > GameConstants.BRIDGE_TARGET_RADIUS_SQ:
                        continue
                    if gunner_pos == bridge_pos or gunner_pos == ore_pos:
                        continue
                    if on_core_tile(gunner_pos, self.enemy_core_pos):
                        continue

                    gunner_building = ct.get_tile_building_id(gunner_pos)
                    gunner_type = ct.get_entity_type(gunner_building) if gunner_building is not None else None
                    if gunner_building is not None and gunner_type not in (
                        EntityType.GUNNER,
                        EntityType.CONVEYOR,
                        EntityType.ROAD,
                        EntityType.MARKER,
                        EntityType.BRIDGE,
                    ):
                        continue

                    for core_tile in target_core_tiles:
                        face = gunner_pos.direction_to(core_tile)
                        if face == Direction.CENTRE:
                            continue
                        if not ct.can_fire_from(gunner_pos, face, EntityType.GUNNER, core_tile):
                            continue
                        score = (
                            gunner_pos.distance_squared(self.enemy_core_pos) * 8
                            + bridge_pos.distance_squared(gunner_pos) * 2
                            + current.distance_squared(gunner_pos)
                            + current.distance_squared(bridge_pos)
                            + current.distance_squared(ore_pos)
                        )
                        option = (score, ore_pos, bridge_pos, gunner_pos, face)
                        if best is None or score < best[0]:
                            best = option

        if best is None:
            return False

        _, ore_pos, bridge_pos, gunner_pos, face = best
        ore_building = ct.get_tile_building_id(ore_pos)
        if ore_building is None:
            cost = ct.get_harvester_cost()
            if can_afford(ct, cost[0], cost[1], reserve=reserve_offense(ct)):
                if ct.can_build_harvester(ore_pos):
                    ct.build_harvester(ore_pos)
                    return True
            stand = self.find_build_stand(ct, ore_pos)
            if stand is not None:
                return self._assault_step_toward(ct, stand)
            return False

        bridge_building = ct.get_tile_building_id(bridge_pos)
        if bridge_building is None or ct.get_entity_type(bridge_building) != EntityType.BRIDGE:
            if bridge_building is not None:
                bridge_type = ct.get_entity_type(bridge_building)
                if bridge_type in WALKABLE_BUILDINGS or bridge_type == EntityType.MARKER:
                    if ct.can_destroy(bridge_pos):
                        ct.destroy(bridge_pos)
                        return True
            cost = ct.get_bridge_cost()
            if can_afford(ct, cost[0], cost[1], reserve=reserve_offense(ct)):
                if ct.can_build_bridge(bridge_pos, gunner_pos):
                    ct.build_bridge(bridge_pos, gunner_pos)
                    return True
            return self._assault_step_toward(ct, bridge_pos)

        if ct.get_bridge_target(bridge_building) != gunner_pos:
            if ct.can_destroy(bridge_pos):
                ct.destroy(bridge_pos)
                return True
            return False

        gunner_building = ct.get_tile_building_id(gunner_pos)
        if gunner_building is not None:
            gunner_type = ct.get_entity_type(gunner_building)
            if gunner_type == EntityType.GUNNER:
                return False
            if gunner_type in WALKABLE_BUILDINGS or gunner_type == EntityType.MARKER:
                if ct.can_destroy(gunner_pos):
                    ct.destroy(gunner_pos)
                    return True
            return False

        cost = ct.get_gunner_cost()
        if can_afford(ct, cost[0], cost[1], reserve=reserve_offense(ct)):
            if ct.can_build_gunner(gunner_pos, face):
                ct.build_gunner(gunner_pos, face)
                return True
        return self._assault_step_toward(ct, gunner_pos)

    def run_siege(self, ct: Controller) -> bool:
        assert self.enemy_core_pos is not None and self.width is not None and self.height is not None
        current = ct.get_position()
        barrier_tiles, gunner_tiles = self.siege_positions()

        def buildable_target(pos: Position, desired: EntityType) -> bool:
            etype = building_type_at(ct, pos)
            if etype == desired:
                return False
            return etype is None or etype in WALKABLE_BUILDINGS or etype == EntityType.MARKER

        for pos in barrier_tiles:
            etype = building_type_at(ct, pos)
            if etype == EntityType.BARRIER:
                continue
            if etype in WALKABLE_BUILDINGS or etype == EntityType.MARKER:
                if ct.can_destroy(pos):
                    ct.destroy(pos)
                    return True
                continue
            cost = ct.get_barrier_cost()
            if can_afford(ct, cost[0], cost[1], reserve=reserve_offense(ct)):
                if ct.can_build_barrier(pos):
                    ct.build_barrier(pos)
                    return True

        for pos in gunner_tiles:
            etype = building_type_at(ct, pos)
            if etype == EntityType.GUNNER:
                continue
            if etype in WALKABLE_BUILDINGS or etype == EntityType.MARKER:
                if ct.can_destroy(pos):
                    ct.destroy(pos)
                    return True
                continue
            face = pos.direction_to(self.enemy_core_pos)
            cost = ct.get_gunner_cost()
            if can_afford(ct, cost[0], cost[1], reserve=reserve_offense(ct)):
                if ct.can_build_gunner(pos, face):
                    ct.build_gunner(pos, face)
                    return True

        open_barriers = [
            pos
            for pos in barrier_tiles
            if buildable_target(pos, EntityType.BARRIER)
        ]
        if open_barriers:
            target = min(open_barriers, key=lambda p: current.distance_squared(p))
            return self._assault_step_toward(ct, target)

        open_gunners = [
            pos
            for pos in gunner_tiles
            if buildable_target(pos, EntityType.GUNNER)
        ]
        if open_gunners:
            target = min(open_gunners, key=lambda p: current.distance_squared(p))
            return self._assault_step_toward(ct, target)
        return False

    def siege_positions(self) -> tuple[list[Position], list[Position]]:
        assert self.enemy_core_pos is not None and self.width is not None and self.height is not None

        barrier_candidates = [
            Position(self.enemy_core_pos.x + dx, self.enemy_core_pos.y - 2)
            for dx in (-1, 0, 1)
        ] + [
            Position(self.enemy_core_pos.x + dx, self.enemy_core_pos.y + 2)
            for dx in (-1, 0, 1)
        ] + [
            Position(self.enemy_core_pos.x - 2, self.enemy_core_pos.y + dy)
            for dy in (-1, 0, 1)
        ] + [
            Position(self.enemy_core_pos.x + 2, self.enemy_core_pos.y + dy)
            for dy in (-1, 0, 1)
        ]

        gunner_candidates = [
            Position(self.enemy_core_pos.x - 2, self.enemy_core_pos.y - 2),
            Position(self.enemy_core_pos.x + 2, self.enemy_core_pos.y - 2),
            Position(self.enemy_core_pos.x - 2, self.enemy_core_pos.y + 2),
            Position(self.enemy_core_pos.x + 2, self.enemy_core_pos.y + 2),
            *ring_positions(self.enemy_core_pos, 3, self.width, self.height),
        ]

        def clean(positions: list[Position]) -> list[Position]:
            unique: list[Position] = []
            for pos in positions:
                if not in_bounds(pos, self.width, self.height):
                    continue
                if on_core_tile(pos, self.enemy_core_pos):
                    continue
                if pos not in unique:
                    unique.append(pos)
            return unique

        return clean(barrier_candidates), clean(gunner_candidates)

    def _assault_step_toward(self, ct: Controller, target: Position) -> bool:
        assert self.width is not None and self.height is not None
        current = ct.get_position()
        if current == target:
            return False

        for direction in directional_preferences(current.direction_to(target)):
            dest = current.add(direction)
            if not in_bounds(dest, self.width, self.height):
                continue
            if ct.can_move(direction):
                ct.move(direction)
                return True
            if (
                ct.get_tile_env(dest) == Environment.EMPTY
                and ct.get_tile_building_id(dest) is None
            ):
                cost = ct.get_road_cost()
                if can_afford(ct, cost[0], cost[1], reserve=ct.get_barrier_cost()[0]):
                    if ct.can_build_road(dest):
                        ct.build_road(dest)
                        if ct.can_move(direction):
                            ct.move(direction)
                            return True
        return False

    def _scout_attack(self, ct: Controller) -> None:
        """
        Find the best empty attack tile adjacent to the enemy core, move
        next to it, and build a gunner facing the core.  Scouts also fill
        ring-2 tiles once ring-1 is saturated.

        Key design decisions:
          - We look for *empty* slots (no gunner yet) so multiple scouts
            spread out rather than all clustering on the same tile.
          - We check can_build_gunner first; if we can build right now we
            do so immediately without moving.
          - Gunners face the enemy core so every shot hits it.
          - We skip the tile the enemy core itself occupies.
        """
        assert self.enemy_core_pos is not None and self.width is not None and self.height is not None
        current = ct.get_position()

        # Collect all candidate attack positions sorted rings outward.
        # ring-1 (directly adjacent) first, then ring-2.
        attack_tiles: list[Position] = []
        for radius in (1, 2, 3):
            for dy in range(-radius, radius + 1):
                for dx in range(-radius, radius + 1):
                    if max(abs(dx), abs(dy)) != radius:
                        continue
                    pos = Position(
                        self.enemy_core_pos.x + dx,
                        self.enemy_core_pos.y + dy,
                    )
                    if in_bounds(pos, self.width, self.height):
                        attack_tiles.append(pos)

        # 1) Try to build a gunner on any tile we are already standing next to.
        for pos in attack_tiles:
            if pos == self.enemy_core_pos:
                continue
            if building_type_at(ct, pos) == EntityType.GUNNER:
                continue
            face = pos.direction_to(self.enemy_core_pos)
            cost = ct.get_gunner_cost()
            if can_afford(ct, cost[0], cost[1], reserve=0):
                if ct.can_build_gunner(pos, face):
                    ct.build_gunner(pos, face)
                    return

        # 2) Find the nearest empty attack tile and walk toward it.
        empty_tiles = [
            p for p in attack_tiles
            if p != self.enemy_core_pos
            and building_type_at(ct, p) != EntityType.GUNNER
        ]
        if not empty_tiles:
            # All slots filled — stay put or nudge away to free up pathways.
            return

        target = min(empty_tiles, key=lambda p: current.distance_squared(p))
        self._scout_step_toward(ct, target)

    def _scout_step_toward(self, ct: Controller, target: Position) -> bool:
        """
        Simple greedy step toward *target* using all 4 cardinal directions.
        Unlike move_towards() this does NOT skip core tiles (scouts need to
        walk off the core at the start) and does NOT maintain a trail.
        Returns True if a move was made.
        """
        assert self.width is not None and self.height is not None
        current = ct.get_position()
        if current == target:
            return False

        dx = target.x - current.x
        dy = target.y - current.y

        # Build preference list: best cardinal first, then perpendiculars.
        prefs: list[Direction] = []
        if abs(dx) >= abs(dy):
            prefs.append(Direction.EAST if dx > 0 else Direction.WEST)
            if dy != 0:
                prefs.append(Direction.SOUTH if dy > 0 else Direction.NORTH)
        else:
            prefs.append(Direction.SOUTH if dy > 0 else Direction.NORTH)
            if dx != 0:
                prefs.append(Direction.EAST if dx > 0 else Direction.WEST)
        # Add remaining cardinals as fallback
        for d in CARDINAL_DIRECTIONS:
            if d not in prefs:
                prefs.append(d)

        for direction in prefs:
            dest = current.add(direction)
            if not in_bounds(dest, self.width, self.height):
                continue
            if ct.can_move(direction):
                ct.move(direction)
                return True
            # Try paving a road on empty passable terrain
            if (
                ct.get_tile_env(dest) == Environment.EMPTY
                and ct.get_tile_building_id(dest) is None
            ):
                cost = ct.get_road_cost()
                if can_afford(ct, cost[0], cost[1], reserve=0):
                    if ct.can_build_road(dest):
                        ct.build_road(dest)
                        if ct.can_move(direction):
                            ct.move(direction)
                            return True
        return False

    def try_build_path_launcher(self, ct: Controller) -> bool:
        assert self.enemy_guesses is not None and self.width is not None and self.height is not None
        if not titanium_surplus_for_spawn(ct):
            return False
        target = self.enemy_core_pos or self.enemy_guesses[self.assault_guess_index % len(self.enemy_guesses)]
        current = ct.get_position()
        for direction in directional_preferences(current.direction_to(target)):
            build_pos = current.add(direction)
            if not in_bounds(build_pos, self.width, self.height):
                continue
            if ct.get_tile_building_id(build_pos) is not None:
                continue
            if ct.get_tile_env(build_pos) != Environment.EMPTY and not ct.is_tile_passable(build_pos):
                continue
            cost = ct.get_launcher_cost()
            if not can_afford(ct, cost[0], cost[1], reserve=reserve_offense(ct)):
                return False
            if ct.can_build_launcher(build_pos):
                ct.build_launcher(build_pos)
                return True
        return False

    def run_gunner(self, ct: Controller) -> None:
        target = ct.get_gunner_target()
        if target is None:
            return
        builder_id = ct.get_tile_builder_bot_id(target)
        if builder_id is not None:
            if ct.get_team(builder_id) != ct.get_team() and ct.can_fire(target):
                ct.fire(target)
            return
        building_id = ct.get_tile_building_id(target)
        if building_id is not None and ct.get_team(building_id) != ct.get_team():
            if ct.can_fire(target):
                ct.fire(target)

    def run_launcher(self, ct: Controller) -> None:
        assert self.enemy_guesses is not None
        target = self.enemy_core_pos or self.enemy_guesses[0]
        for entity_id in ct.get_nearby_buildings():
            if ct.get_entity_type(entity_id) == EntityType.CORE and ct.get_team(entity_id) != ct.get_team():
                target = ct.get_position(entity_id)
                break

        adjacent_allies = [
            bot_id
            for bot_id in ct.get_nearby_builder_bots()
            if ct.get_team(bot_id) == ct.get_team()
            and ct.get_position(bot_id).distance_squared(ct.get_position()) <= 2
        ]
        if not adjacent_allies:
            return

        if self.enemy_core_pos is not None:
            assert self.width is not None and self.height is not None
            for bot_id in adjacent_allies:
                bot_pos = ct.get_position(bot_id)
                for core_tile in core_tiles(self.enemy_core_pos, self.width, self.height):
                    if ct.can_launch(bot_pos, core_tile):
                        ct.launch(bot_pos, core_tile)
                        return

        candidates = [
            pos
            for pos in ct.get_nearby_tiles(26)
            if ct.is_tile_passable(pos)
            and ct.get_tile_builder_bot_id(pos) is None
            and pos.distance_squared(target) < ct.get_position().distance_squared(target)
        ]
        candidates.sort(
            key=lambda pos: (
                pos.distance_squared(target),
                -ct.get_position().distance_squared(pos),
            )
        )
        for bot_id in adjacent_allies:
            bot_pos = ct.get_position(bot_id)
            for pos in candidates:
                if ct.can_launch(bot_pos, pos):
                    ct.launch(bot_pos, pos)
                    return

    # -----------------------------------------------------------------------
    # Mission assignment
    # -----------------------------------------------------------------------

    def assign_mission(self, ct: Controller) -> None:
        if self.role.startswith("miner_"):
            self.assign_miner_mission(ct)
        elif self.role.startswith("refiner_"):
            self.assign_refiner_mission(ct)

    def assign_miner_mission(self, ct: Controller) -> None:
        if not self.primary_titanium_done:
            self.start_mission(
                target_env=Environment.ORE_TITANIUM,
                sink_pos=self.home_slot,
                sink_target=self.home_target,
                preferred_dir=self.home_dir,
                mission="primary_titanium",
            )
            return

        if not self.extra_titanium_done and (
            titanium_low(ct) or ct.get_current_round() >= OFFENSE_MIN_ROUND
        ):
            self.assign_extra_titanium_mission()

    def assign_refiner_mission(self, ct: Controller) -> None:
        if not self.raw_axionite_done and titanium_healthy_for_raw(ct):
            self.start_mission(
                target_env=Environment.ORE_AXIONITE,
                sink_pos=self.raw_slot,
                sink_target=self.home_target,
                preferred_dir=self.raw_preferred_dir(),
                mission="raw_axionite",
            )
            return

        if self.ensure_refined_output_route(ct):
            return

        if not self.extra_titanium_done and titanium_low(ct):
            self.assign_extra_titanium_mission()

    # -----------------------------------------------------------------------
    # Mission execution
    # -----------------------------------------------------------------------

    def assign_extra_titanium_mission(self) -> None:
        self.start_mission(
            target_env=Environment.ORE_TITANIUM,
            sink_pos=self.extra_slot,
            sink_target=self.extra_target,
            preferred_dir=self.extra_dir,
            mission="extra_titanium",
        )

    def start_mission(
        self,
        target_env: Environment,
        sink_pos: Position | None,
        sink_target: Position | None,
        preferred_dir: Direction | None,
        mission: str,
    ) -> None:
        if sink_pos is None or sink_target is None or preferred_dir is None:
            return
        self.target_env = target_env
        self.sink_pos = sink_pos
        self.sink_target = sink_target
        self.preferred_dir = preferred_dir
        self.target_ore = None
        self.target_stand = None
        self.trail = []
        self.stall_turns = 0
        self.mission = mission

    def execute_mission(self, ct: Controller) -> None:
        if self.mission == "idle":
            return
        if self.sink_pos is None or self.sink_target is None or self.preferred_dir is None:
            self.mission = "idle"
            return

        if self.mission.endswith("_connecting"):
            self.execute_connecting(ct)
            return

        self.execute_searching(ct)

    # -----------------------------------------------------------------------
    # Searching phase
    # -----------------------------------------------------------------------

    def execute_searching(self, ct: Controller) -> None:
        assert (
            self.sink_pos is not None
            and self.sink_target is not None
            and self.preferred_dir is not None
        )
        current = ct.get_position()

        if not self.trail:
            if current == self.sink_pos:
                self.trail = [current]
            else:
                self.move_to_sink(ct)
                return

        if self.target_ore is None or not self.ore_target_still_valid(
            ct, self.target_ore, self.target_env
        ):
            self.target_ore, self.target_stand = self.plan_visible_ore(
                ct, self.target_env, self.preferred_dir
            )
        elif self.target_ore is not None:
            self.target_stand = self.find_build_stand(ct, self.target_ore)

        if self.target_ore is not None:
            if current.distance_squared(self.target_ore) <= GameConstants.ACTION_RADIUS_SQ:
                if abs(current.x - self.target_ore.x) + abs(current.y - self.target_ore.y) != 1:
                    if not self.move_towards(ct, self.target_stand, self.preferred_dir):
                        self.stall_turns += 1
                        if self.stall_turns >= 2:
                            self.target_ore = None
                            self.target_stand = None
                            self.preferred_dir = cardinal_right(self.preferred_dir)
                            self.stall_turns = 0
                    else:
                        self.stall_turns = 0
                    return

                harvester_cost = ct.get_harvester_cost()
                reserve = (
                    reserve_direct(ct) + ct.get_bridge_cost()[0]
                    if self.mission == "raw_axionite"
                    else reserve_direct(ct)
                )
                if (
                    can_afford(ct, harvester_cost[0], harvester_cost[1], reserve)
                    and ct.can_build_harvester(self.target_ore)
                ):
                    ct.build_harvester(self.target_ore)
                    self.mission = f"{self.mission}_connecting"
                    return
                return

            move_target = (
                self.target_stand if self.target_stand is not None else self.target_ore
            )
            if not self.move_towards(ct, move_target, self.preferred_dir):
                self.stall_turns += 1
                if self.stall_turns >= 2:
                    self.target_ore = None
                    self.target_stand = None
                    self.preferred_dir = cardinal_right(self.preferred_dir)
                    self.stall_turns = 0
            else:
                self.stall_turns = 0
            return

        if not self.move_towards(ct, None, self.swept_direction()):
            self.stall_turns += 1
            if self.stall_turns >= 2:
                self.preferred_dir = cardinal_right(self.preferred_dir)
                self.stall_turns = 0
        else:
            self.stall_turns = 0

    def swept_direction(self) -> Direction:
        assert self.preferred_dir is not None
        segment = (len(self.trail) // 6) % 4
        direction = self.preferred_dir
        if segment == 1:
            return cardinal_right(direction) if self.sweep_sign > 0 else cardinal_left(direction)
        if segment == 2:
            return cardinal_opposite(direction)
        return direction

    # -----------------------------------------------------------------------
    # Connecting phase
    # -----------------------------------------------------------------------

    def execute_connecting(self, ct: Controller) -> None:
        assert self.sink_target is not None and self.target_env is not None
        if not self.trail:
            self.mission = "idle"
            return

        current = ct.get_position()
        if current == self.sink_target:
            if not self.trail:
                self.mission = "idle"
                return

            if self.mission == "raw_axionite_connecting":
                foundry_cost = ct.get_foundry_cost()
                conveyor_cost = max(ct.get_conveyor_cost()[0], ct.get_bridge_cost()[0])
                needed = foundry_cost[0] + conveyor_cost
                if not can_afford(ct, needed, 0, reserve=reserve_direct(ct)):
                    return
                if self.home_slot is None:
                    return
                if not self.ensure_transport_link(
                    ct,
                    self.trail[0],
                    self.home_slot,
                ):
                    return
                if not self.ensure_foundry(ct, self.home_slot):
                    return
                self.raw_axionite_done = True
                self.foundry_online = True
                self.mission = "idle"
                return

            if not self.ensure_transport_link(
                ct,
                self.trail[0],
                self.sink_target,
            ):
                return

            if self.mission == "primary_titanium_connecting":
                self.primary_titanium_done = True
            elif self.mission == "extra_titanium_connecting":
                self.extra_titanium_done = True

            self.mission = "idle"
            return

        if current not in self.trail:
            return

        current_index = self.trail.index(current)
        if current_index < len(self.trail) - 1:
            target_tile = self.trail[current_index + 1]
            if not self.ensure_transport_link(ct, target_tile, current):
                return

        if current_index > 0:
            move_dir = current.direction_to(self.trail[current_index - 1])
            if ct.can_move(move_dir):
                ct.move(move_dir)
            return

        move_dir = current.direction_to(self.sink_target)
        if ct.can_move(move_dir):
            ct.move(move_dir)

    # -----------------------------------------------------------------------
    # Building helpers
    # -----------------------------------------------------------------------

    def ensure_transport_link(
        self, ct: Controller, pos: Position, dest: Position
    ) -> bool:
        building_id = ct.get_tile_building_id(pos)
        desired_bridge = transport_is_diagonal(pos, dest) or pos.distance_squared(dest) > 1
        if desired_bridge and not transport_can_bridge(pos, dest):
            return False
        if building_id is not None:
            entity_type = ct.get_entity_type(building_id)
            if desired_bridge and entity_type == EntityType.BRIDGE:
                if ct.get_bridge_target(building_id) == dest:
                    return True
            if (
                not desired_bridge
                and entity_type == EntityType.CONVEYOR
                and ct.get_direction(building_id) == pos.direction_to(dest)
            ):
                return True
            if entity_type in WALKABLE_BUILDINGS or entity_type == EntityType.MARKER:
                if ct.can_destroy(pos):
                    ct.destroy(pos)
                    return False
            else:
                return False
        reserve = (
            reserve_direct(ct) + ct.get_foundry_cost()[0]
            if self.mission == "raw_axionite_connecting"
            else reserve_direct(ct)
        )
        if desired_bridge:
            cost = ct.get_bridge_cost()
            if not can_afford(ct, cost[0], cost[1], reserve):
                return False
            if ct.can_build_bridge(pos, dest):
                ct.build_bridge(pos, dest)
                return True
            return False
        cost = ct.get_conveyor_cost()
        if not can_afford(ct, cost[0], cost[1], reserve):
            return False
        if ct.can_build_conveyor(pos, pos.direction_to(dest)):
            ct.build_conveyor(pos, pos.direction_to(dest))
            return True
        return False

    def ensure_foundry(self, ct: Controller, pos: Position | None) -> bool:
        if pos is None:
            return False
        building_id = ct.get_tile_building_id(pos)
        if building_id is not None:
            entity_type = ct.get_entity_type(building_id)
            if entity_type == EntityType.FOUNDRY:
                return True
            if entity_type in WALKABLE_BUILDINGS or entity_type == EntityType.MARKER:
                if ct.can_destroy(pos):
                    ct.destroy(pos)
                    return False
            else:
                return False
        cost = ct.get_foundry_cost()
        if not can_afford(ct, cost[0], cost[1], reserve=reserve_direct(ct)):
            return False
        if ct.can_build_foundry(pos):
            ct.build_foundry(pos)
            return True
        return False

    def ensure_refined_output_route(self, ct: Controller) -> bool:
        if self.refined_route_done:
            return False
        if self.home_slot is None or self.home_target is None or self.refined_slot is None:
            return False
        if building_type_at(ct, self.home_slot) != EntityType.FOUNDRY:
            return False

        building_id = ct.get_tile_building_id(self.refined_slot)
        if building_id is not None:
            entity_type = ct.get_entity_type(building_id)
            if entity_type == EntityType.BRIDGE:
                if ct.get_bridge_target(building_id) == self.home_target:
                    self.refined_route_done = True
                    return False
            if entity_type in WALKABLE_BUILDINGS or entity_type == EntityType.MARKER:
                if ct.can_destroy(self.refined_slot):
                    ct.destroy(self.refined_slot)
                    return True
            return False

        cost = ct.get_bridge_cost()
        if (
            can_afford(ct, cost[0], cost[1], reserve=reserve_direct(ct))
            and ct.can_build_bridge(self.refined_slot, self.home_target)
        ):
            ct.build_bridge(self.refined_slot, self.home_target)
            self.refined_route_done = True
            return True

        if ct.get_position().distance_squared(self.refined_slot) > GameConstants.ACTION_RADIUS_SQ:
            return self.move_towards(
                ct,
                self.refined_slot,
                self.home_dir or Direction.CENTRE,
                avoid_core=False,
            )
        return False

    # -----------------------------------------------------------------------
    # Movement
    # -----------------------------------------------------------------------

    def move_to_sink(self, ct: Controller) -> None:
        assert (
            self.sink_pos is not None
            and self.preferred_dir is not None
            and self.core_pos is not None
        )
        current = ct.get_position()
        if current == self.sink_pos:
            self.trail = [current]
            return
        if self.move_towards(ct, self.sink_pos, self.preferred_dir, avoid_core=False):
            if ct.get_position() == self.sink_pos:
                self.trail = [self.sink_pos]

    def move_towards(
        self,
        ct: Controller,
        target: Position | None,
        fallback: Direction,
        avoid_core: bool = True,
    ) -> bool:
        assert (
            self.core_pos is not None
            and self.width is not None
            and self.height is not None
        )
        current = ct.get_position()
        if target is None:
            candidates = directional_preferences(fallback)
        else:
            direction = current.direction_to(target)
            secondary = fallback if direction == Direction.CENTRE else None
            candidates = directional_preferences(direction, secondary)

        recent = set(self.trail[-6:])
        for allow_recent in (False, True):
            for direction in candidates:
                dest = current.add(direction)
                if not in_bounds(dest, self.width, self.height):
                    continue
                if avoid_core and not on_core_tile(current, self.core_pos) and on_core_tile(dest, self.core_pos):
                    continue
                if not allow_recent and dest in recent:
                    continue
                if self.try_step(ct, direction):
                    self.update_trail_after_move(ct.get_position())
                    return True
        return False

    def try_step(self, ct: Controller, direction: Direction) -> bool:
        dest = ct.get_position().add(direction)
        if ct.can_move(direction):
            ct.move(direction)
            return True
        if ct.get_tile_env(dest) != Environment.EMPTY:
            return False
        if ct.get_tile_building_id(dest) is not None:
            return False
        cost = ct.get_road_cost()
        reserve = (
            reserve_assault_path(ct)
            if self.role == "assault"
            else reserve_direct(ct)
        )
        if not can_afford(ct, cost[0], cost[1], reserve=reserve):
            return False
        if ct.can_build_road(dest):
            ct.build_road(dest)
            if ct.can_move(direction):
                ct.move(direction)
                return True
        return False

    def update_trail_after_move(self, new_pos: Position) -> None:
        if not self.trail:
            self.trail = [new_pos]
            return
        if new_pos in self.trail:
            self.trail = self.trail[: self.trail.index(new_pos) + 1]
        else:
            self.trail.append(new_pos)

    def try_support_orbit(self, ct: Controller) -> None:
        assert self.core_pos is not None
        current = ct.get_position()
        if current.distance_squared(self.core_pos) <= 8:
            return
        self.move_towards(
            ct,
            self.core_pos,
            current.direction_to(self.core_pos),
            avoid_core=False,
        )

    # -----------------------------------------------------------------------
    # Ore planning
    # -----------------------------------------------------------------------

    def plan_visible_ore(
        self,
        ct: Controller,
        target_env: Environment,
        preferred_dir: Direction,
    ) -> tuple[Position | None, Position | None]:
        current = ct.get_position()
        best_ore: Position | None = None
        best_stand: Position | None = None
        best_score = 10**9
        for pos in ct.get_nearby_tiles():
            if ct.get_tile_env(pos) != target_env:
                continue
            if ct.get_tile_building_id(pos) is not None:
                continue
            stand = self.find_build_stand(ct, pos)
            if stand is None:
                continue
            score = (
                current.distance_squared(stand) * 10
                + current.distance_squared(pos)
                + direction_rank(preferred_dir, current.direction_to(stand))
            )
            if score < best_score:
                best_ore = pos
                best_stand = stand
                best_score = score
        return best_ore, best_stand

    def ore_target_still_valid(
        self, ct: Controller, pos: Position, target_env: Environment | None
    ) -> bool:
        if target_env is None:
            return False
        if not ct.is_in_vision(pos):
            return False
        if ct.get_tile_env(pos) != target_env:
            return False
        return ct.get_tile_building_id(pos) is None

    def find_build_stand(self, ct: Controller, ore_pos: Position | None) -> Position | None:
        if ore_pos is None:
            return None
        current = ct.get_position()
        candidates: list[Position] = []
        for pos in [current, *ct.get_nearby_tiles()]:
            if abs(pos.x - ore_pos.x) + abs(pos.y - ore_pos.y) != 1:
                continue
            if ct.get_tile_env(pos) != Environment.EMPTY and not ct.is_tile_passable(pos):
                continue
            if ct.get_tile_building_id(pos) is not None and not ct.is_tile_passable(pos):
                continue
            candidates.append(pos)
        if not candidates:
            return None
        candidates.sort(
            key=lambda pos: (
                current.distance_squared(pos),
                direction_rank(
                    self.preferred_dir or Direction.CENTRE,
                    current.direction_to(pos),
                ),
            )
        )
        return candidates[0]

    # -----------------------------------------------------------------------
    # Defense
    # -----------------------------------------------------------------------

    def count_active_primary_lanes(self, ct: Controller) -> int:
        assert self.core_pos is not None and self.lane_dirs is not None
        count = 0
        for direction in self.lane_dirs[:3]:
            pos = slot_for(self.core_pos, direction)
            if building_type_at(ct, pos) in ROUTABLE_ENDPOINTS:
                count += 1
        return count

    def count_foundries(self, ct: Controller) -> int:
        assert self.core_pos is not None and self.lane_dirs is not None
        count = 0
        for direction in self.lane_dirs[:3]:
            pos = slot_for(self.core_pos, direction)
            if building_type_at(ct, pos) == EntityType.FOUNDRY:
                count += 1
        return count

    def refinery_started(self, ct: Controller) -> bool:
        _, axionite = ct.get_global_resources()
        return axionite > 0 or self.count_foundries(ct) > 0

    def should_build_more_defense(self, ct: Controller) -> bool:
        if not self.defense_ready(ct):
            return False
        return self.handle_defense(ct, barriers_first=False)

    def handle_opportunistic_turrets(self, ct: Controller) -> bool:
        if not self.defense_ready(ct):
            return False
        if self.core_pos is None or not on_core_tile(ct.get_position(), self.core_pos):
            return False
        return self.handle_defense(ct, barriers_first=False)

    def handle_defense(self, ct: Controller, barriers_first: bool) -> bool:
        assert self.core_pos is not None

        # Move onto the core tile if not already there
        if not on_core_tile(ct.get_position(), self.core_pos):
            move_dir = ct.get_position().direction_to(self.core_pos)
            if move_dir != Direction.CENTRE and ct.can_move(move_dir):
                ct.move(move_dir)
                return True

        barrier_positions, turret_positions = self.defense_positions()

        # Barriers first (optional)
        if barriers_first:
            for pos in barrier_positions:
                if building_type_at(ct, pos) == EntityType.BARRIER:
                    continue
                cost = ct.get_barrier_cost()
                if (
                    can_afford(ct, cost[0], cost[1], reserve=reserve_defense(ct))
                    and ct.can_build_barrier(pos)
                ):
                    ct.build_barrier(pos)
                    return True

        # Turrets on ring-2 (outward facing)
        for pos in turret_positions:
            if building_type_at(ct, pos) == EntityType.GUNNER:
                continue
            cost = ct.get_gunner_cost()
            face = self.core_pos.direction_to(pos)
            if (
                can_afford(ct, cost[0], cost[1], reserve=reserve_defense(ct))
                and ct.can_build_gunner(pos, face)
            ):
                ct.build_gunner(pos, face)
                return True

        # Extra turrets on ring-3 (deeper perimeter) – NEW
        if self.width is not None and self.height is not None:
            reserved = {slot_for(self.core_pos, d) for d in (self.lane_dirs or [])}
            for pos in ring_positions(self.core_pos, 3, self.width, self.height):
                if pos in reserved:
                    continue
                if building_type_at(ct, pos) in (EntityType.GUNNER, EntityType.BARRIER):
                    continue
                cost = ct.get_gunner_cost()
                face = self.core_pos.direction_to(pos)
                if (
                    can_afford(ct, cost[0], cost[1], reserve=reserve_defense(ct))
                    and ct.can_build_gunner(pos, face)
                ):
                    ct.build_gunner(pos, face)
                    return True

        # Barriers afterward if not done first
        if not barriers_first:
            for pos in barrier_positions:
                if building_type_at(ct, pos) == EntityType.BARRIER:
                    continue
                cost = ct.get_barrier_cost()
                if (
                    can_afford(ct, cost[0], cost[1], reserve=reserve_defense(ct))
                    and ct.can_build_barrier(pos)
                ):
                    ct.build_barrier(pos)
                    return True

        return False

    def defense_positions(self) -> tuple[list[Position], list[Position]]:
        assert (
            self.core_pos is not None
            and self.lane_dirs is not None
            and self.width is not None
            and self.height is not None
        )
        ring_two: list[Position] = []
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                if max(abs(dx), abs(dy)) != 2:
                    continue
                pos = Position(self.core_pos.x + dx, self.core_pos.y + dy)
                if in_bounds(pos, self.width, self.height):
                    ring_two.append(pos)

        reserved = {slot_for(self.core_pos, d) for d in self.lane_dirs}
        reserved.update(self.choose_raw_slot(d) for d in self.lane_dirs[:3])

        available = [pos for pos in ring_two if pos not in reserved]
        available.sort(
            key=lambda p: (
                abs(p.x - self.core_pos.x) + abs(p.y - self.core_pos.y),
                p.y,
                p.x,
            )
        )

        # Put more slots into turrets than before (2/3 turrets, 1/3 barriers)
        split = max(0, len(available) // 3)
        barriers = available[:split]
        turrets = available[split:]
        return barriers, turrets

    def choose_raw_slot(self, direction: Direction) -> Position:
        assert (
            self.core_pos is not None
            and self.width is not None
            and self.height is not None
        )
        foundry_slot = slot_for(self.core_pos, direction)
        candidates = [
            foundry_slot.add(cardinal_left(direction)),
            foundry_slot.add(cardinal_right(direction)),
        ]
        home_slots = {slot_for(self.core_pos, d) for d in self.lane_dirs or []}
        best = candidates[0]
        best_score = 999
        for pos in candidates:
            score = 0
            if pos in home_slots:
                score += 50
            if not in_bounds(pos, self.width, self.height):
                score += 100
            if on_core_tile(pos, self.core_pos):
                score += 100
            if score < best_score:
                best = pos
                best_score = score
        return best

    def choose_refined_slot(
        self,
        direction: Direction,
        raw_slot: Position,
    ) -> Position:
        assert self.core_pos is not None and self.width is not None and self.height is not None
        foundry_slot = slot_for(self.core_pos, direction)
        candidates = [
            foundry_slot.add(cardinal_left(direction)),
            foundry_slot.add(cardinal_right(direction)),
        ]
        for pos in candidates:
            if pos != raw_slot and in_bounds(pos, self.width, self.height):
                return pos
        return candidates[0]
