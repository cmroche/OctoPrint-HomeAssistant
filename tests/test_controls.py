import logging
from unittest.mock import Mock, call

import pytest


@pytest.mark.parametrize(
    "command,message,action",
    [
        ("stop", b"PRESS", call.commands("M112")),
        ("cancel", b"PRESS", call.cancel_print()),
        ("pause", b"True", call.pause_print()),
        ("pause", b"False", call.resume_print()),
        ("connect", b"True", call.connect()),
        ("connect", b"False", call.disconnect()),
        ("commands", b'["G28", "M105"]', call.commands(["G28", "M105"])),
        ("commands", b"M105", call.commands(b"M105")),
        ("jog", b'{"z":1,"x":-5,"e":3,"speed":120}', call.jog({"z": 1, "x": -5}, 120)),
    ],
)
def test_printer_controls(send, printer, command, message, action):
    printer.reset_mock()
    send(command, message)
    assert printer.mock_calls == [action]


@pytest.mark.parametrize("command", ["stop", "cancel", "pause", "connect", "jog", "home"])
def test_invalid_commands_cannot_move_or_control_printer(send, printer, command, caplog):
    printer.reset_mock()
    send(command, b"bad payload")
    assert caplog.records[-1].levelno == logging.ERROR
    for action in [
        printer.commands,
        printer.cancel_print,
        printer.pause_print,
        printer.resume_print,
        printer.connect,
        printer.disconnect,
        printer.jog,
        printer.home,
    ]:
        action.assert_not_called()


@pytest.mark.parametrize(
    "command,message,method",
    [
        ("connect", b"True", "connect"),
        ("commands", b"M105", "commands"),
    ],
)
def test_printer_failure_is_logged(send, printer, caplog, command, message, method):
    getattr(printer, method).side_effect = RuntimeError("printer offline")
    send(command, message)
    assert "printer offline" in caplog.text


@pytest.mark.parametrize(
    "command,key",
    [
        ("shutdown", "systemShutdownCommand"),
        ("reboot", "systemRestartCommand"),
        ("restart", "serverRestartCommand"),
    ],
)
def test_system_buttons_use_only_configured_commands(
    send, settings, command, key, monkeypatch, caplog
):
    run = Mock()
    monkeypatch.setattr("sarge.run", run)
    settings.set(["server", "commands", key], "test-" + command, force=True)
    send(command, b"ignored")
    run.assert_not_called()
    send(command, b"PRESS")
    run.assert_called_once_with("test-" + command, async_=True)
    run.side_effect = OSError("command failed")
    with caplog.at_level(logging.INFO):
        send(command, b"PRESS")
    assert "command failed" in caplog.text


@pytest.mark.parametrize("message,paused", [(b"START", False), (b"RESTART", True)])
def test_start_selected_file(send, printer, message, paused):
    printer.is_paused.return_value = paused
    printer.is_ready.return_value = not paused
    send("print_job", message)
    printer.start_print.assert_called_once_with()


@pytest.mark.parametrize(
    "command,state",
    [
        (b"START", {"operational": False}),
        (b"START", {"printing": True}),
        (b"START", {"ready": False}),
        (b"START", {"paused": True}),
        (b"RESTART", {"paused": False}),
        (b"RESTART", {"printing": True, "paused": True}),
        (b"PRESS", {}),
    ],
)
def test_job_rejected_in_wrong_state(send, printer, command, state):
    for flag, value in state.items():
        getattr(printer, "is_" + flag).return_value = value
    send("print_job", command)
    printer.start_print.assert_not_called()


@pytest.mark.parametrize("job", [None, {"file": None}, {"file": {"path": ""}}])
def test_start_requires_a_selected_file(send, printer, job):
    printer.get_current_data.return_value["job"] = job
    send("print_job", b"START")
    printer.start_print.assert_not_called()


def test_retained_or_stale_job_commands_are_ignored(started, send, printer):
    send("print_job", b"START", retained=True)
    started._on_print_job("old/hassControl/print_job", b"START")
    printer.start_print.assert_not_called()


def test_home_filters_sorts_and_deduplicates_axes(send, printer):
    send("home", b'["z","x","e","other","x"]')
    printer.home.assert_called_once_with(["e", "x", "z"])


@pytest.mark.parametrize("flag,value", [("ready", False), ("printing", True), ("paused", True)])
def test_home_requires_idle_printer(send, printer, flag, value):
    getattr(printer, "is_" + flag).return_value = value
    send("home", b'["x"]')
    printer.home.assert_not_called()


def test_home_and_jog_ignore_empty_commands(send, printer):
    send("home", b'["x"]', retained=True)
    send("home", b'["unknown"]')
    send("home", b"")
    send("jog", b"")
    printer.home.assert_not_called()
    printer.jog.assert_not_called()
