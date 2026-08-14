"""Official Looking Glass hardware, profiles, readiness and viewer hand-off."""

from __future__ import annotations

import xml.etree.ElementTree as ET

import libvirt
import pytest


def test_legacy_and_per_vm_shared_memory_are_detected():
    from vmmanager.core.console import looking_glass_from_xml

    for name in ("looking-glass", "looking-glass-4b80a445790f4708"):
        info = looking_glass_from_xml(f"""
          <domain><devices>
            <shmem name='{name}'>
              <model type='ivshmem-plain'/><size unit='M'>128</size>
            </shmem>
            <graphics type='spice' port='5901' listen='127.0.0.1'/>
            <channel type='spicevmc'>
              <target type='virtio' name='com.redhat.spice.0'/>
            </channel>
          </devices></domain>
        """, running=True)
        assert info.configured
        assert info.name == name
        assert info.path == f"/dev/shm/{name}"
        assert info.size == 128 * 1024 * 1024
        assert info.input_ready


def test_smooth_console_is_not_mistaken_for_looking_glass():
    from vmmanager.core.console import looking_glass_from_xml

    info = looking_glass_from_xml("""
      <domain><devices>
        <shmem name='vmmanager-display-4b80a445790f4708'>
          <model type='ivshmem-plain'/><size unit='M'>128</size>
        </shmem>
      </devices></domain>
    """)
    assert not info.configured


