"""STANCE // HRZN-LINK FastAPI server, Playwright HUD capture, and WebSocket hub."""

from __future__ import annotations

import asyncio
import json
import re
from collections import deque
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Optional

from fastapi import Body, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from server.config_store import (
    BrightnessCommand,
    ConfigStore,
    DeviceStatus,
    FlapCommand,
    HaMqttPatch,
    HrznConfig,
    HrznConfigPatch,
)
from server.ha_mqtt import HA_LAYOUT_OPTIONS, HaMqttManager
from server.layout_engine import LayoutEngine, LayoutEvaluationResult
from server.plugins import (
    get_plugin_manifests,
    get_plugin_provider,
    merge_plugin_configs,
    mount_plugin_routers,
    reload_plugins,
    resolve_plugin_file,
)
from server.renderer import HUD_HEIGHT, HUD_WIDTH, HudRenderer, PlaywrightHudCapture
from server.updater import UpdateManager

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIST_DIR = REPO_ROOT / "web" / "dist"
MAX_WS_LOG_ENTRIES = 100
_SAFE_DATA_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.json$")
_MAX_BACKUP_FILE_BYTES = 1_048_576


def _is_flap_closed(cfg: HrznConfig) -> bool:
    """Return True when the configured flap state or target angle is closed (0%)."""
    return cfg.flap_state == "closed" or cfg.target_angle_pct <= 0


