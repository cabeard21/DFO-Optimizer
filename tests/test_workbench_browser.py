"""Real Chromium acceptance. Enable using DFO_BROWSER_TEST=1 with Playwright installed."""
from copy import deepcopy
import json
import os
from pathlib import Path
import platform
import re
from threading import Thread

import pytest

from dfo_optimizer.workbench import create_server


pytestmark = pytest.mark.skipif(os.environ.get("DFO_BROWSER_TEST") != "1",
                                reason="explicit installed-wheel Chromium lane")
LONG = {"exact":True,"top_k":1,"max_nodes":0,"wall_seconds":40,
        "skill_domains":[[22]]+[list(range(35)) for _ in range(11)]}


@pytest.fixture(scope="module")
def observations():
    entries = []
    yield entries
    destination = os.environ.get("DFO_BROWSER_REPORT")
    if destination:
        from dfo_optimizer import workbench
        from dfo_optimizer.ruleset import load_ruleset
        report = {"platform":platform.platform(),"python":platform.python_version(),"service_module":workbench.__file__,
                  "ruleset_hash":load_ruleset()["content_hash"],"observations":entries}
        path = Path(destination)
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps(report,indent=2)+"\n",encoding="utf-8")


def observe_search(page):
    page.evaluate("""() => {
      const times = window.dfoSearchTiming = {start:null,preview_ms:null,final_ms:null};
      document.getElementById("content").dataset.timingComplete="false";
      function click(event){
        if (!event.target.closest("button")?.textContent.startsWith("Run ")) return;
        times.start=performance.now(); document.removeEventListener("click",click,true);
      }
      document.addEventListener("click",click,true);
      const changes=new MutationObserver(()=>{
        if(times.start===null)return;
        const area=document.getElementById("result-area");
        if(times.preview_ms===null && area?.textContent.includes("First validated result."))
          times.preview_ms=performance.now()-times.start;
        if(["completed","failed","cancelled"].includes(area?.querySelector(".state")?.textContent)){
          times.final_ms=performance.now()-times.start; changes.disconnect();
          document.getElementById("content").dataset.timingComplete="true";
        }
      });
      changes.observe(document.getElementById("content"),{subtree:true,childList:true});
    }""")


def record(entries,page,name,result):
    from playwright.sync_api import expect
    expect(page.locator("#content")).to_have_attribute("data-timing-complete","true")
    timings = page.evaluate("window.dfoSearchTiming")
    entries.append({"workload":name,"visible_preview_ms":timings["preview_ms"],"visible_final_ms":timings["final_ms"],
                    "result_hash":result.get("result_hash"),"status":result.get("status"),
                    "counters":result.get("counters"),"service_timings":result.get("timings"),
                    "service_elapsed_seconds":result.get("elapsed_seconds")})


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        opts = {"executable_path":os.environ["DFO_BROWSER_EXECUTABLE"]} if "DFO_BROWSER_EXECUTABLE" in os.environ else {}
        instance = p.chromium.launch(headless=True,**opts)
        try:
            yield instance
        finally:
            instance.close()


@pytest.fixture
def desktop(browser,tmp_path):
    from playwright.sync_api import expect
    with create_server(library_dir=tmp_path/"library") as server:
        worker = Thread(target=server.serve_forever,kwargs={"poll_interval":.03})
        worker.start()
        context = browser.new_context(accept_downloads=True)
        page = context.new_page()
        page.set_default_timeout(12_000)
        external = []
        errors = []
        page.on("pageerror",lambda err:errors.append(str(err)))
        page.on("request",lambda req:external.append(req.url) if req.url.startswith(("http:","https:"))
                and not req.url.startswith(server.url+"/") else None)
        try:
            page.goto(server.url)
            expect(page.get_by_role("button",name="Recommend My First Spellcaster")).to_be_visible(timeout=15_000)
            yield page, server.url
            assert errors == []
            assert external == []
        finally:
            context.close()
            server.shutdown()
            worker.join()
        assert errors == [], "Unhandled browser errors"
        assert external == [], "The workbench contacted an external origin"


def download(page,button):
    with page.expect_download() as event:
        page.get_by_role("button",name=button,exact=True).click()
    return json.loads(event.value.path().read_bytes())


def upload(page,button,file):
    with page.expect_file_chooser() as event:
        page.get_by_role("button",name=button,exact=True).click()
    event.value.set_files(file)


def json_file(name,value):
    return {"name":name,"mimeType":"application/json","buffer":json.dumps(value).encode()}


def request_fixture(name):
    path = Path(__file__).parents[1] / "examples" / (name + ".json")
    return json.loads(path.read_bytes())


def open_request(page, name, value=None):
    upload(page, "Open request", json_file(name + ".json", value if value is not None else request_fixture(name)))
    page.get_by_role("status").get_by_text("Opened " + name + ".json.", exact=True).wait_for()


