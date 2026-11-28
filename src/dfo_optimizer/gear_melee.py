"""Ordinary PvE melee loadout tradeoffs on one frozen encounter panel."""
from dataclasses import replace
from time import perf_counter

from . import equipment
from .character import apply_request_observations, normalize_character
from .encounter_reference import simulate_trial
from .encounter_request import _scenario, _slot
from .gear import _hash, _limits, _packed, _saved_inputs, _start_full_sp, saved_effect_advisories
from .gear_replay import _selected, _spending, fold_worn_modifiers
from .gear_request import MODIFIERS, prepare_inventory
from .gear_tradeoffs import ENCOUNTER, publish, selected_metrics
from .lifecycle_domain import book_domain, context
from .lifecycle_encounter import EncounterGap, _passive_round
from .physical_encounter import LAW_HASH, PhysicalGap, _fighter, freeze_physical
from .progression_domain import fields, integer, require
from .progression_inputs import resolve_start
from .progression_replay import effective
from .ruleset import _installed_combat_rules, validate_combat_ruleset
from .spellbook import pack_spell
from .spellbook_reference import _state, _tally

REQUEST_FIELDS = {"schema_version", "ruleset_hash", "description", "character", "live_observations",
                  "encounter", "spellbook", "mode", "offers", "budget", "locks", "exclusions",
                  "available_containers", "loadout", "search", "start_full_sp"}
ARMOR_TEMPLATES = {*range(102, 113), 147, 148, 149, 186, 187, 188}
CASTER_AFFIXES = {"castSpeed", "focus", "potency", "pierce"}
TRIAL_FIELDS = ("damage", "spent_sp", "end_hp", "end_sp", "dead", "cleared", "casts",
                "incoming_swings", "incoming_hits", "end_us", "draws")


class _ReplayStopped(Exception):
    pass


def cancel_token():
    from ._gear_melee import CancelToken
    return CancelToken()


def _panel(raw):
    control = fields(raw, {"seeds", "scenario", "environment", "evidence", "at"}, "ordinary melee encounter")
    require(control.get("at", "terminal") == "terminal", "ordinary melee gear requires a terminal encounter")
    seeds = control.get("seeds")
    require(isinstance(seeds, list) and 1 <= len(seeds) <= 65536, "encounter requires a finite seed panel")
    normalized = [integer(v, "encounter seed", 0, 2**32-1) for v in seeds]
    require(len(set(normalized)) == len(normalized), "encounter seeds must be distinct")
    scene = control.get("scenario")
    require(isinstance(scene, dict), "ordinary melee scenario must be an object")
    physical = scene.get("physical")
    require(isinstance(physical, dict) and physical.get("fallback") is False,
            "ordinary melee Gear requires physical enemies and disabled melee fallback")
    incoming = scene.get("incoming")
    require(isinstance(incoming, list) and incoming and
            all(isinstance(event, dict) and event.get("kind") == "melee" for event in incoming),
            "ordinary melee Gear requires unresolved incoming melee attacks")
    require(not any(scene.get(key) for key in ("rooms", "recovery", "tape")),
            "ordinary melee Gear uses one fight with the declared seed panel")
    require(control.get("environment") in (None, "daylight", "darkness"), "unknown encounter environment")
    return scene, physical, normalized


