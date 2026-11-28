import {action,el,field,format,graph,panel,select,spellElements,spellRanges,table} from "./view.js";

const value=(row,key)=>row?.metrics?.[key];
const axisValue=(axis,score)=>axis.id==="survival_rate"&&Number.isFinite(score)?
  new Intl.NumberFormat(undefined,{style:"percent",maximumFractionDigits:2}).format(score):format(score);
const focus=id=>(document.querySelector("dialog[open] #"+id)??document.getElementById(id))?.focus();

export function gearSpellLabels(request){
  const character=request?.character;
  const records=character?.observations?.spells?.records??character?.spells;
  const names=new Map(), counts=new Map();
  if(Array.isArray(records))for(const record of records){
    if(!Number.isInteger(record?.index)||typeof record.name!=="string"||!record.name.trim())continue;
    const name=record.name.trim();
    names.set("known/"+record.index,name);
    counts.set(name,(counts.get(name)??0)+1);
  }
  return row=>{
    if(row?.casting_policy?.length)return row.casting_policy.map(id=>{
      const name=names.get(id);
      if(!name)return id;
      return counts.get(name)===1?name:name+" ("+id+")";
    }).join(" → ");
    const recipe=row?.spell;
    if(!recipe)return "";
    return [recipe.effect_id==="4,0"?"Damage Health":"Spell Maker recipe",
      spellElements[recipe.element],spellRanges[recipe.range_type]].filter(Boolean).join(" · ");
  };
}

function legacyFrontiers(rows){
  return {
    primary:{id:"dps",label:"Expected target HP lost per recast second"},
    frontiers:[{
      metric:{id:"damage_per_sp",label:"Damage per SP",direction:"max"},
      candidate_ids:rows.flatMap((row,i)=>Number.isFinite(value(row,"damage_per_sp"))?[row.id??i]:[])
    }],
    baseline_id:rows[0]?.id??0
  };
}

function visiblePoints(points,selected,bestSecondary){
  const limit=150;
  if(points.length<=limit)return points;
  const keep=new Set([points[0],bestSecondary,selected]);
  for(let i=0;i<limit-3;i++)keep.add(points[Math.round(i*(points.length-1)/(limit-4))]);
  return points.filter(i=>keep.has(i));
}

function deltas(metrics,baseline,current){
  return table(["Metric","Highest DPS setup","Selected setup","Change"],metrics.map(axis=>{
    const before=value(baseline,axis.id),after=value(current,axis.id);
    const delta=!Number.isFinite(before)||!Number.isFinite(after)?"—":axis.id==="survival_rate"?
      format((after-before)*100)+" pp":format(after-before);
    return [axis.label,axisValue(axis,before),axisValue(axis,after),delta];
  }));
}

