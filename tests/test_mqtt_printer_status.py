import tempfile
import unittest
from unittest.mock import Mock, patch

from octoprint.plugin import PluginSettings
from octoprint.settings import Settings

import octoprint_homeassistant as ha


STATUS = "octoPrint/hass/printing"
RETAIN = ["plugins", "mqtt", "broker", "retain"]


class PrinterStatusTest(unittest.TestCase):
    def setUp(self):
        plugin = self.plugin = ha.HomeassistantPlugin()
        plugin._plugin_version = "test"
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = Settings(basedir=directory.name)
        self.settings.set(RETAIN, False, force=True)
        settings = patch.object(ha, "settings", return_value=self.settings)
        settings.start()
        self.addCleanup(settings.stop)
        plugin._settings = PluginSettings(
            self.settings, "homeassistant", defaults=dict(plugin.get_settings_defaults())
        )
        plugin._settings.set(["unique_id"], "test")
        plugin._settings.set(["node_id"], "test")
        plugin._printer_profile_manager = Mock()
        plugin._printer_profile_manager.get_current_or_default.return_value = {
            "extruder": {"count": 1},
            "heatedChamber": False,
        }
        plugin._get_cpu_temp = Mock(return_value=42)

        self.printer = plugin._printer = Mock()
        self.printer.get_current_connection.return_value = (
            "Operational", None, None, None
        )
        self.printer.is_printing.return_value = False
        self.printer.is_paused.return_value = False
        self.printer.get_current_data.side_effect = lambda: {
            "state": {
                "text": "Printing" if self.printer.is_printing() else "Operational",
                "flags": {"printing": self.printer.is_printing(), "error": False},
            },
            "progress": {},
            "job": {},
        }

        self.mqtt = Mock()
        plugin._plugin_manager = Mock()
        plugin._plugin_manager.get_helpers.side_effect = [
            dict(
                mqtt_publish=self.mqtt.publish,
                mqtt_publish_with_timestamp=self.mqtt.timestamped,
                mqtt_subscribe=self.mqtt.subscribe,
            ),
            None,
        ]
        with patch.object(ha, "RepeatedTimer", side_effect=[Mock(), Mock()]) as timers:
            plugin.on_after_startup()
        self.assertEqual(timers.call_args.args[:2], (30, plugin.handle_constant_timer))
        plugin.constant_timer.start.assert_called_once_with()
        self.assertEqual(len(self.status_updates()), 1)
        self.mqtt.reset_mock()

    def status_updates(self):
        return [c for c in self.mqtt.timestamped.call_args_list if c.args[0] == STATUS]

    def assert_rediscovery(self):
        topics = [args[0] for _, args, _ in self.mqtt.method_calls]
        configs = [i for i, topic in enumerate(topics) if topic.endswith("/config")]
        self.assertTrue(configs)
        self.assertEqual(topics.count(STATUS), 1)
        self.assertGreater(topics.index(STATUS), max(configs))
        (update,) = self.status_updates()
        self.assertEqual(update.args[1]["state"]["text"], "Operational")
        self.assertFalse(update.args[1]["state"]["flags"]["printing"])
        self.assertEqual(update.kwargs, {"allow_queueing": True})

    def test_settings_save_refreshes_idle_status(self):
        self.plugin.on_settings_save({})
        self.assert_rediscovery()

    def test_mqtt_connected_refreshes_idle_status(self):
        self.plugin._on_mqtt_message("octoPrint/mqtt", b"connected")
        self.assert_rediscovery()

    def test_late_subscriber_gets_idle_status_without_replaying_discovery(self):
        self.plugin._on_mqtt_message("octoPrint/mqtt", b"connected")
        self.mqtt.reset_mock()
        self.printer.get_current_data.reset_mock()
        self.plugin.handle_constant_timer()
        self.mqtt.publish.assert_not_called()
        self.printer.get_current_data.assert_called_once_with()
        self.assertEqual(len(self.status_updates()), 1)
        self.assertFalse(self.status_updates()[0].kwargs.get("allow_queueing", False))

    def test_retained_or_default_settings_need_no_extra_updates(self):
        for retain in (True, None):
            with self.subTest(retain=retain):
                self.settings.set(RETAIN, retain, force=True)
                self.plugin.on_settings_save({})
                self.plugin._on_mqtt_message("octoPrint/mqtt", b"connected")
                self.plugin.handle_constant_timer()
                self.assertEqual(self.status_updates(), [])

    def test_rediscovery_and_progress_report_the_current_print(self):
        self.printer.is_printing.return_value = True
        self.plugin._on_mqtt_message("octoPrint/mqtt", b"connected")
        self.assertEqual(len(self.status_updates()), 1)
        self.plugin.on_print_progress("local", "test.gcode", 25)
        self.assertEqual(len(self.status_updates()), 2)
        for update in self.status_updates():
            self.assertTrue(update.args[1]["state"]["flags"]["printing"])
            self.assertTrue(update.kwargs["allow_queueing"])

    def test_active_and_paused_jobs_use_existing_print_timer(self):
        for printing in (True, False):
            with self.subTest(printing=printing):
                self.mqtt.reset_mock()
                self.printer.is_printing.return_value = printing
                self.printer.is_paused.return_value = not printing
                self.plugin.handle_constant_timer()
                self.assertEqual(self.status_updates(), [])
                self.plugin.handle_timer()
                self.assertEqual(len(self.status_updates()), 1)
                state = self.status_updates()[0].args[1]["state"]
                self.assertEqual(state["flags"]["printing"], printing)