def test_setup_adds_only_selected_domain_hardware(testconn, domain):
    from vmmanager.libvirt_service import svc_looking_glass_info, svc_set_looking_glass

    uuid = domain.UUIDString()
    domain.destroy()
    root = ET.fromstring(domain.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
    devices = root.find("devices")
    relay = ET.SubElement(devices, "shmem", {"name": "vmmanager-display-test"})
    ET.SubElement(relay, "model", {"type": "ivshmem-plain"})
    size = ET.SubElement(relay, "size", {"unit": "M"})
    size.text = "64"
    testconn.defineXML(ET.tostring(root, encoding="unicode"))

    svc_set_looking_glass(uuid, True, 128)
    info = svc_looking_glass_info(uuid)
    assert info.configured
    assert info.name.startswith("looking-glass-")
    assert info.size == 128 * 1024 * 1024
    assert info.spice_channel

    changed = ET.fromstring(domain.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
    assert changed.find("devices/shmem[@name='vmmanager-display-test']") is not None
    assert changed.find("devices/graphics[@type='spice']") is not None
    assert changed.find("devices/input[@type='tablet']") is not None

    svc_set_looking_glass(uuid, False, 128)
    assert not svc_looking_glass_info(uuid).configured
    changed = ET.fromstring(domain.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE))
    assert changed.find("devices/shmem[@name='vmmanager-display-test']") is not None
    assert changed.find("devices/graphics[@type='spice']") is not None


def test_setup_requires_shutdown(domain):
    from vmmanager.libvirt_service import svc_set_looking_glass

    with pytest.raises(RuntimeError, match="Shut the machine down"):
        svc_set_looking_glass(domain.UUIDString(), True, 128)


def test_profile_is_isolated_and_uses_live_spice_endpoint(tmp_path, monkeypatch):
    from vmmanager.console import looking_glass
    from vmmanager.core.models import LookingGlassInfo

    monkeypatch.setattr(looking_glass, "_config_root", lambda: tmp_path)
    info = LookingGlassInfo(
        configured=True,
        running=True,
        name="looking-glass-test",
        path="/dev/shm/looking-glass-test",
        size=128 * 1024 * 1024,
        spice_host="127.0.0.1",
        spice_port=5907,
        spice_channel=True,
    )
    path = looking_glass.write_profile("uuid-one", "Builder VM", info)
    text = path.read_text()
    assert "size=1920x1080" in text
    assert "setGuestRes=no" in text
    assert "shmDevice=/dev/shm/looking-glass-test" in text
    assert "port=5907" in text
    assert "input=yes" in text
    assert "ignoreWindowsKeys=no" in text
    assert "autoCapture=yes" in text
    assert "captureOnFocus=yes" in text
    assert "grabKeyboard=yes" in text
    assert path.stat().st_mode & 0o777 == 0o600


def test_explicit_client_wins(tmp_path, monkeypatch):
    from vmmanager.console import looking_glass

    client = tmp_path / "looking-glass-client"
    client.write_text("#!/bin/sh\n")
    client.chmod(0o755)
    monkeypatch.setattr(looking_glass, "saved_client_path", lambda: "")
    assert looking_glass.find_client(str(client)) == str(client.resolve())


def test_readiness_explains_missing_input():
    from vmmanager.core.models import LookingGlassInfo

    info = LookingGlassInfo(configured=True, running=True, name="looking-glass")
    assert any("SPICE" in problem for problem in info.problems())


def test_stopped_autoport_definition_is_input_ready():
    from vmmanager.core.console import looking_glass_from_xml

    info = looking_glass_from_xml("""
      <domain><devices>
        <shmem name='looking-glass'><model type='ivshmem-plain'/></shmem>
        <graphics type='spice' autoport='yes' port='-1'/>
        <channel type='spicevmc'>
          <target type='virtio' name='com.redhat.spice.0'/>
        </channel>
      </devices></domain>
    """, running=False)
    assert info.input_ready


def test_windows_display_switch_uses_an_interactive_one_shot_task(monkeypatch):
    import vmmanager.core.guest as guest

    calls = []

    def run(_uuid, path, args=None, timeout=60):
        calls.append((path, list(args or [])))
        if path.endswith("powershell.exe"):
            return 0, "DESKTOP-TEST\\admin\r\n", ""
        return 0, "SUCCESS", ""

    monkeypatch.setattr(guest, "svc_guest_exec_program", run)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    message = guest.svc_set_looking_glass_primary("uuid", True)
    assert "only active" in message
    create = next(args for path, args in calls if "/Create" in args)
    assert "/internal" in create[create.index("/TR") + 1]
    assert create[create.index("/RU") + 1] == "DESKTOP-TEST\\admin"
    assert any("/Run" in args for _path, args in calls)
    assert any("/Delete" in args for _path, args in calls)


def test_setup_dialog_exposes_all_setup_actions(qapp):
    from vmmanager.core.models import LookingGlassGuestInfo, LookingGlassInfo
    from vmmanager.dialogs import LookingGlassSetupDialog

    dialog = LookingGlassSetupDialog(
        None,
        "builder",
        LookingGlassInfo(configured=True, running=True, spice_channel=True),
        LookingGlassGuestInfo(checked=True, installed=True),
        "/usr/bin/looking-glass-client",
        False,
        False,
        True,
        165.0,
    )
    labels = [button.text() for button in dialog.findChildren(
        __import__("PySide6.QtWidgets", fromlist=["QPushButton"]).QPushButton
    )]
    assert "Configure VM hardware" in labels
    assert "Choose Linux client…" in labels
    assert "Install Windows IDD…" in labels
    assert "Fix memory access" in labels
    assert "Make LG the primary/only Windows display" in labels
    assert "Match this monitor · 165 Hz" in labels


def test_windows_refresh_rate_uses_the_official_idd_registry_value(monkeypatch):
    import vmmanager.core.guest as guest

    calls = []

    def run(_uuid, path, args=None, timeout=60):
        calls.append((path, list(args or [])))
        return 0, "The operation completed successfully.", ""

    monkeypatch.setattr(guest, "svc_guest_exec_program", run)
    message = guest.svc_set_looking_glass_refresh("uuid", 164.917)
    assert "164.917 Hz" in message
    assert calls[0][1][-1] == "/f"
    assert calls[0][1][calls[0][1].index("/d") + 1] == "164.917"
