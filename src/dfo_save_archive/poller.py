"""Pi-side scan and journaled cleanup, independent of the SSH transport."""

from collections import defaultdict
import json
import logging
from uuid import uuid4

from .archive import LIMITS, SLOT, character_key, fingerprint, read_files, read_slot

LOG = logging.getLogger(__name__)


def cleanup_candidates(slots):
    grouped = defaultdict(list)
    for slot, revision in slots.items():
        grouped[revision.character_key].append((slot, revision))
    for group in grouped.values():
        newest = max(revision.saved_ms for _, revision in group)
        keepers = [(slot, rev) for slot, rev in group if rev.saved_ms == newest]
        if len({rev.hash for _, rev in keepers}) != 1:
            continue
        keeper, retained = min(keepers, key=lambda entry: int(entry[0][4:]))
        for slot, revision in group:
            if slot != keeper:
                yield slot, revision.hash, keeper, retained.hash


def exists(remote, path):
    try:
        remote.lstat(path)
    except FileNotFoundError:
        return False
    return True


class Collector:
    def __init__(self, archive, aliases, pruning):
        self.archive = archive
        self.aliases = aliases
        self.pruning = pruning
        self.previous = {}

    def scan(self, device, remote):
        pending = self.archive.db.execute("SELECT * FROM cleanup WHERE device=?", (device,)).fetchall()
        if self.pruning[device]:
            for row in pending:
                self.finish(remote, row)
        slots = {}
        observed = {}
        incomplete = False
        for slot in sorted(remote.listdir(".")):
            if not SLOT.fullmatch(slot):
                continue
            try:
                revision = read_slot(remote, slot, self.aliases)
            except (OSError, ValueError):
                incomplete = True
                LOG.warning("%s: deferred an unreadable or incomplete slot %s", device, slot)
                continue
            observed[slot] = revision.hash
            if self.previous.get(device, {}).get(slot) != revision.hash:
                incomplete = True
                continue
            if not self.archive.archived_at_slot(device, slot, revision.hash):
                if not self.archive.completed_overwrite(device, slot, revision):
                    incomplete = True
                    continue
                self.archive.save(device, slot, revision)
            slots[slot] = revision
        self.previous[device] = observed
        preview = [] if incomplete else list(cleanup_candidates(slots))
        outstanding = self.archive.db.execute("SELECT 1 FROM cleanup WHERE device=?", (device,)).fetchone()
        status = "pending_cleanup" if outstanding else "settling" if incomplete else "ready"
        self.archive.report(device, status, preview, scanned=True)
        if outstanding or not self.pruning[device] or not preview or not remote.closed():
            return
        for candidate in preview:
            if not self.begin(device, remote, candidate):
                break

    def begin(self, device, remote, candidate):
        target, target_hash, keeper, keeper_hash = candidate
        for slot, digest in ((target, target_hash), (keeper, keeper_hash)):
            self.archive.files(digest)
            if fingerprint(read_files(remote, slot)) != digest:
                return False
        if not remote.closed():
            return False
        holding = f".dfo-hold-{uuid4().hex}"
        with self.archive.db:
            self.archive.db.execute("INSERT INTO cleanup VALUES (?, ?, ?, ?, ?, ?, 0)",
                                    (device, holding, *candidate))
        remote.mkdir(holding)
        remote.rename(target, f"{holding}/{target}")
        row = self.archive.db.execute("SELECT * FROM cleanup WHERE holding=?", (holding,)).fetchone()
        return self.finish(remote, row)

    def finish(self, remote, row):
        holding, target = row["holding"], row["target"]
        moved_slot = f"{holding}/{target}"
        if not exists(remote, moved_slot):
            if exists(remote, holding):
                remote.rmdir(holding)
            self.clear(row)
            return True
        if not remote.closed():
            return False
        original = self.archive.files(row["target_hash"])
        self.archive.files(row["keeper_hash"])
        try:
            moved = read_files(remote, moved_slot, partial=bool(row["purging"]))
            matches = (all(original.get(name) == data for name, data in moved.items())
                       if row["purging"] else moved == original)
            keeper_ok = fingerprint(read_files(remote, row["keeper"])) == row["keeper_hash"]
        except (OSError, ValueError):
            matches = keeper_ok = False
        if not remote.closed():
            return False
        if not (matches and keeper_ok) or exists(remote, target):
            return False
        with self.archive.db:
            self.archive.db.execute("UPDATE cleanup SET purging=1 WHERE device=? AND holding=?",
                                    (row["device"], holding))
        for name, contents in moved.items():
            if remote.read(f"{moved_slot}/{name}", LIMITS[name]) != contents:
                return False
            remote.remove(f"{moved_slot}/{name}")
        remote.rmdir(moved_slot)
        remote.rmdir(holding)
        self.clear(row)
        return True

    def clear(self, row):
        with self.archive.db:
            self.archive.db.execute("DELETE FROM cleanup WHERE device=? AND holding=?",
                                    (row["device"], row["holding"]))

    def bind_aliases(self):
        """Apply operator changes to the archive and invalidate previous previews."""
        old = self.archive.db.execute("SELECT value FROM settings WHERE key='realm_aliases'").fetchone()
        if old and json.loads(old[0]) == self.aliases:
            return
        if self.archive.db.execute("SELECT 1 FROM cleanup LIMIT 1").fetchone():
            raise ValueError("Resolve pending cleanup before changing realm aliases")
        with self.archive.db:
            for digest, value in self.archive.db.execute("SELECT hash, snapshot FROM revisions"):
                key = character_key(json.loads(value), self.aliases)
                self.archive.db.execute("UPDATE revisions SET character_key=? WHERE hash=?", (key, digest))
            self.archive.db.execute("UPDATE devices SET preview='[]'")
            self.archive.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)",
                                    ("realm_aliases", json.dumps(self.aliases, sort_keys=True)))
