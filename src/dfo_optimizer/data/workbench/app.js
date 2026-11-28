import {views,el,action,select,field,panel,disclosure,facts,table,pretty,replayAction} from "./view.js";
import {editors,generatedMeleeTarget,importedClass,meleeCharacterLevel} from "./editor.js";
import {beginnerInputs,recommendationPane} from "./beginner.js";
import {discoveryEditor} from "./discovery-editor.js";
import {resultsPane,comparePane,savedGearPane} from "./results.js";
import {parseDocument,retainNumbers,stringifyDocument} from "./exact-json.js";
import {createFirmamentWorkspace,gearFirmamentInputs} from "./firmament.js";

const byId=id=>document.getElementById(id);
const sessions=new Map(), compare={};
let meta,library,firmament,view="beginner";
const session=()=>sessions.get(view);
const status=(message,error=false)=>{byId("status").textContent=message;byId("status").dataset.error=String(error);};
function notifyError(error){status(error.message||String(error),true);}
function guarded(fn){return (...args)=>Promise.resolve().then(()=>fn(...args)).catch(notifyError);}
async function api(path,options){
  const response=await fetch("/api/"+path,options);
  const data=parseDocument(await response.text());
  if(!response.ok)throw Error(data.error||data.message||("Local service returned "+response.status));
  return data;
}
const post=(path,body)=>api(path,{method:"POST",headers:{"Content-Type":"application/json"},body:stringifyDocument(body)});
function download(label,value){
  const url=URL.createObjectURL(new Blob([stringifyDocument(value,2)+"\n"],{type:"application/json"}));
  const a=el("a");a.href=url;a.download=label;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
}
function exportRequest(s){
  const request=admittedDraft(s);
  if(request!==s.request){download("dfo-request.json",request);return;}
  if(s.source?.upload)return location.assign("/api/uploads/"+encodeURIComponent(s.source.upload));
  if(s.source?.library_request)return location.assign("/api/library/export?request=1&id="+encodeURIComponent(s.source.library_request));
  download("dfo-request.json",request);
}
function dialog(title,children){
  byId("dialog-title").textContent=title;byId("dialog-content").replaceChildren(...children);
  if(!byId("drawer").open)byId("drawer").showModal();
}
byId("close").addEventListener("click",()=>byId("drawer").close());
function getSession(key){
  if(!sessions.has(key))sessions.set(key,{operation:null,requestLabel:null,request:null,job:null,index:0,changed:false,
    mode:["beginner","discovery"].includes(key)?"request":library?.preferences?.mode??"request"});
  return sessions.get(key);
}
function selectOperation(s,operation){
  const request=view==="gear"?{
    ...(s.request?.character?{character:s.request.character,start_full_sp:true,
      ...(operation==="Ordinary melee encounter"?{}:{save_assumptions:true})}:{}),
    mode:{"Budget upgrades":"owned_plus_budget","Available catalog":"available_catalog",
      "Theoretical BIS":"theoretical_bis"}[operation]??"owned_only",
    ...(operation==="Budget upgrades"?{budget:{gold:0},offers:[]}:{}),
    ...(operation==="Ordinary melee encounter"?{encounter:{scenario:{},seeds:[]},spellbook:{mode:"auto_spellbook"},
      search:{secondary_metrics:["survival_rate","damage_per_sp"]}}:{})
  }:{};
  Object.assign(s,{operation,request,source:null,requestLabel:null,changed:Boolean(s.job),purchaseDraft:{},
    discoveryBudget:null,targetPending:null});
}
function currentAction(s){return views[view].operations[s.operation];}
function gearOperation(request){
  if(Array.isArray(request.encounter?.seeds))return "Ordinary melee encounter";
  return {owned_only:"Best owned",owned_plus_budget:"Budget upgrades",available_catalog:"Available catalog",
    theoretical_bis:"Theoretical BIS"}[request.mode??"owned_only"];
}
function admittedDraft(s){
  const request=s.request;
  if(currentAction(s)!=="gear optimize"||request.encounter||request.mode!=="owned_plus_budget"||
    request.search?.secondary_metrics!==undefined||s.source?.library_request)return request;
  return retainNumbers(request,{...request,search:{...request.search,secondary_metrics:["damage_per_sp"]}});
}
function filePicker(label,accept,fn){
  const button=action(label,()=>input.click());
  const input=el("input");input.type="file";input.accept=accept;input.hidden=true;
  input.addEventListener("change",guarded(async()=>{const file=input.files[0];input.value="";if(file)await fn(file);}));
  const wrap=el("span");wrap.append(button,input);return wrap;
}
async function readUpload(kind,file,query=""){
  const item=await api("import/"+kind+query,{method:"POST",headers:{"Content-Type":"application/octet-stream"},body:file});
  if(item.warnings?.length)status(item.warnings.join(" · "),true);
  return item;
}
async function saveJob(s){
  const job=s.job;
  if(!job.result)throw Error("Wait for a completed search.");
  const label=(job.requestLabel||job.action)+" · "+(job.result.result_hash||job.id).slice(0,8);
  library=await post("library/item",{job_id:job.id,label,preferences:{mode:s.mode}});
  status("Saved "+label+".");
}
function offerSnapshot(s,snapshot){
  const req=s.request||{},operation=currentAction(s);
  if(operation==="progression plan"){
    return {...req,start:{type:"current_character",character:snapshot}};
  }
  if(operation==="build replan"){
    const id=snapshot.name||snapshot.character_id||"Imported character";
    return {...req,families:[{id,start:{type:"current_character",character:snapshot}}]};
  }
  if(operation.startsWith("gear ")&&Array.isArray(req.encounter?.seeds)){
    const {character,live_observations,spellbook,locks,exclusions,encounter,...rest}=req;
    const generated=generatedMeleeTarget(encounter);
    const refreshed=generated&&generated.level!==meleeCharacterLevel({character:snapshot})?
      {scenario:{},seeds:[]}:encounter;
    return {...rest,character:snapshot,encounter:refreshed,start_full_sp:true,spellbook:{mode:"auto_spellbook"}};
  }
  if(operation.startsWith("gear ")&&!req.encounter){
    const {caster,career,inventory,character,character_file,live_observations,firmament_projection,...rest}=req;
    return {...rest,character:snapshot,save_assumptions:true,start_full_sp:true};
  }
  if(/^(gear|spell|spellbook) /.test(operation)){
    const {caster,career,inventory,character,character_file,...rest}=req;
    return {...rest,character:snapshot};
  }
  throw Error("Open Gear, Spell Lab or a current-character progression request to use a snapshot.");
}
function attachSnapshot(s,snapshot){
  s.request=retainNumbers(s.request,offerSnapshot(s,snapshot));s.source=null;s.changed=Boolean(s.job);render();
}
async function readCharacter(file,consume,saveToLibrary=false){
  let query="";
  if(file.name.toLowerCase().endsWith(".zip")){
    const {value}=await readUpload("slots",file,"?format=zip");
    const list=Array.isArray(value)?value:value.slots;
    if(!Array.isArray(list)||!list.length)throw Error("No save slots in the archive.");
    if(list.length>1){
      dialog("Choose save slot",list.map(slot=>action("Slot "+slot.slot+" · "+(slot.character_name||slot.save_name||"Character"),
        guarded(async()=>{byId("drawer").close();await finish("?format=zip&slot="+slot.slot);}))));
      return;
    }
    query="?format=zip&slot="+list[0].slot;
  }
  await finish(query);
  async function finish(suffix){
    const query=saveToLibrary?suffix+(suffix?"&":"?")+"save_as="+encodeURIComponent(file.name):suffix;
    await consume(await readUpload("character",file,query));
  }
}
async function importCharacter(file,s){
  await readCharacter(file,async ({value})=>{
    library=await api("library");status("Saved "+file.name+".");
    if(s&&s===session())attachSnapshot(s,value);
    else if(!s){await openLibrary();status("Saved "+file.name+".");}
  },true);
}
async function openLibrary(){
  library=await api("library");
  const controls=el("div",null,"actions");
  controls.append(filePicker("Import character",".zip,.json,.txt",file=>importCharacter(file,null)),
    filePicker("Open archive",".json",async file=>{
      const item=await readUpload("archive",file,"?save_as="+encodeURIComponent(file.name));
      await openLibrary();if(item.warnings?.length)status(item.warnings.join(" · "),true);
    }),filePicker("Open result",".json",async file=>{
      const {warnings}=await readUpload("result",file,"?save_as="+encodeURIComponent(file.name));
      await openLibrary();if(warnings?.length)status(warnings.join(" · "),true);
    }));
  const list=library.items.map(item=>{
    const row=el("div",null,"library-item");row.append(el("strong",item.label||item.action||"Snapshot"));
    if(item.kind==="character")row.append(action("Use character",guarded(()=>{
      if(!session()?.request)throw Error("Open a request first.");attachSnapshot(session(),item.value);byId("drawer").close();
    })));
    else row.append(action("Inspect",()=>inspectSaved(item)));
    return row;
  });
  dialog("Local library",[controls,...(list.length?list:[el("p","Saved characters and results appear here.","empty")])]);
}
function inspectSaved(item){
  const children=[];
  if(item.ruleset_hash!==meta.ruleset_hash)children.push(el("p","This result uses a different ruleset. Re-run its frozen request before comparing scores.","warning"));
  children.push(facts({action:item.action,status:item.result?.status,ruleset:item.ruleset_hash?.slice(0,12)}));
  if(item.request&&item.action&&item.action!=="firmament optimize"){
    children.push(action("Open frozen request",guarded(async()=>{
      const isDiscovery=item.request?.class_search?.profile==="spellcaster_discovery_v1";
      const match=Object.entries(views).find(([key,v])=>(key!=="discovery"||isDiscovery)&&Object.values(v.operations||{}).includes(item.action));
      if(!match)throw Error("No editor for this operation.");
      const [key,config]=match,s=getSession(key);
      const operation=(key==="gear"?gearOperation(item.request):null)??
        Object.keys(config.operations).find(name=>config.operations[name]===item.action);
      if(s.submitting)throw Error("Finish or cancel the current search before opening another request.");
      Object.assign(s,{operation,request:item.request,source:{library_request:item.id},discoveryBudget:null,purchaseDraft:{},
        requestLabel:item.label,job:null,comparisonJob:null,index:0,changed:false});
      byId("drawer").close();location.hash=key;await navigate();
    })));
  }
  if(item.result?.kind==="beginner_recommendation"&&item.ruleset_hash===meta.ruleset_hash) {
    const file=(family,checklist)=>location.assign("/api/library/export?"+new URLSearchParams(
      {id:item.id,family,...(checklist?{checklist:"1"}:{})}));
    children.push(recommendationPane(item.result,{exportFamily:key=>file(key,false),exportChecklist:key=>file(key,true)}));
  }
  if(item.action?.startsWith("gear ")&&item.result){
    const tradeoff=savedGearPane(item,meta.catalog);
    if(tradeoff)children.push(tradeoff);
  }
  const savedReplay=replayAction(item.result);
  if(savedReplay)children.push(action("Verify saved result",guarded(async()=>{
    const replay=await runAndWait(savedReplay,{library_result:item.id});
    dialog("Replay verification",[disclosure("Verification details",replay.result||replay.error),
      facts({status:replay.result?.valid?"Verified":replay.state})]);
  })));
  children.push(disclosure("Saved result",item.result),action("Export result",()=>location.assign("/api/library/export?id="+encodeURIComponent(item.id))));
  dialog(item.label||"Saved result",children);
}
byId("library").addEventListener("click",guarded(openLibrary));

