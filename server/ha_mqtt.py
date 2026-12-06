"""Home Assistant MQTT Auto-Discovery client and bidirectional state bridge."""

from __future__ import annotations

import asyncio
import json
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from server.config_store import HaMqttConfig

try:
    import paho.mqtt.client as mqtt  # type: ignore[import-untyped]

    _HAS_PAHO_MQTT = True
except ImportError:
    mqtt = None  # type: ignore[assignment]
    _HAS_PAHO_MQTT = False

HA_DISCOVERY_PREFIX = "homeassistant"
HA_DEVICE_ID = "stance_hrzn_01"
HA_LAYOUT_OPTIONS: list[str] = ["dynamic", "1x1", "2x1", "2-big-1-small", "2x2"]
_MANUAL_LAYOUT_FALLBACK: dict[str, str] = {
    "1x2": "2x1",
    "3x1": "2-big-1-small",
    "4x1": "2x2",
}

BACKOFF_SCHEDULE_S = (2.0, 4.0, 8.0, 15.0, 30.0)
MQTT_KEEPALIVE_S = 60

StateSnapshotFn = Callable[[], dict[str, Any]]
ConfigGetterFn = Callable[[], HaMqttConfig]
FlapCmdFn = Callable[[str, Optional[int]], Awaitable[Any]]
DisplayCmdFn = Callable[[str, Optional[int]], Awaitable[Any]]
LayoutCmdFn = Callable[[str], Awaitable[Any]]
LogFn = Callable[[str, str, str], None]
StatusChangeFn = Callable[[], Awaitable[Any]]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_paho_failure(rc_or_reason: Any) -> bool:
    """Normalize paho-mqtt v1 integer rc and v2 ReasonCode failure checks."""
    if hasattr(rc_or_reason, "is_failure"):
        return bool(rc_or_reason.is_failure)
    try:
        return int(rc_or_reason) != 0
    except (TypeError, ValueError):
        return bool(rc_or_reason)


def _create_paho_client(client_id: str, cfg: HaMqttConfig) -> Any:
    """Instantiate a `paho.mqtt.client.Client` configured with LWT and credentials."""
    if not _HAS_PAHO_MQTT or mqtt is None:
        raise RuntimeError("paho-mqtt package is not installed")

    if hasattr(mqtt, "CallbackAPIVersion"):
        client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=client_id,
            reconnect_on_failure=False,
        )
    else:
        client = mqtt.Client(client_id=client_id)

    client.will_set(
        f"{cfg.topic_prefix}/availability",
        payload="offline",
        qos=1,
        retain=True,
    )
    if cfg.username:
        client.username_pw_set(cfg.username, cfg.password or None)
    return client


def resolve_ha_layout_option(layout_mode: str, manual_layout: str) -> str:
    """Map LinkState layout configuration onto Home Assistant select options."""
    if str(layout_mode).strip().lower() == "dynamic":
        return "dynamic"
    candidate = str(manual_layout or "").strip()
    if candidate in HA_LAYOUT_OPTIONS:
        return candidate
    return _MANUAL_LAYOUT_FALLBACK.get(candidate, "1x1")


def build_device_block(fw_version: Optional[str] = None) -> dict[str, Any]:
    """Return the shared Home Assistant device registry block for STANCE HRZN-01."""
    return {
        "identifiers": [HA_DEVICE_ID],
        "name": "STANCE HRZN-01",
        "manufacturer": "STANCE Labs",
        "model": "HRZN-01",
        "sw_version": str(fw_version or "0.2.0"),
    }