def test_workbench_starts_without_examples_or_demo_inputs(desktop):
    from playwright.sync_api import expect

    page, url = desktop
    for view in ("Discover Spellcaster Build", "Character Creator", "Progression", "Spell Lab", "Gear & Loadouts"):
        page.get_by_role("link", name=view, exact=True).click()
        expect(page.get_by_role("heading", name="Search inputs")).to_be_visible()
        expect(page.get_by_label("Example", exact=True)).to_have_count(0)
        expect(page.get_by_label("Scenario preset", exact=True)).to_have_count(0)
        assert "character" not in download(page, "Export request")
    meta = page.request.get(url + "/api/meta").json()
    assert "examples" not in meta and "discovery_presets" not in meta
    assert page.request.get(url + "/api/examples/gear-melee").status == 404


def test_melee_import_uses_the_new_characters_learned_spells_and_resources(desktop):
    from playwright.sync_api import expect

    page, _ = desktop
    request = request_fixture("gear-melee")
    page.get_by_role("link", name="Gear & Loadouts").click()
    page.get_by_role("combobox", name="Operation").select_option(label="Ordinary melee encounter")
    blank = download(page, "Export request")
    assert blank["encounter"] == {"scenario": {}, "seeds": []}
    open_request(page, "previous-encounter", request)
    character = {**request["character"], "characterId": "imported-test", "magicka": 12, "maxMagicka": 195}
    character["spells"][0]["index"] = -2
    upload(page, "Import character", json_file("actual-character.json", character))
    expect(page.get_by_role("status")).to_contain_text("Saved actual-character.json.")
    draft = download(page, "Export request")
    assert draft["spellbook"] == {"mode": "auto_spellbook"}
    assert draft["encounter"] == request["encounter"]
    assert "live_observations" not in draft
    expect(page.get_by_text("Starting SP 195 / 195 from the saved maximum.", exact=True)).to_be_visible()
    expect(page.get_by_label("Observed current SP", exact=True)).to_have_count(0)
    expect(page.get_by_label("Observed maximum SP", exact=True)).to_have_count(0)
    page.get_by_role("button", name="Run gear search").click()
    archive = download(page, "Export archive")
    assert archive["request"]["character"]["observations"]["resources"]["magicka"] == 12
    assert archive["result"]["sp_basis"] == {"source": "saved_maximum", "value": 195}
    assert archive["result"]["candidates"]
    assert all(row["casting_policy"] == ["known/-2"] for row in archive["result"]["candidates"])
    expect(page.get_by_role("heading", name="Spell to use")).to_be_visible()
    expect(page.get_by_text("Ward-run spark", exact=True).last).to_be_visible()


def test_melee_target_picker_runs_without_editing_encounter_json(desktop):
    from playwright.sync_api import expect

    page, _ = desktop
    character = {**request_fixture("gear-melee")["character"], "magicka": 12, "maxMagicka": 195}
    page.get_by_role("link", name="Gear & Loadouts").click()
    page.get_by_role("combobox", name="Operation").select_option(label="Ordinary melee encounter")
    picker = page.get_by_role("combobox", name="Target NPC", exact=True)
    expect(picker).to_be_disabled()
    upload(page, "Import character", json_file("current-character.json", character))
    expect(picker).to_be_enabled()
    expect(page.get_by_label("Shared seeds", exact=True)).to_be_hidden()
    for npc in ("Warrior", "Knight"):
        picker.select_option(label=npc)
        expect(page.get_by_role("status")).to_have_text("Selected " + npc + ".")
    expect(picker).to_have_value("145")
    expect(page.get_by_text(re.compile(r"15-second fight.*32 shared trials"))).to_be_visible()
    page.get_by_role("button", name="Run gear search").click()
    archive = download(page, "Export archive")
    encounter = archive["request"]["encounter"]
    assert encounter["scenario"]["enemies"][0]["id"] == "Knight"
    assert encounter["scenario"]["enemies"][0]["level"] == character["level"]
    assert archive["result"]["seed_scope"]["seeds"] == encounter["seeds"]
    assert archive["result"]["candidates"]
    assert encounter["evidence"] in archive["result"]["assumptions"]
    upload(page, "Import character", json_file("level-two.json", {**character, "level": 2}))
    expect(picker).to_have_value("")
    assert download(page, "Export request")["encounter"] == {"scenario": {}, "seeds": []}
    picker.select_option(label="Knight")
    expect(page.get_by_role("status")).to_have_text("Selected Knight.")
    assert download(page, "Export request")["encounter"]["scenario"]["enemies"][0]["level"] == 2


