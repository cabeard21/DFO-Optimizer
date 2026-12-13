"""Validate game slot pairs and store independently verifiable archive revisions."""

from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import json
from math import floor, isfinite
from pathlib import Path
import re
import sqlite3
from stat import S_ISDIR
import time
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

from dfo_optimizer.character import normalize_character
from dfo_optimizer.character_files import CARD_BYTES, MAX_SAVE_BYTES, _card_fields, read_json
from .identity import classify, profiles, write_decision

SLOT = re.compile(r"SAVE(?:0|[1-9][0-9]{0,8})")
LIMITS = {
    "SaveData.txt": MAX_SAVE_BYTES,
    "SaveInfo.txt": CARD_BYTES,
    "Screenshot.jpg": MAX_SAVE_BYTES,
    "Screenshot.png": MAX_SAVE_BYTES,
    "Screenshot.dataurl": MAX_SAVE_BYTES,
}
REQUIRED = {"SaveData.txt", "SaveInfo.txt"}


def now_ms():
    return time.time_ns() // 1_000_000


def fingerprint(files):
    digest = sha256()
    for name, data in sorted(files.items()):
        digest.update(name.encode("ascii") + b"\x00")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def read_files(remote, slot, *, partial=False):
    if not S_ISDIR(remote.lstat(slot).st_mode):
        raise ValueError("Slot is not a real directory")
    names = set(remote.listdir(slot))
    if names - LIMITS.keys() or (not partial and not REQUIRED <= names):
        raise ValueError("Unexpected or incomplete slot")
    files = {name: remote.read(f"{slot}/{name}", LIMITS[name]) for name in sorted(names)}
    if set(remote.listdir(slot)) != names:
        raise ValueError("Slot changed during read")
    return files


@dataclass(frozen=True)
class Revision:
    hash: str
    character_key: str
    name: str
    saved_ms: int
    snapshot: dict
    files: dict

    @property
    def offline_id(self):
        return self.snapshot["observations"]["character_id"]


def read_slot(remote, slot):
    files = read_files(remote, slot)
    raw_card = read_json(BytesIO(files["SaveInfo.txt"]), CARD_BYTES, "SaveInfo.txt")
    data = read_json(BytesIO(files["SaveData.txt"]), MAX_SAVE_BYTES, "SaveData.txt")
    card = _card_fields(raw_card, None)
    name, identifier = data.get("name"), data.get("characterId")
    minutes = data.get("classicMinutes")
    if "realmCopy" in data and type(data["realmCopy"]) is not bool:
        raise ValueError("Invalid realm copy marker")
    if (not isinstance(identifier, str) or not identifier.strip() or identifier != card["character_id"]
            or not isinstance(name, str) or not name.strip() or name != card["character_name"]
            or type(minutes) not in (int, float) or (type(minutes) is float and not isfinite(minutes))
            or card["game_minutes"] != floor(minutes)
            or card["save_version"] != data.get("v")):
        raise ValueError("Slot card and payload disagree or lack identity")
    stamp = card["observed_at_ms"]
    if not stamp or stamp > now_ms() + 300_000:
        raise ValueError("Invalid save timestamp")
    snapshot = normalize_character(data, card=card)
    return Revision(fingerprint(files), f"game:{identifier}", name, stamp, snapshot, files)


