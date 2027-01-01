// 商家工作台的報表、改善交辦與操作追查。身分、HTTP、歷程和送出控制共用既有 Application 與 Interaction。
import { check, fields, identifier, instant, object, reviewable, text } from './forms.mjs';

const axes = {
  Revenue: ['營收', 'refund_adjusted_revenue', '扣除退款後的營收', 'orders'],
  Profit: ['獲利', 'known_cost_contribution', '已知成本貢獻', 'orders'],
  Operations: ['營運', 'fully_automated_rate', '自動完成且已驗證的工作', 'eligible_work'],
  Customer: ['顧客', 'resolution_rate', '已解決案件', 'cases_with_known_resolution'],
};
const states = { READY: '資料可用', PARTIAL: '資料不完整', SOURCE_FAILED: '來源讀取失敗',
  NO_SOURCE: '尚無資料來源', DISCONNECTED: '來源未連接', EMPTY: '期間內沒有資料', INSUFFICIENT_SAMPLE: '樣本不足' };
const gaps = { ...states, STALE_SOURCES: '來源時效不足', MISSING_COSTS: '成本缺漏', UNLINKED_ORDERS: '訂單尚未連結',
  MISSING_RELEASED_MINUTES: '缺少釋出時間', UNKNOWN_CASE_RESOLUTION: '部分案件結果未知',
  CONCURRENT_PROMOTION: '同期有促銷', MISSING_FX_RATE: '缺少有效匯率', AMBIGUOUS_FX_RATE: '有多筆適用匯率',
  MISSING_FX_AS_OF: '缺少匯率基準時間', MISSING_CURRENCY_UNIT: '缺少幣別量尺' };
const metricDate = value => {
  if (!text(value) || !/^\d{4}-\d\d-\d\d$/.test(value)) return false;
  const day = new Date(value);
  return Number.isFinite(day.getTime()) && day.toISOString().startsWith(value);
};
export const reportPeriod = value => Object.keys(value).length === 2 && metricDate(value.start) &&
  metricDate(value.end) && value.start < value.end;

function localMidnight(timezone) {
  // 逐項核對據點當地日界。相同的午夜可用 UTC 或來源時區表示。
  const clock = new Intl.DateTimeFormat('en', { timeZone: timezone, year: 'numeric', month: '2-digit',
    day: '2-digit', hourCycle: 'h23', hour: '2-digit', minute: '2-digit', second: '2-digit' });
  return (value, date) => {
    if (!instant(value) || Date.parse(value) % 1000 !== 0) return false;
    const local = Object.fromEntries(clock.formatToParts(Date.parse(value)).map(part => [part.type, part.value]));
    return [local.year, local.month, local.day].join('-') === date && local.hour + local.minute + local.second === '000000';
  };
}

function observation(row, axis, tenant, timezone) {
  const [, key, , denominator] = axes[axis];
  const { coverage, numerator } = row;
  check(row.tenant_id === tenant && coverage?.store_id === tenant && coverage.axis === axis &&
    coverage.timezone === timezone && row.metric_key === key && row.denominator?.unit === denominator &&
    [row.query_version, row.case_dedupe_version].every(value => value == null || text(value)) &&
    (row.denominator.value === null || Number.isSafeInteger(row.denominator.value)) &&
    (numerator?.value === null || Number.isSafeInteger(numerator?.value)) && Array.isArray(row.evidence_refs) &&
    [coverage, numerator, row.denominator, ...row.evidence_refs].every(item => sameStore(item, tenant)),
  'INVALID_OBSERVATION');
  return {
    ...fields(row, ['query_version', 'case_dedupe_version']),
    numerator: fields(numerator, ['value', 'currency', 'currency_scale_ref', 'revenue', 'refund', 'known_cost', 'estimated_cost']),
    denominator: row.denominator.value, coverage: fields(coverage, ['covered', 'population', 'minimum_sample',
      'date_basis', 'missing_costs', 'missing_refund_allocations', 'unreconciled_order_snapshots']),
    sources: row.evidence_refs.map(source => fields(source, ['ref', 'version', 'updated_at', 'status'])),
  };
}

const strings = values => Array.isArray(values) && values.every(text);
const sameStore = (row, tenant) => (row?.tenant_id === undefined || row.tenant_id === tenant) &&
  (row?.store_id === undefined || row.store_id === tenant);
const validPeriod = period => reportPeriod({ start: period?.start, end: period?.end }) &&
  text(period.timezone) && Number.isSafeInteger(period.minimum_sample) && period.minimum_sample > 0 &&
  Array.isArray(period.sources) && period.sources.length > 0 && period.sources.every(pair =>
    strings(pair) && pair.length === 2 && ['case', 'order', 'work'].includes(pair[0]));

function plansView(context, result) {
  const { plans, improvements = [] } = result;
  const options = plans?.options ?? [];
  check(sameStore(plans, context.tenant_id) && Array.isArray(options) && Array.isArray(improvements) &&
    new Set(options.map(row => row.option_id)).size === options.length &&
    new Set(improvements.map(row => row.work_id)).size === improvements.length, 'INVALID_PLAN');
  const candidates = options.map(row => {
    check(plans.causality === 'not_established' && row.causality === 'not_established' &&
      reviewable(row, context.tenant_id) && text(row.option_id) && text(row.option_version) && text(row.title) &&
      text(row.summary) && text(row.content_diff?.description) && text(row.customer_impact) &&
      text(row.target_scope?.channel) && row.operation === 'publication.update' && row.purpose === 'CONTENT_UPDATE' &&
      instant(row.expires_at) && validPeriod(row.observation) && row.observation.timezone === result.timezone &&
      Number.isSafeInteger(row.service_revision) && row.service_revision > 0 && text(row.policy_version) &&
      typeof row.commercial_commitment_change === 'boolean' && text(row.authorization_status) &&
      (!row.commercial_commitment_change || row.authorization_status === 'REQUIRES_DECISION') &&
      object(row.shared_resource_impact) && object(row.cost_impact) && Object.keys(axes).every(axis =>
        row.projections?.[axis]?.is_estimate === true) &&
      [row.steps, row.unknowns, row.required_capabilities, row.tradeoff_warnings, row.observation_metrics].every(strings),
    'INVALID_PLAN');
    return fields(row, ['option_id', 'option_version', 'title', 'summary', 'target_scope', 'steps', 'projections',
      'commercial_commitment_change', 'authorization_status', 'required_capabilities', 'tradeoff_warnings', 'unknowns',
      'observation_metrics', 'shared_resource_impact', 'customer_impact', 'content_diff', 'cost_impact',
      'policy_version', 'service_revision', 'expires_at', 'observation']);
  });
  const works = improvements.map(row => {
    check(identifier(row.work_id) && sameStore(row, context.tenant_id) && text(row.objective) && text(row.status),
      'INVALID_WORK');
    return fields(row, ['work_id', 'objective', 'status']);
  });
  return { options: candidates, improvements: works, can_plan: context.capabilities.includes('workbench:write') &&
    result.can_plan === true && candidates.some(row => Date.parse(row.expires_at) > Date.now()) };
}

