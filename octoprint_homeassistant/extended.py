# coding=utf-8
"""Additional Home Assistant discovery entities for the selected job and printer."""

from contextlib import closing
from threading import RLock

MAX_IMAGE_BYTES = 1024 * 1024


def controls(profile, settings):
    """Build the allowlist shared by discovery and command validation."""
    result = {
        "start": ("Start selected print", None),
        "restart_job": ("Restart paused print", None),
        "feed": ("Print speed", (10, 150)),
        "flow": ("Flow", (50, 150)),
    }
    for axes in ("x", "y", "z", "xyz"):
        result["home_" + axes] = ("Home " + axes.upper(), None)
    for heater in ["tool{}".format(i) for i in range(profile["extruder"]["count"])] + (
        ["bed"] if profile.get("heatedBed") else []
    ):
        key = "bed_limit" if heater == "bed" else "tool_limit"
        try:
            limit = int(settings.get([key]))
        except (ValueError, TypeError):
            continue
        if 0 < limit <= (150 if heater == "bed" else 350):
            result[heater] = (heater.capitalize() + " setpoint", (0, limit))
    return result


def execute(printer, action, payload, limits):
    """Only accept the declared payloads in the appropriate printer state."""
    if not printer.is_operational():
        return
    if limits:
        value = float(payload)
        if not (limits[0] <= value <= limits[1] and value.is_integer()):
            return
        if action in ("feed", "flow"):
            if printer.is_printing():
                method = printer.feed_rate if action == "feed" else printer.flow_rate
                method(int(value))
        else:
            printer.set_temperature(action, int(value))
        return
    if payload != b"PRESS":
        return
    if action == "restart_job":
        if printer.is_paused():
            printer.start_print()
        return
    if not printer.is_ready() or printer.is_printing() or printer.is_paused():
        return
    if action == "start":
        job = printer.get_current_data().get("job") or {}
        if (job.get("file") or {}).get("path"):
            printer.start_print()
    elif action.startswith("home_"):
        printer.home(list(action[5:]))