def _actor(character, scene, physical, rules, environment, sp_basis):
    require(character.get("ruleset_hash", rules["content_hash"]) == rules["content_hash"],
            "Character ruleset differs from the encounter")
    state, _ = resolve_start({"type": "current_character", "character": character}, rules=rules)
    if sp_basis and sp_basis["source"] != "explicit_current":
        state = {**state, "sp": sp_basis["value"], "max_sp": sp_basis["value"]}
    gaps = [issue for issue in character.get("unknown_mechanics", ()) if not issue.startswith("active_effect:")]
    for key in ("hp", "max_hp", "sp", "max_sp", "fatigue", "attributes", "skills", "mastered", "level", "race_id", "career"):
        if state.get(key) is None:
            gaps.append(f"missing observed encounter {key}")
    if state["sp"] is not None and state["max_sp"] is not None and state["sp"] > state["max_sp"]:
        gaps.append("observed SP exceeds capacity")
    if state["hp"] is not None and (state["hp"] <= 0 or state["max_hp"] is not None and state["hp"] > state["max_hp"]):
        gaps.append("starting HP must be positive and within observed capacity")
    if state["arcane_path"] not in (None, -1) or state["martial_path"] not in (None, -1):
        gaps.append("active specialization requires separate melee checkpoint evidence")
    if not state.get("has_spellbook"):
        gaps.append("observed spellbook is required")
    if gaps:
        raise EncounterGap(", ".join(gaps))
    enemies = scene.get("enemies")
    require(isinstance(enemies, list) and enemies and isinstance(enemies[0], dict),
            "ordinary melee requires at least one target")
    from .spell_request import SpellTarget
    target = {k: v for k, v in enemies[0].items() if k in SpellTarget.__dataclass_fields__}
    caster = context(state, target)
    plain_actor = {"caster": caster, **{k: state[k] for k in ("hp", "max_hp", "max_sp")}}
    scenario = _scenario(scene, plain_actor, gaps, [], [])
    _passive_round(state["career"], scenario, environment)
    if any(enemy["wards"].get("reflect_chance") for enemy in scenario["enemies"]):
        gaps.append("reflected spells require observed player spell defenses")
    if gaps:
        raise EncounterGap(", ".join(gaps))
    mastered = set(state["mastered"])
    body = {"level": state["level"], "race_id": state["race_id"], "career": state["career"],
            "fatigue": state["fatigue"], "attributes": state["attributes"],
            "skills": [effective(v if i in mastered else min(v, 100)) for i, v in enumerate(state["skills"])],
            "weapon": None, "armor": [], "evidence": "Observed permanent player state and physical Gear copies"}
    scenario["physical"] = freeze_physical(body, physical, len(enemies))
    for fighter, enemy in zip(scenario["physical"]["actors"][1:], scenario["enemies"], strict=True):
        require((fighter["level"], fighter["stats"][2]) == (enemy["level"], enemy["willpower"]),
                "Physical and spell target level and Willpower must agree")
    return state, body, scenario


def _book(raw, state):
    book = fields(raw.get("spellbook", {}), {"mode", "policies"}, "learned spellbook")
    try:
        names, recipes, policies, _, omitted = book_domain(book, state, [])
    except ValueError as exc:
        if str(exc) != "unknown spell in casting policy":
            raise
        raise ValueError("Unknown spell in casting policy. Use automatic learned spells or specify "
                         "a verified spell from this character's spellbook.") from exc
    supported = {name: recipe for name, (_, recipe) in zip(names, recipes, strict=True)
                 if recipe["range_type"] in (1, 2)}
    usable = [policy for policy in policies if all(k in supported for k in policy)]
    gaps = [f"unresolved learned spell {key}" for key in omitted]
    gaps.extend(f"unsupported policy {' / '.join(p)}" for p in policies if p not in usable)
    if not usable:
        raise EncounterGap("; ".join(["No supported learned spell policy for this character", *gaps]))
    names = list(supported)
    return supported, names, usable, gaps


def _armor(option):
    item = option.item
    if option.legendary or any(item.get(k) for k in ("enchantments", "artifact", "sockets", "sigil", "setId")):
        raise PhysicalGap("unresolved physical equipment effect")
    for line in item.get("affixes", []):
        param = line.get("param")
        allowed = (line["id"] in CASTER_AFFIXES or line["id"] == "skill" and param == 22
                   or line["id"] == "stat" and param == "speed")
        if not allowed or line.get("gem") is not None:
            raise PhysicalGap("unresolved affix for ordinary melee Gear")
    if item.get("magic") and not item.get("affixes"):
        raise PhysicalGap("unresolved magic equipment effect")
    if item["templateIndex"] not in ARMOR_TEMPLATES:
        if item.get("group") == "Armor" or any(pos == 26 for pos, _ in option.placements):
            raise PhysicalGap("armor template outside the verified melee model")
        return None
    # Reviewed ordinary caster affixes have no armor-equation contribution.
    return {k: v for k, v in item.items() if k not in ("magic", "affixes")}