export function planReceipt(context, result) {
  // 新請求鍵命中同一改善工作時，回傳的是工作目前的狀態，授權模式仍為交辦當時的模式。
  const advanced = result.replayed && ['RUNNING', 'WAITING_INPUT', 'WAITING_EXTERNAL', 'VERIFYING',
    'PARTIAL', 'COMPLETED', 'FAILED', 'CANCELLED'].includes(result.status);
  check(sameStore(result, context.tenant_id) && identifier(result.work_id) && identifier(result.proposal_id) &&
    typeof result.replayed === 'boolean' &&
    ((result.mode === 'POLICY_AUTHORIZED' && !result.decision_id && (advanced || result.status === 'RUNNING')) ||
    (result.mode === 'REQUIRES_DECISION' && identifier(result.decision_id) && text(result.decision_reason) &&
      (advanced || result.status === 'WAITING_DECISION'))), 'INVALID_PLAN');
  return fields(result, ['work_id', 'proposal_id', 'mode', 'decision_id', 'status', 'decision_reason', 'replayed']);
}

// 與受管發布使用相同的版本、渠道、帳號和存取版本。任一分項不適用就不顯示核准動作。
function publicationItems(payload, tenant) {
  const items = payload.manifest_items;
  if (!Array.isArray(items) || !items.length) return false;
  const targets = new Set();
  return items.every((item, index) => {
    if (!text(item?.item_id) || (index > 0 && item.item_id <= items[index - 1].item_id)) return false;
    const [prefix, version, channel, account, revision, ...extra] = item.item_id.split(':');
    const target = JSON.stringify([channel, account]);
    if (targets.has(target)) return false;
    targets.add(target);
    return prefix === 'publish' && identifier(version) && version === version.toLowerCase() &&
      text(channel) && /^[a-zA-Z0-9_.-]+$/.test(channel) && item.channel === channel &&
      identifier(account) && account === account.toLowerCase() && item.account === account &&
      /^[1-9]\d*$/.test(revision) && !extra.length &&
      item.resource_ref?.id === payload.target_id.id && item.resource_ref.tenant_id === tenant &&
      item.resource_revision === payload.target_revision && item.operation === payload.operation &&
      item.purpose === payload.purpose && item.expires_at === payload.expires_at;
  });
}

export function improvementDecision({ tenant_id: tenant }, work, card) {
  const p = card?.display_payload;
  // WAITING_DECISION 核准後才進入下一版。不能以舊工作或舊負責人版本要求核准。
  return card?.decision_type === 'IMPROVEMENT_COMMERCIAL_DECISION' && p?.tenant_id === tenant &&
    sameStore(card, tenant) && Number.isSafeInteger(work.revision) && p.work_revision === work.revision + 1 &&
    (work.owner_revision === undefined || p.owner_revision === work.owner_revision) &&
    p.work_id?.tenant_id === tenant && p.work_id.id === work.work_id && p.target_id?.tenant_id === tenant &&
    p.target_type === 'SERVICE' && text(p.target_id.id) && Number.isSafeInteger(p.target_revision) && p.target_revision > 0 &&
    p.operation === 'publication.update' && p.purpose === 'CONTENT_UPDATE' && p.approval_option_id === 'approve' &&
    Array.isArray(p.required_consent_refs) && !p.required_consent_refs.length && reviewable(p, tenant) &&
    Array.isArray(card.options) && card.options.length === 2 && card.options[0]?.option_id === 'approve' &&
    card.options[1]?.option_id === 'defer' && text(p.service_or_policy_version) && text(p.content_diff?.description) &&
    text(p.customer_impact) && object(p.cost_impact) && object(p.shared_resource_impact) &&
    publicationItems(p, tenant) && instant(p.expires_at) && Date.parse(p.expires_at) === Date.parse(card.expires_at);
}

const activePhases = { SCHEDULED: '尚未開始觀察', OBSERVING: '觀察中', DUE: '觀察期已到，待結算' };

export function trackable(row) {
  return identifier(row?.id) && Object.hasOwn(activePhases, row.observation?.state);
}

function observationPlan(tenant, work, proposal, { state, plan }) {
  if (state === 'NOT_SCHEDULED') {
    check(plan == null, 'INVALID_OBSERVATION');
    return null;
  }
  check(plan?.tenant_id === tenant && text(work.case_id) && plan.case_id === work.case_id &&
    plan.work_id === work.work_id && plan.proposal_id === proposal.id && plan.revision === proposal.revision,
  'INVALID_OBSERVATION');
  if (state === 'DEFERRED') {
    check(plan.decision === 'DEFER', 'INVALID_OBSERVATION');
    return null;
  }
  check((Object.hasOwn(activePhases, state) || ['STOPPED', 'RECORDED'].includes(state)) &&
    validPeriod(plan) && plan.decision === 'OBSERVE' && (state === 'STOPPED') === (plan.control === 'STOP') &&
    (plan.control === undefined ? plan.sequence === undefined && plan.original_end === undefined :
      Number.isSafeInteger(plan.sequence) && plan.sequence > 0 && metricDate(plan.original_end) && plan.start < plan.original_end &&
      (plan.control === 'STOP' ? plan.original_end <= plan.end :
        plan.control === 'EXTEND' && plan.original_end < plan.end)), 'INVALID_OBSERVATION');
  return fields(plan, ['start', 'end', 'timezone', 'minimum_sample', 'sources', 'original_end', 'control', 'sequence']);
}

