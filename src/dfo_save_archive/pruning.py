"""Identify redundant local slots using committed archive evidence."""

from collections import defaultdict

from .identity import APPROVED_DEVICES


def _identity(db, device, slot, digest):
    return db.execute(f"""
        SELECT identity.offline_id, revision.saved_ms,
               CASE WHEN identity.reason = 'matched_profile'
                         AND NOT EXISTS (
                             SELECT 1 FROM revision_identity AS other
                             WHERE other.offline_id = identity.offline_id AND other.hash <> identity.hash
                         )
                    THEN profile.profile END AS realm_profile
        FROM sightings AS sighting
        JOIN revisions AS revision ON revision.hash = sighting.hash
        JOIN revision_identity AS identity ON identity.hash = revision.hash
        LEFT JOIN ({APPROVED_DEVICES}) AS profile
               ON revision.character_key = 'realm:' || profile.profile AND profile.device = sighting.device
        WHERE sighting.device = ? AND sighting.slot = ? AND sighting.hash = ?
    """, (device, slot, digest)).fetchone()


def eligible_pair(db, device, candidate):
    target, target_hash, keeper, keeper_hash = candidate
    if target == keeper:
        return False
    left = _identity(db, device, target, target_hash)
    right = _identity(db, device, keeper, keeper_hash)
    if left is None or right is None:
        return False
    if left["offline_id"] == right["offline_id"]:
        return True
    profile = left["realm_profile"]
    return (profile is not None and profile == right["realm_profile"]
            and left["saved_ms"] < right["saved_ms"])


def _older_slots(group):
    newest = max(revision.saved_ms for _, revision in group)
    keepers = [(slot, rev) for slot, rev in group if rev.saved_ms == newest]
    if len({rev.hash for _, rev in keepers}) != 1:
        return
    keeper, retained = min(keepers, key=lambda entry: int(entry[0][4:]))
    for slot, revision in group:
        if slot != keeper:
            yield slot, revision.hash, keeper, retained.hash


def cleanup_candidates(db, device, slots):
    offline = defaultdict(list)
    realm = defaultdict(list)
    for slot, revision in slots.items():
        offline[revision.offline_id].append((slot, revision))
    for group in offline.values():
        if len(group) > 1:
            yield from _older_slots(group)
            continue
        slot, revision = group[0]
        identity = _identity(db, device, slot, revision.hash)
        if identity is not None and identity["realm_profile"] is not None:
            realm[identity["realm_profile"]].append((slot, revision))
    for group in realm.values():
        yield from _older_slots(group)
