"""Home Assistant runtime for one Blind Control config entry."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
import copy
from dataclasses import replace
from datetime import datetime, time, timedelta
from typing import Any

from homeassistant.components.cover import (
    ATTR_CURRENT_POSITION,
    ATTR_POSITION,
    CoverEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    EVENT_HOMEASSISTANT_STARTED,
    STATE_CLOSED,
    STATE_CLOSING,
    STATE_OPEN,
    STATE_OPENING,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Context,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import condition, config_validation as cv
from homeassistant.helpers.event import (
    TrackTemplate,
    TrackTemplateResultInfo,
    async_call_later,
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_template_result,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.template import Template
from homeassistant.util import dt as dt_util

from .const import (
    COMMAND_GRACE,
    CONF_ACTION,
    CONF_AZIMUTH,
    CONF_AZIMUTH_LEFT,
    CONF_AZIMUTH_RIGHT,
    CONF_CONDITIONS,
    CONF_COVERS,
    CONF_DEFAULT_POSITION,
    CONF_DETECT_MANUAL,
    CONF_END,
    CONF_FLOOR_LENGTH,
    CONF_KIND,
    CONF_MANUAL_PRIORITY,
    CONF_MAX_ELEVATION,
    CONF_MAX_POSITION,
    CONF_MIN_DELTA,
    CONF_MIN_ELEVATION,
    CONF_MIN_POSITION,
    CONF_NAME,
    CONF_NOT_AFTER,
    CONF_NOT_BEFORE,
    CONF_OFFSET,
    CONF_ONLY_IN_SUN,
    CONF_ORDER,
    CONF_OVERRIDE_DURATION,
    CONF_POSITION,
    CONF_PRIORITY,
    CONF_RESET_OVERRIDE,
    CONF_START,
    CONF_SUN_MODE,
    CONF_SUN_POSITION,
    CONF_TIME,
    CONF_TOLERANCE,
    CONF_UPDATE_INTERVAL,
    CONF_WEEKDAYS,
    CONF_WINDOW_BOTTOM,
    CONF_WINDOW_TOP,
    DEFAULTS,
    DOMAIN,
    LOGGER,
    SUBENTRY_OVERSTEER,
    SUBENTRY_RULE,
)
from .engine import (
    WEEKDAY_NAMES,
    AstralSun,
    ControllerConfig,
    Decision,
    Inputs,
    Override,
    OverrideSource,
    Oversteer,
    Prediction,
    Rule,
    RuleAction,
    Source,
    SunMode,
    TimeKind,
    TimeSpec,
    evaluate,
    is_move,
    next_boundary,
    predict,
)

try:
    import probatio as vol
except ImportError:  # Home Assistant < 2026.x
    import voluptuous as vol  # type: ignore[no-redef]

STORAGE_VERSION = 1
# A cover that starts moving this soon after our command is moving because of it.
OWNERSHIP_WINDOW = timedelta(seconds=30)
MAX_ATTEMPTS = 3  # commands per cover and target before giving up
# A cover within this many % of its target counts as delivered. Deliberately
# independent of the (possibly wide) manual-detection tolerance.
DELIVERY_TOLERANCE = 2
MOVING_STATES = (STATE_OPENING, STATE_CLOSING)

type BlindControlConfigEntry = ConfigEntry[BlindController]


def _parse_time(value: str | None) -> time | None:
    return dt_util.parse_time(value) if value else None


def _time_spec(data: Mapping[str, Any] | None) -> TimeSpec:
    if not data:
        return TimeSpec()
    return TimeSpec(
        kind=TimeKind(data.get(CONF_KIND, TimeKind.NONE)),
        at=_parse_time(data.get(CONF_TIME)),
        offset=timedelta(minutes=float(data.get(CONF_OFFSET) or 0)),
        not_before=_parse_time(data.get(CONF_NOT_BEFORE)),
        not_after=_parse_time(data.get(CONF_NOT_AFTER)),
    )


def build_config(entry: ConfigEntry) -> ControllerConfig:
    """Build the engine configuration from a config entry and its subentries."""
    opts = {**DEFAULTS, **entry.options}
    rules: list[Rule] = []
    oversteers: list[Oversteer] = []
    for sub_id, sub in entry.subentries.items():
        data = sub.data
        if sub.subentry_type == SUBENTRY_RULE:
            rules.append(
                Rule(
                    id=sub_id,
                    name=data.get(CONF_NAME, sub.title),
                    order=int(data.get(CONF_ORDER, 0)),
                    action=RuleAction(data.get(CONF_ACTION, RuleAction.POSITION)),
                    position=int(data.get(CONF_POSITION, 0)),
                    start=_time_spec(data.get(CONF_START)),
                    end=_time_spec(data.get(CONF_END)),
                    weekdays=frozenset(WEEKDAY_NAMES.index(d) for d in data.get(CONF_WEEKDAYS, [])),
                    has_conditions=bool(data.get(CONF_CONDITIONS)),
                    priority=int(data.get(CONF_PRIORITY, 0)),
                    reset_override=bool(data.get(CONF_RESET_OVERRIDE, False)),
                )
            )
        elif sub.subentry_type == SUBENTRY_OVERSTEER:
            oversteers.append(
                Oversteer(
                    id=sub_id,
                    name=data.get(CONF_NAME, sub.title),
                    order=int(data.get(CONF_ORDER, 0)),
                    position=int(data.get(CONF_POSITION, 100)),
                    only_when_sun_in_window=bool(data.get(CONF_ONLY_IN_SUN, True)),
                    has_conditions=bool(data.get(CONF_CONDITIONS)),
                )
            )
    return ControllerConfig(
        default_position=int(opts[CONF_DEFAULT_POSITION]),
        min_position=int(opts[CONF_MIN_POSITION]),
        max_position=int(opts[CONF_MAX_POSITION]),
        min_delta=int(opts[CONF_MIN_DELTA]),
        sun_mode=SunMode(opts[CONF_SUN_MODE]),
        sun_position=int(opts[CONF_SUN_POSITION]),
        azimuth=float(opts[CONF_AZIMUTH]),
        azimuth_left=float(opts[CONF_AZIMUTH_LEFT]),
        azimuth_right=float(opts[CONF_AZIMUTH_RIGHT]),
        min_elevation=float(opts[CONF_MIN_ELEVATION]),
        max_elevation=float(opts[CONF_MAX_ELEVATION]),
        window_top=float(opts[CONF_WINDOW_TOP]),
        window_bottom=float(opts[CONF_WINDOW_BOTTOM]),
        floor_length=float(opts[CONF_FLOOR_LENGTH]),
        rules=tuple(rules),
        oversteers=tuple(oversteers),
    )


def _find_templates(config: Any) -> list[Template]:
    """Return every template in a (validated) condition config."""
    if isinstance(config, Template):
        return [config]
    if isinstance(config, Mapping):
        return [t for value in config.values() for t in _find_templates(value)]
    if isinstance(config, list | tuple):
        return [t for value in config for t in _find_templates(value)]
    return []


def cover_position(state: State | None) -> int | None:
    """Return a cover's position (0 closed - 100 open) from its state."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    if (pos := state.attributes.get(ATTR_CURRENT_POSITION)) is not None:
        return int(pos)
    if state.state == STATE_OPEN:
        return 100
    if state.state == STATE_CLOSED:
        return 0
    return None


