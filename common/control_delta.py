"""
==============================================================================
 PiFire Control Deltas
==============================================================================

Description: The queued-control-write payload that states a writer's INTENT
  instead of the whole control snapshot it happened to read.

  This is a CROSS-PROCESS wire format. The web process (and the display
  process) build envelopes with control_delta(); the control process applies
  them in execute_control_writes(). Both ends are versioned, both ends are
  validated, and the wire shape is pinned by
  tests/unit/common/test_control_delta_envelope.py and
  tests/unit/datastore/test_sqlite_store_parity.py.
==============================================================================
"""

import copy
import logging
import math
from collections.abc import Mapping
from uuid import UUID

from common.clock_domain import ClockStamp
from common.modes import Mode, StatusState
from common.timer import default_timer, parse_timer, pause_timer, resume_timer, start_timer

CONTROL_DELTA_KEY = "__control_delta__"
CONTROL_DELTA_VERSION = 2

#: Top-level members an envelope may carry. A strict whitelist, not a minimum:
#: a key we do not recognise means the writer and this reader disagree about
#: the format, and applying the half we understand is worse than dropping it.
_ALLOWED_MEMBERS = frozenset({CONTROL_DELTA_KEY, "origin", "set", "delete", "ops"})

#: Members that may never appear in `set`. `timer` is a coupled value object
#: (state/checkpoint/remaining are one countdown) and `notify_data` is an array
#: whose elements need addressing;
#: sear is bound to the Hold that requested it, and cook_id is runtime-owned.
_SET_FORBIDDEN = frozenset({"timer", "notify_data", "cook_id", "sear"})

_CALIBRATION_ACTIONS = frozenset(("start", "pause", "resume", "stop", "reset-progress"))
_AMBIENT_SOURCES = frozenset(("measured", "manual", "weather", "configured"))

_OP_FIELDS = {
    "timer.clear": ("requested_wall_s", "target_runtime_id"),
    "timer.pause": ("requested_wall_s", "target_runtime_id"),
    "timer.start_or_resume": ("requested_wall_s", "target_runtime_id", "seconds"),
    "timer.start_with_options": ("requested_wall_s", "target_runtime_id", "seconds", "shutdown", "keep_warm"),
    "notify.set": ("label", "type", "fields"),
    "notify.delete": ("label", "type"),
    "notify.replace": ("entries",),
    "mpc_calibration.set": ("command",),
    "hold.set_setpoint": ("setpoint",),
    "hold.set_sear": ("enabled", "cook_id", "setpoint"),
}
CONTROL_DELTA_OPS = frozenset(_OP_FIELDS)


class ControlDeltaError(ValueError):
    """A malformed envelope raised while constructing a control delta."""


def validated_mpc_calibration_command(value):
    """Return a canonical, JSON-safe MPC calibration command or raise ControlDeltaError."""
    if not isinstance(value, Mapping):
        raise ControlDeltaError("MPC calibration command must be an object")
    required = {
        "action",
        "revision",
        "ambient_c",
        "ambient_source",
        "empty_grill_confirmed",
        "pellets_confirmed",
    }
    if set(value) != required:
        raise ControlDeltaError("MPC calibration command has invalid fields")
    action = value["action"]
    revision = value["revision"]
    ambient = value["ambient_c"]
    ambient_source = value["ambient_source"]
    if action not in _CALIBRATION_ACTIONS:
        raise ControlDeltaError("MPC calibration action is not recognized")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise ControlDeltaError("MPC calibration revision must be a positive integer")
    if isinstance(ambient, bool) or not isinstance(ambient, (int, float)) or not math.isfinite(ambient):
        raise ControlDeltaError("MPC calibration ambient temperature must be finite Celsius")
    if ambient_source not in _AMBIENT_SOURCES:
        raise ControlDeltaError("MPC calibration ambient source is not recognized")
    if value["empty_grill_confirmed"] is not True or value["pellets_confirmed"] is not True:
        raise ControlDeltaError("MPC calibration requires empty-grill and pellet confirmations")
    return {
        "action": action,
        "revision": revision,
        "ambient_c": float(ambient),
        "ambient_source": ambient_source,
        "empty_grill_confirmed": True,
        "pellets_confirmed": True,
    }


