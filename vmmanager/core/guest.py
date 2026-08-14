"""Guest-agent operations: info, files, exec, filesystem health."""

from __future__ import annotations

import re

import libvirt

from .connection import _with_conn

def svc_screenshot(uuid: str) -> bytes:
    def go(conn):
        dom = conn.lookupByUUIDString(uuid)
        stream = conn.newStream()
        dom.screenshot(stream, 0)
        chunks: list[bytes] = []
        try:
            stream.recvAll(lambda s, data, opaque: chunks.append(data), None)
            stream.finish()
        except libvirt.libvirtError:
            # Left open otherwise, and with card thumbnails on this runs
            # every few seconds - a failing guest would leak one each time.
            stream.abort()
            raise
        return b"".join(chunks)

    return _with_conn(go)

def svc_guest_info(uuid: str) -> dict:
    def go(conn):
        dom = conn.lookupByUUIDString(uuid)
        out: dict[str, str] = {}
        try:
            info = dom.guestInfo(0, 0)
            if "os.pretty-name" in info:
                out["os"] = info["os.pretty-name"]
            if "hostname" in info:
                out["hostname"] = info["hostname"]
            if "os.kernel-release" in info:
                out["kernel"] = info["os.kernel-release"]
        except libvirt.libvirtError as e:
            out["agent"] = f"unavailable ({e.get_error_message()})"
            return out
        try:
            ifaces = dom.interfaceAddresses(
                libvirt.VIR_DOMAIN_INTERFACE_ADDRESSES_SRC_AGENT
            )
            ips = []
            for name, data in ifaces.items():
                if name == "lo":
                    continue
                for addr in data.get("addrs") or []:
                    ips.append(addr["addr"])
            if ips:
                out["ips"] = ", ".join(ips)
        except libvirt.libvirtError:
            pass
        return out

    return _with_conn(go)


def _active_session_from_users(reply: dict) -> bool | None:
    """Interpret guest-get-users without mistaking an agent error for logout."""

    users = reply.get("return")
    return bool(users) if isinstance(users, list) else None


def _active_session_from_query(text: str) -> bool | None:
    """Interpret ``query user`` output from an English Windows guest."""

    if not text or "USERNAME" not in text.upper():
        return None
    return any(re.search(r"\sActive(?:\s|$)", line, re.IGNORECASE) for line in text.splitlines()[1:])


def svc_guest_has_active_session(uuid: str) -> bool | None:
    """True when the guest agent reports a logged-in interactive user.

    Looking Glass cannot capture Windows' secure pre-login desktop.  Unknown
    is deliberately different from false so a missing/old agent does not
    disable an otherwise working Looking Glass console.
    """

    # QEMU GA's guest-get-users is empty on some current Windows builds even
    # while the console session is active.  Windows' own session query is the
    # authoritative answer there.  Its odd exit status is ignored because it
    # can return 1 alongside a perfectly valid active-session table.
    try:
        _rc, out, _err = svc_guest_exec_program(
            uuid, r"C:\Windows\System32\query.exe", ["user"], timeout=15
        )
        queried = _active_session_from_query(out)
        if queried is not None:
            return queried
    except Exception:
        pass

    def fallback(conn):
        dom = conn.lookupByUUIDString(uuid)
        try:
            return _active_session_from_users(_agent_cmd(dom, "guest-get-users"))
        except (libvirt.libvirtError, KeyError, TypeError, ValueError):
            return None

    return _with_conn(fallback)

def svc_send_file(uuid: str, local_path: str, guest_path: str) -> str:
    import base64
    import json

    import libvirt_qemu

    def cmd(dom, name: str, args: dict):
        payload = json.dumps({"execute": name, "arguments": args})
        return json.loads(libvirt_qemu.qemuAgentCommand(dom, payload, 30, 0))

    def go(conn):
        dom = conn.lookupByUUIDString(uuid)
        handle = cmd(dom, "guest-file-open", {"path": guest_path, "mode": "wb"})["return"]
        sent = 0
        try:
            with open(local_path, "rb") as f:
                while chunk := f.read(48 * 1024):
                    cmd(
                        dom, "guest-file-write",
                        {"handle": handle, "buf-b64": base64.b64encode(chunk).decode()},
                    )
                    sent += len(chunk)
        finally:
            cmd(dom, "guest-file-close", {"handle": handle})
        return f"Sent {sent / 1024:.0f} KB to {guest_path}"

    return _with_conn(go)

