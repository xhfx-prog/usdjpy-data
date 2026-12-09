import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
const text=readFileSync("cloudflare/worker.js","utf8");
const a=text.indexOf("async function analysisWithFreshPython(");
const b=text.indexOf("// Historical OHLC exclusively from GitHub.",a);
assert.ok(a>=0 && b>a,"Inline Python integration source exists");
const make=new Function("bundle","history","merge","count","Request","recentMinuteArchive","confirmedDaily","pack","aggregate","MAX","completed","fxSessionOpen","nativeReportFrames","timestamp",
 text.slice(a,b)+"return analysisWithFreshPython;");
const candle={datetime:"2026-11-05 23:47:00",open:"158.20",high:"158.30",low:"158.19",close:"158.25"};
const base={symbol:"USD/JPY",latest_confirmed_1min_bar:candle.datetime,
 fetched_at:"2026-11-05T14:49:00Z",freshness_ok:true,twelve_data_requests:1,twelve_cache_hit:false,
 series:Object.fromEntries(["1min","5min","15min","1h","4h","1day"].map(interval=>
 [interval,{values:interval==="1min"?[candle]: interval==="1h"?Array(200).fill(candle):
 interval==="1day"?Array(150).fill(candle):[],returned_bars:1}]))};
function instantiate(pyResult, native = {frames:{},requests:0,status:{}}){
 const calls=[];
 const engine=make(async()=>base,async()=>({values:Array(1000).fill(candle)}),
  (a,b)=>a.concat(b), (v,d)=>v??d,Request,async()=>[candle],rows=>rows,
  (interval,rows,size)=>({interval,values:rows.slice(0,size),returned_bars:Math.min(size,rows.length)}),
  rows=>rows,2000,rows=>rows,()=>true,async()=>native,value=>Date.parse(value.replace(" ","T")+"+09:00"));
 const env={PYTHON_ANALYZER:{fetch:async request=>{
   calls.push(JSON.parse(await request.text()));
   return typeof pyResult === "function" ? pyResult(calls) : Response.json(pyResult);
 }}};
 return {call:(args={})=>engine(env,args),calls};
}
test("one MCP call returns inline Python computation on identical confirmed minute",async()=>{
 const report={execution:"CLOUDFLARE_PYTHON_WORKER_INLINE",full_python_engine_recomputed:true,
   analysis_input_latest_confirmed_1min_start_jst:candle.datetime,
   input_bar_counts:{"1min":500,"1h":1200,"1day":150},
   analysis:{generated_at_utc:"2026-11-05T14:49:00Z",data_quality:{
     last_confirmed_1min_start_jst:candle.datetime,last_close:Number(candle.close)}}};
 const instance=instantiate(report);
 const result=await instance.call();
 assert.equal(instance.calls.length,1);
 assert.equal(instance.calls[0].source,"USDJPY_MCP_FRESH_BUNDLE");
 assert.equal(instance.calls[0]["1min"].length,2,"merges retained minute archive");
 assert.equal(result.analysis_integration.full_python_engine_recomputed_for_current_1min,true);
 assert.equal(result.analysis_integration.python_snapshot_lag_in_candles,0);
 assert.equal(result.analysis_integration.requires_on_demand_python_refresh,false);
 assert.deepEqual(result.analysis,report.analysis);
 assert.equal(result.python_analysis_snapshot,undefined);
 assert.ok(Object.values(result.series).every(series=>series.returned_bars===1));
 assert.equal(instance.calls[0]["1day"].length,1150,"requested output count does not cap Python input");
 const detailed=await instance.call({hourly_bars:3,daily_bars:2});
 assert.equal(detailed.series["1h"].returned_bars,3);
 assert.equal(detailed.series["1day"].returned_bars,2);
});
test("reject Python output referencing an older minute",async()=>{
 const report={execution:"CLOUDFLARE_PYTHON_WORKER_INLINE",full_python_engine_recomputed:true,
 analysis_input_latest_confirmed_1min_start_jst:"2026-11-05 23:46:00",
 analysis:{data_quality:{last_confirmed_1min_start_jst:"2026-11-05 23:46:00",last_close:158.25}}};
 await assert.rejects(instantiate(report).call(),/VALIDATION_FAILED/);
});
test("fail closed when private Python service is unavailable",async()=>{
 const engine=make(async()=>base,async()=>({values:[]}),()=>[],(v,d)=>v??d,Request,async()=>[]);
 await assert.rejects(engine({},{}),/SERVICE_BINDING_MISSING/);
});

