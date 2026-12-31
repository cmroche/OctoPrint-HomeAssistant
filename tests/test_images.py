from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from octoprint.events import Events

IMAGE = "octoPrint/hass/preview"
STATUS = "octoPrint/hass/preview_available"
FILE = {"origin": "local", "path": "cube.gcode"}
LIMIT = 1024 * 1024


@pytest.mark.parametrize("mime", ["image/png", "image/jpeg", "image/webp"])
def test_preview_discovered_on_startup(plugin, mqtt, mime):
    plugin._settings.set(["publish_preview"], True)
    data = b"x" * LIMIT
    stream = BytesIO(data)
    plugin._file_manager.read_thumbnail.return_value = (SimpleNamespace(mime=mime), stream)
    plugin.on_after_startup()
    plugin._file_manager.read_thumbnail.assert_called_once_with("local", "cube.gcode")
    assert stream.closed
    mqtt.publish.assert_any_call(
        "octoPrint/hass/preview_enabled", "True", retained=True, allow_queueing=True
    )
    config = dict(c.args for c in mqtt.publish.call_args_list)[
        "homeassistant/image/ABCDEF_PREVIEW/config"
    ]
    assert config["device"]["ids"] == "ABCDEF"
    assert config["image_topic"] == IMAGE
    assert config["content_type"] == mime
    assert config["avty_mode"] == "all"
    assert [item["t"] for item in config["avty"]] == [STATUS, "~mqtt"]
    mqtt.publish.assert_has_calls(
        [
            call(IMAGE, data, retained=True, raw_data=True),
            call(STATUS, "online", retained=True),
        ]
    )


@pytest.fixture
def previews(started, mqtt):
    started.on_settings_save({"publish_preview": True})
    mqtt.publish.reset_mock()
    return started


def test_selection_and_new_job_publish_but_deselection_preserves_preview(previews, mqtt):
    previews._file_manager.read_thumbnail.side_effect = [
        (SimpleNamespace(mime="image/png"), BytesIO(data)) for data in (b"first", b"second")
    ]
    previews.on_event(Events.FILE_SELECTED, FILE)
    previews.on_event(Events.FILE_DESELECTED, {})
    previews.on_event(Events.PRINT_STARTED, FILE)
    previews.on_settings_save({"publish_preview": False})
    images = [c for c in mqtt.publish.call_args_list if c.args[0] == IMAGE]
    assert images == [
        call(IMAGE, content, retained=True, raw_data=True) for content in (b"first", b"second")
    ]
    mqtt.publish.assert_any_call(
        "octoPrint/hass/preview_enabled", "False", retained=True, allow_queueing=True
    )


def test_disabled_preview_clears_retained_image_only_on_new_print(started, mqtt):
    started.on_event(Events.FILE_SELECTED, FILE)
    mqtt.publish.assert_not_called()
    started.on_event(Events.PRINT_STARTED, FILE)
    started._file_manager.read_thumbnail.assert_not_called()
    mqtt.publish.assert_has_calls(
        [
            call(STATUS, "offline", retained=True),
            call(IMAGE, b"", retained=True, raw_data=True),
        ]
    )


@pytest.mark.parametrize(
    "selected", [None, {"origin": "sdcard", "path": "cube.gcode"}, {"origin": "local"}]
)
def test_only_local_files_with_paths_have_previews(previews, mqtt, selected):
    previews._file_manager.read_thumbnail.reset_mock()
    previews.on_event(Events.FILE_SELECTED, selected)
    previews._file_manager.read_thumbnail.assert_not_called()
    mqtt.publish.assert_not_called()


def test_no_thumbnail_clears_previous_preview_on_print_start(previews, mqtt):
    previews.on_event(Events.PRINT_STARTED, FILE)
    mqtt.publish.assert_has_calls(
        [
            call(STATUS, "offline", retained=True),
            call(IMAGE, b"", retained=True, raw_data=True),
        ]
    )


def test_thumbnail_api_missing_or_failing(previews, mqtt, caplog):
    previews._file_manager.read_thumbnail.side_effect = OSError("read failed")
    previews.on_event(Events.FILE_SELECTED, FILE)
    assert "Could not read" in caplog.text
    previews._file_manager = object()
    previews.on_event(Events.FILE_SELECTED, FILE)
    mqtt.publish.assert_not_called()


@pytest.mark.parametrize(
    "mime,size", [("image/svg+xml", 10), ("image/png", 0), ("image/jpeg", LIMIT + 1)]
)
def test_bad_thumbnails_are_closed_and_not_published(previews, mqtt, mime, size):
    stream = BytesIO(b"x" * size)
    previews._file_manager.read_thumbnail.return_value = (SimpleNamespace(mime=mime), stream)
    previews.on_event(Events.FILE_SELECTED, FILE)
    assert stream.closed
    mqtt.publish.assert_not_called()


def test_snapshot_control_fetches_only_on_press(plugin, settings, mqtt, monkeypatch):
    url = "http://camera.invalid/snapshot"
    settings.set(["webcam", "timelapseEnabled"], True, force=True)
    settings.set(["webcam", "snapshot"], url, force=True)
    stream = BytesIO(b"snapshot")
    fetch = Mock(return_value=stream)
    monkeypatch.setattr("urllib.request.urlopen", fetch)
    plugin.on_after_startup()
    topic = "octoPrint/hassControl/camera_snapshot"
    mqtt.subscribe.assert_any_call(topic, plugin._on_camera)
    plugin._on_mqtt_message("octoPrint/mqtt", "connected")
    assert mqtt.subscribe.call_args_list.count(call(topic, plugin._on_camera)) == 1
    mqtt.publish.reset_mock()
    plugin._on_camera(topic, b"invalid")
    plugin._on_camera(topic, b"PRESS")
    fetch.assert_called_once_with(url)
    assert stream.closed
    mqtt.publish.assert_called_once_with(
        "octoPrint/camera", b"snapshot", allow_queueing=False, raw_data=True
    )


def test_disabled_camera_ignores_snapshot_requests(started, mqtt, monkeypatch):
    fetch = Mock()
    monkeypatch.setattr("urllib.request.urlopen", fetch)
    started._on_camera("octoPrint/hassControl/camera_snapshot", b"PRESS")
    fetch.assert_not_called()
    mqtt.publish.assert_not_called()


def test_capture_done_publishes_raw_file(started, mqtt, tmp_path):
    frame = tmp_path / "frame.jpg"
    frame.write_bytes(b"\xff\xd8\xff")
    started.on_event(Events.CAPTURE_DONE, {"file": str(frame)})
    mqtt.publish.assert_called_once_with(
        "octoPrint/camera", b"\xff\xd8\xff", allow_queueing=False, raw_data=True
    )
    mqtt.publish_with_timestamp.assert_called_once()
