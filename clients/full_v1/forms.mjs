// UI 編號只作追溯。多個區塊可共用同一個 controller 與返回堆疊。
export const groups = {
  workspace: {}, // UI-01 connect / logout
  onboarding: { onboard: 'action channel', importSource: 'source', retry: 'source' },
  home: { propose: 'case_id due_at merchant_text' },
  conversation: { text: 'message', 'take-over': 'case_id reason', 'return-to-ai': 'case_id', reply: 'message', note: 'message', link: 'identity evidence', unlink: 'reason', transfer: 'recipient' },
  voice: { call: '', 'take-over': 'case_id reason', 'return-to-ai': 'case_id', end: '', interrupt: 'correction', transfer: 'recipient', resume: 'reference', callback: 'contact', verify: 'operation', text: 'message' },
  traveler: { ask: 'message', correct: 'message', attach: 'reference purpose', accept: 'quote', human: '', resume: 'reference' },
  quote: { book: 'requirements', inquire: 'requirements', consent: 'quote', revise: 'requirements', verify: 'operation' },
  package: { compare: 'item', select: 'item alternative', consent: 'quote', followUp: 'item', verify: 'operation' },
  aftercare: { refund: 'order_id payment_id', change: 'request', cancel: 'reason', complain: 'message', remedy: 'proposal', redeliver: 'delivery', verify: 'operation', close: 'reason' },
  works: {},
  work: { verify: 'operation', report: 'result', input: '', 'request-decision': 'expires_at', stop: 'reason',
    schedule: 'task_id command expected_control expected_sequence',
    'take-over': 'case_id reason', 'return-to-ai': 'case_id', submit: 'selected_option_id' },
  decisions: {}, // 待商家決定的訂位與退款清單，逐筆開啟 decision。
  decision: { choose: 'option_id', clarify: 'message', alternative: 'message' },
  metrics: { explain: 'metric', improve: 'metric goal' },
  plan: { compare: 'option', adjust: 'goal', delegate: 'option', defer: 'reason', explain: 'question' },
  outcomes: { recalculate: 'period', followUp: 'goal' },
  knowledge: { correct: 'value applies_to', supplement: 'message', withdraw: 'reason' },
  source: { reread: '', withdraw: 'reason', replace: 'reference' },
  relationships: { compare: 'item', report: 'reason', correct: 'item evidence' },
  connection: { connect: 'channel', renew: 'channel', inspect: 'operation', pause: 'operation', reconcile: 'operation' },
  rules: { preview: 'rule', save: 'rule', pause: 'rule', withdraw: 'rule' },
  settings: { permissions: 'member change', export: 'purpose range', correct: 'request', erase: 'reason', notify: 'preference', dispute: 'charge reason' },
  support: { verify: 'operation', resume: 'step', redeliver: 'delivery', open: 'purpose expires_at' },
  search: {}, // UI-23
  notifications: { 'mark-read': 'notification_id if_match_version', snooze: 'notification_id if_match_version' },
  link: {}, travelerWork: {}, partner: {},
  // FV1-INTERACTION-TIMELINE：工作台 Thread 時間線，接 /v1/threads/{id}/{action}，待設計正式視覺稿。
  thread: { claim: 'expected_epoch', release: 'expected_epoch', reply: 'expected_epoch causation_id text', transfer: 'session_id' },
  // 唯讀：/v1/threads/{id}/{audio,citations,receipts}，分層錄音存取、引用與送達收據，無獨立寫入動作。
  threadAudio: {}, threadCitations: {}, threadReceipts: {},
};

export const text = v => typeof v === 'string' && v.trim().length > 0;
export const object = v => v !== null && typeof v === 'object' && !Array.isArray(v);
export function check(ok, code = 'INVALID_REQUEST') {
  if (!ok) throw Object.assign(new Error(code), { code });
}
const within = (v, min, max) => Number.isSafeInteger(v) && v >= min && v <= max;
const bounded = (s, min, max) => text(s) && within([...s].length, min, max);

export const identifier = value => text(value) && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value);
export const instant = value => text(value) && /T.*(Z|[+-]\d\d:\d\d)$/.test(value) && Number.isFinite(Date.parse(value));
export const reportReference = ref => text(ref) && !ref.includes('://') &&
  /^[\p{L}\p{N}_][\p{L}\p{N}_.:/-]{0,127}$/u.test(ref);

