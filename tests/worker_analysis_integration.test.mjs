import assert from "node:assert/strict";
import {execFileSync} from "node:child_process";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {mkdtempSync, readFileSync, rmSync} from "node:fs";
import {test} from "node:test";

const code = readFileSync("cloudflare/worker.js", "utf8");
const start = code.indexOf("async function analysisWithLiveBars(");
const end = code.indexOf("// Historical OHLC exclusively from GitHub.", start);
assert.ok(start >= 0 && end > start, "Python/live integration must exist");
const factory = new Function("bundle", "github", "count", "timestamp",
  code.slice(start, end) + "return analysisWithLiveBars;");

const current = {
  datetime: "2026-11-05 22:38:00",
  open: "158.40", high: "158.48", low: "158.39", close: "158.43"
};
const live = {
  fetched_at: "2026-11-05T13:40:00Z", freshness_ok: true,
  twelve_data_requests: 1, twelve_cache_hit: false,
  series: Object.fromEntries(["1min","5min","15min","1h","4h","1day"]
    .map(x => [x, {values: x === "1min" ? [current] : []}]))
};
function analysis(at, close) {
  return {
    instrument: "USD/JPY",
    generated_at_utc: "2026-11-05T13:41:00Z",
    analysis_asof_jst: "2026-11-05T22:41:00+09:00",
    data_quality: {
      last_confirmed_1min_start_jst: at,
      last_close: close
    },
    market_structure: { timeframe_assessments: { "1h": {state: "UP"} } }
  };
}
function analyzer(input, scheduled) {
  return factory(
    async () => live,
    async path => path.includes("analysis_live") ? input : scheduled,
    (n, defaultValue) => Number.isInteger(n) && n > 0 ? n : defaultValue,
    s => Date.parse(s.replace(" ", "T") + "+09:00")
  );
}

test("matching request-bound Python recomputation is reported current", async () => {
  const requested = {
    request_id: "mcp-test-1",
    recomputed_from_live_1min: true,
    last_confirmed_1min_start_jst: current.datetime,
    input_live_fetched_at: live.fetched_at,
    analysis: analysis(current.datetime, 158.43)
  };
  const result = await analyzer(requested, analysis("2026-11-05 22:12:00",158.39))();
  assert.equal(result.analysis_integration.python_snapshot_source, "PYTHON_ON_DEMAND");
  assert.equal(result.analysis_integration.python_snapshot_request_id,"mcp-test-1");
  assert.equal(result.analysis_integration.python_snapshot_lag_in_candles,0);
  assert.equal(result.analysis_integration.full_python_engine_recomputed_for_current_1min,true);
  assert.equal(result.analysis_integration.requires_on_demand_python_refresh,false);
});
test("outdated Python snapshot cannot be presented as current", async () => {
  const requested = {
    request_id:"mcp-test-2", recomputed_from_live_1min:true,
    last_confirmed_1min_start_jst:"2026-11-05 22:35:00",
    analysis:analysis("2026-11-05 22:35:00",158.41)
  };
  const result=await analyzer(requested,analysis("2026-11-05 22:12:00",158.39))();
  assert.equal(result.analysis_integration.python_snapshot_lag_in_candles,3);
  assert.equal(result.analysis_integration.full_python_engine_recomputed_for_current_1min,false);
  assert.equal(result.analysis_integration.no_current_signal_from_stale_python_decision,true);
});
test("fallback scheduled Python snapshot is clearly labeled", async () => {
  const result=await analyzer(null,analysis("2026-11-05 22:12:00",158.39))();
  assert.equal(result.analysis_integration.python_snapshot_source,"PYTHON_SCHEDULED");
  assert.equal(result.analysis_integration.requires_on_demand_python_refresh,true);
});
test("newer scheduled result supersedes older on-demand report",async()=>{
  const requested={request_id:"mcp-test-3",recomputed_from_live_1min:true,
    last_confirmed_1min_start_jst:"2026-11-05 22:12:00",
    analysis:analysis("2026-11-05 22:12:00",158.39)};
  const result=await analyzer(requested,analysis("2026-11-05 22:37:00",158.42))();
  assert.equal(result.analysis_integration.python_snapshot_source,"PYTHON_SCHEDULED");
});