def build_discovery_messages(
    prefix: str,
    fw_version: Optional[str] = None,
) -> list[tuple[str, str]]:
    """Build retained Home Assistant MQTT Discovery `(topic, json_payload)` pairs."""
    clean_prefix = prefix.strip("/") or "stance/hrzn01"
    avail_topic = f"{clean_prefix}/availability"
    device = build_device_block(fw_version)

    cover_payload = {
        "name": "HRZN-01 Flap",
        "unique_id": f"{HA_DEVICE_ID}_flap",
        "object_id": "hrzn_01_flap",
        "icon": "mdi:car-windshield-outline",
        "command_topic": f"{clean_prefix}/flap/set",
        "state_topic": f"{clean_prefix}/flap/state",
        "position_topic": f"{clean_prefix}/flap/position",
        "set_position_topic": f"{clean_prefix}/flap/set_position",
        "payload_open": "OPEN",
        "payload_close": "CLOSE",
        "payload_stop": None,
        "state_open": "open",
        "state_opening": "opening",
        "state_closed": "closed",
        "state_closing": "closing",
        "position_open": 100,
        "position_closed": 0,
        "availability_topic": avail_topic,
        "payload_available": "online",
        "payload_not_available": "offline",
        "device": device,
    }

    light_payload = {
        "name": "HRZN-01 Display",
        "unique_id": f"{HA_DEVICE_ID}_display",
        "object_id": "hrzn_01_display",
        "schema": "json",
        "brightness": True,
        "brightness_scale": 255,
        "icon": "mdi:television-ambient-light",
        "command_topic": f"{clean_prefix}/display/set",
        "state_topic": f"{clean_prefix}/display/state",
        "availability_topic": avail_topic,
        "payload_available": "online",
        "payload_not_available": "offline",
        "device": device,
    }

    select_payload = {
        "name": "HRZN-01 Layout",
        "unique_id": f"{HA_DEVICE_ID}_layout",
        "object_id": "hrzn_01_layout",
        "icon": "mdi:view-dashboard-variant",
        "options": list(HA_LAYOUT_OPTIONS),
        "command_topic": f"{clean_prefix}/layout/set",
        "state_topic": f"{clean_prefix}/layout/state",
        "availability_topic": avail_topic,
        "payload_available": "online",
        "payload_not_available": "offline",
        "device": device,
    }

    sensor_payload = {
        "name": "HRZN-01 Wi-Fi RSSI",
        "unique_id": f"{HA_DEVICE_ID}_wifi_rssi",
        "object_id": "hrzn_01_wifi_rssi",
        "device_class": "signal_strength",
        "state_class": "measurement",
        "unit_of_measurement": "dBm",
        "entity_category": "diagnostic",
        "icon": "mdi:wifi",
        "state_topic": f"{clean_prefix}/wifi_rssi/state",
        "availability_topic": avail_topic,
        "payload_available": "online",
        "payload_not_available": "offline",
        "device": device,
    }

    return [
        (f"{HA_DISCOVERY_PREFIX}/cover/{HA_DEVICE_ID}/flap/config", json.dumps(cover_payload)),
        (f"{HA_DISCOVERY_PREFIX}/light/{HA_DEVICE_ID}/display/config", json.dumps(light_payload)),
        (f"{HA_DISCOVERY_PREFIX}/select/{HA_DEVICE_ID}/layout/config", json.dumps(select_payload)),
        (f"{HA_DISCOVERY_PREFIX}/sensor/{HA_DEVICE_ID}/wifi_rssi/config", json.dumps(sensor_payload)),
    ]


def build_state_messages(prefix: str, snapshot: dict[str, Any]) -> list[tuple[str, str]]:
    """Build current state `(topic, payload)` pairs for all 4 Home Assistant entities."""
    clean_prefix = prefix.strip("/") or "stance/hrzn01"

    raw_motion = str(snapshot.get("flap_motion_state", "closed")).strip().lower()
    flap_state = raw_motion if raw_motion in ("open", "opening", "closing", "closed") else "closed"

    try:
        flap_pct = max(0, min(100, int(snapshot.get("flap_position_pct", 0))))
    except (TypeError, ValueError):
        flap_pct = 0

    display_blanked = bool(snapshot.get("display_blanked", False))
    try:
        saved_brightness = max(0, min(255, int(snapshot.get("brightness", 0))))
    except (TypeError, ValueError):
        saved_brightness = 0
    effective_brightness = 0 if display_blanked else saved_brightness
    brightness_pct = round((effective_brightness * 100) / 255)
    display_payload = json.dumps(
        {
            "state": "ON" if effective_brightness > 0 else "OFF",
            "brightness": effective_brightness,
            "brightness_pct": brightness_pct,
        }
    )

    layout_opt = resolve_ha_layout_option(
        str(snapshot.get("layout_mode", "manual")),
        str(snapshot.get("manual_layout", "1x1")),
    )

    device_connected = bool(snapshot.get("device_connected", False))
    raw_rssi = snapshot.get("rssi_dbm")
    if device_connected and raw_rssi is not None:
        try:
            rssi_payload = str(int(raw_rssi))
        except (TypeError, ValueError):
            rssi_payload = "None"
    else:
        rssi_payload = "None"

    return [
        (f"{clean_prefix}/flap/state", flap_state),
        (f"{clean_prefix}/flap/position", str(flap_pct)),
        (f"{clean_prefix}/display/state", display_payload),
        (f"{clean_prefix}/layout/state", layout_opt),
        (f"{clean_prefix}/wifi_rssi/state", rssi_payload),
    ]


