import json
from pathlib import Path
from stat import S_IFDIR, S_IFREG
from types import SimpleNamespace

import pytest

from dfo_save_archive.archive import Archive, read_slot
from dfo_save_archive.poller import Collector


class Device:
    def __init__(self):
        self.dirs = {}
        self.active = False
        self.changed = False

    def listdir(self, path):
        return list(self.dirs if path == "." else self.dirs[path])

    def lstat(self, path):
        if path in self.dirs or path == ".":
            return SimpleNamespace(st_mode=S_IFDIR)
        if "/" not in path:
            raise FileNotFoundError(path)
        folder, name = path.rsplit("/", 1)
        if name in self.dirs[folder]:
            return SimpleNamespace(st_mode=S_IFREG)
        raise FileNotFoundError(path)

    def read(self, path, limit):
        folder, name = path.rsplit("/", 1)
        return self.dirs[folder][name]

    def closed(self):
        return not self.active

    def mkdir(self, path):
        self.dirs.setdefault(path, {})

    def rename(self, source, target):
        if target in self.dirs:
            raise FileExistsError(target)
        self.dirs[target] = self.dirs.pop(source)
        if self.changed and source.startswith("SAVE"):
            self.dirs[target]["Screenshot.jpg"] = b"changed during move"

    def remove(self, path):
        folder, name = path.rsplit("/", 1)
        del self.dirs[folder][name]

    def rmdir(self, path):
        assert not self.dirs.pop(path)


def revision(name, identifier, time, *, realm=False):
    game = {"v": 1, "name": name, "characterId": identifier, "classicMinutes": 5, "realmCopy": realm}
    card = {"saveVersion": 1, "characterName": name, "characterId": identifier,
            "dateAndTime": {"realTime": time, "gameTime": 5},
            "saveName": "Copied from the realm" if realm else "QuickSave"}
    return {"SaveData.txt": json.dumps(game).encode(), "SaveInfo.txt": json.dumps(card).encode()}


def test_archive_gate_and_reused_slot(tmp_path):
    remote = Device()
    remote.dirs.update(SAVE0=revision("Arden", "first", 1, realm=True),
                       SAVE1=revision("Arden", "second", 2, realm=True))
    with Archive(tmp_path / "archives.sqlite3") as archive:
        collector = Collector(archive, {"Arden": "arden"}, {"pc": True})
        collector.scan("pc", remote)
        assert "SAVE0" in remote.dirs
        remote.active = True
        collector.scan("pc", remote)
        assert "SAVE0" in remote.dirs
        remote.active = False
        collector.scan("pc", remote)
        assert set(remote.dirs) == {"SAVE1"}
        remote.dirs["SAVE0"] = revision("Arden", "third", 3, realm=True)
        collector.scan("pc", remote)
        collector.scan("pc", remote)
        assert set(remote.dirs) == {"SAVE0"}
        assert archive.db.execute("SELECT count(*) FROM revisions").fetchone()[0] == 3


def test_racing_replacement_is_held_for_manual_recovery(tmp_path):
    remote = Device()
    remote.dirs.update(SAVE0=revision("Arden", "id", 1), SAVE1=revision("Arden", "id", 2))
    with Archive(tmp_path / "archives.sqlite3") as archive:
        collector = Collector(archive, {}, {"pc": True})
        collector.scan("pc", remote)
        remote.changed = True
        collector.scan("pc", remote)
        pending = archive.db.execute("SELECT holding FROM cleanup").fetchone()[0]
        assert remote.dirs[f"{pending}/SAVE0"]["Screenshot.jpg"] == b"changed during move"
        assert "SAVE1" in remote.dirs


def test_partial_and_tied_revisions_are_preserved(tmp_path):
    remote = Device()
    remote.dirs.update(SAVE0=revision("Arden", "id", 1), SAVE1=revision("Arden", "id", 1))
    remote.dirs["SAVE0"]["Screenshot.jpg"] = b"distinct"
    remote.dirs["SAVE2"] = {"SaveData.txt": b"{}"}
    with Archive(tmp_path / "archives.sqlite3") as archive:
        collector = Collector(archive, {}, {"pc": True})
        collector.scan("pc", remote)
        collector.scan("pc", remote)
        assert set(remote.dirs) == {"SAVE0", "SAVE1", "SAVE2"}
        assert archive.db.execute("SELECT count(*) FROM revisions").fetchone()[0] == 2


def test_card_mismatch_is_rejected():
    remote = Device()
    remote.dirs["SAVE0"] = revision("Arden", "id", 1)
    remote.dirs["SAVE0"]["SaveInfo.txt"] = revision("Arden", "different", 1)["SaveInfo.txt"]
    with pytest.raises(ValueError, match="disagree"):
        read_slot(remote, "SAVE0", {})