class LinkState:
    """In-memory runtime coordinator for device/UI sockets, layout engine, and frames."""

    def __init__(self) -> None:
        self.store = ConfigStore()
        self.layout_engine = LayoutEngine()
        self.renderer = HudRenderer(
            self.store.config.display_width or HUD_WIDTH,
            self.store.config.display_height or HUD_HEIGHT,
        )
        self.playwright_capture = PlaywrightHudCapture()
        self.device_status = DeviceStatus()
        self.device_ws: Optional[WebSocket] = None
        self.ui_clients: set[WebSocket] = set()
        self.frame_seq: int = 0
        self.plugin_reload_token: int = 1
        self.latest_preview_png: bytes = b""
        self.latest_preview_data_url: str = ""
        self.latest_layout: LayoutEvaluationResult = self.layout_engine.evaluate(self.store.config)
        self.ws_logs: deque[dict[str, Any]] = deque(maxlen=MAX_WS_LOG_ENTRIES)
        self._last_layout_signature: tuple[str, tuple[Optional[str], ...], str] = (
            self.latest_layout.active_layout,
            tuple(self.latest_layout.slots),
            self.latest_layout.reason,
        )
        self.display_blanked: bool = bool(
            self.store.config.autoOffWhenFlapClosed and _is_flap_closed(self.store.config)
        )
        self.flap_transitioning: bool = False
        self.flap_motion_state: Literal["open", "opening", "closing", "closed"] = (
            "closed" if _is_flap_closed(self.store.config) else "open"
        )
        self._last_nonzero_brightness: int = (
            self.store.config.brightness if self.store.config.brightness > 0 else 200
        )
        self._close_blank_task: Optional[asyncio.Task[None]] = None
        self._flap_motion_task: Optional[asyncio.Task[None]] = None
        self._stream_wake_event: Optional[asyncio.Event] = None
        self._mqtt_states_hook: Optional[Callable[[], None]] = None
        self._mqtt_config_hook: Optional[Callable[[], None]] = None
        self._mqtt_status_hook: Optional[Callable[[], dict[str, Any]]] = None
        self._lock = asyncio.Lock()
        self._ws_send_lock = asyncio.Lock()
        self.add_log("system", "server_init", "HRZN-LINK coordinator initialized")
        self.refresh_preview_cache()

    def attach_mqtt_hooks(
        self,
        publish_states_fn: Callable[[], None],
        notify_config_fn: Callable[[], None],
        status_fn: Callable[[], dict[str, Any]],
    ) -> None:
        """Bind HaMqttManager callbacks after LinkState initialization."""
        self._mqtt_states_hook = publish_states_fn
        self._mqtt_config_hook = notify_config_fn
        self._mqtt_status_hook = status_fn

    def _notify_mqtt_states(self) -> None:
        if self._mqtt_states_hook is not None:
            self._mqtt_states_hook()

    def _notify_mqtt_config(self) -> None:
        if self._mqtt_config_hook is not None:
            self._mqtt_config_hook()

    def get_mqtt_snapshot(self) -> dict[str, Any]:
        """Return runtime state snapshot published to Home Assistant MQTT entities."""
        cfg = self.store.config
        dev = self.device_status
        return {
            "flap_motion_state": self.flap_motion_state,
            "flap_position_pct": cfg.target_angle_pct,
            "display_blanked": self.display_blanked,
            "brightness": cfg.brightness,
            "layout_mode": cfg.layout_mode,
            "manual_layout": cfg.manual_layout,
            "device_connected": dev.connected,
            "rssi_dbm": dev.rssi_dbm,
            "fw_version": dev.fw_version,
        }

    def _get_stream_wake_event(self) -> asyncio.Event:
        if self._stream_wake_event is None:
            self._stream_wake_event = asyncio.Event()
        return self._stream_wake_event

    def wake_stream_loop(self) -> None:
        """Wake `frame_stream_loop` immediately so opening renders without delay."""
        if self._stream_wake_event is not None:
            self._stream_wake_event.set()

    def should_suppress_brightness(self) -> bool:
        """Return True when backlight changes should stay deferred because flap is closed."""
        return self.display_blanked or (
            self.store.config.autoOffWhenFlapClosed and _is_flap_closed(self.store.config)
        )

    def is_rendering_paused(self) -> bool:
        """Return True while display is auto-blanked and flap remains closed."""
        return (
            self.display_blanked
            and self.store.config.autoOffWhenFlapClosed
            and _is_flap_closed(self.store.config)
        )

    def cancel_pending_close_blank(self) -> None:
        """Cancel any pending post-sweep auto-blank timer."""
        if self._close_blank_task is not None:
            self._close_blank_task.cancel()
            self._close_blank_task = None
        self.flap_transitioning = False

    def cancel_pending_flap_motion(self) -> None:
        """Cancel any pending flap open/close motion completion timer."""
        if self._flap_motion_task is not None:
            self._flap_motion_task.cancel()
            self._flap_motion_task = None

    def _schedule_flap_motion_settle(
        self,
        target_settled: Literal["open", "closed"],
        duration_ms: Optional[int] = None,
    ) -> None:
        """Mark motion finished (`open` or `closed`) once the servo sweep completes."""
        self.cancel_pending_flap_motion()
        sweep_ms = (
            duration_ms
            if (duration_ms is not None and duration_ms > 0)
            else self.store.config.sweep_duration_ms
        )
        delay_ms = sweep_ms + 100
        self._flap_motion_task = asyncio.create_task(
            self._complete_flap_motion_after(delay_ms / 1000.0, target_settled)
        )

    async def _complete_flap_motion_after(
        self,
        delay_s: float,
        target_settled: Literal["open", "closed"],
    ) -> None:
        try:
            await asyncio.sleep(delay_s)
        except asyncio.CancelledError:
            return
        self._flap_motion_task = None
        closed_now = _is_flap_closed(self.store.config)
        if target_settled == "closed" and closed_now:
            self.flap_motion_state = "closed"
        elif target_settled == "open" and not closed_now:
            self.flap_motion_state = "open"
        self._notify_mqtt_states()

    async def _enter_display_blank(self, reason: str = "flap_closed") -> None:
        """Turn off TFT backlight (0) without overwriting saved target brightness."""
        self.flap_transitioning = False
        self.display_blanked = True
        if _is_flap_closed(self.store.config):
            self.flap_motion_state = "closed"
        await self.send_device_json({"type": "set_brightness", "brightness": 0})
        self.add_log(
            "display",
            "auto_blank_on",
            f"reason={reason}; TFT backlight=0, frame streaming paused",
        )
        self._notify_mqtt_states()
        await self.broadcast_ui(include_preview=False)

    async def _exit_display_blank(
        self,
        reason: str = "flap_opening",
        send_brightness: bool = True,
    ) -> None:
        """Restore saved target brightness and resume HUD frame streaming."""
        self.cancel_pending_close_blank()
        was_blanked = self.display_blanked
        self.display_blanked = False
        self.renderer.reset_diff_state()
        if send_brightness:
            await self.send_device_json(
                {"type": "set_brightness", "brightness": self.store.config.brightness}
            )
        if was_blanked:
            self.add_log(
                "display",
                "auto_blank_off",
                f"reason={reason}; restored brightness={self.store.config.brightness}/255, streaming resumed",
            )
        self._notify_mqtt_states()
        self.wake_stream_loop()

    def _schedule_close_blank(self, duration_ms: Optional[int] = None) -> None:
        """Schedule display blanking once the servo finishes its closing sweep."""
        self.cancel_pending_close_blank()
        sweep_ms = (
            duration_ms
            if (duration_ms is not None and duration_ms > 0)
            else self.store.config.sweep_duration_ms
        )
        delay_ms = sweep_ms + 100
        self.flap_transitioning = True
        self.add_log(
            "display",
            "auto_blank_pending",
            f"Flap closing; blanking display in {delay_ms}ms",
        )
        self._close_blank_task = asyncio.create_task(
            self._complete_close_blank_after(delay_ms / 1000.0)
        )

    async def _complete_close_blank_after(self, delay_s: float) -> None:
        try:
            await asyncio.sleep(delay_s)
        except asyncio.CancelledError:
            return
        self._close_blank_task = None
        if self.store.config.autoOffWhenFlapClosed and _is_flap_closed(self.store.config):
            await self._enter_display_blank(reason="flap_closed")
        else:
            self.flap_transitioning = False

    def add_log(
        self,
        source: str,
        event: str,
        detail: str,
        level: str = "info",
    ) -> None:
        """Append a structured entry to the bounded WebSocket/runtime event log."""
        self.ws_logs.append(
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "source": source,
                "event": event,
                "detail": detail,
                "level": level,
            }
        )

    def refresh_layout(self) -> LayoutEvaluationResult:
        """Re-evaluate the layout engine against the current configuration."""
        result = self.layout_engine.evaluate(self.store.config)
        signature = (result.active_layout, tuple(result.slots), result.reason)
        if signature != self._last_layout_signature:
            self._last_layout_signature = signature
            self.add_log("layout", result.mode, result.reason)
        self.latest_layout = result
        return result

    def refresh_preview_cache(self) -> None:
        """Render the latest un-mirrored fallback frame and cache its PNG bytes/data URL."""
        layout_eval = self.refresh_layout()
        img = self.renderer.render_unmirrored(self.store.config, self.device_status, layout_eval)
        self.latest_preview_png = self.renderer.encode_png_bytes(img)
        self.latest_preview_data_url = self.renderer.encode_png_data_url(img)

    async def update_preview_frame(self):
        """Capture `/hud-render` via Playwright (with Pillow fallback) and update cached preview."""
        cfg = self.store.config
        layout_eval = self.refresh_layout()
        render_state = {
            "config": cfg.model_dump(),
            "device": self.device_status.model_dump(),
            "layout": layout_eval.model_dump(),
            "plugins": get_plugin_manifests(),
            "plugin_reload_token": self.plugin_reload_token,
        }
        captured = await self.playwright_capture.capture_frame(
            width=cfg.display_width,
            height=cfg.display_height,
            state_payload=render_state,
        )
        unmirrored = (
            captured
            if captured is not None
            else self.renderer.render_unmirrored(cfg, self.device_status, layout_eval)
        )
        self.latest_preview_png = self.renderer.encode_png_bytes(unmirrored)
        self.latest_preview_data_url = self.renderer.encode_png_data_url(unmirrored)
        return unmirrored

    def build_ui_snapshot(self, include_preview: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "type": "state_update",
            "config": self.store.config.model_dump(),
            "device": self.device_status.model_dump(),
            "layout": self.latest_layout.model_dump(),
            "plugins": get_plugin_manifests(),
            "plugin_reload_token": self.plugin_reload_token,
            "renderer_mode": "playwright" if self.playwright_capture.is_ready else "pillow-fallback",
            "display_blanked": self.display_blanked,
            "flap_transitioning": self.flap_transitioning,
            "mqtt": self._mqtt_status_hook() if self._mqtt_status_hook is not None else None,
            "logs": list(self.ws_logs),
        }
        if include_preview:
            payload["preview_data_url"] = self.latest_preview_data_url
        return payload

    async def send_device_json(self, message: dict[str, Any]) -> bool:
        ws = self.device_ws
        if ws is None:
            return False
        try:
            async with self._ws_send_lock:
                if self.device_ws is not ws:
                    return False
                await ws.send_text(json.dumps(message))
            self.add_log("device_tx", str(message.get("type", "cmd")), json.dumps(message))
            return True
        except Exception as exc:
            self.add_log("device_tx", "send_error", str(exc), level="error")
            if self.device_ws is ws:
                self.device_ws = None
                self.device_status.connected = False
            return False

    async def broadcast_ui(self, include_preview: bool = True) -> None:
        if not self.ui_clients:
            return
        payload = json.dumps(self.build_ui_snapshot(include_preview=include_preview))
        stale: list[WebSocket] = []
        for client in list(self.ui_clients):
            try:
                await client.send_text(payload)
            except Exception:
                stale.append(client)
        for client in stale:
            self.ui_clients.discard(client)

    async def apply_flap(self, cmd: FlapCommand) -> dict[str, Any]:
        if cmd.state == "open":
            target_pct = 100
        elif cmd.state == "closed":
            target_pct = 0
        else:
            target_pct = (
                cmd.position_pct
                if cmd.position_pct is not None
                else self.store.config.target_angle_pct
            )

        patch = HrznConfigPatch(flap_state=cmd.state, target_angle_pct=target_pct)
        updated = self.store.update(patch)
        self.refresh_layout()

        ws_cmd: dict[str, Any] = {
            "type": "flap_move",
            "state": cmd.state,
            "position_pct": target_pct,
        }
        if cmd.duration_ms is not None and cmd.duration_ms > 0:
            ws_cmd["duration_ms"] = cmd.duration_ms

        closing = _is_flap_closed(updated)
        if not closing:
            self.flap_motion_state = "opening"
            self._schedule_flap_motion_settle("open", duration_ms=cmd.duration_ms)
            if self.display_blanked or self.flap_transitioning:
                await self._exit_display_blank(reason="flap_opening", send_brightness=True)
            else:
                self.wake_stream_loop()
        else:
            self.flap_motion_state = "closing"
            self._schedule_flap_motion_settle("closed", duration_ms=cmd.duration_ms)

        self.add_log("ui", "flap_move", f"state={cmd.state} target={target_pct}%")
        await self.send_device_json(ws_cmd)

        if closing and updated.autoOffWhenFlapClosed and not self.display_blanked:
            self._schedule_close_blank(duration_ms=cmd.duration_ms)

        self._notify_mqtt_states()
        await self.broadcast_ui(include_preview=not self.is_rendering_paused())
        return self.build_ui_snapshot(include_preview=False)

    async def apply_brightness(self, cmd: BrightnessCommand) -> dict[str, Any]:
        if cmd.brightness > 0:
            self._last_nonzero_brightness = cmd.brightness
        self.store.update(HrznConfigPatch(brightness=cmd.brightness))
        self.refresh_layout()
        if self.should_suppress_brightness():
            self.add_log(
                "ui",
                "set_brightness",
                f"saved target={cmd.brightness}/255 (deferred while flap closed)",
            )
        else:
            self.add_log("ui", "set_brightness", f"brightness={cmd.brightness}/255")
            await self.send_device_json({"type": "set_brightness", "brightness": cmd.brightness})
        self._notify_mqtt_states()
        await self.broadcast_ui(include_preview=False)
        return self.build_ui_snapshot(include_preview=False)

    async def apply_ha_display_command(
        self,
        cmd_state: str,
        brightness: Optional[int],
    ) -> dict[str, Any]:
        """Handle inbound Home Assistant MQTT Light ON/OFF and brightness commands."""
        if cmd_state == "OFF" or brightness == 0:
            target = 0
        elif brightness is not None:
            target = max(1, min(255, int(brightness)))
        else:
            current = self.store.config.brightness
            target = current if current > 0 else self._last_nonzero_brightness
        return await self.apply_brightness(BrightnessCommand(brightness=target))

    async def apply_ha_layout_command(self, option: str) -> dict[str, Any]:
        """Handle inbound Home Assistant MQTT Layout select option updates."""
        if option == "dynamic":
            return await self.apply_config_patch(HrznConfigPatch(layout_mode="dynamic"))
        if option in HA_LAYOUT_OPTIONS:
            return await self.apply_config_patch(
                HrznConfigPatch(layout_mode="manual", manual_layout=option)  # type: ignore[arg-type]
            )
        return self.build_ui_snapshot(include_preview=False)

    async def apply_config_patch(self, patch: HrznConfigPatch) -> dict[str, Any]:
        prev = self.store.config
        updated = self.store.update(patch)
        self.refresh_layout()
        if updated.brightness > 0:
            self._last_nonzero_brightness = updated.brightness

        if (
            updated.servo_closed_us != prev.servo_closed_us
            or updated.servo_open_us != prev.servo_open_us
            or updated.sweep_duration_ms != prev.sweep_duration_ms
            or updated.settle_detach_ms != prev.settle_detach_ms
        ):
            await self.send_device_json(updated.to_servo_limits_payload())

        brightness_already_sent = False
        if (
            updated.flap_state != prev.flap_state
            or updated.target_angle_pct != prev.target_angle_pct
        ):
            closing = _is_flap_closed(updated)
            if not closing:
                self.flap_motion_state = "opening"
                self._schedule_flap_motion_settle("open")
                if self.display_blanked or self.flap_transitioning:
                    await self._exit_display_blank(reason="config_flap_open", send_brightness=True)
                    brightness_already_sent = True
            else:
                self.flap_motion_state = "closing"
                self._schedule_flap_motion_settle("closed")
            await self.send_device_json(
                {
                    "type": "flap_move",
                    "state": updated.flap_state,
                    "position_pct": updated.target_angle_pct,
                }
            )
            if closing and updated.autoOffWhenFlapClosed and not self.display_blanked:
                self._schedule_close_blank()

        if updated.autoOffWhenFlapClosed != prev.autoOffWhenFlapClosed:
            if updated.autoOffWhenFlapClosed and _is_flap_closed(updated):
                self.cancel_pending_close_blank()
                await self._enter_display_blank(reason="auto_off_enabled")
            elif not updated.autoOffWhenFlapClosed and (
                self.display_blanked or self.flap_transitioning
            ):
                await self._exit_display_blank(reason="auto_off_disabled", send_brightness=True)
                brightness_already_sent = True

        if updated.brightness != prev.brightness and not brightness_already_sent:
            if not self.should_suppress_brightness():
                await self.send_device_json(
                    {"type": "set_brightness", "brightness": updated.brightness}
                )

        if (
            updated.mirror_vertical != prev.mirror_vertical
            or updated.frame_format != prev.frame_format
            or updated.display_width != prev.display_width
            or updated.display_height != prev.display_height
        ):
            self.renderer.reset_diff_state()

        if patch.ha_mqtt is not None:
            self._notify_mqtt_config()

        changed_keys = list(patch.model_dump(exclude_none=True).keys())
        self.add_log("ui", "update_config", f"updated {', '.join(changed_keys) or 'config'}")
        self._notify_mqtt_states()
        paused = self.is_rendering_paused()
        if not paused:
            await self.update_preview_frame()
        await self.broadcast_ui(include_preview=not paused)
        return self.build_ui_snapshot(include_preview=False)

    async def apply_plugin_settings(
        self,
        plugin_id: str,
        settings_patch: dict[str, Any],
    ) -> dict[str, Any]:
        provider = get_plugin_provider(plugin_id)
        if provider is None:
            raise HTTPException(status_code=404, detail=f"Unknown plugin: {plugin_id}")

        self.store.update_plugin_settings(plugin_id, settings_patch)
        self.refresh_layout()
        self.add_log(
            "ui",
            "plugin_settings",
            f"plugin={plugin_id} keys={','.join(settings_patch.keys())}",
        )
        await self.update_preview_frame()
        await self.broadcast_ui()
        return self.build_ui_snapshot(include_preview=False)

    async def reload_all_plugins(self) -> dict[str, Any]:
        """Rescan the top-level plugins directory, seed defaults, and broadcast updates."""
        discovered = reload_plugins()
        self.store.config.plugin_configs = merge_plugin_configs(self.store.config.plugin_configs)
        self.store.save()
        self.plugin_reload_token += 1
        self.refresh_layout()
        self.renderer.reset_diff_state()
        self.add_log(
            "plugins",
            "plugins_reloaded",
            f"discovered={','.join(discovered.keys())} token={self.plugin_reload_token}",
        )
        await self.update_preview_frame()
        await self.broadcast_ui()
        return self.build_ui_snapshot(include_preview=False)

    async def trigger_plugin_test_event(self, plugin_id: str) -> dict[str, Any]:
        """Simulate an event trigger for `plugin_id` within Dynamic Mode's hold cooldown."""
        provider = get_plugin_provider(plugin_id)
        if provider is None:
            raise HTTPException(status_code=404, detail=f"Unknown plugin: {plugin_id}")

        current_cfg = self.store.config.plugin_configs.get(plugin_id, {})
        if current_cfg.get("dynamicMode") == "off":
            self.store.update_plugin_settings(plugin_id, {"dynamicMode": "on_event"})

        self.layout_engine.trigger_test_event(plugin_id)
        self.refresh_layout()
        self.add_log(
            "ui",
            "test_event",
            f"plugin={plugin_id} hold={self.store.config.dynamic_rules.event_hold_seconds}s",
        )
        await self.update_preview_frame()
        await self.broadcast_ui()
        return self.build_ui_snapshot(include_preview=False)