class BlindController:
    """Evaluates the decision engine and drives the covers of one entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialise."""
        self.hass = hass
        self.entry = entry
        opts = {**DEFAULTS, **entry.options}
        self.covers: list[str] = list(opts.get(CONF_COVERS, []))
        self.detect_manual = bool(opts[CONF_DETECT_MANUAL])
        self.override_duration = timedelta(minutes=float(opts[CONF_OVERRIDE_DURATION]))
        self.manual_priority = int(opts[CONF_MANUAL_PRIORITY])
        self.update_interval = timedelta(minutes=max(1.0, float(opts[CONF_UPDATE_INTERVAL])))
        self.tolerance = int(opts[CONF_TOLERANCE])
        self.config = build_config(entry)
        self.tz = dt_util.get_default_time_zone()
        self.sun = AstralSun(
            hass.config.latitude, hass.config.longitude, hass.config.elevation, self.tz
        )

        # Persistent state
        self.enabled = True
        self.sun_enabled = True
        self.override: Override | None = None
        self.last_commanded: int | None = None
        self._prev_active: frozenset[str] | None = None
        # Per cover target that has not been reached yet, and send attempts.
        self._pending: dict[str, int] = {}
        self._attempts: dict[str, tuple[datetime, int]] = {}
        # When each cover was last commanded (survives target changes), and to
        # which goal.
        self._last_sent: dict[str, datetime] = {}
        self._sent_goal: dict[str, int] = {}
        # Commands (sent at, goal) that newer ones replaced before the cover
        # finished them. Covers that never report opening/closing may still be
        # carrying one out: movement toward it is ours for COMMAND_GRACE or
        # until the cover reaches it, and the cover is checked again after
        # that (see _recheck).
        self._superseded: dict[str, list[tuple[datetime, int]]] = {}
        self._rechecks: dict[str, CALLBACK_TYPE] = {}
        # Covers whose current movement was started by us; cleared on settle.
        self._owned: set[str] = set()
        # Covers commanded (at _last_sent) whose movement is not observed yet.
        self._awaiting: set[str] = set()
        # Covers without a settled position at start, reconciled when they
        # report one.
        self._unreconciled: set[str] = set()
        # Covers moving, not by us, with no settled baseline to compare with
        # (e.g. moving at start): checked for a manual move when they settle.
        self._unowned_moving: set[str] = set()
        # Goal a cover moving at start was last sent before the restart: arriving
        # there completes our own command, not a manual move.
        self._inflight: dict[str, int] = {}
        # Goal each cover was last sent (0/100 for open/close-only covers), for
        # manual detection. Reset when the whole group is commanded; until then
        # it may differ from last_commanded, which stays the group baseline
        # (e.g. one cover reconciled on start, the others left within min_delta).
        self._commanded: dict[str, int] = {}

        # Derived state
        self.decision: Decision | None = None
        self.next_action: Prediction | None = None
        self.next_evaluation: datetime | None = None
        self.last_trigger: str | None = None
        self.last_override_event: str | None = None

        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        self._checkers: dict[str, Any] = {}
        self._our_contexts: deque[str] = deque(maxlen=64)
        self._listeners: list[CALLBACK_TYPE] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._unsub_timer: CALLBACK_TYPE | None = None
        self._template_info: TrackTemplateResultInfo | None = None
        # Last position of each cover while it was not moving.
        self._settled: dict[str, int] = {}
        self._started = False

    # ------------------------------------------------------------------ setup

    async def async_setup(self) -> None:
        """Load state, compile conditions and start listening."""
        inflight_before: dict[str, int] = {}
        if stored := await self._store.async_load():
            self.enabled = stored.get("enabled", True)
            self.sun_enabled = stored.get("sun_enabled", True)
            self.last_commanded = stored.get("last_commanded")
            if prev := stored.get("previously_active"):
                self._prev_active = frozenset(prev)
            if ov := stored.get("override"):
                try:
                    self.override = Override.from_dict(ov)
                except (KeyError, ValueError):
                    LOGGER.warning("Discarding invalid stored override: %s", ov)
            self._pending = {
                c: int(t) for c, t in (stored.get("pending") or {}).items() if c in self.covers
            }
            self._commanded = {
                c: int(t) for c, t in (stored.get("commanded") or {}).items() if c in self.covers
            }
            inflight_before = {
                c: int(t) for c, t in (stored.get("inflight") or {}).items() if c in self.covers
            }
            # Covers added to the group since the last run still need the target.
            known = set(stored.get("covers") or self.covers)
            manual = self.override is not None and self.override.source is OverrideSource.MANUAL
            if self.last_commanded is not None and not manual:
                for cover in self.covers:
                    if cover not in known:
                        self._pending[cover] = self.last_commanded

        for cover in self.covers:
            state = self.hass.states.get(cover)
            if state is None:
                continue
            if state.state in MOVING_STATES:
                # Nothing is sent before setup, so this movement is not ours,
                # unless it is still completing a command sent before a reload.
                self._unowned_moving.add(cover)
                if (goal := inflight_before.get(cover)) is not None:
                    # We had started this movement and it had not arrived yet.
                    self._inflight[cover] = goal
            elif (pos := cover_position(state)) is not None:
                self._settled[cover] = pos

        tracked: set[str] = set()
        templates: list[Template] = []
        for sub_id, sub in self.entry.subentries.items():
            if not (conds := sub.data.get(CONF_CONDITIONS)):
                continue
            try:
                # Validate a deep copy: the subentry data must stay raw and
                # JSON-serialisable (no timedelta for `for:`, no Template
                # objects), or HA can no longer save any config entry.
                validated = await condition.async_validate_conditions_config(
                    self.hass, cv.CONDITIONS_SCHEMA(copy.deepcopy(list(conds)))
                )
                self._checkers[sub_id] = await condition.async_conditions_from_config(
                    self.hass, validated, LOGGER, f"{self.entry.title}: {sub.title}"
                )
            except (HomeAssistantError, vol.Invalid) as err:
                LOGGER.error(
                    "Invalid conditions in '%s' of '%s': %s; treating as not met",
                    sub.title,
                    self.entry.title,
                    err,
                )
                continue
            for cond in validated:
                tracked |= condition.async_extract_entities(cond)
                templates.extend(_find_templates(cond))

        tracked.discard("")
        if tracked:
            self._unsubs.append(
                async_track_state_change_event(
                    self.hass, sorted(tracked), self._condition_entity_changed
                )
            )
        if self.covers:
            self._unsubs.append(
                async_track_state_change_event(self.hass, self.covers, self._cover_changed)
            )

        if templates:
            # Entities referenced inside templates are not returned by
            # async_extract_entities, so track the templates themselves.
            self._template_info = async_track_template_result(
                self.hass,
                [TrackTemplate(tpl, None) for tpl in templates],
                self._template_changed,
            )

        if self.hass.is_running:
            self._started = True
            self.evaluate("setup", reconcile=True)
        else:
            self.evaluate("setup")

            @callback
            def _on_started(_: Event) -> None:
                # A fired one-time listener is already gone; cancelling it on unload logs an error.
                self._unsubs.remove(unsub_started)
                self._started = True
                self.evaluate("home_assistant_started", reconcile=True)

            unsub_started = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, _on_started
            )
            self._unsubs.append(unsub_started)

    async def async_unload(self) -> None:
        """Stop listening and persist state."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._template_info is not None:
            self._template_info.async_remove()
            self._template_info = None
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None
        for cancel in self._rechecks.values():
            cancel()
        self._rechecks.clear()
        for checker in self._checkers.values():
            if unload := getattr(checker, "async_unload", None):
                unload()
        self._checkers.clear()
        await self._store.async_save(self._data_to_save())

    @callback
    def _data_to_save(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "sun_enabled": self.sun_enabled,
            "last_commanded": self.last_commanded,
            "override": self.override.as_dict() if self.override else None,
            "previously_active": sorted(self._prev_active)
            if self._prev_active is not None
            else None,
            "pending": dict(self._pending),
            "commanded": dict(self._commanded),
            "inflight": self._inflight_goals(),
            "covers": list(self.covers),
        }

    def _inflight_goals(self) -> dict[str, int]:
        """Goal of each movement we started that has not settled yet.

        Persisted so that, after a reload, arriving there is recognised as our
        own command finishing (even through several reloads).
        """
        goals = dict(self._inflight)  # carried over, still moving
        for cover in self._owned:
            if (target := self._pending.get(cover)) is not None:
                goals[cover] = self._commanded.get(cover, target)
        return goals

    @callback
    def _save(self) -> None:
        self._store.async_delay_save(self._data_to_save, 2)

    # ------------------------------------------------------------- listeners

    @callback
    def async_add_listener(self, update: CALLBACK_TYPE) -> CALLBACK_TYPE:
        """Register an entity update callback."""
        self._listeners.append(update)

        @callback
        def remove() -> None:
            self._listeners.remove(update)

        return remove

    @callback
    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    # ------------------------------------------------------------- evaluate

    @callback
    def _check_conditions(self) -> dict[str, bool]:
        results: dict[str, bool] = {}
        for sub_id, checker in self._checkers.items():
            try:
                results[sub_id] = bool(checker(None))
            except Exception:
                LOGGER.exception("Error evaluating conditions of %s", sub_id)
                results[sub_id] = False
        return results

    def _inputs(self) -> Inputs:
        return Inputs(
            enabled=self.enabled,
            sun_enabled=self.sun_enabled,
            override=self.override,
            conditions=self._check_conditions(),
            previously_active=self._prev_active,
        )

    @callback
    def evaluate(
        self, trigger: str, *, apply: bool = True, force: bool = False, reconcile: bool = False
    ) -> None:
        """Re-evaluate, drive the covers and schedule the next evaluation.

        With ``reconcile`` (on start), covers found away from the target are
        driven even if the stored last command already equals the target.
        """
        now = dt_util.now()
        inputs = self._inputs()
        decision = evaluate(self.config, inputs, now, self.sun, self.tz)
        self.last_trigger = trigger

        if decision.override_expired and self.override is not None:
            LOGGER.debug("%s: override expired", self.entry.title)
            self.last_override_event = f"Override expired at {now.isoformat()}"
            self.override = None
        if decision.reset_override_by is not None and self.override is not None:
            LOGGER.debug(
                "%s: override reset by rule %s",
                self.entry.title,
                decision.reset_override_by.name,
            )
            self.last_override_event = (
                f"Override cleared by rule '{decision.reset_override_by.name}' at {now.isoformat()}"
            )
            self.override = None
        self._prev_active = decision.active_rule_ids
        self.decision = decision

        if apply and self._started:
            self._apply(decision, force=force, reconcile=reconcile)

        baseline = (
            decision.position
            if decision.source is Source.OVERRIDE or self.last_commanded is None
            else self.last_commanded
        )
        self.next_action = predict(
            self.config,
            replace(inputs, override=self.override),
            now,
            self.sun,
            self.tz,
            decision,
            baseline,
        )
        self._schedule(now)
        self._save()
        self._notify()

    @callback
    def _schedule(self, now: datetime) -> None:
        if self._unsub_timer:
            self._unsub_timer()
        candidates = [now + self.update_interval]
        if self.next_action is not None:
            candidates.append(self.next_action.time)
        if self.override is not None and self.override.expires is not None:
            candidates.append(self.override.expires)
        if (boundary := next_boundary(self.config, now, self.sun, self.tz)) is not None:
            candidates.append(boundary)
        when = max(min(candidates), now + timedelta(seconds=1)) + timedelta(seconds=1)
        self.next_evaluation = when
        self._unsub_timer = async_track_point_in_utc_time(
            self.hass, self._timer_fired, dt_util.as_utc(when)
        )

    @callback
    def _timer_fired(self, _now: datetime) -> None:
        self._unsub_timer = None
        self.evaluate("schedule")

    @callback
    def _condition_entity_changed(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        if (
            old is not None
            and new is not None
            and old.state == new.state
            and old.attributes == new.attributes
        ):
            return
        self.evaluate(f"state change: {event.data['entity_id']}")

    @callback
    def _template_changed(self, event: Event | None, updates: list[Any]) -> None:
        if event is not None:  # None on the initial render
            self.evaluate(f"template change: {event.data.get('entity_id')}")

    # ----------------------------------------------------------------- apply

    @callback
    def _apply(self, decision: Decision, *, force: bool, reconcile: bool = False) -> None:
        target = decision.position
        if target is None:  # disabled: stop driving the covers
            self._pending.clear()
            return
        if (
            decision.source is Source.OVERRIDE
            and decision.override is not None
            and decision.override.source is OverrideSource.MANUAL
        ):
            # Someone took over: leave every cover where it is.
            self.last_commanded = target
            self._pending.clear()
            self._commanded.clear()
            return
        if force or is_move(self.config, self.last_commanded, target):
            LOGGER.debug("%s: target %s%% (%s)", self.entry.title, target, decision.reason)
            self.last_commanded = target
            self._pending = dict.fromkeys(self.covers, target)
            self._attempts.clear()
            # Covers we are moving still head to their goal until retargeted.
            self._commanded = {c: g for c, g in self._commanded.items() if c in self._owned}
        elif reconcile:
            self._queue_misplaced(target, self.covers)
        self._drive_pending()

    @callback
    def _queue_misplaced(self, target: int, covers: list[str]) -> None:
        """Queue settled covers that are not at the target.

        ``last_commanded`` is restored from storage, so it can equal the target
        while a cover sits elsewhere (moved while HA was down, or a command
        lost on restart). Covers that are moving, or within ``min_delta`` of
        the target (deliberately left alone), are not touched. Covers that are
        moving or have no position yet are checked when they first settle.
        """
        for entity_id in covers:
            self._unreconciled.discard(entity_id)
            if entity_id in self._pending:
                continue
            state = self.hass.states.get(entity_id)
            if state is not None and state.state in MOVING_STATES:
                # Not ours (nothing pending): checked when it settles.
                self._unreconciled.add(entity_id)
                continue
            if (current := cover_position(state)) is None:
                self._unreconciled.add(entity_id)
                continue
            features = int(state.attributes.get(ATTR_SUPPORTED_FEATURES, 0))
            positionable = bool(features & CoverEntityFeature.SET_POSITION)
            goal = target if positionable else (100 if target >= 50 else 0)
            if abs(current - goal) > DELIVERY_TOLERANCE and is_move(self.config, current, goal):
                LOGGER.debug(
                    "%s: %s is at %s%%, not %s%%; driving it",
                    self.entry.title,
                    entity_id,
                    current,
                    goal,
                )
                self._pending[entity_id] = target

    @callback
    def _drive_pending(self) -> None:
        """Send the target to covers that have not reached it yet.

        Covers that were unavailable, failed to move or were added to the group
        are retried (after the travel grace period, at most MAX_ATTEMPTS times).
        """
        now = dt_util.utcnow()
        for entity_id, target in list(self._pending.items()):
            # A command can update a cover's state synchronously, re-entering
            # this method via _cover_changed and changing _pending meanwhile.
            if self._pending.get(entity_id) != target:
                continue
            state = self.hass.states.get(entity_id)
            if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                continue
            features = int(state.attributes.get(ATTR_SUPPORTED_FEATURES, 0))
            positionable = bool(features & CoverEntityFeature.SET_POSITION)
            goal = target if positionable else (100 if target >= 50 else 0)
            current = cover_position(state)
            moving = state.state in MOVING_STATES
            if (
                not moving
                and current is not None
                and abs(current - goal) <= DELIVERY_TOLERANCE
                # A cover that never reports opening/closing looks settled at
                # its start position until it reports its first move.
                and not self._sent_elsewhere(entity_id, goal, now)
            ):
                self._pending.pop(entity_id, None)
                self._commanded[entity_id] = goal
                self._attempts.pop(entity_id, None)
                self._owned.discard(entity_id)
                continue
            last, count = self._attempts.get(entity_id, (None, 0))
            if moving:
                # Re-target mid-travel only if we started this movement: never
                # interrupt someone moving the cover, and retries wait until
                # the cover has stopped. Settling drives pending targets again.
                if count or entity_id not in self._owned:
                    continue
            if last is not None and now - last < timedelta(seconds=COMMAND_GRACE):
                continue
            if count >= MAX_ATTEMPTS:
                if count == MAX_ATTEMPTS:
                    LOGGER.warning(
                        "%s: %s did not reach %s%% after %s attempts; giving up",
                        self.entry.title,
                        entity_id,
                        goal,
                        count,
                    )
                    self._attempts[entity_id] = (now, count + 1)
                continue
            self._attempts[entity_id] = (now, count + 1)
            if self._sent_elsewhere(entity_id, goal, now) and (
                current is None or abs(current - self._sent_goal[entity_id]) > DELIVERY_TOLERANCE
            ):
                # Replacing a command the cover has not finished.
                self._superseded[entity_id] = [
                    *self._replaced(entity_id, now),
                    (self._last_sent[entity_id], self._sent_goal[entity_id]),
                ]
                self._schedule_recheck(entity_id)
            previous_sent_goal = self._sent_goal.get(entity_id)
            self._last_sent[entity_id] = now
            self._sent_goal[entity_id] = goal
            previous_goal = self._commanded.get(entity_id)
            self._commanded[entity_id] = goal
            self._awaiting.add(entity_id)
            context = Context()
            self._our_contexts.append(context.id)
            if positionable:
                service = "set_cover_position"
                data: dict[str, Any] = {ATTR_ENTITY_ID: entity_id, ATTR_POSITION: target}
            else:
                service = "open_cover" if goal else "close_cover"
                data = {ATTR_ENTITY_ID: entity_id}
            LOGGER.debug("%s: %s %s -> %s", self.entry.title, service, entity_id, goal)
            self.hass.async_create_task(
                self._async_call(service, data, context, now, previous_goal, previous_sent_goal),
                f"{DOMAIN} move {entity_id}",
            )

    async def _async_call(
        self,
        service: str,
        data: dict[str, Any],
        context: Context,
        sent: datetime,
        previous_goal: int | None,
        previous_sent_goal: int | None,
    ) -> None:
        entity_id = data[ATTR_ENTITY_ID]
        try:
            await self.hass.services.async_call(
                "cover", service, data, blocking=True, context=context
            )
        except Exception as err:  # any failure means no movement of ours
            if isinstance(err, HomeAssistantError):
                LOGGER.warning("Failed to move %s: %s", entity_id, err)
            else:
                LOGGER.exception("Unexpected error moving %s", entity_id)
            # Drop the claim, unless a newer command has replaced it meanwhile.
            # The cover keeps heading to the goal it had before this command.
            if self._last_sent.get(entity_id) == sent:
                self._awaiting.discard(entity_id)
                if previous_sent_goal is None:
                    self._sent_goal.pop(entity_id, None)
                else:
                    self._sent_goal[entity_id] = previous_sent_goal
                if previous_goal is None:
                    self._commanded.pop(entity_id, None)
                else:
                    self._commanded[entity_id] = previous_goal

    def _sent_elsewhere(self, entity_id: str, goal: int, now: datetime) -> bool:
        """Whether our latest command, still recent, sent the cover to another goal."""
        sent = self._last_sent.get(entity_id)
        other = self._sent_goal.get(entity_id)
        return (
            sent is not None
            and other is not None
            and now - sent < timedelta(seconds=COMMAND_GRACE)
            and abs(other - goal) > DELIVERY_TOLERANCE
        )

    def _replaced(self, entity_id: str, now: datetime) -> list[tuple[datetime, int]]:
        """Replaced commands to a cover that it may still be carrying out."""
        cutoff = now - timedelta(seconds=COMMAND_GRACE)
        replaced = [r for r in self._superseded.get(entity_id, ()) if r[0] > cutoff]
        if replaced:
            self._superseded[entity_id] = replaced
        else:
            self._superseded.pop(entity_id, None)
        return replaced

    @callback
    def _schedule_recheck(self, entity_id: str) -> None:
        if cancel := self._rechecks.pop(entity_id, None):
            cancel()

        @callback
        def _fired(_now: datetime) -> None:
            self._rechecks.pop(entity_id, None)
            self._recheck(entity_id)

        self._rechecks[entity_id] = async_call_later(
            self.hass, timedelta(seconds=COMMAND_GRACE + 1), _fired
        )

    @callback
    def _recheck(self, entity_id: str) -> None:
        """Drive again a cover that finished a replaced command instead of ours.

        Covers that never report opening/closing give no sign of when they
        stop, so this runs once, when the replaced command would be done.
        """
        d = self.decision
        target = self.last_commanded
        if (
            not self._started
            or target is None
            or d is None
            or d.position is None
            or (
                d.source is Source.OVERRIDE
                and d.override is not None
                and d.override.source is OverrideSource.MANUAL
            )
            or (state := self.hass.states.get(entity_id)) is None
            or state.state in MOVING_STATES
            or (position := cover_position(state)) is None
        ):
            return
        features = int(state.attributes.get(ATTR_SUPPORTED_FEATURES, 0))
        positionable = bool(features & CoverEntityFeature.SET_POSITION)
        goal = target if positionable else (100 if target >= 50 else 0)
        sent_goal = self._sent_goal.get(entity_id)
        if (
            abs(position - goal) <= DELIVERY_TOLERANCE
            or sent_goal is None
            or abs(sent_goal - goal) > DELIVERY_TOLERANCE  # since sent elsewhere
        ):
            return
        LOGGER.debug(
            "%s: %s is at %s%%, not %s%%, after a replaced command; driving it again",
            self.entry.title,
            entity_id,
            position,
            goal,
        )
        self._pending[entity_id] = target
        self._drive_pending()

    def _is_our_context(self, ctx: Context) -> bool:
        """Whether a state change was caused (directly or not) by our command."""
        return ctx.id in self._our_contexts or (
            ctx.parent_id is not None and ctx.parent_id in self._our_contexts
        )

    # ------------------------------------------------------- manual detection

    def _is_ours(self, entity_id: str, new: State, position: int, previous: int | None) -> bool:
        if self._is_our_context(new.context):
            return True
        target = self._commanded.get(entity_id)
        if target is None:
            target = self.last_commanded
            if self.override is not None and self.override.source is OverrideSource.SERVICE:
                target = self.override.position
        if target is None:
            return False
        if abs(position - target) <= self.tolerance:
            return True
        # Intermediate positions reported while travelling toward the target.
        # A move that stops short and settles away from the target is treated
        # as manual on purpose: usually someone pressed stop, and retrying
        # would undo that.
        now = dt_util.utcnow()
        grace = timedelta(seconds=COMMAND_GRACE)
        if previous is None:
            return False
        sent = self._last_sent.get(entity_id)
        if (
            sent is not None
            and now - sent < grace
            and abs(position - target) < abs(previous - target)
        ):
            return True
        # Still carrying out a command we replaced before it finished.
        return any(
            abs(position - goal) < abs(previous - goal)
            for _, goal in self._replaced(entity_id, now)
        )

    @callback
    def _cover_changed(self, event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        old, new = event.data["old_state"], event.data["new_state"]
        self._notify()  # cover positions are exposed as attributes
        if new is None:
            return
        if new.state in MOVING_STATES:
            # Own the movement only if we observably caused it.
            awaited = entity_id in self._awaiting
            self._awaiting.discard(entity_id)
            sent = self._last_sent.get(entity_id)
            if (
                awaited and sent is not None and dt_util.utcnow() - sent <= OWNERSHIP_WINDOW
            ) or self._is_our_context(new.context):
                self._owned.add(entity_id)
            elif entity_id not in self._owned and entity_id not in self._settled:
                self._unowned_moving.add(entity_id)
            return
        if new.state == STATE_UNAVAILABLE:
            return  # connection blip: keep ownership until the cover reports again
        # Stopped (with or without a known position): any movement has ended.
        self._owned.discard(entity_id)
        position = cover_position(new)
        if position is None:
            # 'unknown' may precede the movement of a command just sent; that
            # claim stays bounded by OWNERSHIP_WINDOW.
            return
        self._awaiting.discard(entity_id)
        # Compare with the last *settled* position: some covers report their
        # final position while still opening/closing.
        baseline = self._settled.get(entity_id)
        self._settled[entity_id] = position
        # A movement we did not start, on a cover without a baseline.
        unowned_move = entity_id in self._unowned_moving
        self._unowned_moving.discard(entity_id)
        inflight = self._inflight.pop(entity_id, None)
        if inflight is not None and abs(position - inflight) <= self.tolerance:
            unowned_move = False  # finished a command sent before a reload

        if (
            old is not None
            # Coming back online is not a manual change, unless the cover was
            # moving (not by us) before it went unavailable/unknown.
            and (unowned_move or old.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN))
            and ((baseline is not None and position != baseline) or unowned_move)
            and self.detect_manual
            and self.enabled
            and not self._is_ours(entity_id, new, position, cover_position(old))
        ):
            user = f" by user {new.context.user_id}" if new.context.user_id else ""
            LOGGER.info(
                "%s: manual change of %s to %s%%%s detected",
                self.entry.title,
                entity_id,
                position,
                user,
            )
            if not self.set_override(
                position, source=OverrideSource.MANUAL, note=f"{entity_id} moved{user}"
            ):
                # A higher-priority override holds: put the covers back.
                self.evaluate("manual change outranked by override", force=True)
            self._unreconciled.discard(entity_id)
            return

        # A replaced goal the cover has reached or moved past: a later move
        # toward it is someone else's.
        if replaced := self._replaced(entity_id, dt_util.utcnow()):
            previous = cover_position(old) if old is not None else None
            low, high = sorted((position, position if previous is None else previous))
            self._superseded[entity_id] = [
                r
                for r in replaced
                if abs(position - r[1]) > DELIVERY_TOLERANCE and not low <= r[1] <= high
            ]

        # First position of a cover that had none when we started.
        if entity_id in self._unreconciled and self._started:
            self._reconcile_late(entity_id)

        # Settled, came back online, or moved by us: deliver anything pending
        # (e.g. a target that changed while the cover was moving).
        if self._pending and self._started:
            self._drive_pending()

    @callback
    def _reconcile_late(self, entity_id: str) -> None:
        """Reconcile a cover that had no position when we started."""
        d = self.decision
        if d is None or d.position is None:
            self._unreconciled.discard(entity_id)
            return
        if (
            d.source is Source.OVERRIDE
            and d.override is not None
            and d.override.source is OverrideSource.MANUAL
        ):
            self._unreconciled.discard(entity_id)
            return
        self._queue_misplaced(d.position, [entity_id])

    # ------------------------------------------------------------- overrides

    @callback
    def set_override(
        self,
        position: int,
        *,
        source: OverrideSource = OverrideSource.SERVICE,
        duration: timedelta | None = None,
        priority: int | None = None,
        note: str | None = None,
        force: bool = False,
    ) -> bool:
        """Set an override and re-evaluate.

        Like importance in node-red-contrib-sun-position, an override with a
        lower priority than the active one is ignored unless forced. Returns
        whether the override was set.
        """
        now = dt_util.now()
        position = max(0, min(100, int(position)))
        priority = self.manual_priority if priority is None else int(priority)
        active = self._active_override(now)
        if (
            active is not None
            and priority < active.priority
            and not force
            # A new manual move always supersedes an earlier manual move.
            and not (source is OverrideSource.MANUAL and active.source is OverrideSource.MANUAL)
        ):
            LOGGER.info(
                "%s: %s override to %s%% ignored: priority %s is below the active override's %s",
                self.entry.title,
                source.value,
                position,
                priority,
                active.priority,
            )
            self.last_override_event = (
                f"{source.value.capitalize()} override to {position}% (priority {priority}) "
                f"ignored at {now.isoformat()}: active override has priority {active.priority}"
            )
            self._notify()
            return False
        duration = self.override_duration if duration is None else duration
        self.override = Override(
            position=position,
            source=source,
            priority=priority,
            started=now,
            expires=now + duration if duration.total_seconds() > 0 else None,
            note=note,
        )
        self.last_override_event = f"Override set at {now.isoformat()}"
        self.evaluate(f"override ({source.value})", force=source is OverrideSource.SERVICE)
        return True

    def _active_override(self, now: datetime) -> Override | None:
        """The current override, unless it has expired."""
        o = self.override
        if o is None or (o.expires is not None and o.expires <= now):
            return None
        return o

    @callback
    def clear_override(self, priority: int | None = None) -> bool:
        """Clear the override and return to automatic control.

        With a priority, only an override of that priority or lower is cleared.
        Returns whether an override was cleared.
        """
        if self.override is None:
            return False
        if priority is not None and priority < self.override.priority:
            now = dt_util.now()
            LOGGER.info(
                "%s: clear ignored: priority %s is below the active override's %s",
                self.entry.title,
                priority,
                self.override.priority,
            )
            self.last_override_event = (
                f"Clear (priority {priority}) ignored at {now.isoformat()}: "
                f"active override has priority {self.override.priority}"
            )
            self._notify()
            return False
        self.override = None
        self.last_override_event = f"Override cleared at {dt_util.now().isoformat()}"
        self.evaluate("override cleared", force=True)
        return True

    @callback
    def set_enabled(self, enabled: bool) -> None:
        """Enable or disable automatic control."""
        self.enabled = enabled
        self.evaluate("automation enabled" if enabled else "automation disabled", force=enabled)

    @callback
    def set_sun_enabled(self, enabled: bool) -> None:
        """Enable or disable sun control."""
        self.sun_enabled = enabled
        self.evaluate("sun control enabled" if enabled else "sun control disabled")

    # ------------------------------------------------------------ reporting

    def cover_positions(self) -> dict[str, int | None]:
        """Current position of every controlled cover."""
        return {c: cover_position(self.hass.states.get(c)) for c in self.covers}

    def status_attributes(self) -> dict[str, Any]:
        """Full explanation of the current state."""
        d = self.decision
        if d is None:
            return {}
        return {
            "reason": d.reason,
            "target_position": d.position,
            "last_commanded_position": self.last_commanded,
            "cover_positions": self.cover_positions(),
            "rule": d.rule.name if d.rule else None,
            "oversteer": d.oversteer.name if d.oversteer else None,
            "override": d.override.as_dict() if d.override else None,
            "limits": list(d.limits),
            "sun": d.sun.as_dict(),
            "sun_mode": self.config.sun_mode.value,
            "rules": [s.as_dict() for s in d.rules],
            "evaluated_at": d.time.isoformat(),
            "trigger": self.last_trigger,
            "last_override_event": self.last_override_event,
            "next_evaluation": self.next_evaluation.isoformat() if self.next_evaluation else None,
        }

    def next_action_attributes(self) -> dict[str, Any]:
        """Details of the predicted next movement."""
        if (p := self.next_action) is None:
            return {"position": None, "reason": "No movement is scheduled"}
        return {
            "position": p.decision.position,
            "source": p.decision.source.value,
            "reason": p.decision.reason,
            "rule": p.decision.rule.name if p.decision.rule else None,
            "assumption": "conditions keep their current state",
        }

    def next_action_text(self) -> str:
        """One line summary of the next action."""
        if (p := self.next_action) is None:
            return "No movement scheduled"
        when = p.time.astimezone(self.tz)
        day = "" if when.date() == dt_util.now().date() else when.strftime("%a ")
        return f"{p.decision.position}% at {day}{when:%H:%M} — {p.decision.reason}"[:255]