SCHEMA = """
CREATE TABLE IF NOT EXISTS revisions (
    hash TEXT PRIMARY KEY, character_key TEXT NOT NULL, name TEXT NOT NULL,
    saved_ms INTEGER NOT NULL, snapshot TEXT NOT NULL, payload BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS revisions_character ON revisions(character_key, saved_ms);
CREATE TABLE IF NOT EXISTS sightings (
    device TEXT NOT NULL, slot TEXT NOT NULL, hash TEXT NOT NULL REFERENCES revisions(hash),
    archived_ms INTEGER NOT NULL, PRIMARY KEY (device, slot, hash)
);
CREATE INDEX IF NOT EXISTS sightings_hash ON sightings(hash);
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY, last_scan_ms INTEGER, status TEXT NOT NULL, preview TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS cleanup (
    device TEXT NOT NULL, holding TEXT NOT NULL, target TEXT NOT NULL, target_hash TEXT NOT NULL,
    keeper TEXT NOT NULL, keeper_hash TEXT NOT NULL, purging INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (device, holding)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

IDENTITY_TABLES = {
    "realm_profiles": """(
    profile TEXT PRIMARY KEY, seed_hash TEXT NOT NULL REFERENCES revisions(hash),
    device TEXT NOT NULL, signature TEXT NOT NULL
)""",
    "realm_profile_devices": """(
    profile TEXT NOT NULL REFERENCES realm_profiles(profile), device TEXT NOT NULL,
    seed_hash TEXT NOT NULL REFERENCES revisions(hash), PRIMARY KEY(profile, device)
)""",
    "identity_overrides": """(
    hash TEXT PRIMARY KEY REFERENCES revisions(hash), profile TEXT REFERENCES realm_profiles(profile)
)""",
    "revision_identity": """(
    hash TEXT PRIMARY KEY REFERENCES revisions(hash), offline_id TEXT NOT NULL, reason TEXT NOT NULL
)""",
}


class Archive:
    def __init__(self, path, *, preview=False):
        self.db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True) if preview else sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        if preview:
            for table, definition in IDENTITY_TABLES.items():
                if not self.db.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (table,)).fetchone():
                    self.db.execute(f"CREATE TEMP TABLE {table} {definition}")
            return
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        for table, definition in IDENTITY_TABLES.items():
            self.db.execute(f"CREATE TABLE IF NOT EXISTS {table} {definition}")
        self.db.execute("CREATE INDEX IF NOT EXISTS identity_offline ON revision_identity(offline_id)")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    def save(self, device, slot, revision):
        stream = BytesIO()
        with ZipFile(stream, "w", compression=ZIP_DEFLATED) as payload:
            for name, data in sorted(revision.files.items()):
                payload.writestr(name, data)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO revisions VALUES (?, ?, ?, ?, ?, ?)",
                            (revision.hash, revision.character_key, revision.name, revision.saved_ms,
                             json.dumps(revision.snapshot, allow_nan=False), stream.getvalue()))
            self.db.execute("INSERT OR IGNORE INTO sightings VALUES (?, ?, ?, ?)",
                            (device, slot, revision.hash, now_ms()))
            prior = self.db.execute("""
                SELECT 1 FROM revision_identity AS identity JOIN revisions AS existing USING(hash)
                WHERE identity.offline_id=? AND existing.rowid <
                    (SELECT rowid FROM revisions WHERE hash=?) LIMIT 1
            """, (revision.offline_id, revision.hash)).fetchone()
            key, reason = classify(self.db, revision.hash, revision.snapshot, revision.files,
                                   profiles(self.db), prior is not None)
            write_decision(self.db, revision.hash, revision.offline_id, key, reason)

    def archived_at_slot(self, device, slot, digest):
        return self.db.execute("SELECT 1 FROM sightings WHERE device=? AND slot=? AND hash=?",
                               (device, slot, digest)).fetchone() is not None

    def completed_overwrite(self, device, slot, revision):
        row = self.db.execute("""
            SELECT hash FROM sightings WHERE device=? AND slot=?
            ORDER BY archived_ms DESC, rowid DESC LIMIT 1
        """, (device, slot)).fetchone()
        if row is None:
            return True
        previous = self.files(row[0])
        return (revision.files["SaveInfo.txt"] != previous["SaveInfo.txt"]
                or revision.files["SaveData.txt"] == previous["SaveData.txt"])

    def files(self, digest):
        row = self.db.execute("SELECT payload FROM revisions WHERE hash=?", (digest,)).fetchone()
        if row is None:
            raise ValueError("Unknown revision")
        try:
            with ZipFile(BytesIO(row[0])) as payload:
                files = {info.filename: payload.read(info) for info in payload.infolist()}
        except BadZipFile as exc:
            raise ValueError("Archive ZIP failed verification") from exc
        if set(files) - LIMITS.keys() or not REQUIRED <= files.keys() or fingerprint(files) != digest:
            raise ValueError("Archive failed checksum verification")
        return files

    def report(self, device, status, preview=(), *, scanned=False):
        with self.db:
            self.db.execute("""
                INSERT INTO devices VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    last_scan_ms=coalesce(excluded.last_scan_ms, devices.last_scan_ms),
                    status=excluded.status, preview=excluded.preview
            """, (device, now_ms() if scanned else None, status, json.dumps(preview)))

    def setting(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, value))


def reader(path):
    return closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True))