// 沿用服務端觀察計畫的當地日曆。延長只改迄日，原基準期仍緊接原訂起日。
function periodComparisons(tenant, plan, pairs) {
  const { start, end, original_end = end, timezone } = plan;
  const before = new Date(2 * Date.parse(start) - Date.parse(original_end)).toISOString().slice(0, 10);
  const midnight = localMidnight(timezone);
  const sample = (row, from, to) => {
    if (row === null) return null;
    check(sameStore(row, tenant) && midnight(row?.period_start, from) && midnight(row.period_end, to) &&
      (row.value === null || Number.isSafeInteger(row.value)) && Number.isSafeInteger(row.denominator) &&
      row.denominator >= 0, 'INVALID_OBSERVATION');
    return fields(row, ['value', 'denominator', 'period_start', 'period_end']);
  };
  // 不在前端另算差額。期間、分母或資料缺口與「可比較」矛盾時拒絕這份讀回。
  const incompatible = ['period_length_changed', 'insufficient_sample', 'partial_data', 'source_failed',
    'disconnected', 'empty_data', 'stale_sources', 'missing_baseline', 'missing_observation'];
  return pairs.map(pair => {
    const baseline = sample(pair.baseline, before, start);
    const observation = sample(pair.observation, start, end);
    const metric = Object.values(axes).find(axis => axis[1] === pair.metric_key);
    const money = metric?.[3] === 'orders';
    check(sameStore(pair, tenant) && metric && pair.timezone === timezone && pair.causality === 'not_established' &&
      strings(pair.caveats) && typeof pair.comparable === 'boolean' && (!pair.comparable ||
        (end === original_end && !pair.caveats.some(code => incompatible.includes(code)) &&
          Number.isFinite(pair.delta) && Number.isSafeInteger(baseline?.value) && Number.isSafeInteger(observation?.value) &&
          baseline.denominator >= plan.minimum_sample && observation.denominator >= plan.minimum_sample &&
          (money ? pair.delta_unit === 'minor_units' && text(pair.currency) && text(pair.currency_scale_ref) :
            pair.delta_unit === 'percentage_points'))),
    'INVALID_OBSERVATION');
    return { ...fields(pair, ['metric_key', 'timezone', 'currency', 'currency_scale_ref', 'caveats', 'comparable',
      'delta', 'delta_unit']), baseline, observation };
  });
}

export const TASK_STATUS = {
  NEW: '尚未開始', VALIDATING: '檢查中', READY: '待執行', EXECUTING: '執行中', WAITING: '已受理，等待外部處理',
  VERIFYING: '驗證中', UNKNOWN: '結果未知，先查核原操作', DONE: '已核對', FAILED: '未成功',
  CANCELLED: '已取消', PARTIAL: '部分完成',
};
export const TASK_OPERATION = {
  'publication.update': '發布變更', 'publication.read': '查核發布', 'notification.send': '派送通知',
  'booking.create': '建立訂位', 'booking.cancel': '取消訂位', 'refund.create': '原路退款',
  'aftercare.refund': '原路退款',
};
export const ATTEMPT_KIND = { DISPATCH: '送出', RECONCILE: '查回', VERIFY: '驗證' };
export const OUTCOME = { SUCCEEDED: '成功', FAILED: '未成功', UNKNOWN: '結果未知', PENDING: '已受理，等待外部處理' };
export const ENVIRONMENT = { SANDBOX: '測試環境', MOCK: '模擬環境', PRODUCTION: '正式環境' };

export function workFees(context, workId, rows) {
  check(Array.isArray(rows ?? []), 'INVALID_FEE');
  return (rows ?? []).map(fee => {
    check(object(fee) && sameStore(fee, context.tenant_id) && (!fee.work_id || fee.work_id === workId) &&
      text(fee.usage_kind) && (fee.id === undefined || text(fee.id)) &&
      (fee.currency_scale_ref == null || text(fee.currency_scale_ref)), 'INVALID_FEE');
    return fields(fee, ['id', 'usage_kind', 'amount_minor_units', 'currency', 'currency_scale_ref']);
  });
}

export function renderFees(fees, esc) {
  if (!fees?.length) return '';
  return `<section class="card"><h3>本工作計費紀錄</h3><ul>${fees.map(row => {
    const valid = (Number.isSafeInteger(row.amount_minor_units) ||
      (text(row.amount_minor_units) && /^-?\d+$/.test(row.amount_minor_units))) && text(row.currency);
    return `<li>${esc(row.usage_kind)}　${valid ? esc(row.amount_minor_units) + ' ' + esc(row.currency) +
      '（最小單位）　' + esc(row.currency_scale_ref ?? '量尺待查核') : '金額待查核'}</li>`;
  }).join('')}</ul></section>`;
}

function supportSource(source, tenant) {
  if (source == null) return null;
  check(object(source) && sameStore(source, tenant) && text(source.account_id) && text(source.environment), 'INVALID_TASK');
  return fields(source, ['account_id', 'environment']);
}

export function improvementResults(context, work) {
  const rows = work.improvements ?? [];
  check(Array.isArray(rows) && new Set(rows.map(row => row.id)).size === rows.length, 'INVALID_IMPROVEMENT');
  workFees(context, work.work_id, work.fees);
  return rows.map(row => {
    const effect = row.effect;
    const execution = effect?.execution;
    const observed = effect?.observation;
    check([row, effect, execution, observed].every(item => sameStore(item, context.tenant_id)) &&
      row.work_id === work.work_id && text(row.id) && Number.isSafeInteger(row.revision) && row.revision > 0 &&
      effect?.proposal_id === row.id && effect.proposal_revision === row.revision && effect.proposal_status === row.status &&
      effect.causality === 'not_established' && effect.attribution_limit === 'OBSERVED_CHANGE_ONLY_NO_CAUSAL_CLAIM' &&
      text(effect.summary_state) && execution?.work_id === work.work_id && execution.work_revision === work.revision &&
      execution.work_status === work.status && strings(execution.live_channels) && strings(execution.unfinished_channels) &&
      text(observed?.state) && Array.isArray(observed.comparisons) && reviewable(row.cost_impact, context.tenant_id) &&
      (!observed.comparisons.length || observed.state === 'RECORDED') &&
      reviewable(row.shared_resource_impact, context.tenant_id), 'INVALID_IMPROVEMENT');
    const plan = observationPlan(context.tenant_id, work, row, observed);
    const comparisons = observed.comparisons.length ? periodComparisons(context.tenant_id, plan, observed.comparisons) : [];
    return { ...fields(row, ['id', 'revision', 'status', 'cost_impact', 'shared_resource_impact']),
      summary_state: effect.summary_state, execution: fields(execution,
        ['effective_at', 'authorization_mode', 'live_channels', 'unfinished_channels', 'partial_execution']),
      observation: { state: observed.state, evaluated_at: observed.evaluated_at, comparisons, plan } };
  });
}

const fxPair = (from, fromScale, to, toScale) => `${from}（${fromScale}） → ${to}（${toScale}）`;