def control_delta(set_values=None, delete_paths=None, ops=None):
    """Build a validated delta envelope.

    :param set_values: members to assign (deep-merged). Presence is intent;
        absence is silence; None is a NULL VALUE, never a deletion.
    :param delete_paths: iterable of key paths to remove, e.g. [["recipe", "step_data"]].
        The only deletion channel there is.
    :param ops: ordered named operations, applied at drain time against live state.
    """
    envelope = {CONTROL_DELTA_KEY: CONTROL_DELTA_VERSION}
    if set_values:
        envelope["set"] = copy.deepcopy(dict(set_values))
    if delete_paths:
        envelope["delete"] = [list(path) for path in delete_paths]
    if ops:
        envelope["ops"] = [copy.deepcopy(dict(op)) for op in ops]
    validate_control_delta(envelope)
    return envelope


def is_control_delta(payload):
    """True when a payload declares a control-delta envelope of any version."""
    return isinstance(payload, Mapping) and CONTROL_DELTA_KEY in payload


def validate_control_delta(envelope):
    """Raise ControlDeltaError unless `envelope` is a well-formed current delta."""
    if not isinstance(envelope, Mapping):
        raise ControlDeltaError(f"delta must be a mapping, got {type(envelope).__name__}")
    unknown = sorted(set(envelope) - _ALLOWED_MEMBERS)
    if unknown:
        raise ControlDeltaError(f"unknown delta member(s): {', '.join(unknown)}")
    if envelope.get(CONTROL_DELTA_KEY) != CONTROL_DELTA_VERSION:
        raise ControlDeltaError(
            f"{CONTROL_DELTA_KEY} must be {CONTROL_DELTA_VERSION}, got {envelope.get(CONTROL_DELTA_KEY)!r}"
        )
    _validate_set(envelope.get("set"))
    _validate_delete(envelope.get("delete"))
    _validate_ops(envelope.get("ops"))


def _validate_set(set_values):
    if set_values is None:
        return
    if not isinstance(set_values, Mapping):
        raise ControlDeltaError(f"set must be a mapping, got {type(set_values).__name__}")
    forbidden = sorted(set(set_values) & _SET_FORBIDDEN)
    if forbidden:
        raise ControlDeltaError(f"set may not carry {', '.join(forbidden)}: these fields require live control state")


def _validate_delete(delete_paths):
    if delete_paths is None:
        return
    if not isinstance(delete_paths, list):
        raise ControlDeltaError(f"delete must be a list, got {type(delete_paths).__name__}")
    for path in delete_paths:
        if not isinstance(path, list) or not path or not all(isinstance(k, str) for k in path):
            raise ControlDeltaError(f"delete path must be a non-empty list of strings, got {path!r}")
        if path[0] == "sear":
            raise ControlDeltaError("delete may not carry sear: use hold.set_sear")
        if path[0] == "cook_id":
            raise ControlDeltaError("delete may not carry cook_id: cook identity is runtime-owned")


def _validate_ops(ops):
    if ops is None:
        return
    if not isinstance(ops, list):
        raise ControlDeltaError(f"ops must be a list, got {type(ops).__name__}")
    for op in ops:
        if not isinstance(op, Mapping) or "op" not in op:
            raise ControlDeltaError(f"each op must be a mapping with an 'op' key, got {op!r}")
        name = op["op"]
        if name not in _OP_FIELDS:
            raise ControlDeltaError(f"unknown op {name!r}; known: {', '.join(sorted(CONTROL_DELTA_OPS))}")
        missing = [f for f in _OP_FIELDS[name] if f not in op]
        if missing:
            raise ControlDeltaError(f"op {name!r} is missing field(s): {', '.join(missing)}")
        extra = sorted(set(op) - {"op"} - set(_OP_FIELDS[name]))
        if extra:
            raise ControlDeltaError(f"op {name!r} has unknown field(s): {', '.join(extra)}")
    _validate_op_types(ops)


