"""
==============================================================================
 PiFire Notifications Module
==============================================================================

Description: This library provides notification functions for
   control.py

==============================================================================
"""

"""
==============================================================================
 Imported Modules
==============================================================================
"""
import datetime
import json
import logging
import math
import time
from typing import Protocol

import apprise
import requests

from common.clock_domain import ClockStamp
from common.common import create_logger
from common.modes import Mode
from common.persistence.control import (
    read_control,
    write_control_snapshot,
)
from common.persistence.history import (
    read_history,
)
from common.persistence.protocols import JsonMapping
from common.persistence.runtime import (
    read_pellet_db,
    read_settings,
    write_settings,
)
from common.timer import expire_timer, parse_timer

"""
==============================================================================
 Functions
==============================================================================
"""


class SnapshotWriter(Protocol):
    def __call__(self, control: JsonMapping, *, origin: str = "control") -> None: ...


def check_notify(
    settings,
    control,
    in_data=None,
    pelletdb=None,
    grill_platform=None,
    pid_data=None,
    update_eta=False,
    *,
    now: ClockStamp,
    hopper_cooldowns: dict[tuple[str, str], float],
    persist: SnapshotWriter | None = None,
):
    """
    Check for any pending notifications

    :param in_data: In Data (Probe Temps)
    :param control: Control
    :param settings: Settings
    :param pelletdb: Pellet DB
    :param grill_platform: Grill Platform
    """
    writer = persist if persist is not None else write_control_snapshot
    active_hoppers = {
        (item["type"], item["label"]) for item in control["notify_data"] if item["type"] == "hopper" and item["req"]
    }
    for key in tuple(hopper_cooldowns):
        if key not in active_hoppers:
            del hopper_cooldowns[key]
    # Forward to mqtt if enabled.
    if settings["notify_services"].get("mqtt") != None and settings["notify_services"]["mqtt"]["enabled"] == True:
        _send_mqtt_notification(control, settings, pelletdb, in_data, grill_platform, pid_data)

    # If pelletdb or grill_platform is not populated, exit
    if not pelletdb or not grill_platform:
        return

    if settings["notify_services"]["influxdb"]["url"] != "" and settings["notify_services"]["influxdb"]["enabled"]:
        _send_influxdb_notification("GRILL_STATE", control, settings, pelletdb, in_data, grill_platform)

    if settings["notify_services"]["wled"]["device_address"] != "" and settings["notify_services"]["wled"]["enabled"]:
        _send_wled_notification("GRILL_STATE", control, settings)

    """ Get simple list of temperatures key:value pairs """
    probe_temp_list = {}
    if in_data is not None:
        for group in in_data["probe_history"]:
            if group != "tr":
                for probe in in_data["probe_history"][group]:
                    probe_temp_list[probe] = in_data["probe_history"][group][probe]

    """ Process all registered notification items """
    for index, item in enumerate(control["notify_data"]):
        if item["req"]:
            timer_fired = False
            if item["type"] in ["probe", "probe_limit_low", "probe_limit_high"] and in_data is not None:
                # A newly mapped probe may still be connecting. Missing is
                # neither a crossed threshold nor recovery from an alarm.
                temperature = probe_temp_list.get(item["label"])
                if temperature is None:
                    item["eta"] = None
                    continue
                # Update the ETA, if requested for any active probe
                if item["type"] == "probe" and update_eta:
                    num_minutes = 20  # Number of minutes of history to grab
                    num_seconds = num_minutes * 60
                    time_interval = 3  # 3-Second Time Intervals
                    # Get temperature history for this probe
                    temperatures = []
                    history = read_history(num_items=(num_seconds // time_interval))
                    for datapoint in history:
                        if item["label"] in datapoint["F"]:
                            temperatures.append(datapoint["F"][item["label"]])
                        elif item["label"] in datapoint["P"]:
                            temperatures.append(datapoint["P"][item["label"]])
                    # Call extrapolate ETA
                    # print(f'DEBUG: ETA: Interpolating {item["name"]}')
                    eta_seconds = _estimate_eta(
                        temperatures, item["target"], interval_seconds=time_interval, max_history_minutes=num_minutes
                    )
                    # Write to control
                    control["notify_data"][index]["eta"] = eta_seconds
                # If target temperature meets the condition, send notification and clear request/data
                if _check_condition(item["condition"], temperature, item["target"]):
                    if item["type"] == "probe":
                        send_notifications(
                            "Probe_Temp_Achieved", label=item["label"], target=in_data["notify_targets"][item["label"]]
                        )
                        if (
                            control["mode"] == Mode.RECIPE
                            and control["recipe"]["step_data"]["trigger_temps"].get(item["label"], 0) > 0
                        ):
                            control["recipe"]["step_data"]["triggered"] = True
                        control["notify_data"][index]["req"] = False
                        control["notify_data"][index]["target"] = 0
                        control["notify_data"][index]["eta"] = None
                    if item["type"] in ["probe_limit_high", "probe_limit_low"] and not item["triggered"]:
                        send_notifications("Probe_Temp_Limit_Alarm", label=item["label"], target=item["target"])
                        control["notify_data"][index]["triggered"] = True
                elif item["type"] in ["probe_limit_high", "probe_limit_low"] and item["triggered"]:
                    # If the temperature goes back into the right range, reset the 'triggered' flag
                    control["notify_data"][index]["triggered"] = False

            elif item["type"] == "timer":
                control["timer"], timer_fired = expire_timer(parse_timer(control["timer"]), now)
                if timer_fired:
                    if control["mode"] == Mode.RECIPE and control["recipe"]["step_data"]["timer"] > 0:
                        control["recipe"]["step_data"]["triggered"] = True
                    control["notify_data"][index]["req"] = False

            elif item["type"] == "hopper":
                key = (item["type"], item["label"])
                last_s = hopper_cooldowns.get(key)
                due = last_s is None or now.observed_monotonic_s - last_s > settings["pelletlevel"]["warning_time"] * 60
                if due and pelletdb["current"]["hopper_level"] <= settings["pelletlevel"]["warning_level"]:
                    send_notifications("Pellet_Level_Low")
                    hopper_cooldowns[key] = now.observed_monotonic_s
                    control["notify_data"][index]["last_check"] = now.observed_wall_s

            elif item["type"] == "test":
                send_notifications("Test_Notify")
                control["notify_data"][index]["last_check"] = now.observed_wall_s
                control["notify_data"][index]["req"] = False

            """ Do Shutdown or Keep Warm if Requested """
            # "Did this entry's alert fire?" is spelled differently per type.
            # A `probe` target is one-shot: the branch above sends the alert
            # and DISARMS the entry (req=False, target=0), so a cleared `req`
            # is what "it fired" means there and for `test`. Timers require
            # the explicit once-only expiry event, not merely disarming req.
            # armed (`req` True) for the whole cook and re-arms via `triggered`
            # when the temperature comes back into range. Gating limits on
            # `not req` -- as this did -- made the "Shutdown PiFire" checkbox
            # beside every high/low limit permanently dead. `triggered` is a
            # limit's fired flag; the `reignite` branch below already uses it.
            fired = (
                timer_fired
                if item["type"] == "timer"
                else item.get("triggered", False)
                if item["type"] in ("timer", "probe_limit_high", "probe_limit_low")
                else not control["notify_data"][index]["req"]
            )
            if item["shutdown"] and control["mode"] in (Mode.REIGNITE, Mode.STARTUP, Mode.SMOKE, Mode.HOLD) and fired:
                control["mode"] = Mode.SHUTDOWN
                control["updated"] = True
                control["notify_data"][index]["shutdown"] = False
            elif item["keep_warm"] and control["mode"] in (Mode.SMOKE, Mode.HOLD) and fired:
                control["mode"] = Mode.HOLD
                control["primary_setpoint"] = settings["keep_warm"]["temp"]
                control["s_plus"] = settings["keep_warm"]["s_plus"]
                control["updated"] = True
                control["notify_data"][index]["keep_warm"] = False
            elif (
                item.get("reignite", False)
                and item.get("triggered", False)
                and control["mode"] in (Mode.SMOKE, Mode.HOLD)
            ):
                control["safety"]["reignitelaststate"] = control["mode"]
                control["mode"] = Mode.REIGNITE
                control["updated"] = True

            writer(control, origin="notifications")
            if timer_fired:
                send_notifications("Timer_Expired")

    return control


def _event_context(settings, control, label, target):
    """Assemble the shared runtime values every EVENTS builder may read."""
    date = datetime.datetime.now()
    return {
        "settings": settings,
        "control": control,
        "label": label,
        "target": target,
        "unit": settings["globals"]["units"],
        "now": date.strftime("%m-%d %H:%M"),
        "time": date.strftime("%H:%M"),
        "day": date.strftime("%m/%d"),
    }


def _evt_probe_achieved(ctx):
    title = f"{ctx['label']} Target Achieved"
    body = f"{ctx['label']} target of {ctx['target']}{ctx['unit']} achieved at {ctx['time']} on {ctx['day']}"
    return title, body, "pifire_temp_alerts", {"value1": True}


def _evt_probe_limit(ctx):
    title = f"{ctx['label']} Limit Reached"
    body = f"{ctx['label']} limit of {ctx['target']}{ctx['unit']} exceeded at {ctx['time']} on {ctx['day']}"
    return title, body, "pifire_temp_alerts", {"value1": True}


def _evt_timer_expired(ctx):
    return (
        "Timer Complete",
        "Your timer has expired, time to check your cook!",
        "pifire_timer_alerts",
        {"value1": "Your timer has expired."},
    )


def _evt_pellet_low(ctx):
    pelletdb = read_pellet_db()
    body = f"Your pellet level is currently at {pelletdb['current']['hopper_level']}%"
    return "Low Pellet Level", body, "pifire_pellet_alerts", {"value1": body}


def _evt_grill_error_01(ctx):
    if ctx.get("temperature_trip") is not None:
        reading, limit, units = ctx["temperature_trip"]
        body = f"Grill measured {reading}{units} at a limit of {limit}{units}! Shutting down. {ctx['now']}"
        return "Grill Error!", body, "pifire_error_alerts", {"value1": str(limit)}
    maxtemp = ctx["settings"]["safety"]["maxtemp"]
    body = (
        "Grill exceeded maximum temperature limit of "  # typo fix: "exceded" -> "exceeded"
        + str(maxtemp)
        + ctx["unit"]
        + "! Shutting down. "
        + str(ctx["now"])
    )
    return "Grill Error!", body, "pifire_error_alerts", {"value1": str(maxtemp)}


def _evt_grill_error_02(ctx):
    startuptemp = ctx["control"]["safety"]["startuptemp"]
    body = (
        "Grill temperature dropped below minimum startup temperature of "
        + str(startuptemp)
        + ctx["unit"]
        + "! Shutting down to prevent firepot overload. "
        + str(ctx["now"])
    )
    return "Grill Error!", body, "pifire_error_alerts", {"value1": str(startuptemp)}


def _evt_grill_error_03(ctx):
    startuptemp = ctx["control"]["safety"]["startuptemp"]
    body = (
        "Grill temperature dropped below minimum startup temperature of "
        + str(startuptemp)
        + ctx["unit"]
        + "! Starting a re-ignite attempt, per user settings."
    )
    return "Grill Error!", body, "pifire_error_alerts", {"value1": str(startuptemp)}


def _evt_recipe_step(ctx):
    message = ctx["control"]["recipe"]["step_data"]["message"]
    body = message + str(ctx["now"])
    return "Recipe Message", body, "pifire_recipe_message", {"value1": message}


def _evt_test_notify(ctx):
    return (
        "Test Notification",
        "This is a test notification from PiFire.",
        "pifire_test_message",
        {"value1": "This is a test notification from PiFire."},
    )


def _evt_control_stopped(ctx):
    return (
        "Control Process Stopped!",
        (
            "The control process has encountered an issue and has been stopped. "
            "Check on your grill as soon as possible to prevent damage!"
        ),
        "pifire_error_alerts",
        {"value1": "Control Process Stopped"},
    )


def _evt_thermocouple_fault_primary(ctx):
    return (
        "Primary Thermocouple Fault!",
        "Primary thermocouple fault detected. PiFire is shutting down because the control temperature is unavailable.",
        "pifire_error_alerts",
        {"value1": "Primary thermocouple fault"},
    )


def _evt_thermocouple_fault_primary_observed(ctx):
    return (
        "Primary Thermocouple Fault Observed!",
        "A control-probe thermocouple fault was detected. Observe mode did not stop heating.",
        "pifire_error_alerts",
        {"value1": "Primary thermocouple fault observed"},
    )


def _evt_thermocouple_fault_secondary(ctx):
    return (
        "Thermocouple Fault!",
        (
            "A food or auxiliary thermocouple fault was detected. The affected probe "
            "is unavailable; grill control continues."
        ),
        "pifire_error_alerts",
        {"value1": "Secondary thermocouple fault"},
    )


# Exact-key mapping of event string -> builder(ctx) -> (title, body, channel, query_args).
# Looked up with EVENTS.get(notify_event); a miss falls through to the Unknown-Notification
# fallback. Every caller passes an exact literal key (verified repo-wide -- no concatenation),
# so exact-key lookup is behavior-identical to the old `"<key>" in notify_event` substring
# ladder. Order is irrelevant for a dict .get().
#
# NOTE: "Grill_Error_00" and "Grill_Warning" are intentionally omitted -- both are dead,
# never-emitted events (verified zero emitters repo-wide); they now route to the
# Unknown-Notification fallback.
EVENTS = {
    "Probe_Temp_Achieved": _evt_probe_achieved,
    "Probe_Temp_Limit_Alarm": _evt_probe_limit,
    "Timer_Expired": _evt_timer_expired,
    "Pellet_Level_Low": _evt_pellet_low,
    "Grill_Error_01": _evt_grill_error_01,
    "Grill_Error_02": _evt_grill_error_02,
    "Grill_Error_03": _evt_grill_error_03,
    "Recipe_Step_Message": _evt_recipe_step,
    "Test_Notify": _evt_test_notify,
    "Control_Process_Stopped": _evt_control_stopped,
    "Thermocouple_Fault_Primary": _evt_thermocouple_fault_primary,
    "Thermocouple_Fault_Primary_Observed": _evt_thermocouple_fault_primary_observed,
    "Thermocouple_Fault_Secondary": _evt_thermocouple_fault_secondary,
}


def _event_logger(settings):
    """Return the shared 'events' logger, level set from settings.debug_mode."""
    log_level = logging.DEBUG if settings["globals"]["debug_mode"] else logging.INFO
    return create_logger(
        "events",
        filename="./logs/events.log",
        messageformat="%(asctime)s [%(levelname)s] %(message)s",
        level=log_level,
    )


def send_notifications(notify_event, label="Probe", target=0, *, temperature_trip=None):
    """
    Build and send notification based on notify_event and write to log.

    :param notify_event: String Event
    :param label: Label
    :param target: Target Value
    """
    settings = read_settings()
    control = read_control()
    eventLogger = _event_logger(settings)
    ctx = _event_context(settings, control, label, target)
    ctx["temperature_trip"] = temperature_trip

    builder = EVENTS.get(notify_event)
    if builder is not None:
        title_message, body_message, channel, query_args = builder(ctx)
        eventLogger.info(body_message)
    else:
        now = ctx["now"]
        title_message = "PiFire: Unknown Notification issue"
        body_message = "Whoops! PiFire had the following unhandled notify event: " + notify_event + " at " + str(now)
        channel = "default"
        query_args = {"value1": "Unknown Notification issue"}
        eventLogger.error(body_message)

    if settings["notify_services"]["apprise"]["locations"] != "" and settings["notify_services"]["apprise"]["enabled"]:
        _send_apprise_notifications(settings, title_message, body_message)
    if settings["notify_services"]["ifttt"]["APIKey"] != "" and settings["notify_services"]["ifttt"]["enabled"]:
        _send_ifttt_notification(settings, notify_event, query_args)
    if (
        settings["notify_services"]["pushbullet"]["APIKey"] != ""
        and settings["notify_services"]["pushbullet"]["enabled"]
    ):
        _send_pushbullet_notification(settings, title_message, body_message)
    if (
        settings["notify_services"]["pushover"]["APIKey"] != ""
        and settings["notify_services"]["pushover"]["UserKeys"] != ""
        and settings["notify_services"]["pushover"]["enabled"]
    ):
        _send_pushover_notification(settings, title_message, body_message)
    if settings["notify_services"]["onesignal"]["app_id"] != "" and settings["notify_services"]["onesignal"]["enabled"]:
        _send_onesignal_notification(settings, title_message, body_message, channel)
    if settings["notify_services"]["mqtt"]["broker"] != "" and settings["notify_services"]["mqtt"]["enabled"]:
        control = read_control()
        _send_mqtt_notification(control, settings, notify_event=title_message)
    if settings["notify_services"]["wled"]["device_address"] != "" and settings["notify_services"]["wled"]["enabled"]:
        _send_wled_notification(notify_event, control, settings)


def _send_apprise_notifications(settings, title_message, body_message):
    """
    Send Apprise Notifications

    :param settings: Settings
    :param title_message: Message Title
    :param body_message: Message Body
    """
    eventLogger = _event_logger(settings)
    if len(settings["notify_services"]["apprise"]["locations"]):
        eventLogger.info(
            "Sending Apprise Notifications: " + ", ".join(settings["notify_services"]["apprise"]["locations"])
        )
        appriseHandler = apprise.Apprise()

        for location in settings["notify_services"]["apprise"]["locations"]:
            appriseHandler.add(location)

        try:
            result = appriseHandler.notify(title=title_message, body=body_message)
            if result:
                eventLogger.debug("Apprise Notification was a success!")
            else:
                eventLogger.warning("Apprise Notification failed!")
        except Exception as e:
            eventLogger.warning(f"Apprise Notification failed: {e}")
        except:
            eventLogger.warning("Apprise Notification failed for unknown reason.")
    else:
        eventLogger.warning("No Apprise Locations Configured")


def _send_apprise_url(settings, urls, title_message, body_message, service_name):
    """Add each apprise URL and notify; log success/failure under service_name."""
    eventLogger = _event_logger(settings)
    appriseHandler = apprise.Apprise()
    for apprise_url in urls:
        appriseHandler.add(apprise_url)
    try:
        result = appriseHandler.notify(title=title_message, body=body_message)
        if result:
            eventLogger.debug(f"{service_name} Notification was a success!")
        else:
            eventLogger.warning(f"{service_name} Notification failed!")
    except Exception as e:
        eventLogger.warning(f"{service_name} Notification failed: {e}")
    except:
        eventLogger.warning(f"{service_name} Notification failed for unknown reason.")


def _send_pushover_notification(settings, title_message, body_message):
    """
    Send Pushover Notifications

    :param settings: Settings
    :param title_message: Message Title
    :param body_message: Message Body
    """
    token = settings["notify_services"]["pushover"]["APIKey"]
    public_url = settings["notify_services"]["pushover"]["PublicURL"]
    urls = [
        f"pover://{user.strip()}@{token}?url={public_url}"
        for user in settings["notify_services"]["pushover"]["UserKeys"].split(",")
    ]
    _send_apprise_url(settings, urls, title_message, body_message, "Pushover")


def _send_pushbullet_notification(settings, title_message, body_message):
    """
    Send PushBullet Notifications

    :param settings: Settings
    :param title_message: Message Title
    :param body_message: Message Body
    :return:
    """
    api_key = settings["notify_services"]["pushbullet"]["APIKey"]
    public_url = settings["notify_services"]["pushbullet"]["PublicURL"]
    urls = [f"pbul://{api_key}@{api_key}?url={public_url}"]
    _send_apprise_url(settings, urls, title_message, body_message, "Pushbullet")


def _send_onesignal_notification(settings, title_message, body_message, channel):
    """
    Send OneSignal Push Notification

    :param settings: Settings
    :param title_message: Message Title
    :param body_message: Message Body
    :param channel: Android Notifications Channel
    """
    eventLogger = _event_logger(settings)
    app_id = settings["notify_services"]["onesignal"]["app_id"]
    devices = settings["notify_services"]["onesignal"]["devices"]
    url = "https://onesignal.com/api/v1/notifications"
    player_ids = []

    for key in devices:
        player_ids.append(key)

    if player_ids:
        headers = {"Content-Type": "application/json; charset=utf-8"}
        payload = {
            "app_id": app_id,
            "include_player_ids": player_ids,
            "headings": {"en": title_message},
            "contents": {"en": body_message},
            "priority": 10,
            "existing_android_channel_id": channel,
            "ttl": 3600,
        }

        try:
            response = requests.post(url, headers=headers, data=json.dumps(payload))

            if response.status_code != 200:
                eventLogger.warning("OneSignal Notification Failed: " + title_message)

            eventLogger.debug("OneSignal Response: " + response.text)

            json_response = response.json()
            if "errors" in json_response and "invalid_player_ids" in json_response["errors"]:
                for device in json_response["errors"]["invalid_player_ids"]:
                    if device in settings["notify_services"]["onesignal"]["devices"]:
                        eventLogger.info(
                            "OneSignal: "
                            + settings["notify_services"]["onesignal"]["devices"][device]["device_name"]
                            + " has an invalid id and has been removed"
                        )
                        settings["notify_services"]["onesignal"]["devices"].pop(device)
                        write_settings(settings)

        except Exception as e:
            eventLogger.warning("OneSignal Notification failed: %s" % (e))
        except:
            eventLogger.warning("OneSignal Notification failed for unknown reason.")
    else:
        eventLogger.warning("OneSignal Notification Failed No Devices Registered")


def _send_ifttt_notification(settings, notify_event, query_args):
    """
    Send IFTTT Notifications

    :param settings: Settings
    :param notify_event: String Event
    :param query_args: Query Args
    """
    eventLogger = _event_logger(settings)
    key = settings["notify_services"]["ifttt"]["APIKey"]
    url = "https://maker.ifttt.com/trigger/" + notify_event + "/with/key/" + key

    try:
        r = requests.post(url, data=query_args)
        eventLogger.info("IFTTT Notification Success: " + r.text)
    except:
        eventLogger.warning("IFTTT Notification Failed: " + url)


influx_handler = None


def _send_influxdb_notification(notify_event, control, settings, pelletdb, in_data, grill_platform):
    """
    Send influxdb Notifications

    :param notify_event: String Event
    :param control: Control
    :param settings: Settings
    :param pelletdb: Pellet DB
    :param in_data: In Data (Probe Temps)
    :param grill_platform: Grill Platform
    """
    global influx_handler
    if not influx_handler:
        from notify.influxdb_handler import InfluxNotificationHandler

        influx_handler = InfluxNotificationHandler(settings)
    influx_handler.notify(notify_event, control, settings, pelletdb, in_data, grill_platform)


def _smooth_temperatures(temperatures, window_size=3):
    """
    Apply a simple moving average smoothing to the temperature data.

    Args:
            temperatures: List of temperature readings
            window_size: Size of the moving average window

    Returns:
            List of smoothed temperature values
    """
    if len(temperatures) < window_size:
        return temperatures[:]

    smoothed = []

    # Keep first few points unchanged
    for i in range(window_size // 2):
        smoothed.append(temperatures[i])

    # Apply moving average
    for i in range(window_size // 2, len(temperatures) - window_size // 2):
        window = temperatures[i - window_size // 2 : i + window_size // 2 + 1]
        smoothed.append(sum(window) / len(window))

    # Keep last few points unchanged
    for i in range(len(temperatures) - window_size // 2, len(temperatures)):
        smoothed.append(temperatures[i])

    return smoothed


def _estimate_eta(temperatures, target_temperature, interval_seconds=3, max_history_minutes=5, min_history_minutes=1):
    """
    Estimates the ETA (Estimated Time of Arrival) for the food probe to reach a specific target temperature using
    a simple linear regression implementation with smoothing and weighted regression.

    Args:
            temperatures: A list of temperatures measured by the food probe over time.
            target_temperature: The desired target temperature.  Value should be larger than the temperatures in the list.
            interval_seconds: Time between temperature readings.  Value between 1 and 60.
            max_history_minutes:  Maximum minutes of history to use for calculating ETA
            min_history_minutes:  Minimum minutes of history to use for calculating ETA

    Returns:
            The estimated time (in seconds) it will take for the food probe to reach the target temperature.
            None if the target temperature is already reached or the probe data is insufficient.
    """
    eventLogger = create_logger("events", filename="./logs/events.log")

    # Ensure target temperature is not already reached
    if target_temperature <= max(temperatures):
        eventLogger.debug("ETA: Target temperature already achieved.")
        return None

    # Ensure that interval is between 1 and 60 seconds
    if interval_seconds > 60 or interval_seconds < 1:
        eventLogger.debug("ETA: History data interval not between 1 and 60 seconds.")
        return None

    # Convert minutes to seconds
    max_data_points = int(max_history_minutes * 60 / interval_seconds)
    min_data_points = int(min_history_minutes * 60 / interval_seconds)

    # Check if enough data points provided
    if len(temperatures) < min_data_points:
        eventLogger.debug("ETA: Not enough history data to make estimate.")
        return None

    # Truncate data to fit within limits
    temperatures = temperatures[-max_data_points:]

    try:
        # Apply smoothing to reduce impact of fluctuations
        smoothed_temps = _smooth_temperatures(temperatures, window_size=5)

        # Prepare for weighted linear regression
        n = len(smoothed_temps)
        x_values = list(range(n))

        # Create weights that emphasize more recent readings
        # Exponential weighting - newer readings get more weight
        weights = [math.exp(i / 10) for i in range(n)]
        weight_sum = sum(weights)
        weights = [w / weight_sum for w in weights]  # Normalize weights

        # Calculate weighted means
        mean_x = sum(x * w for x, w in zip(x_values, weights))
        mean_y = sum(y * w for y, w in zip(smoothed_temps, weights))

        # Calculate weighted slope (m) and intercept (b) for y = mx + b
        numerator = sum(w * (x - mean_x) * (y - mean_y) for x, y, w in zip(x_values, smoothed_temps, weights))
        denominator = sum(w * (x - mean_x) ** 2 for x, w in zip(x_values, weights))

        # Avoid division by zero
        if denominator == 0:
            eventLogger.debug("ETA: Cannot calculate slope - no temperature change detected.")
            return None

        slope = numerator / denominator

        # If temperature isn't rising (or is falling), we can't predict ETA
        if slope <= 0:
            eventLogger.debug("ETA: Temperature not increasing, cannot estimate ETA.")
            return None

        # Predict time to reach target temperature (assuming linear trend)
        # Formula: (target - current) / rate_of_change
        current_temp = smoothed_temps[-1]  # Use the smoothed temperature
        predicted_time = (target_temperature - current_temp) / slope * interval_seconds

        # Log some debug information about the calculation
        eventLogger.debug(
            f"ETA: Using smoothed temp: current={current_temp}, slope={slope:.4f}, predicted={predicted_time:.1f}s"
        )

        # Ensure positive prediction
        if predicted_time < 0:
            eventLogger.debug(f"ETA: Estimated time is negative. [{predicted_time}]")
            return None
        if math.isinf(predicted_time) or math.isnan(predicted_time):
            eventLogger.debug(f"ETA: Estimated time is infinite or NaN. [{predicted_time}]")
            return None

        return int(predicted_time)
    except Exception as e:
        eventLogger.debug(f"ETA: Error calculating ETA: {e!s}")
        return None


mqtt = None


def _send_mqtt_notification(
    control, settings, pelletdb=None, in_data=None, grill_platform=None, pid_data=None, notify_event=None
):
    """
    Send mqtt Notifications

    :param notify_event: String Event
    :param control: mode info
    :param settings: Settings
    :param pelletdb: Pellet level
    :param in_data: In Data (Probe Temps)
    :param grill_platform: Device status
    "param pid_data: pid configuration, and actual values
    """
    global mqtt

    if not mqtt:
        from notify.mqtt_handler import MqttNotificationHandler

        mqtt = MqttNotificationHandler(settings)

    # Send a notify_event immidiately
    if notify_event != None:
        payload = {"msg": notify_event}
        mqtt.notify("notify_event", payload)

    # Write other data if we changed modes or we've exceeded the configured
    # update rate

    mode_changed = control["mode"] != mqtt.last_mode
    current_time = time.monotonic()

    if pid_data and (
        mode_changed or mqtt.pub_times["pid"] is None or current_time > mqtt.pub_times["pid"] + mqtt.pub_rate
    ):
        mqtt.pub_times["pid"] = current_time
        mqtt.notify("pid", pid_data)

    if pelletdb and (
        mode_changed or mqtt.pub_times["pellet"] is None or current_time > mqtt.pub_times["pellet"] + mqtt.pub_rate
    ):
        mqtt.pub_times["pellet"] = current_time
        mqtt.notify("pellet", pelletdb["current"])

    if mode_changed or mqtt.pub_times["base"] is None or current_time > mqtt.pub_times["base"] + mqtt.pub_rate:
        mqtt.pub_times["base"] = current_time
        mqtt.notify("control", control)
        mqtt.notify("system", control)
        if grill_platform:
            mqtt.notify("devices", grill_platform.current)
        if in_data:
            mqtt.notify("probe_data", in_data["probe_history"])


def _check_condition(condition, current, target):
    """
     Check if condition is met based on current and target values

    :param condition: Condition
    :param current: Current
    :param target: Target
    """
    if condition == "equal":
        return current == target
    elif condition == "above":
        return current > target
    elif condition == "below":
        return current < target
    elif condition == "equal_above":
        return current >= target
    elif condition == "equal_below":
        return current <= target
    else:
        return False


wled_handler = None


def _send_wled_notification(notify_event, control, settings):
    """
    Send WLED Notifications

    :param notify_event: String Event
    :param control: Control
    :param settings: Settings
    :param pelletdb: Pellet DB
    :param in_data: In Data (Probe Temps)
    :param grill_platform: Grill Platform
    """
    global wled_handler
    if not wled_handler:
        from notify.wled_handler import WLEDNotificationHandler

        wled_handler = WLEDNotificationHandler(settings)
    wled_handler.notify(notify_event, control, settings)