// 換算與捨入由服務負責。只呈現能對回本次基準時間、原幣各組及分母的合計。
function conversion(total, comparison, observations, asOf, tenant) {
  const { target_currency, target_scale_ref } = comparison;
  const cutoff = Date.parse(asOf);
  if (!sameStore(total, tenant) || !text(target_currency) || !text(target_scale_ref) ||
      total.currency !== target_currency || total.currency_scale_ref !== target_scale_ref ||
      !instant(comparison.as_of) || Date.parse(comparison.as_of) !== cutoff ||
      !(total.value === null || Number.isSafeInteger(total.value)) ||
      !Array.isArray(total.fx_basis) || !total.fx_basis.length) return;
  const rates = new Map();
  for (const fx of total.fx_basis) {
    if (!sameStore(fx, tenant) || !text(fx?.source_ref) || !text(fx.from_currency) || !text(fx.from_scale_ref) ||
        fx.to_currency !== target_currency || fx.to_scale_ref !== target_scale_ref ||
        !text(fx.rate) || !Number.isFinite(Number(fx.rate)) || Number(fx.rate) <= 0 ||
        !instant(fx.effective_at) || Date.parse(fx.effective_at) > cutoff ||
        (fx.expires_at !== null && (!instant(fx.expires_at) || Date.parse(fx.expires_at) <= cutoff))) return;
    const key = JSON.stringify([fx.from_currency, fx.from_scale_ref]);
    if (rates.has(key)) return;
    rates.set(key, fields(fx, ['from_currency', 'from_scale_ref', 'to_currency', 'to_scale_ref',
      'rate', 'source_ref', 'effective_at', 'expires_at']));
  }
  let orders = 0;
  const fx_basis = [];
  for (const { numerator, denominator, coverage } of observations) {
    // 沒有訂單也沒有金額的缺口可沒有量尺，但不能漏掉有金額的組。
    const key = JSON.stringify([numerator.currency, numerator.currency_scale_ref]);
    if (!text(numerator.currency) || !text(numerator.currency_scale_ref)) {
      if (denominator || coverage.population || ['value', 'revenue', 'refund', 'known_cost', 'estimated_cost']
        .some(name => numerator[name] != null)) return;
      continue;
    }
    if (!rates.has(key) || !Number.isSafeInteger(denominator) || denominator < 0) return;
    orders += denominator;
    fx_basis.push(rates.get(key));
    rates.delete(key);
  }
  if (rates.size || total.denominator_orders !== orders) return;
  return { ...fields(total, ['value', 'currency', 'currency_scale_ref', 'partial', 'denominator_orders']), fx_basis };
}

export function metricsView(context, query, result) {
  const { start, end, timezone, as_of, breakdown, denominator_separation: denominators, currency_comparison: comparison } = result;
  check(reportPeriod({ start, end }) && (!query.start || (start === query.start && end === query.end)) &&
    text(timezone) && instant(as_of) && denominators?.mixed_allowed === false && object(breakdown) &&
    object(result.axes) && Array.isArray(comparison?.buckets), 'INVALID_REPORT');
  check([result, denominators, comparison, breakdown, breakdown.order, breakdown.work, breakdown.case]
    .every(item => sameStore(item, context.tenant_id)), 'INVALID_REPORT');
  const midnight = localMidnight(timezone);
  const costs = rows => Object.fromEntries(Object.entries(rows ?? {}).map(([name, row]) =>
    [name, fields(row, ['actual_by_unit', 'estimated_by_unit', 'incomplete_count', 'manual_remediation_count'])]));
  const data = { start, end, timezone, as_of, axes: {}, denominators: fields(denominators,
    ['orders', 'eligible_work', 'cases_with_known_resolution']), breakdown: {
      order: breakdown.order && { missing_count: breakdown.order.missing_count,
        costs_by_kind: costs(breakdown.order.costs_by_kind), costs_by_channel: costs(breakdown.order.costs_by_channel) },
      work: breakdown.work && fields(breakdown.work, ['eligible_count', 'manual_recovery_excluded_count',
        'manual_recovery_reasons', 'by_status', 'timings', 'timings_covered']),
      case: breakdown.case && fields(breakdown.case,
        ['case_denominator', 'unknown_outcome_count', 'unresolved_count', 'complaint_case_count', 'topic_counts', 'channel_counts']),
    } };
  for (const axis of Object.keys(axes)) {
    const row = result.axes[axis];
    check(sameStore(row, context.tenant_id) && Object.hasOwn(states, row?.state) && Array.isArray(row.observations) && Array.isArray(row.gaps), 'INVALID_REPORT');
    const observations = row.observations.map(item => {
      check(midnight(item.period_start, start) && midnight(item.period_end, end), 'INVALID_OBSERVATION');
      return observation(item, axis, context.tenant_id, timezone);
    });
    const notices = row.gaps.flatMap(({ code, pairs, metric_key, timezone: zone }) => {
      const label = gaps[code] ?? code;
      if (!pairs?.length) return [label];
      check(metric_key === axes[axis][1] && zone === timezone && text(comparison.target_currency) &&
        text(comparison.target_scale_ref) && Array.isArray(pairs) &&
        pairs.every(pair => text(pair?.currency) && text(pair.currency_scale_ref)), 'INVALID_REPORT');
      return pairs.map(pair => label + '　' + fxPair(pair.currency, pair.currency_scale_ref,
        comparison.target_currency, comparison.target_scale_ref));
    });
    const converted = [];
    const buckets = comparison.buckets.filter(bucket => bucket.metric_key === axes[axis][1] && bucket.timezone === timezone);
    if (buckets.some(bucket => bucket.presentation_mode === 'CONVERTED')) {
      const [bucket] = buckets;
      const total = buckets.length === 1 && sameStore(bucket, context.tenant_id) && bucket.converted_total &&
        axes[axis][3] === 'orders' && conversion(bucket.converted_total, comparison, observations, as_of, context.tenant_id);
      if (total) converted.push(total);
      else notices.push('換算依據待核對，分列原幣金額');
    }
    data.axes[axis] = { state: row.state, observations, converted, notices: [...new Set(notices)] };
  }
  const all = state => Object.values(data.axes).every(row => row.state === state);
  Object.assign(data, plansView(context, result));
  return { data, actions: data.can_plan ? ['plan'] : [],
    view_state: all('EMPTY') ? 'EMPTY' : all('READY') ? 'READY' : 'PARTIAL' };
}

function supportAttempts(rows, tenant, task) {
  // assemble_trace 依嘗試與觀察序號排序。LEFT JOIN 無回報時，該次嘗試只會有一列空觀察。
  return rows.map((row, index) => {
    check(object(row) && sameStore(row, tenant) && (row.task_id === undefined || row.task_id === task.task_id) &&
      (row.work_id === undefined || row.work_id === task.work_id), 'INVALID_ATTEMPT');
    const { attempt_no: number, attempt_kind: kind, observation_sequence: sequence, outcome, observed_at: at } = row;
    const empty = sequence === null && outcome === null && at === null;
    const observed = Number.isSafeInteger(sequence) && sequence > 0 && instant(at) &&
      ['PENDING', 'SUCCEEDED', 'UNKNOWN', 'FAILED'].includes(outcome);
    check(Number.isSafeInteger(number) && number > 0 && text(kind) && (empty || observed), 'INVALID_ATTEMPT');
    const previous = rows[index - 1];
    if (previous && number <= previous.attempt_no) {
      check(number === previous.attempt_no && kind === previous.attempt_kind && observed &&
        previous.observation_sequence !== null && sequence > previous.observation_sequence, 'INVALID_ATTEMPT');
    }
    return fields(row, ['attempt_no', 'attempt_kind', 'outcome', 'observed_at']);
  });
}