def test_melee_spell_recommendation_tracks_each_pareto_point(desktop):
    from playwright.sync_api import expect

    page, _ = desktop
    request = request_fixture("gear-melee")
    spell = deepcopy(request["character"]["spells"][0])
    spell.update(index=-2, name="Efficient spark")
    spell["effects"][0].update(magnitudeBaseLow=5, magnitudeBaseHigh=10)
    request["character"]["spells"].append(spell)
    request["spellbook"] = {"mode": "auto_spellbook"}
    page.get_by_role("link", name="Gear & Loadouts").click()
    open_request(page, "two-spells", request)
    page.get_by_role("button", name="Run gear search").click()

    def check_spells(container):
        next_choice = container.get_by_role("button", name="Highest damage per SP")
        expect(container.get_by_role("heading", name="Spell to use")).to_be_visible()
        expect(container.get_by_text("Ward-run spark", exact=True).last).to_be_visible()
        survival = container.get_by_role("img", name=re.compile("Survival rate.*versus.*DPS"))
        expect(survival.locator('text[x="58"][y="151"]')).to_have_text("0%")
        container.get_by_role("combobox", name="Secondary axis").select_option("damage_per_sp")
        chart = container.get_by_role("img", name=re.compile("Damage per SP.*versus.*DPS"))
        expect(chart.locator('text[text-anchor="start"]').first).to_have_text("0")
        expect(chart.locator('text[x="58"][y="151"]')).to_have_text("0")
        next_choice.click()
        expect(container.get_by_role("row").filter(has_text="Efficient spark").first).to_be_visible()
        expect(container.get_by_role("heading", name="Spell to use").locator("+ p")).to_have_text("Efficient spark")

    check_spells(page.locator("#result-area"))
    archive = download(page, "Export archive")
    page.get_by_role("button", name="Open library").click()
    upload(page, "Open archive", json_file("two-spells-archive.json", archive))
    page.locator(".library-item").filter(has_text="two-spells-archive.json").get_by_role("button", name="Inspect").click()
    check_spells(page.get_by_role("dialog"))
    page.get_by_role("button", name="Close dialog").click()
    page.get_by_role("link", name="Compare Builds").click()
    expect(page.get_by_role("heading", name="Spell to use").locator("+ p")).to_have_text("Ward-run spark")


def test_recommend_first_spellcaster_download_and_reopen(desktop):
    from playwright.sync_api import expect
    page, url = desktop
    expect(page.get_by_label("Search thoroughness")).to_have_value("standard")
    expect(page.get_by_text("Requires 0.30× advancement.", exact=True)).to_be_visible()
    page.get_by_label("Search thoroughness").select_option("quick")
    with page.expect_response(lambda r: r.url == url+"/api/jobs" and r.request.method == "POST") as submitted:
        page.get_by_role("button", name="Recommend My First Spellcaster").click()
    identifier = submitted.value.json()["id"]
    assert submitted.value.request.post_data_json["request"] == {"schema_version": 2, "thoroughness": "quick"}
    area = page.locator(f'#result-area[data-job-id="{identifier}"]')
    expect(area).to_have_attribute("data-state", re.compile("completed|failed|cancelled"), timeout=300_000)
    assert area.get_attribute("data-state") == "completed", area.inner_text()
    result = page.request.get(url+"/api/jobs/"+identifier+"/export").json()
    lead = result["recommendation"]
    assert result["frozen_request"]["schema_version"] == 2
    assert lead["metrics"]["advancement_multiplier"] == 0.30
    assert all(row["permanent"]["advancement_multiplier"] == 0.30 for row in result["comparisons"])
    expect(area.get_by_role("heading", name="Your creation checklist")).to_be_visible()
    expect(area.get_by_text("Choose your race", exact=True)).to_be_visible()
    expect(area.get_by_role("heading", name="Gear and arcane path")).to_be_visible()
    expect(area.get_by_text("Tested arcane paths at level 45", exact=True)).to_be_visible()
    expect(area.get_by_text("How equipment access changes fights", exact=True)).to_be_visible()
    area.get_by_text("How equipment access changes fights", exact=True).click()
    expect(area.get_by_role("heading", name="Backup weapon with no magicka")).to_be_visible()
    with page.expect_download() as event:
        area.get_by_role("button", name="Download game class").click()
    assert event.value.suggested_filename.endswith(".dfclass.json")
    assert json.loads(event.value.path().read_bytes()) == lead["class"]
    with page.expect_download() as event:
        area.get_by_role("button", name="Download checklist").click()
    assert event.value.path().read_text(encoding="utf-8") == lead["guide"]["text"]
    # Intercept only the native print dialog, then inspect the exact document sent to print.
    page.evaluate("window.print=()=>{}")
    area.get_by_role("button", name="Print checklist").click()
    page.emulate_media(media="print")
    expect(page.locator("#print-checklist")).to_be_visible()
    expect(page.locator("#navigation")).to_be_hidden()
    page.evaluate("window.dispatchEvent(new Event('afterprint'))")
    page.emulate_media(media="screen")
    if result["alternatives"]:
        area.get_by_label("View a build").select_option("1")
        alternate=result["alternatives"][0]
        assert download(page,"Download game class") == alternate["class"]
        with page.expect_download() as selected:
            area.get_by_role("button",name="Download checklist").click()
        assert selected.value.path().read_text(encoding="utf-8") == alternate["guide"]["text"]
    if result["sensitivity"]:
        expect(area.get_by_role("heading",name="How the choice changes")).to_be_visible()
    if result["alternatives"]:
        area.get_by_label("View a build").select_option("0")
    with page.expect_response(lambda r: r.url == url+"/api/jobs" and r.request.method == "POST") as slower:
        area.get_by_role("button", name="Compare slower builds").click()
    request = slower.value.request.post_data_json["request"]
    assert request["compare_slower"] == {"class": lead["class"], "race_id": lead["race_id"]}
    comparison = page.locator(f'[data-comparison-job-id="{slower.value.json()["id"]}"]')
    expect(comparison).to_have_attribute("data-state", "completed", timeout=300_000)
    slower_result = page.request.get(url+"/api/jobs/"+slower.value.json()["id"]+"/export").json()
    assert slower_result["slower_comparison"][0]["origin"] == "fast_reference"
    assert any(row["permanent"]["advancement_multiplier"] > 0.30 for row in slower_result["slower_comparison"])
    expect(area.get_by_role("heading",name="Your creation checklist")).to_be_visible()
    assert download(page,"Download game class") == lead["class"]
    area.get_by_role("button", name="Replay result").click()
    expect(page.get_by_role("dialog").get_by_text("verified",exact=True)).to_be_visible(timeout=180_000)
    page.get_by_role("button", name="Close dialog").click()
    area.get_by_role("button", name="Save to library").click()
    page.get_by_role("button", name="Open library").click()
    page.get_by_role("button", name="Inspect").first.click()
    expect(page.get_by_role("dialog").get_by_role("button", name="Download checklist")).to_be_visible()


