export const TRAVELER_MESSAGE_ACTIONS = ['ask', 'correct', 'attach', 'resume'];
export const ATTACHMENT_PURPOSES = ['INQUIRY_ATTACHMENT', 'BOOKING_DOCUMENT', 'COMPLAINT_EVIDENCE'];
export const ATTACHMENT_MEDIA_KINDS = ['IMAGE', 'DOCUMENT', 'AUDIO', 'VIDEO'];
export const travelerMessageAction = action => TRAVELER_MESSAGE_ACTIONS.includes(action);

// UI 編號只作追溯。多個區塊可共用同一個 controller 與返回堆疊。
export const groups = {
  workspace: { verify: 'challenge_id code' }, // UI-01 connect / logout / traveler verify
  onboarding: { onboard: 'action channel' },
  home: { propose: 'case_id due_at merchant_text' },
  conversation: { text: 'message', 'take-over': 'case_id reason', 'return-to-ai': 'case_id', reply: 'message', note: 'message', link: 'identity evidence', unlink: 'reason', transfer: 'recipient' },
  voice: { call: '', 'take-over': 'case_id reason', 'return-to-ai': 'case_id', end: '', interrupt: 'correction', transfer: 'recipient', resume: 'reference', callback: 'contact', verify: 'operation', text: 'message' },
  traveler: { accept: 'quote', 'payment-handoff': '', 'payment-return': '' },
  quote: { book: 'requirements', inquire: 'requirements', consent: 'quote', revise: 'requirements', verify: 'operation' },
  package: { compare: 'item', select: 'item alternative', consent: 'quote', followUp: 'item', verify: 'operation' },
  aftercare: { refund: 'order_id payment_id', change: 'request', cancel: 'reason', complain: 'message', remedy: 'proposal', redeliver: 'delivery', verify: 'operation', close: 'reason' },
  works: {},
  work: { verify: 'operation', report: 'result', input: '', 'request-decision': 'expires_at', stop: 'reason',
    'follow-up': 'operation complaint_id order_id expected_revision expected_due_at unresolved_items waiting_for_customer',
    resolve: 'operation complaint_id order_id expected_revision resolution_reason cleared_items',
    schedule: 'task_id command expected_control expected_sequence',
    observe: 'work_id proposal_id expected_revision sequence control',
    'take-over': 'case_id reason', 'return-to-ai': 'case_id', submit: 'selected_option_id' },
  decisions: {}, // 待商家決定的訂位與退款清單，逐筆開啟 decision。
  decision: { choose: 'option_id', clarify: 'message', alternative: 'message' },
  metrics: { plan: 'option_id option_version objective' },
  connection: { renew: 'account_id operation expected_version', pause: 'account_id operation expected_version' },
  rules: { preview: 'rule expected_version', save: 'rule expected_version', pause: 'rule expected_version',
    resume: 'rule expected_version', withdraw: 'rule expected_version' },
  settings: { permissions: 'member change expected_version', recover: 'expected_version', notifications: 'change expected_version',
    export: 'range purpose expected_version' },
  support: { inspect: 'approval_id', reconcile: 'task_id expected_revision', resend: 'task_id expected_revision' },
  search: {}, // UI-23
  notifications: { 'mark-read': 'notification_id if_match_version', snooze: 'notification_id if_match_version' },
  link: {},
  travelerWork: {
    human: 'expected_epoch',
    ask: 'message',
    correct: 'correction',
    attach: 'attachment_id purpose note',
    resume: 'reference message',
    reopen: 'operation complaint_id expected_revision expected_due_at reason evidence unresolved_items',
  },
  partner: {},
  // FV1-INTERACTION-TIMELINE：工作台 Thread 時間線，接 /v1/threads/{id}/{action}，待設計正式視覺稿。
  thread: { claim: 'expected_epoch', release: 'expected_epoch', reply: 'expected_epoch causation_id text', transfer: 'session_id' },
  // 唯讀：/v1/threads/{id}/{audio,citations,receipts}，分層錄音存取、引用與送達收據，無獨立寫入動作。
  threadAudio: {}, threadCitations: {}, threadReceipts: {},
};