export function supportView(context, route, result) {
  check(sameStore(result, context.tenant_id), 'INVALID_RESPONSE');
  const task = route.query?.task_id;
  if (task) {
    check(result.task_id === task && result.work_id === route.workId && result.operation === route.operation &&
      text(result.status) && Array.isArray(result.attempts), 'INVALID_TASK');
    const attempts = supportAttempts(result.attempts, context.tenant_id, result);
    const actions = [];
    if (context.capabilities.includes('workbench:write') && Number.isSafeInteger(result.revision) &&
        result.revision > 0 && Array.isArray(result.available_actions) && result.available_actions.length === 1) {
      const [action] = result.available_actions;
      const notification = result.operation === 'notification.send';
      if (action === 'resend' && notification && result.status === 'FAILED') actions.push(action);
      if (action === 'reconcile' && ['EXECUTING', 'UNKNOWN', 'WAITING', 'VERIFYING'].includes(result.status) &&
          (notification || ['booking.create', 'publication.update'].includes(result.operation) ||
            (result.operation === 'aftercare.refund' && result.status !== 'VERIFYING'))) actions.push(action);
    }
    const source = supportSource(result.source, context.tenant_id);
    const fees = workFees(context, result.work_id, result.fees);
    return { data: { ...fields(result, ['task_id', 'work_id', 'status', 'operation', 'revision']),
      source, fees, attempts, available_actions: actions }, actions };
  }
  check(Array.isArray(result.items), 'INVALID_RESPONSE');
  const items = result.items.map(row => {
    check(identifier(row.task_id) && text(row.work_id) && row.tenant_id === context.tenant_id &&
      text(row.operation) && text(row.status), 'INVALID_TASK');
    return fields(row, ['work_id', 'task_id', 'operation', 'status', 'deadline', 'next_run_at', 'lease_until',
      'schedule', 'due_at', 'refund', 'notification']);
  });
  check(new Set(items.map(row => row.task_id)).size === items.length, 'INVALID_TASK');
  return { data: { items }, view_state: items.length ? 'READY' : 'EMPTY', actions: [] };
}

const manualReasons = { human_ownership: '人工接手', escalation: '升級處理', human_cost_or_remediation: '人工成本或補救',
  manual_publication_report: '人工回報發布', thread_handoff: '對話交接', human_reply: '人工回覆', voice_transfer: '語音轉接' };

function details(axis, breakdown, { esc, workStatus }) {
  const number = value => value == null ? '缺資料' : esc(value);
  const pairs = (values, label = key => key, suffix = '') => Object.entries(values ?? {})
    .map(([key, value]) => esc(label(key)) + ' ' + number(value) + suffix).join('、');
  const { order, work, case: cases } = breakdown;
  if (axis === 'Profit' && order) {
    const costs = (title, rows) => Object.entries(rows ?? {}).map(([name, value]) =>
      `<li>${title}　${esc(name)}　實際 ${pairs(value.actual_by_unit) || '未提供'}　估計 ${pairs(value.estimated_by_unit) || '未提供'}
        ${value.incomplete_count != null ? '　缺漏 ' + number(value.incomplete_count) : ''}
        ${value.manual_remediation_count != null ? '　人工補救 ' + number(value.manual_remediation_count) : ''}</li>`).join('');
    // missing_count 只計入已登記的 INCOMPLETE，沒有成本列的訂單仍可能缺履約成本。
    return `<p>${order.missing_count ? '帳本缺少成本紀錄 ' + number(order.missing_count) + ' 筆（僅計已登記的未計價項目）。' : ''}
      缺少的成本不按零元計。</p>
      <ul>${costs('類別', order.costs_by_kind)}${costs('渠道', order.costs_by_channel)}</ul>`;
  }
  if (axis === 'Operations' && work) {
    const timing = (key, unit = ' 分鐘') => {
      const covered = work.timings_covered?.[key];
      return number(work.timings?.[key]) + unit +
        (covered == null ? '' : `（涵蓋 ${number(covered)} / ${number(work.eligible_count)} 件）`);
    };
    const statuses = pairs(work.by_status, status => workStatus({ status }));
    const reasons = pairs(work.manual_recovery_reasons, key => manualReasons[key] ?? key);
    return `<p>符合條件 ${number(work.eligible_count)} 件（不含草稿）。人工補救 ${number(work.manual_recovery_excluded_count)} 件保留在分母，不計入全自動完成。</p>
      ${statuses ? `<p>全部工作狀態（含草稿）　${statuses}</p>` : ''}
      ${reasons ? `<p>人工介入原因（同一工作可有多項）　${reasons}</p>` : ''}
      <p>AI 處理 ${timing('ai_processing_minutes')}　等待外部回覆 ${timing('external_wait_minutes')}
        人工處理 ${timing('human_handling_minutes')}</p>
      <p>釋出時間（分鐘）　${timing('released_capacity_minutes', '')}。這項時間不能直接換算為節省的費用。</p>`;
  }
  if (axis === 'Customer' && cases) {
    const share = (label, counts) => {
      const values = pairs(counts, undefined, ' / ' + number(cases.case_denominator));
      return values ? `<p>${label}　${values}</p>` : '';
    };
    return `<p>全部案件 ${number(cases.case_denominator)} 件　結果未知 ${number(cases.unknown_outcome_count)} 件　未解決 ${number(cases.unresolved_count)} 件　
        客訴 ${number(cases.complaint_case_count)} 件。已解決不能推論為顧客滿意。</p>
      ${share('主題', cases.topic_counts)}${share('渠道', cases.channel_counts)}`;
  }
  return '';
}

const tradeoffs = { REVENUE_UP_CONTRIBUTION_DOWN: '營收可能增加，已知成本貢獻可能下降',
  REVENUE_UP_WORKLOAD_UP: '營收可能增加，工作量也可能增加',
  COMMERCIAL_COMMITMENT_DECISION_REQUIRED: '改變商業承諾，必須另外決定', UNKNOWNS_PRESENT: '仍有未知條件' };
const directions = { UP: '增加', DOWN: '減少', FLAT: '持平', UNKNOWN: '待查核', not_cash_savings: '不代表現金節省' };
const impactLabels = { direction: '變化', workload_direction: '工作量', estimate: '估算', guide: '導遊',
  released_capacity_minutes: '釋出時間（分鐘）', released_capacity_note: '時間用途', currency: '幣別',
  amount_minor_units: '金額（最小單位）', currency_scale_ref: '量尺', verified_cash_savings_minor_units: '已核實的節省（最小單位）',
  cash_savings_evidence_ref: '節省依據', cost_bearer: '費用負擔', is_estimate: '預估' };

