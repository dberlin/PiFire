"""Schema v6 hands MPC's identification switch back to the shipped default."""

from copy import deepcopy

from common.settings_migration import _apply_shape_migrations, _clear_mpc_identification_choice
from common.settings_schema import SETTINGS_SCHEMA_VERSION
from tests.fakes.current_contracts import current_settings_payload

#: A completed fit -- update_mpc's free set, all moved together. The surviving
#: neighbour has to be one, because v10 returns anything less to the defaults,
#: and a neighbour whose expected value IS the default could not tell a
#: preserved setting apart from a deleted one.
FITTED_PASTE = {"K_Q": 412.0, "C_c": 268.0, "theta": 63.5}


def _v5_settings(stored):
    return {
        "schema_version": 5,
        "controller": {
            "selected": "mpc",
            "config": {
                "mpc": {"enable_identification": stored, **FITTED_PASTE, "policy": "nlp"},
                "pid": {"PB": 60.0, "cycle": 17},
                "pid_sp": {"PB": 51.0, "cycle": 23},
            },
        },
        "cycle_data": {"u_min": 0.1, "u_max": 0.9},
        "globals": {"grill_name": "Learning Grill"},
    }


def test_learning_switches_ship_on():
    defaults = current_settings_payload()["controller"]["config"]

    assert defaults["mpc"]["enable_identification"] is True
    assert defaults["pid_sp"]["enable_identification"] is True


def test_current_schema_includes_v6_identification_choice_removal():
    settings = _v5_settings(False)

    assert _apply_shape_migrations(settings, SETTINGS_SCHEMA_VERSION) is True

    assert settings == {
        "schema_version": SETTINGS_SCHEMA_VERSION,
        "controller": {
            "selected": "mpc",
            "config": {
                "adaptive_hybrid": {"plateau_trim": False},
                "mpc": dict(FITTED_PASTE),
                "pid": {"PB": 60.0, "cycle": 17},
                "pid_sp": {
                    "PB": 51.0,
                    "cycle": 23,
                    "enable_identification": True,
                },
            },
        },
        "cycle_data": {"u_min": 0.1, "u_max": 0.9},
        "globals": {"grill_name": "Learning Grill"},
    }


def test_a_stored_choice_goes_whichever_way_it_was_set():
    """Removal is not conditional on the stored value.

    An install that was already learning and one that was not both end up on
    the shipped default, which is the only way this migration can be described
    in one sentence -- and the two cases are otherwise indistinguishable to the
    operator, since both were reading the same word off the same switch.
    """
    for stored in (False, True):
        settings = _v5_settings(stored)
        assert _clear_mpc_identification_choice(settings) is True
        assert "enable_identification" not in settings["controller"]["config"]["mpc"]


def test_identification_removal_is_idempotent_and_preserves_other_settings():
    settings = _v5_settings(False)

    assert _clear_mpc_identification_choice(settings) is True
    once = deepcopy(settings)
    assert _clear_mpc_identification_choice(settings) is False
    assert settings == once


def _v11_settings(pid_sp_choice=...):
    pid_sp = {"PB": 51.0, "cycle": 23}
    if pid_sp_choice is not ...:
        pid_sp["enable_identification"] = pid_sp_choice
    return {
        "schema_version": 11,
        "controller": {
            "selected": "pid_sp",
            "config": {
                "mpc": {"enable_identification": False, **FITTED_PASTE},
                "pid": {"PB": 60.0, "cycle": 17},
                "pid_sp": pid_sp,
            },
        },
        "cycle_data": {"u_min": 0.1, "u_max": 0.9},
        "globals": {"grill_name": "Learning Grill"},
    }


def test_v12_inserts_pid_sp_learning_only_when_key_is_absent():
    settings = _v11_settings()
    expected = deepcopy(settings)
    expected["schema_version"] = SETTINGS_SCHEMA_VERSION
    expected["controller"]["config"]["adaptive_hybrid"] = {"plateau_trim": False}
    expected["controller"]["config"]["pid_sp"]["enable_identification"] = True

    assert _apply_shape_migrations(settings, SETTINGS_SCHEMA_VERSION) is True

    assert settings == expected
    assert settings["controller"]["config"]["mpc"]["enable_identification"] is False


def test_v12_preserves_each_explicit_pid_sp_learning_choice():
    for stored in (False, True):
        settings = _v11_settings(stored)
        expected = deepcopy(settings)
        expected["schema_version"] = SETTINGS_SCHEMA_VERSION
        expected["controller"]["config"]["adaptive_hybrid"] = {"plateau_trim": False}

        assert _apply_shape_migrations(settings, SETTINGS_SCHEMA_VERSION) is True

        assert settings == expected
        assert settings["controller"]["config"]["pid_sp"]["enable_identification"] is stored
        assert settings["controller"]["config"]["mpc"]["enable_identification"] is False


def test_v12_pid_sp_learning_shape_migration_is_idempotent():
    settings = _v11_settings()

    assert _apply_shape_migrations(settings, SETTINGS_SCHEMA_VERSION) is True
    once = deepcopy(settings)
    assert _apply_shape_migrations(settings, SETTINGS_SCHEMA_VERSION) is False
    assert settings == once
