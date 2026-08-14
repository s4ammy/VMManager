"""Console tab: VNC and SPICE clients, detaching, paste and keys."""

from __future__ import annotations

from .common import *  # noqa: F403 - shared imports for the tab modules


def pick_display(graphics, spice_available: bool):
    """Which of a machine's displays to connect to.

    SPICE first where this build can speak it: it carries the clipboard and
    the guest resize, and VNC carries neither. Preferring VNC - as this did
    - meant adding a SPICE display changed nothing, and the clipboard went
    on quietly not working with no way to tell why.
    """
    spice = next(
        (g for g in graphics
         if g.type == "spice" and (g.port > 0 or g.tls_port > 0)),
        None,
    )
    vnc = next(
        (g for g in graphics if g.type == "vnc" and (g.port > 0 or g.socket)),
        None,
    )
    if spice is not None and spice_available:
        return spice
    # no spice-glib here, so VNC even though it can do less; a SPICE-only
    # machine still returns its display, and the client says what is missing
    return vnc or spice


def dropped_files(mime) -> list[str]:
    """Local file paths out of a drag's mime data; anything else is skipped."""
    if not mime.hasUrls():
        return []
    return [u.toLocalFile() for u in mime.urls() if u.isLocalFile()]


def drop_destination(os_key: str, filename: str) -> str:
    """Where a dropped file lands inside the guest.

    /tmp exists on every Unix guest; Windows has no /tmp, so files go to
    the Public profile, which every account can read.
    """
    if os_key == "windows":
        return f"C:\\Users\\Public\\{filename}"
    return f"/tmp/{filename}"