class ExtendedDiscovery(object):
    def __init__(self, plugin):
        self.plugin = plugin
        self.lock = RLock()
        self.preview_enabled = False
        self.subscribed = set()
        self.routes = {}
        self.started = None
        self.file_key = None
        self.layer_height = None
        self.device = None
        self.preview_key = None

    def _entities(self):
        p = self.plugin
        if not p._settings.get_boolean(["extended_controls"]):
            return {}
        return controls(
            p._printer_profile_manager.get_current_or_default(), p._settings
        )

    def _receive(self, topic, message, retained=None, **kwargs):
        action = self.routes.get(topic)
        if retained or not action:
            return
        try:
            allowed = self._entities()
            if action in allowed:
                execute(self.plugin._printer, action, message, allowed[action][1])
        except (ValueError, TypeError, OverflowError):
            self.plugin._logger.warning("Invalid MQTT value for %s", action)
        except Exception:
            self.plugin._logger.exception("Could not execute %s", action)

    def _config(self, domain, key, name, **values):
        uid = self.node + "_EXT_" + key.upper()
        topic = "{}/{}/{}/config".format(self.prefix, domain, uid)
        values.update(name=name, uniq_id=uid, device=self.device)
        self.plugin._generate_sensor(topic, values)
        return topic

    def register(self, device):
        with self.lock:
            self._register(device)

    def _register(self, device):
        p = self.plugin
        self.device = device
        self.node = p._settings.get(["node_id"])
        self.prefix = p._settings.get(["discovery_topic"])
        self.preview_key = None
        enabled = p._settings.get_boolean(["publish_preview"])
        if self.preview_enabled and not enabled:
            self._clear_preview()
            p.mqtt_publish(
                "{}/image/{}_EXT_PREVIEW/config".format(self.prefix, self.node),
                "",
                retained=True,
            )
        self.preview_enabled = enabled
        state = "~" + p._generate_topic("hassTopic", "printing")
        for key, name, unit in (
            ("path", "Selected file", None),
            ("size", "File size", "B"),
            ("started", "Print started", None),
            ("layer_height", "Layer height", "mm"),
            ("filament", "Estimated filament", "mm"),
        ):
            options = {}
            if unit:
                options["unit_of_meas"] = unit
            if key == "started":
                options["dev_cla"] = "timestamp"
            self._config(
                "sensor",
                key,
                name,
                stat_t=state,
                val_tpl="{{ value_json.ha_job." + key + " | default(none) }}",
                **options,
            )
        self._config(
            "binary_sensor",
            "error",
            "Printer error",
            dev_cla="problem",
            stat_t=state,
            val_tpl="{{ 'ON' if value_json.state.flags.error else 'OFF' }}",
        )
        routes = {}
        configs = set()
        for action, (name, limits) in self._entities().items():
            topic = p._generate_topic("controlTopic", action, full=True)
            routes[topic] = action
            if topic not in self.subscribed:
                p.mqtt_subscribe(topic, self._receive)
                self.subscribed.add(topic)
            if not limits:
                config = self._config(
                    "button", action, name, cmd_t=topic, pl_prs="PRESS"
                )
            else:
                options = {"min": limits[0], "max": limits[1], "step": 1, "mode": "box"}
                if action in ("flow", "feed"):
                    options.update(unit_of_meas="%", optimistic=True)
                else:
                    options.update(
                        unit_of_meas="°C",
                        dev_cla="temperature",
                        stat_t="~" + p._generate_topic("temperatureTopic", action),
                        val_tpl="{{ value_json.target }}",
                    )
                config = self._config("number", action, name, cmd_t=topic, **options)
            configs.add(config)
        self.routes = routes
        for stale in getattr(self, "configs", set()) - configs:
            p.mqtt_publish(stale, "", retained=True)
        self.configs = configs

    def selection_changed(self):
        with self.lock:
            self.started = None
            self.file_key = self.preview_key = None

    def update(self, data):
        with self.lock:
            self._update(data)

    def _update(self, data):
        job = data.get("job") or {}
        file = job.get("file") or {}
        path = file.get("path")
        key = (file.get("origin"), path, file.get("date"), file.get("size"))
        if key != self.file_key:
            self.file_key = key
            self.layer_height = None
            if path and key[0] == "local":
                try:
                    metadata = (
                        self.plugin._file_manager.get_metadata("local", path) or {}
                    )
                    analysis = metadata.get("analysis") or {}
                    slicer = metadata.get("slicer_settings") or {}
                    self.layer_height = (
                        analysis.get("layerHeight")
                        or metadata.get("layer_height")
                        or slicer.get("layer_height")
                    )
                except Exception:
                    self.plugin._logger.debug("No layer metadata", exc_info=True)
        filament = job.get("filament") or {}
        lengths = [
            v["length"]
            for v in (filament.values() if isinstance(filament, dict) else [])
            if isinstance(v, dict) and isinstance(v.get("length"), (int, float))
        ]
        data["ha_job"] = {
            "path": path,
            "size": file.get("size"),
            "started": self.started,
            "layer_height": self.layer_height,
            "filament": sum(lengths) if lengths else None,
        }
        if self.preview_enabled and key != self.preview_key:
            try:
                self._preview(key)
                self.preview_key = key
            except Exception:
                self.plugin._logger.exception("Unable to publish print preview")

    def _clear_preview(self):
        p = self.plugin
        p.mqtt_publish(
            p._generate_topic("hassTopic", "preview_available", full=True),
            "offline",
            retained=True,
        )
        p.mqtt_publish(
            p._generate_topic("hassTopic", "preview", full=True),
            b"",
            retained=True,
            raw_data=True,
        )

    def _preview(self, key):
        p = self.plugin
        read = getattr(p._file_manager, "read_thumbnail", None)
        if not read:
            return
        available = p._generate_topic("hassTopic", "preview_available", full=True)
        image = p._generate_topic("hassTopic", "preview", full=True)
        self._clear_preview()
        if not key[1] or key[0] != "local":
            return
        result = read("local", key[1])
        if not result:
            return
        meta, stream = result
        with closing(stream):
            if meta.mime not in ("image/png", "image/jpeg", "image/webp"):
                return
            content = stream.read(MAX_IMAGE_BYTES + 1)
        if not content or len(content) > MAX_IMAGE_BYTES:
            return
        self._config(
            "image",
            "preview",
            "Model preview",
            image_topic=image,
            content_type=meta.mime,
            avty=[{"t": available}],
            availability_mode="all",
        )
        p.mqtt_publish(image, content, retained=True, raw_data=True)
        p.mqtt_publish(available, "online", retained=True)
