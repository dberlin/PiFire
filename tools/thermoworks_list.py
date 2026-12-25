#!/usr/bin/env python3
"""List ThermoWorks Cloud devices and their current probe temperatures.

Create an API key in the ThermoWorks Cloud web app. Set THERMOWORKS_API_KEY
in the environment or configure the key on a ThermoWorks Cloud probe device
in PiFire. The environment takes precedence. Do not pass the key on the command
line.

Run from the repo root with the project venv:

    .venv/bin/python tools/thermoworks_list.py
    .venv/bin/python tools/thermoworks_list.py --units F
    .venv/bin/python tools/thermoworks_list.py --json
"""

import argparse
import asyncio
import json
import os
import sqlite3
import sys

# Allow running as `tools/thermoworks_list.py` from anywhere.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aiohttp import ClientError  # noqa: E402
from thermoworks_cloud import ApiAuthenticationError, RateLimitError  # noqa: E402

from probes.thermoworks_account import _channel_to_celsius, gather_readings  # noqa: E402

_KEY_HELP = (
    "Set THERMOWORKS_API_KEY in the environment or configure an API key on a ThermoWorks Cloud probe device in PiFire."
)


def resolve_api_key() -> str | None:
    """Prefer the environment over the first configured ThermoWorks Cloud API key."""
    api_key = os.environ.get("THERMOWORKS_API_KEY", "").strip()
    if api_key:
        return api_key

    from common.persistence.runtime import read_settings

    for device in read_settings()["probe_settings"]["probe_map"]["probe_devices"]:
        if device.get("module") == "thermoworks_cloud":
            configured = (device.get("config") or {}).get("api_key")
            if isinstance(configured, str) and (api_key := configured.strip()):
                return api_key
    return None


def channel_label(channel, number):
    """A human label for a channel: its cloud label, else the channel type
    (RFX probes sense at several points and name them via `type`), else
    'Channel N'. RFX wireless "probes" are a single physical thermometer whose
    multiple internal sensors each appear here as a channel."""
    if channel is not None:
        for attr in ("label", "type"):
            value = getattr(channel, attr, None)
            if value:
                return str(value)
    return f"Channel {number}"


def format_temp(channel, units):
    """Format one channel's current temperature. `channel` is a DeviceChannel or
    None (channel absent); `units` is 'C', 'F', or None (show as the cloud
    reports it)."""
    if channel is None:
        return "(not found)"
    if channel.value is None:
        return "(no reading)"
    if units is None:
        return f"{float(channel.value):g} \N{DEGREE SIGN}{channel.units}"
    celsius = _channel_to_celsius(channel)
    if celsius is None:
        return "(no reading)"
    if units == "C":
        return f"{celsius:.1f} \N{DEGREE SIGN}C"
    return f"{celsius * 9 / 5 + 32:.1f} \N{DEGREE SIGN}F"


def print_text(readings, units):
    if not readings:
        print("No ThermoWorks Cloud devices found on this account.")
        return
    print(f"ThermoWorks Cloud \N{EM DASH} {len(readings)} device(s)\n")
    for device in readings:
        print(f"{device.label or '(unnamed)'} ({device.type})  serial={device.serial or device.device_id}")
        for channel in device.channels or ():
            number = channel.number or channel.id
            print(f"  {number}  {channel_label(channel, number):<18} {format_temp(channel, units)}")
        print()


def build_json(readings):
    payload = []
    for device in readings:
        entries = []
        for channel in device.channels or ():
            number = channel.number or channel.id
            entries.append(
                {
                    "number": int(number) if number and number.isdecimal() else number,
                    "label": channel_label(channel, number),
                    "type": channel.type,
                    "status": channel.status,
                    "value": channel.value,
                    "units": channel.units,
                    "celsius": _channel_to_celsius(channel),
                }
            )
        payload.append(
            {
                "serial": device.serial or device.device_id,
                "label": device.label,
                "type": device.type,
                "channels": entries,
            }
        )
    return payload


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="List ThermoWorks Cloud devices and current probe temperatures.",
        epilog=_KEY_HELP,
        exit_on_error=False,
        allow_abbrev=False,
    )
    parser.add_argument(
        "--units",
        choices=["C", "F"],
        default=None,
        help="Normalize all temps to C or F (default: as reported by the cloud).",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    # argparse normally echoes unknown arguments, including any credentials supplied by mistake.
    try:
        args, unknown = parser.parse_known_args(argv)
    except argparse.ArgumentError:
        parser.error(f"Invalid arguments. Use --units C or F and/or --json. {_KEY_HELP}")
    if unknown:
        parser.error(f"Unsupported arguments. Do not pass credentials on the command line. {_KEY_HELP}")

    try:
        api_key = resolve_api_key()
    except OSError, sqlite3.Error, ValueError, KeyError, RuntimeError:
        parser.error(f"Could not read PiFire settings. {_KEY_HELP}")
    if not api_key:
        parser.error(f"No ThermoWorks Cloud API key found. {_KEY_HELP}")

    try:
        readings = asyncio.run(gather_readings(api_key))
    except ApiAuthenticationError:
        print(f"ThermoWorks Cloud rejected the API key. {_KEY_HELP}", file=sys.stderr)
        return 2
    except RateLimitError as exc:
        retry = f"in {exc.retry_after} seconds" if exc.retry_after is not None else "later"
        print(f"ThermoWorks Cloud rate limit reached. Try again {retry}.", file=sys.stderr)
        return 1
    except ClientError, OSError, RuntimeError, ValueError, KeyError:
        print("Could not read ThermoWorks Cloud devices. Check your connection and try again.", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(build_json(readings), indent=2))
    else:
        print_text(readings, args.units)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
