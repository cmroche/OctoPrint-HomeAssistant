from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from octoprint.events import Events

import octoprint_homeassistant as ha

PRINTING = "octoPrint/hass/printing"
SOC = "octoPrint/temperature/soc"


@pytest.mark.parametrize("sensor", ["coretemp", "cpu-thermal", "cpu_thermal"])
def test_soc_temperature(started, mqtt, monkeypatch, sensor):
    readings = {sensor: [SimpleNamespace(current=45.2)]}
    monkeypatch.setattr(ha.psutil, "sensors_temperatures", lambda: readings, raising=False)
    started.handle_constant_timer()
    mqtt.publish_with_timestamp.assert_called_once_with(
        SOC, {"temperature": 45.2}, allow_queueing=True
    )


@pytest.mark.parametrize("readings", [None, {}, {"other": []}])
def test_unsupported_temperature_sensor(started, mqtt, monkeypatch, readings):
    if readings is not None:
        monkeypatch.setattr(ha.psutil, "sensors_temperatures", lambda: readings, raising=False)
    started.handle_constant_timer()
    mqtt.publish_with_timestamp.assert_called_once_with(
        SOC, {"temperature": None}, allow_queueing=True
    )


def test_progress_formats_durations_and_preserves_original_data(started, mqtt):
    started.on_slicing_progress("slicer", "local", "cube.stl", "local", "cube.gcode", 5)
    mqtt.publish_with_timestamp.assert_not_called()
    started.on_print_progress("local", "cube.gcode", 42)
    mqtt.publish_with_timestamp.assert_called_once_with(
        PRINTING,
        {
            "progress": {
                "printTime": 65.9,
                "printTimeFormatted": "0:01:05",
                "printTimeLeft": 3661.2,
                "printTimeLeftFormatted": "1:01:01",
            },
            "job": {
                "file": {"origin": "local", "path": "cube.gcode"},
                "estimatedPrintTime": 7200,
                "estimatedPrintTimeFormatted": "2:00:00",
            },
        },
        allow_queueing=True,
    )


def test_missing_durations_clear_formatted_values(started, mqtt, printer):
    printer.get_current_data.return_value = {"progress": {"printTime": None}, "job": {}}
    started.handle_timer()
    mqtt.publish_with_timestamp.assert_called_once_with(
        PRINTING,
        {
            "progress": {
                "printTime": None,
                "printTimeFormatted": None,
                "printTimeLeftFormatted": None,
            },
            "job": {"estimatedPrintTimeFormatted": None},
        },
        allow_queueing=True,
    )


@pytest.mark.parametrize(
    "retain,printing,paused,refresh",
    [
        (None, False, False, False),
        (True, False, False, False),
        (False, False, False, True),
        (False, True, False, False),
        (False, False, True, False),
    ],
)
def test_periodic_refresh_only_when_idle_and_unretained(
    started, settings, printer, mqtt, retain, printing, paused, refresh
):
    if retain is not None:
        settings.set(["plugins", "mqtt", "broker", "retain"], retain, force=True)
    printer.is_printing.return_value = printing
    printer.is_paused.return_value = paused
    started.handle_constant_timer()
    expected = [call(SOC, {"temperature": None}, allow_queueing=True)]
    if refresh:
        expected.append(call(PRINTING, printer.get_current_data.return_value, allow_queueing=False))
    assert mqtt.publish_with_timestamp.call_args_list == expected


@pytest.mark.parametrize("message", [b"connected", "connected"])
def test_reconnect_rediscovers_and_queues_unretained_state(
    started, settings, printer, mqtt, message
):
    settings.set(["plugins", "mqtt", "broker", "retain"], False, force=True)
    printer.is_printing.return_value = True
    mqtt.subscribe.reset_mock()
    started._on_mqtt_message("octoPrint/mqtt", message)
    configs = {topic for (topic, _), _ in mqtt.publish.call_args_list}
    assert "homeassistant/sensor/ABCDEF_PRINTING_S/config" in configs
    assert "homeassistant/button/ABCDEF_STOP/config" in configs
    mqtt.subscribe.assert_not_called()
    mqtt.publish_with_timestamp.assert_called_once_with(
        PRINTING, printer.get_current_data.return_value, allow_queueing=True
    )


@pytest.mark.parametrize("message", [b"disconnected", b"\xff"])
def test_other_broker_messages_ignored(started, mqtt, message):
    started._on_mqtt_message("octoPrint/mqtt", message)
    mqtt.publish.assert_not_called()
    mqtt.publish_with_timestamp.assert_not_called()


def test_connection_events_before_and_after_startup(plugin, printer, mqtt):
    plugin.on_event(Events.CONNECTING, {})
    mqtt.publish.assert_not_called()
    plugin.on_after_startup()
    mqtt.reset_mock()
    printer.get_current_connection.return_value = ("Closed", None, None, None)
    plugin.on_event(Events.DISCONNECTED, {})
    mqtt.publish.assert_called_once_with(
        "octoPrint/hass/Connected", "Disconnected", allow_queueing=True
    )
    mqtt.publish_with_timestamp.assert_called_once_with(
        PRINTING, printer.get_current_data.return_value, allow_queueing=True
    )


@pytest.mark.parametrize("end", [Events.PRINT_DONE, Events.PRINT_FAILED, Events.PRINT_CANCELLED])
def test_each_job_gets_a_fresh_timer(started, timers, mqtt, end):
    timers.reset_mock()
    started.on_event(Events.PRINT_STARTED, {})
    first = started.update_timer
    started.on_event(Events.PRINT_STARTED, {})
    timers.assert_called_once_with(60, started.handle_timer)
    first.start.assert_called_once_with()
    mqtt.publish.assert_any_call("octoPrint/hass/is_printing", "True", allow_queueing=True)
    mqtt.publish.assert_any_call("octoPrint/hass/is_paused", "False", allow_queueing=True)

    started.on_event(end, {})
    first.cancel.assert_called_once_with()
    assert started.update_timer is None
    mqtt.publish.assert_called_with("octoPrint/hass/is_printing", "False", allow_queueing=True)

    started.on_event(Events.PRINT_STARTED, {})
    assert started.update_timer is not first
    started.update_timer.start.assert_called_once_with()


def test_pause_resume_updates_flags_without_stopping_timer(started, mqtt):
    started.on_event(Events.PRINT_STARTED, {})
    mqtt.publish.reset_mock()
    started.on_event(Events.PRINT_PAUSED, {})
    started.on_event(Events.PRINT_RESUMED, {})
    assert mqtt.publish.call_args_list == [
        call("octoPrint/hass/is_paused", "True", allow_queueing=True),
        call("octoPrint/hass/is_paused", "False", allow_queueing=True),
    ]
    started.update_timer.cancel.assert_not_called()


def test_timer_failure_allows_retry(started, timers, caplog):
    failed = Mock()
    failed.start.side_effect = RuntimeError("already started")
    replacement = Mock()
    timers.side_effect = [failed, replacement]
    started.on_event(Events.PRINT_STARTED, {})
    assert "Could not start print status timer" in caplog.text
    assert started.update_timer is None
    started.on_event(Events.PRINT_FAILED, {})
    started.on_event(Events.PRINT_STARTED, {})
    assert started.update_timer is replacement
    replacement.start.assert_called_once_with()


def test_job_events_before_constant_timer_do_not_start_a_print_timer(plugin, timers, mqtt):
    plugin.mqtt_publish = mqtt.publish
    plugin.on_event(Events.PRINT_STARTED, {})
    plugin.on_event(Events.PRINT_DONE, {})
    timers.assert_not_called()
    assert plugin.update_timer is None