test("validate and merge six daily minute partitions without extra Twelve Data calls",async()=>{
 const first=text.indexOf("async function recentMinuteArchive()");
 const last=text.indexOf("// Real-time full canonical Python evaluation",first);
 assert.ok(first>=0 && last>first);
 const makeArchive=new Function("github","saved","merge",
    text.slice(first,last)+"return recentMinuteArchive;");
 const dates=Array.from({length:6},(_,i)=>"2026-11-"+String(6-i).padStart(2,"0"));
 let savedCalls=0;
 const getter=async path=>({sessions:dates.map(x=>({
     path:"data/history_1min/"+x+".json"
 }))});
 const saved=async path=>{
     savedCalls++;
     return [{datetime:path.slice(-15,-5)+" 00:00:00",open:"158",high:"158",low:"158",close:"158"}];
 };
 const merger=(a,b)=>[...a,...b].sort((x,y)=>y.datetime.localeCompare(x.datetime));
 const archive=makeArchive(getter,saved,merger);
 const rows=await archive();
 assert.equal(savedCalls,6);
 assert.equal(rows.length,6);
 assert.equal(rows[0].datetime.slice(0,10),"2026-11-06");
});
test("reject any minute archive partition with traversal or invalid date",async()=>{
 const first=text.indexOf("async function recentMinuteArchive()");
 const last=text.indexOf("// Real-time full canonical Python evaluation",first);
 const makeArchive=new Function("github","saved","merge",
    text.slice(first,last)+"return recentMinuteArchive;");
 for(const path of ["data/history_1min/../../bad.json","data/history_1min/2026-11-xx.json"]){
   const archive=makeArchive(async()=>({sessions:[{path}]}),
     async()=>{throw Error("Unexpected archive fetch");},(a,b)=>a.concat(b));
   await assert.rejects(archive(),/UNSAFE_MINUTE_ARCHIVE_PATH/);
 }
});

test("weekly FX closure boundaries reject weekend candles in both DST regimes",()=>{
 const start=text.indexOf("const NY_SESSION_CLOCK");
 const end=text.indexOf("function completed",start);
 const {fxSessionOpen,fxBarOpen}=new Function(text.slice(start,end)+"return {fxSessionOpen,fxBarOpen};")();
 for(const [t,expected] of [
 ["2026-11-27T21:59:00Z",true],["2026-11-27T22:00:00Z",false],
 ["2026-11-29T03:08:00Z",false],["2026-11-29T21:59:00Z",false],
 ["2026-11-29T22:00:00Z",true],["2026-07-10T20:59:00Z",true],
 ["2026-07-10T21:00:00Z",false],["2026-07-12T21:00:00Z",true]]){
 assert.equal(fxSessionOpen(Date.parse(t)),expected,t);
 assert.equal(fxBarOpen(Date.parse(t),1),expected,t);
 }
 assert.equal(fxBarOpen(Date.parse("2026-11-27T21:30:00Z"),60),false);
});

test("CPU retry keeps the current reference and labels the shorter history",async()=>{
 const report={execution:"CLOUDFLARE_PYTHON_WORKER_INLINE",full_python_engine_recomputed:true,
  analysis_input_latest_confirmed_1min_start_jst:candle.datetime,
  analysis:{data_quality:{last_confirmed_1min_start_jst:candle.datetime,last_close:Number(candle.close)}}};
 const instance=instantiate(calls=>calls.length===1
  ? new Response("Python Worker exceeded CPU time limit",{status:503})
  : Response.json(report));
 const result=await instance.call({profile:"06"});
 assert.equal(instance.calls.length,2);
 assert.deepEqual(instance.calls[1]["1h"],instance.calls[0]["1h"]);
 assert.equal(instance.calls[1].latest_confirmed_1min_bar,candle.datetime);
 assert.equal(instance.calls[1]["1day"].length,250);
 assert.equal(result.analysis_integration.python_history_profile,"LIVE_CPU_REDUCED");
});

test("scheduled Python CPU failure returns confirmed prices and discloses missing analysis", async () => {
 const instance=instantiate(()=>new Response("Python Worker exceeded CPU time limit",{status:503}));
 const result=await instance.call({profile:"1330"});
 assert.equal(instance.calls.length,2);
 assert.equal(result.live_overlay.latest_close,158.25);
 assert.equal(result.analysis_integration.python_analysis_status,"PYTHON_CPU_LIMIT");
 assert.equal(result.analysis_integration.python_snapshot_lag_in_candles,null);
 assert.equal(result.analysis_integration.full_python_engine_recomputed_for_current_1min,false);
 assert.deepEqual(result.analysis.market_structure,{});
});