def _armors(domain, body, physical):
    packed, modeled, unsupported = {}, [], dict(domain.unsupported)
    for option in domain.items:
        try:
            armor = _armor(option)
            if armor is not None:
                actor = _fighter({**body, "armor": [armor]}, True, physical["frame_us"])
                packed[option.identity] = next((i, row) for i, row in enumerate(actor["armor"]) if row[0])
            modeled.append(option)
        except (PhysicalGap, ValueError) as exc:
            unsupported[option.identity] = (str(exc),)
    return replace(domain, items=tuple(modeled), unsupported=unsupported), packed


def _inventory(raw, character, mode, fixed):
    request = {**raw, "character": character, "mode": mode}
    if fixed:
        entries = character["gear"]["items"]
        current = {row["item"]["equipSlot"]: row["instance_id"] for row in entries
                   if row["item"].get("equipSlot") is not None}
        slots = {key: value for key, value in equipment.equipment_catalog()["slots"].items() if 0 <= value < 27}
        loadout = raw.get("loadout", {name: current[pos] for name, pos in slots.items() if pos in current})
        request["locks"] = {**dict.fromkeys(slots), **loadout}
        require(all(request["locks"].get(key) == value for key, value in raw.get("locks", {}).items()),
                "fixed loadout conflicts with requested locks")
    else:
        require("loadout" not in raw, "use gear evaluate for a fixed loadout")
    domain = prepare_inventory(request, require_attributed_quotes=(mode == "owned_plus_budget"))
    if domain.uncertain_worn or domain.worn_int:
        raise EncounterGap("observed worn equipment may change SP at encounter entry")
    return domain


def _replay(native, domain, armor_data, physical, body, scenario, book, policy, seeds, empty, poll):
    layout = _selected(native, domain)
    names = {pos: name for name, pos in domain.slots.items()}
    slots = dict.fromkeys(names.values())
    occupancy = slots.copy()
    for pos, option in layout.items():
        slots[names[pos]] = option.identity
        mask = dict(option.placements)[pos]
        if mask & empty:
            raise RuntimeError("Melee finalist occupies a locked empty slot")
        for index, name in names.items():
            if mask & (1 << index):
                occupancy[name] = option.identity
    ctx, _ = fold_worn_modifiers(((option.legendary, dict(zip(MODIFIERS, option.modifiers, strict=True)))
                                 for option in layout.values()), scenario["caster"])
    attrs = list(body["attributes"])
    attrs[6] = ctx["speed"]
    actor = {**body, "attributes": attrs, "armor": [_armor(opt) for opt in layout.values()
                                                    if opt.identity in armor_data]}
    scene = {**scenario, "caster": ctx, "physical": freeze_physical(actor, physical, len(scenario["enemies"]))}
    spells = []
    for name in policy:
        recipe = book[name]
        cost, _, _ = _tally(_state(ctx), pack_spell(recipe))
        spells.append({"effects": [_slot(e, [])[0] for e in recipe["effects"]],
                       "range_type": recipe["range_type"], "element": recipe["element"],
                       "cost_sp": cost, "climb": ctx["climb"]})
    rules = [{"spell": i} for i in range(len(spells))]
    trials = [simulate_trial(scene, spells, rules, seed, poll=poll) for seed in seeds]
    poll()
    witnesses = [[trial[k] for k in TRIAL_FIELDS] for trial in trials]
    if witnesses != native["trials"]:
        raise RuntimeError("Native melee finalist differs from independent encounter replay")
    spend = _spending(layout, domain)
    damage = sum(t["damage"] for t in trials)
    sp = sum(t["spent_sp"] for t in trials)
    hp = sum(t["end_hp"] for t in trials if not t["dead"])
    alive = sum(not t["dead"] for t in trials)
    gold = spend["total_cost"].get("gold", 0)
    if (damage, sp, hp, alive, gold) != native["components"]:
        raise RuntimeError("Native melee frontier coordinates differ from independent replay")
    count = len(trials)
    metrics = {"dps": damage * 1_000_000 / (count * scene["horizon_us"]),
               "survived_trials": alive, "trials": count, "survival_rate": alive / count,
               "mean_ending_hp": hp / count, "mean_sp_spent": sp / count,
               "damage_per_sp": damage / sp if sp else None, "gear_gold": gold}
    return {"loadout": slots, "occupancy": occupancy, "metrics": metrics, "casting_policy": policy,
            "changed_slots": {names[pos]: {"from": domain.current.get(pos), "to": slots[names[pos]]}
                              for pos in names if domain.current.get(pos) != slots[names[pos]]},
            "items": [{"instance_id": opt.identity, "item": dict(opt.item), "source": opt.source,
                       "owned": opt.owned, "container": opt.container} for opt in layout.values()],
            "validated": True, "trials_hash": _hash(witnesses), **spend}