state = LinkState()
ha_mqtt = HaMqttManager(
    get_config=lambda: state.store.config.ha_mqtt,
    get_state_snapshot=state.get_mqtt_snapshot,
    on_flap_command=lambda flap_state, pos_pct: state.apply_flap(
        FlapCommand(state=flap_state, position_pct=pos_pct)  # type: ignore[arg-type]
    ),
    on_display_command=state.apply_ha_display_command,
    on_layout_command=state.apply_ha_layout_command,
    on_log=lambda event, msg, lvl: state.add_log("ha_mqtt", event, msg, level=lvl),
    on_status_change=lambda: state.broadcast_ui(include_preview=False),
)
state.attach_mqtt_hooks(
    publish_states_fn=ha_mqtt.publish_states,
    notify_config_fn=ha_mqtt.notify_config_changed,
    status_fn=ha_mqtt.get_status,
)
updater = UpdateManager(
    repo_root=REPO_ROOT,
    on_log=lambda step, msg, lvl: state.add_log(
        "updater",
        step,
        msg,
        level="error" if lvl == "error" else ("warn" if lvl == "warn" else "info"),
    ),
)


async def frame_stream_loop() -> None:
    """Capture `/hud-render` via Playwright, flip in NumPy, and stream changed strips to HRZN-01."""
    wake_event = state._get_stream_wake_event()
    while True:
        if state.is_rendering_paused():
            wake_event.clear()
            if state.is_rendering_paused():
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(wake_event.wait(), timeout=1.0)
            continue

        cfg = state.store.config
        interval = 1.0 / max(0.5, cfg.target_fps)
        try:
            unmirrored = await state.update_preview_frame()

            ws = state.device_ws
            if ws is not None and not state.is_rendering_paused():
                packets = state.renderer.build_frame_packets(
                    unmirrored=unmirrored,
                    seq=state.frame_seq,
                    fmt=cfg.frame_format,
                    mirror_vertical=cfg.mirror_vertical,
                )
                if packets:
                    state.frame_seq = (state.frame_seq + 1) & 0xFF
                    try:
                        async with state._ws_send_lock:
                            if state.device_ws is ws:
                                for packet in packets:
                                    await ws.send_bytes(packet)
                    except Exception:
                        if state.device_ws is ws:
                            state.device_ws = None
                            state.device_status.connected = False

            if state.ui_clients:
                await state.broadcast_ui(include_preview=True)
        except Exception as exc:
            print(f"[STREAM] Frame loop error: {exc}")

        wake_event.clear()
        if not state.is_rendering_paused():
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(wake_event.wait(), timeout=interval)


