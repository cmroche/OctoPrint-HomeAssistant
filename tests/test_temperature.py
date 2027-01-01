from unittest.mock import call

import pytest


@pytest.mark.parametrize("tool,bed", [(0, 0), (-1, -1), (351, 151)])
def test_disabled_or_unsafe_limits_do_not_expose_controls(started, mqtt, tool, bed):
    started.on_settings_save({"tool_limit": tool, "bed_limit": bed})
    assert not any("/number/" in c.args[0] for c in mqtt.publish.call_args_list)
    assert not any("/temperature/" in c.args[0] for c in mqtt.subscribe.call_args_list)


def test_setpoint_discovery_follows_profile_changes(started, mqtt, profile):
    profile["extruder"]["count"] = 2
    mqtt.subscribe.reset_mock()
    started.on_settings_save({"tool_limit": 350, "bed_limit": 150})
    configs = {
        topic: data for (topic, data), _ in mqtt.publish.call_args_list if "/number/" in topic
    }
    assert len(configs) == mqtt.subscribe.call_count == 3
    for heater, limit in [("tool0", 350), ("tool1", 350), ("bed", 150)]:
        config = configs[f"homeassistant/number/ABCDEF_{heater.upper()}_SETPOINT/config"]
        command = "octoPrint/hassControl/temperature/" + heater
        mqtt.subscribe.assert_any_call(command, started._temperature_callbacks[heater])
        assert config["cmd_t"] == command
        assert config["stat_t"] == "~temperature/" + heater
        assert (config["min"], config["max"], config["step"]) == (0, limit, 1)
        assert config["avty_mode"] == "all"
        assert config["avty"][0]["t"] == "~hass/Connected"

    profile["extruder"]["sharedNozzle"] = True
    profile["heatedBed"] = False
    mqtt.reset_mock()
    started.on_settings_save({})
    mqtt.subscribe.assert_not_called()
    removed = [c for c in mqtt.publish.call_args_list if c.args[1] == ""]
    assert len(removed) == 2
    for heater in ("TOOL1", "BED"):
        assert (
            call(f"homeassistant/number/ABCDEF_{heater}_SETPOINT/config", "", retained=True)
            in removed
        )


@pytest.fixture
def heated(started):
    started.on_settings_save({"tool_limit": 250, "bed_limit": 100})


@pytest.mark.parametrize(
    "heater,payload,target", [("tool0", b"0", 0), ("tool0", b"215.9", 215), ("bed", b"100", 100)]
)
def test_set_temperature(heated, send, printer, heater, payload, target):
    send("temperature/" + heater, payload)
    printer.set_temperature.assert_called_once_with(heater, target)


@pytest.mark.parametrize("payload", [None, b"hot", b"nan", b"inf", b"-1", b"250.1"])
def test_reject_invalid_targets(heated, send, printer, payload):
    send("temperature/tool0", payload)
    printer.set_temperature.assert_not_called()


def test_recheck_heater_safety_on_each_message(heated, started, send, printer):
    send("temperature/bed", b"50", retained=True)
    started._temperature_callbacks["bed"]("old/temperature/bed", b"50")
    printer.is_operational.return_value = False
    send("temperature/bed", b"50")
    printer.is_operational.return_value = True
    started.on_settings_save({"bed_limit": 40})
    send("temperature/bed", b"50")
    started.on_settings_save({"bed_limit": 0})
    send("temperature/bed", b"30")
    printer.set_temperature.assert_not_called()


@pytest.mark.parametrize("with_unsubscribe", [True, False])
def test_temperature_profile_change_on_mqtt_reconnect(
    plugin, helpers, profile, mqtt, printer, with_unsubscribe
):
    if not with_unsubscribe:
        del helpers["mqtt"]["mqtt_unsubscribe"]
    plugin._settings.set(["tool_limit"], 250)
    plugin.on_after_startup()
    topic = "octoPrint/hassControl/temperature/tool1"
    assert not any(c.args[0] == topic for c in mqtt.subscribe.call_args_list)

    profile["extruder"]["count"] = 2
    for _ in range(2):
        plugin._on_mqtt_message("octoPrint/mqtt", b"connected")
        callbacks = [c.args[1] for c in mqtt.subscribe.call_args_list if c.args[0] == topic]
        assert len(callbacks) == 1

    # Deliver one message to every matching subscription, including any duplicates.
    for callback in callbacks:
        callback(topic, b"215")
    printer.set_temperature.assert_called_once_with("tool1", 215)


def test_temperature_rejects_old_prefix_before_rediscovery(heated, settings, send, printer):
    settings.set(["plugins", "mqtt", "publish", "controlTopic"], "new/{control}", force=True)
    send("temperature/bed", b"50")
    printer.set_temperature.assert_not_called()