def test_guided_spellcaster_discovery_and_class_comparison(desktop):
    from playwright.sync_api import expect
    from dfo_optimizer.discovery_presets import discovery_preset

    page, url = desktop
    def discover():
        with page.expect_response(lambda r:r.url==url+"/api/jobs" and r.request.method=="POST") as submitted:
            page.get_by_role("button", name="Discover builds", exact=True).click()
        identifier = submitted.value.json()["id"]
        result_area = page.locator(f'#result-area[data-job-id="{identifier}"]')
        expect(result_area).to_have_attribute("data-state", re.compile("completed|failed|cancelled"),timeout=150_000)
        assert result_area.get_attribute("data-state") == "completed", page.locator("#status").inner_text()
    page.get_by_role("link", name="Discover Spellcaster Build", exact=True).click()
    request = discovery_preset("early")
    request["families"] = [*request.get("families", []), {
        "id": "comparison-high-elf-caster", "baseline_id": "comparison-high-elf-caster"
    }]
    open_request(page, "discovery-request", request)
    expect(page.get_by_label("Optimization objective")).to_be_visible()
    original = download(page, "Export request")
    effort = page.get_by_label("Search thoroughness")
    expect(effort).to_have_value("standard")
    effort.select_option("quick")
    quick = download(page,"Export request")
    assert quick["search"]["wall_seconds"] == 30 and quick["search"]["max_nodes"] < original["search"]["max_nodes"]
    assert quick["class_search"]["top_k"] < original["class_search"]["top_k"]
    assert quick["class_admission_strategy"] == original["class_admission_strategy"]
    effort.select_option("thorough")
    thorough = download(page,"Export request")
    assert thorough["search"]["wall_seconds"] == 600 and thorough["search"]["max_nodes"] > original["search"]["max_nodes"]
    assert thorough["class_search"]["top_k"] > original["class_search"]["top_k"]
    effort.select_option("standard")
    assert download(page,"Export request") == original
    page.get_by_text("Class decisions", exact=True).click()
    page.get_by_label("Required class health").fill("30")
    page.get_by_label("Required class health").press("Tab")
    discover()
    result = download(page, "Export result")
    assert result["kind"] == "lifecycle" and result["candidates"], result.get("gaps")
    doc = download(page, "Export game class")
    assert page.request.post(url+"/api/import/class", data=doc).json()["value"]["create_legal"]
    archive = download(page, "Export archive")
    assert archive["request"]["class_search"]["profile"] == "spellcaster_discovery_v1"
    page.get_by_role("button", name="Replay result", exact=True).click()
    page.wait_for_function("""() => document.querySelector('#status[data-error=true]') ||
        document.querySelector('#drawer[open] #dialog-title')?.textContent==='Replay verification'""", timeout=120_000)
    assert page.locator("#status").get_attribute("data-error") != "true", page.locator("#status").inner_text()
    page.get_by_role("button", name="Close dialog").click()
    upload(page, "Compare a game class", json_file("discovered.json", doc))
    page.get_by_label("Race for imported class").select_option(label="Breton")
    page.get_by_role("button", name="Add comparison", exact=True).click()
    page.get_by_text("Progression assumptions", exact=True).click()
    page.get_by_label("Hypothetical gold cache after birth").fill("165")
    page.get_by_label("Hypothetical gold cache after birth").press("Tab")
    frozen = download(page, "Export request")
    assert frozen["progression"]["itinerary"]["cache_gold"] == 165
    assert any(f.get("start", {}).get("class") == doc for f in frozen["families"])
    page.get_by_label("Optimization objective").select_option("damage_per_sp")
    discover()
    result_area = page.locator("#result-area")
    imported = next(f["id"] for f in frozen["families"] if f.get("start", {}).get("class")==doc)
    comparison_row = result_area.get_by_role("row").filter(has_text=imported)
    expect(comparison_row.first).to_be_visible(timeout=150_000)
    expect(result_area.get_by_text("comparison-high-elf-caster", exact=True).first).to_be_visible()
    comparison_row.first.get_by_role("button", name=re.compile("^Seed ")).first.click()
    assert download(page, "Export game class") == doc


