import json
from pathlib import Path
from stat import S_IFDIR, S_IFREG
from types import SimpleNamespace

import pytest

from dfo_save_archive.archive import Archive, fingerprint, read_slot
from dfo_save_archive.identity import override, reindex
from dfo_save_archive.mcp_server import SaveReader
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


def revision(name, identifier, time, *, realm=False, face=0, continuation=False):
    game = {"v": 1, "name": name, "characterId": identifier, "classicMinutes": 5, "realmCopy": realm}
    game.update(race="Breton", raceId=1, gender="Male", faceIndex=face, careerIndex=0,
                career={"name": "Mage"})
    card = {"saveVersion": 1, "characterName": name, "characterId": identifier,
            "dateAndTime": {"realTime": time, "gameTime": 5},
            "saveName": "Copied from the realm" if realm and not continuation else "QuickSave"}
    return {"SaveData.txt": json.dumps(game).encode(), "SaveInfo.txt": json.dumps(card).encode()}


def test_archive_gate_and_reused_slot(tmp_path):
    remote = Device()
    remote.dirs.update(SAVE0=revision("Arden", "first", 1, realm=True),
                       SAVE1=revision("Arden", "second", 2, realm=True))
    with Archive(tmp_path / "archives.sqlite3") as archive:
        collector = Collector(archive, {"pc": True})
        collector.scan("pc", remote)
        assert "SAVE0" in remote.dirs
        remote.active = True
        collector.scan("pc", remote)
        assert "SAVE0" in remote.dirs
        remote.active = False
        collector.scan("pc", remote)
        assert set(remote.dirs) == {"SAVE0", "SAVE1"}
        remote.dirs["SAVE0"] = revision("Arden", "third", 3, realm=True)
        collector.scan("pc", remote)
        collector.scan("pc", remote)
        assert set(remote.dirs) == {"SAVE0", "SAVE1"}
        assert archive.db.execute("SELECT count(*) FROM revisions").fetchone()[0] == 3


def test_racing_replacement_is_held_for_manual_recovery(tmp_path):
    remote = Device()
    remote.dirs.update(SAVE0=revision("Arden", "id", 1), SAVE1=revision("Arden", "id", 2))
    with Archive(tmp_path / "archives.sqlite3") as archive:
        collector = Collector(archive, {"pc": True})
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
        collector = Collector(archive, {"pc": True})
        collector.scan("pc", remote)
        collector.scan("pc", remote)
        assert set(remote.dirs) == {"SAVE0", "SAVE1", "SAVE2"}
        assert archive.db.execute("SELECT count(*) FROM revisions").fetchone()[0] == 2


def test_card_mismatch_is_rejected():
    remote = Device()
    remote.dirs["SAVE0"] = revision("Arden", "id", 1)
    remote.dirs["SAVE0"]["SaveInfo.txt"] = revision("Arden", "different", 1)["SaveInfo.txt"]
    with pytest.raises(ValueError, match="disagree"):
        read_slot(remote, "SAVE0")



def test_restart_after_interrupted_purge(tmp_path):
    remote = Device()
    remote.dirs.update(SAVE0=revision("Arden", "id", 1), SAVE1=revision("Arden", "id", 2))
    remove = remote.remove

    def interrupt(path):
        remove(path)
        raise ConnectionError("lost connection after delete")

    with Archive(tmp_path / "archives.sqlite3") as archive:
        collector = Collector(archive, {"pc": True})
        collector.scan("pc", remote)
        remote.remove = interrupt
        with pytest.raises(ConnectionError):
            collector.scan("pc", remote)
        assert archive.db.execute("SELECT purging FROM cleanup").fetchone()[0] == 1
        assert "SAVE1" in remote.dirs
    remote.remove = remove
    with Archive(tmp_path / "archives.sqlite3") as archive:
        Collector(archive, {"pc": True}).scan("pc", remote)
        assert not archive.db.execute("SELECT 1 FROM cleanup").fetchone()
    assert set(remote.dirs) == {"SAVE1"}


