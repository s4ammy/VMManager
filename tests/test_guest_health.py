"""Guest filesystem health excludes inherently-full installer media."""


def test_guest_user_query_distinguishes_login_logout_and_agent_error():
    from vmmanager.core.guest import (
        _active_session_from_query,
        _active_session_from_users,
    )

    assert _active_session_from_users({"return": []}) is False
    assert _active_session_from_users(
        {"return": [{"user": "admin", "login-time": 1.0}]}
    ) is True
    assert _active_session_from_users({"error": {"class": "unsupported"}}) is None
    assert _active_session_from_query(
        " USERNAME  SESSIONNAME  ID  STATE\n admin  console  1  Active"
    ) is True
    assert _active_session_from_query(" USERNAME  SESSIONNAME  ID  STATE\n") is False
    assert _active_session_from_query("query is unavailable") is None


def test_optical_media_is_not_a_disk_space_warning():
    from vmmanager.core.guest import _fs_health_from_guest_info

    filesystems = [
        {
            "name": "C:\\",
            "mountpoint": "C:\\",
            "type": "NTFS",
            "used-bytes": 70,
            "total-bytes": 100,
            "disk": [{"dev": r"\\?\Volume{system}"}],
        },
        {
            "name": "D:\\",
            "mountpoint": "D:\\",
            "type": "UDF",
            "used-bytes": 100,
            "total-bytes": 100,
            "disk": [{"dev": r"\\.\CDROM0"}],
        },
        {
            "name": "/dev/sr0",
            "mountpoint": "/media/installer",
            "type": "unknown",
            "used-bytes": 100,
            "total-bytes": 100,
            "disk": [{"dev": "/dev/sr0"}],
        },
    ]

    assert _fs_health_from_guest_info(filesystems) == [("C:\\", 70.0)]


def test_real_full_volumes_remain_visible_and_worst_is_first():
    from vmmanager.core.guest import _fs_health_from_guest_info

    filesystems = [
        {
            "mountpoint": "/",
            "type": "ext4",
            "used-bytes": 850,
            "total-bytes": 1000,
            "disk": [{"dev": "/dev/vda1"}],
        },
        {
            "mountpoint": "E:\\",
            "type": "NTFS",
            "used-bytes": 100,
            "total-bytes": 100,
            "disk": [{"dev": r"\\?\Volume{data}"}],
        },
        {"mountpoint": "/empty", "type": "tmpfs", "total-bytes": 0},
    ]

    assert _fs_health_from_guest_info(filesystems) == [
        ("E:\\", 100.0),
        ("/", 85.0),
    ]
