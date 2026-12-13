"""Versioned archive grouping for offline snapshots of realm characters."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
import sqlite3

VERSION = "2"
READABLE_VERSIONS = {"1", VERSION}
COPY_NAME = "Copied from the realm"
APPROVED_DEVICES = """
    SELECT profile, device FROM realm_profiles
    UNION ALL
    SELECT profile, device FROM realm_profile_devices
"""


def is_transfer(snapshot):
    provenance = snapshot["provenance"]
    return provenance.get("realm_copy") is True and provenance.get("save_name") == COPY_NAME


def signature(files):
    data = json.loads(files["SaveData.txt"])
    if (any(not isinstance(data.get(field), str) or not data[field].strip()
            for field in ("name", "race", "gender"))
            or any(type(data.get(field)) is not int or data[field] < 0
                   for field in ("raceId", "faceIndex"))
            or type(data.get("careerIndex")) is not int or data["careerIndex"] < -1
            or not isinstance(data.get("career"), dict) or not data["career"]):
        return None
    fields = ("name", "race", "raceId", "gender", "faceIndex", "careerIndex", "career")
    encoded = json.dumps([data[field] for field in fields], sort_keys=True, allow_nan=False)
    return sha256(encoded.encode("ascii")).hexdigest()


def profiles(db):
    enrolled = {}
    for row in db.execute(f"""
        SELECT profile.profile, profile.signature, approval.device
        FROM realm_profiles AS profile
        JOIN ({APPROVED_DEVICES}) AS approval USING (profile)
        ORDER BY profile.profile
    """):
        _, devices = enrolled.get(row["profile"], (row["signature"], frozenset()))
        enrolled[row["profile"]] = (row["signature"], devices | {row["device"]})
    return enrolled


def sighted_devices(db, digest):
    return {row[0] for row in db.execute("SELECT DISTINCT device FROM sightings WHERE hash=?", (digest,))}


def classify(db, digest, snapshot, files, enrolled, prior):
    base = f'game:{snapshot["observations"]["character_id"]}'
    override = db.execute("SELECT profile FROM identity_overrides WHERE hash=?", (digest,)).fetchone()
    if override is not None:
        return (f"realm:{override[0]}", "manual_attach") if override[0] else (base, "manual_detach")
    if prior:
        return base, "known_offline_id"
    if not is_transfer(snapshot):
        reason = "offline_continuation" if snapshot["provenance"].get("realm_copy") else "offline_save"
        return base, reason
    fingerprint = signature(files)
    if fingerprint is None:
        return base, "incomplete_identity"
    matching = [(profile, approved) for profile, (expected, approved) in enrolled.items()
                if fingerprint == expected]
    devices = sighted_devices(db, digest)
    matches = [profile for profile, approved in matching if not approved.isdisjoint(devices)]
    if len(matches) == 1:
        return f"realm:{matches[0]}", "matched_profile"
    if len(matches) > 1:
        return base, "conflicting_profiles"
    return base, "unapproved_device" if matching else "unmatched_profile"


def write_decision(db, digest, offline_id, key, reason):
    db.execute("UPDATE revisions SET character_key=? WHERE hash=? AND character_key<>?", (key, digest, key))
    db.execute("""
        INSERT INTO revision_identity VALUES (?, ?, ?)
        ON CONFLICT(hash) DO UPDATE SET reason=excluded.reason WHERE reason<>excluded.reason
    """, (digest, offline_id, reason))


def with_enrollment(archive, enrolled, enrollment):
    if enrollment is None:
        return enrolled
    profile, digest, device = enrollment
    snapshot = json.loads(revision_row(archive.db, digest)["snapshot"])
    match = signature(archive.files(digest))
    if not is_transfer(snapshot) or match is None or device not in sighted_devices(archive.db, digest):
        raise ValueError("Enrollment requires a transfer with complete identity seen on the approved device")
    expected, devices = enrolled.get(profile, (match, frozenset()))
    if match != expected:
        raise ValueError("The seed revision does not match the enrolled profile signature")
    return {**enrolled, profile: (expected, devices | {device})}


def write_enrollment(db, existing, enrolled, enrollment):
    profile, digest, device = enrollment
    if profile not in existing:
        db.execute("INSERT INTO realm_profiles (profile, seed_hash, device, signature) VALUES (?, ?, ?, ?)",
                   (profile, digest, device, enrolled[profile][0]))
    elif device not in existing[profile][1]:
        db.execute("INSERT INTO realm_profile_devices (profile, device, seed_hash) VALUES (?, ?, ?)",
                   (profile, device, digest))


def revision_row(db, digest):
    row = db.execute("SELECT snapshot FROM revisions WHERE hash=?", (digest,)).fetchone()
    if row is None:
        raise ValueError("Unknown revision")
    return row


@contextmanager
def transaction(db, *, write):
    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield
    except BaseException:
        db.rollback()
        raise
    else:
        db.commit()


def require_no_cleanup(db):
    if db.execute("SELECT 1 FROM cleanup LIMIT 1").fetchone():
        raise ValueError("Resolve pending cleanup before changing archive identity")


def verified_backup(source, destination):
    fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as current:
        with closing(sqlite3.connect(destination)) as backup:
            current.backup(backup)
            if backup.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Archive backup failed integrity check")


def reindex(archive, *, enrollment=None, source=None, backup=None):
    db = archive.db
    with transaction(db, write=backup is not None):
        old = db.execute("SELECT value FROM settings WHERE key='identity_version'").fetchone()
        if old and old[0] not in READABLE_VERSIONS:
            raise ValueError("Unsupported archive identity version")
        existing = profiles(db)
        enrolled = with_enrollment(archive, existing, enrollment)
        decisions = regroup(archive, enrolled)
        changes = [decision for decision in decisions if decision["from"] != decision["to"]]
        if backup is not None:
            require_no_cleanup(db)
            verified_backup(source, backup)
            if enrollment is not None:
                write_enrollment(db, existing, enrolled, enrollment)
            for row in decisions:
                write_decision(db, row["hash"], row["offline_id"], row["to"], row["reason"])
            db.execute("UPDATE devices SET preview='[]'")
            db.execute("INSERT OR REPLACE INTO settings VALUES ('identity_version', ?)", (VERSION,))
    return {"version": VERSION, "changes": changes}


def regroup(archive, enrolled):
    seen = set()
    decisions = []
    for row in archive.db.execute("SELECT hash, character_key, snapshot FROM revisions ORDER BY rowid"):
        digest = row["hash"]
        snapshot = json.loads(row["snapshot"])
        offline_id = snapshot["observations"]["character_id"]
        prior = offline_id in seen
        files = archive.files(digest) if not prior and is_transfer(snapshot) else None
        key, reason = classify(archive.db, digest, snapshot, files, enrolled, prior)
        decisions.append({"hash": digest, "offline_id": offline_id, "from": row["character_key"],
                          "to": key, "reason": reason})
        seen.add(offline_id)
    return decisions


def override(archive, digest, profile):
    db = archive.db
    with transaction(db, write=True):
        require_no_cleanup(db)
        row = revision_row(db, digest)
        offline_id = json.loads(row["snapshot"])["observations"]["character_id"]
        if profile is not None and profile not in profiles(db):
            raise ValueError("Unknown realm profile")
        key = f"realm:{profile}" if profile else f"game:{offline_id}"
        reason = "manual_attach" if profile else "manual_detach"
        db.execute("INSERT OR REPLACE INTO identity_overrides VALUES (?, ?)", (digest, profile))
        write_decision(db, digest, offline_id, key, reason)
        db.execute("UPDATE devices SET preview='[]'")