export const text = v => typeof v === 'string' && v.trim().length > 0;
export const object = v => v !== null && typeof v === 'object' && !Array.isArray(v);
export const fields = (value, keys) => Object.fromEntries(keys.filter(k => Object.hasOwn(value, k)).map(k => [k, value[k]]));
export const supportSession = context => context?.subject_kind === 'SUPPORT' && text(context.actor_id) &&
  Array.isArray(context.capabilities) && context.capabilities.length === 1 && context.capabilities[0] === 'support.inspect';
export function check(ok, code = 'INVALID_REQUEST') {
  if (!ok) throw Object.assign(new Error(code), { code });
}
const within = (v, min, max) => Number.isSafeInteger(v) && v >= min && v <= max;
const bounded = (s, min, max) => text(s) && !s.includes('\0') && within([...s].length, min, max);

export const identifier = value => text(value) && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value);
export const instant = value => text(value) && /T.*(Z|[+-]\d\d:\d\d)$/.test(value) && Number.isFinite(Date.parse(value));
export const reportReference = ref => text(ref) && !ref.includes('://') &&
  /^[\p{L}\p{N}_][\p{L}\p{N}_.:/-]{0,127}$/u.test(ref);

const fresh = value => instant(value) && Date.parse(value) > Date.now();
const available = line => fresh(line?.expires_at) && (!line.hold_until || fresh(line.hold_until)) &&
  ['price', 'inventory'].every(name => {
    const source = line.sources?.[name];
    return instant(source?.observed_at) && Date.parse(source.observed_at) <= Date.now() && fresh(source.expires_at);
  });

export function currentQuote(booking) {
  const q = booking?.quote;
  return booking?.consent_status === 'PENDING' && fresh(booking.expires_at) &&
    (q?.kind === 'agency' ? fresh(q.expires_at) && Object.values(q.lines).every(available) : available(q));
}

export function canReopen(complaint, body) {
  return complaint?.available_actions?.includes('reopen') && ['RESOLVED', 'CLOSED'].includes(complaint.status) &&
    Date.parse(complaint.reopen_due_at) > Date.now() && (!body || (body.complaint_id === complaint.id &&
      body.expected_revision === complaint.revision && body.expected_due_at === complaint.reopen_due_at));
}

export const complaintAction = action => ['follow-up', 'resolve'].includes(action);

export function canHandleComplaint(data, action, body) {
  const c = data?.complaints?.[0];
  return Boolean(complaintAction(action) && c?.available_actions?.includes(action) &&
    c.id === body.complaint_id && c.order_id === body.order_id && c.revision === body.expected_revision &&
    (action === 'follow-up' ? c.follow_up_due_at === body.expected_due_at && Date.parse(c.follow_up_due_at) > Date.now() :
      !c.pending_remedies && JSON.stringify(c.unresolved_items ?? []) === JSON.stringify(body.cleared_items)));
}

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

export function canExportSource(row) {
  return row.can_export === true && Date.parse(row.retain_until) > Date.now() &&
    (row.allowed_until === null || Date.parse(row.allowed_until) > Date.now());
}

export const activeMember = row => row.active && (row.expires_at === null || fresh(row.expires_at));

// 商家覆核的原始條件不得混入異店資料或憑證，也不能只省略該欄位後沿用原批准。
export function reviewable(value, tenant) {
  if (Array.isArray(value)) return value.every(item => reviewable(item, tenant));
  if (!object(value)) return true;
  return Object.entries(value).every(([key, item]) => (key !== 'tenant_id' || item === tenant) &&
    !/(?:^|_)(?:secret|token|nonce|password|credentials?|api_key)(?:_|$)/i.test(key) && reviewable(item, tenant));
}

