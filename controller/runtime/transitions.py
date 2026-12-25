"""Single entry point for every controller mode transition. All mode changes
route through request_transition; transition *kind* sets priority. Correctness
is defined by the transition characterization suite and the mode/loop goldens.

kind semantics:
  - "natural": the post-cycle progression. Flushes deferred writes, re-reads the
    latest control to see whether a higher-priority transition already landed
    this cycle; if so (control already 'updated') it YIELDS (no-op) so the safety
    trip survives. Otherwise it sets mode, resolves
    primary_setpoint = (setpoint if to_mode=="Hold" else 0), sets updated=True,
    and writes. Returns the fresh control.
  - "safety" / "terminal": AUTHORITATIVE. Always applies, in place on `control`:
    push display (if given), set mode, if reignite_from: reigniteretries -= 1 and
    reignitelaststate = reignite_from, updated=True, write, send notify (if
    given). Authoritative kinds never touch primary_setpoint.

Raises TransitionError if to_mode is not in the source mode's ALLOWED_EXITS.
A mode absent from ALLOWED_EXITS skips the legality check entirely (a no-op
passthrough).
"""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Optional

from common.modes import Mode, StatusState
from common.sear import sear_active, sear_shutdown
from controller.runtime.logic.safety import SafetyVerdict, evaluate_flameout, over_max_temp

_UNSET = object()


class TransitionKind(StrEnum):
    NATURAL = "natural"
    SAFETY = "safety"
    TERMINAL = "terminal"


def should_keep_power_on(mode, status):
    """The one mode x status coupling: a Monitor-mode error keeps the OEM
    controller powered on; every other terminal condition powers off."""
    return status == StatusState.MONITOR and mode == Mode.ERROR


# The status-transition table: control["status"] is a second state axis,
# orthogonal to Mode, with its own (small) set of driving edges. Unlike
# ALLOWED_EXITS this is NOT an enforced legality gate (status has no
# _check_legal equivalent) -- it is a single inspectable definition of what
# drives each status change, snapshot-tested (test_status_transitions.py) so
# it cannot silently drift from the real write sites in
# controller/runtime/controller.py and controller/runtime/modes/base.py.
STATUS_TRANSITIONS = (
    {
        "from": "UNSET / any (not MONITOR, mode != Error)",
        "to": StatusState.ACTIVE,
        "trigger": "an update lands while operating",
    },
    {
        "from": "any",
        "to": StatusState.MONITOR,
        "trigger": "Monitor mode dispatched",
    },
    {
        "from": "ACTIVE / MONITOR",
        "to": StatusState.INACTIVE,
        "trigger": "Stop or Error cleanup",
    },
    {
        "from": "MONITOR",
        "to": StatusState.MONITOR,
        "trigger": "persists through an Error (enables should_keep_power_on)",
    },
)


# The explicit mode-transition graph: every legal `from -> {to, ...}` edge
# request_transition may perform, cross-checked against the characterization
# suite (see the committed-snapshot tests in
# tests/unit/runtime/test_request_transition.py). `to` targets for the cycling
# modes are data-driven (control['next_mode']), so a mode's set is the UNION of
# its universal safety/switch-off targets (Error/Reignite/Stop) and every mode
# it can legally advance into.
#
# Terminal pseudo-states Stop and Error are intentionally OMITTED (not listed):
# they never initiate a transition, and a post-trip `natural` next_mode call
# momentarily reads mode=="Error"/"Stop" before yielding -- leaving them
# unlisted makes _check_legal a no-op for that spurious source so the yield is
# unaffected.
ALLOWED_EXITS: dict[Mode, set[Mode]] = {
    Mode.PRIME: {Mode.STARTUP, Mode.STOP, Mode.ERROR},
    Mode.STARTUP: {Mode.PRIME, Mode.SMOKE, Mode.HOLD, Mode.MONITOR, Mode.STOP, Mode.ERROR, Mode.REIGNITE},
    Mode.SMOKE: {Mode.HOLD, Mode.MONITOR, Mode.SHUTDOWN, Mode.STOP, Mode.ERROR, Mode.REIGNITE},
    Mode.HOLD: {Mode.HOLD, Mode.SMOKE, Mode.MONITOR, Mode.SHUTDOWN, Mode.STOP, Mode.ERROR, Mode.REIGNITE},
    Mode.REIGNITE: {Mode.SMOKE, Mode.HOLD, Mode.STARTUP, Mode.STOP, Mode.ERROR},
    Mode.SHUTDOWN: {Mode.STOP, Mode.ERROR},
    Mode.MONITOR: {Mode.STOP, Mode.ERROR},
    Mode.MANUAL: {Mode.STOP, Mode.ERROR},
    Mode.RECIPE: {Mode.RECIPE, Mode.SMOKE, Mode.HOLD, Mode.STOP, Mode.ERROR, Mode.REIGNITE},
}


