"""Command entry points for the archive writer, reader and operator."""

import argparse
import json
import logging
import os
from pathlib import Path
import re
from shutil import disk_usage
import sqlite3
import time
import tomllib

from .archive import Archive, now_ms, reader
from .identity import VERSION, override, reindex
from .poller import Collector

LOG = logging.getLogger(__name__)
ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")


def configuration(path):
    with Path(path).open("rb") as stream:
        config = tomllib.load(stream)
    devices = config.get("devices", [])
    if not devices or len({device["id"] for device in devices}) != len(devices):
        raise ValueError("Configure at least one device with a unique ID")
    for device in devices:
        if not ID.fullmatch(device["id"]) or type(device.get("prune", False)) is not bool:
            raise ValueError("Invalid device ID or prune flag")
        for key in ("host", "sftp_user", "sftp_key", "probe_user", "probe_key", "known_hosts"):
            if not isinstance(device.get(key), str) or not device[key].strip():
                raise ValueError(f"Expected nonempty device setting {key}")
    return devices


def poll(db_path, config_path):
    from paramiko import SSHException

    from .remote import Remote

    devices = configuration(config_path)
    with Archive(db_path) as archive:
        version = archive.db.execute("SELECT value FROM settings WHERE key='identity_version'").fetchone()
        if version and version[0] != VERSION:
            raise ValueError("Unsupported archive identity version")
        if archive.db.execute("""
            SELECT 1 FROM revisions LEFT JOIN revision_identity USING(hash)
            WHERE revision_identity.hash IS NULL LIMIT 1
        """).fetchone():
            raise ValueError("Preview and apply the archive identity reindex before polling")
        collector = Collector(archive, {d["id"]: d.get("prune", False) for d in devices})
        due = {d["id"]: 0.0 for d in devices}
        while True:
            for device in devices:
                device_id = device["id"]
                if time.monotonic() < due[device_id]:
                    continue
                try:
                    with Remote(device) as remote:
                        collector.scan(device_id, remote)
                except (OSError, EOFError, ValueError, SSHException) as exc:
                    LOG.warning("%s: poll deferred (%s)", device_id, type(exc).__name__)
                    archive.report(device_id, "poll_error")
                    due[device_id] = time.monotonic() + 60
                else:
                    due[device_id] = time.monotonic() + 15
                archive.setting("heartbeat_ms", str(now_ms()))
            time.sleep(1)


def status(db_path):
    with reader(db_path) as db:
        db.row_factory = sqlite3.Row
        devices = [{**dict(row), "preview": json.loads(row["preview"])}
                   for row in db.execute("SELECT * FROM devices ORDER BY id")]
        pending = [dict(row) for row in db.execute("SELECT * FROM cleanup ORDER BY device, holding")]
        count = db.execute("SELECT count(*) FROM revisions").fetchone()[0]
        indexed = db.execute("SELECT 1 FROM sqlite_schema WHERE name='revision_identity'").fetchone()
        identity = [dict(row) for row in db.execute("""
            SELECT hash, character_key, offline_id, reason
            FROM revision_identity JOIN revisions USING(hash) ORDER BY saved_ms, hash
        """)] if indexed else []
    print(json.dumps({"revisions": count, "devices": devices, "pending_cleanup": pending,
                      "identity": identity, "archive_free_bytes": disk_usage(db_path.parent).free}, indent=2))


def healthy(db_path):
    with reader(db_path) as db:
        row = db.execute("SELECT value FROM settings WHERE key='heartbeat_ms'").fetchone()
        return row is not None and 0 <= now_ms() - int(row[0]) <= 120_000


def export(db_path, digest, destination):
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Expected a SHA-256 revision ID")
    with Archive(db_path) as archive:
        files = archive.files(digest)
    destination.mkdir()
    for name, data in files.items():
        with (destination / name).open("xb") as file:
            file.write(data)


def reindex_command(db_path, config_path, args):
    group = (args.profile, args.seed, args.device)
    if any(group) and not (all(group) and ID.fullmatch(args.profile) and ID.fullmatch(args.device)
                           and re.fullmatch(r"[a-f0-9]{64}", args.seed)):
        raise ValueError("Supply a valid profile, seed revision hash and approved device together")
    if args.apply != bool(args.backup):
        raise ValueError("Apply requires --backup with a new file path")
    if args.apply and config_path.exists():
        if any(device.get("prune", False) for device in configuration(config_path)):
            raise ValueError("Disable pruning on all devices before applying the reindex")
    with Archive(db_path, preview=not args.apply) as archive:
        result = reindex(archive, enrollment=group if any(group) else None, source=db_path, backup=args.backup)
    print(json.dumps(result, indent=2))


def main():
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(prog="python -m dfo_save_archive")
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("poll", "status", "health", "mcp", "mcp-health"):
        sub.add_parser(command)
    restore = sub.add_parser("export")
    restore.add_argument("digest")
    restore.add_argument("destination", type=Path)
    regroup = sub.add_parser("reindex")
    regroup.add_argument("--profile")
    regroup.add_argument("--seed")
    regroup.add_argument("--device")
    regroup.add_argument("--apply", action="store_true")
    regroup.add_argument("--backup", type=Path)
    attach = sub.add_parser("attach")
    attach.add_argument("digest")
    attach.add_argument("profile")
    detach = sub.add_parser("detach")
    detach.add_argument("digest")
    args = parser.parse_args()
    db_path = Path(os.environ.get("DFO_ARCHIVE_DB", "/data/archives.sqlite3"))
    config_path = Path(os.environ.get("DFO_ARCHIVE_CONFIG", "/app/config.toml"))
    try:
        match args.command:
            case "poll":
                poll(db_path, config_path)
            case "status":
                status(db_path)
            case "health":
                return 0 if healthy(db_path) else 1
            case "export":
                export(db_path, args.digest, args.destination)
            case "reindex":
                reindex_command(db_path, config_path, args)
            case "attach" | "detach":
                if not re.fullmatch(r"[a-f0-9]{64}", args.digest):
                    raise ValueError("Expected a SHA-256 revision ID")
                with Archive(db_path) as archive:
                    override(archive, args.digest, getattr(args, "profile", None))
            case "mcp":
                from .mcp_server import serve
                serve(db_path)
            case "mcp-health":
                from .mcp_server import mcp_health
                mcp_health(db_path)
    except (ValueError, OSError, sqlite3.Error) as exc:
        LOG.error("%s failed: %s", args.command, exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