export const DOCUMENT_CHANNELS = ['LINE', 'WEB', 'EMAIL', 'VOICE'];
export const SOURCE_CHANGES = ['RECONCILE_SOURCE', 'WITHDRAW_SOURCE', 'REFRESH_QUESTIONS'];
export const DOCUMENT_ACTIONS = ['RECONCILE_SOURCE', 'WITHDRAW_SOURCE', 'REPLAY_SOURCE', 'REFRESH_QUESTIONS'];
export const TERM_ACTIONS = ['PREVIEW_TERM', 'SAVE_TERM', 'WITHDRAW_TERM', 'CHECK_TERM'];
// 只有本機送出前檢查能設定這個記號。伺服器錯誤的 JSON 欄位不能排除寫入結果未知。
export const DOCUMENT_NOT_SUBMITTED = Symbol('documentNotSubmitted');
export const documentTarget = row => identifier(row?.source_id) && Number.isSafeInteger(row.revision) && row.revision > 0;
export const sameDocument = (row, target) => row.source_id === target?.source_id && row.revision === target.revision;

export const ONBOARDING_ACTIONS = [
  'START', 'ADVANCE', 'SOURCE', 'UNDERSTAND', 'SELECT', 'CONFIRM', 'REHEARSE',
  'POLICY', 'WITHDRAW', 'ENABLE', 'PAUSE', 'CONFIRM_VERTICAL', 'SYNC_VERTICAL',
  ...DOCUMENT_ACTIONS, ...TERM_ACTIONS,
];

export const ONBOARDING_NON_TEXT_FIELDS = new Set([
  'seller', 'fulfiller', 'collector', 'issuer', 'notifier',
  'breakfast', 'transfer', 'meeting', 'description',
  'faq', 'collection', 'fulfillment', 'notification',
  'booking', 'payment', 'refund', 'quote', 'room_availability',
  'issuance', 'redemption', 'dispatch', 'supplier_confirmation',
  'price', 'availability', 'inventory', 'order_status', 'table_availability',
]);

export const storeChange = (group, action) => ['settings', 'connection', 'rules', 'metrics'].includes(group) ||
  (group === 'support' && action !== 'inspect');

export function storeChangeAllowed(group, data, action, body) {
  if (group === 'onboarding') {
    if (!(action === 'onboard' && Number.isSafeInteger(data?.revision) &&
        data.revision === body.expected_revision &&
        (data.channel === undefined || data.channel === body.channel))) return false;
    if (DOCUMENT_ACTIONS.includes(body.action)) {
      return data.managedDocuments !== false && Array.isArray(data.documents) &&
        data.documents.some(row => sameDocument(row, body.args) &&
          row.version === body.args.expected_version &&
          (row.actions.includes(body.action) ||
            (body.action === 'REPLAY_SOURCE' && data.can_change === true &&
              Array.isArray(data.services) && data.services.includes(row.vertical)) ||
            (body.action === 'REFRESH_QUESTIONS' && data.can_change === true &&
              Array.isArray(data.services) && data.services.includes(row.vertical) &&
              (Boolean(row.revoked_at) || ['INDEXED', 'WITHDRAW_PENDING', 'DELETED'].includes(row.index_state)))));
    }
    if (TERM_ACTIONS.includes(body.action)) {
      const required = body.action === 'SAVE_TERM' ? 'PREVIEW_TERM' : body.action;
      return Boolean(data.supplements?.some(row =>
        row.term === body.args.term && row.version === body.args.expected_version &&
        row.actions.includes(required)));
    }
    return true;
  }
  if (group === 'support') return body.task_id === data.task_id && body.expected_revision === data.revision &&
    data.available_actions?.includes(action);
  if (group === 'metrics') return action === 'plan' && data.can_plan && data.options.some(row =>
    row.option_id === body.option_id && row.option_version === body.option_version && Date.parse(row.expires_at) > Date.now());
  if (group === 'rules') {
    const row = data.rules.find(r => r.rule === body.rule && r.version === body.expected_version);
    if (!row || !fresh(row.effective_expires_at ?? row.conditions.expires_at) ||
      (row.scheduled_revocation_at && !fresh(row.scheduled_revocation_at))) return false;
    if (action === 'save') return data.preview === body.rule && row.status === 'PENDING';
    return !data.preview && row.actions.includes(action);
  }
  if (group === 'settings') {
    if (action === 'notifications') return data.notification_preferences.some(row =>
      row.version === body.expected_version && row.change === body.change && Date.parse(row.expires_at) > Date.now());
    if (action === 'export') return data.sources.some(row => canExportSource(row) && row.source_id === body.range &&
      row.purpose === body.purpose && row.version === body.expected_version);
    if (body.expected_version !== data.version) return false;
    if (action === 'recover') return data.can_recover;
    return action === 'permissions' && data.members.some(row =>
      row.member === body.member && activeMember(row) && row.changes.includes(body.change));
  }
  return group === 'connection' && data.accounts.some(account =>
    account.account_id === body.account_id && account.version === body.expected_version &&
    account.operations.some(op => op.operation === body.operation && op.actions.includes(action)));
}