def test_navigation_search_export_library_and_mismatch(desktop,observations):
    from playwright.sync_api import expect
    from dfo_optimizer.search import optimize_classes
    page, url = desktop
    for name in ("Progression","Spell Lab","Gear & Loadouts","Compare Builds","Data & Diagnostics","Character Creator"):
        page.get_by_role("link",name=name,exact=True).click()
        expect(page.get_by_role("heading",name=name,exact=True,level=1)).to_be_visible()
    request = request_fixture("max-intelligence")
    open_request(page, "class-request", request)
    expected = optimize_classes(request)
    observe_search(page)
    page.get_by_role("button",name="Run class search").click()
    result = download(page,"Export result")
    record(observations,page,"class",result)
    assert result["result_hash"] == expected["result_hash"]
    assert download(page,"Export game class") == result["candidates"][0]["class_doc"]
    archive = download(page,"Export archive")
    page.get_by_role("button",name="Open library").click()
    upload(page,"Open archive",json_file("caster-archive.json",archive))
    expect(page.get_by_text("caster-archive.json",exact=True)).to_be_visible()
    page.get_by_role("button",name="Inspect").first.click()
    expect(page.get_by_role("button",name="Open frozen request")).to_be_visible()
    page.get_by_role("button",name="Close dialog").click()
    page.get_by_role("button",name="Open library").click()
    upload(page,"Open result",json_file("old.json",{**result,"ruleset_hash":"old","result_hash":"old"}))
    expect(page.get_by_text("old.json",exact=True)).to_be_visible()
    page.locator(".library-item").filter(has_text="old.json").get_by_role("button",name="Inspect").click()
    expect(page.get_by_text("This result uses a different ruleset.",exact=False)).to_be_visible()
    page.get_by_role("button",name="Close dialog").click()
    page.reload()
    page.get_by_role("link",name="Compare Builds").click()
    expect(page.get_by_text("Re-run both with matching inputs",exact=False)).to_be_visible()
    # The exact same saved class and frozen inputs can be inspected and compared.
    page.get_by_role("combobox",name="First search",exact=True).select_option(label="caster-archive.json")
    page.get_by_role("combobox",name="Second search",exact=True).select_option(label="caster-archive.json")
    expect(page.get_by_role("heading",name="Frontier comparison")).to_be_visible()


@pytest.mark.parametrize(("operation","example"),[
    ("Best owned","gear-owned"),("Budget upgrades","gear-budget"),("Theoretical BIS","gear-bis")])
def test_gear_modes_match_the_service(desktop,operation,example,observations):
    from playwright.sync_api import expect
    from dfo_optimizer.gear import optimize_gear
    page,url = desktop
    page.get_by_role("link",name="Gear & Loadouts").click()
    control = page.get_by_role("combobox",name="Operation",exact=True)
    if control.locator("option:checked").text_content() != operation:
        control.select_option(label=operation)
    request = request_fixture(example)
    open_request(page, example, request)
    if operation == "Budget upgrades":
        request["search"] = {**request.get("search", {}), "secondary_metrics": ["damage_per_sp"]}
    expected = optimize_gear(request)
    observe_search(page)
    page.get_by_role("button",name="Run gear search").click()
    result = download(page,"Export result")
    assert result["result_hash"] == expected["result_hash"]
    record(observations,page,example,result)
    if example == "gear-owned":
        expect(page.get_by_role("heading", name="Spell to use")).to_be_visible()
        expect(page.get_by_text("Base magnitude", exact=True)).to_be_visible()
        expect(page.get_by_text("Magnitude per level step", exact=True)).to_be_visible()
        gear_table = page.get_by_role("table").filter(has=page.get_by_role("columnheader", name="Equipment slot"))
        expect(gear_table.get_by_role("cell", name="Ring", exact=True).first).to_be_visible()
        expect(gear_table.get_by_text("worn-focus", exact=True)).to_have_count(0)


