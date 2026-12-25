"""Transient Hold override; temperatures are expressed in the grill's current units."""

from common.control_delta import active_sear_hold


def sear_active(control):
    return control.get("sear") is True and active_sear_hold(control)


def sear_target(settings):
    return 343 if settings["globals"]["units"] == "C" else 650


def sear_shutdown(settings):
    return 427 if settings["globals"]["units"] == "C" else 800


def thermistors_only(settings):
    """Warn for enabled NTC inputs, not RTDs, cloud or unknown probe technologies."""
    mapping = settings.get("probe_settings", {}).get("probe_map", {})
    modules = {d["device"]: d.get("module_filename") or d.get("module") for d in mapping.get("probe_devices", ())}
    found = False
    for probe in mapping.get("probe_info", ()):
        if not probe.get("enabled", True):
            continue
        module = modules.get(probe.get("device"))
        if module in ("virtual_average", "virtual_lowest", "virtual_highest", "virtual_median", "disabled"):
            continue
        if module not in ("ads1115", "ads1115_adafruit", "ads1015_adafruit"):
            return False
        # The ADC also accepts PT-1000 profiles. Their Steinhart-Hart B
        # coefficient has the opposite sign to an NTC thermistor's.
        coefficient = (probe.get("profile") or {}).get("B")
        if not isinstance(coefficient, (int, float)) or isinstance(coefficient, bool) or not coefficient > 0:
            return False
        found = True
    return found