test("scheduled calls pass native candles through and track upstream request counts", async () => {
 const native = {frames:{"4h":[candle]},requests:2,status:{"4h":"TWELVE_DATA_NATIVE"}};
 const reply={execution:"CLOUDFLARE_PYTHON_WORKER_INLINE",full_python_engine_recomputed:true,
   analysis_input_latest_confirmed_1min_start_jst:candle.datetime,native_frames_used:["4h"],
   analysis:{data_quality:{last_confirmed_1min_start_jst:candle.datetime,last_close:Number(candle.close)}}};
 const instance=instantiate(reply,native);
 const result=await instance.call({profile:"1330"});
 assert.deepEqual(instance.calls[0].native_frames,native.frames);
 assert.deepEqual(result.analysis_integration.python_native_frames_used,["4h"]);
 assert.equal(result.twelve_data_requests,3);
 assert.deepEqual(result.series["4h"].values,[candle]);
});

test("afternoon keeps archived direction separate from the confirmed live candle", async () => {
 const captured = {...candle, datetime: "2026-11-05 23:49:00"};
 const snapshot = {instrument:"USD/JPY",
   data_quality:{last_confirmed_1min_start_jst:candle.datetime},
   market_structure:{timeframe_assessments:{"1h":{state:"UP",last_complete_bar:"2026-11-05 22:00:00"}}}};
 const makeAfternoon = new Function("minuteData","github","requireFreshMinuteData","fxSessionOpen","timestamp","pack",
   text.slice(text.indexOf("async function afternoonAnalysis("), text.indexOf("function afternoonSwingObservations(")) +
   "return afternoonAnalysis;");
 const run = makeAfternoon(async () => ({rows:[captured],freshnessOK:true,calls:1}), async () => snapshot,
   () => {}, () => true, value => Date.parse(value.replace(" ","T")+"+09:00"), () => ({}));
 const result = await run({});
 assert.equal(result.latest_confirmed_1min_bar,captured.datetime);
 assert.equal(result.analysis_integration.python_evaluations,0);
 assert.deepEqual(result.analysis.market_structure,{});
 assert.equal(result.scheduled_reference.status,"HISTORICAL_CONTEXT_ONLY");
 assert.equal(result.scheduled_reference.age_minutes,2);
 assert.equal(result.scheduled_reference.frames["1h"].state,"UP");
 snapshot.data_quality.last_confirmed_1min_start_jst = "2026-11-05 23:50:00";
 assert.equal((await run({})).scheduled_reference.status,"UNAVAILABLE");
});

test("A and B are detected independently and remain visible with or without a morning report", () => {
 const makeBands = new Function("timestamp", text.slice(text.indexOf("function afternoonSwingObservations("),
   text.indexOf("// Real-time full canonical Python evaluation")) + "return observationBands;");
 const classify = makeBands(Number);
 const step = 300000;
 const swings = [{side:"low",price:160.09,at_jst:"09:05"}, {side:"low",price:160.10,at_jst:"10:10"}];
 const history = Array.from({length:46}, (_, i) => ({datetime:String(i * step),
   low:[3,17,31].includes(i) ? 160 : 160.16, high:160.24, close:160.19}));
 const result = classify(swings, history, 160.20, {prior_band_observations:[]});
 assert.equal(result.A.length,1);
 assert.equal(result.B[0].samples,3);
 assert.equal(result.B[0].median_favorable_pips,23.5);
 assert.ok(result.B[0].high < result.A[0].low);
 assert.deepEqual(classify([], history, 160.20, {}).B.map(b => b.samples), [3]);
 assert.equal(classify(swings, [], 160.20, {}).A.length, 1);
 const overlap = classify(swings, history, 160.20, {prior_band_observations:[
   {side:"support",low:160.08,high:160.11}
 ]});
 assert.equal(overlap.A[0].overlaps_prior_band, true);
 assert.equal(overlap.B[0].overlaps_prior_band, false);
 const unavailable = classify(swings, history, 160.20, {});
 assert.equal(unavailable.status,"PRIOR_BANDS_UNAVAILABLE");
 assert.equal(unavailable.A[0].overlaps_prior_band, null);
 assert.equal(unavailable.B[0].samples, 3);
});