def test_gear_tradeoffs_switch_axes_and_preserve_submitted_budget(desktop):
    from playwright.sync_api import expect

    page, _ = desktop
    page.get_by_role("link", name="Gear & Loadouts").click()
    page.get_by_role("combobox", name="Operation").select_option(label="Budget upgrades")
    open_request(page, "gear-budget")
    budget = page.get_by_label("Maximum gear spend (gold)")
    budget.fill("80")
    budget.press("Tab")
    page.get_by_role("checkbox", name="New equipment gold").check()
    page.get_by_role("button", name="Run gear search").click()
    first = download(page, "Export archive")
    assert first["request"]["budget"]["gold"] == 80
    assert first["request"]["search"]["secondary_metrics"] == ["damage_per_sp", "gear_gold"]
    axes = page.get_by_role("combobox", name="Secondary axis")
    axes.select_option("gear_gold")
    expect(page.get_by_role("button", name="Lowest new equipment gold")).to_be_visible()
    budget.fill("100")
    budget.press("Tab")
    expect(page.get_by_text("Submitted gear budget: 80 gold")).to_be_visible()
    assert download(page, "Export archive")["result"]["result_hash"] == first["result"]["result_hash"]

    page.get_by_role("button", name="Open library").click()
    upload(page, "Open archive", json_file("gear-tradeoffs.json", first))
    page.locator(".library-item").filter(has_text="gear-tradeoffs.json").get_by_role("button", name="Inspect").click()
    saved = page.get_by_role("dialog")
    saved.get_by_role("combobox", name="Secondary axis").select_option("gear_gold")
    expect(saved.get_by_role("button", name="Lowest new equipment gold")).to_be_visible()


def test_gear_melee_tradeoff_uses_paired_seeds(desktop):
    from playwright.sync_api import expect

    page, _ = desktop
    page.get_by_role("link", name="Gear & Loadouts").click()
    expect(page.get_by_text("Select Ordinary melee encounter to compare survival rate.", exact=True)).to_be_visible()
    page.get_by_role("combobox", name="Operation").select_option(label="Ordinary melee encounter")
    open_request(page, "gear-melee")
    expect(page.get_by_label("Maximum gear spend (gold)")).to_have_count(0)
    page.get_by_role("combobox", name="Equipment access").select_option(label="Budget upgrades")
    expect(page.get_by_label("Maximum gear spend (gold)")).to_have_value("0")
    page.get_by_role("combobox", name="Equipment access").select_option(label="Best owned")
    expect(page.get_by_role("checkbox", name="Survival rate")).to_be_checked()
    expect(page.get_by_role("checkbox", name="Damage per SP")).to_be_checked()
    expect(page.get_by_role("checkbox", name="Mean ending HP")).to_be_hidden()
    page.get_by_role("button", name="Run gear search").click()
    archive = download(page, "Export archive")
    assert len(archive["request"]["encounter"]["seeds"]) == 32
    assert archive["request"]["search"]["secondary_metrics"] == ["survival_rate", "damage_per_sp"]
    axes = page.get_by_role("combobox", name="Secondary axis")
    expect(axes).to_have_value("survival_rate")
    expect(page.get_by_text(re.compile(r"Survived \d+ of 32 trials"))).to_be_visible()
    retained = page.get_by_role("table").filter(has=page.get_by_role("columnheader", name="Setup"))
    axes.select_option("damage_per_sp")
    expect(page.get_by_role("button", name="Highest damage per SP")).to_be_visible()
    for metric in ("DPS", "Damage per SP", "Survival rate"):
        expect(retained.get_by_role("columnheader", name=metric, exact=True)).to_be_visible()
    page.get_by_text("More metrics", exact=True).click()
    page.get_by_role("checkbox", name="Mean ending HP").check()


def test_gear_melee_shows_active_effect_advisories(desktop):
    from playwright.sync_api import expect

    page, url = desktop
    request = request_fixture("gear-melee")
    effects = [{"kind": "disease", "disease": 2}, {"kind": "survival", "statMods": {"endurance": -5}}]
    request["character"]["activeEffects"] = effects
    page.get_by_role("link", name="Gear & Loadouts").click()
    page.get_by_role("combobox", name="Operation").select_option(label="Ordinary melee encounter")
    open_request(page, "gear-melee-active-effects", request)
    page.get_by_role("button", name="Run gear search").click()

    expect(page.get_by_text("Ignored saved active effect: Yellow Fever (incubating).", exact=True)).to_be_visible()
    expect(page.get_by_text("Ignored saved active effect: survival modifiers (endurance -5).", exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name="Gear tradeoffs")).to_be_visible()
    archive = download(page, "Export archive")
    assert archive["request"]["character"]["activeEffects"] == effects
    assert archive["result"]["candidates"]
    page.get_by_role("button", name="Open library").click()
    upload(page, "Open archive", json_file("gear-melee-active-effects.json", archive))
    page.locator(".library-item").filter(has_text="gear-melee-active-effects.json").get_by_role("button", name="Inspect").click()
    expect(page.get_by_role("dialog").get_by_text("Ignored saved active effect: Yellow Fever (incubating).", exact=True)).to_be_visible()