def _validate_op_types(ops):
    for op in ops:
        name = op["op"]
        if name.startswith("timer."):
            requested = op["requested_wall_s"]
            if isinstance(requested, bool) or not isinstance(requested, (int, float)) or not math.isfinite(requested):
                raise ControlDeltaError("Timer request wall provenance must be finite")
            try:
                UUID(op["target_runtime_id"])
            except (ValueError, TypeError, AttributeError) as error:
                raise ControlDeltaError("Timer command requires a target runtime identity") from error
            seconds = op.get("seconds")
            if seconds is not None and (
                isinstance(seconds, bool)
                or not isinstance(seconds, (int, float))
                or not math.isfinite(seconds)
                or seconds < 0
            ):
                raise ControlDeltaError("Timer duration must be finite and nonnegative")
            if name == "timer.start_with_options" and (
                not isinstance(op["shutdown"], bool) or not isinstance(op["keep_warm"], bool)
            ):
                raise ControlDeltaError("Timer options must be booleans")
        if name == "notify.set" and not isinstance(op["fields"], Mapping):
            raise ControlDeltaError("notify.set 'fields' must be a mapping")
        if name == "notify.replace" and not isinstance(op["entries"], list):
            raise ControlDeltaError("notify.replace 'entries' must be a list")
        if name == "timer.start_with_options" and not (
            isinstance(op["seconds"], int) and not isinstance(op["seconds"], bool) and op["seconds"] > 0
        ):
            raise ControlDeltaError("timer.start_with_options 'seconds' must be an int greater than zero")
        if name == "mpc_calibration.set":
            validated_mpc_calibration_command(op["command"])
        if name == "hold.set_sear":
            if not isinstance(op["enabled"], bool):
                raise ControlDeltaError("hold.set_sear 'enabled' must be a boolean")
            if not op["enabled"]:
                continue
            if not isinstance(op["cook_id"], str) or not op["cook_id"].strip():
                raise ControlDeltaError("hold.set_sear requires a cook identity")
        if name in ("hold.set_setpoint", "hold.set_sear") and (
            isinstance(op["setpoint"], bool)
            or not isinstance(op["setpoint"], (int, float))
            or not math.isfinite(op["setpoint"])
        ):
            raise ControlDeltaError(f"{name} 'setpoint' must be a finite number")


#: The two keys a CLIENT-POSTED control patch may carry notify intent under.
#: They are not equivalent:
#:
#:   * `notify_data` is the WHOLE array. An entry it omits is a deletion rather
#:     than silence, so it can only be applied as a replace -- and a client that
#:     built it from a read the write queue is invisible to therefore reverts
#:     whatever another writer changed in the same control cycle. Kept for
#:     clients that already speak it; nothing in this repo posts it any more.
#:   * `notify_updates` states one patch per ADDRESSED entry, so two writers
#:     touching different entries (or different fields of one entry) both
#:     survive the drain. This is what in-repo clients post.
NOTIFY_POST_KEYS = ("notify_data", "notify_updates")


def notify_ops_from_post(payload):
    """Split a client-posted control patch into (plain_members, ops).

    `payload` is not mutated. Everything that is not a notify key comes back in
    `plain_members` for `control_delta(set_values=...)`; the notify keys become
    ops the drain evaluates against live state.

    A payload carrying both keys applies `notify_data` first, so the addressed
    `notify_updates` patches win. Raises ControlDeltaError on a malformed
    payload -- at request time, in the web process, rather than at a drain in
    the control process one cycle later.
    """
    members = dict(payload)
    entries = members.pop("notify_data", None)
    updates = members.pop("notify_updates", None)
    ops = []
    if entries is not None:
        ops.append({"op": "notify.replace", "entries": entries})
    if updates is not None:
        if not isinstance(updates, list):
            raise ControlDeltaError(f"notify_updates must be a list, got {type(updates).__name__}")
        for update in updates:
            if not isinstance(update, Mapping):
                raise ControlDeltaError(f"each notify_updates item must be a mapping, got {update!r}")
            # 1:1 with notify.set, so its validation -- required label/type/
            # fields, no unknown members, fields must be a mapping -- is the
            # only validation there is. No second copy to drift from it.
            ops.append({"op": "notify.set", **update})
    return members, (ops or None)