def _parse_display_command(raw_payload: str) -> Optional[tuple[str, Optional[int]]]:
    """Parse Home Assistant MQTT JSON or plain-text light command into `(ON|OFF, brightness|None)`."""
    text = raw_payload.strip()
    if not text:
        return None

    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except ValueError:
            return None
        if not isinstance(obj, dict):
            return None

        raw_state = str(obj.get("state") or "").strip().upper()
        parsed_brightness: Optional[int] = None

        if obj.get("brightness") is not None:
            try:
                parsed_brightness = max(0, min(255, int(round(float(obj["brightness"])))))
            except (TypeError, ValueError):
                parsed_brightness = None
        elif obj.get("brightness_pct") is not None:
            try:
                pct = max(0.0, min(100.0, float(obj["brightness_pct"])))
                parsed_brightness = max(0, min(255, round((pct * 255.0) / 100.0)))
            except (TypeError, ValueError):
                parsed_brightness = None

        if raw_state == "OFF" or parsed_brightness == 0:
            return ("OFF", 0)
        if raw_state == "ON" or parsed_brightness is not None:
            if parsed_brightness is not None:
                return ("ON", max(1, min(255, parsed_brightness)))
            return ("ON", None)
        return None

    upper = text.upper()
    if upper == "OFF":
        return ("OFF", 0)
    if upper == "ON":
        return ("ON", None)
    try:
        numeric = max(0, min(255, int(round(float(text)))))
        return ("OFF", 0) if numeric == 0 else ("ON", numeric)
    except (TypeError, ValueError):
        return None


def _conn_signature(cfg: HaMqttConfig) -> tuple[bool, str, int, str, str, str]:
    return (
        bool(cfg.enabled),
        cfg.broker_host.strip(),
        int(cfg.broker_port),
        cfg.username,
        cfg.password,
        cfg.topic_prefix,
    )