def _run(raw, character, base, rules, mode, axes, limits, cancel, fixed, start):
    from . import _gear_melee
    scene, physical, seeds = _panel(raw["encounter"])
    state, body, scenario = _actor(character, scene, physical, rules, raw["encounter"].get("environment"),
                                   base.get("sp_basis"))
    book, names, policies, gaps = _book(raw, state)
    cap = raw.get("budget", {}).get("gold", 0)
    if mode == "owned_plus_budget" and state["gold"] is not None and cap > state["gold"]:
        raise ValueError("gold budget exceeds character's available gold")
    domain = _inventory(raw, character, mode, fixed)
    domain, armor_data = _armors(domain, body, physical)
    locked_gaps = {key: domain.unsupported[key] for _, key in domain.locks if key in domain.unsupported}
    if locked_gaps:
        raise EncounterGap("; ".join(f"{key}: {', '.join(issues)}" for key, issues in locked_gaps.items()))
    items = [(opt.modifiers, opt.owned, dict(opt.price or ()).get("gold", 0),
              *armor_data.get(opt.identity, (-1, [0]*12))) for opt in domain.items]
    fixed_slots = {name for name, item in raw.get("locks", {}).items() if item is None}
    empty = sum(1 << domain.slots[name] for name in fixed_slots)
    _, slots, _ = _packed(domain)
    native_axes = {metric[0]: i for i, metric in enumerate(ENCOUNTER, 1)}
    deadline = start + limits["wall_seconds"] if limits["wall_seconds"] else None
    # Save part of the same wall budget for the independent replay.
    reserve = min(1.0, limits["wall_seconds"] / 5)
    remaining = max(1e-12, deadline - reserve - perf_counter()) if deadline is not None else 0
    stats = _gear_melee.traverse(scenario, items, slots, [pack_spell(book[key]) for key in names],
                                [[names.index(k) for k in p] for p in policies], seeds,
                                [0, *(native_axes[key] for key in axes)], cancel=cancel, budget=cap, empty=empty,
                                max_nodes=limits["max_nodes"], memory_bytes=limits["memory_bytes"],
                                wall_seconds=remaining)
    saved = {}
    term = stats.pop("termination")
    replay_stop = None
    stats["first_replayed_seconds"] = None

    def poll():
        if cancel is not None and cancel.cancelled():
            raise _ReplayStopped("cancelled")
        if deadline is not None and perf_counter() >= deadline:
            raise _ReplayStopped("time_limit")

    def verify(rows):
        nonlocal replay_stop
        checked = []
        for native in rows:
            key = native["slots"], native["policy"]
            if key not in saved:
                if replay_stop is not None:
                    continue
                try:
                    poll()
                    saved[key] = _replay(native, domain, armor_data, physical, body, scenario, book,
                                         policies[native["policy"]], seeds, empty, poll)
                except _ReplayStopped as stopped:
                    replay_stop = stopped.args[0]
                    continue
                if stats["first_replayed_seconds"] is None:
                    stats["first_replayed_seconds"] = perf_counter() - start
            checked.append(saved[key])
        return checked

    groups = stats.pop("groups")
    baseline = verify(groups[0])
    candidates, tradeoffs = publish({key: verify(group) for key, group in zip(axes, groups[1:], strict=True)},
                                    baseline, sustained=True)
    term = replay_stop or term
    exact = term == "exhausted"
    status = ("cancelled" if term == "cancelled" else
              ("optimal_proven" if exact else "best_found_bounded") if candidates else
              ("infeasible_proven" if exact else "no_feasible_found"))
    return {**base, "status": status, "exact": exact, "termination": term, "counters": stats,
            "candidates": candidates, "tradeoffs": tradeoffs,
            "validation": {"finalists_checked": len(saved)}, "unsupported_mechanics": gaps,
            "filtered": dict(domain.filtered), "unscored_items": dict(domain.unsupported),
            "seed_scope": {"seeds": seeds, "rng": "xorshift32-v1"},
            "result_hash": _hash([base["input_hash"], status, term, candidates, tradeoffs]),
            "elapsed_seconds": perf_counter()-start}


