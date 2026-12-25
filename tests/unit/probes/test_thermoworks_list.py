import json

import pytest
from thermoworks_cloud import ApiAuthenticationError, RateLimitError
from thermoworks_cloud.models import Device, DeviceChannel

from tools import thermoworks_list
from tools.thermoworks_list import channel_label, format_temp, resolve_api_key


def _channel(value, units, label=None, type=None):
    return DeviceChannel(value=value, units=units, label=label, type=type)


def test_format_temp_as_reported_uses_cloud_units():
    assert format_temp(_channel(212.5, "F"), None) == "212.5 \N{DEGREE SIGN}F"
    assert format_temp(_channel(21.0, "C"), None) == "21 \N{DEGREE SIGN}C"


def test_format_temp_missing_channel_and_no_reading():
    assert format_temp(None, "F") == "(not found)"
    assert format_temp(_channel(None, "F"), "F") == "(no reading)"


def test_format_temp_normalizes_units():
    # 100 C -> 212 F, and F source shown in C.
    assert format_temp(_channel(100.0, "C"), "F") == "212.0 \N{DEGREE SIGN}F"
    assert format_temp(_channel(212.0, "F"), "C") == "100.0 \N{DEGREE SIGN}C"


@pytest.mark.parametrize(
    ("value", "units", "reported", "celsius", "fahrenheit"),
    [
        ("212", "F", "212 °F", "100.0 °C", "212.0 °F"),
        ("100", "C", "100 °C", "100.0 °C", "212.0 °F"),
        (212.5, "F", "212.5 °F", "100.3 °C", "212.5 °F"),
        (None, "F", "(no reading)", "(no reading)", "(no reading)"),
    ],
)
def test_format_temp_accepts_cloud_values(value, units, reported, celsius, fahrenheit):
    channel = _channel(value, units)

    assert format_temp(channel, None) == reported
    assert format_temp(channel, "C") == celsius
    assert format_temp(channel, "F") == fahrenheit


@pytest.mark.parametrize("json_output", [False, True])
def test_cli_displays_numeric_string_and_unavailable_channel(monkeypatch, capsys, json_output):
    async def gather_readings(api_key):
        assert api_key == "env-key"
        return [
            Device(
                device_id="SN1",
                label="Signals",
                type="signals",
                channels=[
                    DeviceChannel(number="0", value="212", units="F"),
                    DeviceChannel(number="2", value=None, units="F"),
                ],
            )
        ]

    monkeypatch.setenv("THERMOWORKS_API_KEY", " env-key ")
    monkeypatch.setattr(thermoworks_list, "gather_readings", gather_readings)

    assert thermoworks_list.main(["--json"] if json_output else []) == 0
    output = capsys.readouterr()
    assert output.err == ""
    if json_output:
        reading, missing = json.loads(output.out)[0]["channels"]
        assert reading["number"] == 0
        assert reading["value"] == "212"  # Retain the value as reported by the cloud.
        assert reading["celsius"] == pytest.approx(100.0)
        assert missing["number"] == 2
        assert missing["value"] is None
        assert missing["celsius"] is None
    else:
        assert "212 °F" in output.out
        assert "Channel 2" in output.out
        assert "(no reading)" in output.out


def test_channel_label_prefers_label_then_type_then_number():
    assert channel_label(_channel(1, "F", label="Brisket"), 3) == "Brisket"
    # No label -> fall back to the channel type (what RFX populates per sensor).
    assert channel_label(_channel(1, "F", label="", type="internal"), 3) == "internal"
    # Neither label nor type -> the channel number.
    assert channel_label(_channel(1, "F", label="", type=None), 3) == "Channel 3"
    assert channel_label(None, 5) == "Channel 5"


def _set_devices(monkeypatch, devices):
    settings = {"probe_settings": {"probe_map": {"probe_devices": devices}}}
    monkeypatch.setattr("common.persistence.runtime.read_settings", lambda: settings)


def test_resolve_api_key_prefers_environment_then_configured_cloud_device(monkeypatch):
    _set_devices(
        monkeypatch,
        [
            {"module": "other", "config": {"api_key": "unrelated"}},
            {"module": "thermoworks_cloud", "config": {"api_key": " "}},
            {"module": "thermoworks_cloud", "config": {"api_key": " saved-key "}},
        ],
    )
    monkeypatch.setenv("THERMOWORKS_API_KEY", "env-key")
    assert resolve_api_key() == "env-key"
    monkeypatch.setenv("THERMOWORKS_API_KEY", " ")
    assert resolve_api_key() == "saved-key"


def test_cli_does_not_treat_old_credentials_as_an_api_key(monkeypatch, capsys):
    monkeypatch.delenv("THERMOWORKS_API_KEY", raising=False)
    monkeypatch.setenv("THERMOWORKS_EMAIL", "user@example.com")
    monkeypatch.setenv("THERMOWORKS_PASSWORD", "secret")
    _set_devices(
        monkeypatch,
        [{"module": "thermoworks_cloud", "config": {"email": "user@example.com", "password": "secret"}}],
    )
    monkeypatch.setattr(thermoworks_list, "gather_readings", lambda *_: pytest.fail("unexpected cloud request"))

    with pytest.raises(SystemExit) as exc:
        thermoworks_list.main([])
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert "THERMOWORKS_API_KEY" in output.err
    assert "secret" not in output.err


@pytest.mark.parametrize("flag", ["--api-key", "--password"])
def test_cli_rejects_command_line_secrets_without_echoing_them(capsys, flag):
    with pytest.raises(SystemExit) as exc:
        thermoworks_list.main([flag, "secret"])
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert "THERMOWORKS_API_KEY" in output.err
    assert "secret" not in output.err


@pytest.mark.parametrize(
    ("error", "exit_code", "hint"),
    [
        (ApiAuthenticationError("secret"), 2, "rejected"),
        (RateLimitError("secret", retry_after=42), 1, "42 seconds"),
        (RateLimitError("secret"), 1, "later"),
        (RuntimeError("secret"), 1, "ThermoWorks Cloud"),
    ],
)
def test_cli_cloud_errors_do_not_expose_api_key(monkeypatch, capsys, error, exit_code, hint):
    async def gather_readings(api_key):
        raise error

    monkeypatch.setenv("THERMOWORKS_API_KEY", "secret")
    monkeypatch.setattr(thermoworks_list, "gather_readings", gather_readings)
    assert thermoworks_list.main(["--json"]) == exit_code
    output = capsys.readouterr()
    assert output.out == ""
    assert hint in output.err
    assert "secret" not in output.err