function impacts(value, esc) {
  if (value == null) return '待查核';
  if (Array.isArray(value)) return value.map(item => impacts(item, esc)).join('、') || '無';
  if (typeof value === 'boolean') return value ? '是' : '否';
  if (!object(value)) return esc(Object.hasOwn(directions, value) ? directions[value] : value);
  return Object.entries(value).map(([key, item]) =>
    esc(Object.hasOwn(impactLabels, key) ? impactLabels[key] : key) + ' ' + impacts(item, esc)).join('、') || '尚未提供';
}

function reviewPeriod(plan, esc) {
  return plan ? `<p>觀察期間 ${esc(plan.start)} 至 ${esc(plan.end)}（迄日不計）　${esc(plan.timezone)}
    最低樣本 ${plan.minimum_sample}　來源 ${plan.sources.map(([kind, source]) => esc(kind) + ' ' + esc(source)).join('、')}</p>` : '';
}

export function improvementTerms(payload, esc) {
  const channels = payload.manifest_items.map(item =>
    `<li>${esc(item.channel)}　${esc(item.account)}</li>`).join('');
  return `<dt>內容變更</dt><dd>${esc(payload.content_diff.description)}</dd>
    <dt>適用服務</dt><dd>${esc(payload.target_id.id)}　第 ${payload.target_revision} 版</dd>
    <dt>發布渠道及帳號</dt><dd><ul>${channels}</ul></dd>
    <dt>適用政策</dt><dd>${esc(payload.service_or_policy_version)}</dd>
    <dt>成本影響</dt><dd>${impacts(payload.cost_impact, esc)}</dd>
    <dt>共用資源</dt><dd>${impacts(payload.shared_resource_impact, esc)}</dd>`;
}

function renderPlans({ actions, data }, { esc, deadline, workStatus }, receipt) {
  const list = rows => rows.map(esc).join('、') || '無';
  const reason = { OUTSIDE_STANDING_POLICY: '超出持續授權範圍', COMMERCIAL_COMMITMENT_CHANGE: '改變商業承諾' };
  const current = receipt && data.improvements.find(work => work.work_id === receipt.work_id);
  const receiptStatus = () => {
    if (!current) return '清單尚未查到這筆工作，請重新查核，無須再次交辦。';
    const initial = receipt.mode === 'REQUIRES_DECISION' ? 'WAITING_DECISION' : 'RUNNING';
    if (current.status !== initial) return '最新狀態為' + esc(workStatus(current)) + '。';
    if (receipt.mode === 'REQUIRES_DECISION') return '仍待決定，' + esc(reason[receipt.decision_reason] ?? receipt.decision_reason) + '。';
    return '已依既有授權受理，執行結果待查核。';
  };
  return `<h3>改善方案比較</h3>
    ${receipt ? `<p role="status">${receipt.replayed ? '已查回原工作' : '已交辦改善工作'}　${esc(receipt.work_id)}
      ${receiptStatus()}</p>` : ''}
    ${data.options.length ? '<p>四項變化均為預估。只有完成後的觀察資料可用來比較，不能據此判定因果。</p>' :
      '<p>目前沒有具備可核對來源的改善方案。</p>'}
    ${data.options.map(row => {
      const id = esc(row.option_id);
      const expired = Date.parse(row.expires_at) <= Date.now();
      return `<section class="card"><h4>${esc(row.title)}</h4>
        <p>${esc(row.summary)}　渠道 ${esc(row.target_scope.channel)}　服務第 ${row.service_revision} 版　政策 ${esc(row.policy_version)}</p>
        <p>變更內容　${esc(row.content_diff.description)}　顧客影響　${esc(row.customer_impact)}</p>
        <ol>${row.steps.map(step => '<li>' + esc(step) + '</li>').join('')}</ol>
        <dl>${Object.entries(axes).map(([axis, [label]]) =>
          `<dt>${label}</dt><dd>${impacts(row.projections[axis], esc)}</dd>`).join('')}
          <dt>共用資源</dt><dd>${impacts(row.shared_resource_impact, esc)}</dd>
          <dt>成本影響</dt><dd>${impacts(row.cost_impact, esc)}</dd></dl>
        <p>${row.commercial_commitment_change ? '須另行核准商業承諾' : '交辦時重新核對持續授權'}
          　所需能力 ${list(row.required_capabilities)}</p>
        ${row.tradeoff_warnings.map(key => `<p class="notice">${esc(tradeoffs[key] ?? key)}</p>`).join('')}
        <p>待確認　${list(row.unknowns)}　觀察指標　${list(row.observation_metrics)}</p>
        ${reviewPeriod(row.observation, esc)}
        <p>${expired ? '方案已逾期' : '可交辦至 ' + deadline(row.expires_at)}</p>
        ${actions.includes('plan') && !expired ? `<label for="goal-${id}">工作目標（有權的合作渠道可見，請勿填入內部交代）</label>
          <input id="goal-${id}" maxlength="500" autocomplete="off" required>
          ${data.can_plan ? `<button data-act="plan" data-item="${id}" id="plan-${id}">交辦「${esc(row.title)}」</button>` : ''}` : ''}
      </section>`;
    }).join('')}
    <h3>改善工作與成果</h3>
    ${data.improvements.map(work => `<section class="card">
      <p>${esc(work.objective)}　${esc(workStatus(work))}　${esc(work.work_id)}</p>
      <button data-act="open-work" data-item="${esc(work.work_id)}" id="open-work-${esc(work.work_id)}">查看改善工作與成果</button>
    </section>`).join('') || '<p>尚無改善工作。</p>'}`;
}

const dateBasis = { order: '依訂單日', payment: '依付款日', work_created: '依工作建立日', case_created: '依案件建立日' };
const definitions = {
  Revenue: '實收扣除退款。每組幣別與量尺內，同一筆已核實的訂單只計一次。',
  Profit: '退款後營收扣除已知成本。估計成本另列。',
  Operations: '由 AI 或系統完成，有完成紀錄及驗證證據，且未經人工補救的工作才計入分子。',
  Customer: '解決率只計結果已知的案件。主題與渠道占比採全部案件，同一案件可有多個渠道。',
};
const costLabels = { fulfillment: '履約成本', commission: '佣金', payment_cost_allocation: '付款成本分攤',
  non_order_currency_unknown: '非訂單成本幣別', unspecified: '未分類成本' };