def optimize_melee(request, *, ruleset=None, cancel=None, fixed=False):
    start = perf_counter()
    request = dict(fields(request, REQUEST_FIELDS, "ordinary melee Gear request"))
    start_full = _start_full_sp(request)
    raw = apply_request_observations(request)
    rules = _installed_combat_rules() if ruleset is None else validate_combat_ruleset(ruleset)
    require(raw.get("schema_version", 1) == 1 and raw.get("ruleset_hash", rules["content_hash"]) == rules["content_hash"]
            and rules["equipment_hash"] == equipment.EQUIPMENT_HASH, "Melee Gear request uses a different ruleset")
    mode = raw.get("mode", "owned_only")
    require(mode in ("owned_only", "owned_plus_budget"), "ordinary melee Gear requires physical owned gear or quotes")
    if mode == "owned_plus_budget":
        budget = fields(raw.get("budget"), {"gold"}, "gear budget")
        integer(budget.get("gold"), "gear budget gold", 0, 2**53-1)
    else:
        require(not raw.get("offers") and not raw.get("budget"), "owned-only melee Gear uses owned copies")
    axes = selected_metrics(raw, sustained=True)
    limits = _limits(raw)
    base = {"schema_version": 1, "kind": "gear_melee", "engine": "native-cython-cpp17",
            "source_sha": rules["source_sha"], "ruleset_hash": rules["content_hash"], "physical_law_sha256": LAW_HASH,
            "input_hash": _hash(raw), "mode": mode,
            "proof_scope": "Visited supported physical copies and learned policies on the declared seed panel.",
            "assumptions": ["Ordinary solo PvE melee scenario with authored attack opportunities",
                            "One common finite seed panel; survival is conditional on these trials",
                            "Damage divided by the full encounter horizon, including unfinished fights",
                            "Spell policies use learned recipes and gear prices cover equipment only"]}
    character = normalize_character(raw.get("character"))
    if raw.get("start_full_sp"):
        _, sp_basis = _saved_inputs(character, character["caster"], None, start_full=start_full)
        if sp_basis:
            base = {**base, "sp_basis": sp_basis}
    evidence = raw["encounter"].get("evidence") if isinstance(raw.get("encounter"), dict) else None
    if isinstance(evidence, str) and evidence:
        base = {**base, "assumptions": [*base["assumptions"], evidence]}
    advisories = saved_effect_advisories(character)
    if advisories:
        base = {**base, "advisories": advisories, "assumptions": [*base["assumptions"],
                "Saved active effects are omitted from encounter scoring."]}
    try:
        return _run(raw, character, base, rules, mode, axes, limits, cancel, fixed, start)
    except (EncounterGap, PhysicalGap) as exc:
        candidates, tradeoffs = publish(dict.fromkeys(axes, ()), (), sustained=True)
        return {**base, "status": "unsupported", "termination": "unsupported", "exact": False,
                "counters": {}, "candidates": candidates, "tradeoffs": tradeoffs,
                "unsupported_mechanics": [str(exc)]}