// 只從同一工作、同一分項目前可做的異動中選擇。沒有正式排程的發布工作仍可唯讀查看。
export function scheduleCommands(task) {
  const s = task?.schedule;
  if (!text(task?.task_id) || !['publication.read', 'publication.update'].includes(task.operation) ||
      !['ACTIVE', 'PAUSED'].includes(s?.control) || !within(s.sequence, 1, Number.MAX_SAFE_INTEGER) ||
      !text(s.schedule_state) || !Number.isFinite(Date.parse(s.due_at)) || typeof s.reconcile !== 'boolean' ||
      !Array.isArray(s.available_actions) || (s.task_id !== undefined && s.task_id !== task.task_id)) return [];
  const candidates = [s.control === 'ACTIVE' ? 'PAUSED' : 'ACTIVE', 'STOPPED'];
  if (task.operation === 'publication.update' && ['NEW', 'READY'].includes(task.status) &&
      s.control === 'ACTIVE' && s.schedule_state === 'SCHEDULED' && !s.reconcile &&
      s.manual?.state === 'MANUAL_REQUIRED' && text(s.manual.source) && Date.parse(s.manual.expires_at) > Date.now()) {
    candidates.push('REPORT_MANUAL');
  }
  return candidates.filter(command => s.available_actions.includes(command));
}

export function canMarkNotification(data, action, body) {
  const row = data?.items?.find(n => n.notification_id === body.notification_id);
  return row?.attention?.version === body.if_match_version && row?.attention?.available_actions.includes(action) &&
    (action !== 'snooze' || Date.parse(row.due_at) > Date.now());
}

export function validate(group, action, body) {
  check(Object.hasOwn(groups, group) && Object.hasOwn(groups[group], action) && object(body));
  if (group === 'notifications') check(Object.keys(body).length === 2 && identifier(body.notification_id) &&
    /^[a-f0-9]{64}$/.test(body.if_match_version), 'INVALID_REQUEST');
  for (const field of groups[group][action].split(' ').filter(Boolean)) {
    if (field === 'expected_epoch' || field === 'expected_sequence') {
      check(Number.isSafeInteger(body[field]) && body[field] >= 1, field);
      continue;
    }
    check(text(body[field]), field);
    if (['expires_at', 'due_at', 'until'].includes(field)) {
      check(instant(body[field]), field);
    }
  }
  if (action === 'schedule') {
    if (body.command === 'REPORT_MANUAL') check(Object.keys(body).length === 6 &&
      reportReference(body.evidence_ref) && text(body.if_match_version) &&
      /^[a-f0-9]{64}$/.test(body.if_match_version), 'INVALID_REPORT');
    else check(Object.keys(body).length === 4, 'schedule');
  }
  if (action === 'stop') check(Object.keys(body).length === 1, 'reason');
  if (action === 'propose') {
    const f = body.fields;
    check(object(f) && f.content === body.merchant_text && bounded(f.content, 10, 4000), 'content');
    for (const key of ['name', 'available_times', 'onsite_note']) check(bounded(f[key], 1, 200), key);
    check(within(f.duration_minutes, 15, 300), 'duration_minutes');
    check(within(f.capacity, 1, 8), 'capacity');
    check(Array.isArray(f.channels) && f.channels.length && new Set(f.channels).size === f.channels.length &&
      f.channels.every(c => ['WEB', 'PARTNER'].includes(c)), 'channels');
    const p = f.price;
    check(object(p) && text(p.amount_minor_units) && /^[1-9]\d*$/.test(p.amount_minor_units) &&
      text(p.currency) && /^[A-Z]{3}$/.test(p.currency) && bounded(p.currency_scale_ref, 1, 100), 'price');
    check(Object.keys(body).length === 4 && Object.keys(f).length === 8 && Object.keys(p).length === 3, 'fields');
  }
  if (action === 'input') {
    for (const field of ['asset_waived', 'rights_confirmed']) {
      if (field in body) check(typeof body[field] === 'boolean', field);
    }
    check(body.asset_waived ? !('asset_ref' in body) :
      'asset_ref' in body ? text(body.asset_ref) : body.rights_confirmed === true, 'asset_ref');
  }
  if (action === 'return-to-ai') check(object(body.ai_proposal), 'ai_proposal');
  if (action === 'onboard') {
    check(within(body.expected_revision, 0, Number.MAX_SAFE_INTEGER) && object(body.args ?? {}), 'expected_revision');
    check('START ADVANCE SOURCE UNDERSTAND SELECT CONFIRM REHEARSE POLICY WITHDRAW ENABLE PAUSE'.split(' ').includes(body.action), 'action');
  }
}
