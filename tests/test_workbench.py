"""Exercise the actual loopback HTTP transport and the public service boundary."""
from http.client import HTTPConnection
import json
from pathlib import Path
from threading import Thread
from time import monotonic, sleep

import pytest

from dfo_optimizer.workbench import create_server


@pytest.fixture
def site(tmp_path):
    with create_server(library_dir=tmp_path / "library") as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def call(site, path, body=None, *, headers=None):
    client = HTTPConnection(*site.server_address, timeout=10)
    if body is not None and not isinstance(body, bytes):
        body = json.dumps(body).encode()
    client.request("GET" if body is None else "POST", path, body,
                   {"Content-Type":"application/json", **(headers or {})})
    reply = client.getresponse()
    data = reply.read()
    client.close()
    return reply.status, json.loads(data) if "json" in (reply.getheader("Content-Type") or "") else data


def finish(site, job_id, predicate=None):
    until = monotonic()+15
    while monotonic()<until:
        code, result = call(site,"/api/jobs/"+job_id)
        assert code == 200
        ready = predicate(result) if predicate else result["state"] in {"completed","cancelled","failed"}
        if ready:
            return result
        sleep(.005)
    pytest.fail("Job timed out")


def test_firmament_profile_replace_and_conflict(site):
    from dfo_optimizer.character import import_character

    save = Path(__file__).parent / "fixtures" / "character" / "export.zip"
    first = import_character(save, slot=0)
    second = import_character(save, slot=1)
    upload = call(site, "/api/import/character", first)[1]["upload_id"]
    code, profile = call(site, "/api/firmament/profile",
                         {"character_upload": upload, "stars": 2, "craft": 0})
    assert code == 200
    selector = {"id": profile["id"], "revision": profile["revision"]}
    tree = {"start": "mg.start", "keys": []}
    assert call(site, "/api/firmament/profile", {**selector, "tree": tree})[0] == 200
    assert call(site, "/api/firmament/profile", {**selector, "stars": 4})[0] == 409
    upload = call(site, "/api/import/character", second)[1]["upload_id"]
    selector["revision"] += 1
    assert call(site, "/api/firmament/profile", {**selector, "character_upload": upload})[0] == 200
    with create_server(library_dir=site.library.file.parent) as reopened:
        found = reopened.firmament_profiles.item(profile["id"])
        assert found["tree"] == tree
        assert found["character_hash"] == second["snapshot_hash"]


def test_firmament_job_freezes_profile_and_rejects_stale_adoption(site, monkeypatch):
    from dfo_optimizer.character import import_character

    character = import_character(Path(__file__).parent / "fixtures" / "character" / "export.zip", slot=0)
    upload = call(site, "/api/import/character", character)[1]["upload_id"]
    _, profile = call(site, "/api/firmament/profile", {"character_upload": upload, "stars": 2, "craft": 0})
    selector = {"id": profile["id"], "revision": profile["revision"]}
    tree = {"start": "mg.start", "keys": []}
    monkeypatch.setattr("dfo_optimizer.workbench_jobs.search_token", lambda *_: None)
    monkeypatch.setattr("dfo_optimizer.workbench_jobs.execute",
                        lambda *_: {"termination": "exhausted", "candidates": [{"tree": tree}]})
    body = {"action": "firmament optimize", "firmament_profile": selector}
    code, queued = call(site, "/api/jobs", body)
    assert code == 202
    job = finish(site, queued["id"])
    assert job["state"] == "completed"
    assert job["request"]["character"]["snapshot_hash"] == character["snapshot_hash"]
    assert job["request"]["stars"] == 2
    adopted = {**selector, "job_id": job["id"], "candidate_index": 0}
    assert call(site, "/api/firmament/adopt", adopted)[1]["tree"] == tree
    assert call(site, "/api/firmament/adopt", adopted)[0] == 409
    selector["revision"] += 1
    forged = {"action": "firmament optimize", "request": {"character": character,
              "profile_id": selector["id"], "revision": selector["revision"], "stars": 2, "craft": 0,
              "tree": {"start": None, "keys": []}}}
    code, queued = call(site, "/api/jobs", forged)
    assert code == 202
    assert finish(site, queued["id"])["state"] == "completed"
    assert call(site, "/api/firmament/adopt",
                {**selector, "job_id": queued["id"], "candidate_index": 0})[0] == 400
    gear = {"action": "gear optimize", "firmament_profile": selector,
            "request": {"character": character, "save_assumptions": True}}
    code, queued = call(site, "/api/jobs", gear)
    assert code == 202
    assert queued["request"]["firmament_projection"]["tree"] == tree
    gear["request"]["character"] = {"snapshot_hash": "different"}
    assert call(site, "/api/jobs", gear)[0] == 400