export function gearTradeoff(result,rows,state,pick,refresh,spellLabel){
  const {primary,frontiers,baseline_id}=result.tradeoffs??legacyFrontiers(rows);
  if(!frontiers.length)return panel("Gear tradeoffs",[]);
  const indexes=new Map(rows.map((row,i)=>[row.id??i,i]));
  const edges=frontier=>frontier.candidate_ids.map(id=>indexes.get(id)).filter(i=>i!==undefined)
    .sort((a,b)=>value(rows[b],primary.id)-value(rows[a],primary.id));
  const active=frontiers.find(f=>f.metric.id===state.tradeoffAxis)??frontiers[0];
  const metric=active.metric,points=edges(active);
  const headline=[{...primary,label:"DPS"}, {id:"damage_per_sp",label:"Damage per SP"},
    {id:"survival_rate",label:"Survival rate"}].filter(axis=>rows.some(row=>Object.hasOwn(row.metrics??{},axis.id)));
  const comparison=new Map([...headline,...frontiers.map(f=>f.metric)].map(axis=>[axis.id,axis]));
  const columns=headline.some(axis=>axis.id===metric.id)?headline:[...headline,metric];
  const showSpell=rows.some(row=>row.spell||row.casting_policy?.length);
  const controls=el("div",null,"row");
  const axis=select(frontiers.map(f=>[f.metric.id,f.metric.label]),metric.id,id=>{
    state.tradeoffAxis=id;
    const next=edges(frontiers.find(f=>f.metric.id===id));
    const index=next.includes(state.index)?state.index:next[0];
    if(index!==undefined)pick(index);else refresh();
    focus("gear-secondary-axis");
  });
  axis.id="gear-secondary-axis";
  controls.append(field("Secondary axis",axis));
  const elements=[controls];
  if(!points.length){
    elements.push(el("p",active.reason??"This metric is undefined for the retained setups.","note"));
    return panel("Gear tradeoffs",elements);
  }
  const descending=metric.direction!=="min";
  const bestSecondary=points.reduce((best,i)=>{
    const delta=value(rows[i],metric.id)-value(rows[best],metric.id);
    return (descending?delta>0:delta<0)?i:best;
  });
  const selected=points.includes(state.index)?state.index:points[0];
  state.index=selected;
  const choose=(label,index,key)=>{
    const button=action(label,()=>{
      pick(index);
      focus(key);
    });
    button.id=key;
    button.setAttribute("aria-pressed",String(index===selected));
    return button;
  };
  const endpointLabel=metric.label.replace(/^[A-Z](?=[a-z])/,first=>first.toLowerCase());
  const baselineIndex=indexes.get(baseline_id);
  const highest=baselineIndex===undefined||value(rows[baselineIndex],primary.id)===value(rows[points[0]],primary.id)?
    "Highest DPS":"Highest DPS with this metric";
  controls.append(choose(highest,points[0],"gear-highest-dps"),
    choose((descending?"Highest ":"Lowest ")+endpointLabel,bestSecondary,"gear-secondary-endpoint"));
  const sampled=visiblePoints(points,selected,bestSecondary);
  elements.push(graph(sampled.map(i=>rows[i]),primary.id,metric.id,sampled.indexOf(selected),i=>pick(sampled[i]),{
    x:{label:primary.label,format:v=>axisValue(primary,v),zeroBased:true},
    y:{label:metric.unit&&metric.unit!=="%"?metric.label+" ("+metric.unit+")":metric.label,
      format:v=>axisValue(metric,v),zeroBased:true},
    name:(row,i)=>["Setup "+(sampled[i]+1),spellLabel(row)].filter(Boolean).join(" · ")
  }));
  if(sampled.length<points.length)elements.push(el("p","Showing "+sampled.length+" of "+points.length+" points on the chart.","note"));
  const lo=Math.floor(points.indexOf(selected)/25)*25,visible=points.slice(lo,lo+25);
  const selectedRow=rows[selected];
  const survived=selectedRow.metrics?.survived_trials, trials=selectedRow.metrics?.trials;
  if(Number.isInteger(survived)&&Number.isInteger(trials))
    elements.push(el("p","Survived "+survived+" of "+trials+" trials ("+
      axisValue({id:"survival_rate"},selectedRow.metrics.survival_rate)+")","note"));
  elements.push(el("h3","Retained options"),el("p","Frontier points "+(lo+1)+"–"+(lo+visible.length)+" of "+points.length,"note"),
    table(["Setup",...(showSpell?["Spell to use"]:[]),...columns.map(axis=>axis.label)],visible.map(i=>[
      choose("Setup "+(i+1),i,"gear-setup-"+i),...(showSpell?[spellLabel(rows[i])||"—"]:[]),
      ...columns.map(axis=>axisValue(axis,value(rows[i],axis.id)))
    ])));
  if(lo>0)elements.push(action("Previous tradeoff points",()=>pick(points[lo-1])));
  if(lo+25<points.length)elements.push(action("Next tradeoff points",()=>pick(points[lo+25])));
  elements.push(deltas([...comparison.values()],rows[indexes.get(baseline_id)??0],rows[selected]));
  return panel("Gear tradeoffs",elements);
}