def test_restart_after_interrupted_purge(tmp_path):
    remote = Device()
    remote.dirs.update(SAVE0=revision("Arden", "id", 1), SAVE1=revision("Arden", "id", 2))
    remove = remote.remove

    def interrupt(path):
        remove(path)
        raise ConnectionError("lost connection after delete")

    with Archive(tmp_path / "archives.sqlite3") as archive:
        collector = Collector(archive, {}, {"pc": True})
        collector.scan("pc", remote)
        remote.remove = interrupt
        with pytest.raises(ConnectionError):
            collector.scan("pc", remote)
        assert archive.db.execute("SELECT purging FROM cleanup").fetchone()[0] == 1
        assert "SAVE1" in remote.dirs
    remote.remove = remove
    with Archive(tmp_path / "archives.sqlite3") as archive:
        Collector(archive, {}, {"pc": True}).scan("pc", remote)
        assert not archive.db.execute("SELECT 1 FROM cleanup").fetchone()
    assert set(remote.dirs) == {"SAVE1"}


def test_archive_write_failure_leaves_both_slots(tmp_path, monkeypatch):
    remote = Device()
    remote.dirs.update(SAVE0=revision("Arden", "id", 1), SAVE1=revision("Arden", "id", 2))
    with Archive(tmp_path / "archives.sqlite3") as archive:
        collector = Collector(archive, {}, {"pc": True})
        collector.scan("pc", remote)

        def failed_save(*_):
            raise OSError("storage unavailable")

        monkeypatch.setattr(archive, "save", failed_save)
        with pytest.raises(OSError):
            collector.scan("pc", remote)
        assert set(remote.dirs) == {"SAVE0", "SAVE1"}


def test_operator_commands_and_alias_reindex(tmp_path, monkeypatch, capsys):
    import sys

    from dfo_save_archive.__main__ import main
    from dfo_save_archive.archive import now_ms

    path = tmp_path / "archives.sqlite3"
    monkeypatch.setenv("DFO_ARCHIVE_DB", str(path))
    remote = Device()
    remote.dirs["SAVE0"] = revision("Arden", "first", 1, realm=True)
    with Archive(path) as archive:
        collector = Collector(archive, {}, {"pc": False})
        collector.bind_aliases()
        collector.scan("pc", remote)
        collector.scan("pc", remote)
        Collector(archive, {"Arden": "arden"}, {"pc": False}).bind_aliases()
        key, digest = archive.db.execute("SELECT character_key, hash FROM revisions").fetchone()
        assert key == "realm:arden"
        archive.setting("heartbeat_ms", str(now_ms()))

    def invoke(*args):
        monkeypatch.setattr(sys, "argv", ["dfo_save_archive", *args])
        return main()

    assert invoke("health") == 0
    assert invoke("status") == 0
    assert json.loads(capsys.readouterr().out)["revisions"] == 1
    destination = tmp_path / "SAVE1"
    assert invoke("export", digest, str(destination)) == 0
    assert {p.name: p.read_bytes() for p in destination.iterdir()} == remote.dirs["SAVE0"]
    assert invoke("export", digest, str(destination)) == 1
    assert invoke("export", "unknown", str(destination)) == 1


def test_config_validates_credentials_and_device_ids(tmp_path):
    from dfo_save_archive.__main__ import configuration

    path = tmp_path / "config.toml"
    path.write_text("""
[[devices]]
id = "pc"
host = "pc.lan"
sftp_user = "reader"
sftp_key = "/secrets/reader"
probe_user = "probe"
probe_key = "/secrets/probe"
known_hosts = "/secrets/known_hosts"
[realm_aliases]
Arden = "arden"
""", encoding="utf-8")
    devices, aliases = configuration(path)
    assert devices[0]["id"] == "pc"
    assert aliases == {"Arden": "arden"}
    source = path.read_text(encoding="utf-8")
    for bad in ('id = "wrong/path"', 'probe_user = ""', 'Arden = "/invalid"'):
        key = bad.split(" =")[0]
        path.write_text("\n".join(bad if row.startswith(f"{key} =") else row
                                  for row in source.splitlines()), encoding="utf-8")
        with pytest.raises(ValueError):
            configuration(path)


def test_fractional_clock_and_overwrite_card_commit(tmp_path):
    remote = Device()
    remote.dirs["SAVE0"] = revision("Arden", "id", 1)
    with Archive(tmp_path / "archives.sqlite3") as archive:
        collector = Collector(archive, {}, {"pc": False})
        collector.scan("pc", remote)
        collector.scan("pc", remote)
        payload = json.loads(remote.dirs["SAVE0"]["SaveData.txt"])
        payload["classicMinutes"] = 5.75
        remote.dirs["SAVE0"]["SaveData.txt"] = json.dumps(payload).encode()
        collector.scan("pc", remote)
        collector.scan("pc", remote)
        assert archive.db.execute("SELECT count(*) FROM revisions").fetchone()[0] == 1
        remote.dirs["SAVE0"]["SaveInfo.txt"] = revision("Arden", "id", 2)["SaveInfo.txt"]
        collector.scan("pc", remote)
        collector.scan("pc", remote)
        assert archive.db.execute("SELECT count(*) FROM revisions").fetchone()[0] == 2