test("release fallback excludes future and expired records and preserves live sources", () => {
  const start = code.indexOf("function releaseEvidence(");
  const end = code.indexOf("async function liveEconomicReleases", start);
  assert.ok(start >= 0 && end > start);
  const reconcile = new Function(code.slice(start, end) + "return releaseEvidence;")();
  const cutoff = Date.parse("2026-11-25T14:00:00Z");
  const available = {url:"gmo", status:"VENDOR_ACTUALS", events:[]};
  const failed = {url:"bea", status:"UNAVAILABLE", error:"HTTP 503"};
  const valid = {at_utc:"2026-11-25T13:30:00Z", official_actual:"3.3%"};
  const saved = [{url:"bea", events:[valid, {at_utc:"2026-11-25T15:00:00Z"},
    {at_utc:"2026-11-23T00:00:00Z"}]}];
  const result = reconcile([available, failed], saved, cutoff, cutoff);
  assert.equal(result.status, "PARTIAL");
  assert.deepEqual(result.sources[0], available);
  assert.equal(result.sources[1].status, "SCHEDULED_FALLBACK");
  assert.equal(result.sources[1].live_error, "HTTP 503");
  assert.deepEqual(result.sources[1].events, [valid]);
  assert.equal(reconcile([failed], saved, cutoff, cutoff).status, "SCHEDULED_FALLBACK");
  assert.equal(reconcile([failed], [], cutoff, cutoff).status, "UNAVAILABLE");
});

test("calendar reconciliation keeps forecasts separate and matches only the exact event", () => {
  const first = code.indexOf("function releaseIdentity(");
  const last = code.indexOf("function reportProjection", first);
  const join = new Function(code.slice(first, last) + "return reconcileScheduleActuals;")();
  const at = "2026-11-26T23:30:00Z";
  const schedule = {title:"Tokyo Core CPI y/y", currency:"JPY", at_utc:at,
    forecast:"3.0%", previous:"2.6%", result_status:"AWAITING_ACTUAL"};
  const release = {title:"11月東京都区部消費者物価指数(CPI、生鮮食料品除く)(前年同月比)",
    currency:"JPY", at_utc:at, vendor_actual:"2.9%", vendor_forecast:"2.9%"};
  const otherTime = {...schedule, at_utc:"2026-11-26T23:31:00Z"};
  const sources = [{url:"vendor", status:"VENDOR_ACTUALS", events:[release]}];
  const [result, untouched] = join([schedule, otherTime], sources, Date.parse(at));
  assert.equal(result.actual, "2.9%");
  assert.equal(result.result_status, "VENDOR_ACTUAL");
  assert.equal(result.forecast, "3.0%");
  assert.equal(result.alternate_forecast, "2.9%");
  assert.deepEqual(untouched, otherTime);
  assert.deepEqual(join([schedule], sources, Date.parse(at) - 1), [schedule]);
  sources[0].events.push({...release, vendor_actual:"3.1%"});
  assert.deepEqual(join([schedule], sources, Date.parse(at)), [schedule]);
});

const tfxStart = code.indexOf("function tfxAt(");
const tfxEnd = code.indexOf("async function savedMarketEvidence(", tfxStart);
const slots = code.slice(code.indexOf("const REPORT_SLOTS"), code.indexOf("const definitions"));
const timeHelpers = code.slice(code.indexOf("function timestamp"), code.indexOf("function valid"));
const tfxEvidence = new Function(slots + timeHelpers +
  code.slice(tfxStart, tfxEnd) + "return tfxEvidence;")();

test("TFX daily availability follows observation time, with weekly data independent", () => {
  const older = {trade_date: "2026-11-25", publication_date_jst: "2026-11-26",
    first_observed_at_utc: "2026-11-26T00:00:00Z", volume: 20307, open_interest: 353335};
  const newer = {trade_date: "2026-11-26", publication_date_jst: "2026-11-27",
    first_observed_at_utc: "2026-11-26T23:20:00Z", volume: 9034, open_interest: 353770};
  const weekly = {trade_date: "2026-11-17", publication_date_jst: "2026-11-24",
    first_observed_at_utc: "2026-11-24T01:40:00Z", sell_open_interest: 358202, buy_open_interest: 133289};
  const evidence = tfxEvidence({schema_version: 1, market: "TFX Click 365", symbol: "USD/JPY",
    unit: "contracts", contract_size_usd: 10000,
    daily: {history: [older, newer], status: "SOURCE_VERIFIED", checked_at_utc: "2026-11-26T23:21:00Z"},
    weekly: {history: [weekly], status: "SCHEDULED_FALLBACK", checked_at_utc: "2026-11-26T23:21:00Z"},
  }, Date.parse("2026-11-27T00:00:00Z"));
  assert.equal(evidence.report_windows["06"].daily.latest.volume, 20307);
  assert.equal(evidence.report_windows["09"], undefined);
  assert.equal(evidence.report_windows["0830"].daily.latest.volume, 9034);
  assert.equal(evidence.report_windows["1330"], undefined);
  assert.equal(evidence.daily.status, "LATEST_PUBLISHED");
  assert.equal(evidence.weekly.status, "SCHEDULED_FALLBACK");
  assert.equal(evidence.weekly.latest.sell_open_interest, 358202);
  assert.equal(evidence.report_windows["06"].weekly.latest.buy_open_interest, 133289);
});

