from copy import deepcopy
import json
from pathlib import Path

import pytest

from dfo_optimizer.character import normalize_character
from dfo_optimizer.gear import evaluate_gear, optimize_gear
from dfo_optimizer.gear_melee import cancel_token
from dfo_optimizer.gear_melee_targets import melee_target_catalog, melee_target_encounter


def fixture():
    return json.loads((Path(__file__).parents[1] / 'examples' / 'gear-melee.json').read_text())


@pytest.mark.parametrize("npc", melee_target_catalog(), ids=lambda target: target["name"])
def test_catalog_melee_targets_run_native_search_and_independent_replay(npc):
    request = fixture()
    request["encounter"] = melee_target_encounter(npc["id"], request["character"]["level"])
    result = optimize_gear(request)
    assert result["status"] == "optimal_proven"
    assert result["candidates"] and all(row["validated"] for row in result["candidates"])
    assert result["seed_scope"]["seeds"] == request["encounter"]["seeds"]
    assert request["encounter"]["evidence"] in result["assumptions"]


def test_melee_tradeoffs_use_a_frozen_panel():
    request = fixture()
    result = optimize_gear(request)
    assert result['exact']
    assert result['seed_scope']['seeds'] == request['encounter']['seeds']
    assert result['result_hash'] == optimize_gear(request)['result_hash']
    assert len(result['candidates']) >= 2
    for row in result['candidates']:
        metrics = row['metrics']
        assert row['validated']
        assert metrics['survival_rate'] == pytest.approx(metrics['survived_trials'] / 32)
    assert max(row['metrics']['survival_rate'] for row in result['candidates']) > min(
        row['metrics']['survival_rate'] for row in result['candidates']
    )


def test_melee_full_start_uses_saved_capacity_and_preserves_explicit_overrides():
    request = fixture()
    request["character"].update(maxMagicka=190, magicka=12)
    del request["live_observations"]
    request["start_full_sp"] = True
    snapshot = deepcopy(request)

    result = optimize_gear(request)
    assert result["sp_basis"] == {"source": "saved_maximum", "value": 190}
    assert result["candidates"] and request == snapshot
    explicit = {key: {"value": 190, "source": "Fixture", "observed_at_ms": 1}
                for key in ("current_sp", "max_sp")}
    expected = optimize_gear({**request, "live_observations": explicit})
    assert result["candidates"] == expected["candidates"]
    explicit["current_sp"]["value"] = 12
    lowered = optimize_gear({**request, "live_observations": explicit})
    assert lowered["sp_basis"] == {"source": "explicit_current", "value": 12}

@pytest.mark.parametrize("search", [optimize_gear, evaluate_gear])
def test_melee_uses_observed_resources_with_active_effect_advisories(search):
    request = fixture()
    baseline = search(request)
    request['character']['activeEffects'] = [
        {'kind': 'disease', 'disease': 2, 'incubationOver': True},
        {'kind': 'survival', 'statMods': {'endurance': -5}},
        {'kind': 'ended_effect', 'ended': True},
    ]
    snapshot = deepcopy(request)

    result = search(request)

    assert result['candidates'] and result['candidates'] == baseline['candidates']
    assert result['unsupported_mechanics'] == []
    assert result['advisories'] == [
        'Ignored saved active effect: Yellow Fever.',
        'Ignored saved active effect: survival modifiers (endurance -5).',
    ]
    assert result['input_hash'] != baseline['input_hash']
    assert result['result_hash'] == search(request)['result_hash']
    assert request == snapshot


def test_melee_still_requires_observed_resources_when_active_effects_are_present():
    request = fixture()
    request['character']['activeEffects'] = [{'kind': 'disease', 'disease': 2}]
    del request['live_observations']['current_sp']

    result = optimize_gear(request)

    assert result['status'] == 'unsupported'
    assert 'missing observed encounter sp' in result['unsupported_mechanics'][0]
    assert 'active_effect:' not in result['unsupported_mechanics'][0]
    assert result['advisories'] == ['Ignored saved active effect: Yellow Fever (incubating).']


def test_melee_budget_uses_new_gear_gold():
    request = fixture()
    shield = request['character']['items'].pop()
    request['offers'] = [{
        'instance_id': 'quoted shield', 'item': shield,
        'acquisition': {'owned': False, 'obtainable': True, 'source': 'Test quote', 'price': {'gold': 100}},
    }]
    request['mode'] = 'owned_plus_budget'
    request['search']['secondary_metrics'] += ['gear_gold']
    request['budget'] = {'gold': 99}
    cheap = optimize_gear(request)
    assert all(row['metrics']['gear_gold'] == 0 for row in cheap['candidates'])
    request['budget'] = {'gold': 100}
    affordable = optimize_gear(request)
    assert any(row['metrics']['gear_gold'] == 100 for row in affordable['candidates'])


def test_melee_frontiers_match_all_replayed_fixed_layouts():
    request = fixture()
    request['search']['secondary_metrics'] += ['mean_ending_hp', 'mean_sp_spent']
    snapshot = normalize_character(request['character'])
    ids = [row['instance_id'] for row in snapshot['gear']['items'] if row['item']['templateIndex'] == 112]
    scores = [evaluate_gear({**request, 'loadout': layout})['candidates'][0]['metrics']
              for layout in ({}, *({'LeftHand': key} for key in ids))]

    result = optimize_gear(request)
    assert result['counters']['layouts'] == len(scores)
    assert result['counters']['trials_completed'] == len(scores) * len(request['encounter']['seeds'])
    candidates = {row['id']: row['metrics'] for row in result['candidates']}
    for group in result['tradeoffs']['frontiers']:
        metric = group['metric']['id']
        sign = 1 if group['metric']['direction'] == 'max' else -1
        points = {(row['dps'], sign * row[metric]) for row in scores if row[metric] is not None}
        expected = {p for p in points if not any(p != q and q[0] >= p[0] and q[1] >= p[1] for q in points)}
        actual = {(candidates[key]['dps'], sign * candidates[key][metric]) for key in group['candidate_ids']}
        assert actual == expected


def test_melee_limits_never_publish_incomplete_seed_panels():
    request = fixture()
    request['search']['max_nodes'] = 20
    limited = optimize_gear(request)
    assert limited['termination'] == 'node_limit' and not limited['exact'] and not limited['candidates']

    token = cancel_token()
    token.cancel()
    cancelled = optimize_gear(request, cancel=token)
    assert cancelled['status'] == 'cancelled'
    assert not cancelled['candidates']


def test_melee_reports_unknown_armor_condition_on_lock():
    request = fixture()
    request['character']['items'][-1].pop('maxCondition')
    snapshot = normalize_character(request['character'])
    shield = snapshot['gear']['items'][-1]['instance_id']
    blocked = optimize_gear({**request, 'locks': {'LeftHand': shield}})
    assert blocked['status'] == 'unsupported' and not blocked['exact']
    assert shield in str(blocked['unsupported_mechanics'])
