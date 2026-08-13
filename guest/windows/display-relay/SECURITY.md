# Smooth Console security and release boundary

## Trust model

The Windows guest is allowed to write only its dedicated IVSHMEM region. The
Linux viewer maps it read-only and validates magic, version, dimensions,
stride, slot indexes and every offset before wrapping pixels. A corrupt or
hostile guest can produce ugly frames or stop producing frames; it must not be
able to make the host read outside the mapping.

Input is host-to-guest only. New domain definitions omit a filesystem socket
path and VMManager opens `org.vmmanager.display.0` through the selected
libvirt domain. That uses libvirt authorization, eliminates world-writable
runtime sockets and prevents one VM from impersonating another VM's channel.

The VHF control interface accepts only fixed-size keyboard or pointer reports.
Its INF grants access to SYSTEM, administrators and the interactive user. This
is intentionally no broader than the interactive user's existing ability to
call `SendInput`; VHF adds Winlogon/UAC continuity. Never grant Everyone or
network-service access to this interface.

VNC or SPICE remains attached. It is the recovery console for early boot,
driver removal, package rollback and any failure before the Windows session
starts. The heartbeat watchdog releases held keys and restores that display's
topology after 3.5 seconds without a viewer.

## Test and production signing

Builder uses a WDK test certificate, Windows test-signing mode, and Secure Boot
off. That is appropriate only for development. A normal machine must not be
asked to weaken Secure Boot or enable test signing.

For production, build Release packages, preserve both PDBs for crash analysis,
run HLK coverage, and use `prepare-signing.ps1` to create the two-folder CAB.
Sign that CAB with the organization's protected EV certificate, submit it in
Microsoft Partner Center, and distribute only the Microsoft-returned driver
packages. Attestation signing is currently intended for testing scenarios and
does not publish retail drivers through Windows Update; a broadly distributed
release should follow the HLK/WHCP route.

Microsoft's current workflow and prerequisites are documented in
<https://learn.microsoft.com/windows-hardware/drivers/dashboard/code-signing-attestation>
and <https://learn.microsoft.com/windows-hardware/drivers/dashboard/>.

## Release gates

- Static analysis, Inf2Cat, `/W4 /WX`, unit tests, and malformed-header tests pass.
- 1080p144, 1440p120 and 4K60 complete one-hour soaks with no sequence
  regression, driver restart or increasing guest-drop counter.
- Suspend/resume, VM reset, helper crash, viewer crash, upgrade and rollback
  all return to the recovery console without stuck keys.
- A separate test confirms keyboard and pointer input on Winlogon and a UAC
  secure desktop; never automate a UAC approval itself.
- Secure Boot is re-enabled before signing off a production image.
