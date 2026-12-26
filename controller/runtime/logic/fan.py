"""Pure fan-timing calculations and the shared start_fan() helper used by the
mode handlers (controller/runtime/modes/) for smoke-plus timing, fan
ownership, and turning the fan on (AC or duty-cycled DC). No I/O beyond the
grill_platform call in start_fan()."""

from controller.mpc_config import JsonValue, normalize_config

_SHARED_FAN_FIELDS = ("enable_fan_input", "fan_min_pct", "fan_max_pct")


def controller_coast_fan(settings, control, minimum: float) -> float | None:
    """Minimum physical PWM at zero feed, or no authority over coast airflow."""
    if not controller_fan_authority(settings, control):
        return None
    return clamp_duty(minimum, settings["pwm"]) / 100


def hybrid_controller_config(settings, control) -> dict[str, JsonValue]:
    """Resolve fan commands and the physically attainable zero-fuel airflow separately."""
    configs = settings["controller"]["config"]
    mpc = configs.get("mpc", {})
    fan = normalize_config({key: mpc[key] for key in _SHARED_FAN_FIELDS if key in mpc})
    if not 0 <= fan["fan_min_pct"] <= fan["fan_max_pct"] <= 100:
        raise ValueError("Hybrid fan bounds must be ordered percentages")
    coast_fan = controller_coast_fan(settings, control, fan["fan_min_pct"]) if fan["enable_fan_input"] else None
    return {
        **configs["adaptive_hybrid"],
        "coast_fan": coast_fan,
        "enable_fan_input": fan["enable_fan_input"],
        "fan_min_pct": fan["fan_min_pct"],
        "fan_max_pct": fan["fan_max_pct"],
    }


def pwm_matches_request(platform, requested: float, observed: float) -> bool:
    """Compare percent readback at the PWM register's resolution, not as raw floats."""
    if requested == observed:
        return True
    # EMC2301 uses an 8-bit direct setting. The EMC2101's configured
    # PWM_F divisor determines how many steps span the commanded range.
    if getattr(platform, "chip", None) == "emc2101":
        full_scale = 2 * max(1, min(31, round(360_000 / (2 * platform.frequency))))
    else:
        full_scale = 255
    quantized = round(requested / 100 * full_scale) / full_scale * 100
    return abs(quantized - observed) <= 1e-9


def clamp_duty(duty, pwm_settings):
    adjusted = max(duty, pwm_settings["min_duty_cycle"])
    adjusted = min(adjusted, pwm_settings["max_duty_cycle"])
    return adjusted


def controller_fan_authority(settings, control):
    """Whether a controller-issued fan duty can actually reach the hardware.

    A duty only ever lands on a DC-fan build with PWM control switched on. The
    setup-time ownership decision and the per-tick apply path both ask this one
    question so they cannot disagree: an ownership claim that the apply path
    then refuses leaves the fan driven by nobody, because the claim also
    suppresses the temperature-profile and fan-assist paths.
    """
    return bool(settings["platform"]["dc_fan"]) and bool(control["pwm_control"])


def smoke_plus_max_ratio(smoke_plus_settings, s_plus):
    if s_plus:
        total = smoke_plus_settings["on_time"] + smoke_plus_settings["off_time"]
        return smoke_plus_settings["on_time"] / total
    return 1


def start_fan(grill_platform, settings, duty_cycle=None):
    """
    Check for DC Fan and set duty cycle when turning ON otherwise turn AC fan ON normally.

    :param settings: Settings
    :param duty_cycle: Duty Cycle to set. If not provided will be set to max_duty_cycle (dc_fan only)
    """
    if settings["platform"]["dc_fan"]:
        if duty_cycle is not None:
            adjusted_dc = clamp_duty(duty_cycle, settings["pwm"])
        else:
            adjusted_dc = settings["pwm"]["max_duty_cycle"]
        grill_platform.fan_on(adjusted_dc)
    else:
        grill_platform.fan_on()