def request_fixture(name):
    return json.loads((Path(__file__).parents[1] / "examples" / (name + ".json")).read_bytes())


def test_melee_npc_catalog_builds_a_reproducible_one_opponent_encounter(site):
    _, meta = call(site, "/api/meta")
    targets = {target["id"]: target["name"] for target in meta["catalog"]["gear_melee_targets"]}
    assert targets == {"143": "Barbarian", "144": "Warrior", "145": "Knight"}
    endpoint = "/api/gear/melee-target?npc=144&level=10"
    status, encounter = call(site, endpoint)
    assert status == 200 and call(site, endpoint) == (200, encounter)
    assert len(encounter["seeds"]) == len(set(encounter["seeds"])) == 32
    scene = encounter["scenario"]
    target, = scene["enemies"]
    physical, = scene["physical"]["enemies"]
    assert target["id"] == "Warrior" and target["level"] == physical["level"] == 10
    assert target["hp"] == 95 and physical["skills"] == [80] * 35
    assert scene["horizon_us"] == 15_000_000 and target["x_mm"] == 1_000
    assert [s["time_us"] for s in scene["incoming"]] == list(range(1_000_000, 15_000_000, 2_000_000))
    assert call(site, "/api/gear/melee-target?npc=143&level=10")[1]["seeds"] == encounter["seeds"]
    assert call(site, "/api/gear/melee-target?npc=0&level=10")[0] == 400
    assert call(site, "/api/gear/melee-target?npc=144&level=0")[0] == 400


def test_service_exports_and_reopened_archive(site):
    from dfo_optimizer.gear import optimize_gear
    _, meta = call(site, "/api/meta")
    assert "examples" not in meta and "discovery_presets" not in meta
    assert call(site, "/api/examples/gear-budget")[0] == 404
    assert call(site, "/api/jobs", {"action":"gear optimize","source":{"example":"gear-budget"}})[0] == 400
    request = request_fixture("gear-budget")
    code, job = call(site, "/api/jobs", {"action":"gear optimize","request":request, "mode":"request"})
    assert code == 202
    done = finish(site,job["id"])
    assert done["state"] == "completed", done["error"]
    assert done["result"]["result_hash"] == optimize_gear(request)["result_hash"]
    assert call(site, "/api/jobs/"+job["id"]+"/export")[1] == done["result"]
    _, archive = call(site, "/api/jobs/"+job["id"]+"/export?archive=1")
    assert archive["request"] == request and archive["result"] == done["result"]
    assert call(site, "/api/import/archive", archive)[1]["value"] == archive
    archive["action"] = "class optimize"
    assert call(site, "/api/import/archive", archive)[0] == 400


def test_gear_tradeoff_job_uses_one_admitted_search(site):
    request = request_fixture("gear-budget")
    request["search"]["secondary_metrics"] = ["damage_per_sp", "gear_gold"]
    request["marginals"] = False
    code, job = call(site, "/api/jobs", {"action": "gear optimize", "request": request, "mode": "request"})
    assert code == 202
    done = finish(site, job["id"])
    assert done["state"] == "completed", done["error"]
    assert done["progress"]["preview_runs"] == done["progress"]["preview_nodes"] == 0
    assert done["request"] == request
    assert len(done["result"]["tradeoffs"]["frontiers"]) == 2


def test_class_export_and_real_zip_import(site):
    req = request_fixture("max-intelligence")
    _, job = call(site,"/api/jobs",{"action":"class optimize","request":req})
    final = finish(site,job["id"])
    candidate = final["result"]["candidates"][0]
    _, doc = call(site,"/api/jobs/"+job["id"]+"/export?class_id="+candidate["class_id"])
    assert doc == candidate["class_doc"]
    assert call(site,"/api/import/class",doc)[1]["value"]["create_legal"]
    blob = (Path(__file__).parent/"fixtures/character/export.zip").read_bytes()
    slots = call(site, "/api/import/slots", blob)[1]["value"]
    _, selected = call(site, "/api/import/character?slot="+str(slots[0]["slot"]), blob)
    assert selected["value"]["kind"] == "character"
    assert selected["value"]["schema_version"] == 2