def _agent_cmd(dom, name: str, args: dict | None = None):
    import json

    import libvirt_qemu

    payload = {"execute": name}
    if args:
        payload["arguments"] = args
    return json.loads(libvirt_qemu.qemuAgentCommand(dom, json.dumps(payload), 30, 0))

def svc_fetch_file(uuid: str, guest_path: str, local_path: str) -> str:
    """Read a file out of the guest through the agent."""
    import base64

    def go(conn):
        dom = conn.lookupByUUIDString(uuid)
        handle = _agent_cmd(dom, "guest-file-open", {"path": guest_path, "mode": "rb"})["return"]
        got = 0
        try:
            with open(local_path, "wb") as f:
                while True:
                    r = _agent_cmd(
                        dom, "guest-file-read", {"handle": handle, "count": 48 * 1024}
                    )["return"]
                    if r.get("count", 0):
                        f.write(base64.b64decode(r["buf-b64"]))
                        got += r["count"]
                    if r.get("eof"):
                        break
        finally:
            _agent_cmd(dom, "guest-file-close", {"handle": handle})
        return f"Fetched {got / 1024:.0f} KB into {local_path}"

    return _with_conn(go)

def svc_guest_exec(uuid: str, cmdline: str, timeout: int = 60) -> tuple[int, str, str]:
    """Run a shell command in the guest; (exit code, stdout, stderr)."""
    import base64
    import time as _time

    def go(conn):
        dom = conn.lookupByUUIDString(uuid)
        pid = _agent_cmd(
            dom, "guest-exec",
            {"path": "/bin/sh", "arg": ["-c", cmdline], "capture-output": True},
        )["return"]["pid"]
        deadline = _time.monotonic() + timeout
        while True:
            status = _agent_cmd(dom, "guest-exec-status", {"pid": pid})["return"]
            if status.get("exited"):
                out = base64.b64decode(status.get("out-data", "")).decode("utf-8", "replace")
                err = base64.b64decode(status.get("err-data", "")).decode("utf-8", "replace")
                return status.get("exitcode", -1), out, err
            if _time.monotonic() > deadline:
                raise RuntimeError(f"command still running after {timeout}s")
            _time.sleep(0.3)

    return _with_conn(go)


def svc_guest_exec_program(
    uuid: str, path: str, args: list[str] | None = None, timeout: int = 60
) -> tuple[int, str, str]:
    """Run one executable through qemu-guest-agent without a guest shell."""

    import base64
    import time as _time

    if not path or "\x00" in path or any("\x00" in arg for arg in (args or [])):
        raise ValueError("guest program and arguments must be plain strings")

    def go(conn):
        dom = conn.lookupByUUIDString(uuid)
        pid = _agent_cmd(
            dom,
            "guest-exec",
            {
                "path": path,
                "arg": list(args or []),
                "capture-output": True,
            },
        )["return"]["pid"]
        deadline = _time.monotonic() + timeout
        while True:
            status = _agent_cmd(dom, "guest-exec-status", {"pid": pid})["return"]
            if status.get("exited"):
                out = base64.b64decode(status.get("out-data", "")).decode(
                    "utf-8", "replace"
                )
                err = base64.b64decode(status.get("err-data", "")).decode(
                    "utf-8", "replace"
                )
                return status.get("exitcode", -1), out, err
            if _time.monotonic() > deadline:
                raise RuntimeError(f"guest program still running after {timeout}s")
            _time.sleep(0.3)

    return _with_conn(go)


