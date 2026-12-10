from stat import S_IFDIR, S_IFLNK, S_IFREG
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("paramiko")

from dfo_save_archive.remote import Remote


@pytest.fixture
def device():
    return {
        "id": "pc", "host": "pc.home", "port": 2222, "root": "/saves",
        "sftp_user": "files", "sftp_key": "files.key", "known_hosts": "known_hosts",
    }


@pytest.fixture
def connection(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr("dfo_save_archive.remote.paramiko.SSHClient", lambda: client)
    return client


def attrs(mode, size=0):
    return SimpleNamespace(st_mode=mode, st_size=size, st_mtime=42)


def test_sftp_uses_only_pinned_host_and_key(device, connection):
    sftp = connection.open_sftp.return_value
    sftp.lstat.return_value = attrs(S_IFDIR)
    with Remote(device) as remote:
        remote.listdir("")
    connection.load_host_keys.assert_called_once_with("known_hosts")
    connection.load_system_host_keys.assert_not_called()
    assert type(connection.set_missing_host_key_policy.call_args.args[0]).__name__ == "RejectPolicy"
    assert connection.connect.call_args.args == ("pc.home",)
    settings = connection.connect.call_args.kwargs
    assert (settings["port"], settings["username"], settings["key_filename"]) == (2222, "files", "files.key")
    assert settings["look_for_keys"] is settings["allow_agent"] is False
    sftp.listdir_iter.assert_called_once_with("/saves", read_aheads=1)
    connection.exec_command.assert_not_called()
    connection.close.assert_called_once()


@pytest.mark.parametrize("path", ["../a", "/etc/passwd", "SAVE1/../a", r"SAVE1\a", "SAVE1/a:stream", "SAVE1/save."])
def test_rejects_unsafe_names(device, connection, path):
    with Remote(device) as remote, pytest.raises(ValueError):
        remote.read(path, 16)
    connection.open_sftp.return_value.open.assert_not_called()


@pytest.mark.parametrize("linked_path", ["/saves", "/saves/SAVE1", "/saves/SAVE1/SaveData.txt"])
def test_rejects_linked_components(device, connection, linked_path):
    sftp = connection.open_sftp.return_value
    sftp.lstat.side_effect = lambda path: attrs(S_IFLNK if path == linked_path else S_IFDIR)
    with Remote(device) as remote, pytest.raises(OSError):
        remote.read("SAVE1/SaveData.txt", 16)
    sftp.open.assert_not_called()


def test_file_read_validates_attributes_and_size(device, connection):
    sftp = connection.open_sftp.return_value
    sftp.lstat.side_effect = lambda path: attrs(S_IFREG, 3) if path.endswith(".txt") else attrs(S_IFDIR)
    stream = sftp.open.return_value.__enter__.return_value
    stream.stat.return_value = attrs(S_IFREG, 3)
    stream.read.return_value = b"abc"
    with Remote(device) as remote:
        assert remote.read("SAVE1/SaveData.txt", 3) == b"abc"
        with pytest.raises(OSError):
            remote.read("SAVE1/SaveData.txt", 2)
        stream.read.return_value = b"abcd"
        with pytest.raises(OSError):
            remote.read("SAVE1/SaveData.txt", 3)


def test_rename_uses_no_replace_protocol(device, connection):
    sftp = connection.open_sftp.return_value
    def stat(path):
        if path == "/saves/.dfo-quarantine/entry":
            raise FileNotFoundError(path)
        return attrs(S_IFDIR)
    sftp.lstat.side_effect = stat
    with Remote(device) as remote:
        remote.rename("SAVE1", ".dfo-quarantine/entry")
    sftp.rename.assert_called_once_with("/saves/SAVE1", "/saves/.dfo-quarantine/entry")
    sftp.posix_rename.assert_not_called()


def test_rename_refuses_any_existing_target(device, connection):
    sftp = connection.open_sftp.return_value
    sftp.lstat.side_effect = lambda path: attrs(S_IFLNK if path.endswith("/entry") else S_IFDIR)
    with Remote(device) as remote, pytest.raises(FileExistsError):
        remote.rename("SAVE1", ".dfo-quarantine/entry")
    sftp.rename.assert_not_called()


def test_quarantine_file_operations_require_correct_types(device, connection):
    sftp = connection.open_sftp.return_value
    sftp.lstat.side_effect = lambda path: attrs(S_IFREG if path.endswith(".txt") else S_IFDIR)
    with Remote(device) as remote:
        remote.mkdir(".dfo-quarantine")
        remote.remove(".dfo-quarantine/SaveData.txt")
        remote.rmdir(".dfo-quarantine")
        with pytest.raises(OSError):
            remote.remove(".dfo-quarantine")
        with pytest.raises(OSError):
            remote.rmdir(".dfo-quarantine/SaveData.txt")
    sftp.mkdir.assert_called_once_with("/saves/.dfo-quarantine", mode=0o700)
    sftp.remove.assert_called_once_with("/saves/.dfo-quarantine/SaveData.txt")
    sftp.rmdir.assert_called_once_with("/saves/.dfo-quarantine")
