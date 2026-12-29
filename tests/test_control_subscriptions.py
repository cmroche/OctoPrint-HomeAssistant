"""Exercise startup and settings saves without an OctoPrint server or MQTT broker."""

import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch


def load_plugin():
    mixins = SimpleNamespace()
    for name in ("Settings", "Template", "Startup", "EventHandler", "Progress", "Wizard"):
        setattr(mixins, name + "Plugin", type(name + "Plugin", (), {}))
    mixins.SettingsPlugin.on_settings_save = Mock()
    with patch.dict(sys.modules, {
        "octoprint": SimpleNamespace(plugin=mixins),
        "octoprint.plugin": mixins,
        "octoprint.settings": Mock(),
        "octoprint.events": Mock(),
        "octoprint.util": Mock(),
        "psutil": Mock(),
    }):
        import octoprint_homeassistant
        return octoprint_homeassistant


plugin = load_plugin()


class ControlSubscriptionsTest(unittest.TestCase):
    def setUp(self):
        self.topics = plugin.MQTT_DEFAULTS["publish"].copy()
        plugin.settings().get.side_effect = lambda path, **kw: self.topics[path[-1]]
        self.subscriptions = []
        self.published = {}
        self.helpers = {
            "mqtt_publish": lambda topic, data, **kw: self.published.update({topic: data}),
            "mqtt_subscribe": lambda topic, cb: self.subscriptions.append((topic, cb)),
            "mqtt_unsubscribe": lambda cb, topic: self.subscriptions.remove((topic, cb)),
        }
        self.app = plugin.HomeassistantPlugin()
        self.app._plugin_version = "test"
        self.app._plugin_manager = Mock()
        self.app._plugin_manager.get_helpers.side_effect = self.get_helpers
        self.app._settings = Mock()
        config = dict(
            plugin.SETTINGS_DEFAULTS, unique_id="id", node_id="TEST",
            tool_limit=250, bed_limit=100,
        )
        self.app._settings.get.side_effect = lambda path: config[path[0]]
        self.app._settings.get_int = self.app._settings.get
        self.app._settings.global_get.return_value = False
        self.app._printer_profile_manager = Mock()
        self.app._printer_profile_manager.get_current_or_default.return_value = {
            "extruder": {"count": 1}, "heatedBed": True, "heatedChamber": False,
        }
        self.printer = self.app._printer = Mock()
        self.printer.get_current_connection.return_value = ("Operational", None, None, None)
        self.printer.get_current_data.return_value = {"progress": {}, "job": {}}
        self.printer.is_ready.return_value = True
        self.printer.is_printing.return_value = False
        self.printer.is_paused.return_value = False

    def get_helpers(self, name, *keys):
        if name == "mqtt":
            return {key: self.helpers[key] for key in keys if key in self.helpers}

    def deliver(self, topic, message=b'["x"]', retained=False):
        for subscribed, callback in self.subscriptions:
            if subscribed == topic:
                callback(topic, message, retained=retained, qos=0)

    def test_saves_and_rediscovery_keep_one_callback_and_refresh_buttons(self):
        self.app.on_after_startup()
        for _ in range(3):
            self.published.clear()
            self.app.on_settings_save({})
            self.assert_buttons()
        self.published.clear()
        self.deliver("octoPrint/mqtt", b"connected")
        self.assert_buttons()
        topics = [topic for topic, _ in self.subscriptions]
        self.assertEqual(len(topics), len(set(topics)))
        self.deliver("octoPrint/hassControl/home")
        self.printer.home.assert_called_once_with(["x"])
        self.deliver("octoPrint/hassControl/connect", b"True")
        self.printer.connect.assert_called_once_with()

    def test_heaters_keep_independent_subscriptions(self):
        self.app.on_after_startup()
        self.app.on_settings_save({})
        self.deliver("octoPrint/hassControl/temperature/tool0", b"200")
        self.printer.set_temperature.assert_called_once_with("tool0", 200)
        self.printer.set_temperature.reset_mock()
        self.deliver("octoPrint/hassControl/temperature/bed", b"60")
        self.printer.set_temperature.assert_called_once_with("bed", 60)

    def assert_buttons(self):
        for axes in ("X", "Y", "Z", "XYZ"):
            button = self.published["homeassistant/button/TEST_HOME_" + axes + "/config"]
            self.assertEqual(button["cmd_t"], "~hassControl/home")
            self.assertEqual(json.loads(button["pl_prs"]), list(axes.lower()))

    def test_unsafe_home_commands_are_ignored(self):
        self.app.on_after_startup()
        home = "octoPrint/hassControl/home"
        self.deliver(home, retained=True)
        self.deliver(home, b'["invalid"]')
        for flag in ("is_ready", "is_printing", "is_paused"):
            with patch.object(self.printer, flag, return_value=flag != "is_ready"):
                self.deliver(home)
        self.printer.home.assert_not_called()

    def test_topic_change_removes_old_subscription(self):
        self.app.on_after_startup()
        self.check_topic_changes()
        self.assertNotIn("other/hassControl/home", [t for t, _ in self.subscriptions])

    def test_topic_change_without_unsubscribe_reuses_old_subscription(self):
        del self.helpers["mqtt_unsubscribe"]
        self.app.on_after_startup()
        self.check_topic_changes()

    def check_topic_changes(self):
        old, new = "octoPrint/", "other/"
        for active, inactive in ((new, old), (old, new)):
            self.topics["baseTopic"] = active
            self.app.on_settings_save({})
            topics = [topic for topic, _ in self.subscriptions]
            self.assertEqual(topics.count(active + "hassControl/home"), 1)
            self.printer.home.reset_mock()
            self.deliver(inactive + "hassControl/home")
            self.printer.home.assert_not_called()
            self.deliver(active + "hassControl/home")
            self.printer.home.assert_called_once_with(["x"])
