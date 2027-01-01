import assert from 'node:assert/strict';

// 與受管報表相同的四組分母、來源與涵蓋資料。完整金額和匯率另由 WSGI 範例交叉驗證。
export function reportFixture(start = '2026-12-01', end = '2027-01-01') {
  const timezone = 'Asia/Taipei';
  const as_of = '2026-12-31T16:00:00Z';
  const axes = {};
  const totals = { orders: 3, eligible_work: 2, cases_with_known_resolution: 1, mixed_allowed: false };
  for (const [axis, key, unit, value] of [
    ['Revenue', 'refund_adjusted_revenue', 'orders', 200],
    ['Profit', 'known_cost_contribution', 'orders', null],
    ['Operations', 'fully_automated_rate', 'eligible_work', 0],
    ['Customer', 'resolution_rate', 'cases_with_known_resolution', 1],
  ]) {
    const missing = value === null;
    axes[axis] = { state: missing ? 'PARTIAL' : 'READY', gaps: missing ? [{ code: 'MISSING_COSTS' }] : [], observations: [{
      tenant_id: 'A', metric_key: key, denominator: { unit, value: totals[unit] },
      period_start: start + 'T00:00:00+08:00', period_end: end + 'T00:00:00+08:00',
      numerator: { value, ...(unit === 'orders' ? { currency: 'EUR', currency_scale_ref: 'iso-EUR' } : {}) },
      coverage: { axis, store_id: 'A', timezone, population: totals[unit], covered: missing ? 0 : totals[unit], minimum_sample: 1 },
      evidence_refs: [{ ref: 'source-' + axis, version: 'db-v1', updated_at: as_of, status: 'ok' }],
    }] };
  }
  return { start, end, timezone, as_of, axes, denominator_separation: totals, currency_comparison: { buckets: [] },
    breakdown: { order: { missing_count: 3 }, work: null, case: null } };
}

export function improvementFixture() {
  const report = reportFixture();
  const option = { option_id: 'clarify', option_version: 'a'.repeat(64), title: '標示集合處', summary: '接送說明',
    target_scope: { channel: 'OTA' }, operation: 'publication.update', purpose: 'CONTENT_UPDATE',
    steps: ['調整文案', '查核結果'], projections: {
      Revenue: { is_estimate: true, direction: 'UP' }, Profit: { is_estimate: true, direction: 'DOWN' },
      Operations: { is_estimate: true, workload_direction: 'UP', released_capacity_minutes: 30,
        released_capacity_note: 'not_cash_savings' }, Customer: { is_estimate: true, direction: 'UP' } },
    shared_resource_impact: { guide: '共用工時' }, required_capabilities: ['publication.update'],
    unknowns: ['尚無來電量'], observation_metrics: ['case_count'], tradeoff_warnings: ['REVENUE_UP_CONTRIBUTION_DOWN'],
    commercial_commitment_change: false, authorization_status: 'UNKNOWN_POLICY', causality: 'not_established',
    content_diff: { description: '新增 <接送說明>' }, customer_impact: '旅客將看到新增的說明',
    cost_impact: { estimate: '成本仍待確認' }, expires_at: '2099-01-01T00:00:00Z',
    observation: { start: '2027-01-02', end: '2027-01-09', timezone: report.timezone, minimum_sample: 5,
      sources: [['case', 'platform:case'], ['order', 'platform:billing'], ['work', 'platform:work']] },
    service_revision: 2, policy_version: 'pickup-v2' };
  return { ...report, plans: { options: [option], comparison_axes: Object.keys(option.projections),
    causality: 'not_established' }, improvements: [], can_plan: true };
}

// 以畫面實際欄位填入同一份商家資料，供 Node 與 WSGI 案例共用。
export function onboardingFixture() {
  return {
    revision: 3, scope: { tenant_id: 'A', merchant_id: 'A' }, channel: 'DIRECT', milestone: 'SCOPE',
    services: ['agency'], work: ['faq', 'booking'], answers: [], sources: [], questions_to_ask: [],
    operations: {}, verticals: {}, stale_verticals: {}, confirmations: {}, conflicts: {},
    responsibilities: {}, rehearsal_history: [],
    milestones: { SCOPE: { completed: ['faq', 'booking'], missing: [] } },
  };
}

