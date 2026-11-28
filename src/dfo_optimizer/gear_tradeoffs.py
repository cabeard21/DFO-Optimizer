"""Shared metric definitions and publication for Gear tradeoff searches."""
from hashlib import sha256
import json

from .gear_request import mapping


DIRECT_DPS = ("dps", "Expected DPS per recast cycle", "HP/s", "max")
ENCOUNTER_DPS = ("dps", "Mean encounter DPS", "HP/s", "max")
DAMAGE_PER_SP = ("damage_per_sp", "Damage per SP", "HP/SP", "max")
GOLD = ("gear_gold", "New equipment gold", "gold", "min")
DIRECT = (
    DAMAGE_PER_SP,
    ("cost_sp", "SP per cast", "SP", "min"),
    ("remaining_sp", "Guaranteed SP after cast", "SP", "max"),
    GOLD,
)
ENCOUNTER = (
    ("survival_rate", "Survival rate", "%", "max"),
    ("mean_ending_hp", "Mean ending HP", "HP", "max"),
    DAMAGE_PER_SP,
    ("mean_sp_spent", "Mean SP spent per fight", "SP", "min"),
    GOLD,
)


def _definition(metric):
    return dict(zip(("id", "label", "unit", "direction"), metric, strict=True))


def definitions(*, sustained=False):
    return [_definition(metric) for metric in (ENCOUNTER if sustained else DIRECT)]


def selected_metrics(request, *, sustained=False):
    search = mapping(request.get("search", {}), "gear search")
    if "secondary_metrics" not in search:
        return ("survival_rate",) if sustained else ()
    raw = search["secondary_metrics"]
    allowed = {metric["id"] for metric in definitions(sustained=sustained)}
    if request.get("mode", "owned_only") != "owned_plus_budget":
        allowed.remove("gear_gold")
    if not isinstance(raw, list) or not raw or any(type(key) is not str or key not in allowed for key in raw):
        raise ValueError("search.secondary_metrics must list available Gear metric IDs")
    if len(raw) != len(set(raw)):
        raise ValueError("search.secondary_metrics must contain distinct Gear metric IDs")
    return tuple(raw)


def is_sustained(request):
    encounter = request.get("encounter")
    return isinstance(encounter, dict) and "seeds" in encounter


def _candidate_id(row):
    selection = [row["loadout"], row.get("spell"), row.get("casting_policy")]
    canonical = json.dumps(selection, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(canonical.encode()).hexdigest()


def publish(groups, baseline_rows, *, sustained=False):
    """Publish unique witnesses and a stable list of point IDs per axis."""
    by_id = {}
    metrics = {metric["id"]: metric for metric in definitions(sustained=sustained)}

    def retain(row):
        key = row["id"] if "id" in row else _candidate_id(row)
        if key not in by_id:
            by_id[key] = {**row, "id": key}
        return key

    baseline = max(baseline_rows, key=lambda row: row["metrics"]["dps"], default=None)
    baseline_id = retain(baseline) if baseline is not None else None
    frontiers = []
    for key, rows in groups.items():
        sign = 1 if metrics[key]["direction"] == "min" else -1
        ordered = sorted(rows, key=lambda row: (-row["metrics"]["dps"], sign * row["metrics"][key]))
        frontiers.append({"metric": metrics[key], "candidate_ids": [retain(row) for row in ordered]})
    return list(by_id.values()), {
        "version": 1, "baseline_id": baseline_id, "frontiers": frontiers,
        "primary": _definition(ENCOUNTER_DPS if sustained else DIRECT_DPS),
    }