@asynccontextmanager
async def lifespan(_: FastAPI):
    ha_mqtt.start(asyncio.get_running_loop())
    task = asyncio.create_task(frame_stream_loop())
    try:
        yield
    finally:
        state.cancel_pending_close_blank()
        state.cancel_pending_flap_motion()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await ha_mqtt.stop()
        await state.playwright_capture.stop()


app = FastAPI(
    title="STANCE // HRZN-LINK",
    version="0.2.0",
    description="STANCE Labs HRZN-01 modular HUD grid, layout engine, and WebSocket streamer.",
    lifespan=lifespan,
)
mount_plugin_routers(app)


# ----------------------------------------------------------------------------
# REST Endpoints
# ----------------------------------------------------------------------------
@app.get("/api/health")
async def health_check() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "stance-hrzn-link",
        "hw_target": "HRZN-01",
        "boot_id": updater.boot_id,
        "device_connected": state.device_status.connected,
        "display_blanked": state.display_blanked,
        "mqtt_connected": ha_mqtt.is_connected,
        "renderer_mode": "playwright" if state.playwright_capture.is_ready else "pillow-fallback",
    }


@app.get("/api/state")
async def get_state() -> dict[str, Any]:
    state.refresh_layout()
    return state.build_ui_snapshot(include_preview=False)