def test_gear_recommendations_show_item_names(desktop):
    from playwright.sync_api import expect
    from dfo_optimizer.character import import_character

    page, url = desktop
    fixture = Path(__file__).parent / "fixtures/character/export.zip"
    character = import_character(fixture, slot=0)
    request = request_fixture("gear-auto-from-save")
    page.get_by_role("link", name="Gear & Loadouts").click()
    upload(page, "Open request", json_file("gear-from-save.json", {**request, "character": character, "marginals": True}))
    page.get_by_role("button", name="Run gear search").click()
    archive = download(page, "Export archive")
    option = archive["result"]["candidates"][0]
    assert "uid:0000000000000002" in option["loadout"].values()
    gear_table = page.get_by_role("table").filter(has=page.get_by_role("columnheader", name="Equipment slot"))
    expect(gear_table.get_by_role("cell", name="Ring of Practice", exact=True)).to_be_visible()
    expect(gear_table.get_by_role("cell", name="Empty", exact=True).first).to_be_visible()
    expect(gear_table.get_by_text(re.compile(r"uid:|save:pack:"))).to_have_count(0)
    marginal_table = page.get_by_role("table").filter(has=page.get_by_role("columnheader", name="Excluded item"))
    expect(marginal_table.get_by_role("cell", name="Ring of Practice", exact=True)).to_be_visible()

    page.get_by_role("button", name="Open library").click()
    upload(page, "Open archive", json_file("named-gear.json", archive))
    expect(page.get_by_text("named-gear.json", exact=True)).to_be_visible()
    page.get_by_role("button", name="Close dialog").click()
    page.get_by_role("link", name="Compare Builds").click()
    expect(gear_table.get_by_role("cell", name="Ring of Practice", exact=True)).to_be_visible()


def test_progression_replay_and_game_export_import(desktop):
    from playwright.sync_api import expect
    page,url = desktop
    page.get_by_role("link",name="Progression",exact=True).click()
    open_request(page, "progression-tradeoffs")
    page.get_by_role("button",name="Run plan training").click()
    page.get_by_role("button",name="Replay result").click()
    expect(page.get_by_role("heading",name="Replay verification")).to_be_visible()
    page.get_by_role("button",name="Close dialog").click()
    path = Path(__file__).parent/"fixtures/character/export.zip"
    upload(page,"Import character",path)
    slots = page.request.post(url+"/api/import/slots?format=zip",data=path.read_bytes(),
                              headers={"Content-Type":"application/octet-stream"}).json()["value"]
    if len(slots)>1:
        page.get_by_role("button",name=f"Slot {slots[0]['slot']} ·",exact=False).click()
    expect(page.get_by_role("status")).to_contain_text("Saved")
    page.get_by_text("Full request JSON",exact=True).click()
    imported = json.loads(page.get_by_label("Frozen request inputs").input_value())
    assert imported["start"]["character"]["kind"] == "character"


def test_edit_uploaded_request_saved_character_and_reopened_archive(desktop):
    from playwright.sync_api import expect
    from dfo_optimizer.character import normalize_character
    from dfo_optimizer.workbench_jobs import digest

    page, url = desktop
    request = {**request_fixture("spell-fixed"), "price_factor":1.0}
    snapshot = normalize_character({
        "kind":"character", "schema_version":1,
        "caster":{**request["caster"], **dict.fromkeys(("focus_pct","power_pct","pierce","cast_speed_pct"),0)},
        "observations":{"external_sequence":9_007_199_254_740_993, "weight":2.0},
    })
    page.get_by_role("link",name="Spell Lab").click()
    page.get_by_label("Operation").select_option(label="Evaluate spell")
    expect(page.get_by_role("button",name="Run evaluate spell")).to_be_visible()
    open_request(page, "authored", request)
    page.get_by_role("button",name="Open library").click()
    with page.expect_file_chooser() as choice:
        page.get_by_role("dialog").get_by_role("button",name="Import character").click()
    choice.value.set_files(json_file("observed.json",snapshot))
    page.get_by_role("button",name="Use character").click()
    page.get_by_label("Target HP").fill("62")
    page.get_by_label("Target HP").press("Tab")
    expected = {k:v for k,v in request.items() if k != "caster"}
    expected.update(character=snapshot,target={**request["target"],"hp":62})
    assert digest(download(page,"Export request")) == digest(expected)
    page.get_by_role("button",name="Run evaluate spell").click()
    archive = download(page,"Export archive")
    assert archive["request_hash"] == digest(expected)
    page.get_by_role("button",name="Open library").click()
    upload(page,"Open archive",json_file("authored-archive.json",archive))
    page.locator(".library-item").filter(has_text="authored-archive.json").get_by_role("button",name="Inspect").click()
    page.get_by_role("button",name="Open frozen request").click()
    page.get_by_text("Full request JSON",exact=True).click()
    editor = page.get_by_label("Frozen request inputs")
    raw = editor.input_value()
    assert '"price_factor": 1.0' in raw and '"external_sequence": 9007199254740993' in raw
    editor.fill(raw.replace('"hp": 62','"hp": 63'))
    editor.press("Tab")
    amended = {**expected,"target":{**expected["target"],"hp":63}}
    assert digest(download(page,"Export request")) == digest(amended)


