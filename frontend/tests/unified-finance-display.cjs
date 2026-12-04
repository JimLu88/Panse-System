const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');

const source = fs.readFileSync(path.join(__dirname, '../src/api/unifiedFinance.ts'), 'utf8');
const code = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } }).outputText;
function loadModule(environment = {}) {
const moduleResult = { exports: {} };
vm.runInNewContext(code, {
  ...environment,
  exports: moduleResult.exports, module: moduleResult, URL,
  require(name) {
    assert.equal(name, './base');
    return { api: new Proxy({}, { get() { throw new Error('No network is allowed in display tests'); } }) };
  },
});
return moduleResult.exports;
}
const { firstFinanceAmount, formatFinanceCents, safeFinanceLink, financeStatusFingerprint, editFinanceNoteDraft, restoreFinanceNoteDrafts } = loadModule();
const { financeBatchReviewState, financeResultReviewState } = loadModule();
const { financeAccountAmount } = loadModule();
let passed = 0;
function test(name, fn) { fn(); passed += 1; console.log(`PASS ${name}`); }

test('verified incomplete accounts show calculation review instead of perpetual preparation', () => {
  for (const state of ['financial_blocked','verified_preview']) {
    assert.equal(financeBatchReviewState({id:9,status:'draft',verification:{state,difference_count:0}}),state);
    assert.equal(financeBatchReviewState({id:9,status:'draft',verification:{state,difference_count:1}}),'draft');
    assert.equal(financeBatchReviewState({id:9,status:'draft',verification:{state}}),'draft');
  }
  assert.equal(financeBatchReviewState({id:9,status:'draft',verification:{state:'awaiting_feishu'}}),'awaiting_feishu');
  assert.equal(financeBatchReviewState({id:9,status:'draft',verification:{state:'failed',difference_count:1}}),'verification_failed');
});
test('a changed external verification refreshes the page even with the same draft batch', () => {
  const base={latest_batch:{id:9,status:'draft',verification:{state:'awaiting_feishu'}}};
  const checked={latest_batch:{id:9,status:'draft',verification:{state:'financial_blocked',difference_count:0}}};
  assert.notEqual(financeStatusFingerprint(base),financeStatusFingerprint(checked));
});
test('result pages show checked calculations while preserving disconnected sources', () => {
  const result = {batch_id:13,status:'draft',verification:{state:'financial_blocked',difference_count:0}};
  assert.equal(financeResultReviewState(result),'financial_blocked');
  assert.equal(financeResultReviewState({...result,status:'source_not_connected'}),'source_not_connected');
  assert.equal(financeResultReviewState({...result,verification:{state:'verified_preview',difference_count:1}}),'draft');
  assert.equal(financeResultReviewState({...result,verification:{state:'failed'}}),'verification_failed');
  assert.equal(financeResultReviewState(null),'empty');
});