@app.get("/api/plugins")
async def get_plugins() -> dict[str, Any]:
    layout_eval = state.refresh_layout()
    return {
        "plugins": get_plugin_manifests(),
        "plugin_reload_token": state.plugin_reload_token,
        "layout": layout_eval.model_dump(),
    }


@app.post("/api/plugins/reload")
async def reload_plugins_endpoint() -> dict[str, Any]:
    return await state.reload_all_plugins()


@app.get("/plugins-raw/{plugin_id}/{file_path:path}")
async def serve_plugin_raw_file(plugin_id: str, file_path: str) -> FileResponse:
    target = resolve_plugin_file(plugin_id, file_path)
    if target is None:
        raise HTTPException(status_code=404, detail="Plugin asset not found")
    return FileResponse(target, headers={"Cache-Control": "no-store"})


@app.post("/api/plugins/{plugin_id}/settings")
async def update_plugin_settings(
    plugin_id: str,
    payload: dict[str, Any] = Body(...),
) -> dict[str, Any]:
    settings_patch = payload.get("settings") if isinstance(payload.get("settings"), dict) else payload
    if not isinstance(settings_patch, dict):
        raise HTTPException(status_code=422, detail="Settings payload must be a JSON object")
    return await state.apply_plugin_settings(plugin_id, settings_patch)