export function validate(group, action, body) {
  check(Object.hasOwn(groups, group) && Object.hasOwn(groups[group], action) && object(body));
  if (group === 'support' && action === 'inspect') {
    check(Object.keys(body).length === 1 && identifier(body.approval_id), 'INVALID_SUPPORT_APPROVAL');
  }
  if (group === 'metrics') check(bounded(body.objective, 1, 500), 'INVALID_OBJECTIVE');
  if (group === 'settings' && action === 'notifications') {
    check(['GRANTED', 'WITHDRAWN'].includes(body.change) && /^[0-9a-f]{64}$/.test(body.expected_version), 'INVALID_NOTIFICATION');
  }
  if (group === 'settings' && action === 'permissions') {
    check(['MANAGER', 'OPERATOR', 'VIEWER', 'REVOKE'].includes(body.change), 'INVALID_MEMBER');
  }
  if (group === 'connection') check(body.operation === 'publication.update', 'INVALID_OPERATION');
  if (storeChange(group, action)) {
    check(Object.keys(body).length === groups[group][action].split(' ').length, 'INVALID_STORE_CHANGE');
  }
  if (group === 'traveler' && ['payment-handoff', 'payment-return'].includes(action)) {
    check(!Object.keys(body).length, 'INVALID_PAYMENT_REQUEST');
  }
  if (group === 'traveler' && action === 'accept') check(Object.keys(body).length === 1, 'INVALID_CONSENT');
  if (group === 'travelerWork' || complaintAction(action) || (group === 'workspace' && action === 'verify')) {
    check(Object.keys(body).length === groups[group][action].split(' ').length);
  }
  if (group === 'workspace' && action === 'verify') {
    check(identifier(body.challenge_id) && bounded(body.code, 1, 128), 'INVALID_VERIFY');
  }
  if (group === 'travelerWork' && action === 'ask') {
    check(bounded(body.message, 1, 4000), 'message');
  }
  if (group === 'travelerWork' && action === 'correct') {
    check(bounded(body.correction, 1, 4000), 'correction');
  }
  if (group === 'travelerWork' && action === 'attach') {
    check(identifier(body.attachment_id), 'attachment_id');
    check(ATTACHMENT_PURPOSES.includes(body.purpose), 'purpose');
    check(bounded(body.note, 1, 1000), 'note');
  }
  if (group === 'travelerWork' && action === 'resume') {
    check(bounded(body.reference, 1, 200) && bounded(body.message, 1, 4000), 'resume');
  }
  if (complaintAction(action)) {
    check(identifier(body.order_id) && identifier(body.complaint_id));
    if (action === 'resolve') check(body.operation === 'RESOLVE' && bounded(body.resolution_reason, 1, 4000));
    else check(body.operation === 'FOLLOW_UP' && instant(body.expected_due_at) && Date.parse(body.expected_due_at) > Date.now());
  }
  if (action === 'reopen') {
    check(body.operation === 'REOPEN' && identifier(body.complaint_id) && instant(body.expected_due_at) &&
      Date.parse(body.expected_due_at) > Date.now() && bounded(body.reason, 1, 4000) && bounded(body.evidence, 1, 4000));
  }
  if (group === 'notifications') check(Object.keys(body).length === 2 && identifier(body.notification_id) &&
    /^[a-f0-9]{64}$/.test(body.if_match_version), 'INVALID_REQUEST');
  for (const field of groups[group][action].split(' ').filter(Boolean)) {
    if (field === 'sequence') {
      check(within(body.sequence, 0, Number.MAX_SAFE_INTEGER - 1), field);
      continue;
    }
    if (field === 'waiting_for_customer') {
      check(typeof body[field] === 'boolean');
      continue;
    }
    if (field === 'unresolved_items' || field === 'cleared_items') {
      const items = body[field];
      check(Array.isArray(items) && (field === 'cleared_items' || items.length) && items.every(item => bounded(item, 1, 4000)) &&
        new Set(items.map(s => s.trim())).size === items.length);
      continue;
    }
    if (field === 'expected_epoch' || field === 'expected_sequence' || field === 'expected_revision') {
      check(Number.isSafeInteger(body[field]) && body[field] >= 1, field);
      continue;
    }
    check(text(body[field]), field);
    if (['expires_at', 'due_at', 'until'].includes(field)) {
      check(instant(body[field]), field);
    }
  }
  if (action === 'observe') {
    check(identifier(body.work_id) && identifier(body.proposal_id) &&
      ((body.control === 'EXTEND' && Object.keys(body).length === 6 && text(body.end)) ||
       (body.control === 'STOP' && Object.keys(body).length === 5)), 'INVALID_OBSERVATION');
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
    check(Object.keys(body).every(k => ['action', 'channel', 'expected_revision', 'args'].includes(k)), 'INVALID_REQUEST');
    check(body.channel !== '*', 'channel');
    check(ONBOARDING_ACTIONS.includes(body.action), 'action');
    if (DOCUMENT_ACTIONS.includes(body.action)) {
      const withdraw = body.action === 'WITHDRAW_SOURCE';
      check(body.expected_revision > 0 && DOCUMENT_CHANNELS.includes(body.channel) &&
        documentTarget(body.args) &&
        text(body.args.expected_version) &&
        Object.keys(body.args).length === (withdraw ? 4 : 3) &&
        (!withdraw || bounded(body.args.reason, 1, 500)), 'INVALID_REQUEST');
    }
    if (TERM_ACTIONS.includes(body.action)) {
      const { term, expected_version, at, reason, value, valid_from, valid_to, review_ref } = body.args ?? {};
      const size = Object.keys(body.args ?? {}).length;
      check(body.expected_revision > 0 && identifier(term) && text(expected_version), 'INVALID_TERM');
      if (body.action === 'CHECK_TERM') check(size === 3 && instant(at), 'INVALID_TERM');
      else if (body.action === 'WITHDRAW_TERM') check(size === 3 && bounded(reason, 1, 500), 'INVALID_TERM');
      else check(bounded(value, 1, 500) && instant(valid_from) && instant(valid_to) &&
        Date.parse(valid_from) < Date.parse(valid_to) &&
        (body.action === 'PREVIEW_TERM' ? size === 5 : size === 6 && text(review_ref)), 'INVALID_TERM');
    }
    if (body.action === 'CONFIRM') {
      check(text(body.args?.field) && !ONBOARDING_NON_TEXT_FIELDS.has(body.args.field), 'INVALID_REQUEST');
    }
  }
}
