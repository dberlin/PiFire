# Default-first adaptive MPC coasting implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give a fresh grill useful braking immediately, and change it only when measured cooks show a better way to predict heat after fuel stops.

**Architecture:** Keep the existing MPC estimator, solver and coupled fuel/fan allocator in charge. Reuse the shared physical learner for candidates, but make MPC validate those candidates against its own defaults and incumbent. Test explicit combustion dynamics in a non-actuating predictor before considering any native solver migration.

**Tech stack:** Python, NumPy, typed SQLite trajectory and control evidence, pytest, PiFire cook simulator, acados for native comparisons, Jujutsu and the guarded updater.

**Spec:** [Decision and scope](#decision-and-scope) below, extending [cumulative admission](../specs/2026-09-07-time-based-cumulative-mpc-admission-design.md) and [native grey-box MPC](../specs/2026-08-09-acados-grey-box-mpc-migration-design.md). Proposed gates below are design choices, not claims of field validation.

## Decision and scope

- **Ship separately:** v1.37.5 is the released reference. The working-copy post-crossing correction is a candidate, not part of that release. Validate it first; don't wait for a new solver to deliver a useful default.
- **Learn physics before policy.** Estimate transport delay, burn time, heat gain, cooling and identifiable airflow sensitivity. Re-estimate the current fire each cook. Keep safety, actuator bounds, prediction horizon and feedback gains explicit. Only propose tuning a policy parameter if residual errors repeat on independent cooks after the physics improves.
- **Why not learn everything?** Cook logs show what happened under the chosen control, not what would have happened under different fuel or fan commands. Predictive accuracy and closed-loop performance require separate tests. Tuning a table for 375°F would not solve the observed handoff failure on another grill.
- **Why not replace the native model first?** The existing eight delay states already represent lag. Adding another delay and burn state without joint identification could count the same heat twice. A shadow comparison can reject that design without changing actuation or breaking installed artifacts.

## Global constraints

- One actuator owner. Preserve safety-before-actuation, calibration, manual/lid inhibits, stale-result handling, solver fallback, `u_max`, PWM authority and the existing single normalized load. Do not introduce independent fan control in this project.
- Use fresh, timestamped probe samples and independently confirmed delivered auger and fan measurements. Do not synthesize missing readback, pre-roll, identity, or chronology. Old archives may be simulation inputs without qualifying as training evidence.
- No fitting, SQLite queries or native builds in the control tick. Online adaptation off means no learned coasting authority. No active profile swap mid-Hold. Do not change native grey-model admission, estimator seed requirements, or Hybrid qualification to make MPC pass.
- Before changing any exported contract, inventory LSP references and dynamic consumers per `AGENTS.md`, including trace replay, restore, builders, experiments, mutation anchors and native artifacts. Update all dependent readers, writers and tests together. Keep historical fixtures literal.
- No live installation edits, deliberate fuel cuts on a running grill, or silent controller migration. Publish only on request, via the updater and `scripts/exact_revision_gate.py`. Preserve each attempt's evidence.

## Review focus

1. A brief flat probe at the first crossing must not cause a fresh fuel burst while the longer trend is rising (task 1).
2. A sudden cold dip, manual air takeover or cached probe must not leave a stale brake applied (task 1).
3. A second archive or Hold from the same cook must not leak into the validation set (task 2).
4. A candidate that beats Hybrid defaults but loses to the actual MPC policy must not gain authority (task 3).
5. A restart, failed write, new probe or changed feed mapping must not activate uncommitted or incompatible dynamics (task 4).

## Task 1 — Establish the default and reproduce the handoff

**Files:** `controller/mpc_coast.py`, `controller/mpc_core.py`, `controller/readme.md`, `tests/unit/mpc/test_mpc_coast.py`, `tests/unit/mpc/test_mpc_controller.py`, `tools/experiments/mpc_coast_comparison.py`.

**Interfaces:** Keep `MpcCoastGovernor.reference(measured_c: float, target_c: float) -> float`. The result is a native tracking reference, not a new operator target, allocation or safety limit.

- [ ] Preserve the existing working-copy regression at 225°F and 375°F. Add a closed-loop case with a short flat interval at first crossing, a renewed rise and a cooling disturbance. Check peak, first-minute delivered fuel, recovery and settled bias. Confirm the test distinguishes v1.37.5 from the correction.
- [ ] Validate the proposed default: use the measured one-minute trend after an approach, release the trend brake when cooling predicts no excess or the pit is 5°F low, and never stack it with the steady bias. Confirm near-target entries, retargets, duplicate samples, manual air, calibration and uncertain delivery cannot inherit a stale trend.
- [ ] Run `uv run pytest -q tests/unit/mpc/test_mpc_coast.py tests/unit/mpc/test_mpc_controller.py tests/unit/runtime/test_hold_fan_authority.py tests/unit/runtime/test_framed_pulse_runtime.py`. Require all passing. Review and commit the isolated default fix only after task 2's benchmark passes.

## Task 2 — Make the comparison repeatable and resistant to overfitting

**Files:** `tools/experiments/mpc_coast_comparison.py`, `tools/experiments/controller_matrix.py`, `tools/experiments/cook_inputs.py`, `tests/unit/controller/test_mpc_coast_comparison.py`.

**Interfaces:** Extend the existing comparison JSON with named policy/version, profile source, input digests, distinct training/test cook identities and per-phase metrics. Benchmark from frozen revision outputs or isolated checkouts; do not keep old controllers as production switches.

- [ ] Test `test_same_cook_cannot_train_a_later_hold`, `test_missing_chronology_cannot_qualify` and `test_missed_solve_cannot_score`. Run `uv run pytest -q tests/unit/controller/test_mpc_coast_comparison.py` to expose missing coverage before adding metrics.
- [ ] Compare stock MPC, v1.37.5, corrected defaults, qualified MPC and trimmed Hybrid. Mark qualified MPC **unavailable** if no earlier eligible profile exists. Never supply the simulated plant's coefficients to its controller. Hold fan limits, feed mapping, seed and 20-second terminal feedback constant. Keep free-running and matched-disturbance results separate.
- [ ] Reproduce the September → October 375°F, September/October → December 225°F cold start, and earlier cooks → paired December long hold/ramp/restart splits. Keep both late December archives together. Those cases have informed tuning: use them for regressions, not as blind proof. Add an untuned simulated grill family with varied delay, burn, airflow, ambient, noise, sensor cadence and lid disturbances. Reserve later real cook IDs for blind evaluation.
- [ ] Report overshoot, worst undershoot after arrival, time to first entry and five continuous minutes within ±5°F, whole-phase and post-arrival time in band, last-ten-minute bias, fuel, PWM, missed deadlines and fallbacks. A target never reached does not count as a zero-overshoot success.
- [ ] Proposed default gate: ≤12°F matched and ≤8°F free overshoot on the known 375°F case, first entry no later than v1.37.5, ≥90% in band on the matched long 225°F hold, no lost target arrivals, no new solver failures or safety violations. Report the 375°F cold trough separately: the corrected matched run dropped to 350.5°F after a −25.7°F replay shock. Compare recovery time and deficit area with the release; investigate regressions before shipping. Reject a variant that wins only on the tuned cook.
- [ ] Run the focused comparison tests and `uv run python -m tools.experiments.mpc_coast_comparison --train A.pifire --test B.pifire` with each split's actual repeated `--train`/`--test` paths and frozen plant overrides. Require reproducible metrics; review and commit the harness independently.

## Task 3 — Qualify useful learned dynamics specifically for MPC

**Files:** `controller/model_learning/hybrid_fitting.py`, `controller/model_learning/hybrid_runtime.py`, new `controller/model_learning/mpc_coast_validation.py`, `controller/mpc_coast.py`, `controller/runtime/passive_learning.py`, `tests/unit/controller/test_hybrid_fitting.py`, new `tests/unit/mpc/test_mpc_coast_validation.py`.

**Interfaces:** Add an immutable `CoastValidation` with default, incumbent and candidate scores, policy/config digest, training and validation identities, counts and reason. `evaluate_mpc_coast(training: tuple[LearningTrajectorySegment, ...], validation: tuple[LearningTrajectorySegment, ...], incumbent: CookProfile | None) -> CoastValidation`. Fit only on training segments. Return advisory evidence, never a command.

- [ ] Write tests proving that a candidate can beat the Hybrid baseline but lose to MPC defaults; reject it. Test constant PWM, confounded fan/fuel, insufficient cuts, changed hardware, duplicate cook identity and better average prediction with worse coast peaks. Run the new test file and confirm each failure reason before implementation.
- [ ] At successful Stop, reuse the existing admissible physical corpus and fit machinery. Keep the existing frame, cut, qualification and error requirements as floors. Group by durable cook ID and require strictly later validation data; do not score a model on data that fitted it. Estimate airflow influence only when observations distinguish it from fuel. Otherwise retain the qualified simpler model or default.
- [ ] Forecast from the same causal observer, input units, elapsed time and fan authority used by MPC. Score ordinary temperature error, peak rise after confirmed cutoff, time to peak, and coast trajectory error at 60/120/300 seconds where observed. Censor at refeed, takeover, gaps or another regime; report coverage rather than calling an incomplete peak observed.
- [ ] Apply the current `validation_decision` margins against **both** actual MPC defaults and the installed incumbent. Also require no worsening of held-out peak error per qualifying cook; require support on at least two later distinct cook IDs for automatic promotion. Insufficient evidence keeps the incumbent. Keep the candidate frozen through validation. Do not let a shared Hybrid checkpoint alone bypass this gate.
- [ ] Run `uv run pytest -q tests/unit/controller/test_hybrid_fitting.py tests/unit/controller/test_hybrid_runtime.py tests/unit/mpc/test_mpc_coast_validation.py tests/unit/runtime/test_adaptive_hybrid_learning.py`. Require rejection, qualification and passive cross-controller learning cases to pass. Commit evaluation without activation.

## Task 4 — Persist, explain and roll back decisions

**Files:** `common/controller_model_state.py`, `controller/runtime/model_persistence.py`, `controller/model_learning/hybrid_runtime.py`, `controller/mpc.py`, `controller/mpc_core.py`, `common/control_trace.py`, `controller/runtime/control_trace_session.py`, `controller/control_trace_replay.py`, `controller/model_learning/trace.py`, `controller/readme.md`.

**Interfaces:** Store a separate, typed MPC coast decision referencing the exact immutable profile, installation, physical partition, config, evidence digest, generation and previous-good authority. Reuse `MpcCoastReference` for the effective reference. Keep grey authority separate; do not silently reinterpret historical identities.

- [ ] Add interrupted-write, restore-after-restart, mismatched sensor/feed mapping, tamper, disabled-adaptation and rollback cases in `tests/unit/controller/test_hybrid_runtime.py`, `tests/unit/mpc/test_mpc_controller.py`, `tests/unit/runtime/test_control_trace_session.py` and `tests/unit/controller/test_control_trace_replay.py`. Require the last committed compatible profile or defaults, never a staged candidate.
- [ ] Commit decisions off-path through the existing persistence owner. Load once at the next compatible Hold. Prior Hybrid-only profiles may be evaluated but not grandfathered into MPC qualification. Retain the last known-good choice even if the shared learner later changes its model. Keep the ordinary grey learner running independently.
- [ ] Score the active model, previous-good and default on identical new eligible observations. On confirmed regression under the same margins, select the better qualified prior choice or default at the next safe boundary. On lost readback, manual takeover, stale samples, calibration or policy failure, discard the current brake immediately; don't wait for a fit or mutate durable authority on one bad sample.
- [ ] Expose default/learning/qualified/retained/rollback, evidence counts, comparison errors and rejection reason in existing diagnostics. Distinguish learned dynamics from fixed trend and bias rules. Document what a user should expect when a cook supplies no new evidence.
- [ ] Run the four test files above plus `uv run pytest -q tests/unit/common/test_control_trace_schema.py tests/unit/mpc/test_model_learning_trace.py tests/unit/mpc/test_model_activation.py tests/unit/mpc/test_mpc_composition.py`. Require strict round-trip, activation and historical replay behavior. Review and commit before enabling automatic adoption.

## Task 5 — Decide whether native combustion states earn their cost

**Files:** new `tools/experiments/mpc_burn_shadow.py`, `controller/grey_box.py`, `controller/acados/codegen/grey_box_ocp.py` (read-only reference), `controller/mpc_allocator.py` (read-only reference), new `tests/unit/mpc/test_mpc_burn_shadow.py`.

**Interfaces:** A non-actuating `forecast_cut(profile: CookProfile, history: tuple[LearningTrajectoryFrame, ...], horizon_s: int) -> tuple[float, ...]` returns forecast temperatures in Celsius at physical frame endpoints. It cannot acquire controller or persistence authority.

- [ ] Test causal seeding, zero fuel with residual heat, fuel in transit, sustained equilibrium, hot restart, absent fan authority and unknown pre-roll. Verify future measurements cannot affect earlier predictions. Run `uv run pytest -q tests/unit/mpc/test_mpc_burn_shadow.py` before and after implementation.
- [ ] Compare the existing grey delay chain with a jointly identified transport-plus-burn model. Track fuel arriving, a decaying combustion state and chamber heat loss using the allocator's coupled fan mapping. Do not append a second full transport delay, feed configured ambient as measured evidence, or count fan influence twice. Compare held-out prediction accuracy, solver budget and identification stability across grills.
- [ ] Only if the shadow improves on the qualified governor, propose a separately reviewed native migration covering state dimensions, estimator seeds, calibration, artifacts/ABI, build and updater support, replay, fallback and parity tests. Compare closed-loop behavior before granting authority. Keep the governor if the native design cannot beat it; never apply both brakes to the same heat.
- [ ] Commit the experiment and decision evidence separately. Removing Adaptive Hybrid is another decision, conditional on equivalent or superior results including the long hold and hot restart, with an explicit updater migration and rollback plan.

## Delivery

Each stage requires independent review and focused verification. Release the validated default correction separately from learned promotion. No push is part of this plan request. On an approved release, run `prek run --all-files`, prepare a manifest-only patch with `updater/tag_release.py`, and use the guarded exact-revision publication path. A failed contract preflight or release command blocks publication. Verify the remote bookmark, tag, manifest and schema-v2 evidence. Never modify the running installation as a substitute for an updater release.