def apply_control_delta(control, envelope, log=None, *, timer_now: ClockStamp):
    """Apply a delta envelope to `control` IN PLACE and return it.

    Order is `set` -> `ops` -> `delete`. Operations see the live state after
    assignments; `delete` runs last so a writer can assign and then remove
    within one envelope.

    An envelope whose version this build does not understand is DROPPED and
    logged at ERROR. It is never partially applied: the half we can parse is not
    evidence about the half we cannot. See the upgrade analysis in
    docs/superpowers/plans/2026-07-25-control-write-deltas.md.
    """
    log = log or logging.getLogger("control")
    version = envelope.get(CONTROL_DELTA_KEY)
    if version != CONTROL_DELTA_VERSION:
        log.error(
            "apply_control_delta: unsupported control delta version %r (this build understands %r); "
            "dropping the envelope from origin=%r. A newer PiFire queued this write.",
            version,
            CONTROL_DELTA_VERSION,
            envelope.get("origin"),
        )
        return control
    validate_control_delta(envelope)
    for op in envelope.get("ops", ()):
        if op["op"].startswith("timer.") and op["target_runtime_id"] != timer_now.runtime_id:
            raise ControlDeltaError("Timer command targets a retired control generation")

    if "set" in envelope:
        values = envelope["set"]
        _deep_assign(control, copy.deepcopy(values))
        if control.get("sear") and ("mode" in values or "primary_setpoint" in values):
            control["sear"] = False
    for op in envelope.get("ops", ()):
        _apply_op(control, op, log, timer_now)
    for path in envelope.get("delete", ()):
        _delete_path(control, path)
    if control.get("sear") and not active_sear_hold(control):
        control["sear"] = False
    return control


def _deep_assign(target, values):
    """deep_update without importing common.common (which imports this module's
    siblings). Mapping values recurse; everything else assigns."""
    for key, value in values.items():
        if isinstance(value, Mapping) and isinstance(target.get(key), Mapping):
            _deep_assign(target[key], value)
        else:
            target[key] = value
    return target


def _op_hold_set_setpoint(control, op, log):
    """Hold at a new setpoint, raising `updated` only for a real mode change.

    `updated` breaks the mode's work cycle, so Hold is re-entered and the
    controller rebuilt -- discarding its estimator state, its learner, and any
    calibration run in progress. Retargeting a cook that is ALREADY holding
    does not need that; Hold applies the new setpoint to the running
    controller. Entering Hold from another mode still does.

    Which of the two it is can only be decided HERE. A request handler reads a
    control blob that cannot see this queue, so two setpoints posted in one
    cycle would disagree with the same two a cycle apart -- the invariant
    tests/characterization/test_control_delta_seam.py exists to hold.
    """
    if control.get("mode") != Mode.HOLD:
        control["mode"] = Mode.HOLD
        control["updated"] = True
    control["primary_setpoint"] = op["setpoint"]
    if control.get("sear"):
        control["sear"] = False


def active_sear_hold(control):
    """Only an established, non-transitioning Hold can receive a Sear enable."""
    return (
        control.get("mode") == Mode.HOLD
        and control.get("status") == StatusState.ACTIVE
        and control.get("updated") is False
        and bool(control.get("cook_id"))
    )


def _op_hold_set_sear(control, op, log):
    # The request snapshot cannot see preceding FIFO writes. Never transfer
    # its enable to a replacement cook, a pending mode change, or a new target.
    if not op["enabled"]:
        control["sear"] = False
    elif (
        active_sear_hold(control)
        and control["cook_id"] == op["cook_id"]
        and control.get("primary_setpoint") == op["setpoint"]
    ):
        control["sear"] = True


def _op_mpc_calibration_set(control, op, log):
    command = validated_mpc_calibration_command(op["command"])
    previous = control.get("mpc_calibration")
    if previous is None:
        control["mpc_calibration"] = copy.deepcopy(command)
        return
    if not isinstance(previous, Mapping):
        log.error("apply_control_delta: dropping MPC calibration command against invalid live state")
        return
    revision = previous.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int):
        log.error("apply_control_delta: dropping MPC calibration command against unrevisioned live state")
        return
    if command["revision"] > revision:
        control["mpc_calibration"] = copy.deepcopy(command)
    elif command["revision"] == revision and dict(previous) != command:
        log.error("apply_control_delta: dropping conflicting MPC calibration command revision %s", revision)


