import uuid
from unittest.mock import Mock, call

import pytest
from octoprint.events import Events

import octoprint_homeassistant as ha


def test_plugin_load_registers_update_hook(monkeypatch):
    monkeypatch.setattr(ha, "__plugin_implementation__", None, raising=False)
    monkeypatch.setattr(ha, "__plugin_hooks__", {}, raising=False)
    ha.__plugin_load__()
    plugin = ha.__plugin_implementation__
    plugin._plugin_version = "3.0"
    update = ha.__plugin_hooks__["octoprint.plugin.softwareupdate.check_config"]()
    info = update["homeassistant"]
    assert info["current"] == info["displayVersion"] == "3.0"
    assert info["type"] == "github_release"
    assert info["pip"].format(target_version="4.0") == (
        "https://github.com/cmroche/OctoPrint-HomeAssistant/archive/4.0.zip"
    )
    assert plugin.get_template_configs() == [{"type": "settings", "custom_bindings": False}]
    assert plugin.get_settings_version() == 2


def test_mac_address_preserves_leading_zeros(plugin, monkeypatch):
    monkeypatch.setattr(uuid, "getnode", lambda: 0x0123456789AB)
    assert plugin._get_mac_address() == "01:23:45:67:89:ab"


@pytest.mark.parametrize(
    "target,uid,expected", [(0, "ab12cd34", None), (1, None, None), (2, "ab12cd34", "AB12CD")]
)
def test_node_id_migration(plugin, target, uid, expected):
    plugin._settings.set(["node_id"], None)
    plugin._settings.set(["unique_id"], uid)
    plugin.on_settings_migrate(target, None)
    assert plugin._settings.get(["node_id"]) == expected


@pytest.mark.parametrize(
    "installed,retain,required", [(True, True, False), (False, False, False), (False, True, True)]
)
def test_wizard(plugin, helpers, settings, installed, retain, required):
    if not installed:
        helpers.clear()
    settings.set(["plugins", "mqtt", "broker", "retain"], retain, force=True)
    assert plugin.is_wizard_required() is required


def test_first_start_persists_identity_and_starts_one_timer(plugin, settings, timers, mqtt):
    plugin._settings.set(["unique_id"], None)
    plugin._settings.set(["node_id"], None)
    plugin.on_after_startup()
    uid = uuid.UUID(plugin._settings.get(["unique_id"]))
    assert uid.version == 4
    settings.load()
    assert plugin._settings.get(["node_id"]) == uid.hex
    assert plugin._settings.get(["unique_id"]) == str(uid)
    mqtt.subscribe.assert_any_call("octoPrint/mqtt", plugin._on_mqtt_message)
    mqtt.publish.assert_has_calls(
        [
            call("octoPrint/mqtt", "connected", allow_queueing=True),
            call("octoPrint/hass/is_printing", "False", allow_queueing=True),
            call("octoPrint/hass/is_paused", "False", allow_queueing=True),
            call("octoPrint/hass/Connected", "Connected", allow_queueing=True),
        ]
    )
    mqtt.publish_with_timestamp.assert_called_once()

    plugin.on_after_startup()
    assert plugin._settings.get(["node_id"]) == uid.hex
    timers.assert_called_once_with(30, plugin.handle_constant_timer, None, None, False)
    plugin.constant_timer.start.assert_called_once_with()


@pytest.mark.parametrize("missing", [None, "mqtt_publish", "mqtt_subscribe"])
def test_missing_mqtt_fails_before_starting_background_work(plugin, helpers, mqtt, timers, missing):
    if missing is None:
        helpers.clear()
    else:
        del helpers["mqtt"][missing]
    with pytest.raises(RuntimeError, match="MQTT"):
        plugin.on_after_startup()
    timers.assert_not_called()
    mqtt.subscribe.assert_not_called()
    mqtt.publish.assert_not_called()


def test_optional_mqtt_helpers_absent(plugin, helpers, mqtt, settings):
    del helpers["mqtt"]["mqtt_publish_with_timestamp"]
    del helpers["mqtt"]["mqtt_unsubscribe"]
    settings.set(["webcam", "timelapseEnabled"], False, force=True)
    plugin.on_after_startup()
    plugin.handle_constant_timer()
    assert not plugin.snapshot_enabled
    mqtt.publish_with_timestamp.assert_not_called()
    mqtt.publish.assert_any_call("octoPrint/mqtt", "connected", allow_queueing=True)


@pytest.fixture
def psu(helpers):
    psu = Mock()
    psu.get_psu_state.return_value = True
    helpers["psucontrol"] = {
        "get_psu_state": psu.get_psu_state,
        "turn_psu_on": psu.turn_psu_on,
        "turn_psu_off": psu.turn_psu_off,
    }
    return psu


@pytest.mark.parametrize("missing", ["get_psu_state", "turn_psu_on", "turn_psu_off"])
def test_partial_psu_helpers_disable_controls(plugin, helpers, psu, mqtt, missing):
    del helpers["psucontrol"][missing]
    plugin.on_after_startup()
    plugin._generate_psu_state()
    assert not plugin.psucontrol_enabled
    assert not psu.mock_calls
    assert all("psu" not in topic for (topic, _), _ in mqtt.subscribe.call_args_list)


def test_psu_discovery_switch_and_state_events(plugin, psu, mqtt, monkeypatch):
    monkeypatch.setattr(
        Events, "PLUGIN_PSUCONTROL_PSU_STATE_CHANGED", "PSUStateChanged", raising=False
    )
    plugin.on_after_startup()
    topic = "octoPrint/hassControl/psu"
    mqtt.subscribe.assert_any_call(topic, plugin._on_psu)
    mqtt.publish.assert_any_call("octoPrint/hass/psu_on", "True", allow_queueing=True)
    plugin._on_psu(topic, b"True")
    plugin._on_psu(topic, b"False")
    plugin._on_psu(topic, b"invalid")
    plugin.on_event(Events.PLUGIN_PSUCONTROL_PSU_STATE_CHANGED, {"isPSUOn": False})
    mqtt.publish.assert_any_call("octoPrint/hass/psu_on", "False", allow_queueing=True)
    assert psu.mock_calls == [call.get_psu_state(), call.turn_psu_on(), call.turn_psu_off()]
    plugin._on_mqtt_message("octoPrint/mqtt", b"connected")
    assert mqtt.subscribe.call_args_list.count(call(topic, plugin._on_psu)) == 1
