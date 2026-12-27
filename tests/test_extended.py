"""Run without a broker or printer with python3 -m unittest discover -s tests."""

import io
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "octoprint_homeassistant"))
from extended import MAX_IMAGE_BYTES, ExtendedDiscovery


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.plugin = p = Mock()
        self.options = {
            "node_id": "ABC",
            "discovery_topic": "ha",
            "extended_controls": True,
            "publish_preview": True,
            "bed_limit": 90,
            "tool_limit": 240,
        }
        p._settings.get.side_effect = lambda path: self.options[path[0]]
        p._settings.get_boolean.side_effect = p._settings.get.side_effect
        p._generate_topic.side_effect = lambda kind, key, full=False: (
            ("test/" if full else "") + kind + "/" + key
        )
        self.profile = {"extruder": {"count": 1}, "heatedBed": True}
        p._printer_profile_manager.get_current_or_default.return_value = self.profile
        self.printer = printer = p._printer
        printer.is_ready.return_value = printer.is_operational.return_value = True
        printer.is_printing.return_value = printer.is_paused.return_value = False
        self.file = {"origin": "local", "path": "sub/æ.gcode", "size": 456, "date": 1}
        self.data = {"job": {"file": self.file, "filament": {"tool0": {"length": 123}}}}
        printer.get_current_data.return_value = self.data
        self.manager = p._file_manager
        self.manager.get_metadata.return_value = {"analysis": {"layerHeight": 0.2}}
        self.manager.read_thumbnail.return_value = (
            SimpleNamespace(mime="image/png"),
            io.BytesIO(b"preview"),
        )
        self.ext = ExtendedDiscovery(p)
        self.device = {"ids": "ABC", "name": "Printer"}
        self.ext.register(self.device)

    def send(self, command, payload=b"PRESS", retained=False):
        topic = "test/controlTopic/" + command
        callbacks = [
            c.args[1]
            for c in self.plugin.mqtt_subscribe.call_args_list
            if c.args[0] == topic
        ]
        self.assertEqual(len(callbacks), 1)
        callbacks[0](topic, payload, retained=retained, qos=0)

    def test_registration(self):
        self.ext.register(self.device)
        self.send("home_xyz")
        self.printer.home.assert_called_once_with(["x", "y", "z"])
        self.assertEqual(self.plugin.mqtt_subscribe.call_count, 10)
        self.options["extended_controls"] = False
        self.ext.register(self.device)
        self.send("home_x")
        self.assertEqual(self.printer.home.call_count, 1)
        self.plugin.mqtt_publish.assert_any_call(
            "ha/button/ABC_EXT_HOME_X/config", "", retained=True
        )

    def test_motion(self):
        self.send("home_x", retained=True)
        self.send("home_z", b"INVALID")
        self.printer.is_printing.return_value = True
        self.send("home_y")
        self.send("start")
        self.printer.home.assert_not_called()
        self.printer.start_print.assert_not_called()
        self.send("feed", b"105.0")
        self.send("flow", b"97")
        self.printer.feed_rate.assert_called_once_with(105)
        self.printer.flow_rate.assert_called_once_with(97)

    def test_start(self):
        self.send("restart_job")
        self.send("start", retained=True)
        self.file["path"] = None
        self.send("start")
        self.printer.start_print.assert_not_called()
        self.file["path"] = "part.gcode"
        self.send("start")
        self.printer.start_print.assert_called_once_with()
        self.printer.is_paused.return_value = True
        self.send("start")
        self.send("restart_job")
        self.assertEqual(self.printer.start_print.call_count, 2)

    def test_limits(self):
        for value in (b"NaN", b"inf", b"235.5", b"241", b"bad", b"-1"):
            self.send("tool0", value)
        self.send("bed", b"91")
        self.send("tool0", b"235", retained=True)
        self.send("tool0", b"235.0")
        self.send("bed", b"0")
        self.profile["heatedBed"] = False
        self.send("bed", b"50")
        self.options["tool_limit"] = 0
        self.send("tool0", b"200")
        self.assertEqual(
            self.printer.set_temperature.call_args_list,
            [call("tool0", 235), call("bed", 0)],
        )

    def test_preview(self):
        self.ext.update(self.data)
        self.ext.update(self.data)
        self.manager.read_thumbnail.assert_called_once_with("local", "sub/æ.gcode")
        self.assertTrue(self.manager.read_thumbnail.return_value[1].closed)
        self.plugin.mqtt_publish.assert_any_call(
            "test/hassTopic/preview", b"preview", retained=True, raw_data=True
        )
        self.assertEqual(self.data["ha_job"]["filament"], 123)
        self.assertEqual(self.data["ha_job"]["layer_height"], 0.2)
        self.file["date"] = 2
        self.manager.read_thumbnail.return_value = None
        self.ext.update(self.data)
        self.assertEqual(self.manager.read_thumbnail.call_count, 2)
        self.plugin.mqtt_publish.assert_called_with(
            "test/hassTopic/preview", b"", retained=True, raw_data=True
        )
        self.file["origin"] = "sdcard"
        self.ext.update(self.data)
        self.assertEqual(self.manager.read_thumbnail.call_count, 2)

    def test_preview_limits(self):
        self.manager.read_thumbnail.return_value = (
            SimpleNamespace(mime="image/png"),
            io.BytesIO(b"x" * (MAX_IMAGE_BYTES + 1)),
        )
        self.ext.update(self.data)
        self.assertEqual(self.plugin.mqtt_publish.call_count, 2)
        self.options["publish_preview"] = False
        self.ext.register(self.device)
        self.ext.update(self.data)
        self.assertEqual(self.manager.read_thumbnail.call_count, 1)

    def test_older_octoprint(self):
        del self.manager.read_thumbnail
        self.manager.get_metadata.side_effect = OSError("missing metadata")
        self.ext.update(self.data)
        self.assertIsNone(self.data["ha_job"]["layer_height"])
        self.assertEqual(self.data["ha_job"]["path"], "sub/æ.gcode")
        self.plugin.mqtt_publish.assert_not_called()

    def test_invalid_preview(self):
        self.manager.read_thumbnail.side_effect = OSError("missing preview")
        self.ext.update(self.data)
        self.assertEqual(self.data["ha_job"]["size"], 456)
        self.plugin.mqtt_publish.assert_called_with(
            "test/hassTopic/preview", b"", retained=True, raw_data=True
        )
        self.manager.read_thumbnail.side_effect = None
        self.ext.update(self.data)
        self.plugin.mqtt_publish.assert_called_with(
            "test/hassTopic/preview_available", "online", retained=True
        )

    def test_empty_job_and_disabled_controls(self):
        self.options.update(extended_controls=False, publish_preview=False)
        self.ext.register(self.device)
        data = {"job": {"file": None, "filament": None}}
        self.ext.update(data)
        self.assertIsNone(data["ha_job"]["path"])
        self.assertIsNone(data["ha_job"]["filament"])
        self.assertEqual(self.ext.routes, {})
        self.manager.read_thumbnail.assert_not_called()
        self.send("start")
        self.printer.start_print.assert_not_called()

    def test_offline(self):
        self.printer.is_operational.return_value = False
        for action in ("home_xyz", "start", "restart_job"):
            self.send(action)
        self.send("bed", b"60")
        self.printer.home.assert_not_called()
        self.printer.start_print.assert_not_called()
        self.printer.set_temperature.assert_not_called()