const scheduledStart = code.indexOf("function reportProjection");
const scheduledEnd = code.indexOf("async function handleMCP", scheduledStart);
const {reportBounds, reportWindow, scheduledReport, priorReportComparison} = new Function(
  slots + timeHelpers + code.slice(code.indexOf("const NY_SESSION_CLOCK"), code.indexOf("function completed")) +
  code.slice(scheduledStart, scheduledEnd) + "return {reportBounds, reportWindow, scheduledReport, priorReportComparison};"
)();

test("London opening observes UK summer time and intraday slots use JST", () => {
  assert.equal(new Date(reportBounds("2026-07-08", "06").start).toISOString(), "2026-07-07T07:00:00.000Z");
  assert.equal(new Date(reportBounds("2026-12-04", "06").start).toISOString(), "2026-12-03T08:00:00.000Z");
  assert.equal(new Date(reportBounds("2026-12-04", "1330").start).toISOString(), "2026-12-03T23:30:00.000Z");
  const winterMonday = reportBounds("2026-12-07", "06");
  assert.equal(new Date(winterMonday.start).toISOString(),"2026-12-04T08:00:00.000Z");
  assert.equal(new Date(winterMonday.end).toISOString(),"2026-12-04T22:00:00.000Z");
  const summerMonday = reportBounds("2026-07-06", "06");
  assert.equal(new Date(summerMonday.start).toISOString(),"2026-07-03T07:00:00.000Z");
  assert.equal(new Date(summerMonday.end).toISOString(),"2026-07-03T21:00:00.000Z");
});

test("report window requires all minutes and distinguishes weekly closure", () => {
  const start = Date.parse("2026-12-04T06:00:00+09:00");
  const report_minutes = Array.from({length:151}, (_, i) => ({
    datetime: new Date(start + (i - 1) * 60000 + 32400000).toISOString().slice(0,19).replace("T"," "),
    close:160+i/100, high:160+i/100, low:160+i/100
  }));
  const data = {fetched_at:"2026-12-04T08:30:02+09:00", market_session_status:"OPEN",
    latest_confirmed_1min_bar:report_minutes.at(-1).datetime, report_minutes};
  const complete = reportWindow(data,"0830");
  assert.equal(complete.status,"COMPLETE");
  assert.equal(complete.bars,150);
  assert.equal(complete.change_pips,150);
  const early = reportWindow({...data, fetched_at:"2026-12-04T08:29:30+09:00", report_minutes:report_minutes.slice(0,-1)},"0830");
  assert.equal(early.status,"PENDING_WINDOW");
  assert.equal(early.missing_bars,0);
  assert.equal(early.unconfirmed_bars,1);
  assert.equal(Object.hasOwn(early,"change_pips"),false);
  const interiorGap = reportWindow({...data, report_minutes:report_minutes.filter((_,i) => i!==40)},"0830");
  assert.equal(interiorGap.status,"INCOMPLETE_WINDOW");
  assert.equal(interiorGap.missing_bars,1);
  assert.equal(interiorGap.change_pips,150);
  assert.equal(interiorGap.observed_range_pips,149);
  assert.equal(reportWindow({...data, fetched_at:"2026-12-06T08:30:00+09:00",
    market_session_status:"WEEKLY_CLOSED"},"0830").status,"WEEKLY_CLOSED");
});