def test_firmament_profile_edit_and_gear_toggle(desktop):
    from playwright.sync_api import expect

    page, _ = desktop
    page.get_by_role("link", name="Firmament", exact=True).click()
    expect(page.get_by_role("heading", name="Firmament", exact=True)).to_be_visible()
    fixture = Path(__file__).parent / "fixtures/character/export.zip"
    page.locator("#content input[type=file]").set_input_files(fixture)
    page.get_by_role("button", name=re.compile(r"Slot 0\b")).click()
    expect(page.get_by_label("Total Stars")).to_have_value("0")
    page.get_by_label("Total Stars").fill("4")
    page.get_by_role("button", name="Save point totals").click()
    expect(page.get_by_text("4 Stars left", exact=True)).to_be_visible()
    page.locator('[data-node="mg.start"]').click()
    page.get_by_role("button", name="Choose sign").click()
    page.get_by_role("button", name="Save my tree").click()
    expect(page.get_by_text("Tracked sign: The Mage", exact=True)).to_be_visible()

    page.reload()
    expect(page.get_by_text("Tracked sign: The Mage", exact=True)).to_be_visible()
    page.get_by_role("link", name="Gear & Loadouts").click()
    open_request(page, "gear-owned")
    page.get_by_label("Firmament profile").select_option(label="Arden")
    toggle = page.get_by_role("checkbox", name="Apply tracked Firmament")
    expect(toggle).not_to_be_checked()
    expect(page.get_by_text("Starting SP assumes a full pool of 70.", exact=False)).to_be_visible()
    expect(page.get_by_label("Current SP (optional)", exact=True)).to_have_count(0)
    toggle.check()
    with page.expect_download() as export:
        page.get_by_role("button", name="Export request", exact=True).click()
    request = json.loads(Path(export.value.path()).read_text(encoding="utf-8"))
    assert request["save_assumptions"] is True
    assert request["firmament_projection"]["tree"] == {"start": "mg.start", "keys": []}
    assert request["firmament_projection"]["snapshot_hash"] == request["character"]["snapshot_hash"]
    page.get_by_role("button", name="Run gear search").click()
    expect(page.get_by_text("Applied Firmament tree", exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name="Retained options")).to_be_visible()
    toggle.uncheck()
    expect(toggle).not_to_be_checked()

    page.get_by_role("link", name="Firmament", exact=True).click()
    page.get_by_role("button", name="Run Firmament search").click()
    expect(page.get_by_role("heading", name="Firmament recommendations")).to_be_visible()
    page.get_by_role("button", name="Adopt plan").first.click()
    expect(page.get_by_role("status")).to_have_text("Plan adopted in the local tracker.")
    page.get_by_text("Add earned points", exact=True).click()
    page.get_by_label("New Stars").fill("2")
    page.get_by_role("button", name="Add points", exact=True).click()
    expect(page.get_by_label("Total Stars")).to_have_value("6")
    page.locator("#content input[type=file]").last.set_input_files(fixture)
    page.get_by_role("button", name=re.compile(r"Slot 0\b")).click()
    expect(page.get_by_role("status")).to_have_text("Updated the save for Arden.")
    expect(page.get_by_label("Total Stars")).to_have_value("6")
    expect(page.get_by_text("Tracked sign: The Mage", exact=True)).to_be_visible()


def test_cancel_before_feasibility_and_after_replayed_incumbent(desktop,observations):
    from playwright.sync_api import expect
    page,url = desktop
    page.get_by_role("link", name="Character Creator", exact=True).click()
    # A real native worker occupies the only slot, making pre-feasible
    # cancellation of the visible job independent of host execution speed.
    running = page.request.post(url+"/api/jobs",data={"action":"class optimize","request":LONG}).json()
    try:
        page.get_by_role("button",name="Run class search").click()
        page.get_by_role("button",name="Cancel search").click()
        expect(page.get_by_role("status")).to_have_text("cancelled")
        expect(page.get_by_role("button",name="Export result")).to_have_count(0)
    finally:
        page.request.post(url+"/api/jobs/"+running["id"]+"/cancel",data={})
    upload(page,"Open request",json_file("long.json",LONG))
    page.get_by_text("Full request JSON",exact=True).click()
    expect(page.get_by_label("Frozen request inputs")).to_have_value(re.compile('"wall_seconds": 40'))
    observe_search(page)
    page.get_by_role("button",name="Run class search").click()
    expect(page.get_by_text("First validated result.",exact=False)).to_be_visible(timeout=20_000)
    editor = page.get_by_label("Frozen request inputs")
    editor.fill(json.dumps({**LONG,"top_k":2}))
    editor.press("Tab")
    expect(page.get_by_text("Inputs have changed since this search was submitted.")).to_be_visible()
    page.get_by_role("button",name="Cancel search").click()
    expect(page.get_by_role("status")).to_have_text("cancelled")
    expect(page.locator("#result-area")).to_have_attribute("data-state","cancelled")
    expect(page.get_by_role("heading",name="Selected option")).to_be_visible()
    if page.get_by_role("button",name="Export archive",exact=True).count():
        frozen = download(page,"Export archive")
    else:
        frozen = download(page,"Export validated preview")
    assert frozen["request"]["top_k"] == LONG["top_k"] == 1
    assert json.loads(editor.input_value())["top_k"] == 2
    result = frozen["result"]
    record(observations,page,"class-cancelled",result)
    assert page.evaluate("window.dfoSearchTiming.preview_ms") is not None
