"""Tkinter desktop UI for AudioHub on Windows (mutually exclusive Listen / Broadcast modes)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import queue
import threading
import tkinter as tk
import weakref
from collections.abc import Callable, Coroutine
from dataclasses import replace
from pathlib import Path
from tkinter import ttk
from typing import Any

from audio_hub import __version__
from audio_hub.audio import BufferProfile, JitterBuffer
from audio_hub.capture import (
    AudioCapture,
    AudioCaptureError,
    LoopbackDeviceInfo,
    PublisherCaptureConfig,
    list_loopback_devices,
)
from audio_hub.config import ListenerAudioConfig
from audio_hub.network import (
    DiscoveredPublisher,
    ListenerClient,
    ListenerState,
    discover_publishers,
)
from audio_hub.output import (
    AudioOutput,
    AudioOutputError,
    OutputDeviceInfo,
    list_output_devices,
)
from audio_hub.protocol import DEFAULT_CONTROL_PORT, MAX_LISTENERS
from audio_hub.publisher_server import (
    ConnectedListenerInfo,
    PublisherServer,
    PublisherServerError,
    PublisherState,
    get_local_lan_ip,
)
from audio_hub.settings import AppMode, load_settings, save_settings
from audio_hub.tray import SystemTrayIcon

_SYSTEM_DEFAULT_OUTPUT_LABEL = "System Default"
_SYSTEM_DEFAULT_CAPTURE_LABEL = "System Default (WASAPI Loopback)"


def _weak_callback(callback: Callable[..., None]) -> Callable[..., None]:
    """Wrap a bound method in a weak reference so worker objects never keep the Tk app alive."""
    method_ref = weakref.WeakMethod(callback)

    def _invoke(*args: Any) -> None:
        target = method_ref()
        if target is not None:
            target(*args)

    return _invoke


class AsyncioBridge:
    """Dedicated background thread hosting an asyncio event loop for network I/O."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._started = threading.Event()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="audiohub-asyncio-bridge",
            daemon=True,
        )

    def start(self) -> None:
        if self._thread.is_alive():
            return
        self._thread.start()
        self._started.wait(timeout=2.0)

    def submit(self, coro: Coroutine[Any, Any, Any]) -> concurrent.futures.Future[Any]:
        if not self._thread.is_alive():
            coro.close()
            raise RuntimeError("AsyncioBridge is not running")
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    def stop(self, timeout: float = 2.0) -> None:
        if not self._thread.is_alive():
            return

        async def _cancel_all() -> None:
            current = asyncio.current_task()
            pending = [t for t in asyncio.all_tasks() if t is not current]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        with contextlib.suppress(Exception):
            fut = asyncio.run_coroutine_threadsafe(_cancel_all(), self._loop)
            fut.result(timeout=min(1.0, timeout))

        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=timeout)
        with contextlib.suppress(Exception):
            self._loop.close()

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._started.set()
        self._loop.run_forever()