test("scheduled blocks have one candle identity, and overseas outlook survives text projection", async () => {
  const data = {fetched_at:"2026-12-06T06:00:00+09:00", market_session_status:"WEEKLY_CLOSED",
    latest_confirmed_1min_bar:"2026-12-05 06:59:00", report_minutes: [], series:{},
    live_overlay:{latest_close:160.7}, analysis_integration:{python_computed_at_utc:"2026-12-05T21:00:00Z"},
    analysis:{market_structure:{visible_chart:{version:"2.0", windows:{},limit_candidates:{A:{},B:{}}}},
      decision:{conditional_outlook:{"24h":{samples:27}}}}, macro_evidence:{}};
  for (const profile of ["06","0830","1330"]) {
    const result = await scheduledReport(data, profile, async () => { throw Error("not found"); });
    assert.equal(result.structuredContent, undefined);
    const blocks = result.content.map(item => JSON.parse(item.text));
    assert.deepEqual(blocks.map(item => item.section), ["technical",
      ...(profile === "06" ? [] : ["prior_report_comparison", ...(profile === "1330" ? ["limit_candidates"] : [])]), "macro","markets","audit","delivery"]);
    assert.equal(new Set(blocks.map(item => item.snapshot_id)).size,1);
    assert.ok(blocks.every(item => item.latest_confirmed_1min_bar === data.latest_confirmed_1min_bar));
    assert.equal(blocks[0].data.historical_range_statistics?.["24h"]?.samples, profile === "06" ? 27 : undefined);
    assert.equal(blocks.some(item => item.section === "limit_candidates"),profile === "1330");
  }
});

test("morning attaches both hourly chart windows and rejects an image newer than the adopted candle", async () => {
  const adopted = "2026-12-09 08:29:00";
  const image = {timeframe: "1h", last_bar: "2026-12-09 07:00:00", png_base64: "iVBORw0KGgo="};
  const data = {fetched_at:"2026-12-09T08:30:00+09:00", market_session_status:"OPEN",
    latest_confirmed_1min_bar:adopted, report_minutes:[], series:{}, live_overlay:{latest_close:160.75},
    analysis_integration:{}, analysis:{market_structure:{timeframe_assessments:{
      "1h":{last_complete_bar:"2026-12-09 07:00:00"}}},decision:{}}, macro_evidence:{},
    context_charts:{charts:{"1h_long":{...image,period:"6 weeks"},
      "1h_short":{...image,period:"48 hours"},
      "4h":{...image,timeframe:"4h",last_bar:"2026-12-09 09:00:00"}}}};
  const {content} = await scheduledReport(data,"0830",async () => { throw Error("not found"); });
  const technical = JSON.parse(content[0].text).data;
  assert.equal(technical.context_charts["1h_long"].image_index, 0);
  assert.equal(technical.context_charts["1h_short"].image_index, 1);
  assert.equal(technical.context_charts["1h_short"].status, "MATCHED_CONFIRMED_BAR");
  assert.equal(technical.context_charts["4h"].status, "OUTSIDE_ADOPTED_SNAPSHOT");
  assert.equal(content.filter(item => item.type === "image").length, 2);
});

test("afternoon compares the adopted morning candle and records minute evidence", async () => {
  const prior = {schema_version:1, profile:"0830", report_date_jst:"2026-12-04",
    snapshot_id:"a".repeat(64), adopted_bar:"2026-12-04 08:27:00", close:160.20,
    displayed_bands:[{side:"support", low:160.10, high:160.15}]};
  const bar = (minute, low, high, close) => ({datetime:`2026-12-04 08:${minute}:00`,low,high,close});
  const data = {fetched_at:"2026-12-04T13:28:00+09:00",
    latest_confirmed_1min_bar:"2026-12-04 08:30:00", live_overlay:{latest_close:160.09},
    report_minutes:[bar(28,160.12,160.22,160.16),bar(29,160.08,160.17,160.09),bar(30,160.07,160.11,160.09)]};
  const captured = await priorReportComparison(data,"1330", async path => {
    assert.equal(path,"report_snapshots/2026-12-04/delivered-0830.json");
    return prior;
  });
  assert.equal(captured.status,"COMPLETE");
  assert.equal(captured.change_pips,-11);
  assert.equal(captured.prior_band_observations[0].first_touch,"2026-12-04 08:28:00");
  assert.equal(captured.prior_band_observations[0].first_close_beyond,"2026-12-04 08:29:00");
  assert.equal(captured.prior_band_observations[0].first_retest_close_beyond,"2026-12-04 08:30:00");
  assert.equal((await priorReportComparison({...data, report_minutes:data.report_minutes.slice(1)},
    "1330", async () => prior)).status,"INCOMPLETE_PRICE_HISTORY");
  assert.equal((await priorReportComparison(data,"1330", async () => ({...prior, report_date_jst:"2026-12-03"}))).status,
    "PRIOR_REPORT_INVALID");
});

