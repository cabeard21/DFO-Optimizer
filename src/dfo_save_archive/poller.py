"""Pi-side scan and journaled cleanup, independent of the SSH transport."""

import logging
from uuid import uuid4

from .archive import LIMITS, SLOT, fingerprint, read_files, read_slot
from .identity import transaction
from .pruning import cleanup_candidates, eligible_pair

LOG = logging.getLogger(__name__)


def exists(remote, path):
    try:
        remote.lstat(path)
    except FileNotFoundError:
        return False
    return True


class Collector:
    def __init__(self, archive, pruning):
        self.archive = archive
        self.pruning = pruning
        self.previous = {}

    def scan(self, device, remote):
        pending = self.archive.db.execute("SELECT * FROM cleanup WHERE device=?", (device,)).fetchall()
        if self.pruning[device]:
            for row in pending:
                self.finish(remote, row)
        slots = {}
        new_sightings = []
        observed = {}
        incomplete = False
        for slot in sorted(remote.listdir(".")):
            if not SLOT.fullmatch(slot):
                continue
            try:
                revision = read_slot(remote, slot)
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
                new_sightings.append((slot, revision))
            slots[slot] = revision
        # If several revisions of one offline ID first arrive together, classify the oldest first.
        for slot, revision in sorted(new_sightings, key=lambda entry: (entry[1].saved_ms, int(entry[0][4:]))):
            self.archive.save(device, slot, revision)
        self.previous[device] = observed
        preview = [] if incomplete else list(cleanup_candidates(self.archive.db, device, slots))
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
        db = self.archive.db
        with transaction(db, write=True):
            if db.execute("SELECT 1 FROM cleanup WHERE device=?", (device,)).fetchone():
                return False
            if not eligible_pair(db, device, candidate):
                return False
            db.execute("INSERT INTO cleanup VALUES (?, ?, ?, ?, ?, ?, 0)", (device, holding, *candidate))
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
        candidate = (target, row["target_hash"], row["keeper"], row["keeper_hash"])
        if not eligible_pair(self.archive.db, row["device"], candidate):
            return False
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