class AudioHubApp:
    """Main Tkinter controller coordinating Listen and Broadcast modes safely."""

    def __init__(
        self,
        root: tk.Tk,
        *,
        config_path: Path | None = None,
        sd_module: Any | None = None,
        discover_fn: Callable[..., Coroutine[Any, Any, list[DiscoveredPublisher]]] = discover_publishers,
        server_factory: Callable[..., PublisherServer] = PublisherServer,
        tray_factory: Callable[..., Any] | None = None,
        poll_interval_ms: int = 250,
    ) -> None:
        self._root = root
        self._config_path = config_path
        self._sd_module = sd_module
        self._discover_fn = discover_fn
        self._server_factory = server_factory
        self._tray_factory = tray_factory
        self._poll_interval_ms = poll_interval_ms

        self._settings = load_settings(self._config_path)
        self._bridge = AsyncioBridge()
        self._bridge.start()

        self._shutting_down = False
        self._in_tray = False
        self._tray: Any | None = None
        self._tray_active = False
        self._poll_after_id: str | None = None
        self._ui_queue: queue.Queue[Callable[[], None]] = queue.Queue()

        # Listen mode runtime objects
        self._jitter_buffer = JitterBuffer(profile=self._settings.buffer_profile)
        self._audio_output = AudioOutput(
            self._jitter_buffer,
            config=ListenerAudioConfig(
                output_device=self._settings.output_device,
                buffer_profile=self._settings.buffer_profile,
                volume=self._settings.volume,
            ),
            sd_module=self._sd_module,
            on_device_disconnected=_weak_callback(self._on_output_device_disconnected),
        )
        self._listener_client = self._build_listener_client()
        self._listener_active = False
        self._listener_disconnecting = False
        self._discovered: list[DiscoveredPublisher] = []
        self._output_devices_map: dict[str, int | str | None] = {_SYSTEM_DEFAULT_OUTPUT_LABEL: None}

        # Broadcast mode runtime objects
        self._publisher_server: PublisherServer | None = None
        self._audio_capture: AudioCapture | None = None
        self._broadcasting = False
        self._broadcast_starting = False
        self._capture_devices_map: dict[str, int | str | None] = {_SYSTEM_DEFAULT_CAPTURE_LABEL: None}

        # Tk variables (accessed strictly on the main UI thread)
        self.mode_var = tk.StringVar(value=self._settings.mode.value)
        self.host_var = tk.StringVar(value=self._settings.last_host)
        self.port_var = tk.StringVar(value=str(self._settings.last_port))
        self.output_device_var = tk.StringVar(value=_SYSTEM_DEFAULT_OUTPUT_LABEL)
        self.buffer_profile_var = tk.StringVar(value=self._settings.buffer_profile.display_name)
        self.auto_reconnect_var = tk.BooleanVar(value=self._settings.auto_reconnect)
        self.volume_var = tk.DoubleVar(value=round(self._settings.volume * 100.0, 1))
        self.volume_label_var = tk.StringVar(value=f"{int(round(self._settings.volume * 100))}%")
        self.listen_button_var = tk.StringVar(value="Connect")
        self.listen_status_var = tk.StringVar(value="Idle — select a publisher or enter IP")

        self.capture_device_var = tk.StringVar(value=_SYSTEM_DEFAULT_CAPTURE_LABEL)
        self.publisher_name_var = tk.StringVar(value=self._settings.resolved_publisher_name())
        self.endpoint_var = tk.StringVar(value=f"{get_local_lan_ip()}:{DEFAULT_CONTROL_PORT}")
        self.listeners_count_var = tk.StringVar(value=f"Listeners: 0/{MAX_LISTENERS}")
        self.broadcast_button_var = tk.StringVar(value="Start Broadcast")
        self.broadcast_status_var = tk.StringVar(value="Idle — ready to stream system audio")

        self._configure_window()
        self._init_tray()
        self._build_layout()
        self._populate_audio_devices()
        self._apply_mode_visibility(self._settings.mode)

        if self._settings.mode is AppMode.LISTEN:
            self.refresh_publishers()

        self._schedule_poll()

    @property
    def current_mode(self) -> AppMode:
        return AppMode(self.mode_var.get())

    @property
    def discovered_publishers(self) -> list[DiscoveredPublisher]:
        return list(self._discovered)

    @property
    def is_listening(self) -> bool:
        return self._listener_active

    @property
    def is_broadcasting(self) -> bool:
        return self._broadcasting

    @property
    def is_in_tray(self) -> bool:
        return self._in_tray

    @property
    def is_shutting_down(self) -> bool:
        return self._shutting_down

    def _build_listener_client(self) -> ListenerClient:
        return ListenerClient(
            self._jitter_buffer,
            auto_reconnect=self._settings.auto_reconnect,
            on_state_change=_weak_callback(self._on_listener_state_change),
        )

    def _configure_window(self) -> None:
        self._root.title(f"AudioHub v{__version__}")
        self._root.minsize(460, 470)
        self._root.resizable(True, True)
        self._root.protocol("WM_DELETE_WINDOW", self.minimize_to_tray)

    def _init_tray(self) -> None:
        if self._tray_factory is None:
            return
        try:
            tray = self._tray_factory(
                tooltip=f"AudioHub v{__version__}",
                on_restore=lambda: self._schedule_ui(self.restore_from_tray),
                on_quit=lambda: self._schedule_ui(self.shutdown),
            )
            if tray.start():
                self._tray = tray
                self._tray_active = True
            else:
                self._tray = None
                self._tray_active = False
        except Exception:
            self._tray = None
            self._tray_active = False

    def minimize_to_tray(self) -> None:
        """Hide the main window into the system tray while keeping audio/network active."""
        if self._shutting_down:
            return
        if not self._tray_active or self._tray is None:
            self.shutdown()
            return
        with contextlib.suppress(tk.TclError):
            self._root.withdraw()
        self._in_tray = True

    def restore_from_tray(self) -> None:
        """Restore the main window from the system tray onto the foreground."""
        if self._shutting_down:
            return
        self._in_tray = False
        with contextlib.suppress(tk.TclError):
            self._root.deiconify()
            self._root.lift()
            self._root.focus_force()

    def _build_layout(self) -> None:
        outer = ttk.Frame(self._root, padding=12)
        outer.pack(fill=tk.BOTH, expand=True)

        # Mutually exclusive mode bar
        mode_bar = ttk.LabelFrame(outer, text="Mode", padding=8)
        mode_bar.pack(fill=tk.X, pady=(0, 10))

        ttk.Radiobutton(
            mode_bar,
            text="Listen (Receiver)",
            value=AppMode.LISTEN.value,
            variable=self.mode_var,
            command=lambda: self.switch_mode(AppMode.LISTEN),
        ).pack(side=tk.LEFT, padx=(4, 16))

        ttk.Radiobutton(
            mode_bar,
            text="Broadcast (Publisher)",
            value=AppMode.BROADCAST.value,
            variable=self.mode_var,
            command=lambda: self.switch_mode(AppMode.BROADCAST),
        ).pack(side=tk.LEFT, padx=4)

        self._content_holder = ttk.Frame(outer)
        self._content_holder.pack(fill=tk.BOTH, expand=True)

        self._listen_frame = self._build_listen_panel(self._content_holder)
        self._broadcast_frame = self._build_broadcast_panel(self._content_holder)

    def _build_listen_panel(self, parent: ttk.Frame) -> ttk.Frame:
        panel = ttk.Frame(parent)

        # Discovered LAN Publishers
        disc_box = ttk.LabelFrame(panel, text="Available Publishers in LAN", padding=8)
        disc_box.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        list_row = ttk.Frame(disc_box)
        list_row.pack(fill=tk.BOTH, expand=True)

        self._publishers_listbox = tk.Listbox(list_row, height=5, exportselection=False)
        self._publishers_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self._publishers_listbox.bind("<<ListboxSelect>>", self._on_publisher_selected)
        self._publishers_listbox.bind("<Double-Button-1>", self._on_publisher_double_clicked)

        scrollbar = ttk.Scrollbar(list_row, orient=tk.VERTICAL, command=self._publishers_listbox.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self._publishers_listbox.configure(yscrollcommand=scrollbar.set)

        self._refresh_btn = ttk.Button(disc_box, text="Refresh", command=self.refresh_publishers)
        self._refresh_btn.pack(anchor=tk.E, pady=(6, 0))

        # Connection target & audio settings
        conn_box = ttk.LabelFrame(panel, text="Connection & Playback", padding=8)
        conn_box.pack(fill=tk.X, pady=(0, 8))
        conn_box.columnconfigure(1, weight=1)

        ttk.Label(conn_box, text="Host IP:").grid(row=0, column=0, sticky=tk.W, pady=3, padx=(0, 6))
        addr_row = ttk.Frame(conn_box)
        addr_row.grid(row=0, column=1, sticky=tk.EW, pady=3)
        self._host_entry = ttk.Entry(addr_row, textvariable=self.host_var)
        self._host_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(addr_row, text="Port:").pack(side=tk.LEFT, padx=(8, 4))
        self._port_entry = ttk.Entry(addr_row, textvariable=self.port_var, width=7)
        self._port_entry.pack(side=tk.LEFT)

        ttk.Label(conn_box, text="Output Device:").grid(row=1, column=0, sticky=tk.W, pady=3, padx=(0, 6))
        self._output_combo = ttk.Combobox(
            conn_box,
            textvariable=self.output_device_var,
            state="readonly",
        )
        self._output_combo.grid(row=1, column=1, sticky=tk.EW, pady=3)
        self._output_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_output_device_changed())

        ttk.Label(conn_box, text="Buffer Profile:").grid(row=2, column=0, sticky=tk.W, pady=3, padx=(0, 6))
        self._profile_combo = ttk.Combobox(
            conn_box,
            textvariable=self.buffer_profile_var,
            values=[BufferProfile.STABLE_WIFI.display_name, BufferProfile.LOW_LATENCY.display_name],
            state="readonly",
        )
        self._profile_combo.grid(row=2, column=1, sticky=tk.EW, pady=3)
        self._profile_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_buffer_profile_changed())

        ttk.Label(conn_box, text="Volume:").grid(row=3, column=0, sticky=tk.W, pady=3, padx=(0, 6))
        vol_row = ttk.Frame(conn_box)
        vol_row.grid(row=3, column=1, sticky=tk.EW, pady=3)
        self._volume_scale = ttk.Scale(
            vol_row,
            from_=0.0,
            to=200.0,
            variable=self.volume_var,
            command=self._on_volume_changed,
        )
        self._volume_scale.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(vol_row, textvariable=self.volume_label_var, width=5).pack(side=tk.LEFT, padx=(6, 0))

        ttk.Checkbutton(
            conn_box,
            text="Auto-reconnect on connection drop",
            variable=self.auto_reconnect_var,
            command=self._on_auto_reconnect_changed,
        ).grid(row=4, column=0, columnspan=2, sticky=tk.W, pady=(4, 2))

        self._connect_btn = ttk.Button(
            panel,
            textvariable=self.listen_button_var,
            command=self.toggle_listen,
        )
        self._connect_btn.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(panel, textvariable=self.listen_status_var, wraplength=430).pack(anchor=tk.W)
        return panel

    def _build_broadcast_panel(self, parent: ttk.Frame) -> ttk.Frame:
        panel = ttk.Frame(parent)

        cfg_box = ttk.LabelFrame(panel, text="Broadcast Settings (WASAPI Loopback)", padding=8)
        cfg_box.pack(fill=tk.X, pady=(0, 8))
        cfg_box.columnconfigure(1, weight=1)

        ttk.Label(cfg_box, text="Broadcast Name:").grid(row=0, column=0, sticky=tk.W, pady=4, padx=(0, 6))
        self._pub_name_entry = ttk.Entry(cfg_box, textvariable=self.publisher_name_var)
        self._pub_name_entry.grid(row=0, column=1, sticky=tk.EW, pady=4)

        ttk.Label(cfg_box, text="Capture Device:").grid(row=1, column=0, sticky=tk.W, pady=4, padx=(0, 6))
        self._capture_combo = ttk.Combobox(
            cfg_box,
            textvariable=self.capture_device_var,
            state="readonly",
        )
        self._capture_combo.grid(row=1, column=1, sticky=tk.EW, pady=4)
        self._capture_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_capture_device_changed())

        info_box = ttk.LabelFrame(panel, text="Server Status", padding=8)
        info_box.pack(fill=tk.X, pady=(0, 8))
        info_box.columnconfigure(1, weight=1)

        ttk.Label(info_box, text="LAN Endpoint:").grid(row=0, column=0, sticky=tk.W, pady=3, padx=(0, 6))
        ttk.Label(info_box, textvariable=self.endpoint_var).grid(row=0, column=1, sticky=tk.W, pady=3)

        ttk.Label(info_box, text="Active Clients:").grid(row=1, column=0, sticky=tk.W, pady=3, padx=(0, 6))
        ttk.Label(info_box, textvariable=self.listeners_count_var).grid(
            row=1, column=1, sticky=tk.W, pady=3
        )

        ttk.Label(info_box, text="Connected Listeners:").grid(row=2, column=0, sticky=tk.W, pady=3, padx=(0, 6))
        
        listeners_frame = ttk.Frame(info_box)
        listeners_frame.grid(row=2, column=1, sticky=tk.EW, pady=3)
        listeners_frame.columnconfigure(0, weight=1)

        self._listeners_listbox = tk.Listbox(listeners_frame, height=3, exportselection=False)
        self._listeners_listbox.grid(row=0, column=0, sticky=tk.EW, pady=(0, 4))
        self._connected_listeners_map: list[ConnectedListenerInfo] = []

        self._kick_btn = ttk.Button(
            listeners_frame,
            text="Disconnect Selected Listener",
            command=self._kick_selected_listener,
        )
        self._kick_btn.grid(row=1, column=0, sticky=tk.EW)

        self._broadcast_btn = ttk.Button(
            panel,
            textvariable=self.broadcast_button_var,
            command=self.toggle_broadcast,
        )
        self._broadcast_btn.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(panel, textvariable=self.broadcast_status_var, wraplength=430).pack(anchor=tk.W)
        return panel

    def _populate_audio_devices(self) -> None:
        # Output devices
        out_map: dict[str, int | str | None] = {_SYSTEM_DEFAULT_OUTPUT_LABEL: None}
        out_labels = [_SYSTEM_DEFAULT_OUTPUT_LABEL]
        selected_out_label = _SYSTEM_DEFAULT_OUTPUT_LABEL
        try:
            devices: list[OutputDeviceInfo] = list_output_devices(sd_module=self._sd_module)
            for dev in devices:
                label = f"{dev.name} [{dev.hostapi_name}]"
                if label in out_map:
                    label = f"{label} (#{dev.index})"
                out_map[label] = dev.name
                out_labels.append(label)
                if (
                    self._settings.output_device == dev.name
                    or self._settings.output_device == dev.index
                ):
                    selected_out_label = label
        except AudioOutputError:
            pass

        self._output_devices_map = out_map
        self._output_combo.configure(values=out_labels)
        self.output_device_var.set(selected_out_label)

        # Capture (WASAPI Loopback) devices
        cap_map: dict[str, int | str | None] = {_SYSTEM_DEFAULT_CAPTURE_LABEL: None}
        cap_labels = [_SYSTEM_DEFAULT_CAPTURE_LABEL]
        selected_cap_label = _SYSTEM_DEFAULT_CAPTURE_LABEL
        try:
            loopback_devices: list[LoopbackDeviceInfo] = list_loopback_devices(
                sd_module=self._sd_module
            )
            for dev in loopback_devices:
                label = f"{dev.name} ({int(dev.default_samplerate)} Hz)"
                if label in cap_map:
                    label = f"{label} (#{dev.index})"
                cap_map[label] = dev.name
                cap_labels.append(label)
                if (
                    self._settings.capture_device == dev.name
                    or self._settings.capture_device == dev.index
                ):
                    selected_cap_label = label
        except AudioCaptureError:
            pass

        self._capture_devices_map = cap_map
        self._capture_combo.configure(values=cap_labels)
        self.capture_device_var.set(selected_cap_label)

    def _apply_mode_visibility(self, mode: AppMode) -> None:
        if mode is AppMode.LISTEN:
            self._broadcast_frame.pack_forget()
            self._listen_frame.pack(fill=tk.BOTH, expand=True)
        else:
            self._listen_frame.pack_forget()
            self._broadcast_frame.pack(fill=tk.BOTH, expand=True)

    def switch_mode(self, new_mode: AppMode) -> None:
        """Switch between mutually exclusive Listen and Broadcast modes safely."""
        self.mode_var.set(new_mode.value)
        if new_mode is AppMode.LISTEN and (self._broadcasting or self._broadcast_starting):
            self.stop_broadcast()
        elif new_mode is AppMode.BROADCAST and self._listener_active:
            self.stop_listen()

        self._apply_mode_visibility(new_mode)
        self._update_settings(mode=new_mode)
        if new_mode is AppMode.LISTEN:
            self.refresh_publishers()

    def refresh_publishers(self) -> None:
        """Scan the local network for active AudioHub Publishers."""
        if self._shutting_down:
            return
        self._refresh_btn.configure(state="disabled")
        self.listen_status_var.set("Scanning LAN for publishers...")

        def _on_done(fut: concurrent.futures.Future[Any]) -> None:
            try:
                items = fut.result()
            except Exception as exc:
                err_text = str(exc)
                self._schedule_ui(lambda: self._apply_discovered_publishers([], error=err_text))
                return
            self._schedule_ui(lambda: self._apply_discovered_publishers(items))

        fut = self._bridge.submit(self._discover_fn())
        fut.add_done_callback(_on_done)

    def _apply_discovered_publishers(
        self,
        publishers: list[DiscoveredPublisher],
        *,
        error: str | None = None,
    ) -> None:
        if self._shutting_down:
            return
        self._refresh_btn.configure(state="normal")
        self._discovered = list(publishers)
        self._publishers_listbox.delete(0, tk.END)
        for item in self._discovered:
            row = (
                f"{item.publisher_name} ({item.platform}) — "
                f"{item.host}:{item.tcp_port} [{item.listeners}/{item.max_listeners}]"
            )
            self._publishers_listbox.insert(tk.END, row)

        if error:
            self.listen_status_var.set(f"Discovery failed: {error}")
        elif not self._listener_active:
            count = len(self._discovered)
            self.listen_status_var.set(
                f"Found {count} publisher(s) in LAN" if count else "No publishers found in LAN"
            )

    def select_discovered_index(self, index: int) -> None:
        """Programmatically or interactively select a discovered publisher row."""
        if 0 <= index < len(self._discovered):
            self._publishers_listbox.selection_clear(0, tk.END)
            self._publishers_listbox.selection_set(index)
            chosen = self._discovered[index]
            self.host_var.set(chosen.host)
            self.port_var.set(str(chosen.tcp_port))
            self._update_settings(last_host=chosen.host, last_port=chosen.tcp_port)

    def _on_publisher_selected(self, _event: Any) -> None:
        selection = self._publishers_listbox.curselection()
        if selection:
            self.select_discovered_index(int(selection[0]))

    def _on_publisher_double_clicked(self, _event: Any) -> None:
        self._on_publisher_selected(None)
        if (
            not self._listener_active
            and not self._listener_disconnecting
            and self.host_var.get().strip()
        ):
            self.start_listen()

    def toggle_listen(self) -> None:
        if self._listener_disconnecting:
            return
        if self._listener_active:
            self.stop_listen()
        else:
            self.start_listen()

    def start_listen(self) -> None:
        """Start audio output and connect ListenerClient to the configured host:port."""
        if self._listener_disconnecting:
            return
        host = self.host_var.get().strip()
        if not host:
            self.listen_status_var.set("Error: Enter a Publisher IP address or select from list")
            return

        try:
            port = int(self.port_var.get().strip())
            if port < 1 or port > 65535:
                raise ValueError
        except ValueError:
            self.listen_status_var.set("Error: Port must be between 1 and 65535")
            return

        if self._broadcasting or self._broadcast_starting:
            self.stop_broadcast()

        self._update_settings(last_host=host, last_port=port)
        self._jitter_buffer.reset()

        try:
            self._audio_output.start()
        except AudioOutputError as exc:
            self.listen_status_var.set(f"Audio output error: {exc}")
            return

        self._listener_client.set_auto_reconnect(bool(self.auto_reconnect_var.get()))
        self._listener_active = True
        self.listen_button_var.set("Disconnect")
        self.listen_status_var.set(f"Connecting to {host}:{port}...")
        self._bridge.submit(self._listener_client.connect(host, port))

    def stop_listen(self) -> None:
        """Disconnect ListenerClient, flush LEAVE, and stop PortAudio output."""
        if self._listener_disconnecting:
            return
        self._listener_active = False
        self._listener_disconnecting = True
        self.listen_button_var.set("Disconnecting...")
        self._connect_btn.configure(state="disabled")
        self.listen_status_var.set("Disconnecting...")
        self._audio_output.stop()

        async def _disconnect_sequence() -> None:
            try:
                with contextlib.suppress(Exception):
                    await self._listener_client.disconnect()
            finally:
                self._schedule_ui(self._on_listener_disconnect_finished)

        try:
            self._bridge.submit(_disconnect_sequence())
        except Exception:
            self._on_listener_disconnect_finished()

    def _on_listener_disconnect_finished(self) -> None:
        self._listener_disconnecting = False
        if self._listener_active or self._shutting_down:
            return
        self._connect_btn.configure(state="normal")
        self.listen_button_var.set("Connect")
        self.listen_status_var.set("Disconnected")

    def toggle_broadcast(self) -> None:
        if self._broadcast_starting:
            return
        if self._broadcasting:
            self.stop_broadcast()
        else:
            self.start_broadcast()

    def start_broadcast(self) -> None:
        """Start PublisherServer and WASAPI Loopback AudioCapture."""
        if self._broadcasting or self._broadcast_starting:
            return
        if self._listener_active:
            self.stop_listen()

        raw_name = self.publisher_name_var.get().strip()
        self._update_settings(publisher_name=raw_name)
        resolved_name = self._settings.resolved_publisher_name()
        self.publisher_name_var.set(resolved_name)

        capture_dev = self._capture_devices_map.get(self.capture_device_var.get())
        server = self._server_factory(
            publisher_name=resolved_name,
            on_state_change=_weak_callback(self._on_publisher_state_change),
            on_listeners_change=_weak_callback(self._on_publisher_listeners_change),
        )
        capture = AudioCapture(
            config=PublisherCaptureConfig(device=capture_dev),
            sd_module=self._sd_module,
            on_frame=server.publish_frame,
            on_device_disconnected=_weak_callback(self._on_capture_device_disconnected),
        )

        self._broadcast_starting = True
        self.broadcast_button_var.set("Starting...")
        self.broadcast_status_var.set("Starting WASAPI loopback and network server...")

        async def _start_sequence() -> tuple[PublisherServer, AudioCapture]:
            await server.start()
            try:
                capture.start()
            except Exception:
                await server.stop()
                raise
            return server, capture

        def _on_started(fut: concurrent.futures.Future[Any]) -> None:
            try:
                started_server, started_capture = fut.result()
            except (PublisherServerError, AudioCaptureError, Exception) as exc:
                err_text = str(exc)
                self._schedule_ui(lambda: self._on_broadcast_start_failed(err_text))
                return
            self._schedule_ui(
                lambda: self._on_broadcast_started(started_server, started_capture)
            )

        fut = self._bridge.submit(_start_sequence())
        fut.add_done_callback(_on_started)

    def _on_broadcast_started(
        self,
        server: PublisherServer,
        capture: AudioCapture,
    ) -> None:
        self._broadcast_starting = False
        if self._shutting_down or self.current_mode is not AppMode.BROADCAST:
            capture.stop()
            with contextlib.suppress(Exception):
                self._bridge.submit(server.stop())
            return

        self._publisher_server = server
        server._bridge = self._bridge
        self._audio_capture = capture
        self._broadcasting = True
        self.broadcast_button_var.set("Stop Broadcast")
        self.endpoint_var.set(f"{get_local_lan_ip()}:{server.tcp_port}")
        self.listeners_count_var.set(f"Listeners: 0/{MAX_LISTENERS}")
        self.broadcast_status_var.set(
            f"Broadcasting ({capture.stats().device_name or 'Default'})"
        )

    def _on_broadcast_start_failed(self, error_text: str) -> None:
        self._broadcast_starting = False
        self._broadcasting = False
        self._publisher_server = None
        self._audio_capture = None
        self.broadcast_button_var.set("Start Broadcast")
        self.broadcast_status_var.set(f"Broadcast failed: {error_text}")

    def stop_broadcast(self) -> None:
        """Stop WASAPI Loopback capture and close PublisherServer."""
        capture = self._audio_capture
        server = self._publisher_server
        self._audio_capture = None
        self._publisher_server = None
        self._broadcasting = False
        self._broadcast_starting = False

        if capture is not None:
            capture.stop()
        if server is not None:
            with contextlib.suppress(Exception):
                self._bridge.submit(server.stop())

        self.broadcast_button_var.set("Start Broadcast")
        self.listeners_count_var.set(f"Listeners: 0/{MAX_LISTENERS}")
        self.broadcast_status_var.set("Broadcast stopped")

    def _on_output_device_changed(self) -> None:
        label = self.output_device_var.get().strip()
        if label in self._output_devices_map:
            selected = self._output_devices_map[label]
        elif not label or label == _SYSTEM_DEFAULT_OUTPUT_LABEL:
            selected = None
        else:
            selected = label
        self._update_settings(output_device=selected)
        try:
            self._audio_output.set_device(selected)
        except AudioOutputError as exc:
            self.listen_status_var.set(f"Output device error: {exc}")

    def _on_buffer_profile_changed(self) -> None:
        label = self.buffer_profile_var.get()
        profile = (
            BufferProfile.LOW_LATENCY
            if label == BufferProfile.LOW_LATENCY.display_name
            else BufferProfile.STABLE_WIFI
        )
        if profile is self._settings.buffer_profile:
            return

        self._update_settings(buffer_profile=profile)
        self._jitter_buffer.set_profile(profile)
        self._audio_output.set_buffer_profile(profile)
        self._listener_client.set_buffer_profile(profile)

    def _on_auto_reconnect_changed(self) -> None:
        enabled = bool(self.auto_reconnect_var.get())
        self._listener_client.set_auto_reconnect(enabled)
        self._update_settings(auto_reconnect=enabled)

    def _on_volume_changed(self, raw_value: str) -> None:
        try:
            pct = float(raw_value)
        except ValueError:
            return
        pct = max(0.0, min(200.0, pct))
        gain = round(pct / 100.0, 3)
        self.volume_label_var.set(f"{int(round(pct))}%")
        self._audio_output.set_volume(gain)
        self._update_settings(volume=gain)

    def _on_capture_device_changed(self) -> None:
        label = self.capture_device_var.get().strip()
        if label in self._capture_devices_map:
            selected = self._capture_devices_map[label]
        elif not label or label == _SYSTEM_DEFAULT_CAPTURE_LABEL:
            selected = None
        else:
            selected = label
        self._update_settings(capture_device=selected)
        if self._audio_capture is not None and self._broadcasting:
            try:
                self._audio_capture.set_device(selected)
            except AudioCaptureError as exc:
                self.broadcast_status_var.set(f"Capture device error: {exc}")

    def _on_listener_state_change(self, state: ListenerState, detail: str) -> None:
        def _apply() -> None:
            if not self._listener_active:
                return
            if state is ListenerState.DISCONNECTED:
                self._listener_active = False
                self.listen_button_var.set("Connect")
                self._audio_output.stop()
                self.listen_status_var.set(detail or "Disconnected")
            elif state is ListenerState.ERROR and not self.auto_reconnect_var.get():
                self._listener_active = False
                self.listen_button_var.set("Connect")
                self._audio_output.stop()
                self.listen_status_var.set(f"Error: {detail}")
            else:
                self.listen_status_var.set(f"{state.value}: {detail}" if detail else state.value)

        self._schedule_ui(_apply)

    def _on_output_device_disconnected(self, reason: str) -> None:
        def _recover() -> None:
            recovered = self._audio_output.recover_default_device()
            self.output_device_var.set(_SYSTEM_DEFAULT_OUTPUT_LABEL)
            self._update_settings(output_device=None)
            if recovered:
                self.listen_status_var.set(f"{reason} — switched to System Default")
            else:
                self.listen_status_var.set(f"{reason} — no fallback device available")

        self._schedule_ui(_recover)

    def _on_publisher_state_change(self, state: PublisherState, detail: str) -> None:
        self._schedule_ui(
            lambda: self.broadcast_status_var.set(f"{state.value}: {detail}" if detail else state.value)
        )

    def _on_publisher_listeners_change(self, listeners: tuple[ConnectedListenerInfo, ...]) -> None:
        self._schedule_ui(lambda: self._apply_connected_listeners(listeners))

    def _apply_connected_listeners(self, listeners: tuple[ConnectedListenerInfo, ...]) -> None:
        self._connected_listeners_map = list(listeners)
        self._listeners_listbox.delete(0, tk.END)
        for s in listeners:
            name = s.device_name or s.client or "Listener"
            label = f"{name} ({s.peer_ip}:{s.udp_port})"
            self._listeners_listbox.insert(tk.END, label)
        count = len(listeners)
        self.listeners_count_var.set(f"Listeners: {count}/{MAX_LISTENERS}")

    def _kick_selected_listener(self) -> None:
        selection = self._listeners_listbox.curselection()
        if not selection:
            if self._listeners_listbox.size() == 1 and len(self._connected_listeners_map) == 1:
                idx = 0
            else:
                return
        else:
            idx = int(selection[0])
        if idx < 0 or idx >= len(self._connected_listeners_map):
            return
        target = self._connected_listeners_map[idx]
        server = self._publisher_server
        if server is not None:
            server.disconnect_listener(target.client_id)

    def _on_capture_device_disconnected(self, reason: str) -> None:
        def _stop_on_disconnect() -> None:
            self.stop_broadcast()
            self.broadcast_status_var.set(f"Stopped: {reason}")

        self._schedule_ui(_stop_on_disconnect)

    def flush_ui(self) -> None:
        """Drain all queued UI callbacks on the main Tkinter thread."""
        while True:
            try:
                callback = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if self._shutting_down:
                break
            with contextlib.suppress(tk.TclError, RuntimeError):
                callback()

    def _schedule_poll(self) -> None:
        if self._shutting_down:
            return
        self._poll_after_id = self._root.after(self._poll_interval_ms, self._poll_diagnostics)

    def _poll_diagnostics(self) -> None:
        if self._shutting_down:
            return
        self.flush_ui()
        if self._shutting_down:
            return
        if self._listener_active:
            st = self._listener_client.status()
            jb = self._jitter_buffer.stats()
            if st.state is ListenerState.PLAYING:
                name = st.publisher_name or f"{st.host}:{st.port}"
                self.listen_status_var.set(
                    f"Playing from {name} | Buffer: {jb.buffered_frames}/{jb.target_frames} | Lost: {jb.lost_packets}"
                )
        elif self._broadcasting and self._publisher_server is not None and self._audio_capture is not None:
            srv = self._publisher_server.status()
            cap = self._audio_capture.stats()
            self._apply_connected_listeners(srv.listeners)
            self.broadcast_status_var.set(
                f"Broadcasting ({cap.device_name or 'Default'}) | Frames: {cap.frames_emitted} | Packets: {srv.packets_sent}"
            )

        self._schedule_poll()

    def _update_settings(self, **changes: Any) -> None:
        self._settings = replace(self._settings, **changes)

    def _schedule_ui(self, fn: Callable[[], None]) -> None:
        if self._shutting_down:
            return
        self._ui_queue.put_nowait(fn)

    def shutdown(self) -> None:
        """Stop active audio/network sessions, save settings, and destroy the Tkinter window."""
        if self._shutting_down:
            return
        self._shutting_down = True

        if self._poll_after_id is not None:
            with contextlib.suppress(tk.TclError):
                self._root.after_cancel(self._poll_after_id)
            self._poll_after_id = None

        if self._tray is not None:
            tray = self._tray
            self._tray = None
            self._tray_active = False
            with contextlib.suppress(Exception):
                tray.stop()
        self._in_tray = False

        while True:
            try:
                self._ui_queue.get_nowait()
            except queue.Empty:
                break

        raw_pub_name = self.publisher_name_var.get().strip()
        self._update_settings(publisher_name=raw_pub_name)
        with contextlib.suppress(OSError):
            save_settings(self._settings, self._config_path)

        if self._audio_capture is not None:
            self._audio_capture.stop()
            self._audio_capture = None

        self._audio_output.stop()

        if self._publisher_server is not None:
            server = self._publisher_server
            self._publisher_server = None
            with contextlib.suppress(Exception):
                self._bridge.submit(server.stop()).result(timeout=1.0)

        if self._listener_active or self._listener_disconnecting:
            self._listener_active = False
            self._listener_disconnecting = False
            with contextlib.suppress(Exception):
                self._bridge.submit(self._listener_client.disconnect()).result(timeout=1.0)

        self._bridge.stop(timeout=1.5)
        with contextlib.suppress(tk.TclError):
            self._root.destroy()


def run_gui(*, config_path: Path | None = None) -> int:
    """Create the root Tkinter window and run the AudioHub event loop."""
    root = tk.Tk()
    AudioHubApp(root, config_path=config_path, tray_factory=SystemTrayIcon)
    root.mainloop()
    return 0