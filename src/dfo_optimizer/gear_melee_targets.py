"""Build reproducible, authored fights against reviewed melee class NPCs."""
from hashlib import sha256

from .physical_encounter import ordinary_combat, ordinary_foe
from .progression_domain import integer
from .ruleset import SOURCE_SHA


# enemyBasics.js maps these mobile IDs to class indices (mobile ID - 128).
# rriEnemyEquipment.js allows these weapon types for the named classes.
_TARGETS = {
    "143": ("Barbarian", 122, "claymore"),
    "144": ("Warrior", 120, "longsword"),
    "145": ("Knight", 124, "mace"),
}
_SEEDS = tuple(int.from_bytes(sha256(f"dfo-melee-npc-v1/{i}".encode()).digest()[:4], "big")
               for i in range(32))
_HORIZON_US = 15_000_000
_HP_PER_LEVEL = 16


def melee_target_catalog():
    return [{"id": key, "name": name} for key, (name, _, _) in _TARGETS.items()]


def melee_target_encounter(npc_id, level):
    if npc_id not in _TARGETS:
        raise ValueError("Choose a supported melee class NPC")
    level = integer(level, "character level", 1, 255)
    name, template, weapon_name = _TARGETS[npc_id]
    # Use the source HP roll's mean at an assumed career setting, rounded up.
    hp = 10 + (level * (_HP_PER_LEVEL + 1) + 1) // 2
    skill = min(100, level * 5 + 30)
    evidence = (
        f"{name}, level {level}, {hp} HP, combat skills {skill}. 15-second fight starting 1 m apart, "
        "with a swing opportunity at 1 s and every 2 s after that. 32 shared trials. "
        f"Assumes a steel {weapon_name} at 60% condition, no enemy armor, neutral spell defenses, "
        f"base attributes of 50 and a career setting of {_HP_PER_LEVEL} HP per level. "
        "One stationary opponent in darkness. Attack timing represents scheduled melee pressure."
    )
    source = (f"Pinned {SOURCE_SHA}: enemyBasics.js (identity and career index), enemyEntity.js "
              "(level, skill and HP laws), and rriEnemyEquipment.js (permitted weapon family).")
    weapon = {"templateIndex": template, "group": "Weapons", "material": 1,
              "currentCondition": 1440, "maxCondition": 2400}
    foe = {**ordinary_foe(level=level, skill=skill, weapon=weapon), "career_index": int(npc_id) - 128,
           "min_metal": 0, "evidence": source + " Career stats and equipment state are assumed."}
    return {"environment": "darkness", "evidence": evidence, "seeds": list(_SEEDS), "scenario": {
        "id": f"class-npc/{npc_id}/level-{level}", "horizon_us": _HORIZON_US, "evidence": source + " " + evidence,
        "enemies": [{"id": name, "hp": hp, "level": level, "willpower": 50, "x_mm": 1000, "z_mm": 0}],
        "incoming": [{"kind": "melee", "source": 0, "time_us": time,
                      "evidence": "Assumed melee swing opportunity from the selected NPC."}
                     for time in range(1_000_000, _HORIZON_US, 2_000_000)],
        "physical": ordinary_combat([foe], fallback=False, evidence=source),
    }}