test("one scheduled response is saved and read by the following slot without re-fetching prices", async t => {
  const root = mkdtempSync(join(tmpdir(),"usdjpy-report-test-"));
  t.after(() => rmSync(root,{recursive:true,force:true}));
  const opening = "2026-12-04 05:58:00";
  const priorData = {fetched_at:"2026-12-04T05:59:03+09:00", market_session_status:"OPEN",
    latest_confirmed_1min_bar:opening, report_minutes:[], series:{},
    live_overlay:{last_confirmed_1min_start_jst:opening, latest_close:160.20},
    analysis_integration:{python_computed_at_utc:"2026-12-03T20:59:03Z"},
    analysis:{market_structure:{},decision:{}}, macro_evidence:{}};
  const payload = {mcp_result:await scheduledReport(priorData,"06",async () => null),
    displayed_bands:[{side:"support",low:160.10,high:160.15}]};
  const archive = input => execFileSync("python3",["scripts/record_delivered_report.py","--root",root],
    {input:JSON.stringify(input), encoding:"utf8", stdio:["pipe","pipe","pipe"]}).trim();
  const delivery = payload.mcp_result.content.map(item => JSON.parse(item.text))
    .find(block => block.section === "delivery").data;
  const queued = {delivery, displayed_bands:payload.displayed_bands};
  const path = archive(payload);
  assert.equal(archive(queued),path);
  assert.equal(archive(payload),path);
  assert.throws(() => archive({...payload, displayed_bands:[]}),/different record/);
  const corrupted = structuredClone(payload);
  const mixedBlock = JSON.parse(corrupted.mcp_result.content[1].text);
  mixedBlock.snapshot_id = "a".repeat(64);
  corrupted.mcp_result.content[1].text = JSON.stringify(mixedBlock);
  assert.throws(() => archive(corrupted),/Mixed report snapshots/);

  const next = await scheduledReport({...priorData, fetched_at:"2026-12-04T08:28:00+09:00",
    latest_confirmed_1min_bar:"2026-12-04 08:27:00", live_overlay:{latest_close:160.45}}, "0830",
    async () => JSON.parse(readFileSync(path,"utf8")));
  const comparison = next.content.map(x => JSON.parse(x.text))
    .find(x => x.section === "prior_report_comparison").data;
  assert.equal(comparison.base_bar,opening);
  assert.equal(comparison.change_pips,25);
  assert.equal(comparison.status,"INCOMPLETE_PRICE_HISTORY");
  const waitingForArchive = await priorReportComparison({
    ...priorData, fetched_at:"2026-12-04T08:28:00+09:00",
    latest_confirmed_1min_bar:"2026-12-04 08:27:00", live_overlay:{latest_close:160.45}
  }, "0830", async path => {
    if (path.startsWith("report_snapshots/")) throw Error("Not archived yet");
    assert.equal(path,"control/report_deliveries/2026-12-04-06.json");
    return queued;
  });
  assert.equal(waitingForArchive.prior_source,"DELIVERY_INBOX");
  assert.equal(waitingForArchive.change_pips,25);
});

test("Monday comparisons exclude the known weekly closure from expected candles", async () => {
  const prior = {schema_version:1, profile:"06", report_date_jst:"2026-12-07",
    snapshot_id:"a".repeat(64), adopted_bar:"2026-12-05 06:59:00", close:160.20, displayed_bands:[]};
  const base = {datetime:prior.adopted_bar, close:160.20};
  const start = Date.parse("2026-12-07T07:00:00+09:00");
  const bars = Array.from({length:90}, (_, i) => ({
    datetime: new Date(start + i * 60000 + 32400000).toISOString().slice(0,19).replace("T"," "),
    close:160.24,high:160.25,low:160.22
  }));
  const d = {fetched_at:"2026-12-07T08:30:01+09:00", market_session_status:"OPEN",
    latest_confirmed_1min_bar:bars.at(-1).datetime, live_overlay:{latest_close:160.24},
    report_minutes:[base,...bars]};
  const fixed = reportWindow(d,"0830");
  const actual = await priorReportComparison(d,"0830",async () => prior);
  assert.equal(fixed.status,"COMPLETE");
  assert.equal(fixed.scheduled_start_jst,"2026-12-07 06:00:00");
  assert.equal(fixed.start_jst,"2026-12-07 07:00:00");
  assert.equal(fixed.base_bar,prior.adopted_bar);
  assert.equal(actual.status,"COMPLETE");
  assert.equal(actual.expected_open_bars,90);
  assert.equal(actual.change_pips,4);
});