class ConsoleMixin:
    """Mixed into DetailPage; expects its attributes."""

    _display_health = None  # last read of what the definition does for us
    _relay_config = None  # persistent Smooth Console definition
    _looking_glass_info = None  # official Looking Glass hardware/live endpoint
    _looking_glass_guest = None
    _looking_glass_dialog = None
    _hint_base = ""  # the hint without the display note, so it can be recomposed

    def _build_console(self) -> QWidget:
        from PySide6.QtWidgets import QStackedWidget

        page = QWidget()
        box = QVBoxLayout(page)
        box.setContentsMargins(0, 12, 0, 0)
        box.setSpacing(10)
        self.vnc = VncClient()
        self.vnc.state_changed.connect(self._console_state_changed)
        self.vnc.password_required.connect(self._vnc_ask_password)
        self.vnc.grab_changed.connect(self._grab_changed)
        self.spice = SpiceClient()
        self.spice.state_changed.connect(self._console_state_changed)
        self.spice.mouse_mode_changed.connect(self._spice_mouse_hint)
        self.spice.capture_changed.connect(self._spice_capture_changed)
        self.spice.grab_changed.connect(self._grab_changed)
        self.spice.usb_changed.connect(self._on_usb_changed)
        self.spice.monitors_changed.connect(self._monitors_changed)
        self.ivshmem = IvshmemClient()
        self.ivshmem.state_changed.connect(self._console_state_changed)
        self.ivshmem.metrics_changed.connect(self._relay_metrics_changed)
        self.looking_glass = LookingGlassViewer()
        self.looking_glass.state_changed.connect(self._console_state_changed)
        self._lg_waiting_for_login = False
        self._lg_session_probe_pending = False
        self._lg_session_timer = QTimer(self)
        self._lg_session_timer.setInterval(2000)
        self._lg_session_timer.timeout.connect(self._retry_looking_glass_login)
        self.console_stack = QStackedWidget()
        self.console_stack.setMinimumHeight(300)
        self.console_stack.addWidget(self.vnc)
        self.console_stack.addWidget(self.spice)
        self.console_stack.addWidget(self.ivshmem)
        self.console_stack.addWidget(self.looking_glass)
        box.addWidget(self.console_stack, 1)
        # files dropped on the console are sent into the guest via the agent
        self.console_stack.setAcceptDrops(True)
        self.console_stack.installEventFilter(self)
        self._tunnel: SSHTunnel | None = None

        # Four controls, not seven: the everyday ones stay out, the rest live
        # behind "⋯" so the row never squeezes its own labels on a narrow
        # window. The hint is allowed to be clipped instead of pushing buttons.
        from PySide6.QtWidgets import QSizePolicy

        row = QHBoxLayout()
        row.setSpacing(8)
        self.console_hint = QLabel("connect starts automatically while running")
        self.console_hint.setObjectName("ConsoleHint")
        self.console_hint.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        row.addWidget(self.console_hint, 1)
        # One button, two jobs: add a display when there is none to connect
        # to, offer the display fixes when the one there is holds the console
        # back. Both are "the machine's definition is why this is not working".
        self.console_fix = QPushButton("Add VNC display")
        self.console_fix.setProperty("class", "GhostButton")
        self._console_fix_job = "display"
        self.console_fix.clicked.connect(self._console_fix_clicked)
        self.console_fix.hide()
        row.addWidget(self.console_fix)
        # Only shown for a guest that actually has more than one head, so
        # the usual single-monitor console is unchanged.
        self.monitor_combo = QComboBox()
        self.monitor_combo.setToolTip(
            "Which of the guest's monitors this view is painting"
        )
        self.monitor_combo.currentIndexChanged.connect(self._monitor_chosen)
        self.monitor_combo.hide()
        row.addWidget(self.monitor_combo)
        keys_btn = QPushButton("Send key ▾")
        keys_btn.setProperty("class", "GhostButton")
        keys_btn.clicked.connect(lambda: self._keys_menu(keys_btn))
        row.addWidget(keys_btn)
        paste_btn = QPushButton("Paste ▾")
        paste_btn.setProperty("class", "GhostButton")
        paste_btn.clicked.connect(lambda: self._paste_menu(paste_btn))
        row.addWidget(paste_btn)
        self.looking_glass_popout = QPushButton("Pop out LG ⧉")
        self.looking_glass_popout.setProperty("class", "GhostButton")
        self.looking_glass_popout.setToolTip(
            "Open the actual Looking Glass client in its own native window"
        )
        self.looking_glass_popout.clicked.connect(self._popout_looking_glass)
        self.looking_glass_popout.hide()
        row.addWidget(self.looking_glass_popout)
        detach_btn = QPushButton("Detach ⧉")
        detach_btn.setProperty("class", "GhostButton")
        detach_btn.setToolTip("Console in its own window - F11 for fullscreen")
        detach_btn.clicked.connect(self._detach_console)
        row.addWidget(detach_btn)
        more_btn = QPushButton("⋯")
        more_btn.setProperty("class", "IconButton")
        more_btn.setToolTip(
            "Reconnect, display setup, keyboard grab, screenshot, external viewer"
        )
        more_btn.clicked.connect(lambda: self._console_more_menu(more_btn))
        row.addWidget(more_btn)
        box.addLayout(row)
        return page

    def eventFilter(self, obj, event) -> bool:
        if obj is getattr(self, "console_stack", None):
            from PySide6.QtCore import QEvent

            if event.type() in (QEvent.Type.DragEnter, QEvent.Type.DragMove):
                if dropped_files(event.mimeData()):
                    event.acceptProposedAction()
                    return True
            elif event.type() == QEvent.Type.Drop:
                paths = dropped_files(event.mimeData())
                if paths:
                    event.acceptProposedAction()
                    self._send_dropped(paths)
                    return True
        return super().eventFilter(obj, event)

    def _send_dropped(self, paths: list[str]) -> None:
        if not self.uuid:
            return
        if not self._snap or self._snap.state != "running":
            self.console_hint.setText(
                "dropped file not sent - the machine is not running"
            )
            return
        uuid = self.uuid
        os_key = self._snap.os_key
        remaining = list(paths)
        total = len(paths)

        def send_next() -> None:
            if not remaining:
                return
            local = remaining.pop(0)
            dest = drop_destination(os_key, local.rsplit("/", 1)[-1])
            n = total - len(remaining)
            self.console_hint.setText(
                f"sending {local.rsplit('/', 1)[-1]} → {dest}"
                + (f" ({n}/{total})" if total > 1 else "")
                + "…"
            )

            def done(msg) -> None:
                self.console_hint.setText(str(msg))
                send_next()

            run_task(
                lambda: svc_send_file(uuid, local, dest),
                done=done,
                failed=lambda m: self.console_hint.setText(
                    "send failed - it needs qemu-guest-agent in the guest: "
                    f"{m}"
                ),
            )

        send_next()

    def _console_more_menu(self, anchor: QPushButton) -> None:
        menu = QMenu(self)
        menu.addAction("Reconnect", lambda: self._connect_console(forced=True))
        menu.addAction("Display setup…", self._display_setup)
        self._add_looking_glass_menu(menu)
        self._add_smooth_console_menu(menu)
        client = self._active_client()
        if client is not None and getattr(client, "grab", None) is not None:
            if client.grab.held:
                menu.addAction("Release the keyboard", client.release_input)
            else:
                menu.addAction("Send every key to the guest", client.take_input)
        self._add_usb_menu(menu)
        menu.addAction("Save screenshot…", self._save_screenshot)
        menu.addAction(
            "Open in virt-viewer",
            lambda: self.uuid and open_external(self.uuid, "viewer"),
        )
        menu.exec(anchor.mapToGlobal(anchor.rect().bottomLeft()))

    def _add_looking_glass_menu(self, menu: QMenu) -> None:
        lg = QMenu("Looking Glass", menu)
        menu.addMenu(lg)
        info = self._looking_glass_info
        client = find_looking_glass_client()
        if info is None:
            status_text = "status not checked"
        elif not info.configured:
            status_text = "not configured"
        elif info.running and not looking_glass_path_writable(info):
            status_text = "configured · memory permission needed"
        elif info.running:
            status_text = "ready" if client else "configured · client missing"
        else:
            status_text = "configured · starts with the VM"
        status = lg.addAction(status_text)
        status.setEnabled(False)
        lg.addSeparator()
        embedded = lg.addAction("Open inside VMManager", self._open_looking_glass)
        embedded.setEnabled(bool(info and info.running and info.configured and client))
        popout = lg.addAction("Pop out native client", self._popout_looking_glass)
        popout.setEnabled(bool(info and info.running and info.configured and client))
        recovery = lg.addAction(
            "Use recovery display for sign-in / UAC",
            self._use_looking_glass_recovery,
        )
        recovery.setEnabled(
            self._input_client() is not None or self._vnc_target is not None
        )
        lg.addAction("Setup and readiness…", self._show_looking_glass_setup)
        if info and info.running and info.path and not looking_glass_path_writable(info):
            lg.addAction("Fix shared-memory access", self._fix_looking_glass_access)
        if info and info.configured and self._snap and self._snap.state == "shutoff":
            lg.addSeparator()
            lg.addAction("Remove Looking Glass hardware", self._remove_looking_glass)

    def _add_smooth_console_menu(self, menu: QMenu) -> None:
        smooth = QMenu("Smooth Console", menu)
        menu.addMenu(smooth)
        configured = self._relay_config
        if configured is not None:
            status = smooth.addAction(
                f"Enabled · {configured.size // (1024 * 1024)} MiB"
            )
            status.setEnabled(False)
            smooth.addSeparator()

        stopped = self._snap is not None and self._snap.state == "shutoff"
        local = not is_remote_uri(current_uri())
        sizes = smooth.addMenu("Enable / resize")
        for size, label in (
            (64, "64 MiB · up to 1440p"),
            (128, "128 MiB · up to 4K (recommended)"),
            (256, "256 MiB · future / multi-head"),
        ):
            action = sizes.addAction(label)
            action.setCheckable(True)
            action.setChecked(
                configured is not None
                and configured.size == size * 1024 * 1024
            )
            action.setEnabled(stopped and local)
            action.triggered.connect(
                lambda _checked=False, amount=size: self._set_smooth_console(
                    True, amount
                )
            )
        remove = smooth.addAction("Remove from this machine")
        remove.setEnabled(stopped and local and configured is not None)
        remove.triggered.connect(
            lambda: self._set_smooth_console(False, 128)
        )
        if not local:
            note = smooth.addAction("local libvirt connection required")
            note.setEnabled(False)
        elif not stopped:
            note = smooth.addAction("shut the machine down to change hardware")
            note.setEnabled(False)
        guest = smooth.addAction(
            "Windows guest package is also required"
        )
        guest.setEnabled(False)

    def _set_smooth_console(self, enabled: bool, size_mb: int) -> None:
        if not self.uuid:
            return
        uuid = self.uuid
        self.console_hint.setText("updating Smooth Console hardware…")

        def work():
            message = svc_set_display_relay(uuid, enabled, size_mb)
            return message, svc_display_relay_config(uuid)

        def done(result) -> None:
            if self.uuid != uuid:
                return
            message, self._relay_config = result
            self.console_hint.setText(message)

        run_task(
            work,
            done=done,
            failed=lambda m: ErrorDialog(
                self, "Smooth Console setup failed", m
            ).exec(),
        )

    def _load_smooth_console_config(self) -> None:
        if not self.uuid:
            self._relay_config = None
            return
        uuid = self.uuid

        def done(config) -> None:
            if self.uuid == uuid:
                self._relay_config = config

        run_task(lambda: svc_display_relay_config(uuid), done=done)

    def _show_looking_glass_setup(self) -> None:
        if not self.uuid:
            return
        uuid = self.uuid
        self.console_hint.setText("checking Looking Glass readiness…")

        def work():
            info = svc_looking_glass_info(uuid)
            guest = svc_looking_glass_guest_info(uuid) if info.running else None
            return info, guest

        def show(result) -> None:
            if self.uuid != uuid:
                return
            self._looking_glass_info, self._looking_glass_guest = result
            info, guest = result
            dialog = LookingGlassSetupDialog(
                self,
                self._snap.name if self._snap else "machine",
                info,
                guest,
                find_looking_glass_client(),
                looking_glass_path_writable(info),
                bool(self._snap and self._snap.state == "shutoff"),
                not is_remote_uri(current_uri()),
                self.screen().refreshRate() if self.screen() is not None else 0.0,
            )
            self._looking_glass_dialog = dialog
            dialog.hardware_requested.connect(
                lambda amount: self._configure_looking_glass(amount, dialog)
            )
            dialog.client_requested.connect(
                lambda: self._choose_looking_glass_client(dialog)
            )
            dialog.guest_requested.connect(
                lambda: self._install_looking_glass_guest(dialog)
            )
            dialog.access_requested.connect(self._fix_looking_glass_access)
            dialog.primary_requested.connect(
                lambda primary: self._set_looking_glass_primary(primary, dialog)
            )
            dialog.refresh_rate_requested.connect(
                lambda rate: self._set_looking_glass_refresh(rate, dialog)
            )
            dialog.refresh_requested.connect(
                lambda: (dialog.accept(), self._show_looking_glass_setup())
            )
            dialog.finished.connect(
                lambda _code: setattr(self, "_looking_glass_dialog", None)
            )
            dialog.open()
            self._set_hint("Looking Glass readiness checked")

        run_task(
            work,
            done=show,
            failed=lambda m: ErrorDialog(
                self, "Looking Glass check failed", m
            ).exec(),
        )

    def _configure_looking_glass(self, size_mb: int, dialog=None) -> None:
        if not self.uuid:
            return
        uuid = self.uuid
        if dialog is not None:
            dialog.setEnabled(False)
        self.console_hint.setText("configuring Looking Glass hardware…")

        def done(message: str) -> None:
            if dialog is not None:
                dialog.accept()
            if self.uuid != uuid:
                return
            self.console_hint.setText(message)
            run_task(
                lambda: svc_looking_glass_info(uuid),
                done=lambda info: setattr(self, "_looking_glass_info", info),
            )

        run_task(
            lambda: svc_set_looking_glass(uuid, True, size_mb, ensure_spice=True),
            done=done,
            failed=lambda m: (
                dialog.setEnabled(True) if dialog is not None else None,
                ErrorDialog(self, "Looking Glass setup failed", m).exec(),
            ),
        )

    def _remove_looking_glass(self) -> None:
        info = self._looking_glass_info
        if not self.uuid or info is None:
            return
        if ConfirmDialog(
            self,
            "Remove Looking Glass hardware",
            "This removes only this machine's Looking Glass shared-memory "
            "device. Its normal VNC/SPICE display and the Windows installation "
            "are kept.",
            "Remove",
        ).exec() != QDialog.DialogCode.Accepted:
            return
        uuid = self.uuid

        def work() -> str:
            message = svc_set_looking_glass(uuid, False, 128)
            # A permission helper pre-creates this exact mmap at boot. Remove
            # it with the hardware so a disabled VM cannot leave a stale file.
            try:
                svc_remove_looking_glass_access(uuid, info.name)
            except RuntimeError as exc:
                return f"{message}; access-rule cleanup needs attention: {exc}"
            return message

        run_task(
            work,
            done=lambda message: (
                setattr(self, "_looking_glass_info", None),
                self.console_hint.setText(message),
            ),
            failed=lambda m: ErrorDialog(self, "Could not remove it", m).exec(),
        )

    def _choose_looking_glass_client(self, dialog=None) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Choose looking-glass-client",
            find_looking_glass_client() or str(Path.home() / ".local/bin"),
        )
        if not path:
            return
        import os

        if not os.path.isfile(path) or not os.access(path, os.X_OK):
            ErrorDialog(
                self, "Not executable", "Choose the looking-glass-client binary."
            ).exec()
            return
        save_looking_glass_client_path(path)
        self.console_hint.setText(f"Looking Glass client: {path}")
        if dialog is not None:
            dialog.accept()
            self._show_looking_glass_setup()

    def _install_looking_glass_guest(self, dialog=None) -> None:
        if not self.uuid:
            return
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Official Looking Glass IDD installer",
            str(Path.home() / "Downloads"),
            "Windows installer (*.exe)",
        )
        if not path:
            return
        uuid = self.uuid
        if dialog is not None:
            dialog.setEnabled(False)
        self.console_hint.setText("uploading and installing Looking Glass IDD…")

        def done(message: str) -> None:
            if dialog is not None:
                dialog.accept()
            self.console_hint.setText(message)

        run_task(
            lambda: svc_install_looking_glass_idd(uuid, path, True),
            done=done,
            failed=lambda m: (
                dialog.setEnabled(True) if dialog is not None else None,
                ErrorDialog(self, "IDD installation failed", m).exec(),
            ),
        )

    def _fix_looking_glass_access(self) -> None:
        if not self.uuid:
            return
        uuid = self.uuid
        self.console_hint.setText("requesting access to Looking Glass memory…")
        run_task(
            lambda: svc_fix_looking_glass_access(uuid),
            done=lambda message: (
                self.console_hint.setText(message),
                self._show_looking_glass_setup()
                if self._looking_glass_dialog is not None else None,
            ),
            failed=lambda m: ErrorDialog(self, "Access change failed", m).exec(),
        )

    def _set_looking_glass_primary(self, primary: bool, dialog=None) -> None:
        if not self.uuid:
            return
        if primary and ConfirmDialog(
            self,
            "Use the Looking Glass display only",
            "Windows will disable its normal VirtIO display and make the "
            "Looking Glass IDD desktop primary. Use Restore normal VM display "
            "here if the IDD ever needs recovery.",
            "Switch display",
        ).exec() != QDialog.DialogCode.Accepted:
            return
        uuid = self.uuid
        if dialog is not None:
            dialog.setEnabled(False)
        self.console_hint.setText("switching the Windows console display…")

        def done(message: str) -> None:
            if dialog is not None:
                dialog.setEnabled(True)
            self.console_hint.setText(message)

        run_task(
            lambda: svc_set_looking_glass_primary(uuid, primary),
            done=done,
            failed=lambda m: (
                dialog.setEnabled(True) if dialog is not None else None,
                ErrorDialog(self, "Display switch failed", m).exec(),
            ),
        )

    def _set_looking_glass_refresh(self, refresh_hz: float, dialog=None) -> None:
        if not self.uuid:
            return
        uuid = self.uuid
        if dialog is not None:
            dialog.setEnabled(False)
        self.console_hint.setText("matching the Looking Glass refresh rate…")

        def done(message: str) -> None:
            if dialog is not None:
                dialog.setEnabled(True)
            self.console_hint.setText(message)

        run_task(
            lambda: svc_set_looking_glass_refresh(uuid, refresh_hz),
            done=done,
            failed=lambda m: (
                dialog.setEnabled(True) if dialog is not None else None,
                ErrorDialog(self, "Refresh-rate change failed", m).exec(),
            ),
        )

    def _open_looking_glass(self) -> None:
        self._launch_looking_glass(popout=False)

    def _popout_looking_glass(self) -> None:
        self._launch_looking_glass(popout=True)

    def _launch_looking_glass(self, *, popout: bool) -> None:
        """Launch against the VM's current live SHM and SPICE endpoints."""

        if not self.uuid:
            return
        uuid = self.uuid
        self.console_hint.setText("checking the live Looking Glass endpoint…")

        def launch(info) -> None:
            if self.uuid != uuid:
                return
            self._looking_glass_info = info
            if (
                not info.running
                or not info.configured
                or not looking_glass_path_writable(info)
            ):
                self._show_looking_glass_setup()
                return
            self.looking_glass.configure(
                uuid,
                self._snap.name if self._snap else "machine",
                info,
            )
            # Looking Glass opens SPICE itself for input and clipboard. QEMU's
            # SPICE server on these guests accepts one active client, so an
            # in-app recovery connection left in the background repeatedly
            # kicks LG off (and LG kicks it back) in a reconnect loop.
            self.ivshmem.set_input_delegate(None)
            self.ivshmem.close_connection()
            self.vnc.close_connection()
            self.spice.close_connection()
            self.console_stack.setCurrentWidget(self.looking_glass)
            if popout:
                self.looking_glass.pop_out()
            else:
                self.looking_glass.open_embedded()

        run_task(
            lambda: svc_looking_glass_info(uuid),
            done=launch,
            failed=lambda message: self.console_hint.setText(
                f"Looking Glass unavailable: {message}"
            ),
        )

    def _use_looking_glass_recovery(self) -> None:
        """Show the emulated display that Windows secure desktops can use."""

        fallback = self._input_client()
        self.looking_glass.close_connection()
        if fallback is None and self._vnc_target is not None:
            fallback = self._open_display(self._vnc_target, show=True)
        if fallback is None:
            self.console_hint.setText("no recovery SPICE/VNC display is connected")
            return
        self._lg_waiting_for_login = False
        self._lg_session_timer.stop()
        self.console_stack.setCurrentWidget(fallback)
        fallback.setFocus()
        self.console_hint.setText(
            "recovery display · sign in or dismiss UAC, then open Looking Glass"
        )

    def _add_usb_menu(self, menu: QMenu) -> None:
        """Send a host USB device to the guest for as long as it is plugged in.

        Different from handing the device over as hardware: this goes over
        the SPICE connection, the host keeps ownership, and unplugging it
        gives it straight back. Needs a USB redirection channel on the
        machine, which is what the empty case points at.
        """
        client = self._active_client()
        if not isinstance(client, SpiceClient) or not client.active:
            return
        devices = client.usb_devices()
        # Built with the parent menu as its owner rather than by
        # menu.addMenu("…"): that hands back a submenu nothing holds a
        # reference to, and it can be collected before the menu is shown.
        usb = QMenu("USB device", menu)
        menu.addMenu(usb)
        if not devices:
            nothing = usb.addAction("No USB devices to redirect")
            nothing.setEnabled(False)
            return
        for device, label, connected in devices:
            action = usb.addAction(
                f"{'✓ ' if connected else ''}{label}",
                lambda _=False, d=device, c=connected: self._redirect_usb(d, not c),
            )
            action.setCheckable(True)
            action.setChecked(connected)

    def _redirect_usb(self, device, connect: bool) -> None:
        client = self._active_client()
        if not isinstance(client, SpiceClient):
            return
        self.console_hint.setText(
            "sending the device to the guest…" if connect
            else "taking the device back…"
        )
        client.redirect_usb(device, connect)

    def _on_usb_changed(self, error: str) -> None:
        if error:
            self._set_hint(f"USB redirection failed: {error}")
            return
        self._set_hint(self._connected_hint())

    def _active_client(self):
        current = self.console_stack.currentWidget()
        if current is self.looking_glass:
            # The native client owns input itself; VMManager must not try to
            # send duplicate keys through its SPICE fallback.
            return None
        if current is not None and getattr(current, "active", False):
            return current
        if self.ivshmem.active:
            return self.ivshmem
        return self._input_client()

    def _input_client(self):
        if self.spice.active:
            return self.spice
        if self.vnc.active:
            return self.vnc
        return None

    def _detach_console(self) -> None:
        if getattr(self, "_detached", None) is not None:
            self._detached.showNormal()  # in case it was minimised
            self._detached.raise_()
            self._detached.activateWindow()
            return
        client = self.console_stack.currentWidget()
        name = self._snap.name if self._snap else "console"
        window = DetachedConsoleWindow(client, name)
        self._detached = window
        self._detached_client = client

        def reattach() -> None:
            # No show() needed on the way back, checked rather than assumed:
            # setCurrentWidget shows it while the stack is on screen, and
            # switching to the tab shows it when the stack is not.
            self.console_stack.addWidget(client)
            self.console_stack.setCurrentWidget(client)
            self._detached = None
            self._detached_client = None

        window.closed.connect(reattach)
        window.show()
        # Without these the window can open behind the one it was launched
        # from - the console is detached, and nothing appears to have
        # happened. Compositors that prevent focus stealing do exactly that.
        window.raise_()
        window.activateWindow()
        client.setFocus()

    def _close_console(self) -> None:
        self._lg_waiting_for_login = False
        self._lg_session_probe_pending = False
        self._lg_session_timer.stop()
        self.looking_glass.close_connection()
        self.ivshmem.set_input_delegate(None)
        self.ivshmem.close_connection()
        self.vnc.close_connection()
        self.spice.close_connection()
        if self._tunnel is not None:
            self._tunnel.stop()
            self._tunnel.deleteLater()
            self._tunnel = None

    def _monitors_changed(self, monitors: list) -> None:
        """Offer a chooser once the guest has more than one head."""
        self.monitor_combo.blockSignals(True)
        self.monitor_combo.clear()
        for monitor in monitors:
            self.monitor_combo.addItem(f"monitor {monitor + 1}", monitor)
        current = self.spice.current_monitor()
        index = self.monitor_combo.findData(current)
        self.monitor_combo.setCurrentIndex(max(index, 0))
        self.monitor_combo.blockSignals(False)
        self.monitor_combo.setVisible(len(monitors) > 1)

    def _monitor_chosen(self, index: int) -> None:
        if index < 0:
            return
        monitor = self.monitor_combo.itemData(index)
        if monitor is not None:
            self.spice.show_monitor(int(monitor))

    def _keys_menu(self, anchor: QPushButton) -> None:
        if not self.uuid:
            return
        menu = QMenu(self)
        for combo in KEY_COMBOS:
            menu.addAction(combo, lambda c=combo: self._send_combo(c))
        menu.exec(anchor.mapToGlobal(anchor.rect().bottomLeft()))

    def _paste_menu(self, anchor: QPushButton) -> None:
        client = self._active_client()
        text = QApplication.clipboard().text()
        menu = QMenu(self)
        clip = menu.addAction(
            "Into guest clipboard (needs guest agent)",
            lambda: client and client.send_clipboard(text),
        )
        keys = menu.addAction(
            "As keystrokes",
            lambda: isinstance(client, VncClient) and client.type_text(text),
        )
        clip.setEnabled(bool(text) and client is not None)
        keys.setEnabled(bool(text) and isinstance(client, VncClient))
        menu.exec(anchor.mapToGlobal(anchor.rect().bottomLeft()))

    def _send_combo(self, combo: str) -> None:
        if self.ivshmem.active and combo in _COMBO_SCANCODES:
            self.ivshmem.send_scancodes(_COMBO_SCANCODES[combo])
            return
        if self.vnc.active and combo in _COMBO_KEYSYMS:
            self.vnc.send_combo(_COMBO_KEYSYMS[combo])
            return
        if self.spice.active and combo in _COMBO_SCANCODES:
            self.spice.send_scancodes(_COMBO_SCANCODES[combo])
            return
        uuid = self.uuid
        run_task(
            lambda: svc_send_keys(uuid, KEY_COMBOS[combo]),
            failed=lambda m: ErrorDialog(self, "Send keys failed", m).exec(),
        )

    def _connect_console(self, forced: bool = False) -> None:
        """`forced` comes from the Reconnect action, which ignores the
        autoconnect preference."""
        from ...pages.settings import console_autoconnect

        self._close_console()
        if not forced and not console_autoconnect():
            self.console_hint.setText(
                "autoconnect is off, use Reconnect in the ⋯ menu"
            )
            return
        self.console_fix.hide()
        if not self.uuid or not self._snap or self._snap.state != "running":
            # The best time to change a display device, in fact: it only takes
            # effect on the next start anyway.
            self._display_health = None
            self._set_hint("machine is not running")
            self.looking_glass_popout.hide()
            if self.uuid:
                run_task(
                    lambda: svc_looking_glass_info(self.uuid),
                    done=lambda info: setattr(self, "_looking_glass_info", info),
                )
            self._load_smooth_console_config()
            self._check_display_health()
            return
        uuid = self.uuid

        def apply(endpoints) -> None:
            if self.uuid != uuid or self.tabs.currentIndex() != self.TAB_CONSOLE:
                return
            relay, graphics, self._relay_config, lg_info, guest_session = endpoints
            self._looking_glass_info = lg_info
            self.looking_glass_popout.setVisible(
                lg_info.running and lg_info.configured
            )
            if is_remote_uri(current_uri()):
                relay = None  # the mmap lives on the remote QEMU host
            display = pick_display(graphics, SPICE_AVAILABLE)
            local = not is_remote_uri(current_uri())
            lg_transport_ready = bool(
                local
                and lg_info.running
                and lg_info.configured
                and looking_glass_path_writable(lg_info)
                and find_looking_glass_client()
            )
            # The IDD can stream only a black frame on Windows' secure
            # pre-login desktop.  Keep the emulated display visible until a
            # user signs in, then move to LG automatically.
            recovery_login = bool(
                lg_transport_ready and guest_session is False and display is not None
            )
            lg_ready = lg_transport_ready and not recovery_login
            self._lg_waiting_for_login = recovery_login
            if recovery_login:
                self._lg_session_timer.start()
            else:
                self._lg_session_timer.stop()
            if display is None and relay is None and not lg_ready:
                types = ", ".join(g.type for g in graphics) or "none"
                self.console_hint.setText(
                    f"no connectable display on this machine (has: {types})"
                )
                self._offer_fix("add-vnc", "Add VNC display")
                return
            self._vnc_target = display
            if display is not None and display.type == "vnc" and (
                display.has_password and not self._vnc_password
            ):
                self._vnc_ask_password()
                return
            input_client = None
            if display is not None and (not lg_ready or relay is not None):
                input_client = self._open_display(
                    display, show=not lg_ready and relay is None
                )
            if lg_ready:
                self.looking_glass.configure(
                    uuid,
                    self._snap.name if self._snap else "machine",
                    lg_info,
                )
                self.console_stack.setCurrentWidget(self.looking_glass)
                self.looking_glass.open_embedded()
            elif relay is not None:
                self.ivshmem.set_input_delegate(input_client)
                self.console_stack.setCurrentWidget(self.ivshmem)
                self.ivshmem.open_path(relay.path)
                self.ivshmem.set_control_endpoint(
                    relay.control_path, uuid, relay.control_name
                )

        def endpoints():
            lg_info = svc_looking_glass_info(uuid)
            guest_session = (
                svc_guest_has_active_session(uuid)
                if lg_info.running and lg_info.configured
                else None
            )
            return (
                svc_display_relay_info(uuid),
                svc_graphics_info(uuid),
                svc_display_relay_config(uuid),
                lg_info,
                guest_session,
            )

        run_task(
            endpoints,
            done=apply,
            failed=lambda m: self.console_hint.setText(f"console unavailable: {m}"),
        )

    def _retry_looking_glass_login(self) -> None:
        """Move off the sign-in display as soon as the Windows user arrives."""

        if (
            not self._lg_waiting_for_login
            or self._lg_session_probe_pending
            or not self.uuid
            or not self._snap
            or self._snap.state != "running"
        ):
            return
        uuid = self.uuid
        self._lg_session_probe_pending = True

        def checked(active: bool | None) -> None:
            self._lg_session_probe_pending = False
            if self.uuid != uuid or not self._lg_waiting_for_login:
                return
            if active:
                self._lg_waiting_for_login = False
                self._lg_session_timer.stop()
                self._connect_console(forced=True)

        run_task(
            lambda: svc_guest_has_active_session(uuid),
            done=checked,
            failed=lambda _message: setattr(
                self, "_lg_session_probe_pending", False
            ),
        )

    def _open_display(self, display: GraphicsInfo, show: bool = True):
        client = self.spice if display.type == "spice" else self.vnc
        if show:
            self.console_stack.setCurrentWidget(client)
        if display.type == "vnc" and display.socket:
            self.vnc.open_unix(display.socket, self._vnc_password)
            return client
        ssh = ssh_target_of(current_uri())
        if ssh is None:
            from ..settings import console_tls

            tls_port = -1
            if display.type == "spice" and display.tls_port > 0 and (
                console_tls() or display.port <= 0  # TLS-only server
            ):
                tls_port = display.tls_port
            self._open_client(client, display.host, display.port, tls_port)
            return client
        # remote host: the display listens on its loopback - tunnel to it.
        # The tunnel itself is the encryption, so the plain port is used
        # when there is one; a TLS-only display tunnels its TLS port.
        target, keyfile = ssh
        remote_port = display.port if display.port > 0 else display.tls_port
        tls_only = display.port <= 0
        self.console_hint.setText(f"opening ssh tunnel to {target}…")
        tunnel = SSHTunnel(target, display.host, remote_port, keyfile, parent=self)
        self._tunnel = tunnel
        tunnel.ready.connect(
            lambda port: self._open_client(
                client, "127.0.0.1",
                -1 if tls_only else port,
                port if tls_only else -1,
            )
        )
        tunnel.failed.connect(
            lambda m: self.console_hint.setText(f"tunnel failed: {m}")
        )
        tunnel.start()
        return client

    def _open_client(self, client, host: str, port: int,
                     tls_port: int = -1) -> None:
        if client is self.spice:
            client.open_tcp(host, port, tls_port=tls_port)
        else:
            client.open_tcp(host, port, self._vnc_password)

    def _set_hint(self, text: str) -> None:
        """The resting hint, with whatever the display check found appended.

        The note is composed on every set rather than appended to what is there,
        because the resting text is put back each time a grab or a capture ends
        - appending would stack up a copy of the note every time.
        """
        self._hint_base = text
        problems = self._display_health.problems() if self._display_health else []
        note = f" · {problems[0][1].lower()}" if problems else ""
        self.console_hint.setText(text + note)

    def _connected_hint(self) -> str:
        """The line under an idle, connected console."""
        from ...console.grab import grab_on_click, release_combo_name

        if self._lg_waiting_for_login:
            return (
                "Windows sign-in recovery · Looking Glass resumes "
                "automatically after login"
            )

        active = self._active_client()
        if active is self.ivshmem:
            rate = self.ivshmem.header.refresh_rate if self.ivshmem.header else 0
            via = self._input_client()
            recovery = (
                "spice" if via is self.spice
                else "vnc" if via is self.vnc
                else "none"
            )
            control = (
                "virtio-serial" if self.ivshmem.input_connected
                else "connecting"
            )
            proto = (
                f"shared memory {rate:g} Hz · input {control}"
                f" · {recovery} recovery"
            )
        else:
            proto = "spice" if active is self.spice else "vnc"
        tunneled = " · ssh tunnel" if self._tunnel is not None else ""
        how = (
            f"click the display to send every key to the guest, "
            f"{release_combo_name()} to release"
            if grab_on_click()
            else "click to type, Tab and arrows go to the guest"
        )
        return f"interactive {proto}{tunneled} · {how}"

    def _relay_metrics_changed(self, metrics) -> None:
        if self.console_stack.currentWidget() is not self.ivshmem:
            return
        control = "VHF/serial" if self.ivshmem.input_connected else "connecting"
        stale = f" · stale {metrics.stale_ms} ms" if metrics.stale_ms >= 250 else ""
        self._set_hint(
            f"Smooth Console · target {metrics.target_fps:g} Hz"
            f" · acquired {metrics.acquired_fps:.0f} fps"
            f" · shown {metrics.displayed_fps:.0f} fps"
            f" · skipped {metrics.host_skipped}"
            f" · guest drops {metrics.guest_dropped}"
            f" · input {control}{stale}"
        )

    def _console_state_changed(self, state: str) -> None:
        source = self.sender()
        if source is self.looking_glass:
            self.console_hint.setText(state)
            if state in (
                "looking-glass: starting",
                "looking-glass: resuming",
            ) or state.startswith("Looking Glass connected"):
                self.console_stack.setCurrentWidget(self.looking_glass)
            if state == "closed" or state.startswith("error:") or (
                state.endswith("pop-out required on Wayland")
            ):
                fallback = self._input_client()
                if fallback is not None:
                    self.console_stack.setCurrentWidget(fallback)
            return
        if source is not self.ivshmem and self.ivshmem.active:
            return  # background VNC/SPICE is relay clipboard/recovery
        if source is self.ivshmem and state.startswith("display relay"):
            fallback = self._input_client()
            if fallback is not None:
                self.console_stack.setCurrentWidget(fallback)
                self.console_hint.setText(f"{state} · using normal console")
                return
        client = self._active_client()
        if state == "connected":
            if source is self.ivshmem:
                self.console_stack.setCurrentWidget(self.ivshmem)
                client = self.ivshmem
            self._display_health = None  # re-read for whatever we just opened
            self._set_hint(self._connected_hint())
            if client is not None:
                client.setFocus()
            self._check_display_health()
        elif state == "connecting":
            self.console_hint.setText("connecting…")
        elif state == "closed":
            self.console_hint.setText("display closed")
        else:
            self.console_hint.setText(state)

    def _spice_mouse_hint(self, mode: int) -> None:
        from ...console.grab import release_combo_name

        if not self.spice.active:
            return
        if mode == SpiceClient.MOUSE_SERVER:
            self.console_hint.setText(
                "relative mouse, click the display to capture the pointer, "
                f"{release_combo_name()} to release"
            )
        else:
            self._set_hint(self._connected_hint())

    def _spice_capture_changed(self, captured: bool) -> None:
        from ...console.grab import release_combo_name

        if captured:
            self.console_hint.setText(
                "pointer captured: the guest owns your mouse · "
                f"{release_combo_name()} to release"
            )
        elif self.spice.active:
            self._set_hint(self._connected_hint())


    def _grab_changed(self, held: bool) -> None:
        client = self._active_client()
        if client is None:
            return
        if held:
            self.console_hint.setText(client.grab.hint())
        else:
            self._set_hint(self._connected_hint())

    # -- what the machine's own definition does to the console

    def _check_display_health(self) -> None:
        """After connecting, say whether the machine can do better than this.

        Installing drivers in the guest cannot help a device that has no
        accelerated driver to install, and this is where that gets said - next
        to the console someone is looking at while wondering why.
        """
        uuid = self.uuid

        def apply(health) -> None:
            if self.uuid != uuid:
                return
            self._display_health = health
            problems = health.problems()
            if not problems:
                return
            self._offer_fix("display", "Improve display…")
            self._set_hint(self._hint_base)

        run_task(
            lambda: svc_display_health(uuid), done=apply, failed=lambda _m: None
        )

    def _offer_fix(self, job: str, label: str) -> None:
        self._console_fix_job = job
        self.console_fix.setText(label)
        self.console_fix.show()

    def _console_fix_clicked(self) -> None:
        if self._console_fix_job == "add-vnc":
            self._add_vnc_display()
        else:
            self._display_setup()

    def _display_setup(self) -> None:
        uuid = self.uuid
        if not uuid:
            return
        name = self._snap.name if self._snap else "this machine"

        def show(health) -> None:
            if self.uuid != uuid:
                return
            self._display_health = health
            dialog = DisplayFixDialog(self, name, health)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            from ...pages.settings import save_console_resize_guest

            save_console_resize_guest(dialog.resize_guest.isChecked())
            if dialog.actions:
                self._apply_display_fixes(uuid, health, dialog.actions)

        run_task(
            lambda: svc_display_health(uuid),
            done=show,
            failed=lambda m: ErrorDialog(self, "Couldn't read the display", m).exec(),
        )

    def _apply_display_fixes(self, uuid: str, health, keys: list[str]) -> None:
        """Each fix is one definition edit; they are applied in one go."""
        work = {
            "video": lambda: svc_set_video(uuid, health.best_video),
            "agent": lambda: svc_add_spice_agent_channel(uuid),
            "spice": lambda: (
                svc_add_display(uuid, "spice"),
                svc_add_spice_agent_channel(uuid),
                "SPICE display and agent channel added",
            )[-1],
            "tablet": lambda: svc_attach_input(uuid, "tablet", "usb"),
        }

        def apply_all() -> str:
            done = [work[k]() for k in keys if k in work]
            return " · ".join(str(d) for d in done)

        def finished(message: str) -> None:
            if self.uuid != uuid:
                return
            self.console_fix.hide()
            tail = (" Start it again to pick up the new display device."
                    if health.running else "")
            self.console_hint.setText(f"display updated - {message}{tail}")

        run_task(
            apply_all,
            done=finished,
            failed=lambda m: ErrorDialog(self, "Display change failed", m).exec(),
        )

    def _vnc_ask_password(self) -> None:
        dialog = VncPasswordDialog(self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            self.console_hint.setText("display needs a password")
            return
        self._vnc_password = dialog.password.text()
        self._connect_console()

    def _add_vnc_display(self) -> None:
        uuid = self.uuid

        def done(msg: str) -> None:
            self.console_hint.setText(f"VNC display added - {msg.lower()}")
            self.console_fix.hide()

        run_task(
            lambda: svc_add_vnc_display(uuid),
            done=done,
            failed=lambda m: ErrorDialog(self, "Couldn't add display", m).exec(),
        )

    def _save_screenshot(self) -> None:
        if not self.uuid or not self._snap:
            return
        uuid, name = self.uuid, self._snap.name
        path, _ = QFileDialog.getSaveFileName(
            self, "Save screenshot", f"{name}.png", "PNG image (*.png)"
        )
        if not path:
            return

        if self.ivshmem.active and self.ivshmem.current_image() is not None:
            if not self.ivshmem.current_image().copy().save(path, "PNG"):
                ErrorDialog(self, "Screenshot failed", "Could not write the PNG.").exec()
            return

        def save(data: bytes) -> None:
            image = QImage.fromData(data)
            if image.isNull():
                ErrorDialog(self, "Screenshot failed", "No display to capture.").exec()
                return
            image.save(path, "PNG")

        run_task(
            lambda: svc_screenshot(uuid),
            done=save,
            failed=lambda m: ErrorDialog(self, "Screenshot failed", m).exec(),
        )