class TransitionError(RuntimeError):
    pass


def _check_legal(from_mode, to_mode):
    exits = ALLOWED_EXITS.get(from_mode)
    if exits is not None and to_mode not in exits:
        raise TransitionError(f"illegal transition {from_mode} -> {to_mode}")


def request_transition(
    ctx,
    control,
    to_mode,
    *,
    kind,
    setpoint=_UNSET,
    reignite_from=None,
    notify=None,
    display=None,
    temperature_trip=None,
):
    store = ctx.store

    if kind == TransitionKind.NATURAL:
        # Natural (post-cycle) progressions carry NO display push and NO
        # notification -- only mode/setpoint/updated + the write. This is
        # faithful to the legacy next_mode(), which never touched display or
        # notify, and it is correct by design: display_commands pushes are for
        # transient OVERLAYS tied to specific events (safety trips push
        # ("text","ERROR")/("text","Re-Ignite"); terminal cleanup pushes
        # ("clear",None)). A normal mode change (Startup->Smoke, Smoke->Hold,
        # Reignite->last-state, ...) needs no overlay -- the display process
        # reflects it by polling the persisted control["mode"]/status. So the
        # `display`/`notify` params are intentionally ignored on this branch;
        # next_mode() (the only natural caller) never passes them.
        #
        # Yield to any higher-priority transition already requested this cycle.
        if ctx.last_clock_stamp is None:
            return control
        store.execute_control_writes(timer_now=ctx.last_clock_stamp)
        control = store.read_control()
        if control["updated"]:
            return control
        # Checked here rather than on entry, so the graph guards the write that
        # actually happens, against the mode that is actually current. A cycle
        # broken by an operator request arrives with the requested mode already
        # persisted and a stale `next_mode` in hand; rejecting that pairing on
        # entry raised out of the control loop over a progression the yield
        # above was about to discard.
        _check_legal(control.get("mode"), to_mode)
        control["mode"] = to_mode
        if setpoint is not _UNSET:
            control["primary_setpoint"] = setpoint if to_mode == Mode.HOLD else 0
        control["updated"] = True
        store.write_control_snapshot(control, origin="control")
        return control

    # authoritative: safety / terminal
    _check_legal(control.get("mode"), to_mode)
    if display is not None:
        store.display_commands().push(display)
    control["mode"] = to_mode
    if reignite_from is not None:
        control["safety"]["reigniteretries"] -= 1
        control["safety"]["reignitelaststate"] = reignite_from
    control["updated"] = True
    store.write_control_snapshot(control, origin="control")
    if notify is not None:
        if temperature_trip is None:
            ctx.notifications.send(notify)
        else:
            ctx.notifications.send(notify, temperature_trip=temperature_trip)
    return control


# ==========================================================================
# Declarative phased guard engine.
#
# The transition GUARDS live in data: {mode: {phase: [Edge, ...]}}. An engine
# (evaluate_phase) walks a mode's edges for a pipeline phase in priority order
# and fires the first whose guard predicate is True, routing it through
# request_transition. Guards MUST keep evaluating at their EXISTING pipeline
# phases:
#   - "pre_loop": the setup_safety point (after the first probe read, before the
#     work loop). Flameout here reads control['safety']['afterstarttemp'].
#   - "pre_act":  the in-loop SAFETY section, BEFORE any actuation (on_tick).
#     Max-temp + flameout here read the fresh in-loop `ptemp`.
# Moving a guard relative to actuation would change whether the auger/fan cycle
# on the trip tick (observable), so the wiring inserts evaluate_phase AT those
# two points only.
#
# GUARD PREDICATE SIGNATURE: predicates take (mode_obj, ctx, control, ptemp, now)
# -- mode_obj is needed because over_max_temp needs the mode's settings
# (mode_obj.settings) and the flameout wrap needs the mode name. The
# pre_loop/pre_act flameout split into *_setup (afterstarttemp) and *_inloop
# (ptemp) variants is required by live code -- setup_safety and check_safety read
# DIFFERENT temperatures (verified in smoke.py/hold.py).
# ==========================================================================


@dataclass(frozen=True)
class Edge:
    guard: Callable  # (mode_obj, ctx, control, ptemp, now) -> bool
    to: Mode
    kind: TransitionKind
    notify: str | None = None
    display: tuple | None = None
    reignite_from_self: bool = False


# GUARDS ({mode: {phase: [Edge, ...]}}; "*" applies to every mode) is defined
# below, after the guard predicates it references.


# ---- guard predicates (pure; no writes) ----


def flameout_error_setup(mode_obj, ctx, control, ptemp, now):
    # pre_loop flameout: reads the carried-over afterstarttemp (NOT ptemp).
    safety = control["safety"]
    return (
        evaluate_flameout(safety["afterstarttemp"], safety["startuptemp"], safety["reigniteretries"])
        is SafetyVerdict.ERROR
    )