def svc_looking_glass_guest_info(uuid: str):
    """Probe the official IDD and direct-input devices in a Windows guest."""

    import re

    from .models import LookingGlassGuestInfo

    reg = r"C:\Windows\System32\reg.exe"
    pnputil = r"C:\Windows\System32\pnputil.exe"
    try:
        reg_rc, reg_out, reg_err = svc_guest_exec_program(
            uuid,
            reg,
            ["query", r"HKLM\SOFTWARE\LookingGlass\IDD"],
            timeout=20,
        )
        display_rc, display_out, _ = svc_guest_exec_program(
            uuid, pnputil, ["/enum-devices", "/class", "Display"], timeout=30
        )
        input_rc, input_out, _ = svc_guest_exec_program(
            uuid, pnputil, ["/enum-devices", "/class", "HIDClass"], timeout=30
        )
    except Exception as exc:  # agent missing, non-Windows guest, or old pnputil
        return LookingGlassGuestInfo(checked=False, detail=str(exc))

    display_ready = display_rc == 0 and "Looking Glass" in display_out
    input_ready = input_rc == 0 and "Looking Glass" in input_out
    installed = reg_rc == 0 or display_ready or input_ready
    detail = (reg_out or reg_err).strip()
    refresh_match = re.search(
        r"DefaultRefresh\s+REG_\w+\s+([0-9]+(?:\.[0-9]+)?)",
        reg_out,
        re.IGNORECASE,
    )
    return LookingGlassGuestInfo(
        checked=True,
        installed=installed,
        display_ready=display_ready,
        input_ready=input_ready,
        default_refresh=float(refresh_match.group(1)) if refresh_match else 0.0,
        detail=detail,
    )


def svc_install_looking_glass_idd(
    uuid: str, installer_path: str, install_ivshmem: bool = True
) -> str:
    """Upload and silently run an official matching IDD installer."""

    from pathlib import Path

    source = Path(installer_path)
    if not source.is_file() or source.suffix.lower() != ".exe":
        raise ValueError("Choose the official looking-glass-idd-setup.exe installer")
    guest_path = r"C:\Windows\Temp\vmmanager-looking-glass-idd-setup.exe"
    svc_send_file(uuid, str(source), guest_path)
    args = ["/S"]
    if install_ivshmem:
        args.append("/ivshmem")
    rc, out, err = svc_guest_exec_program(uuid, guest_path, args, timeout=300)
    if rc not in (0, 3010):
        raise RuntimeError(
            (err or out).strip() or f"Looking Glass IDD installer exited with {rc}"
        )
    suffix = " Restart Windows to finish." if rc == 3010 else ""
    return "Looking Glass IDD installation completed." + suffix


def svc_set_looking_glass_primary(uuid: str, primary: bool = True) -> str:
    """Switch the logged-in Windows console to the IDD or recovery display."""

    import re
    import time as _time

    powershell = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    rc, out, err = svc_guest_exec_program(
        uuid,
        powershell,
        [
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "$p=Get-CimInstance Win32_Process -Filter \"Name='explorer.exe'\" "
            "| Select-Object -First 1; if($p){$o=Invoke-CimMethod "
            "-InputObject $p -MethodName GetOwner; "
            "Write-Output ($o.Domain+'\\'+$o.User)}",
        ],
        timeout=20,
    )
    user = out.strip()
    if rc or not re.fullmatch(r"[A-Za-z0-9_. -]+\\[A-Za-z0-9_. -]+", user):
        raise RuntimeError(
            (err or out).strip()
            or "Windows has no interactive console user to switch displays for"
        )

    schtasks = r"C:\Windows\System32\schtasks.exe"
    display_switch = r"C:\Windows\System32\DisplaySwitch.exe"
    task = "VMManagerLookingGlassDisplay"
    # Looking Glass IDD is Windows' internal/primary target in this topology;
    # QXL is the external recovery target.  Selecting ``/external`` here leaves
    # the host connected but stops the IDD from publishing frames.
    mode = "/internal" if primary else "/external"
    create = [
        "/Create",
        "/TN",
        task,
        "/TR",
        f'"{display_switch}" {mode}',
        "/SC",
        "ONCE",
        "/ST",
        "23:59",
        "/RU",
        user,
        "/IT",
        "/RL",
        "HIGHEST",
        "/F",
    ]
    rc, out, err = svc_guest_exec_program(uuid, schtasks, create, timeout=30)
    if rc:
        raise RuntimeError((err or out).strip() or "could not create display task")
    try:
        rc, out, err = svc_guest_exec_program(
            uuid, schtasks, ["/Run", "/TN", task], timeout=30
        )
        if rc:
            raise RuntimeError((err or out).strip() or "could not switch display")
        _time.sleep(1.5)
    finally:
        try:
            svc_guest_exec_program(
                uuid, schtasks, ["/Delete", "/TN", task, "/F"], timeout=30
            )
        except Exception:
            pass
    return (
        "Looking Glass is now the only active Windows display"
        if primary
        else "Windows switched back to its normal VM display"
    )