def _delete_path(target, path):
    node = target
    for key in path[:-1]:
        node = node.get(key) if isinstance(node, Mapping) else None
        if not isinstance(node, Mapping):
            return
    if isinstance(node, Mapping):
        node.pop(path[-1], None)


def _apply_op(control, op, log, timer_now):
    log.debug("apply_control_delta: applying %s", op["op"])
    if op["op"].startswith("timer."):
        _OP_APPLIERS[op["op"]](control, op, log, timer_now)
    else:
        _OP_APPLIERS[op["op"]](control, op, log)


def _notify_index(control, label, type_):
    for index, entry in enumerate(control.get("notify_data", ())):
        if isinstance(entry, Mapping) and entry.get("label") == label and entry.get("type") == type_:
            return index
    return None


def _op_notify_set(control, op, log):
    index = _notify_index(control, op["label"], op["type"])
    if index is None:
        control.setdefault("notify_data", []).append(
            {"label": op["label"], "type": op["type"], **copy.deepcopy(dict(op["fields"]))}
        )
        return
    control["notify_data"][index].update(copy.deepcopy(dict(op["fields"])))


def _op_notify_delete(control, op, log):
    index = _notify_index(control, op["label"], op["type"])
    if index is not None:
        del control["notify_data"][index]


def _op_notify_replace(control, op, log):
    control["notify_data"] = copy.deepcopy(list(op["entries"]))


def _timer_notify_index(control):
    """_cmd_set_timer locates the timer entry by TYPE alone
    (common/api_commands.py:649-651), not by label. Match that."""
    for index, entry in enumerate(control.get("notify_data", ())):
        if isinstance(entry, Mapping) and entry.get("type") == "timer":
            return index
    return None


def _op_timer_clear(control, op, log, now):
    control["timer"] = default_timer()
    index = _timer_notify_index(control)
    if index is not None:
        entry = control["notify_data"][index]
        entry["req"] = False
        entry["shutdown"] = False
        entry["keep_warm"] = False


def _op_timer_pause(control, op, log, now):
    timer = pause_timer(parse_timer(control["timer"]), now)
    control["timer"] = timer
    index = _timer_notify_index(control)
    if index is not None:
        control["notify_data"][index]["req"] = False


def _op_timer_start_or_resume(control, op, log, now):
    timer = parse_timer(control["timer"])
    if timer["state"] in ("paused", "interrupted"):
        timer = resume_timer(timer, now)
    else:
        timer = start_timer(op["seconds"] if op["seconds"] is not None else 60, now)
    control["timer"] = timer
    index = _timer_notify_index(control)
    if index is not None:
        control["notify_data"][index]["req"] = True


def _op_timer_start_with_options(control, op, log, now):
    timer = parse_timer(control["timer"])
    if timer["state"] == "paused" or (timer["state"] == "interrupted" and timer["remaining_s"] is not None):
        raise ControlDeltaError("Resume or stop the paused timer before starting with options")
    timer = start_timer(op["seconds"], now)
    control["timer"] = timer
    index = _timer_notify_index(control)
    if index is not None:
        entry = control["notify_data"][index]
        entry["req"] = True
        entry["shutdown"] = op["shutdown"]
        entry["keep_warm"] = op["keep_warm"]


#: op name -> applier. Every name here must also appear in _OP_FIELDS, which is
#: what the validator checks against, so an op can never be pushed that the
#: drain cannot apply.
_OP_APPLIERS = {
    "timer.clear": _op_timer_clear,
    "timer.pause": _op_timer_pause,
    "timer.start_or_resume": _op_timer_start_or_resume,
    "timer.start_with_options": _op_timer_start_with_options,
    "notify.set": _op_notify_set,
    "notify.delete": _op_notify_delete,
    "notify.replace": _op_notify_replace,
    "mpc_calibration.set": _op_mpc_calibration_set,
    "hold.set_setpoint": _op_hold_set_setpoint,
    "hold.set_sear": _op_hold_set_sear,
}