def flameout_reignite_setup(mode_obj, ctx, control, ptemp, now):
    safety = control["safety"]
    return (
        evaluate_flameout(safety["afterstarttemp"], safety["startuptemp"], safety["reigniteretries"])
        is SafetyVerdict.REIGNITE
    )


def flameout_error_inloop(mode_obj, ctx, control, ptemp, now):
    # pre_act flameout: reads the fresh in-loop ptemp.
    safety = control["safety"]
    return evaluate_flameout(ptemp, safety["startuptemp"], safety["reigniteretries"]) is SafetyVerdict.ERROR


def flameout_reignite_inloop(mode_obj, ctx, control, ptemp, now):
    safety = control["safety"]
    return evaluate_flameout(ptemp, safety["startuptemp"], safety["reigniteretries"]) is SafetyVerdict.REIGNITE


def over_max_temp_guard(mode_obj, ctx, control, ptemp, now):
    if mode_obj.name == Mode.HOLD and sear_active(control):
        return ptemp >= sear_shutdown(mode_obj.settings)
    return over_max_temp(ptemp, mode_obj.settings["safety"])


def _flameout_edges(*, setup):
    """The Error/Reignite flameout edge pair for one phase. `setup` selects the
    pre_loop variant (reads afterstarttemp) vs the pre_act variant (reads ptemp);
    error is listed before reignite (matching the live if/elif order). Reignite
    decrements retries + records reignitelaststate=mode.name via
    reignite_from_self."""
    err_guard = flameout_error_setup if setup else flameout_error_inloop
    reig_guard = flameout_reignite_setup if setup else flameout_reignite_inloop
    return [
        Edge(err_guard, Mode.ERROR, TransitionKind.SAFETY, notify="Grill_Error_02", display=("text", "ERROR")),
        Edge(
            reig_guard,
            Mode.REIGNITE,
            TransitionKind.SAFETY,
            reignite_from_self=True,
            notify="Grill_Error_03",
            display=("text", "Re-Ignite"),
        ),
    ]


# {mode: {phase: [Edge, ...]}}; the "*" mode applies to every mode at that phase
# and is walked FIRST (see evaluate_phase), so the universal max-temp trip keeps
# priority over the mode-specific flameout -- matching the live pre_act order
# (base.py max-temp before check_safety).
#
# NOTE: the inner-loop switch-off -> Stop edge is deliberately NOT migrated
# here. It lives EARLIER in base.run (before the manual-override actuation
# block, not at the pre_act safety point) and is stateful (edge-detection on
# the previous switch reading), so a pure pre_act guard would both move it
# relative to actuation and drop the edge-detection. It stays as an inline
# request_transition call in base.run, like the bespoke recipe/startup writes,
# which also call request_transition directly rather than going through GUARDS.
GUARDS: dict[Mode | str, dict[str, list]] = {
    "*": {  # "*" is a wildcard applying to every mode, NOT a Mode value.
        "pre_act": [
            Edge(
                over_max_temp_guard,
                Mode.ERROR,
                TransitionKind.SAFETY,
                notify="Grill_Error_01",
                display=("text", "ERROR"),
            ),
        ],
    },
    Mode.SMOKE: {
        "pre_loop": _flameout_edges(setup=True),
        "pre_act": _flameout_edges(setup=False),
    },
    Mode.HOLD: {
        "pre_loop": _flameout_edges(setup=True),
        "pre_act": _flameout_edges(setup=False),
    },
}


def evaluate_phase(mode_obj, ctx, phase, now, ptemp) -> bool:
    """Walk the phase's edges in priority order; fire the first whose guard is
    True via request_transition and return True. No match -> return False (no
    write).

    PRIORITY: universal "*" edges are walked BEFORE the mode-specific edges. This
    preserves the live pre_act ordering, where the UNIVERSAL max-temp trip
    (base.py:511) is evaluated before the mode's check_safety flameout
    (base.py:520) -- so on a (pathological) tick that satisfies both, max-temp
    (Error/Grill_Error_01) still wins. Universal safety takes precedence."""
    control = mode_obj.control
    edges = GUARDS.get("*", {}).get(phase, []) + GUARDS.get(mode_obj.name, {}).get(phase, [])
    for edge in edges:
        if edge.guard(mode_obj, ctx, control, ptemp, now):
            temperature_trip = None
            if edge.guard is over_max_temp_guard:
                settings = mode_obj.settings
                limit = (
                    sear_shutdown(settings)
                    if mode_obj.name == Mode.HOLD and sear_active(control)
                    else settings["safety"]["maxtemp"]
                )
                temperature_trip = (ptemp, limit, settings["globals"]["units"])
            request_transition(
                ctx,
                control,
                edge.to,
                kind=edge.kind,
                notify=edge.notify,
                display=edge.display,
                reignite_from=mode_obj.name if edge.reignite_from_self else None,
                temperature_trip=temperature_trip,
            )
            return True
    return False