def test_export_of_selected_lifecycle_family(site):
    _, meta = call(site, "/api/meta")
    _, job = call(site, "/api/jobs", {"action":"build optimize", "request":request_fixture("build-lifecycle")})
    result = finish(site, job["id"])["result"]
    selected = result["candidates"][0]["family"]
    from urllib.parse import urlencode
    url = "/api/jobs/"+job["id"]+"/export?"
    status, document = call(site, url+urlencode({"family":selected}))
    assert status == 200 and document == meta["catalog"]["caster_classes"]["m1-breton-caster"]
    assert call(site, url+"family=unknown")[0] == 400
    assert call(site, url+"family=unknown&index=0")[0] == 400
    _, saved = call(site,"/api/library/item",{"job_id":job["id"],"label":"Paired casters"})
    saved_url = "/api/library/export?"+urlencode({"id":saved["items"][0]["id"],"family":selected})
    assert call(site,saved_url) == (200,document)


def test_discovery_incumbent_uses_one_budget(site, monkeypatch):
    from threading import Event
    from dfo_optimizer import workbench_jobs
    from dfo_optimizer.discovery_presets import discovery_preset

    request = discovery_preset("early")
    released = Event()
    calls = []
    def execute(action, frozen, token, *, on_incumbent):
        calls.append(frozen)
        checked = {"kind":"lifecycle", "status":"best_found_bounded", "candidates":[{"validated":True}]}
        on_incumbent(checked)
        assert released.wait(5)
        return {**checked, "status":"cancelled" if token.cancelled() else "best_found_bounded"}

    monkeypatch.setattr(workbench_jobs,"execute",execute)
    try:
        _, job = call(site, "/api/jobs", {"action":"build optimize","request":request})
        partial = finish(site, job["id"], lambda r: r["incumbent"] is not None)
        assert partial["incumbent_request"] == request
        assert partial["progress"]["preview_nodes"] == partial["progress"]["preview_runs"] == 0
        call(site, "/api/jobs/"+job["id"]+"/cancel", {})
    finally:
        released.set()
    done = finish(site, job["id"])
    assert calls == [request] and done["state"] == "cancelled" and done["result"]["candidates"]


def test_upload_and_archive_preserve_exact_json_values(site):
    from dfo_optimizer.workbench_jobs import digest
    raw = b'{"large":9007199254740993,"weight":1.0}'
    _, uploaded = call(site, "/api/import/request", raw)
    identifier = uploaded["upload_id"]
    _, frozen = call(site, "/api/uploads/" + identifier)
    assert frozen["large"] == 9_007_199_254_740_993 and type(frozen["weight"]) is float
    _, job = call(site, "/api/jobs", {"action":"class validate","source":{"upload":identifier}})
    assert type(job["request"]["weight"]) is float and job["request_hash"] == digest(frozen)
    _, plan = call(site, "/api/jobs", {"action":"progression plan","request":request_fixture("progression-tradeoffs")})
    result = finish(site, plan["id"])["result"]
    _, archive = call(site, "/api/jobs/"+plan["id"]+"/export?archive=1")
    _, stored = call(site, "/api/library/item", {"job_id":plan["id"],"label":"First plan"})
    saved_id = stored["items"][0]["id"]
    assert call(site, "/api/library/export?id="+saved_id)[1] == result
    _, replay = call(site, "/api/jobs", {"action":"progression replay","source":{"library_result":saved_id}})
    assert finish(site, replay["id"])["result"]["valid"]
    # Both checks detect mixed identities even if the outer container checksum
    # is recomputed by an archive writer.
    for patch in ({"request_hash":"wrong"}, {"result":{**result,"ruleset_hash":"old"}}):
        mixed = {k:v for k,v in {**archive,**patch}.items() if k != "archive_sha256"}
        assert call(site, "/api/import/archive", {**mixed,"archive_sha256":digest(mixed)})[0] == 400


def test_path_isolation_and_ruleset_mismatch(site):
    code, error = call(site, "/api/jobs", {"action":"progression plan","request":{"start":{"character_file":"local.json"}}})
    assert code == 400 and "upload" in error["error"].lower()
    code, err = call(site, "/api/jobs", {"action":"gear optimize","request":{},"ruleset_hash":"old"})
    assert code == 409 and "ruleset" in err["error"].lower()
    assert call(site, "/api/meta", headers={"Host":"unrelated.invalid"})[0] == 403
    assert call(site, "/api/jobs", {},headers={"Origin":"https://unrelated.invalid"})[0] == 403
    assert call(site, "/api/examples/unknown")[0] == 404
    assert call(site, "/api/import/result", {"ruleset_hash":"old","result_hash":"x"})[1]["warnings"]


@pytest.mark.parametrize(("raw","expected"),[
    ({"kind":"spell_curve"}, "spell curve"),
    ({"kind":"encounter_result","mode":"evaluate"}, "encounter evaluate"),
    ({"kind":"encounter_result","mode":"optimize"}, "encounter optimize"),
])
def test_saved_standalone_results_keep_their_operation(site,raw,expected):
    _, receipt = call(site, "/api/import/result?save_as=test.json", raw)
    stored = call(site, "/api/library")[1]["items"][0]
    assert stored["id"] == receipt["saved_id"]
    assert stored["action"] == expected