test('unknown total never falls back to a partial reserve', () => {
  assert.equal(formatFinanceCents(firstFinanceAmount({ amount_cents: null, reserve_cents: 400 }, 'amount_cents', 'reserve_cents')), '待核金额');
});
test('cash forecast displays its stored result instead of an absent account balance', () => {
  assert.equal(formatFinanceCents(financeAccountAmount({id:'forecast-total',forecast_cents:123456})), '¥1,234.56');
  assert.equal(formatFinanceCents(financeAccountAmount({remaining_cash_cents:-123456})), '−¥1,234.56');
});
test('zero or unknown cash forecast cannot inherit a different partial amount', () => {
  assert.equal(formatFinanceCents(financeAccountAmount({forecast_cents:0,balance_cents:9000})), '¥0.00');
  assert.equal(formatFinanceCents(financeAccountAmount({forecast_cents:null,remaining_cash_cents:9000})), '待核金额');
  assert.equal(formatFinanceCents(financeAccountAmount({balance_cents:null,amount_cents:9000})), '待核金额');
});
test('normal account balance and its cent precision are preserved', () => {
  assert.equal(formatFinanceCents(financeAccountAmount({balance_cents:499768})), '¥4,997.68');
});
test('missing alias may use the available authoritative amount', () => {
  assert.equal(formatFinanceCents(firstFinanceAmount({ cost_cents: 1200 }, 'amount_cents', 'cost_cents')), '¥12.00');
});
test('confirmed zero is kept even when an estimate exists', () => {
  assert.equal(formatFinanceCents(firstFinanceAmount({ amount_cents: 0, reserve_cents: 400 }, 'amount_cents', 'reserve_cents')), '¥0.00');
});
test('unknown profit cannot inherit an old alternate profit', () => {
  assert.equal(formatFinanceCents(firstFinanceAmount({ profit_cents: null, net_profit_cents: 5000 }, 'profit_cents', 'net_profit_cents')), '待核金额');
});
test('integer cents retain sign and cent precision', () => {
  assert.equal(formatFinanceCents(-123456), '−¥1,234.56');
  assert.equal(formatFinanceCents(1), '¥0.01');
});
test('invalid or unsafe amounts remain unknown', () => {
  for (const value of [undefined, null, '1200', 1.5, Number.MAX_SAFE_INTEGER + 1, NaN]) assert.equal(formatFinanceCents(value), '待核金额');
});
test('only actual Feishu HTTPS destinations may open', () => {
  assert.equal(safeFinanceLink('https://my.feishu.cn/base/test'), 'https://my.feishu.cn/base/test');
  for (const value of ['javascript:alert(1)', 'https://feishu.cn.evil.test/base/test', 'https://user@my.feishu.cn/base/test', 'http://my.feishu.cn/base/test']) assert.equal(safeFinanceLink(value), undefined);
});

test('status polling detects completed note processing even when counts stay zero', () => {
  const before = { latest_batch: { id: 7, status: 'verified' }, pending_notes_count: 0, attention_notes_count: 0, note_revision: 1, processed_note_revision: 1, catalog_revision: 1 };
  assert.equal(financeStatusFingerprint(before), financeStatusFingerprint({ ...before }));
  for (const change of [{note_revision: 2, processed_note_revision: 2}, {catalog_revision: 2}, {latest_batch: {id: 8, status: 'verified'}}]) {
    assert.notEqual(financeStatusFingerprint(before), financeStatusFingerprint({...before, ...change}));
  }
});

test('editing a retained draft keeps its original batch and optimistic revision', () => {
  const original = {batch_id:'7', table_key:'expenses', row_id:'fee-1', note:'', expected_row_version:2, force_revision:false};
  const draft = editFinanceNoteDraft(undefined, original, '还没写完');
  const refreshed = {...original, batch_id:'8', expected_row_version:9, force_revision:true};
  const continued = editFinanceNoteDraft(draft, refreshed, '2026-07 AI费用');
  assert.equal(continued.batch_id, '7');
  assert.equal(continued.expected_row_version, 2);
  assert.equal(continued.force_revision, false);
  assert.equal(continued.note, '2026-07 AI费用');
  assert.equal(draft.note, '还没写完');
});

test('rent uses its own value and only a missing field may use the old fixed-cost alias', () => {
  assert.equal(firstFinanceAmount({rent_cents:123, fixed_cost_cents:999}, 'rent_cents', 'fixed_cost_cents'), 123);
  assert.equal(firstFinanceAmount({rent_cents:null, fixed_cost_cents:999}, 'rent_cents', 'fixed_cost_cents'), null);
  assert.equal(firstFinanceAmount({fixed_cost_cents:999}, 'rent_cents', 'fixed_cost_cents'), 999);
});

test('restored drafts retain source identity and do not accept malformed cached payloads', () => {
  const draft = {batch_id:'7', table_key:'expenses', row_id:'fee-1', note:'未保存的7月费用', expected_row_version:2, force_revision:false};
  const restored = Object.values(restoreFinanceNoteDrafts(JSON.stringify([draft, {...draft, row_id:'bad', expected_row_version:-1}, {...draft, row_id:'bad2', force_revision:'true'}])));
  assert.equal(restored.length, 1);
  assert.equal(restored[0].batch_id, '7');
  assert.equal(restored[0].expected_row_version, 2);
  assert.equal(restored[0].note, draft.note);
  assert.equal(Object.keys(restoreFinanceNoteDrafts('bad json')).length, 0);
});
test('period request ID works without a crypto global', () => {
  const id = loadModule().createFinancePeriodRequestId();
  assert.equal(typeof id, 'string');
  assert.ok(id.length > 12);
});

