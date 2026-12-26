"""Read-only, event-weighted coast diagnostics. Never evidence for model admission.

An approach has gained at least 5 F in two frames before a delivered feed-to-zero
transition. Follow that one cut, not every subsequent zero, for up to ten minutes.
Errors are observed minus predicted: positive rise error means underestimated heat.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from common.mpc_learning import MPC_OBSERVATION_FRAME_S
from controller.hybrid_control import COAST_HORIZON_S, CoastController, CookProfile
from controller.model_learning.contracts import FrameObservation
from controller.model_learning.evaluation import causal_frame_eligible

_FRAME = MPC_OBSERVATION_FRAME_S
_HORIZON = COAST_HORIZON_S // _FRAME
_APPROACH_RISE_C = 5 / 1.8
_MIN_FEED_S = 0.05 * _FRAME
# Require more than probe jitter to confirm a turn or a second heat-up.
_TURN_C = 1.0


@dataclass(frozen=True, slots=True)
class ArchiveFrame:
    """Weaker delivered-Hold projection; never fabricate learning gates or role identity."""

    frame_start_s: float
    frame_end_s: float
    temp_c: float
    setpoint_c: float
    delivered_on_s: float
    actual_fan_duty: float


type _Frame = FrameObservation | ArchiveFrame


@dataclass(frozen=True, slots=True)
class BrakingEvent:
    origin_s: float
    origin_c: float
    setpoint_c: float
    predicted_rise_c: float
    predicted_peak_s: int
    max_seen_rise_c: float
    observed_rise_c: float | None
    observed_peak_s: int | None
    rise_error_c: float | None
    peak_time_error_s: int | None
    refeed_s: int | None
    censored: str | None


@dataclass(frozen=True, slots=True)
class BrakingEvidence:
    cuts: int
    maintenance: int
    insufficient_history: int
    events: tuple[BrakingEvent, ...]
    scored: int
    rise_mae_c: float | None
    peak_time_mae_s: float | None


def _usable(frame: _Frame) -> bool:
    return (
        (not isinstance(frame, FrameObservation) or causal_frame_eligible(frame, frame.role_generation))
        and round(frame.frame_end_s * 1000) - round(frame.frame_start_s * 1000) == _FRAME * 1000
        and math.isfinite(frame.temp_c)
        and math.isfinite(frame.setpoint_c)
        and 0 <= frame.delivered_on_s <= _FRAME
        and frame.actual_fan_duty is not None
        and 0 <= frame.actual_fan_duty <= 1
    )


def _joined(previous: _Frame, frame: _Frame) -> bool:
    if frame.frame_start_s != previous.frame_end_s or frame.setpoint_c != previous.setpoint_c:
        return False
    if isinstance(previous, ArchiveFrame):
        return isinstance(frame, ArchiveFrame)
    return (
        isinstance(frame, FrameObservation)
        and frame.role_generation == previous.role_generation
        and frame.observation_sequence == previous.observation_sequence + 1
        and frame.probe_source == previous.probe_source
    )


def _event(frames: Sequence[_Frame], cut: int, forecast: tuple[float, ...]) -> BrakingEvent:
    origin = frames[cut - 1]
    predicted = max(origin.temp_c, max(forecast))
    predicted_step = 0 if predicted == origin.temp_c else forecast.index(predicted) + 1
    peak = low = origin.temp_c
    peak_step = seen = 0
    tied = reheated = False
    refeed_s = reason = None
    for i in range(cut, len(frames)):
        frame = frames[i]
        if not _usable(frame) or not _joined(frames[i - 1], frame):
            if seen < _HORIZON:
                reason = "interrupted"
            break
        if frame.delivered_on_s > 0:
            # The endpoint of the refeed frame is already contaminated.
            refeed_s = (i - cut) * _FRAME
            break
        if seen == _HORIZON:
            # Still record the first refeed, but never extend the forecast window.
            continue
        seen += 1
        temp = frame.temp_c
        if peak - low >= _TURN_C and temp - low >= _TURN_C:
            reheated = True
        if temp > peak:
            peak = low = temp
            peak_step, tied = seen, False
        else:
            tied |= temp == peak
            low = min(low, temp)
    if not reason:
        if seen < _HORIZON and refeed_s is None:
            reason = "incomplete"
        elif reheated:
            reason = "reheated"
        elif seen < 3 or seen - peak_step < 2:
            reason = "early-refeed" if seen < _HORIZON else "unresolved-peak"
        elif tied or peak - frames[cut + seen - 1].temp_c < _TURN_C:
            reason = "ambiguous-peak"
        elif predicted_step == _HORIZON:
            reason = "forecast-still-rising"
        elif predicted_step > seen:
            reason = "forecast-after-refeed"
    rise = peak - origin.temp_c
    return BrakingEvent(
        origin_s=origin.frame_end_s,
        origin_c=origin.temp_c,
        setpoint_c=origin.setpoint_c,
        predicted_rise_c=predicted - origin.temp_c,
        predicted_peak_s=predicted_step * _FRAME,
        max_seen_rise_c=rise,
        observed_rise_c=rise if reason is None else None,
        observed_peak_s=peak_step * _FRAME if reason is None else None,
        rise_error_c=peak - predicted if reason is None else None,
        peak_time_error_s=(peak_step - predicted_step) * _FRAME if reason is None else None,
        refeed_s=refeed_s,
        censored=reason,
    )


def score_braking(frames: Sequence[_Frame], profile: CookProfile, *, coast_fan: float | None = None) -> BrakingEvidence:
    """Replay one session from its first endpoint, never carrying fire across gaps.

    Pass learning_observations from a single session or a single archive stretch.
    The observer freezes all zero-feed endpoints before incorporating the first
    coast fan measurement. Without a fan policy it persists the last measured fan.
    """
    model = None
    events: list[BrakingEvent] = []
    cuts = maintenance = insufficient = history = 0
    for i, frame in enumerate(frames):
        previous = frames[i - 1] if i else None
        cut = previous is not None and previous.delivered_on_s > 0 and frame.delivered_on_s == 0
        if cut:
            cuts += 1
        if not _usable(frame):
            insufficient += int(cut)
            model = None
            continue
        fan = frame.actual_fan_duty
        assert fan is not None
        duty = frame.delivered_on_s / _FRAME
        if previous is None or model is None or not _joined(previous, frame):
            insufficient += int(cut)
            model = CoastController.from_profile(profile, maximum=1.0, coast_fan=coast_fan)
            model.prime_delivery(duty, fan=fan)
            history = 1
            continue
        approach = False
        if cut:
            if history < 3:
                insufficient += 1
            elif previous.delivered_on_s < _MIN_FEED_S or previous.temp_c - frames[i - 3].temp_c < _APPROACH_RISE_C:
                maintenance += 1
            else:
                approach = True
        if approach:
            _, forecast = model.predict_cut(previous.temp_c, _HORIZON, fan=fan)
            events.append(_event(frames, i, forecast))
        else:
            model.predict_delivery(previous.temp_c, duty, fan=fan)
        history += 1

    scored = sum(event.censored is None for event in events)
    rise_error = sum(abs(e.rise_error_c) for e in events if e.rise_error_c is not None)
    time_error = sum(abs(e.peak_time_error_s) for e in events if e.peak_time_error_s is not None)
    return BrakingEvidence(
        cuts,
        maintenance,
        insufficient,
        tuple(events),
        scored,
        rise_error / scored if scored else None,
        time_error / scored if scored else None,
    )