def test_archive_write_failure_leaves_both_slots(tmp_path, monkeypatch):
    remote = Device()
    remote.dirs.update(SAVE0=revision("Arden", "id", 1), SAVE1=revision("Arden", "id", 2))
    with Archive(tmp_path / "archives.sqlite3") as archive:
        collector = Collector(archive, {"pc": True})
        collector.scan("pc", remote)

        def failed_save(*_):
            raise OSError("storage unavailable")

        monkeypatch.setattr(archive, "save", failed_save)
        with pytest.raises(OSError):
            collector.scan("pc", remote)
        assert set(remote.dirs) == {"SAVE0", "SAVE1"}


def test_operator_commands_and_identity_reindex(tmp_path, monkeypatch, capsys):
    import sys

    from dfo_save_archive.__main__ import main
    from dfo_save_archive.archive import now_ms

    path = tmp_path / "archives.sqlite3"
    monkeypatch.setenv("DFO_ARCHIVE_DB", str(path))
    remote = Device()
    remote.dirs["SAVE0"] = revision("Arden", "first", 1, realm=True)
    with Archive(path) as archive:
        collector = Collector(archive, {"pc": False})
        collector.scan("pc", remote)
        collector.scan("pc", remote)
        key, digest = archive.db.execute("SELECT character_key, hash FROM revisions").fetchone()
        assert key == "game:first"
        archive.setting("heartbeat_ms", str(now_ms()))

    def invoke(*args):
        monkeypatch.setattr(sys, "argv", ["dfo_save_archive", *args])
        return main()

    assert invoke("health") == 0
    enrollment = ("--profile", "arden", "--seed", digest, "--device", "pc")
    assert invoke("reindex", *enrollment) == 0
    assert json.loads(capsys.readouterr().out)["changes"][0]["to"] == "realm:arden"
    backup = tmp_path / "backup.sqlite3"
    assert invoke("reindex", *enrollment, "--apply", "--backup", str(backup)) == 0
    assert backup.is_file()
    assert json.loads(capsys.readouterr().out)["changes"][0]["to"] == "realm:arden"
    assert invoke("reindex", *enrollment) == 0
    assert json.loads(capsys.readouterr().out)["changes"] == []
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
""", encoding="utf-8")
    devices = configuration(path)
    assert devices[0]["id"] == "pc"
    source = path.read_text(encoding="utf-8")
    for bad in ('id = "wrong/path"', 'probe_user = ""'):
        key = bad.split(" =")[0]
        path.write_text("\n".join(bad if row.startswith(f"{key} =") else row
                                  for row in source.splitlines()), encoding="utf-8")
        with pytest.raises(ValueError):
            configuration(path)


def test_enrollment_distinguishes_transfers_and_offline_history(tmp_path):
    path = tmp_path / "archives.sqlite3"
    reader = SaveReader(path)
    remote = Device()
    remote.dirs.update({f"SAVE{i}": revision("Rehvun", f"copy{i}", i + 1, realm=True) for i in range(3)})
    originals = {fingerprint(files): files for files in remote.dirs.values()}
    with Archive(path) as archive:
        collector = Collector(archive, {"pc": False, "deck": False})

        def scan(device="pc", source=remote):
            collector.scan(device, source)
            collector.scan(device, source)

        scan()
        seed = fingerprint(remote.dirs["SAVE2"])
        enrollment = ("rehvun", seed, "pc")
        expected = reindex(archive, enrollment=enrollment)
        assert len(expected["changes"]) == 3
        assert reader.get_latest_save("Rehvun")["status"] == "ambiguous_character"
        assert reindex(archive, enrollment=enrollment, source=path, backup=tmp_path / "backup") == expected
        assert reindex(archive, enrollment=enrollment)["changes"] == []
        assert [row["id"] for row in reader.list_characters()["characters"]] == ["realm:rehvun"]
        for key in ("Rehvun", "realm:rehvun", "game:copy0"):
            assert reader.get_latest_save(key)["revision_hash"] == seed
        for digest, original in originals.items():
            assert archive.files(digest) == original

        remote.dirs["SAVE3"] = revision("Rehvun", "copy3", 4, realm=True)
        fourth = fingerprint(remote.dirs["SAVE3"])
        remote.dirs["SAVE4"] = revision("Rehvun", "namesake", 5, realm=True, face=1)
        altered_class = revision("Rehvun", "otherclass", 5, realm=True)
        data = json.loads(altered_class["SaveData.txt"])
        data["career"] = {"name": "Other class"}
        altered_class["SaveData.txt"] = json.dumps(data).encode()
        remote.dirs["SAVE5"] = altered_class
        altered_race = revision("Rehvun", "otherrace", 5, realm=True)
        data = json.loads(altered_race["SaveData.txt"])
        data.update(race="Redguard", raceId=5)
        altered_race["SaveData.txt"] = json.dumps(data).encode()
        remote.dirs["SAVE7"] = altered_race
        scan()
        deck = Device()
        deck.dirs["SAVE0"] = revision("Rehvun", "unapproved", 6, realm=True)
        scan("deck", deck)
        remote.dirs["SAVE3"] = revision("Rehvun", "copy3", 7, realm=True)
        scan()
        reasons = dict(archive.db.execute("SELECT offline_id, reason FROM revision_identity ORDER BY rowid"))
        assert reasons["namesake"] == reasons["otherclass"] == "unmatched_profile"
        assert reasons["otherrace"] == "unmatched_profile"
        assert reasons["unapproved"] == "unapproved_device"
        assert reasons["copy3"] == "known_offline_id"
        assert reader.get_latest_save("Rehvun")["status"] == "ambiguous_character"
        assert reader.get_latest_save("realm:rehvun")["revision_hash"] == fourth
        assert reader.get_latest_save("game:copy3")["saved_ms"] == 7

        digest = fingerprint(remote.dirs["SAVE4"])
        override(archive, digest, "rehvun")
        assert reader.get_latest_save("game:namesake")["character_id"] == "realm:rehvun"
        override(archive, digest, None)
        assert reader.get_latest_save("game:namesake")["revision_hash"] == digest
        assert reindex(archive)["changes"] == []

        remote.dirs["SAVE6"] = revision("Rehvun", "copy6", 4, realm=True)
        scan()
        assert reader.get_latest_save("realm:rehvun")["status"] == "ambiguous_latest_save"

        remote.dirs["SAVE8"] = revision("Rehvun", "first_seen_together", 20, realm=True)
        remote.dirs["SAVE10"] = revision("Rehvun", "first_seen_together", 21, realm=True)
        scan()
        assert reader.get_latest_save("realm:rehvun")["saved_ms"] == 20
        assert reader.get_latest_save("game:first_seen_together")["saved_ms"] == 21


def test_reindex_preview_of_legacy_archive_and_pending_cleanup(tmp_path):
    path = tmp_path / "archives.sqlite3"
    remote = Device()
    remote.dirs["SAVE0"] = revision("Rehvun", "original", 1, realm=True)
    with Archive(path) as archive:
        saved = read_slot(remote, "SAVE0")
        archive.save("pc", "SAVE0", saved)
        with archive.db:
            archive.db.execute("UPDATE revisions SET character_key='realm:old-alias'")
            archive.db.execute("DROP TABLE revision_identity")
            archive.db.execute("DROP TABLE identity_overrides")
            archive.db.execute("DROP TABLE realm_profiles")
            archive.db.execute("INSERT INTO cleanup VALUES ('pc', 'holding', 'SAVE0', ?, 'SAVE1', ?, 0)",
                               (saved.hash, saved.hash))
    before = path.read_bytes()
    enrollment = ("rehvun", saved.hash, "pc")
    with Archive(path, preview=True) as archive:
        assert reindex(archive, enrollment=enrollment)["changes"][0]["from"] == "realm:old-alias"
    assert path.read_bytes() == before
    with Archive(path) as archive:
        with pytest.raises(ValueError, match="pending cleanup"):
            reindex(archive, enrollment=enrollment, source=path, backup=tmp_path / "backup")
        assert not (tmp_path / "backup").exists()
        assert archive.db.execute("SELECT character_key FROM revisions").fetchone()[0] == "realm:old-alias"


def test_fractional_clock_and_overwrite_card_commit(tmp_path):
    remote = Device()
    remote.dirs["SAVE0"] = revision("Arden", "id", 1)
    with Archive(tmp_path / "archives.sqlite3") as archive:
        collector = Collector(archive, {"pc": False})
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
