"""Measured trajectories from an independently integrated chamber."""

from __future__ import annotations

import math
from dataclasses import replace

from common.learning_trajectory import LearningTrajectorySegment
from common.mpc_learning import MPC_OBSERVATION_FRAME_S
from controller.hybrid_control import CookProfile, default_profiles
from tests.unit.common._learning_trajectory_contract_fixtures import _digest, _frame, _hold_entry, _segment

_PLANT = CookProfile(dead_s=80, burn_s=60, heat_c_s=0.45, cool_s=1400)
_COLD = default_profiles()[4]
_FRAME = MPC_OBSERVATION_FRAME_S


def _cook(
    name: str = "first",
    *,
    plant: CookProfile = _PLANT,
    frames: int = 180,
    generation: int = 4,
    controller: str | None = None,
    hybrid_generation: int = 0,
    pulse_duties: tuple[float, ...] = (0.36, 0.48, 0.25, 0.4),
    steady_after: int | None = None,
    noisy: bool = False,
    fan_duties: tuple[float, ...] = (1.0,),
) -> LearningTrajectorySegment:
    # Integrate a delayed fire and chamber independently at 0.25 s resolution.
    duties: list[float] = []
    fire = 0.16
    temperature = 115.0
    lag = int(plant.dead_s / _FRAME)
    evidence = []
    for i in range(frames):
        duty = pulse_duties[i // 15 % len(pulse_duties)] if i % 15 < 6 else 0.0
        if steady_after is not None and i >= steady_after:
            duty = 0.16
        duties.append(duty)
        arrival = duties[i - lag] if i >= lag else 0.16
        fan = fan_duties[i // 4 % len(fan_duties)]
        loss = (1 + plant.fan_loss * (fan - 0.65)) / plant.cool_s
        for _ in range(4 * _FRAME):
            temperature += (plant.heat_c_s * fire - (temperature - 20) * loss) / 4
            fire += (arrival - fire) / (4 * plant.burn_s)
        evidence.append(
            _frame(
                i,
                role_generation=generation,
                independent_readback=controller is not None,
                delivered_auger_on_seconds=duty * _FRAME,
                realized_auger_duty=duty,
                # A different coordinate: fitting against this biases the heat gain.
                normalized_combustion_load=duty / 0.6,
                mean_actual_fan_duty=fan,
                fan_duty_integral_seconds=fan * _FRAME,
                ambient_temperature_c=20.0,
                ambient_uncertainty_c=0.0,
                chamber_temperature_c=temperature + (0.07 * math.sin(i * 1.3) if noisy else 0),
            )
        )
    provenance: dict[str, object] = {
        "controller": controller or "adaptive_hybrid",
        "settings_digest": _digest("settings"),
    }
    if controller is not None:
        provenance["physical_evidence_version"] = 1
        if controller != "adaptive_hybrid":
            provenance.update(hybrid_generation=hybrid_generation, hybrid_readback=True)
    return _segment(
        segment_id=name,
        cook_id=f"cook-{name}",
        trajectory_session_id=f"trajectory-{name}",
        trace_session_ids=(f"trace-{name}",),
        configuration_provenance=provenance,
        collection_provenance={"origin": "passive-online"},
        pre_roll_frames=(),
        hold_entry=replace(_hold_entry(0), chamber_temperature_c=115.0),
        scored_hold_frames=tuple(evidence),
        generation_audit_ranges=({"start_sequence": 0, "end_sequence": frames - 1, "role_generation": generation},),
    )
