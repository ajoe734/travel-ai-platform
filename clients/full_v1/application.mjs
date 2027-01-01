import { memberSettings, channelConnections, rulesView, overlappingRules } from './merchant.mjs';
import { onboardingReceipt, onboardingView } from './onboarding.mjs';
import {
  ATTACHMENT_MEDIA_KINDS, ATTACHMENT_PURPOSES, TRAVELER_MESSAGE_ACTIONS, check, complaintAction,
  DOCUMENT_ACTIONS, DOCUMENT_NOT_SUBMITTED, TERM_ACTIONS, currentQuote, fields, identifier, instant, object,
  scheduleCommands, storeChange, storeChangeAllowed, supportSession, text,
  travelerMessageAction, validate,
} from './forms.mjs';
import { improvementDecision, improvementResults, metricsView, planReceipt, reportPeriod, supportView, trackable, workFees } from './operations.mjs';

const segment = value => {
  check(text(value) && !['.', '..'].includes(value) && !/[/?#\\]/.test(value), 'id');
  return encodeURIComponent(value);
};

function requireAccess(context, kind, capability) {
  if (context.subject_kind !== kind || !context.capabilities.includes(capability)) {
    throw { status: 403, code: 'SCOPE_DENIED' };
  }
}

export const WORK_SEARCH = {
  q: '工作目標', status: '工作狀態', work_type: '工作類型', date: '更新日期（UTC）', channel: '渠道', order_ref: '原訂單號',
};

function checkSearch(context, query, data) {
  const filters = Object.keys(WORK_SEARCH).filter(k => Object.hasOwn(query, k));
  for (const row of data.items) {
    check(row.tenant_id === context.tenant_id && text(row.objective) &&
      text(row.status) && text(row.work_type), 'INVALID_RESPONSE');
    check(Array.isArray(row.matched_by) && row.matched_by.length === filters.length &&
      filters.every(k => row.matched_by.includes(k)), 'INVALID_RESPONSE');
    check((row.updated_at === undefined || instant(row.updated_at)) &&
      (row.channels === undefined || (Array.isArray(row.channels) && row.channels.every(text))) &&
      (!query.channel || row.channels?.includes(query.channel)) && (!query.status || query.status === row.status) &&
      (!query.work_type || row.work_type === query.work_type) &&
      (!query.date || (row.updated_at && new Date(row.updated_at).toISOString().slice(0, 10) === query.date)),
    'INVALID_RESPONSE');
  }
}

// 同一通知可能有多次派送和回執。只按通知識別去重，互相矛盾的狀態不能擇一顯示。
function notifications(context, id, data) {
  const bound = item => (item?.tenant_id === undefined || item.tenant_id === context.tenant_id) &&
    (item?.work_id === undefined || item.work_id === id);
  check(data.work_id === id && bound(data) && Array.isArray(data.items), 'INVALID_RESPONSE');
  const items = new Map();
  for (const n of data.items) {
    check(bound(n) && text(n?.notification_id) && text(n.slot) && text(n.next_action) &&
      typeof n.read === 'boolean' && typeof n.required === 'boolean' && object(n.attempts) && object(n.receipts) &&
      ['UNKNOWN', 'ACCEPTED', 'PENDING', 'FAILED', 'DELIVERED'].includes(n.status), 'INVALID_RESPONSE');
    const receipts = Object.values(n.receipts);
    check(receipts.every(r => Array.isArray(r) && r.length === 2 && text(r[0]) && Object.hasOwn(n.attempts, r[0])) &&
      (n.status === 'DELIVERED') === receipts.some(([attempt, kind]) =>
        kind === 'DELIVERED' && n.attempts[attempt] === 'DELIVERED'), 'INVALID_RESPONSE');
    const previous = items.get(n.notification_id);
    check(!previous || JSON.stringify(previous) === JSON.stringify(n), 'INVALID_RESPONSE');
    if (n.attention !== undefined) {
      const { version, state, until, available_actions: allowed } = n.attention ?? {};
      const scheduled = !n.required && n.status === 'PENDING' && n.next_action === 'SCHEDULED' &&
        instant(n.due_at) && !n.unlinked?.length && !n.quarantined?.length;
      check(identifier(n.notification_id) && text(version) && /^[a-f0-9]{64}$/.test(version) &&
        ['READ', 'SNOOZED', 'UNREAD'].includes(state) &&
        (state === 'SNOOZED' ? scheduled && until === n.due_at : until === null) &&
        Array.isArray(allowed) && allowed.length === new Set(allowed).size &&
        allowed.every(a => (a === 'mark-read' && state !== 'READ') ||
          (a === 'snooze' && scheduled && state === 'UNREAD')), 'INVALID_RESPONSE');
    }
    items.set(n.notification_id, n);
  }
  return { work_id: id, items: [...items.values()] };
}

// 工作引擎提供具租戶識別的分層執行紀錄。案件查詢則已依工作篩出扁平觀測與證據。
// 兩者都只按正式識別關聯，不能用渠道名稱、回應陣列順序或外部單號猜測。
function checkProgress(context, id, data) {
  const sameTenant = row => row?.tenant_id === context.tenant_id;
  const bound = row => object(row) && (row.tenant_id === undefined || sameTenant(row)) &&
    (row.work_id === undefined || row.work_id === id || (sameTenant(row.work_id) && row.work_id.id === id));
  const valid = condition => check(condition, 'INVALID_RESPONSE');
  if (data.completion_conditions !== undefined) valid(Array.isArray(data.completion_conditions) &&
    data.completion_conditions.every(text));
  for (const field of ['segments', 'notifications']) {
    const rows = data[field] ?? [];
    valid(Array.isArray(rows) && new Set(rows.map(row => row?.id)).size === rows.length);
    for (const row of rows) {
      valid(bound(row) && text(row.id) && text(row.status) && (row.evidence_id == null || text(row.evidence_id)));
      if (field === 'segments') valid(Number.isSafeInteger(row.revision) && row.revision > 0);
      else valid(text(row.channel) && typeof row.required_for_completion === 'boolean');
    }
  }
  if (data.threads !== undefined) valid(Array.isArray(data.threads) && data.threads.every(text) &&
    new Set(data.threads).size === data.threads.length);
  const tasks = new Map();
  for (const [field, key] of [['publication_tasks', 'task_id'], ['tasks', 'id']]) {
    const rows = data[field] ?? [];
    valid(Array.isArray(rows) && new Set(rows.map(row => row?.[key])).size === rows.length);
    for (const row of rows) {
      valid(bound(row) && text(row[key]) && text(row.operation) && text(row.status) &&
        (row.observations === undefined || (Array.isArray(row.observations) && row.observations.every(bound))));
      const other = tasks.get(row[key]);
      if (other) valid(other.operation === row.operation && (!row.channel || row.channel === other.channel));
      if (row.schedule) valid(field === 'publication_tasks' && bound(row.schedule) &&
        (row.schedule.task_id === undefined || row.schedule.task_id === row.task_id));
      const r = row.schedule?.rule;
      if (r !== undefined) {
        const positive = n => Number.isSafeInteger(n) && n > 0;
        valid(bound(r) && ((row.operation === 'publication.update' && r.mode === 'UPDATE') ||
          (row.operation === 'publication.read' && r.mode === 'CHECK')) &&
          positive(r.interval_seconds) && r.interval_seconds <= 31536000 && positive(r.target_version) &&
          ['EXCEPTIONS', 'SUMMARY'].includes(r.notify) && text(r.timezone) && instant(r.expires_at));
        try { new Intl.DateTimeFormat('zh-TW', { timeZone: r.timezone }); } catch { valid(false); }
        valid(r.source === null || (bound(r.source) && identifier(r.source.id) && positive(r.source.revision)));
        valid(r.next_action === null ? r.next_at === null :
          instant(r.next_at) && r.next_at === row.schedule.due_at && (r.next_action === 'RECONCILE' ?
            row.schedule.reconcile === true : r.source && !row.schedule.reconcile && row.schedule.control === 'ACTIVE' &&
            (r.next_action === 'CHECK' || (r.next_action === 'DISPATCH' && r.mode === 'UPDATE'))));
        const last = r.last_result;
        valid(last === null || (bound(last) && instant(last.at) &&
          ['CHECK', 'DISPATCH', 'RECONCILE'].includes(last.action) &&
          ['LIVE', 'MATCH', 'DIFFERENT', 'UNVERIFIED', 'BLOCKED', 'PENDING', 'UNKNOWN', 'FAILED'].includes(last.outcome)));
      }
      const m = row.schedule?.manual;
      if (m !== undefined) {
        valid(bound(m) && row.operation === 'publication.update' && row.schedule.control === 'ACTIVE' &&
          !row.schedule.reconcile && context.capabilities.includes('workbench:write'));
        if (['RESTRICTED', 'SOURCE_REQUIRED'].includes(m.state)) valid(Object.keys(m).length === 1);
        else {
          valid(['MANUAL_REQUIRED', 'AWAITING_VERIFICATION', 'VERIFIED', 'DIFFERENT'].includes(m.state) &&
            text(m.source) && text(m.connector_account_id) && text(m.service_id) && text(m.verification) &&
            ['MOCK', 'SANDBOX', 'PRODUCTION'].includes(m.environment) &&
            Number.isSafeInteger(m.target_version) && m.target_version > 0 && instant(m.expires_at) &&
            text(m.version) && /^[a-f0-9]{64}$/.test(m.version) && object(m.target) &&
            Object.keys(m.target).length && Object.entries(m.target).every(([key, value]) =>
              key === 'listed' ? typeof value === 'boolean' : key === 'assets' ?
                Array.isArray(value) && value.length && value.every(text) :
                ['title', 'description', 'sales_terms'].includes(key) && text(value)));
          valid((!m.report || (bound(m.report) && text(m.report.ref) && instant(m.report.reported_at))) &&
            (m.state !== 'MANUAL_REQUIRED' || !m.report) && (m.state !== 'AWAITING_VERIFICATION' || m.report) &&
            (m.state === 'VERIFIED' ? bound(m.readback) && m.readback.ref === m.source &&
              instant(m.readback.verified_at) : !m.readback));
        }
      }
      tasks.set(row[key], row);
    }
  }
  valid(object(data.attempts ?? {}));
  for (const [task, attempts] of Object.entries(data.attempts ?? {})) {
    valid(text(task) && Array.isArray(attempts) && attempts.every(a =>
      bound(a) && sameTenant(a) && a.task_id === task && text(a.id) && Array.isArray(a.observations) &&
      a.observations.every(o => bound(o) && sameTenant(o) && o.attempt_id === a.id)));
  }
  const evidence = data.completion_evidence ?? data.evidence ?? [];
  valid(Array.isArray(evidence) && evidence.every(e => bound(e) && text(e.id) && text(e.evidence_type) &&
    (data.completion_evidence ? sameTenant(e) && sameTenant(e.work_id) &&
      (!e.task_id || (sameTenant(e.task_id) && text(e.task_id.id) &&
        (tasks.has(e.task_id.id) || Object.hasOwn(data.attempts ?? {}, e.task_id.id)))) : !e.task_id || tasks.has(e.task_id))));
  const ids = new Set(evidence.map(e => e.id));
  valid(ids.size === evidence.length);
  const refs = data.completion_record?.evidence_refs;
  if (data.status === 'COMPLETED' && data.work_type === 'SERVICE_REVISION') valid(data.completion_record);
  if (data.completion_record) valid(data.status === 'COMPLETED' && Array.isArray(refs) && refs.length &&
    text(data.completion_record.verifier_version) && Number.isFinite(Date.parse(data.completion_record.completed_at)) &&
    refs.every(ref => sameTenant(ref) && ids.has(ref.id)) && new Set(refs.map(ref => ref.id)).size === refs.length);
  if (data.waiting_external) valid(Array.isArray(data.waiting_external.task_refs) &&
    ['KNOWN_PENDING', 'RESULT_UNKNOWN'].includes(data.waiting_external.waiting_reason) &&
    data.waiting_external.task_refs.every(sameTenant));
  if (data.partial_summary) valid(Array.isArray(data.partial_summary.completed_items) &&
    Array.isArray(data.partial_summary.incomplete_items) && data.partial_summary.incomplete_items.every(item =>
      bound(item) && (!item.follow_up_work_ref || sameTenant(item.follow_up_work_ref))));
  valid(Array.isArray(data.escalations ?? []) && (data.escalations ?? []).every(bound));
  valid(Array.isArray(data.reconcile ?? []) && (data.reconcile ?? []).every(text));
}

// 訂位以工作、退款以試算識別，兩者都是既有的確認入口。
const decisionPath = ({ id, query }) => (query?.purpose === 'refund' ? 'refunds/' : 'bookings/') + segment(id) + '/';

const money = value => typeof value === 'string' && /^\d+$/.test(value);
const denomination = value => text(value?.currency) && /^[A-Z]{3}$/.test(value.currency) && text(value.currency_scale_ref);
const paymentActions = ['payment-handoff', 'payment-return'];

export const availableView = (context, group) => context?.subject_kind === 'MERCHANT_USER' &&
  text(context.actor_id) && context.capabilities.includes('workbench:read') && Array.isArray(context.available_views) &&
  context.available_views.includes(group);

// GET 只讀本人工作。確認版本與付款權限均須另由同一工作的 challenge 授予。
function bookingSummary(booking) {
  const q = booking?.quote;
  check(text(booking?.quote_id) && instant(booking.expires_at) && object(q) && text(q.kind) &&
    ['PENDING', 'ACCEPTED', 'EXPIRED', 'UNAVAILABLE'].includes(booking.consent_status), 'INVALID_QUOTE');
  if (q.kind === 'agency') {
    check(Number.isSafeInteger(q.revision) && q.revision > 0 && object(q.lines) && Object.keys(q.lines).length &&
      object(q.totals_minor) && object(q.delta_minor) && instant(q.expires_at), 'INVALID_QUOTE');
    const scales = new Map();
    for (const line of Object.values(q.lines)) {
      check(text(line?.status) && money(q.totals_minor[line.currency]) &&
        (!line.depends_on || (Array.isArray(line.depends_on) && line.depends_on.every(id => Object.hasOwn(q.lines, id)))),
      'INVALID_QUOTE');
      for (const item of line.previous ? [line, line.previous] : [line]) {
        check(denomination(item) && money(item.amount) && text(item.kind) &&
          Number.isSafeInteger(item.units) && item.units > 0 && Number.isSafeInteger(item.party_size) && item.party_size > 0 &&
          (!scales.has(item.currency) || scales.get(item.currency) === item.currency_scale_ref), 'INVALID_QUOTE');
        scales.set(item.currency, item.currency_scale_ref);
      }
    }
    check(Object.entries(q.totals_minor).every(([currency, amount]) => scales.has(currency) && money(amount)) &&
      Object.entries(q.delta_minor).every(([currency, amount]) => scales.has(currency) && text(amount) && /^-?\d+$/.test(amount)),
    'INVALID_QUOTE');
  } else {
    check(denomination(q) && money(q.total_amount_minor_units) && money(q.unit_price_minor_units) &&
      Number.isSafeInteger(q.party_size) && q.party_size > 0 && Number.isSafeInteger(q.units) && q.units > 0 &&
      text(q.product_id) && object(q.terms) && instant(q.expires_at), 'INVALID_QUOTE');
  }
  return fields(booking, ['quote_id', 'quote', 'consent_status', 'expires_at']);
}

function refundPreview(value, orderId) {
  if (!denomination(value) || !text(value.id) || value.order_id !== orderId || !text(orderId) ||
      !Number.isSafeInteger(value.revision) || value.revision < 1 || !text(value.payload_hash) ||
      !/^[a-f0-9]{64}$/.test(value.payload_hash) ||
      !Number.isSafeInteger(value.amount) || value.amount <= 0 || !Number.isSafeInteger(value.fee) || value.fee < 0 ||
      !['PENDING', 'ACCEPTED'].includes(value.consent_status) || value.route !== 'original' ||
      !instant(value.expires_at) || Date.parse(value.expires_at) <= Date.now()) return;
  return fields(value, ['id', 'order_id', 'revision', 'payload_hash', 'amount', 'fee', 'currency',
    'currency_scale_ref', 'route', 'expires_at', 'consent_status']);
}

function remedySummary(context, rows, order, complaint) {
  if (!Array.isArray(rows) || !rows.every(r => text(r?.operation) && text(r.state) &&
      (r.tenant_id === undefined || r.tenant_id === context.tenant_id) &&
      (r.order_id === undefined || r.order_id === order) &&
      (r.complaint_id === undefined || r.complaint_id === complaint) &&
      (complaint || (['RESCHEDULE', 'CANCEL', 'RESEND', 'REMINDER', 'IN_TRIP'].includes(r.operation) &&
        r.refund == null && r.credit == null)) &&
      ['refund', 'credit', 'delivery'].every(k => r[k] == null || text(r[k])) &&
      (r.next_run_at == null || instant(r.next_run_at)))) return;
  return rows.map(r => fields(r, ['operation', 'state', 'delivery', 'refund', 'credit', 'next_run_at']));
}

function complaintSummary(context, work, c) {
  const merchant = context.subject_kind === 'MERCHANT_USER';
  if (merchant ? work.work_type !== 'BOOKING' || c?.work_id !== work.work_id || c?.tenant_id !== context.tenant_id :
    !context.capabilities.includes('traveler:complaint:read') || c?.order_id !== work.order_ref) return;
  if (!identifier(c?.id) || !identifier(c.order_id) || !Number.isSafeInteger(c.revision) || c.revision < 1 ||
      !text(c.status) || !['WEB', 'LINE', 'EMAIL'].includes(c.channel) ||
      (c.tenant_id !== undefined && c.tenant_id !== context.tenant_id) ||
      (c.work_id !== undefined && c.work_id !== work.work_id)) return;
  const remedies = remedySummary(context, c.remedies, c.order_id, c.id);
  if (!remedies) return;
  const item = fields(c, ['id', 'order_id', 'revision', 'status', 'channel']);
  for (const key of ['claim', 'expectation', 'resolution_reason', 'previous_resolution', 'reason']) {
    if (text(c[key])) item[key] = c[key];
  }
  item.remedies = remedies;
  if (instant(c.due_at) && Array.isArray(c.unresolved_items) && c.unresolved_items.every(text)) {
    item.due_at = c.due_at;
    item.unresolved_items = c.unresolved_items;
  }
  if (merchant) {
    item.available_actions = [];
    if (c.pending_remedies === true) item.pending_remedies = true;
    if (context.capabilities.includes('workbench:write') && Array.isArray(c.available_actions) &&
        ['OPEN', 'CHECKING', 'WAITING_CUSTOMER', 'WAITING_MERCHANT', 'WAITING_CHANNEL', 'RESOLVING', 'REOPENED',
          'ESCALATED'].includes(c.status)) {
      if (c.available_actions.includes('follow-up') && instant(c.follow_up_due_at) && Date.parse(c.follow_up_due_at) > Date.now()) {
        item.follow_up_due_at = c.follow_up_due_at;
        item.available_actions.push('follow-up');
      }
      if (c.available_actions.includes('resolve') && !c.pending_remedies &&
          (!('unresolved_items' in c) || item.unresolved_items)) item.available_actions.push('resolve');
    }
  } else if (context.capabilities.includes('traveler:complaint:reopen') && ['RESOLVED', 'CLOSED'].includes(c.status) &&
      Array.isArray(c.available_actions) && c.available_actions.includes('reopen') &&
      instant(c.reopen_due_at) && Date.parse(c.reopen_due_at) > Date.now()) {
    item.reopen_due_at = c.reopen_due_at;
    item.available_actions = ['reopen'];
  }
  return item;
}

function travelerWork(context, id, value) {
  check(text(value.status) && (value.work_id === id || (value.work_id === undefined && !value.order && !value.booking && !value.contact)) &&
    (value.tenant_id === undefined || value.tenant_id === context.tenant_id), 'INVALID_RESPONSE');
  const work = fields(value, ['work_id', 'status', 'order_ref', 'customer_message', 'next_step', 'updated_at']);
  if (value.order) {
    const order = value.order;
    check(text(value.order_ref) && text(order.status) && text(order.payment_status) && text(order.supplier_booking_status) &&
      Array.isArray(order.refunds) && order.refunds.every(r => denomination(r) && text(r.state) &&
        money(r.amount_minor_units)), 'INVALID_ORDER');
    work.order = fields(order, ['status', 'payment_status', 'supplier_booking_status']);
    work.order.refunds = order.refunds.map(r =>
      fields(r, ['state', 'amount_minor_units', 'currency', 'currency_scale_ref', 'notification']));
    if (context.capabilities.includes('traveler:aftercare:read') && identifier(work.order_ref)) {
      const progress = remedySummary(context, order.aftercare, work.order_ref);
      if (progress?.length) work.order.aftercare = progress;
    }
    const complaint = complaintSummary(context, work, value.complaint);
    if (complaint) work.complaint = complaint;
    if (order.payment_status === 'CAPTURED' && context.capabilities.includes('traveler:refund:confirm')) {
      const preview = refundPreview(value.refund_preview, value.order_ref);
      if (preview) work.refund_preview = preview;
    }
  }
  if (value.booking) work.booking = bookingSummary(value.booking);
  const c = value.contact;
  if (c && context.capabilities.includes('traveler:contact:read') && Number.isSafeInteger(c.owner_epoch) &&
      ['RUNNING', 'WAITING_INPUT', 'WAITING_DECISION', 'WAITING_EXTERNAL'].includes(value.status) &&
      c.owner_epoch > 0 && ['WEB', 'LINE', 'EMAIL', 'VOICE'].includes(c.channel) &&
      ['AI_ACTIVE', 'HUMAN_REQUESTED', 'HUMAN_QUEUED', 'HUMAN_ACTIVE', 'AI_RESUME_PENDING'].includes(c.status)) {
    work.contact = fields(c, ['channel', 'status', 'owner_epoch']);
    if (text(c.brand)) work.contact.brand = c.brand;
    const allowed = [];
    if (context.capabilities.includes('traveler:contact:human') && c.channel !== 'VOICE' &&
        c.status === 'AI_ACTIVE' && Array.isArray(c.available_actions) && c.available_actions.includes('human')) {
      allowed.push('human');
    }
    if (context.capabilities.includes('traveler:contact:message')) {
      if (Array.isArray(c.sessions) && c.sessions.every(s =>
          ['WEB', 'LINE', 'EMAIL', 'VOICE'].includes(s?.channel) &&
          ['CONNECTING', 'ACTIVE', 'TRANSFERRING', 'DISCONNECTED', 'CLOSED'].includes(s?.status))) {
        work.contact.sessions = c.sessions.map(s => fields(s, ['channel', 'status']));
      }
      if (Array.isArray(c.events) && c.events.every(e =>
          identifier(e?.event_id) && Number.isSafeInteger(e.sequence) && e.sequence >= 1 &&
          ['INBOUND_MESSAGE', 'AI_RESPONSE', 'HUMAN_RESPONSE'].includes(e.event_type) &&
          ['WEB', 'LINE', 'EMAIL', 'VOICE'].includes(e.channel_type) &&
          instant(e.occurred_at) && typeof e.content_available === 'boolean')) {
        work.contact.events = c.events.map(e =>
          fields(e, ['event_id', 'sequence', 'event_type', 'channel_type', 'occurred_at', 'content_available']));
      }
      if (Array.isArray(c.attachments) && c.attachments.every(a =>
          identifier(a?.attachment_id) && ATTACHMENT_PURPOSES.includes(a.purpose) &&
          ATTACHMENT_MEDIA_KINDS.includes(a.media_kind) && text(a.label)) &&
          new Set(c.attachments.map(a => a.attachment_id)).size === c.attachments.length) {
        work.contact.attachments = c.attachments.map(a =>
          fields(a, ['attachment_id', 'purpose', 'media_kind', 'label']));
      }
      if (Array.isArray(c.receipts) && c.receipts.every(r =>
          identifier(r?.event_id) && instant(r.occurred_at))) {
        work.contact.receipts = c.receipts.map(r => fields(r, ['event_id', 'occurred_at']));
      }
      if (c.channel !== 'VOICE' && Array.isArray(c.available_actions)) {
        for (const action of TRAVELER_MESSAGE_ACTIONS) {
          if (action === 'attach' && !work.contact.attachments?.length) continue;
          if (c.available_actions.includes(action)) allowed.push(action);
        }
      }
    }
    if (allowed.length) work.contact.available_actions = allowed;
  }
  return work;
}

// 只有這種會話能成為轉接目標，與 services/application/threads.py 的 transfer 相同。
export const transferable = sessions => (sessions || []).filter(s => s.raw_status === 'ACTIVE' && s.channel_type === 'VOICE');

// 只呈現同店、同工作且仍待決定的服務改版或營運改善。GET 只有可核對的摘要，不能用來提交。
export function revisionCard(context, id, data) {
  const ref = data?.waiting_decision?.decision_ref;
  const card = data?.decision_card;
  if (data?.status === 'WAITING_DECISION' &&
      ref?.tenant_id === context.tenant_id && text(ref.id) && ref.id === card?.decision_id &&
      card.status === 'PENDING' && card.display_payload?.work_id?.id === id &&
      card.display_payload.work_id.tenant_id === context.tenant_id) {
    if (data.work_type === 'SERVICE_REVISION' && card.decision_type === 'SERVICE_REVISION_APPROVAL') return card;
    if (data.work_type === 'IMPROVEMENT' && data.can_review_improvement === true &&
        improvementDecision(context, data, card)) return card;
  }
}

// 目前狀態與登入者可以提出的 Thread 操作，對照 services/conversations/ownership.py 的 transition_lease()
// 與 threads.py 的 reply、transfer。畫面與送出都只看這份清單。這裡只避免提出必然被拒的操作，是否成立仍由
// 伺服器判定。租約到期、停用、結束或不存在時 lease_active 為 false。轉接不需要租約，因此只看會話狀態。
export function threadActions(context, data) {
  if (!context.capabilities.includes('workbench:write')) return [];
  const { state, owner, lease_active } = data.header.ownership ?? {};
  const mine = text(context.actor_id) && owner?.id === context.actor_id;
  const actions = [];
  if (lease_active && ['HUMAN_REQUESTED', 'HUMAN_QUEUED'].includes(state) && !mine) actions.push('claim');
  if (lease_active && state === 'HUMAN_ACTIVE' && mine) actions.push('release', 'reply');
  if (transferable(data.sessions).length) actions.push('transfer');
  return actions;
}

function verifiedStore(context) {
  if (!['store_snapshot', 'login_ref', 'store_choices', 'store_label'].some(k => Object.hasOwn(context, k))) return context;
  const opaque = id => text(id) && /^[a-f0-9]{32}$/.test(id);
  const choices = context.store_choices;
  check(context.subject_kind === 'MERCHANT_USER' && text(context.actor_id) && text(context.tenant_id) &&
    Array.isArray(context.capabilities) && context.capabilities.includes('workbench:read') &&
    text(context.store_label) && opaque(context.login_ref) && text(context.store_snapshot) &&
    /^[a-f0-9]{64}$/.test(context.store_snapshot) && Array.isArray(choices) &&
    choices.every(row => object(row) && text(row.label) && text(row.tenant_id) && row.tenant_id !== context.tenant_id &&
      opaque(row.selection_id) && Object.keys(row).length === 3) &&
    new Set(choices.map(row => row.tenant_id)).size === choices.length &&
    new Set(choices.map(row => row.selection_id)).size === choices.length, 'SCOPE_DENIED');
  return context;
}

// fetchSession 必須固定在一次已驗證登入與店家。每次請求綁定發起操作的快照，晚到請求不能改用他店快照。
export function application(fetchSession, domains = {}) {
  // 旅客動作、支援單次查閱與商家受管功能（含導入）只由本次登入的受管服務授權，不能用注入的假 adapter 覆寫。
  const domainFor = group => ['traveler', 'travelerWork', 'travelerContent', 'settings', 'connection', 'rules', 'onboarding', 'metrics', 'support'].includes(group)
    ? undefined : domains[group];
  async function send(path, body, headers = {}, { signal, verify, audio } = {}) {
    const activeSignal = signal || AbortSignal.timeout(15_000);
    const response = await fetchSession('/v1/' + path, body === undefined ?
      { method: verify ? 'HEAD' : 'GET', cache: 'no-store', signal: activeSignal, ...(Object.keys(headers).length && { headers }) } : {
        method: 'POST', headers: { 'Content-Type': 'application/json', ...headers },
        body: JSON.stringify(body), signal: activeSignal,
      });
    if (!response.ok) {
      const problem = verify ? {} : await response.json().catch(() => ({}));
      throw { ...problem, status: response.status };
    }
    if (verify) return null;
    if (audio) {
      const blob = await response.blob();
      check(blob.type === 'audio/wav' && blob.size > 0, 'INVALID_RESPONSE');
      return blob;
    }
    const result = await response.json();
    check(object(result), 'INVALID_RESPONSE');
    return result;
  }

  const scoped = context => (path, body, headers = {}, options = {}) => send(path, body,
    context.store_snapshot ? { ...headers, 'X-Store-Snapshot': context.store_snapshot } : headers, options);

  async function readOnboarding(context, channel) {
    const writable = context.capabilities.includes('workbench:write');
    const data = await scoped(context)('onboarding?channel=' + segment(channel));
    return onboardingView(context, data, channel, writable);
  }

  return {
    async context(current, selection_id) {
      if (current === undefined) return verifiedStore(await send('context'));
      check(verifiedStore(current).store_choices?.some(choice => choice.selection_id === selection_id), 'INVALID_STORE');
      return verifiedStore(await scoped(current)('context', { selection_id }));
    },
    async read(context, route, { signal, verify = false } = {}) {
      const request = scoped(context);
      const { group, id, query = {} } = route;
      if (supportSession(context)) {
        check(group === 'support' && id === undefined && !Object.keys(query).length, 'CAPABILITY_UNAVAILABLE');
        return { data: {}, actions: ['inspect'] };
      }
      if (group === 'workspace') {
        const canVerify = context.subject_kind === 'TRAVELER' &&
          context.capabilities.includes('traveler:contact:verify');
        return { data: context, actions: canVerify ? ['verify'] : [] };
      }
      if (['traveler', 'travelerWork', 'travelerContent'].includes(group)) {
        requireAccess(context, 'TRAVELER', 'traveler:work:read');
      } else if (group === 'partner') {
        requireAccess(context, 'PARTNER', 'partner:workbench:read');
        requireAccess(context, 'PARTNER', 'workbench:read');
      } else requireAccess(context, 'MERCHANT_USER', 'workbench:read');

      if (group === 'travelerContent') {
        requireAccess(context, 'TRAVELER', 'traveler:contact:read');
        requireAccess(context, 'TRAVELER', 'traveler:contact:message');
        const { event, kind } = query;
        check(Object.keys(query).length === 2 && kind === 'text' && identifier(event), 'UNSUPPORTED_FILTER');
        const path = 'traveler/works/' + segment(id) + '/events/' + segment(event) + '/text';
        const data = await request(path, undefined, {}, { signal, verify });
        if (!verify) check(data.event_id === event && text(data.text), 'INVALID_RESPONSE');
        return { data, actions: [] };
      }

      // 媒體只存放在當次檢視元件，不能進入 Interaction 的路由歷史或草稿。
      if (group === 'threadContent') {
        const { event, kind } = query;
        check(Object.keys(query).length === 2 && ['text', 'audio'].includes(kind), 'UNSUPPORTED_FILTER');
        const path = 'threads/' + segment(id) + '/content/' + segment(event) + '/' + kind;
        const data = await request(path, undefined, {}, { signal, verify, audio: kind === 'audio' });
        if (!verify && kind === 'text') check(data.event_id === event && text(data.text), 'INVALID_RESPONSE');
        return { data, actions: [] };
      }

      const domain = domainFor(group);
      if (domain) {
        const result = await domain.read(route);
        if (result.actions?.length) check(text(result.version), 'MISSING_VERSION');
        return result;
      }
      const canWrite = context.capabilities.includes('workbench:write');
      const page = new URLSearchParams(query);
      let data, actions = [];
      switch (group) {
        case 'decisions':
          check(!page.size, 'UNSUPPORTED_FILTER');
          data = await request('decisions');
          break;
        // 商家決定。原因、證據摘要、影響與選項都由伺服器取自批准綁定的內容，這裡不另外組字。
        // 已處理、過期或內容已變更時仍有內容，但沒有可送出的操作。
        case 'decision': {
          requireAccess(context, 'MERCHANT_USER', 'workbench:write');
          const { nonce, ...card } = await request(decisionPath(route) + 'challenge', {});
          check((query.purpose === 'refund' ? card.id : card.work_id) === id && text(card.id) && text(card.status) &&
            text(card.payload_hash) && Number.isSafeInteger(card.revision) && text(card.reason) &&
            text(card.evidence_summary) && text(card.impact) && text(card.amount) && text(card.currency) &&
            (query.purpose !== 'refund' || text(card.discretionary)) &&
            Number.isFinite(Date.parse(card.expires_at)), 'INVALID_DECISION');
          const open = card.status === 'PENDING' && card.can_decide === true;
          check(!open || text(nonce), 'INVALID_DECISION');
          return { data: card, actions: open ? ['choose'] : [], version: card.payload_hash,
            confirmation: open ? { nonce, id: card.id, revision: card.revision, payload_hash: card.payload_hash } : undefined };
        }
        case 'traveler': {
          check(Object.keys(query).every(k => k === 'purpose' && query[k] === 'refund'), 'UNSUPPORTED_FILTER');
          if (query.purpose === 'refund') {
            requireAccess(context, 'TRAVELER', 'traveler:refund:confirm');
            const expected = refundPreview(route.preview, route.orderId);
            check(text(route.workId) && expected && expected.id === id && expected.consent_status === 'PENDING',
              'INVALID_PREVIEW');
            const card = await request('refunds/' + segment(id) + '/challenge', {});
            const preview = refundPreview(card, route.orderId);
            check(text(card.nonce) && preview && Object.keys(expected).every(k => preview[k] === expected[k]),
              'STALE_PREVIEW');
            return { data: { work_id: route.workId, order_ref: route.orderId, refund_preview: preview, quote: id,
              expires_at: preview.expires_at }, actions: ['accept'], version: preview.payload_hash,
              confirmation: fields(card, ['nonce', 'id', 'revision', 'payload_hash']) };
          }
          requireAccess(context, 'TRAVELER', 'traveler:booking:confirm');
          const challenge = await request('bookings/' + segment(id) + '/challenge', {});
          check(challenge.work_id === id && text(challenge.id) && text(challenge.payload_hash) &&
            Number.isSafeInteger(challenge.revision) && challenge.revision > 0 &&
            (challenge.tenant_id === undefined || challenge.tenant_id === context.tenant_id), 'INVALID_DECISION');
          const booking = bookingSummary(challenge);
          check(!route.quoteId || route.quoteId === booking.quote_id, 'STALE_QUOTE');
          const binding = fields(challenge, ['id', 'revision', 'payload_hash']);
          data = { work_id: id, booking, quote: booking.quote_id, expires_at: booking.expires_at };
          if (currentQuote(booking)) {
            check(text(challenge.nonce), 'INVALID_DECISION');
            return { data, actions: ['accept'], version: binding.payload_hash,
              confirmation: { nonce: challenge.nonce, ...binding } };
          }
          if (booking.consent_status === 'ACCEPTED' && booking.quote.kind !== 'agency' && text(route.orderId) &&
              Array.isArray(challenge.available_actions)) {
            actions = paymentActions.filter(action => challenge.available_actions.includes(action));
          }
          return { data, actions, version: binding.payload_hash };
        }
        case 'rules':
        case 'settings':
        case 'connection': {
          check(availableView(context, group), 'CAPABILITY_UNAVAILABLE');
          check(!page.size && id === undefined, 'UNSUPPORTED_FILTER');
          const result = await request(group);
          check(result.tenant_id === undefined || result.tenant_id === context.tenant_id, 'INVALID_RESPONSE');
          if (group === 'rules') return rulesView(context, result, canWrite);
          return group === 'settings' ? memberSettings(context, result, canWrite) : channelConnections(result, canWrite);
        }
        case 'support': {
          check(availableView(context, group), 'CAPABILITY_UNAVAILABLE');
          check(id === undefined && (!page.size || (page.size === 1 && identifier(query.task_id) &&
            text(route.workId) && text(route.operation))), 'UNSUPPORTED_FILTER');
          return supportView(context, route, await request(page.size ? 'support?' + page : 'support'));
        }
        case 'metrics': {
          check(availableView(context, group), 'CAPABILITY_UNAVAILABLE');
          check(id === undefined && (!page.size || reportPeriod(query)), 'UNSUPPORTED_FILTER');
          return metricsView(context, query, await request(page.size ? 'metrics?' + page : 'metrics'));
        }
        case 'quote':
        case 'package':
        case 'conversation':
        case 'voice':
        case 'aftercare':
          data = await request('journeys/' + segment(id) + '/trace');
          check(data.work_id === id && text(data.case_id) && text(data.work_status), 'INVALID_RESPONSE');
          if (group === 'voice') {
            data.status_text = data.voice.at(-1)?.status ?? '尚無語音工作階段';
            data.requirement_text = data.objective;
            data.result_text = data.view_state === 'PARTIAL' ? '仍有待確認項目' : data.work_status;
          }
          if (canWrite && data.synthetic_intake && group === 'quote') actions = ['inquire', 'book'];
          if (canWrite && ['voice', 'conversation'].includes(group)) actions = ['take-over', 'return-to-ai'];
          if (canWrite && data.synthetic_intake) {
            if (group === 'conversation') actions.push('text');
            if (group === 'aftercare') actions.push('complain', 'refund');
            if (group === 'voice') actions.push(data.voice.at(-1)?.status === 'ACTIVE' ? 'end' : 'call');
          }
          return { data, actions, version: String(data.revision), view_state: data.view_state };
        case 'thread': {
          // FV1-INTERACTION-TIMELINE：受管入口禁止 query，見 specs/full_v1/application/README.md。
          check(!Object.keys(query).length, 'UNSUPPORTED_FILTER');
          data = await request('threads/' + segment(id) + '/timeline');
          check(data.header?.tenant_id === context.tenant_id && data.header.thread?.id === id &&
            data.header.thread.tenant_id === context.tenant_id, 'INVALID_RESPONSE');
          return { data, actions: threadActions(context, data), version: String(data.header.revision), view_state: data.view_state };
        }
        // 唯讀分支：伺服器既有 _READS（audio／citations／receipts）本卡才接線，用於分層錄音存取、
        // 引用與送達收據呈現；不重算授權，直接轉發同一受管入口的既有唯讀動作。
        case 'threadAudio':
        case 'threadCitations':
        case 'threadReceipts': {
          check(!Object.keys(query).length, 'UNSUPPORTED_FILTER');
          const action = { threadAudio: 'audio', threadCitations: 'citations', threadReceipts: 'receipts' }[group];
          data = await request('threads/' + segment(id) + '/' + action);
          return { data, actions: [], view_state: 'READY' };
        }
        case 'partner': data = await request('partner/workbench/query', query); break;
        case 'travelerWork':
          check(!page.size, 'UNSUPPORTED_FILTER');
          data = travelerWork(context, id, await request('traveler/works/' + segment(id)));
          return { data, actions: [...(data.contact?.available_actions ?? []), ...(data.complaint?.available_actions ?? [])],
            version: data.contact?.owner_epoch };
        case 'home':
        case 'works':
        case 'search': {
          check(Object.keys(query).every(k => ['limit', 'cursor'].includes(k) ||
            (group === 'search' && Object.hasOwn(WORK_SEARCH, k))), 'UNSUPPORTED_FILTER');
          if (group === 'search') check(Object.keys(WORK_SEARCH).some(k => text(query[k])), 'q');
          data = await request((group === 'home' ? 'workbench/home' : group) + (page.size ? '?' + page : ''));
          const sameStore = row => object(row) && (row.tenant_id === undefined || row.tenant_id === context.tenant_id);
          check(sameStore(data) && Array.isArray(data.items) &&
            data.items.every(row => sameStore(row) && text(row.work_id) && text(row.status) && text(row.objective) &&
              (row.work_status === undefined || (sameStore(row.work_status) && row.work_status.work_id === row.work_id))) &&
            new Set(data.items.map(row => row.work_id)).size === data.items.length, 'INVALID_RESPONSE');
          if (group === 'search') checkSearch(context, query, data);
          if (group === 'home' && canWrite && data.available_cases?.length) {
            const cases = data.available_cases;
            check(text(context.actor_id) && Array.isArray(cases) &&
              cases.every(c => sameStore(c) && text(c?.case_id) && text(c.label)) &&
              new Set(cases.map(c => c.case_id)).size === cases.length, 'INVALID_RESPONSE');
            actions = ['propose'];
          }
          break;
        }
        case 'notifications':
          check(!page.size, 'UNSUPPORTED_FILTER');
          try {
            data = notifications(context, id, await request('works/' + segment(id) + '/notifications'));
            actions = [...new Set(data.items.flatMap(n => n.attention?.available_actions ?? []))];
          } catch (error) {
            if (error.status !== 422 || error.code !== 'CAPABILITY_UNAVAILABLE') throw error;
            return { view_state: 'UNAVAILABLE', actions: [], data: { work_id: id } };
          }
          break;
        case 'link':
        case 'work': {
          if (group === 'link') {
            check(Object.keys(query).every(k => ['source', 'expires_at'].includes(k)), 'query');
            const link = await request('links/work/' + segment(id) + (page.size ? '?' + page : ''));
            check(link.source === (query.source ?? 'direct'), 'INVALID_RESPONSE');
            data = link.work;
          } else data = await request('workbench/works/' + segment(id) + '/status');
          check(data?.work_id === id && text(data.status) &&
            (data.tenant_id === undefined || data.tenant_id === context.tenant_id), 'INVALID_RESPONSE');
          if (route.caseId) check(data.case_id === route.caseId && data.work_type === 'SERVICE_REVISION', 'INVALID_RESPONSE');
          if (route.source === 'metrics') check(data.work_type === 'IMPROVEMENT', 'INVALID_RESPONSE');
          if ('fees' in data) data = { ...data, fees: workFees(context, id, data.fees) };
          if (data.work_type === 'IMPROVEMENT') {
            data = { ...data, improvements: improvementResults(context, data),
              decision_card: canWrite ? revisionCard(context, id, data) : undefined };
          }
          checkProgress(context, id, data);
          if ('complaints' in data) {
            const claim = Array.isArray(data.complaints) && data.complaints.length === 1 &&
              complaintSummary(context, data, data.complaints[0]);
            data = { ...data, complaints: claim ? [claim] : [] };
          }
          if (!canWrite) break;
          actions = ['take-over', 'return-to-ai'];
          actions.push(...(data.complaints?.[0]?.available_actions ?? []));
          if (data.work_type === 'IMPROVEMENT' && data.can_track === true &&
              data.improvements.some(trackable)) actions.push('observe');
          if (data.stop_requested === true) break;
          if (!['COMPLETED', 'CANCELLED', 'FAILED'].includes(data.status) &&
              Array.isArray(data.available_actions) && data.available_actions.includes('stop')) actions.push('stop');
          if (data.publication_tasks?.some(task => scheduleCommands(task).length)) actions.push('schedule');
          const missing = data.waiting_input?.missing_fields;
          if (data.work_type === 'SERVICE_REVISION' && data.status === 'WAITING_INPUT' && Array.isArray(missing) &&
              missing.every(key => ['asset_ref', 'rights_confirmed'].includes(key))) {
            actions.push(missing.length ? 'input' : 'request-decision');
          }
          const card = revisionCard(context, id, data);
          if (card && Number.isSafeInteger(card.revision) && card.revision > 0 && text(card.payload_hash) &&
              Date.parse(card.expires_at) > Date.now() && Array.isArray(card.options) && card.options.length &&
              card.options.every(o => text(o?.option_id) && text(o.description)) &&
              new Set(card.options.map(o => o.option_id)).size === card.options.length &&
              (data.work_type === 'IMPROVEMENT' || (text(card.display_payload.content) && text(card.display_payload.customer_impact) &&
              text(card.display_payload.price?.amount_minor_units)))) actions.push('request-decision');
          break;
        }
        case 'onboarding': {
          check(id === undefined && Object.keys(query).every(k => k === 'channel'), 'UNSUPPORTED_FILTER');
          const channel = query.channel ?? 'DIRECT';
          check(text(channel) && channel !== '*', 'UNSUPPORTED_FILTER');
          check(availableView(context, group), 'CAPABILITY_UNAVAILABLE');
          try {
            return await readOnboarding(context, channel);
          } catch (error) {
            if (error.status !== 422) throw error;
            return { view_state: 'UNAVAILABLE', actions: [], data: {
              code: error.code ?? 'CAPABILITY_UNAVAILABLE', detail: error.detail ?? '目前無法使用導入服務。',
            } };
          }
        }
        default: throw { code: 'CAPABILITY_UNAVAILABLE' };
      }
      const list = ['decisions', 'partner', 'home', 'works', 'search', 'notifications'].includes(group);
      if (list) check(Array.isArray(data.items), 'INVALID_RESPONSE');
      return { data, actions, view_state: data.view_state ?? (list && !data.items.length ? 'EMPTY' : 'READY') };
    },
    async command(context, route, command, approval, isCurrent = () => true) {
      const request = scoped(context);
      const { action, body, key } = route.group === 'onboarding' ? structuredClone(command) : command;
      const domain = domainFor(route.group);
      const travelerRoute = ['traveler', 'travelerWork'].includes(route.group) ||
        (route.group === 'workspace' && action === 'verify') ||
        (route.group === 'support' && action === 'inspect');
      if (!travelerRoute) requireAccess(context, 'MERCHANT_USER', 'workbench:write');
      if (domain && !(route.group === 'workspace' && action === 'verify')) return domain.command(route, command);
      // 唯讀核對動作（lease-evidence／transfer-evidence／takeover-evidence）不經過 Interaction.submit()，沒有
      // Idempotency-Key 可帶（本身不是會寫入或觸發操作的命令，不需要去重）；key 為 falsy 時
      // 不送出這個標頭，不送出字面 "undefined"。
      const headers = key ? { 'Idempotency-Key': key } : {};
      if (route.group === 'support' && action === 'inspect') {
        check(supportSession(context), 'CAPABILITY_UNAVAILABLE');
        validate(route.group, action, body);
        const result = await request('support/inspect', { approval_id: body.approval_id });
        check((result.tenant_id === undefined || result.tenant_id === context.tenant_id) &&
          text(result.channel) && (result.checked_at === null || instant(result.checked_at)), 'INVALID_RESPONSE');
        return fields(result, ['channel', 'checked_at']);
      }
      if (route.group === 'workspace' && action === 'verify') {
        requireAccess(context, 'TRAVELER', 'traveler:contact:verify');
        validate(route.group, action, body);
        check(text(key), 'MISSING_KEY');
        const result = await request('traveler/verify', body, headers);
        check(result.challenge_id === body.challenge_id &&
          ['VERIFIED', 'FAILED', 'EXPIRED', 'MISMATCH'].includes(result.status), 'INVALID_RESPONSE');
        if (result.status !== 'VERIFIED') return fields(result, ['status', 'challenge_id']);
        check(instant(result.verified_at), 'INVALID_RESPONSE');
        const out = fields(result, ['status', 'challenge_id', 'verified_at']);
        if (identifier(result.work_id)) out.work_id = result.work_id;
        return out;
      }
      if (route.group === 'notifications') {
        requireAccess(context, 'MERCHANT_USER', 'workbench:read');
        validate(route.group, action, body);
        check(text(key), 'MISSING_KEY');
        const result = await request('works/' + segment(route.id) + '/notifications', { action, ...body }, headers);
        check(result.work_id === route.id && result.notification_id === body.notification_id &&
          result.if_match_version === body.if_match_version && result.action === action, 'INVALID_RESPONSE');
        return result;
      }
      if (storeChange(route.group, action)) {
        requireAccess(context, 'MERCHANT_USER', 'workbench:read');
        check(availableView(context, route.group) && text(key), 'CAPABILITY_UNAVAILABLE');
        validate(route.group, action, body);
        if (route.group === 'support') {
          check(identifier(body.task_id) && body.task_id === route.query?.task_id && text(route.workId) &&
            text(route.operation), 'INVALID_TASK');
          const result = await request('support/' + action, body, headers);
          const { data } = supportView(context, route, result);
          check(Number.isSafeInteger(data.revision) && data.revision >= body.expected_revision, 'INVALID_TASK');
          return fields(data, ['task_id', 'work_id', 'status', 'revision']);
        }
        let payload = body;
        if (route.group === 'rules' && action === 'save') {
          check(text(approval?.nonce) && approval.rule === body.rule &&
            approval.version === body.expected_version, 'STALE_RULE');
          payload = { ...body, revision: approval.revision, payload_hash: approval.payload_hash };
          headers['X-Approval-Nonce'] = approval.nonce;
        }
        const result = await request(route.group + '/' + action, payload, headers);
        if (route.group === 'metrics') return planReceipt(context, result);
        if (route.group === 'rules') {
          check(result.rule === body.rule, 'INVALID_RULE');
          if (action === 'preview') {
            const { nonce, coverage, overlapping_rules, ...row } = result;
            check(text(nonce) && row.version === body.expected_version && coverage === 'SINGLE_EFFECTIVE_RULE', 'INVALID_RULE');
            return { nonce, row: rulesView(context, { rules: [row] }, true).data.rules[0],
              overlapping_rules: overlappingRules(overlapping_rules ?? []) };
          }
          const expected = { save: 'APPROVED', pause: 'PAUSED', resume: 'ACTIVE', withdraw: 'WITHDRAWN' };
          check(result.status === expected[action] && (action !== 'save' ||
            (result.revision === payload.revision && text(result.approval_id))), 'INVALID_RESPONSE');
          if (action === 'pause' || action === 'resume') {
            check(text(result.approval_id) && Number.isSafeInteger(result.control_sequence) &&
              result.control_sequence > 0, 'INVALID_RESPONSE');
          }
          const evidence = action === 'withdraw' ? [] : ['approval_id', action === 'save' ? 'revision' : 'control_sequence'];
          return fields(result, ['rule', 'status', ...evidence]);
        }
        if (route.group === 'settings') {
          if (action === 'notifications') {
            check(result.status === body.change && text(result.version) && result.version !== body.expected_version &&
              Number.isSafeInteger(result.revision) && result.revision > 1, 'INVALID_RESPONSE');
            return fields(result, ['status', 'version', 'revision']);
          }
          if (action === 'export') {
            check(result.status === 'EXPORTED_REFERENCE' && result.id === body.range && result.purpose === body.purpose &&
              text(result.fragment_ref) && text(result.source_revision) && Number.isSafeInteger(result.revision), 'INVALID_RESPONSE');
            return fields(result, ['status', 'id', 'purpose', 'fragment_ref', 'revision', 'source_revision']);
          }
          check(result.status === 'APPLIED' && Array.isArray(result.reassigned_work_ids) &&
            result.reassigned_work_ids.every(text), 'INVALID_RESPONSE');
          return fields(result, ['status', 'reassigned_work_ids']);
        }
        check(result.status === (action === 'pause' ? 'PAUSED' : 'RESUMED') &&
          Number.isSafeInteger(result.revision) && result.revision > 0, 'INVALID_RESPONSE');
        return fields(result, ['status', 'revision']);
      }
      // claim／release／reply／transfer 都打同一個受管入口，session_id／expected_epoch 等欄位已由 forms.validate 核對。
      if (route.group === 'thread') return request('threads/' + segment(route.id) + '/' + action, body, headers);
      if (route.group === 'decision' && action === 'choose') {
        check(text(approval?.nonce) && approval.payload_hash === command.version, 'STALE_DECISION');
        const { nonce, ...binding } = approval;
        return request(decisionPath(route) + (route.query?.purpose === 'refund' ? 'decide' : 'approve'),
          { ...binding, option: body.option_id }, { ...headers, 'X-Approval-Nonce': nonce });
      }
      if ((route.group === 'travelerWork' && action === 'reopen') || (route.group === 'work' && complaintAction(action))) {
        if (action === 'reopen') {
          for (const right of ['traveler:work:read', 'traveler:complaint:read', 'traveler:complaint:reopen']) {
            requireAccess(context, 'TRAVELER', right);
          }
        }
        validate(route.group, action, body);
        check(text(key) && !Object.keys(route.query ?? {}).length, 'STALE_FORM');
        const result = await request('journeys/' + segment(route.id) + '/complain', body, headers);
        const status = action === 'reopen' ? 'REOPENED' : action === 'resolve' ? 'RESOLVED' :
          body.waiting_for_customer ? 'WAITING_CUSTOMER' : 'RESOLVING';
        check(result.complaint_id === body.complaint_id && result.revision === body.expected_revision + 1 &&
          result.status === status, 'INVALID_RESPONSE');
        return fields(result, ['complaint_id', 'revision', 'status']);
      }
      if (route.group === 'travelerWork' && travelerMessageAction(action)) {
        for (const right of ['traveler:work:read', 'traveler:contact:read', 'traveler:contact:message']) {
          requireAccess(context, 'TRAVELER', right);
        }
        validate(route.group, action, body);
        check(text(key) && !Object.keys(route.query ?? {}).length, 'STALE_FORM');
        const result = await request('traveler/works/' + segment(route.id) + '/' + action, body, headers);
        check(result.work_id === route.id && result.event_id === key && result.action === action &&
          ['CREATED', 'DUPLICATE'].includes(result.outcome) &&
          ['WEB', 'LINE', 'EMAIL'].includes(result.channel), 'INVALID_RESPONSE');
        return fields(result, ['work_id', 'event_id', 'action', 'outcome', 'channel']);
      }
      if (route.group === 'travelerWork') {
        for (const right of ['traveler:work:read', 'traveler:contact:read', 'traveler:contact:human']) {
          requireAccess(context, 'TRAVELER', right);
        }
        validate(route.group, action, body);
        check(text(key) && command.version === body.expected_epoch && !Object.keys(route.query ?? {}).length,
          'STALE_FORM');
        const result = await request('traveler/works/' + segment(route.id) + '/human', body, headers);
        check(result.work_id === route.id && result.status === 'HUMAN_REQUESTED' &&
          result.owner_epoch === body.expected_epoch + 1, 'INVALID_RESPONSE');
        return fields(result, ['work_id', 'status', 'owner_epoch']);
      }
      if (route.group === 'traveler' && paymentActions.includes(action)) {
        requireAccess(context, 'TRAVELER', 'traveler:booking:confirm');
        check(!route.query?.purpose && text(route.orderId) && !Object.keys(body).length, 'INVALID_PAYMENT_REQUEST');
        const result = await request('bookings/' + segment(route.id) + '/' + action, {}, headers);
        check(result.order_id === route.orderId, 'INVALID_ORDER');
        if (action === 'payment-return') {
          check(text(result.payment_status) && text(result.supplier_booking_status), 'INVALID_PAYMENT_RESULT');
          return fields(result, ['order_id', 'payment_status', 'supplier_booking_status']);
        }
        const link = new URL(result.link_ref);
        check(['https:', 'payment-link:'].includes(link.protocol) && link.hostname && !link.username && !link.password &&
          text(result.route) && /^[A-Z]{3}$/.test(result.currency) && (money(result.amount_minor) ||
            (Number.isSafeInteger(result.amount_minor) && result.amount_minor > 0)), 'INVALID_PAYMENT_RESULT');
        // 只呈現受管交接參考。頁面不導向站外，不保存連結中的查詢參數或片段。
        return { ...fields(result, ['order_id', 'route', 'amount_minor', 'currency']),
          link_ref: link.hostname + link.pathname };
      }
      if (route.group === 'traveler' && action === 'accept') {
        if (route.query?.purpose === 'refund') {
          requireAccess(context, 'TRAVELER', 'traveler:refund:confirm');
          check(text(approval?.nonce) && approval.payload_hash === command.version && approval.id === route.id,
            'STALE_PREVIEW');
          const { nonce, ...binding } = approval;
          const result = await request('refunds/' + segment(route.id) + '/confirm',
            { ...binding, option: 'accept' }, { ...headers, 'X-Approval-Nonce': nonce });
          check(result.preview_id === route.id && result.status === 'ACCEPTED', 'INVALID_RESPONSE');
          return fields(result, ['preview_id', 'status']);
        }
        requireAccess(context, 'TRAVELER', 'traveler:booking:confirm');
        check(text(approval?.nonce) && approval.payload_hash === command.version, 'STALE_QUOTE');
        const { nonce, ...binding } = approval;
        const result = await request('bookings/' + segment(route.id) + '/confirm',
          { ...binding, option: 'accept' }, { ...headers, 'X-Approval-Nonce': nonce });
        check(result.work_id === route.id && result.consent_status === 'ACCEPTED', 'INVALID_RESPONSE');
        return fields(result, ['work_id', 'consent_status', 'status']);
      }
      if (route.group === 'traveler') throw { code: 'CAPABILITY_UNAVAILABLE' };
      if (route.group === 'work' && action === 'observe') {
        validate('work', action, body);
        check(text(key) && body.work_id === route.id, 'INVALID_OBSERVATION');
        const receipt = await request('metrics/observe', body, headers);
        check((receipt.tenant_id === undefined || receipt.tenant_id === context.tenant_id) &&
          receipt.work_id === body.work_id && receipt.proposal_id === body.proposal_id &&
          receipt.revision === body.expected_revision && receipt.control === body.control &&
          receipt.sequence === body.sequence + 1 && (body.control !== 'EXTEND' || receipt.end === body.end),
        'INVALID_RESPONSE');
        return fields(receipt, ['work_id', 'proposal_id', 'revision', 'control', 'sequence', 'end', 'replayed']);
      }
      if (['quote', 'voice', 'conversation', 'aftercare'].includes(route.group) &&
          ['inquire', 'book', 'text', 'call', 'end', 'complain', 'refund'].includes(action)) {
        return request('journeys/' + segment(route.id) + '/' + action, body, headers);
      }
      if (route.group === 'onboarding' && action === 'onboard') {
        requireAccess(context, 'MERCHANT_USER', 'workbench:read');
        check(availableView(context, route.group), 'CAPABILITY_UNAVAILABLE');
        validate(route.group, action, body);
        check(text(key) && command.version === String(body.expected_revision) &&
          route.id === undefined && Object.keys(route.query ?? {}).every(k => k === 'channel') &&
          (route.query?.channel ?? 'DIRECT') === body.channel, 'STALE_FORM');
        if (DOCUMENT_ACTIONS.includes(body.action) || TERM_ACTIONS.includes(body.action)) {
          // 文件或限期補充換版、撤權不一定改動導入版次。寫入前再讀一次，直接呼叫 command 也要核對。
          try {
            const current = await readOnboarding(context, body.channel);
            check(isCurrent() && storeChangeAllowed('onboarding', current.data, action, body), 'STALE_FORM');
          } catch (error) {
            // GET 沒有發出變更，不應產生「寫入結果未知」或允許重送。
            throw Object.assign(error, { [DOCUMENT_NOT_SUBMITTED]: true });
          }
        }
        const result = await request('onboarding/commands', body, headers);
        return onboardingReceipt(result, body, context.tenant_id, key);
      }
      if (action === 'propose') {
        validate(route.group, action, body);
        const work = await request('workbench/works', body, headers);
        segment(work.id);
        check(work.tenant_id === context.tenant_id && work.case_id?.tenant_id === context.tenant_id &&
          work.case_id.id === body.case_id && work.work_type === 'SERVICE_REVISION' &&
          work.status === 'WAITING_INPUT' && Date.parse(work.waiting_input?.due_at) === Date.parse(body.due_at), 'INVALID_RESPONSE');
        return work;
      }
      if (action === 'submit') {
        const { decision, nonce } = approval;
        return request('workbench/decisions/' + segment(decision.id) + '/submit', {
          selected_option_id: body.selected_option_id,
          if_match_revision: decision.revision,
          if_match_payload_hash: decision.payload_hash,
        }, { ...headers, 'X-Approval-Nonce': nonce });
      }
      const result = await request('workbench/works/' + segment(route.id) + '/' + action, body, headers);
      if (action === 'stop') check(result.work?.id === route.id && result.work.tenant_id === context.tenant_id &&
        Array.isArray(result.cancelled) && Array.isArray(result.reconcile), 'INVALID_RESPONSE');
      if (action === 'schedule') {
        const state = result.schedule;
        check(result.task_id === body.task_id && Number.isSafeInteger(state?.sequence), 'INVALID_RESPONSE');
        if (body.command === 'REPORT_MANUAL') check(state.control === body.expected_control &&
          state.sequence === body.expected_sequence && state.manual?.version === body.if_match_version &&
          state.manual.state === 'AWAITING_VERIFICATION' && state.manual.report?.ref === body.evidence_ref,
        'INVALID_RESPONSE');
        else check(state.control === body.command && state.sequence > body.expected_sequence, 'INVALID_RESPONSE');
      }
      return result;
    },
  };
}
