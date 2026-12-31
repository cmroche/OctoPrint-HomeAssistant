from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from octoprint.plugin import PluginSettings
from octoprint.settings import Settings

import octoprint_homeassistant as ha


@pytest.fixture
def settings(tmp_path, monkeypatch):
    settings = Settings(basedir=str(tmp_path))
    monkeypatch.setattr(ha, "settings", lambda: settings)
    return settings


@pytest.fixture
def timers(monkeypatch):
    factory = Mock(side_effect=lambda *args: Mock())
    monkeypatch.setattr(ha, "RepeatedTimer", factory)
    return factory


@pytest.fixture
def printer():
    printer = Mock()
    printer.is_operational.return_value = True
    printer.is_ready.return_value = True
    printer.is_printing.return_value = False
    printer.is_paused.return_value = False
    printer.get_current_connection.return_value = ("Operational", None, None, None)
    printer.get_current_job.return_value = {
        "file": {"origin": "local", "path": "cube.gcode"},
        "estimatedPrintTime": 7200,
    }
    printer.get_current_data.return_value = {
        "job": printer.get_current_job.return_value,
        "progress": {"printTime": 65.9, "printTimeLeft": 3661.2},
    }
    return printer


@pytest.fixture
def profile():
    return {"extruder": {"count": 1}, "heatedBed": True, "heatedChamber": False}


@pytest.fixture
def mqtt():
    return Mock(spec=["publish", "publish_with_timestamp", "subscribe", "unsubscribe"])


@pytest.fixture
def helpers(mqtt):
    return {
        "mqtt": {
            "mqtt_publish": mqtt.publish,
            "mqtt_publish_with_timestamp": mqtt.publish_with_timestamp,
            "mqtt_subscribe": mqtt.subscribe,
            "mqtt_unsubscribe": mqtt.unsubscribe,
        }
    }


@pytest.fixture
def plugin(settings, timers, printer, profile, helpers, monkeypatch):
    def get_helpers(name, *keys):
        available = helpers.get(name)
        if not available or not keys:
            return available
        return {key: available[key] for key in keys if key in available}

    monkeypatch.setattr(ha, "psutil", SimpleNamespace())
    plugin = ha.HomeassistantPlugin()
    plugin._plugin_version = "1.2.3"
    plugin._settings = PluginSettings(
        settings, "homeassistant", plugin.get_settings_defaults().copy()
    )
    plugin._settings.set(["unique_id"], "abcdef12-3456-7890-abcd-ef1234567890")
    plugin._settings.set(["node_id"], "ABCDEF")
    plugin._printer = printer
    plugin._printer_profile_manager = Mock()
    plugin._printer_profile_manager.get_current_or_default.return_value = profile
    plugin._file_manager = Mock()
    plugin._file_manager.read_thumbnail.return_value = None
    plugin._plugin_manager = SimpleNamespace(get_helpers=get_helpers)
    return plugin


@pytest.fixture
def started(plugin, mqtt):
    plugin.on_after_startup()
    mqtt.publish.reset_mock()
    mqtt.publish_with_timestamp.reset_mock()
    return plugin


@pytest.fixture
def send(started, mqtt):
    """Deliver a control message to the callback registered with MQTT."""

    def deliver(command, message, **kwargs):
        callbacks = dict(c.args for c in mqtt.subscribe.call_args_list)
        topic = "octoPrint/hassControl/" + command
        callbacks[topic](topic, message, **kwargs)

    return deliver