@app.post("/api/plugins/{plugin_id}/test-event")
async def test_plugin_event(plugin_id: str) -> dict[str, Any]:
    return await state.trigger_plugin_test_event(plugin_id)


@app.post("/api/config")
async def update_config(patch: HrznConfigPatch) -> dict[str, Any]:
    return await state.apply_config_patch(patch)


@app.post("/api/flap")
async def move_flap(cmd: FlapCommand) -> dict[str, Any]:
    return await state.apply_flap(cmd)


@app.post("/api/brightness")
async def set_brightness(cmd: BrightnessCommand) -> dict[str, Any]:
    return await state.apply_brightness(cmd)


@app.get("/api/mqtt/status")
async def get_mqtt_status() -> dict[str, Any]:
    return ha_mqtt.get_status()


@app.post("/api/mqtt/test")
async def test_mqtt_connection(
    patch: Optional[HaMqttPatch] = Body(default=None),
) -> dict[str, Any]:
    if patch is not None and patch.model_dump(exclude_none=True):
        await state.apply_config_patch(HrznConfigPatch(ha_mqtt=patch))
    result = await ha_mqtt.test_or_republish(state.store.config.ha_mqtt)
    await state.broadcast_ui(include_preview=False)
    return {
        **result,
        "mqtt": ha_mqtt.get_status(),
        "state": state.build_ui_snapshot(include_preview=False),
    }


@app.get("/api/preview.png")
async def get_preview_png() -> Response:
    return Response(
        content=state.latest_preview_png,
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/system/update/status")
async def get_system_update_status(fetch: bool = True) -> dict[str, Any]:
    return await updater.get_status(fetch=fetch)


@app.post("/api/system/update/apply")
async def apply_system_update() -> dict[str, Any]:
    return await updater.start_update()


@app.get("/api/system/backup/export")
async def export_system_backup() -> Response:
    """Export config.json and extra data JSON files (e.g. spotify_tokens.json) as one bundle."""
    config_data = state.store.config.model_dump()
    extra_data_files: dict[str, Any] = {}
    data_dir = state.store.data_dir

    if data_dir.is_dir():
        for path in sorted(data_dir.iterdir(), key=lambda p: p.name):
            if (
                not path.is_file()
                or path.name == "config.json"
                or not _SAFE_DATA_FILENAME_RE.match(path.name)
            ):
                continue
            try:
                if path.stat().st_size > _MAX_BACKUP_FILE_BYTES:
                    continue
                parsed = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(parsed, (dict, list)):
                extra_data_files[path.name] = parsed

    bundle = {
        "schema": "stance-hrzn-backup-v1",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "config": config_data,
        "extra_data_files": extra_data_files,
    }
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return Response(
        content=json.dumps(bundle, indent=2),
        media_type="application/json",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="stance-hrzn-backup-{stamp}.json"',
        },
    )