export function renderMetrics(state, helpers, receipt) {
  const { data } = state;
  const { esc, deadline, amountOf } = helpers;
  const number = value => value == null ? '缺資料' : esc(value);
  const amount = (row, orders) => {
    if (row.value == null && !row.currency && !row.currency_scale_ref) return '缺資料';
    const value = row.value == null ? '缺資料 ' + esc(row.currency) : amountOf(row, row.value);
    return value + '　' + esc(row.currency_scale_ref ?? '量尺待查核') + '　訂單 ' + number(orders) + ' 筆';
  };
  const timestamp = value => deadline(value, data.timezone);
  const sourcesOf = sources => sources.map(s => `<p class="muted">來源　${esc(s.ref)}　${esc(s.version)}　${esc(s.status)}
    ${instant(s.updated_at) ? timestamp(s.updated_at) : '更新時間待查'}</p>`).join('');
  const labels = { orders: '訂單', eligible_work: '符合條件的工作', cases_with_known_resolution: '結果已知的案件' };
  const missing = coverage => {
    const issues = Object.entries(coverage.missing_costs ?? {}).map(([kind, count]) =>
      esc(costLabels[kind] ?? kind) + '缺漏 ' + number(count) + ' 筆');
    if (coverage.missing_refund_allocations) issues.push('退款未分攤 ' + number(coverage.missing_refund_allocations) + ' 筆');
    if (coverage.unreconciled_order_snapshots) issues.push('訂單快照待核對 ' + number(coverage.unreconciled_order_snapshots) + ' 筆');
    return issues.length ? `<p class="notice">${issues.join('、')}</p>` : '';
  };
  return `<section class="card">
      <p>據點時區　${esc(data.timezone)}　資料截至 ${timestamp(data.as_of)}</p>
      <label for="report-start">起日</label><input id="report-start" type="date" value="${data.start}">
      <label for="report-end">迄日（不含當日）</label><input id="report-end" type="date" value="${data.end}">
      <button data-act="report-period" id="report-period-btn">查看期間</button>
      <p>各項指標採用不同分母。觀察到的變化無法證明因果關係。</p>
    </section>
    ${Object.entries(data.axes).map(([axis, row]) => {
      const [name, , title, unit] = axes[axis];
      if (['EMPTY', 'NO_SOURCE', 'SOURCE_FAILED', 'DISCONNECTED'].includes(row.state)) {
        return `<section class="card"><h3>${name}　${states[row.state]}</h3>
          <p>${title}　${row.state === 'EMPTY' ? '期間內沒有可計算的樣本，分母為' + labels[unit] + '。' :
            '指標及涵蓋範圍待查，請重新核對來源。'}</p>
          ${row.observations.map(item => sourcesOf(item.sources)).join('')}</section>`;
      }
      return `<section class="card">
        <h3>${name}　${states[row.state]}</h3>
        <p>${title}　分母為${labels[unit]} ${number(data.denominators[unit])}</p>
        ${row.notices.length ? `<p class="notice">待核對　${row.notices.map(esc).join('、')}</p>` : ''}
        ${row.observations.map(({ numerator: value, denominator, coverage: c, sources, query_version, case_dedupe_version }) => `
          <p>${unit === 'orders' ? amount(value, denominator) : number(value.value) + ' / ' + number(denominator)}
           　${esc(dateBasis[c.date_basis] ?? c.date_basis)}　涵蓋 ${number(c.covered)} / ${number(c.population)}　最低樣本 ${number(c.minimum_sample)}</p>
          ${missing(c)}
          ${value.currency && axis === 'Revenue' ? `<p>實收 ${number(value.revenue)}　退款 ${number(value.refund)} ${esc(value.currency)}（最小單位）</p>` : ''}
          ${value.currency && axis === 'Profit' ? `<p>已知成本 ${number(value.known_cost)}　估計成本 ${number(value.estimated_cost)} ${esc(value.currency)}（最小單位）</p>` : ''}
          ${sourcesOf(sources)}
          <details><summary>計算口徑與版本</summary><p>${definitions[axis]}</p>
            <p>查詢版本 ${esc(query_version ?? '待查核')}　去重版本 ${esc(case_dedupe_version ?? '待查核')}</p>
          </details>`).join('')}
        ${row.converted.map(total => `
          <p>換算合計　${amount(total, total.denominator_orders)}${total.partial ? '（資料不完整）' : ''}</p>
          ${total.fx_basis.filter(fx => fx.from_currency !== fx.to_currency || fx.from_scale_ref !== fx.to_scale_ref).map(fx =>
            `<p>匯率　${esc(fxPair(fx.from_currency, fx.from_scale_ref, fx.to_currency, fx.to_scale_ref))}　${esc(fx.rate)}
              來源 ${esc(fx.source_ref)}　生效於 ${timestamp(fx.effective_at)}　${fx.expires_at === null ? '未指定失效時間' : '有效至 ' + timestamp(fx.expires_at)}</p>`).join('')}`).join('')}
        ${unit === 'orders' && !row.converted.length && row.observations.length > 1 ? '<p>依幣別與量尺分列，不合併加總。</p>' : ''}
        ${details(axis, data.breakdown, helpers)}
      </section>`;
    }).join('')}
    ${renderPlans(state, helpers, receipt)}`;
}

const effects = { OBSERVATION_STOPPED: '已停止追蹤', DEFERRED: '已決定維持現況', AWAITING_DECISION: '尚待決定', EXECUTING_NOT_EFFECTIVE: '尚無生效證據',
  UPDATED_AWAITING_OBSERVATION: '已更新，尚待觀察', OBSERVED_NOT_COMPARABLE: '已有觀察，兩期不可直接比較',
  OBSERVED_WITH_CONFOUNDERS: '已有觀察，另有干擾因素', OBSERVED_CHANGE_ONLY: '只確認觀察到的變化' };
const caveats = { period_length_changed: '兩期天數不同', partial_execution: '僅部分完成', concurrent_promotion: '同期有促銷', zero_denominator: '分母為零',
  missing_baseline: '缺少前期資料', missing_observation: '缺少觀察資料', insufficient_sample: '樣本不足',
  partial_data: states.PARTIAL, source_failed: states.SOURCE_FAILED, disconnected: states.DISCONNECTED,
  empty_data: states.EMPTY, missing_costs: '成本缺漏', stale_sources: '來源時效不足' };