class HaMqttManager:
    """Manages persistent MQTT connection, LWT, HA discovery, and bidirectional entity sync."""

    def __init__(
        self,
        get_config: ConfigGetterFn,
        get_state_snapshot: StateSnapshotFn,
        on_flap_command: FlapCmdFn,
        on_display_command: DisplayCmdFn,
        on_layout_command: LayoutCmdFn,
        on_log: Optional[LogFn] = None,
        on_status_change: Optional[StatusChangeFn] = None,
    ) -> None:
        self._get_config = get_config
        self._get_state_snapshot = get_state_snapshot
        self._on_flap_command = on_flap_command
        self._on_display_command = on_display_command
        self._on_layout_command = on_layout_command
        self._on_log = on_log
        self._on_status_change = on_status_change

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._reconnect_event = threading.Event()
        self._attempt_done_event = threading.Event()
        self._discovery_done_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None

        self._connected: bool = False
        self._connection_state: str = "disabled"
        self._last_connected_at: Optional[str] = None
        self._last_discovery_at: Optional[str] = None
        self._last_error: Optional[str] = None

        self._pending_discovery_publish: bool = False
        self._pending_state_publish: bool = False
        self._last_published_states: dict[str, str] = {}

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._connected

    def get_status(self) -> dict[str, Any]:
        """Return safe connection status (never exposing passwords)."""
        cfg = self._get_config()
        configured = bool(cfg.broker_host)
        with self._lock:
            return {
                "enabled": bool(cfg.enabled),
                "configured": configured,
                "connected": self._connected,
                "connection_state": self._connection_state,
                "broker": f"{cfg.broker_host}:{cfg.broker_port}" if configured else "",
                "topic_prefix": cfg.topic_prefix,
                "last_connected_at": self._last_connected_at,
                "last_discovery_at": self._last_discovery_at,
                "last_error": self._last_error,
            }

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        """Start the background MQTT worker thread inside FastAPI lifespan."""
        self._loop = loop
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        thread = threading.Thread(
            target=self._worker_loop,
            name="hrzn-ha-mqtt",
            daemon=True,
        )
        self._worker_thread = thread
        thread.start()

    async def stop(self) -> None:
        """Stop the background MQTT worker and publish LWT offline cleanly."""
        self._stop_event.set()
        self._wake_event.set()
        thread = self._worker_thread
        if thread is not None and thread.is_alive():
            await asyncio.to_thread(thread.join, 3.5)
        self._worker_thread = None
        self._loop = None

    def notify_config_changed(self) -> None:
        """Wake worker immediately when `ha_mqtt` configuration is modified."""
        self._wake_event.set()

    def publish_states(self) -> None:
        """Queue an immediate non-blocking state publish from live server changes."""
        with self._lock:
            if not self._connected:
                return
            self._pending_state_publish = True
        self._wake_event.set()

    def republish_discovery(self) -> None:
        """Queue a fresh availability + discovery + state publish on the active socket."""
        with self._lock:
            self._discovery_done_event.clear()
            self._pending_discovery_publish = True
            self._pending_state_publish = True
        self._wake_event.set()

    def _emit_log(self, event: str, detail: str, level: str = "info") -> None:
        if self._on_log is None:
            return
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._on_log, event, detail, level)
                return
            except RuntimeError:
                pass
        try:
            self._on_log(event, detail, level)
        except Exception:
            pass

    def _notify_ui_status_change(self) -> None:
        if self._on_status_change is None:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            future = asyncio.run_coroutine_threadsafe(self._on_status_change(), loop)
            future.add_done_callback(self._consume_future_exception)
        except Exception:
            pass

    def _consume_future_exception(self, future: Any) -> None:
        try:
            exc = future.exception()
            if exc is not None:
                self._emit_log("dispatch_error", str(exc), "error")
        except Exception:
            pass

    def _dispatch_coro(self, coro: Awaitable[Any]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            if hasattr(coro, "close"):
                coro.close()  # type: ignore[attr-defined]
            return
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        future.add_done_callback(self._consume_future_exception)

    def handle_message(self, topic: str, raw_payload: str, prefix: str) -> bool:
        """Parse and dispatch an inbound Home Assistant MQTT command or birth message."""
        clean_prefix = prefix.strip("/") or "stance/hrzn01"

        if topic == "homeassistant/status":
            if raw_payload.strip().lower() == "online":
                self._emit_log("ha_birth", "Home Assistant online; queuing discovery republish", "info")
                self.republish_discovery()
                return True
            return False

        if topic == f"{clean_prefix}/flap/set":
            action = raw_payload.strip().upper()
            if action == "OPEN":
                self._emit_log("cmd_flap", "OPEN (100%)", "info")
                self._dispatch_coro(self._on_flap_command("open", 100))
                return True
            if action == "CLOSE":
                self._emit_log("cmd_flap", "CLOSE (0%)", "info")
                self._dispatch_coro(self._on_flap_command("closed", 0))
                return True
            return False

        if topic == f"{clean_prefix}/flap/set_position":
            try:
                pct = max(0, min(100, int(round(float(raw_payload.strip())))))
            except (TypeError, ValueError):
                return False
            if pct >= 100:
                state = "open"
            elif pct <= 0:
                state = "closed"
            else:
                state = "custom"
            self._emit_log("cmd_flap_pos", f"state={state} position={pct}%", "info")
            self._dispatch_coro(self._on_flap_command(state, pct))
            return True

        if topic == f"{clean_prefix}/display/set":
            parsed = _parse_display_command(raw_payload)
            if parsed is None:
                return False
            cmd_state, cmd_brt = parsed
            self._emit_log(
                "cmd_display",
                f"state={cmd_state} brightness={cmd_brt if cmd_brt is not None else 'keep'}",
                "info",
            )
            self._dispatch_coro(self._on_display_command(cmd_state, cmd_brt))
            return True

        if topic == f"{clean_prefix}/layout/set":
            option = raw_payload.strip()
            if option not in HA_LAYOUT_OPTIONS:
                return False
            self._emit_log("cmd_layout", f"option={option}", "info")
            self._dispatch_coro(self._on_layout_command(option))
            return True

        return False

    def _publish_discovery_bundle(self, client: Any, prefix: str) -> None:
        snapshot = self._get_state_snapshot()
        fw_version = snapshot.get("fw_version")
        client.publish(f"{prefix}/availability", payload="online", qos=1, retain=True)
        for topic, payload in build_discovery_messages(prefix, fw_version=fw_version):
            client.publish(topic, payload=payload, qos=1, retain=True)
        with self._lock:
            self._last_published_states.clear()
            self._last_discovery_at = _utc_now()
            self._discovery_done_event.set()
        self._publish_states_now(client, prefix, force=True, snapshot=snapshot)

    def _publish_states_now(
        self,
        client: Any,
        prefix: str,
        force: bool = False,
        snapshot: Optional[dict[str, Any]] = None,
    ) -> None:
        snap = snapshot if snapshot is not None else self._get_state_snapshot()
        for topic, payload in build_state_messages(prefix, snap):
            if not force and self._last_published_states.get(topic) == payload:
                continue
            client.publish(topic, payload=payload, qos=0, retain=True)
            self._last_published_states[topic] = payload

    def _set_disconnected_state(
        self,
        conn_state: str,
        error: Optional[str] = None,
        clear_error: bool = False,
    ) -> None:
        changed = False
        with self._lock:
            if self._connected or self._connection_state != conn_state:
                changed = True
            self._connected = False
            self._connection_state = conn_state
            if error is not None:
                self._last_error = error
            elif clear_error:
                self._last_error = None
        if changed:
            self._notify_ui_status_change()

    def _run_session(self, cfg: HaMqttConfig, target_sig: tuple[bool, str, int, str, str, str]) -> bool:
        if not _HAS_PAHO_MQTT:
            self._set_disconnected_state("error", error="paho-mqtt is not installed")
            self._attempt_done_event.set()
            return False

        self._set_disconnected_state("connecting", clear_error=True)
        prefix = cfg.topic_prefix
        client_id = f"stance-hrzn-link-{secrets.token_hex(3)}"
        client = _create_paho_client(client_id, cfg)

        session_connected = threading.Event()
        connect_error: Optional[str] = None
        had_success = False

        def on_connect(
            client_obj: Any,
            _userdata: Any,
            _flags: Any,
            rc_or_reason: Any,
            _props: Any = None,
        ) -> None:
            nonlocal connect_error, had_success
            if _is_paho_failure(rc_or_reason):
                connect_error = f"Broker rejected connection ({rc_or_reason})"
                self._set_disconnected_state("disconnected", error=connect_error)
                self._attempt_done_event.set()
                return

            client_obj.subscribe(
                [
                    (f"{prefix}/flap/set", 0),
                    (f"{prefix}/flap/set_position", 0),
                    (f"{prefix}/display/set", 0),
                    (f"{prefix}/layout/set", 0),
                    ("homeassistant/status", 0),
                ]
            )
            with self._lock:
                self._connected = True
                self._connection_state = "connected"
                self._last_connected_at = _utc_now()
                self._last_error = None
                self._pending_discovery_publish = True
                self._pending_state_publish = True
            had_success = True
            session_connected.set()
            self._attempt_done_event.set()
            self._emit_log("connected", f"Connected to {cfg.broker_host}:{cfg.broker_port} ({prefix})", "info")
            self._notify_ui_status_change()

        def on_message(_client_obj: Any, _userdata: Any, msg: Any) -> None:
            try:
                raw = msg.payload.decode("utf-8", errors="replace") if isinstance(msg.payload, (bytes, bytearray)) else str(msg.payload)
                self.handle_message(str(msg.topic), raw, prefix)
            except Exception as exc:
                self._emit_log("message_error", str(exc), "error")

        def on_disconnect(*args: Any) -> None:
            rc_val = args[-2] if len(args) >= 5 else (args[2] if len(args) >= 3 else 0)
            session_connected.clear()
            err = f"MQTT disconnected ({rc_val})" if _is_paho_failure(rc_val) else None
            self._set_disconnected_state("disconnected", error=err)

        client.on_connect = on_connect
        client.on_message = on_message
        client.on_disconnect = on_disconnect

        try:
            client.connect(cfg.broker_host, cfg.broker_port, keepalive=MQTT_KEEPALIVE_S)
            while not self._stop_event.is_set():
                if self._reconnect_event.is_set():
                    self._wake_event.clear()
                    break

                if self._wake_event.is_set():
                    self._wake_event.clear()
                    if _conn_signature(self._get_config()) != target_sig:
                        break

                if session_connected.is_set():
                    do_discovery = False
                    do_state = False
                    with self._lock:
                        if self._pending_discovery_publish:
                            self._pending_discovery_publish = False
                            self._pending_state_publish = False
                            do_discovery = True
                        elif self._pending_state_publish:
                            self._pending_state_publish = False
                            do_state = True
                    if do_discovery:
                        self._publish_discovery_bundle(client, prefix)
                    elif do_state:
                        self._publish_states_now(client, prefix)

                rc = client.loop(timeout=0.35)
                if rc != 0:
                    err_msg = connect_error or f"MQTT connection closed (rc={rc})"
                    self._set_disconnected_state("disconnected", error=err_msg)
                    self._attempt_done_event.set()
                    break
        except Exception as exc:
            self._set_disconnected_state("disconnected", error=f"MQTT connect error: {exc}")
            self._attempt_done_event.set()
        finally:
            if session_connected.is_set():
                try:
                    client.publish(f"{prefix}/availability", payload="offline", qos=1, retain=True)
                    client.loop(timeout=0.1)
                except Exception:
                    pass
            try:
                client.disconnect()
            except Exception:
                pass
            session_connected.clear()
            with self._lock:
                self._connected = False
                self._last_published_states.clear()
                if self._connection_state == "connecting":
                    self._connection_state = "disconnected"
        return had_success

    def _worker_loop(self) -> None:
        backoff_idx = 0
        while not self._stop_event.is_set():
            cfg = self._get_config()
            sig = _conn_signature(cfg)

            if not cfg.enabled:
                self._set_disconnected_state("disabled", clear_error=True)
                backoff_idx = 0
                self._wake_event.wait(timeout=1.5)
                self._wake_event.clear()
                continue

            if not cfg.broker_host:
                self._set_disconnected_state("unconfigured", clear_error=True)
                backoff_idx = 0
                self._wake_event.wait(timeout=1.5)
                self._wake_event.clear()
                continue

            had_success = self._run_session(cfg, sig)
            if self._stop_event.is_set():
                break

            if self._reconnect_event.is_set():
                self._reconnect_event.clear()
                backoff_idx = 0
                continue

            if had_success:
                backoff_idx = 0

            latest_sig = _conn_signature(self._get_config())
            if latest_sig != sig:
                backoff_idx = 0
                continue

            delay_s = BACKOFF_SCHEDULE_S[min(backoff_idx, len(BACKOFF_SCHEDULE_S) - 1)]
            backoff_idx = min(backoff_idx + 1, len(BACKOFF_SCHEDULE_S) - 1)
            self._wake_event.wait(timeout=delay_s)
            self._wake_event.clear()

    def _run_oneshot_test_sync(self, cfg: HaMqttConfig, timeout: float) -> dict[str, Any]:
        """Connect once, publish discovery & state payloads cleanly, then disconnect."""
        if not _HAS_PAHO_MQTT:
            return {"ok": False, "connected": False, "error": "paho-mqtt is not installed"}

        prefix = cfg.topic_prefix
        client_id = f"stance-hrzn-test-{secrets.token_hex(3)}"
        client = _create_paho_client(client_id, cfg)

        result_holder: dict[str, Any] = {
            "ok": False,
            "connected": False,
            "error": "Timed out connecting to MQTT broker",
        }
        connected_flag = threading.Event()
        conn_failed_flag = threading.Event()

        def on_connect(
            _client_obj: Any,
            _userdata: Any,
            _flags: Any,
            rc_or_reason: Any,
            _props: Any = None,
        ) -> None:
            if _is_paho_failure(rc_or_reason):
                result_holder["error"] = f"Broker rejected connection ({rc_or_reason})"
                conn_failed_flag.set()
                return
            connected_flag.set()

        client.on_connect = on_connect
        try:
            client.connect(cfg.broker_host, cfg.broker_port, keepalive=30)

            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if connected_flag.is_set() or conn_failed_flag.is_set():
                    break
                rc = client.loop(timeout=0.15)
                if rc != 0 and not connected_flag.is_set():
                    result_holder["error"] = f"MQTT connection closed (rc={rc})"
                    conn_failed_flag.set()
                    break

            if connected_flag.is_set():
                snapshot = self._get_state_snapshot()
                fw_version = snapshot.get("fw_version")
                client.publish(f"{prefix}/availability", payload="online", qos=1, retain=True)
                for topic, payload in build_discovery_messages(prefix, fw_version=fw_version):
                    client.publish(topic, payload=payload, qos=1, retain=True)
                for topic, payload in build_state_messages(prefix, snapshot):
                    client.publish(topic, payload=payload, qos=0, retain=True)
                client.loop(timeout=0.15)
                with self._lock:
                    self._last_discovery_at = _utc_now()
                    self._last_error = None
                client.publish(f"{prefix}/availability", payload="offline", qos=1, retain=True)
                client.loop(timeout=0.1)
                return {
                    "ok": True,
                    "connected": False,
                    "message": (
                        f"Verified {cfg.broker_host}:{cfg.broker_port} & published 4 HA discovery payloads "
                        f"(enable toggle to keep live sync online)."
                    ),
                }
            return result_holder
        except Exception as exc:
            return {
                "ok": False,
                "connected": False,
                "error": f"Failed to connect to {cfg.broker_host}:{cfg.broker_port}: {exc}",
            }
        finally:
            try:
                client.disconnect()
            except Exception:
                pass

    async def test_or_republish(
        self,
        cfg_override: Optional[HaMqttConfig] = None,
        timeout: float = 6.0,
    ) -> dict[str, Any]:
        """Verify broker connectivity and publish/re-publish HA discovery & entity states."""
        cfg = cfg_override or self._get_config()
        if not cfg.broker_host:
            return {
                "ok": False,
                "connected": False,
                "error": "Broker Host is required",
            }

        if cfg.enabled:
            if self.is_connected and _conn_signature(cfg) == _conn_signature(self._get_config()):
                self.republish_discovery()
                finished = await asyncio.to_thread(
                    self._discovery_done_event.wait,
                    min(timeout, 2.5),
                )
                if finished and self.is_connected:
                    self._emit_log(
                        "discovery_republish",
                        f"Re-published 4 HA entities under {cfg.topic_prefix}",
                        "info",
                    )
                    return {
                        "ok": True,
                        "connected": True,
                        "message": f"Re-published 4 Home Assistant discovery & state topics on {cfg.broker_host}:{cfg.broker_port}.",
                    }

            self._attempt_done_event.clear()
            self._discovery_done_event.clear()
            self._reconnect_event.set()
            self._wake_event.set()

            async def _wait_live() -> dict[str, Any]:
                await asyncio.to_thread(self._attempt_done_event.wait, timeout)
                if self.is_connected:
                    await asyncio.to_thread(self._discovery_done_event.wait, 2.0)
                    return {
                        "ok": True,
                        "connected": True,
                        "message": f"Connected to {cfg.broker_host}:{cfg.broker_port} & published 4 Home Assistant discovery payloads.",
                    }
                status = self.get_status()
                return {
                    "ok": False,
                    "connected": False,
                    "error": status.get("last_error")
                    or f"Unable to connect to {cfg.broker_host}:{cfg.broker_port}",
                }

            try:
                return await asyncio.wait_for(_wait_live(), timeout=timeout + 2.5)
            except asyncio.TimeoutError:
                return {
                    "ok": False,
                    "connected": False,
                    "error": f"Timed out connecting to {cfg.broker_host}:{cfg.broker_port}",
                }

        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._run_oneshot_test_sync, cfg, timeout),
                timeout=timeout + 2.0,
            )
        except asyncio.TimeoutError:
            return {
                "ok": False,
                "connected": False,
                "error": f"Timed out connecting to {cfg.broker_host}:{cfg.broker_port}",
            }