@app.post("/api/system/backup/import")
async def import_system_backup(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Import a backup bundle or raw config/token JSON payloads and reload plugins."""
    is_bundle = (
        payload.get("schema") == "stance-hrzn-backup-v1"
        or "config" in payload
        or "extra_data_files" in payload
    )
    if is_bundle:
        raw_config = payload.get("config")
        raw_extra = payload.get("extra_data_files")
    else:
        raw_config = payload
        raw_extra = None

    restored_files: list[str] = []
    if raw_extra is not None:
        if not isinstance(raw_extra, dict):
            raise HTTPException(status_code=422, detail="extra_data_files must be a JSON object")
        data_dir = state.store.data_dir.resolve()
        data_dir.mkdir(parents=True, exist_ok=True)

        for filename, content in raw_extra.items():
            if (
                not isinstance(filename, str)
                or filename == "config.json"
                or not _SAFE_DATA_FILENAME_RE.match(filename)
                or not isinstance(content, (dict, list))
            ):
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid backup file entry: {filename}",
                )
            target = (data_dir / filename).resolve()
            if target.parent != data_dir:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid backup filename path: {filename}",
                )
            serialized = json.dumps(content, indent=2)
            if len(serialized.encode("utf-8")) > _MAX_BACKUP_FILE_BYTES:
                raise HTTPException(
                    status_code=400,
                    detail=f"Backup file {filename} exceeds 1 MB limit",
                )
            tmp_path = target.with_suffix(".json.tmp")
            tmp_path.write_text(serialized, encoding="utf-8")
            tmp_path.replace(target)
            restored_files.append(filename)

    config_restored = False
    if isinstance(raw_config, dict) and raw_config:
        filtered_cfg = {k: v for k, v in raw_config.items() if k in HrznConfigPatch.model_fields}
        if filtered_cfg:
            patch = HrznConfigPatch.model_validate(filtered_cfg)
            await state.apply_config_patch(patch)
            config_restored = True

    if not config_restored and not restored_files:
        raise HTTPException(
            status_code=400,
            detail="Backup file contained no valid config or token data",
        )

    if restored_files:
        await state.reload_all_plugins()

    state.add_log(
        "system",
        "backup_import",
        f"config={config_restored} files={','.join(restored_files) or 'none'}",
    )
    await state.broadcast_ui()
    return {
        "ok": True,
        "config_restored": config_restored,
        "restored_files": restored_files,
        "state": state.build_ui_snapshot(include_preview=False),
    }


# ----------------------------------------------------------------------------
# WebSocket: ESP32-S3 HRZN-01 Device Endpoint (/ws/device)
# ----------------------------------------------------------------------------
@app.websocket("/ws/device")
async def device_websocket(websocket: WebSocket) -> None:
    await websocket.accept()
    state.add_log("device_ws", "connect", "Incoming connection on /ws/device")
    async with state._lock:
        if state.device_ws is not None:
            with suppress(Exception):
                await state.device_ws.close()
            state.device_ws = None
            state.device_status.connected = False

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue

            msg_type = msg.get("type")
            state.device_status.last_seen = datetime.now(timezone.utc).isoformat()

            if msg_type == "device_hello":
                disp = msg.get("display") or {}
                state.device_status.device_id = msg.get("device_id")
                state.device_status.hw_version = msg.get("hw_version", "HRZN-01")
                state.device_status.fw_version = msg.get("fw_version")
                state.device_status.display_width = int(disp.get("width", HUD_WIDTH))
                state.device_status.display_height = int(disp.get("height", HUD_HEIGHT))

                sync_payload = state.store.config.to_config_sync_payload()
                async with state._ws_send_lock:
                    await websocket.send_text(json.dumps(sync_payload))
                state.renderer.reset_diff_state()
                async with state._lock:
                    state.device_ws = websocket
                    state.device_status.connected = True
                state.add_log(
                    "device_rx",
                    "device_hello",
                    f"{state.device_status.device_id or 'HRZN-01'} "
                    f"({state.device_status.display_width}x{state.device_status.display_height}) -> config_sync sent",
                )
                if state.store.config.autoOffWhenFlapClosed and _is_flap_closed(state.store.config):
                    state.cancel_pending_close_blank()
                    state.cancel_pending_flap_motion()
                    state.flap_motion_state = "closed"
                    state.display_blanked = True
                    async with state._ws_send_lock:
                        await websocket.send_text(
                            json.dumps({"type": "set_brightness", "brightness": 0})
                        )
                    state.add_log(
                        "display",
                        "auto_blank_on",
                        "reason=device_hello_closed; TFT backlight=0, frame streaming paused",
                    )
                else:
                    state.cancel_pending_close_blank()
                    state.display_blanked = False
                    state.wake_stream_loop()
                state._notify_mqtt_states()
                await state.broadcast_ui(include_preview=not state.is_rendering_paused())

            elif msg_type == "telemetry_report":
                state.device_status.uptime_s = int(msg.get("uptime_s", 0))
                state.device_status.rssi_dbm = msg.get("rssi_dbm")
                state.device_status.free_heap = msg.get("free_heap")
                state.device_status.flap_position_pct = int(
                    msg.get("flap_position_pct", state.device_status.flap_position_pct)
                )
                state.device_status.servo_us = int(
                    msg.get("servo_us", state.device_status.servo_us)
                )
                state.device_status.servo_attached = bool(msg.get("servo_attached", False))
                state.device_status.brightness = int(
                    msg.get("brightness", state.device_status.brightness)
                )
                state.device_status.fps = float(msg.get("fps", 0.0))
                state.add_log(
                    "device_rx",
                    "telemetry_report",
                    f"rssi={state.device_status.rssi_dbm}dBm "
                    f"flap={state.device_status.flap_position_pct}% "
                    f"fps={state.device_status.fps:.1f}",
                )
                if not state.device_status.servo_attached:
                    if (
                        state.flap_motion_state == "closing"
                        and _is_flap_closed(state.store.config)
                        and state.device_status.flap_position_pct == 0
                    ):
                        state.cancel_pending_flap_motion()
                        state.flap_motion_state = "closed"
                    elif (
                        state.flap_motion_state == "opening"
                        and not _is_flap_closed(state.store.config)
                        and state.device_status.flap_position_pct == state.store.config.target_angle_pct
                    ):
                        state.cancel_pending_flap_motion()
                        state.flap_motion_state = "open"

                if (
                    state.flap_transitioning
                    and state.store.config.autoOffWhenFlapClosed
                    and _is_flap_closed(state.store.config)
                    and state.device_status.flap_position_pct == 0
                    and not state.device_status.servo_attached
                ):
                    state.cancel_pending_close_blank()
                    await state._enter_display_blank(reason="flap_settled_telemetry")
                else:
                    state._notify_mqtt_states()
                    await state.broadcast_ui(include_preview=False)
    except WebSocketDisconnect:
        pass
    finally:
        if state.device_ws is websocket:
            state.device_ws = None
            state.device_status.connected = False
            state.add_log("device_ws", "disconnect", "HRZN-01 disconnected", level="warn")
            state._notify_mqtt_states()
            await state.broadcast_ui()


# ----------------------------------------------------------------------------
# WebSocket: Vue 3 Companion Dashboard Endpoint (/ws/ui)
# ----------------------------------------------------------------------------
@app.websocket("/ws/ui")
async def ui_websocket(websocket: WebSocket) -> None:
    await websocket.accept()
    state.ui_clients.add(websocket)
    state.add_log("ui_ws", "connect", f"UI client connected (total={len(state.ui_clients)})")
    await websocket.send_text(json.dumps(state.build_ui_snapshot(include_preview=True)))

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue

            msg_type = msg.get("type")
            if msg_type == "flap_move":
                await state.apply_flap(FlapCommand.model_validate(msg))
            elif msg_type == "set_brightness":
                await state.apply_brightness(BrightnessCommand.model_validate(msg))
            elif msg_type == "update_config":
                patch_data = msg.get("config", msg)
                await state.apply_config_patch(HrznConfigPatch.model_validate(patch_data))
            elif msg_type == "update_plugin_settings":
                plugin_id = str(msg.get("plugin_id", ""))
                settings_patch = msg.get("settings")
                if plugin_id and isinstance(settings_patch, dict):
                    await state.apply_plugin_settings(plugin_id, settings_patch)
            elif msg_type == "trigger_plugin_event":
                plugin_id = str(msg.get("plugin_id", ""))
                if plugin_id:
                    await state.trigger_plugin_test_event(plugin_id)
    except WebSocketDisconnect:
        pass
    finally:
        state.ui_clients.discard(websocket)
        state.add_log("ui_ws", "disconnect", f"UI client disconnected (total={len(state.ui_clients)})")


# ----------------------------------------------------------------------------
# Single-Port Static Frontend Serving (`web/dist/`)
# ----------------------------------------------------------------------------
if (WEB_DIST_DIR / "assets").is_dir():
    app.mount(
        "/assets",
        StaticFiles(directory=str(WEB_DIST_DIR / "assets")),
        name="web-assets",
    )


@app.get("/{full_path:path}")
async def serve_spa(full_path: str) -> FileResponse:
    if (
        full_path.startswith("api/")
        or full_path.startswith("ws/")
        or full_path.startswith("plugins-raw/")
    ):
        raise HTTPException(status_code=404, detail="Not found")

    index_file = WEB_DIST_DIR / "index.html"
    if not index_file.is_file():
        raise HTTPException(
            status_code=404,
            detail="Frontend not built yet. Run `cd web && npm install && npm run build`.",
        )

    candidate = (WEB_DIST_DIR / full_path).resolve()
    if full_path and candidate.is_file() and candidate.is_relative_to(WEB_DIST_DIR.resolve()):
        return FileResponse(candidate)

    return FileResponse(index_file, headers={"Cache-Control": "no-store"})
