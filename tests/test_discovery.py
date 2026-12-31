from unittest.mock import Mock, call

import pytest
from jinja2 import Template


@pytest.fixture
def configs(plugin, mqtt, profile, settings):
    settings.set(["plugins", "mqtt", "publish", "baseTopic"], "workshop/", force=True)
    profile["extruder"]["count"] = 2
    profile["heatedChamber"] = True
    plugin.on_after_startup()
    result = {}
    for (topic, data), options in mqtt.publish.call_args_list:
        if not topic.endswith("/config"):
            continue
        uid = data["uniq_id"]
        assert uid not in result
        assert topic.endswith(f"/{uid}/config")
        assert options == {"allow_queueing": True}
        result[uid] = data
    return result


def test_device_identity_availability_and_topics(configs, mqtt):
    commands = {c.args[0] for c in mqtt.subscribe.call_args_list}
    availability = {"t": "~mqtt", "pl_avail": "connected", "pl_not_avail": "disconnected"}
    for config in configs.values():
        assert config["device"] == {
            "ids": "ABCDEF",
            "name": "OctoPrint",
            "mf": "Clifford Roche",
            "mdl": "HomeAssistant Discovery for OctoPrint",
            "sw": "HomeAssistant Discovery for OctoPrint 1.2.3",
        }
        assert config["~"] == "workshop/"
        assert availability in config["avty"]
        if "cmd_t" in config:
            command = config["cmd_t"].replace("~", config["~"])
            assert command in commands

    assert configs["ABCDEF_EVENT"]["stat_t"] == "~event/+"
    assert configs["ABCDEF_PRINTING_P"]["stat_t"] == "~progress/printing"
    assert configs["ABCDEF_SLICING_F"]["stat_t"] == "~progress/slicing"
    assert configs["ABCDEF_PRINTING_FS"]["unit_of_meas"] == "B"
    assert configs["ABCDEF_ERROR"]["dev_cla"] == "problem"
    for heater in ("tool0", "tool1", "bed", "chamber"):
        for suffix, field in [("", "actual"), ("_TARGET", "target")]:
            sensor = configs["ABCDEF_" + heater.upper() + suffix]
            assert sensor["stat_t"] == "~temperature/" + heater
            assert sensor["unit_of_meas"] == "°C"
            assert Template(sensor["val_tpl"]).render(value_json={field: 123.4}) == "123.4"


def test_discovered_home_buttons_drive_the_advertised_axes(configs, mqtt, printer):
    callbacks = dict(c.args for c in mqtt.subscribe.call_args_list)
    for axes in ("x", "y", "z", "xyz"):
        button = configs["ABCDEF_HOME_" + axes.upper()]
        topic = button["cmd_t"].replace("~", button["~"])
        callbacks[topic](topic, button["pl_prs"].encode())
        printer.home.assert_called_once_with(list(axes))
        printer.home.reset_mock()


@pytest.mark.parametrize(
    "flags,path,available",
    [
        ({"ready": True}, "cube.gcode", {"START_PRINT", "HOME_XYZ"}),
        ({"paused": True}, "cube.gcode", {"RESTART_PRINT"}),
        ({"ready": True, "printing": True}, "cube.gcode", set()),
        ({"ready": True}, None, {"HOME_XYZ"}),
        ({"operational": False}, "cube.gcode", set()),
    ],
)
def test_button_availability_templates(configs, flags, path, available):
    state = {
        "flags": {"operational": True, "printing": False, "ready": False, "paused": False, **flags}
    }
    data = {"state": state, "job": {"file": {"path": path}}}
    for button in ("START_PRINT", "RESTART_PRINT", "HOME_XYZ"):
        config = configs["ABCDEF_" + button]
        assert config["avty_mode"] == "all"
        status = Template(config["avty"][0]["val_tpl"]).render(value_json=data)
        assert status == ("online" if button in available else "offline")


def test_settings_save_refreshes_state_and_moves_subscriptions(started, mqtt, settings, printer):
    old = [
        (topic, cb) for (topic, cb), _ in mqtt.subscribe.call_args_list if topic != "octoPrint/mqtt"
    ]
    settings.set(["plugins", "mqtt", "publish", "controlTopic"], "new/{control}", force=True)
    settings.set(["plugins", "mqtt", "broker", "retain"], False, force=True)
    mqtt.subscribe.reset_mock()
    started.on_settings_save({"node_name": "Workshop"})
    assert mqtt.unsubscribe.call_args_list == [call(cb, topic) for topic, cb in old]
    assert mqtt.subscribe.call_args_list == [
        call(topic.replace("hassControl/", "new/"), cb) for topic, cb in old
    ]
    published = {topic: data for (topic, data), _ in mqtt.publish.call_args_list}
    assert published["homeassistant/sensor/ABCDEF_EVENT/config"]["device"]["name"] == "Workshop"
    assert published["homeassistant/button/ABCDEF_STOP/config"]["cmd_t"] == "~new/stop"
    assert published["octoPrint/hass/Connected"] == "Connected"
    mqtt.publish_with_timestamp.assert_called_once_with(
        "octoPrint/hass/printing", printer.get_current_data.return_value, allow_queueing=True
    )
    mqtt.reset_mock()
    started.on_settings_save({})
    mqtt.subscribe.assert_not_called()
    mqtt.unsubscribe.assert_not_called()


@pytest.mark.parametrize("prefix", ["bad/+/", "bad/#/"])
def test_wildcard_rejected_before_control_registration(started, mqtt, settings, prefix):
    settings.set(["plugins", "mqtt", "publish", "controlTopic"], prefix, force=True)
    mqtt.reset_mock()
    with pytest.raises(ValueError, match="wildcards"):
        started._generate_device_controls(subscribe=True)
    assert not mqtt.mock_calls


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_failed_subscription_is_removed_and_can_retry(started, mqtt, cleanup_fails, caplog):
    callback = Mock()
    mqtt.subscribe.side_effect = ValueError("rejected")
    if cleanup_fails:
        mqtt.unsubscribe.side_effect = RuntimeError("offline")
    with pytest.raises(ValueError, match="rejected"):
        started._subscribe_control_topic("new", callback)
    mqtt.unsubscribe.assert_called_once_with(callback, "new")
    assert ("Failed to clean up" in caplog.text) is cleanup_fails
    mqtt.subscribe.side_effect = None
    mqtt.subscribe.reset_mock()
    started._subscribe_control_topic("new", callback)
    mqtt.subscribe.assert_called_once_with("new", callback)


def test_without_unsubscribe_only_successful_current_callback_runs(plugin, helpers, mqtt):
    del helpers["mqtt"]["mqtt_unsubscribe"]
    plugin.on_after_startup()
    mqtt.subscribe.reset_mock()
    callback = Mock()
    mqtt.subscribe.side_effect = [ValueError("rejected"), None, None]
    with pytest.raises(ValueError):
        plugin._subscribe_control_topic("first", callback)
    plugin._subscribe_control_topic("first", callback)
    plugin._subscribe_control_topic("second", callback)
    failed, first, second = [c.args[1] for c in mqtt.subscribe.call_args_list]
    first("first", b"stale")
    second("second", b"current", qos=1)
    plugin._subscribe_control_topic("first", callback)
    failed("first", b"failed")
    first("first", b"active again")
    assert mqtt.subscribe.call_count == 3
    assert callback.call_args_list == [
        call("second", b"current", qos=1),
        call("first", b"active again"),
    ]