// 來源顯示版號、Citation 修訂號、導入版本刻意不同。
export const documentRef = { source_id: '42a2b133-7c55-4277-9ebb-6896fafa5939', revision: 7 };
export const documentVersion = 'doc-v1';
export const versionedDocument = { ...documentRef, expected_version: documentVersion };
export function documentEntry(overrides = {}) {
  const observed_at = '2026-12-20T00:00:00Z';
  return {
    source_id: documentRef.source_id, revision: documentRef.revision,
    service_id: 'room-deluxe', language: 'zh-TW', purpose: 'POLICY',
    visibility: 'traveler_visible', use: 'guest_terms', vertical: 'lodging',
    source_revision: 'r900', observed_at, valid_until: '2099-12-31T00:00:00Z',
    state: 'AVAILABLE', index_state: 'INDEXED', revoked_at: null, affected: [],
    actions: ['RECONCILE_SOURCE', 'REFRESH_QUESTIONS', 'WITHDRAW_SOURCE'],
    version: documentVersion,
    ...overrides,
  };
}
export function documentFixture(docOverrides = {}) {
  const base = onboardingFixture();
  const observed_at = '2026-12-20T00:00:00Z', ref = documentRef.source_id;
  return { ...base, channel: 'LINE', services: ['lodging'], work: ['faq'], can_change: true,
    source_candidates: [], question_banks: [],
    documents: [documentEntry(docOverrides)],
    sources: [{ ref, version: 'r900', scope: base.scope, applies_to: 'LINE', observed_at,
      fields: ['breakfast'], state: 'READ', operations: [] }],
    answers: [{ service: '客房', field: 'faq', predicate: 'breakfast', state: 'CONFIRMED', value: '七點',
      sources: [{ ref, version: 7, kind: 'DOCUMENT', purpose: 'guest_terms', observed_at }] }] };
}

export function sourceReceipt(index_state = 'INDEXED', status = 'MEASURED') {
  const bank_id = '465dec48-cdc5-5a09-aad0-a0d83e0da046';
  const missing = status === 'INCOMPLETE';
  const measured = status === 'MEASURED' ? [crypto.randomUUID()] : [];
  const incomplete = missing ? [crypto.randomUUID()] : [];
  return { revision: 3, source: { ...documentRef, index_state,
    index_change: { bank_id, status, retryable: missing, refresh_status: status === 'UNCHANGED' ? status : 'FROZEN',
      measurement: { status, run_id: `question-bank:${bank_id}:${documentRef.source_id}:r7`,
        measured, incomplete, retryable: missing, errors: missing ? ['TimeoutError'] : [] } } } };
}

export function fillProposal(x, proposal, localDue) {
  const { case_id, merchant_text, fields: f } = proposal;
  for (const [key, value] of Object.entries({
    case: case_id, due: localDue, merchant: merchant_text, name: f.name, amount: f.price.amount_minor_units,
    currency: f.price.currency, scale: f.price.currency_scale_ref, duration: f.duration_minutes,
    capacity: f.capacity, times: f.available_times, note: f.onsite_note,
  })) x.input('proposal-' + key, String(value));
  for (const channel of f.channels) {
    const el = x.doc.getElementById('proposal-' + channel);
    el.checked = true;
    x.input(el.id, el.value);
  }
}

// 只承認這次畫面真的畫出來的 id、data-act 與 data-item。
export function environment() {
  const elements = new Map();
  const handlers = new Map();
  const windowHandlers = new Map();
  const listen = (map, kind, fn) => {
    if (!map.has(kind)) map.set(kind, []);
    map.get(kind).push(fn);
  };
  let html = '';
  let renders = 0;
  const e = id => {
    if (!elements.has(id)) {
      elements.set(id, {
        id, value: '', textContent: '', innerHTML: '', focused: false,
        focus() { this.focused = true; },
        setAttribute(key, value) { this[key] = value; },
      });
    }
    return elements.get(id);
  };
  Object.defineProperty(e('threadApp'), 'innerHTML', { get: () => html, set(value) { html = value; ++renders; } });
  const doc = {
    hidden: false,
    defaultView: { addEventListener: (kind, fn) => listen(windowHandlers, kind, fn) },
    getElementById: id => id === 'threadApp' || html.includes(` id="${id}"`) ? e(id) : undefined,
    addEventListener: (kind, fn) => listen(handlers, kind, fn),
  };
  return {
    e, doc, renders: () => renders,
    emit(kind, event = {}) { for (const fn of handlers.get(kind) ?? []) fn(event); },
    emitWindow(kind, event = {}) { for (const fn of windowHandlers.get(kind) ?? []) fn(event); },
    input(id, value) {
      const target = doc.getElementById(id);
      assert.ok(target, `畫面上沒有 ${id}`);
      target.value = value;
      for (const fn of handlers.get('input') ?? []) fn({ target });
    },
    click(act, item) {
      assert.ok(html.includes(`data-act="${act}"${item ? ` data-item="${item}"` : ''}`), `畫面上沒有 ${act} ${item ?? ''}`);
      const click = handlers.get('click')?.at(-1);
      return click({ preventDefault() {}, target: { closest: () => ({ dataset: { act, item } }) } });
    },
  };
}