def svc_set_looking_glass_refresh(uuid: str, refresh_hz: float) -> str:
    """Set the official IDD's default rate to the host monitor's rate."""

    import math

    if not math.isfinite(refresh_hz) or not 30.0 <= refresh_hz <= 500.0:
        raise ValueError("the host refresh rate must be between 30 and 500 Hz")
    value = f"{refresh_hz:.3f}".rstrip("0").rstrip(".")
    reg = r"C:\Windows\System32\reg.exe"
    rc, out, err = svc_guest_exec_program(
        uuid,
        reg,
        [
            "add",
            r"HKLM\SOFTWARE\LookingGlass\IDD",
            "/v",
            "DefaultRefresh",
            "/t",
            "REG_SZ",
            "/d",
            value,
            "/f",
        ],
        timeout=30,
    )
    if rc:
        raise RuntimeError(
            (err or out).strip() or "could not update the IDD refresh rate"
        )
    return (
        f"Looking Glass IDD set to {value} Hz; restart Windows to apply it"
    )

_OPTICAL_FILESYSTEMS = frozenset({"iso9660", "udf", "cdfs", "cd9660"})


def _is_optical_guest_fs(fs: dict) -> bool:
    """Whether a guest-get-fsinfo entry is read-only optical media.

    QEMU's guest agent reports mounted CDs/DVDs alongside writable disks.  A
    full ISO is healthy by definition, so counting its zero free bytes as a
    storage problem leaves every installer VM permanently warning.  The type
    is normally enough; device names cover older agents that omit or
    generalise it.
    """

    if str(fs.get("type", "")).strip().lower() in _OPTICAL_FILESYSTEMS:
        return True
    devices = [fs.get("name", "")]
    devices.extend(
        disk.get("dev", "")
        for disk in (fs.get("disk") or [])
        if isinstance(disk, dict)
    )
    for device in devices:
        name = str(device).strip().lower().replace("\\", "/")
        if "cdrom" in name:
            return True
        if re.search(r"/(?:sr|scd)\d+$", name):
            return True
        if name.endswith(("/cdrom", "/dvd")):
            return True
    return False


def _fs_health_from_guest_info(info: list[dict]) -> list[tuple[str, float]]:
    """Turn guest-get-fsinfo output into writable-volume usage readings."""

    out = []
    for fs in info:
        total = fs.get("total-bytes", 0)
        if not total or _is_optical_guest_fs(fs):
            continue
        pct = fs.get("used-bytes", 0) * 100.0 / total
        out.append((fs.get("mountpoint", "?"), pct))
    out.sort(key=lambda item: -item[1])
    return out


def svc_guest_fs_health(uuid: str) -> list[tuple[str, float]]:
    """(mountpoint, used %) for writable filesystems, worst first."""

    def go(conn):
        dom = conn.lookupByUUIDString(uuid)
        info = _agent_cmd(dom, "guest-get-fsinfo")["return"]
        return _fs_health_from_guest_info(info)

    return _with_conn(go)

def svc_agent_action(uuid: str, op: str) -> str:
    def go(conn):
        dom = conn.lookupByUUIDString(uuid)
        if op == "ping":
            import libvirt_qemu

            libvirt_qemu.qemuAgentCommand(
                dom, '{"execute":"guest-ping"}', 5, 0
            )
            return "Agent responded."
        if op == "freeze":
            n = dom.fsFreeze(None, 0)
            return f"Froze {n} filesystem(s). Thaw before writing to disk!"
        if op == "thaw":
            n = dom.fsThaw(None, 0)
            return f"Thawed {n} filesystem(s)."
        if op == "sync-time":
            dom.setTime(flags=libvirt.VIR_DOMAIN_TIME_SYNC)
            return "Guest clock synced to the host."
        if op == "shutdown":
            dom.shutdownFlags(libvirt.VIR_DOMAIN_SHUTDOWN_GUEST_AGENT)
            return "Shutdown requested through the agent."
        if op == "reboot":
            dom.reboot(libvirt.VIR_DOMAIN_REBOOT_GUEST_AGENT)
            return "Reboot requested through the agent."
        raise RuntimeError(f"unknown agent op {op}")

    return _with_conn(go)
