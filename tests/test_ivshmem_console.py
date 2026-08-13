"""The versioned IVSHMEM frame ring and its zero-copy Qt view."""

from __future__ import annotations

import struct

import pytest

from vmmanager.console.ivshmem import (
    HEADER_PAGE_SIZE,
    HEADER_STRUCT,
    MAGIC,
    PIXEL_FORMAT_BGRA8,
    PRODUCER_RUNNING,
    VERSION,
    INPUT_KEY,
    INPUT_MAGIC,
    INPUT_MODE,
    INPUT_STRUCT,
    INPUT_VERSION,
    FrameMapping,
    FrameProtocolError,
    IvshmemClient,
    mode_for_view,
    pack_input_message,
    parse_header,
)


@pytest.mark.parametrize(
    "view,expected",
    [
        ((900, 600), (1280, 720)),
        ((1500, 850), (1600, 900)),
        ((1920, 1080), (1920, 1080)),
        ((2400, 1300), (2560, 1440)),
        ((3800, 2100), (3840, 2160)),
    ],
)
def test_view_size_selects_a_crisp_common_guest_mode(view, expected):
    assert mode_for_view(*view, (1920, 1080)) == expected


def test_input_message_has_a_fixed_versioned_wire_layout():
    message = pack_input_message(INPUT_KEY, 0x1E, 1)
    assert len(message) == 24
    assert INPUT_STRUCT.unpack(message) == (
        INPUT_MAGIC,
        INPUT_VERSION,
        INPUT_KEY,
        0x1E,
        1,
        0,
        0,
    )


def test_mode_request_carries_dimensions_and_millihertz():
    assert INPUT_STRUCT.unpack(
        pack_input_message(INPUT_MODE, 1920, 1080, 143_912, 1)
    ) == (
        INPUT_MAGIC,
        INPUT_VERSION,
        INPUT_MODE,
        1920,
        1080,
        143_912,
        1,
    )


def _region(width=4, height=2, slots=3, sequence=1, current=0) -> bytearray:
    stride = width * 4
    slot_size = stride * height
    region_size = HEADER_PAGE_SIZE + slots * slot_size
    data = bytearray(region_size)
    HEADER_STRUCT.pack_into(
        data,
        0,
        MAGIC,
        VERSION,
        HEADER_PAGE_SIZE,
        region_size,
        7,  # generation
        width,
        height,
        stride,
        PIXEL_FORMAT_BGRA8,
        120,
        1,
        slots,
        slot_size,
        current,
        PRODUCER_RUNNING,
        sequence,
        123456,
        10_000_000,
        0,
    )
    return data


def test_header_layout_keeps_publication_sequence_aligned():
    assert HEADER_STRUCT.size == 104
    assert struct.unpack_from("<Q", _region(), 72)[0] == 1


def test_header_round_trip_and_slot_offsets():
    data = _region(width=1920, height=1080, current=2)
    header = parse_header(data)
    assert (header.width, header.height, header.refresh_rate) == (1920, 1080, 120)
    assert header.frame_bytes == 1920 * 1080 * 4
    assert header.slot_offset() == HEADER_PAGE_SIZE + 2 * header.slot_size


@pytest.mark.parametrize(
    "offset,value,message",
    [
        (0, b"NOTVMM!!", "magic"),
        (8, 99, "version"),
        (40, 1, "stride"),
        (44, 99, "pixel format"),
        (64, 9, "slot"),
    ],
)
def test_invalid_or_unsupported_headers_are_rejected(offset, value, message):
    data = _region()
    if isinstance(value, bytes):
        data[offset : offset + len(value)] = value
    else:
        struct.pack_into("<I", data, offset, value)
    with pytest.raises(FrameProtocolError, match=message):
        parse_header(data)


def test_mapping_exposes_the_published_slot_without_a_pixel_copy(tmp_path):
    data = _region(current=1)
    header = parse_header(data)
    start = header.slot_offset()
    data[start : start + 4] = b"\x01\x02\x03\x04"
    path = tmp_path / "relay"
    path.write_bytes(data)

    mapping = FrameMapping(path)
    view = mapping.slot_view(mapping.header(), 1)
    assert bytes(view[:4]) == b"\x01\x02\x03\x04"
    view.release()
    mapping.close()


def test_widget_wraps_each_slot_and_selects_published_frame(tmp_path, qapp):
    data = _region(current=2, sequence=123)
    header = parse_header(data)
    data[header.slot_offset() : header.slot_offset() + 4] = b"\x10\x20\x30\xff"
    path = tmp_path / "relay"
    path.write_bytes(data)

    client = IvshmemClient()
    states = []
    client.state_changed.connect(states.append)
    client.open_path(path)
    qapp.processEvents()

    assert client.active
    assert client.current_image().pixelColor(0, 0).getRgb() == (0x30, 0x20, 0x10, 0xFF)
    assert states[:2] == ["connecting", "connected"]
    client.close_connection()


def test_viewer_counts_sequence_gaps_and_recovers_from_a_stall(
    tmp_path, qapp, monkeypatch
):
    import vmmanager.console.ivshmem as relay_module

    data = _region(sequence=10)
    path = tmp_path / "relay"
    path.write_bytes(data)
    clock = [100.0]
    monkeypatch.setattr(relay_module.time, "monotonic", lambda: clock[0])
    client = IvshmemClient()
    states = []
    metrics = []
    client.state_changed.connect(states.append)
    client.metrics_changed.connect(metrics.append)
    client.open_path(path)

    clock[0] = 102.1
    client._poll()
    assert "display relay stalled" in states
    assert metrics[-1].stale_ms == 2100

    HEADER_STRUCT.pack_into(
        data,
        0,
        *HEADER_STRUCT.unpack_from(data)[:15],
        13,
        *HEADER_STRUCT.unpack_from(data)[16:],
    )
    path.write_bytes(data)
    clock[0] = 102.2
    client._poll()
    assert states[-1] == "connected"
    assert client._host_skipped == 2
    client.close_connection()