export function renderImprovementResults(data, { esc, deadline }, actions) {
  if (data.work_type !== 'IMPROVEMENT') return '';
  const number = value => value == null ? '缺資料' : esc(value);
  const sample = row => row ? `${esc(row.period_start)} 至 ${esc(row.period_end)}　${number(row.value)}（分母 ${number(row.denominator)}）` : '缺資料';
  const channels = rows => rows.map(esc).join('、') || '無';
  const authorization = { STANDING_POLICY: '持續授權', COMMERCIAL_DECISION: '逐案核准',
    AWAITING_DECISION: '尚待決定', NONE: '未取得執行授權' };
  const results = data.improvements.map(row => {
    const { execution: run, observation: seen } = row;
    return `<section class="card"><h3>改善成果　${esc(effects[row.summary_state] ?? row.summary_state)}</h3>
      <p>提案 ${esc(row.id)}　第 ${esc(row.revision)} 版　${esc(authorization[run.authorization_mode] ?? run.authorization_mode)}</p>
      <p>${instant(run.effective_at) ? '已有生效證據 ' + deadline(run.effective_at) : '尚無生效時間'}
        ${run.partial_execution ? '　僅部分完成' : ''}</p>
      <p>已上線　${channels(run.live_channels)}　尚未上線　${channels(run.unfinished_channels)}</p>
      <p>成本影響　${impacts(row.cost_impact, esc)}　共用資源　${impacts(row.shared_resource_impact, esc)}</p>
      ${Object.hasOwn(activePhases, seen.state) ? `<p>${activePhases[seen.state]}</p>` : ''}
      ${reviewPeriod(seen.plan, esc)}
      ${seen.plan?.original_end && seen.plan.original_end !== seen.plan.end ?
        `<p>原觀察迄日 ${esc(seen.plan.original_end)}。基準期維持原設定，兩期天數不同，無法直接比較。</p>` : ''}
      ${seen.state === 'STOPPED' ? '<p>追蹤已停止，已生效的渠道變更與原交易仍保留。</p>' : ''}
      ${actions.includes('observe') && trackable(row) ? `<fieldset>
        <legend>調整追蹤</legend>
        <p>僅調整這份改善的觀察期，不改動已執行的工作或原始基準。</p>
        <label for="observe-action-${row.id}">動作</label>
        <select id="observe-action-${row.id}">
          <option value="">請選擇</option><option value="EXTEND">延長觀察</option><option value="STOP">停止追蹤</option>
        </select>
        <label for="observe-end-${row.id}">延長至（停止追蹤時免填）</label>
        <input id="observe-end-${row.id}" type="date">
        <button data-act="observe" data-item="${row.id}" id="observe-${row.id}">確認調整追蹤</button>
      </fieldset>` : ''}
      ${instant(seen.evaluated_at) ? '<p>觀察時間 ' + deadline(seen.evaluated_at) + '</p>' : ''}
      ${seen.comparisons.map(pair => {
        const name = Object.values(axes).find(axis => axis[1] === pair.metric_key)[2];
        const unit = { percentage_points: '百分點', minor_units: '最小單位' }[pair.delta_unit];
        return `<h4>${esc(name)}　${esc(pair.timezone)}　${esc(pair.currency)} ${esc(pair.currency_scale_ref)}</h4>
          <p>前期　${sample(pair.baseline)}</p><p>觀察期　${sample(pair.observation)}</p>
          <p>${pair.comparable ? '差額 ' + number(pair.delta) + ' ' + esc(unit) : '目前不可直接比較'}
            ${pair.caveats.map(code => esc(caveats[code] ?? code)).join('、')}</p>`;
      }).join('') || '<p>尚無可核對的兩期觀察結果。</p>'}
      <p class="notice">僅列出觀察到的變化，無法據此判定改善工作造成了這些結果。</p>
    </section>`;
  }).join('') || '<p>尚無可核對的改善成果。</p>';
  return results;
}

export const RECOVERY_ACTION = { reconcile: '查核原操作結果', resend: '依目前授權補送原通知' };

export function renderSupport({ data, actions }, { esc, deadline, notifications, refunds }, receipt) {
  const summary = row => `<p>工作 ${esc(row.work_id)}　分項 ${esc(row.task_id)}</p>
    <p>${esc(TASK_OPERATION[row.operation] ?? row.operation)}　${esc(TASK_STATUS[row.status] ?? row.status)}</p>`;
  if (data.task_id) return `<section class="card">${summary(data)}
    ${data.source
      ? `<p>原來源帳號　${esc(data.source.account_id)}　環境　${esc(ENVIRONMENT[data.source.environment] ?? data.source.environment)}</p>`
      : '<p>原來源帳號　待查</p>'}
    <h3>原操作查核</h3>
    ${data.attempts.length ? `<ol>${data.attempts.map(row => `
      <li>第 ${row.attempt_no} 次　${esc(ATTEMPT_KIND[row.attempt_kind] ?? row.attempt_kind)}　${row.outcome === null ? '尚未收到回報' :
        esc(OUTCOME[row.outcome] ?? row.outcome) + '　' + deadline(row.observed_at)}</li>`).join('')}</ol>` : '<p>尚無可核對的執行紀錄。</p>'}
    ${receipt?.task_id === data.task_id && receipt.work_id === data.work_id ?
      '<p role="status">已查回原操作，執行與送達結果以最新紀錄為準。</p>' : ''}
    ${actions.includes('reconcile') ? '<p>只查核原操作，不重新送出訂位、退款、發布或通知。</p>' : ''}
    ${actions.includes('resend') ? '<p>原通知已確認派送失敗。只補送這一筆通知，仍須查核送達結果。</p>' : ''}
    ${actions.map(action => `<button data-act="${action}" data-item="${esc(data.task_id)}"
      id="${action}-${esc(data.task_id)}">${RECOVERY_ACTION[action]}</button>`).join('')}
    <button data-act="open-work" data-item="${esc(data.work_id)}" id="open-work-${esc(data.work_id)}">開啟原工作</button>
  </section>${renderFees(data.fees, esc)}`;
  if (!data.items.length) return '<p>目前沒有待查核的工作。</p>';
  return data.items.map(row => `<section class="card">${summary(row)}
    ${row.notification ? `<p>通知　${esc(notifications[row.notification] ?? row.notification)}</p>` : ''}
    ${row.refund ? `<p>退款　${esc(refunds[row.refund] ?? row.refund)}</p>` : ''}
    ${row.schedule ? `<p>排程　${esc(row.schedule)}</p>` : ''}
    ${[['deadline', '期限'], ['due_at', '預定時間'], ['next_run_at', '下次執行'], ['lease_until', '租約期限']]
      .filter(([key]) => instant(row[key])).map(([key, label]) => `<p>${label}　${deadline(row[key])}</p>`).join('')}
    <button data-act="trace-operation" data-item="${esc(row.task_id)}" id="trace-${esc(row.task_id)}">查看操作紀錄</button>
  </section>`).join('');
}

export function renderSupportSession({ phase, receipt, actions }, { esc, deadline }) {
  return `<h2 id="store-heading" tabindex="-1">單次連線查閱</h2>
    ${phase === 'RECEIVED' ? `<p role="status">查閱已結束。渠道 ${esc(receipt.channel)}　查核時間 ${receipt.checked_at === null ? '尚無查核紀錄' : deadline(receipt.checked_at)}</p>` :
      actions.includes('inspect') ? `<label for="approval-id">一次性支援核准編號</label>
        <input id="approval-id" type="password" autocomplete="off">
        <p id="store-error" tabindex="-1" role="alert"></p>
        <button data-act="inspect" id="inspect-btn">使用一次核准查閱連線</button>` :
        '<p role="alert">暫無可核對的結果，請聯繫授權人查核支援紀錄，勿重送票券。</p>'}
    <button data-act="logout" id="logout-btn">登出</button>`;
}