const done=job=>["completed","cancelled","failed"].includes(job.state);
async function waitForJob(job,update){
  update(job);
  while(!done(job)){
    await new Promise(resolve=>setTimeout(resolve,250));
    job=await api("jobs/"+encodeURIComponent(job.id)); update(job);
  }
  return job;
}
async function runAndWait(operation,source){
  return waitForJob(await post("jobs",{action:operation,source,mode:"request",ruleset_hash:meta.ruleset_hash}),()=>{});
}
async function submit(s){
  if(s.submitting||s.comparing||s.job&&!done(s.job))return;
  if(!s.request)throw Error("Load a request first.");
  if(s.targetPending)throw Error("Wait for the selected target NPC to load.");
  if(view==="discovery"&&!s.request.class_search)throw Error("Open a discovery request with a class search.");
  if(Array.isArray(s.request.encounter?.seeds)&&currentAction(s)==="gear optimize"){
    if(!s.request.character)throw Error("Import a character for the melee encounter.");
    if(!s.request.encounter.seeds.length||!Object.keys(s.request.encounter.scenario??{}).length)
      throw Error("Choose a target NPC or open a custom encounter request.");
  }
  const controls=[...byId("content").querySelectorAll("input,textarea,select")];
  if(controls.some(node=>!node.reportValidity()))return;
  s.submitting=true;s.changed=false;s.index=0;s.tradeoffAxis=null;s.selectedBuild=null;s.comparisonJob=null;
  const frozen=admittedDraft(s),name=currentAction(s),requestLabel=s.requestLabel;
  try{
    const input=s.source&&frozen===s.request?{source:s.source}:{request:frozen};
    const job=await post("jobs",{action:name,...input,mode:s.mode,ruleset_hash:meta.ruleset_hash});
    await waitForJob(job,next=>{s.job={...next,requestLabel};if(s===session())drawResults();});
    if(s===session())status(s.job.error||pretty(s.job.state),Boolean(s.job.error));
  }finally{s.submitting=false;if(s===session())drawResults();}
}
async function compareSlower(s,row){
  if(s.submitting||s.comparing||!done(s.job))return;
  const request={schema_version:2,thoroughness:s.job.result.frozen_request.thoroughness,
    compare_slower:{class:row.class,race_id:row.race_id}};
  s.comparing=true;
  try{
    const job=await post("jobs",{action:"build recommend",request,mode:"request",ruleset_hash:meta.ruleset_hash});
    await waitForJob(job,next=>{s.comparisonJob=next;if(s===session())drawResults();});
    if(s===session())status(s.comparisonJob.error||pretty(s.comparisonJob.state),Boolean(s.comparisonJob.error));
  }finally{s.comparing=false;if(s===session())drawResults();}
}
function drawResults(){
  const s=session(),area=byId("result-area");if(!area||!s)return;
  const job=s.job,link=query=>location.assign("/api/jobs/"+encodeURIComponent(job.id)+"/export"+query);
  area.dataset.jobId=job?.id??"";
  area.dataset.state=job?.state??"";
  if(view==="beginner"&&!job){area.replaceChildren();return;}
  area.replaceChildren(resultsPane(s,{
    refresh:drawResults,cancel:guarded(async()=>{s.job={...await post("jobs/"+job.id+"/cancel",{}),requestLabel:job.requestLabel};drawResults();}),
    catalog:meta.catalog, save:guarded(()=>saveJob(s)),exportClass:i=>link("?index="+i),
    exportFamily:(name,preview=false)=>link("?"+new URLSearchParams({family:name,...(preview?{preview:"1"}:{})})),
    exportChecklist:(name,preview=false)=>link("?"+new URLSearchParams({family:name,checklist:"1",...(preview?{preview:"1"}:{})})),exportResult:()=>link(""),exportArchive:()=>link("?archive=1"),
    exportPreview:()=>link("?archive=1&preview=1"),
    compareSlower:guarded(row=>compareSlower(s,row)),
    cancelComparison:guarded(async()=>{s.comparisonJob=await post("jobs/"+s.comparisonJob.id+"/cancel",{});drawResults();}),
    exportComparison:()=>location.assign("/api/jobs/"+encodeURIComponent(s.comparisonJob.id)+"/export?archive=1"),
    replay:guarded(async()=>{const replay=await runAndWait(replayAction(job.result),{job_result:job.id});
      if(replay.error)throw Error(replay.error);dialog("Replay verification",[facts(replay.result)]);})
  }));
}
function searchEditor(s){
  const config=views[view],stage=el("div"),advanced=el("textarea",null,"mono");
  const scope=el("div",null,"scenario-band");
  const operation=select(Object.keys(config.operations).map(k=>[k,k]),s.operation,v=>{
    selectOperation(s,v);status("");render();
  });
  const discovery=view==="discovery";
  const chooseTarget=guarded(async id=>{
    const {character,encounter:previous}=s.request;
    const query=new URLSearchParams({npc:id,level:meleeCharacterLevel(s.request)});
    const ticket=Symbol();
    s.targetPending=ticket;
    try{
      const encounter=await api("gear/melee-target?"+query);
      if(s.targetPending!==ticket||s.request.character!==character||s.request.encounter!==previous)return;
      s.request=retainNumbers(s.request,{...s.request,encounter});
      s.source=null;s.changed=Boolean(s.job);
      if(s===session()){
        status("Selected "+encounter.scenario.enemies[0].id+".");
        render();
        byId("gear-melee-target")?.focus();
      }
    }catch(error){
      if(s.targetPending!==ticket||s!==session())return;
      render();
      throw error;
    }finally{
      if(s.targetPending===ticket)s.targetPending=null;
    }
  });
  function update(next,initial=false){
    s.request=retainNumbers(s.request,next);if(!initial)s.source=null;s.changed=Boolean(s.job);
    advanced.value=stringifyDocument(next,2);advanced.setCustomValidity("");
    const opened=new Set([...stage.querySelectorAll("details[open] > summary")].map(n=>n.textContent));
    stage.replaceChildren(...(discovery?discoveryEditor(next,meta.catalog,update,s.discoveryBudget):
      editors(view,next,meta.catalog,update,s.purchaseDraft??={},chooseTarget)));
    if(view==="gear"&&!next.encounter)stage.append(gearFirmamentInputs(next,firmament.list(),firmament.catalog(),
      meta.ruleset_hash,s.firmamentId,
      guarded(async id=>{
        const selected=await api("firmament/profile?id="+encodeURIComponent(id));
        if(s===session()){s.firmamentId=id;attachSnapshot(s,selected.character);}
      }), update));
    const tags=view==="creator"?["Difficulty "+(next.difficulty_points??-12),
      "HP "+(next.hp_values??[30]).join(" / "),"Magery "+(next.magicka_multiplier===null?"unlocked":(next.magicka_multiplier??3)+"× INT")]:
      [next.mode, next.encounter?.scenario?.enemies?.[0]?.id||next.encounter?.scenario?.id||next.scenario?.id||next.target?.id,
       next.budget?.gold!=null?next.budget.gold+" gold":null,
       next.checkpoints?next.checkpoints.length+" checkpoints":null,
       (next.encounter?.seeds??next.seeds)?.length?(next.encounter?.seeds??next.seeds).length+" paired seeds":null].filter(Boolean);
    scope.replaceChildren(el("strong",view==="creator"?"Class constraints":"Scenario"),...tags.map(t=>el("span",pretty(String(t)))));
    scope.hidden=!tags.length;
    for(const d of stage.querySelectorAll("details"))if(opened.has(d.firstChild.textContent))d.open=true;
    if(s.job)drawResults();
  }
  const changed=s.changed;
  update(s.request,true);
  s.changed=changed;
  advanced.addEventListener("change",()=>{
    try{const value=parseDocument(advanced.value);if(!value||Array.isArray(value)||typeof value!=="object")throw Error("A request must be an object.");update(value);}
    catch(e){advanced.setCustomValidity(e.message);advanced.reportValidity();}
  });
  const raw=el("details");raw.append(el("summary","Full request JSON"),field("Frozen request inputs",advanced));
  const run=action(discovery?"Discover builds":"Run "+(view==="creator"?"class search":view==="gear"?"gear search":s.operation.toLowerCase()),guarded(()=>submit(s)),"primary");
  const inputs=el("div",null,"actions");
  inputs.append(filePicker("Open request",".json",async file=>{
    const {value,upload_id}=await readUpload("request",file);
    s.requestLabel=file.name;s.purchaseDraft={};
    if(view==="gear")s.operation=gearOperation(value)??s.operation;
    s.discoveryBudget=discovery&&value.class_search&&value.search?.max_nodes?
      {nodes:value.search.max_nodes,panel:value.class_search.top_k??8}:null;
    update(value);s.source={upload:upload_id};status("Opened "+file.name+".");render();
  }),
    action("Export request",()=>exportRequest(s)));
  if(view==="creator")inputs.append(filePicker("Import game class",".json",async file=>{
    const {value}=await readUpload("class",file);if(!value.normalized||!value.create_legal||value.skipped?.length){
      dialog("Class validation",[disclosure("Validation details",value)]);return;
    }
    update(importedClass(value.normalized,meta.catalog,s.request));status("Imported "+value.normalized.name+". Class choices are locked.");
  }));
  if(discovery)inputs.append(filePicker("Compare a game class",".json",async file=>{
    const {value}=await readUpload("class",file);
    if(!value.normalized||!value.create_legal||value.skipped?.length){
      dialog("Class validation",[disclosure("Validation details",value)]);return;
    }
    const doc=value.normalized;
    let raceId=meta.catalog.races[0].id;
    const picker=select(meta.catalog.races.map(r=>[String(r.id),r.name]),String(raceId),v=>{raceId=Number(v);});
    dialog("Compare a game class",[field("Race for imported class",picker),action("Add comparison",guarded(()=>{
      const families=s.request.families??[],race=meta.catalog.races.find(r=>r.id===raceId);
      const base=doc.name+" · "+race.name;
      let id=base;
      for(let i=2;families.some(f=>f.id===id);i++)id=base+" ("+i+")";
      update({...s.request,families:[...families,{id,start:{type:"new_character",profile:"custom",race_id:raceId,class:doc}}]});
      byId("drawer").close();status("Added "+id+" to the paired comparison.");
    }))]);
  }));
  if(["gear","spells","progression"].includes(view))inputs.append(filePicker("Import character",".zip,.txt,.json",file=>importCharacter(file,s)));
  const mode=select(Object.keys(meta.modes).map(k=>[k,k==="request"?"Use request limits":pretty(k)]),s.mode,v=>{
    s.mode=v;if(s.job){s.changed=true;drawResults();}
  });
  return panel("Search inputs",[...(discovery?[]:[field("Operation",operation)]),scope,stage,raw,
    ...(discovery?[]:[field("Search limits",mode)]),run,inputs]);
}
function render(){
  byId("title").textContent=views[view].name;document.title=views[view].name+" · DFO Optimizer";
  for(const a of byId("navigation").children){if(a.hash==="#"+view)a.setAttribute("aria-current","page");else a.removeAttribute("aria-current");}
  const content=byId("content"),s=session();
  content.classList.toggle("beginner-flow",view==="beginner");
  if(view==="firmament"){
    content.replaceChildren(firmament.catalog()?firmament.render():el("p","Loading the Firmament catalog…","note"));
    return;
  }
  if(view==="compare"){content.replaceChildren(comparePane(library.items,compare,render,meta));return;}
  if(view==="diagnostics"){
    const coverage=meta.coverage;
    content.replaceChildren(panel("Ruleset and engine",[facts({source:meta.source_sha,ruleset:meta.ruleset_hash,
      mode:meta.mode,snapshot_verified:coverage.snapshot_verified?.length,live_verified:coverage.live_verified?.length}),
      disclosure("Native engine",meta.engine)]),panel("Mechanics registry",[table(["Mechanic","Evidence","Scope"],(coverage.mechanics||[]).map(row=>
        [row.mechanic_id,row.verification_status,noteOf(row.known_limits??row.limits??row.mode_applicability)]))]),
      panel("Benchmark evidence",[filePicker("Open benchmark JSON",".json",async file=>{
        const {value}=await readUpload("benchmark",file);
        dialog("Benchmark report",[facts({suite:value.suite,workers:value.workers,ruleset:value.ruleset_hash}),disclosure("Measured workloads",value.workloads||value)]);
      })]));return;
  }
  if(!s?.request){content.replaceChildren(el("p","Loading request…","note"));return;}
  if(view==="beginner"){
    const inputs=beginnerInputs(s,guarded(()=>submit(s)),next=>{
      const changedProfile=next.schema_version!==s.request.schema_version||Boolean(next.compare_slower)!==Boolean(s.request.compare_slower);
      s.request=next;s.source=null;s.changed=Boolean(s.job);
      if(changedProfile)render();else if(s.job)drawResults();
    });
    const out=el("div");out.id="result-area";out.className="beginner-results";
    content.replaceChildren(inputs,out);drawResults();return;
  }
  const columns=el("div",null,"columns"),out=el("div");out.id="result-area";
  columns.append(searchEditor(s),out);content.replaceChildren(columns);drawResults();
}
function noteOf(value){return typeof value==="string"?value:value==null?"—":JSON.stringify(value);}
async function navigate(){
  const key=location.hash.slice(1);view=Object.hasOwn(views,key)?key:"beginner";const s=getSession(view);
  if(view==="beginner"&&!s.request)Object.assign(s,{request:{schema_version:2,thoroughness:"standard"},operation:"Recommend My First Spellcaster",mode:"request"});
  if(views[view].operations&&!s.request)selectOperation(s,Object.keys(views[view].operations)[0]);
  render();
  if(["gear","firmament"].includes(view)){
    const requested=view;
    await firmament.refresh();
    if(requested!==view)return;
    render();
  }
  status("");
}
async function start(){
  [meta,library]=await Promise.all([api("meta"),api("library")]);
  firmament=createFirmamentWorkspace({api,post,waitForJob,done,status,guarded,readCharacter,filePicker,
    rulesetHash:meta.ruleset_hash});
  byId("source").textContent=meta.source_sha.slice(0,12);
  for(const [key,{name,icon}] of Object.entries(views)){
    const a=el("a");a.href="#"+key;const glyph=el("span",icon,"nav-icon");glyph.setAttribute("aria-hidden","true");
    a.append(glyph,el("span",name));byId("navigation").append(a);
  }
  window.addEventListener("hashchange",guarded(navigate));await navigate();
}
guarded(start)();