def test_running_native_job_exposes_replayed_preview_and_keeps_it_on_cancel(site):
    request = {"exact":True,"top_k":1,"max_nodes":0,"wall_seconds":20,
               "skill_domains":[[22]]+[list(range(35)) for _ in range(11)]}
    _, job = call(site,"/api/jobs",{"action":"class optimize","request":request})
    partial = finish(site,job["id"],lambda r:r["incumbent"] is not None)
    assert partial["incumbent"]["validation"]["finalists_checked"] == 1
    assert partial["progress"]["preview_runs"] >= 1
    call(site,"/api/jobs/"+job["id"]+"/cancel",{})
    cancelled = finish(site,job["id"])
    assert cancelled["state"] == "cancelled"
    assert cancelled["incumbent"]["candidates"]
    assert cancelled["request"] == request


def test_library_survives_another_port_and_rejects_invalid_writes(site):
    directory = site.library.file.parent
    assert call(site, "/api/library")[1] == {"version":1,"items":[],"preferences":{}}
    assert not directory.exists()
    document = {"version":1,"items":[{"id":"local","title":"My Breton"}],"preferences":{"workspace":"gear"}}
    assert call(site, "/api/library", document) == (200,document)
    assert call(site, "/api/library", {**document,"items":[42]})[0] == 400
    with create_server(library_dir=directory) as reopened:
        assert reopened.server_port != site.server_port
        assert reopened.library.get() == document


@pytest.mark.parametrize(("action","sample","argv"), [
    ("class optimize","max-intelligence",["class","optimize"]),
    ("progression plan","progression-tradeoffs",["progression","plan"]),
    ("spell evaluate","spell-fixed",["evaluate"]),
    ("spellbook optimize","spellbook-auto",["spellbook","optimize"]),
    ("build optimize","build-lifecycle",["build","optimize"]),
    ("encounter optimize","encounter-pack",["encounter","optimize"]),
    ("gear optimize","gear-owned",["gear","optimize"]),
    ("gear optimize","gear-bis",["gear","optimize"]),
])
def test_http_results_match_cli_and_replay(site,tmp_path,action,sample,argv):
    from dfo_optimizer.cli import main
    request = request_fixture(sample)
    _, job = call(site,"/api/jobs",{"action":action, "request":request})
    final = finish(site,job["id"])
    assert final["state"] == "completed", final["error"]
    input_file, result_file = tmp_path / "request.json", tmp_path / "result.json"
    input_file.write_text(json.dumps(request),encoding="utf-8")
    assert main([*argv,"--request",str(input_file),"--output",str(result_file)]) == 0
    cli_result = json.loads(result_file.read_bytes())
    assert final["result"]["result_hash"] == cli_result["result_hash"]
    if action in ("build optimize","progression plan","encounter optimize"):
        _, replay = call(site,"/api/jobs",{"action":action.split()[0]+" replay", "request":cli_result})
        assert finish(site,replay["id"])["state"] == "completed"


def test_request_validation_and_bounded_modes(site):
    def submit(**kwargs):
        return call(site,"/api/jobs",kwargs)
    _, result = submit(action="class optimize",request={"max_nodes":3},mode="quick")
    assert result["request"] == {"max_nodes":3,"wall_seconds":1}
    assert finish(site,result["id"])["result"]["counters"]["nodes"] <= 3
    assert submit(action="unknown",request={})[0] == 400
    assert submit(action="class optimize",request={},mode="invented")[0] == 400
    assert submit(action="class optimize",request={},extra=True)[0] == 400
    assert call(site,"/api/import/request",b'{"x":1,"x":2}')[0] == 400
    assert call(site,"/api/import/slots",b"invalid",headers={"Content-Type":"text/plain"})[0] == 415
    assert call(site,"/api/jobs/"+"a"*32)[0] == 404
    _, job = submit(action="spell evaluate",request={})
    failed = finish(site,job["id"])
    assert failed["state"] == "failed" and failed["error"]
    assert call(site,"/api/jobs/"+job["id"]+"/export")[0] == 400


def test_job_elapsed_uses_the_high_resolution_clock(monkeypatch):
    from dfo_optimizer import workbench_jobs
    job = workbench_jobs.Job("class optimize","quick",{},"request","rules",created=1.0)
    monkeypatch.setattr(workbench_jobs,"perf_counter",lambda:1.00035)
    assert job.snapshot()["progress"]["elapsed_seconds"] == pytest.approx(.00035)