test('period request ID works on HTTP without randomUUID', () => {
  const api = loadModule({crypto: {getRandomValues() { throw new Error('Not used'); }}});
  assert.equal(typeof api.createFinancePeriodRequestId(), 'string');
  assert.notEqual(api.createFinancePeriodRequestId(), api.createFinancePeriodRequestId());
});

test('period request ID uses native UUID when available', () => {
  const crypto = {randomUUID() { assert.equal(this, crypto); return 'test-native-request-id'; }};
  assert.equal(loadModule({crypto}).createFinancePeriodRequestId(), 'test-native-request-id');
});
console.log(`${passed} display tests passed`);

const { financeDrilldownScope, financeDrilldownStatus } = loadModule();
test('amount drilldown captures month batch and year in a separate immutable request', () => {
  const source = {batch:'7', year:2026, month:'2026-07'};
  const selected = financeDrilldownScope(source.batch, 'profit_cents', source.year, '', '', source.month);
  source.batch = '8'; source.year = 2027; source.month = '2027-01';
  assert.equal(selected.batchId, '7'); assert.equal(selected.year, 2026);
  assert.equal(selected.scope, 'month'); assert.equal(selected.from_month, '2026-07'); assert.equal(selected.to_month, '2026-07');
});
test('period drilldown preserves selected annual range', () => {
  const selected = financeDrilldownScope('7', 'revenue_cents', 2025, '2025-02', '2025-05');
  assert.equal(selected.scope, 'period'); assert.equal(selected.from_month, '2025-02'); assert.equal(selected.to_month, '2025-05');
  assert.equal(financeDrilldownScope('7', 'rent_cents', 2025).from_month, '2025-01');
  assert.equal(financeDrilldownScope('7', 'rent_cents', 2025).to_month, '2025-12');
});
test('drilldown never guesses an absent year or accepts mixed invalid months', () => {
  for (const [year,from,to] of [[undefined,'',''],[2026,'2025-01',''],[2026,'2026-13',''],[2026,'2026-07','2026-06']]) {
    assert.equal(financeDrilldownScope('7','profit_cents',year,from,to),undefined);
  }
  assert.equal(financeDrilldownScope('', 'profit_cents',2026),undefined);
});
const completeDrilldown = {months:['2026-01'],missing_datasets:[],unknown_amount_count:0,
  expected_cents:0,detail_total_cents:0,matched:true,missing_source_evidence_count:0};
test('zero matched details are displayed as a complete numeric comparison', () => {
  assert.equal(financeDrilldownStatus(completeDrilldown).type, 'success');
  assert.match(financeDrilldownStatus(completeDrilldown).message, /凭证核实/);
});
test('matching sums do not claim complete evidence', () => {
  const state = financeDrilldownStatus({...completeDrilldown, missing_source_evidence_count:1});
  assert.equal(state.type, 'warning'); assert.match(state.message, /输入未存档/);
});
test('unknown totals and missing datasets cannot appear reconciled', () => {
  for(const change of [{expected_cents:null},{detail_total_cents:null},{unknown_amount_count:1},{missing_datasets:['refunds']}]) {
    const state=financeDrilldownStatus({...completeDrilldown,...change});
    assert.equal(state.type,'warning');assert.match(state.message,/完整合计/);
  }
});
test('mismatch and empty period have specific explanations', () => {
  assert.match(financeDrilldownStatus({...completeDrilldown,matched:false}).message,/差额已保留/);
  assert.match(financeDrilldownStatus({...completeDrilldown,months:[]}).message,/不能按零元/);
});
console.log(`${passed} total display tests passed`);
