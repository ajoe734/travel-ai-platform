// 原工作台的導入內容。畫面依目前據點、渠道和版本組裝命令，資料與批准仍由服務端核對。
import {
  DOCUMENT_ACTIONS, DOCUMENT_CHANNELS, ONBOARDING_NON_TEXT_FIELDS, SOURCE_CHANGES, TERM_ACTIONS,
  check, documentTarget, identifier, instant, object, reviewable, sameDocument, text,
} from './forms.mjs';

const CHANNEL = { DIRECT: '直營', LINE: 'LINE', WEB: '網站', EMAIL: '電子郵件', VOICE: '語音', OTA: '訂房平台' };
const STEP = { SCOPE: '工作範圍', SOURCES: '來源', DIFFERENCES: '理解差異', POLICY: '授權', REHEARSAL: '演練' };
const SERVICE = { lodging: '住宿', agency: '旅行社', transport: '交通', experience: '活動體驗', ticket: '票券' };
const WORK = { faq: '一般詢問', policy: '服務規範', booking: '訂位', payment: '付款', refund: '退款',
  notification: '通知', data_use: '資料用途', escalation: '轉人工', quiet_hours: '靜默時段' };
const BUILTIN_WORK = {
  lodging: ['room_availability', 'check_in', 'housekeeping', 'ota_sync', 'transfer'],
  agency: ['quote', 'collection', 'fulfillment', 'supplier_confirmation', 'deadline', 'partial_confirmation'],
  transport: ['dispatch', 'pickup', 'flight_change', 'supplier_confirmation'],
  experience: ['session', 'meeting', 'equipment', 'minimum_group', 'reschedule', 'weather'],
  ticket: ['issuance', 'redemption', 'collection', 'cancellation', 'resend', 'validity'],
};
const MODEL = { ROOM_NIGHT: '房晚', MULTI_ROOM_NIGHT: '多房晚', TIMESLOT: '活動場次', TIMESLOT_SHARED: '共用場次',
  DEPARTURE_SEAT_OR_VEHICLE: '班次座位或車輛', TICKET_RESERVATION: '票券預留', SUPPLIER_CONFIRMATION: '供應商確認' };
const ROLE = { seller: '銷售', fulfiller: '履約', collector: '收款', issuer: '出票', notifier: '通知' };
const SUBJECT = { ...ROLE, breakfast: '早餐', transfer: '接駁', meeting: '集合', description: '服務說明' };
const FIELD = {
  ...WORK, ...SUBJECT,
  analytics: '營運分析', channel: '文字渠道', phone: '電話語音',
  room_availability: '可售房晚', check_in: '入住', housekeeping: '房務', ota_sync: '訂房平台同步',
  quote: '報價', collection: '收款', fulfillment: '履約', supplier_confirmation: '供應商確認',
  deadline: '截止期限', partial_confirmation: '部分確認',
  dispatch: '派車調度', pickup: '接送地點', flight_change: '航班異動',
  session: '場次', equipment: '裝備', minimum_group: '成團人數', reschedule: '改期', weather: '天候規則',
  issuance: '出票', redemption: '核銷', cancellation: '取消規則', resend: '補發憑證', validity: '有效期限',
  certification: '證照', instructor: '教練', allergens: '過敏原', private_room: '包廂規則',
  deposit: '押金', safety_briefing: '安全須知', table_availability: '桌位', business_hours: '營業時間',
};
const READ = { READ: '已讀取', READING: '讀取中', READ_FAILED: '讀取失敗', PARTIAL: '部分已讀取',
  MISSING_AUTHORIZATION: '缺少授權' };
const OPERATION = { READY: '演練就緒', BLOCKED: '尚有缺項', ACTIVE_SIMULATION: '模擬已啟用', PAUSED: '暫停演練' };
const NEXT = {
  CONNECT: '連接負責系統', SELECT_SOURCE: '指定負責系統', AUTHORIZE: '請主管檢查授權',
  VERIFY_ACCOUNT: '核對帳號', VERIFY_STORE: '核對據點', VERIFY: '查核連線',
  MAP_CAPACITY_MODEL: '確認容量模型', RESOLVE_VERTICAL_CONFLICTS: '核對業態衝突',
  CONFIRM_VERTICAL_CONFIG: '確認業態設定', BIND_VERTICAL_SERVICE: '指定來源適用業態',
  CONFIRM_VERTICAL: '確認業態', SYNC_VERTICAL: '同步業態版本',
  SELECT_PROVIDER: '選用供應商配接器', INJECT_OFFICIAL_ADAPTER: '注入正式供應商配接器',
  USE_DESIGNATED_SOURCE: '改查指定系統', MAP_OPERATION_CONTRACT: '補齊正式操作契約',
  SET_POLICY: '設定演練政策期限', ENABLE: '可啟用演練', RESUME: '可恢復演練', PAUSE: '可暫停演練',
};
const valueOf = (labels, key) => Object.hasOwn(labels, key) ? labels[key] : key;
const rows = source => Object.entries(source ?? {});
const distinct = list => Array.isArray(list) && list.every(text) && new Set(list).size === list.length;
const period = row => instant(row.valid_from) && instant(row.valid_to) && Date.parse(row.valid_from) < Date.parse(row.valid_to);
const samePeriod = (a, b) => Date.parse(a.valid_from) === Date.parse(b.valid_from) &&
  Date.parse(a.valid_to) === Date.parse(b.valid_to);
const hasExcerpt = c => ['WEB', 'TABLE', 'DOCUMENT', 'MERCHANT', 'SYSTEM'].includes(c.kind) &&
  text(c.excerpt) && instant(c.observed_at) && period(c);
const evidence = answer => ['CONFIRMED', 'MISSING', 'CLARIFY'].includes(answer?.state) &&
  Array.isArray(answer.citations) && (answer.state === 'MISSING') === (answer.citations.length === 0) &&
  (answer.state === 'CONFIRMED' ? text(answer.value) && answer.citations.every(c => c.value === answer.value) :
    answer.value === null && (answer.state === 'MISSING' || new Set(answer.citations.map(c => c.value)).size > 1)) &&
  answer.citations.every(c => identifier(c.source_id) && Number.isSafeInteger(c.revision) && c.revision > 0 &&
    hasExcerpt(c) && text(c.value) && c.excerpt.includes(c.value));
const validImpact = list => Array.isArray(list) && list.every(row => text(row.work_id) &&
  ['REASSESS', 'RECONCILE'].includes(row.next_action));
const USE = { AVAILABLE: '現行可讀', SUPERSEDED: '已有新版', UNCONFIRMED: '待確認', NOT_YET_OBSERVED: '尚未生效',
  EXPIRED: '已過期', NO_CONSENT: '用途未獲同意', WITHDRAWN: '已撤回' };
const BANK_VIEW = { CURRENT: '目前版本', REFRESH_REQUIRED: '待更新', NOT_GENERATED: '尚未產生',
  UNRESOLVED_VERTICAL: '多種業態尚未確認對應，暫停使用', VERTICAL_CONFLICT: '同範圍來源業態衝突，請先核對歸屬' };
const VERTICAL_WORK_SERVICES = {};
for (const [svc, keys] of rows(BUILTIN_WORK)) {
  for (const key of keys) (VERTICAL_WORK_SERVICES[key] ??= []).push(svc);
}

// resume 的 sources[].version 是顯示文字。只有 _answers 即時查回的 Citation 才帶有整數 revision。
// 同一來源的引用互相矛盾時，不挑其中一版。撤回後引用會消失，只能查核原先綁定的事件。
function documentTargets(data, withdrawals) {
  const citations = new Map();
  const sources = new Map(data.sources.map(row => [row.ref, row]));
  for (const answer of data.answers) {
    for (const row of answer.sources) {
      const previous = citations.get(row.ref);
      const registered = sources.get(row.ref);
      const target = { source_id: row.ref, revision: row.version };
      const eligible = documentTarget(target) && row.kind === 'DOCUMENT' && answer.state !== 'MISSING' &&
        [answer.channel, row.channel, row.applies_to].every(c => c === undefined || c === data.channel) &&
        (!registered || (registered.state === 'READ' && Date.parse(registered.observed_at) === Date.parse(row.observed_at))) &&
        (previous === undefined || (previous && sameDocument(previous, target)));
      citations.set(row.ref, eligible ? target : null);
    }
  }
  for (const target of withdrawals) {
    const current = citations.get(target.source_id);
    if (current === undefined || (current && sameDocument(current, target))) {
      citations.set(target.source_id, { ...target, replayOnly: true });
    }
  }
  return [...citations.values()].filter(Boolean);
}

export function onboardingView(context, data, channel, writable, withdrawals = []) {
  const { revision, scope } = data;
  const empty = data.state === 'EMPTY';
  check(Number.isSafeInteger(revision) && revision >= 0 && (revision === 0) === empty &&
    (empty ? data.milestone === 'SCOPE' : Object.hasOwn(STEP, data.milestone)) &&
    (data.channel === undefined || data.channel === channel) &&
    reviewable(data, context.tenant_id), 'INVALID_RESPONSE');
  if (!empty) {
    check(scope?.tenant_id === context.tenant_id && scope.merchant_id === context.tenant_id && data.channel === channel &&
      distinct(data.services) && distinct(data.work) && Array.isArray(data.answers) && Array.isArray(data.sources) &&
      Array.isArray(data.questions_to_ask) && object(data.operations) && object(data.verticals), 'INVALID_SCOPE');
    for (const [name, v] of rows(data.verticals)) {
      check(v.name === name && data.services.includes(name) && v.owner_scope?.merchant_id === context.tenant_id &&
        v.owner_scope.tenant_id === context.tenant_id && text(v.version) && ['DRAFT', 'CONFIRMED'].includes(v.status) &&
        Array.isArray(v.conflicts) && Array.isArray(v.basis), 'INVALID_VERTICAL');
    }
    for (const row of data.answers) {
      check(text(row.service) && Object.hasOwn(SUBJECT, row.predicate) && Array.isArray(row.sources) &&
        ['CONFIRMED', 'MISSING', 'CLARIFY'].includes(row.state) &&
        (row.state !== 'CONFIRMED' || (text(row.value) && row.sources.length > 0)) &&
        row.sources.every(s => text(s.ref) && s.purpose === 'guest_terms' && instant(s.observed_at) &&
          Number.isSafeInteger(s.version) && s.version > 0), 'INVALID_ANSWER');
    }
    for (const [key, row] of rows(data.operations)) {
      check(row.operation === key && row.mode === 'SIMULATION' && row.scope?.tenant_id === context.tenant_id &&
        row.scope.store_id === context.tenant_id && Array.isArray(row.gaps), 'INVALID_OPERATION');
    }
    for (const list of [data.sources, data.source_candidates ?? []]) {
      check(distinct(list.map(s => s.ref)) && list.every(s => text(s.version) && instant(s.observed_at) &&
        Object.hasOwn(READ, s.state) && distinct(s.fields) && distinct(s.operations)), 'INVALID_SOURCE');
    }
    const docs = data.documents ?? [];
    check(distinct(docs.map(d => d.version)), 'INVALID_SOURCE');
    for (const d of docs) {
      check(identifier(d.source_id) && Number.isSafeInteger(d.revision) && d.revision > 0 && text(d.service_id) &&
        text(d.language) && text(d.use) && text(d.purpose) && text(d.source_revision) && instant(d.observed_at) &&
        (!d.valid_until || instant(d.valid_until)) && validImpact(d.affected) && distinct(d.actions) &&
        d.actions.every(a => SOURCE_CHANGES.includes(a)) &&
        (d.actions.length === 0 || (data.can_change === true && data.services.includes(d.vertical))) &&
        (!d.revoked_at || instant(d.revoked_at)) &&
        ((!d.revoked_at && !['WITHDRAW_PENDING', 'DELETED'].includes(d.index_state)) ||
          d.actions.every(a => a === 'REFRESH_QUESTIONS')), 'INVALID_SOURCE');
    }
    check((data.question_banks ?? []).every(bank => text(bank.service_id) && text(bank.language) &&
      Object.hasOwn(BANK_VIEW, bank.status)), 'INVALID_QUESTION_BANK');
    const supplements = data.supplements ?? [];
    check(distinct(supplements.map(row => row.term)) &&
      distinct(supplements.map(row => JSON.stringify([row.service, row.predicate]))), 'INVALID_TERM');
    for (const row of supplements) {
      const m = row.memory;
      check(identifier(row.term) && text(row.version) && Number.isSafeInteger(row.revision) && row.revision >= 0 &&
        text(row.service) && row.service !== '*' && Object.hasOwn(SUBJECT, row.predicate) && evidence(row.current) &&
        instant(row.allowed_until) && instant(row.retain_until) && Date.parse(row.allowed_until) <= Date.parse(row.retain_until) &&
        ['BUSINESS', 'LEGAL'].includes(row.retention_basis) && validImpact(row.affected) && Array.isArray(row.history) &&
        row.history.every(v => Number.isSafeInteger(v.revision) && instant(v.observed_at) && Object.hasOwn(USE, v.state)) &&
        (row.revision === 0 ? !m && !row.history.length :
          row.history[0]?.revision === row.revision && row.history[0].state === m?.state && typeof m.indexed === 'boolean') &&
        (!m?.value || (m.state === 'AVAILABLE' && m.service === row.service && m.predicate === row.predicate &&
          m.channel === channel && period(m))) && distinct(row.actions) && row.actions.every(action =>
          !m?.indexed && ['PREVIEW_TERM', 'CHECK_TERM', 'WITHDRAW_TERM'].includes(action) &&
          (action !== 'PREVIEW_TERM' || (row.current.citations.length && row.current.citations.every(c => c.kind !== 'SYSTEM'))) &&
          (action !== 'WITHDRAW_TERM' || (m?.state === 'AVAILABLE' && text(m.value)))), 'INVALID_TERM');
    }
  }
  const managed = !context.capabilities.includes('journeys:offline');
  const targets = !empty && managed && DOCUMENT_CHANNELS.includes(channel)
    ? documentTargets(data, withdrawals) : [];
  return { data: { ...data, documentTargets: targets, managedDocuments: managed },
    version: String(revision), view_state: empty ? 'EMPTY' : 'READY',
    actions: writable && data.can_change !== false ? ['onboard'] : [] };
}

const INDEX = { PENDING: '等待索引', LAGGING: '索引尚未同步', INDEXED: '已索引', FAILED: '索引失敗',
  WITHDRAW_PENDING: '已停止檢索，等待遠端刪除', DELETED: '已撤回，平台已記錄刪除' };
const BANK = { ONBOARDING_NOT_STARTED: '尚未開始導入', NO_ELIGIBLE_SOURCE: '沒有適用來源',
  SOURCE_TEXT_UNAVAILABLE: '原文缺件', MODEL_FAILED: '出題或標註失敗', STALE: '來源已變更',
  VERTICAL_CONFLICT: '同範圍來源業態衝突',
  FROZEN: '已建立題庫版本', UNCHANGED: '沒有變更', MEASURED: '已量測', INCOMPLETE: '量測缺件',
  NO_BANK: '尚無題庫', REFRESH_REQUIRED: '需要更新題庫' };
const only = (row, keys) => object(row) && Object.keys(row).every(key => keys.includes(key));
const valid = condition => check(condition, 'INVALID_RESPONSE');

function checkBank(source, tenant) {
  const change = source.index_change;
  if (Object.hasOwn(source, 'index_change_error')) {
    valid(change === null && text(source.index_change_error));
    return;
  }
  valid(only(change, ['bank_id', 'status', 'retryable', 'refresh_status', 'measurement', 'merchant']) &&
    Object.hasOwn(BANK, change.status) && typeof change.retryable === 'boolean' &&
    (change.merchant === undefined || (object(change.merchant) && reviewable(change.merchant, tenant))));
  const { status, bank_id, refresh_status, measurement: m } = change;
  if (status === 'ONBOARDING_NOT_STARTED') {
    valid(bank_id === null && refresh_status === null && m === null && change.retryable);
    return;
  }
  valid(identifier(bank_id));
  if (status === 'VERTICAL_CONFLICT') {
    valid(refresh_status === null && m === null && !change.retryable);
    return;
  }
  if (m === null) {
    valid(status === refresh_status && ['NO_ELIGIBLE_SOURCE', 'STALE', 'SOURCE_TEXT_UNAVAILABLE', 'MODEL_FAILED'].includes(status)
      && change.retryable === (status !== 'NO_ELIGIBLE_SOURCE'));
    return;
  }
  valid(only(m, ['status', 'run_id', 'measured', 'incomplete', 'errors', 'retryable']) &&
    ['FROZEN', 'UNCHANGED'].includes(refresh_status) &&
    ['UNCHANGED', 'MEASURED', 'INCOMPLETE', 'STALE', 'NO_BANK', 'REFRESH_REQUIRED'].includes(m.status) &&
    status === (m.status === 'UNCHANGED' ? refresh_status : m.status) &&
    m.run_id === `question-bank:${bank_id}:${source.source_id}:r${source.revision}` &&
    Array.isArray(m.measured) && Array.isArray(m.incomplete) && distinct(m.errors) &&
    (m.status === 'INCOMPLETE' || !m.errors.length) &&
    distinct([...m.measured, ...m.incomplete]) && [...m.measured, ...m.incomplete].every(identifier) &&
    (m.status === 'INCOMPLETE') === Boolean(m.incomplete.length) &&
    (m.status === 'MEASURED' ? m.measured.length > 0 : m.status === 'INCOMPLETE' || !m.measured.length) &&
    m.retryable === ['INCOMPLETE', 'STALE', 'REFRESH_REQUIRED'].includes(m.status) && (!m.retryable || change.retryable));
}

// _dispatch_document 只回傳已公開的分項。重播不會帶出原始對帳或刪除的 retryable。
function checkDocument(source, action, target, tenant) {
  valid(only(source, ['source_id', 'revision', 'index_state', 'status', 'retryable', 'index_change', 'index_change_error']) &&
    documentTarget(source) && (!target || sameDocument(source, target)) &&
    text(source.index_state) && Object.hasOwn(INDEX, source.index_state));
  const { index_state: state, status, retryable } = source;
  const withdrawn = ['DELETED', 'WITHDRAW_PENDING'].includes(state);
  if (action === 'RECONCILE_SOURCE') {
    valid(['SUCCEEDED', 'UNKNOWN', 'FAILED', 'SKIPPED_WITHDRAWN'].includes(status) && typeof retryable === 'boolean' &&
      (!withdrawn || status === 'SKIPPED_WITHDRAWN') && (status !== 'UNKNOWN' || retryable) &&
      (status !== 'SKIPPED_WITHDRAWN' || !retryable));
    if (state !== 'INDEXED' || status === 'SKIPPED_WITHDRAWN') {
      valid(source.index_change === undefined && source.index_change_error === undefined);
      return;
    }
    valid(status === 'SUCCEEDED' && !retryable);
  } else if (action === 'WITHDRAW_SOURCE') {
    valid(withdrawn && status === undefined && (retryable === undefined || typeof retryable === 'boolean') &&
      (state !== 'DELETED' || !retryable));
  } else if (status === 'NOT_ELIGIBLE') {
    valid(!withdrawn && state !== 'INDEXED' && retryable === false && source.index_change === null &&
      source.index_change_error === undefined);
    return;
  } else {
    valid((withdrawn || state === 'INDEXED') && status === undefined && retryable === undefined);
  }
  checkBank(source, tenant);
}

export function onboardingReceipt(result, body, tenant, key) {
  valid(reviewable(result, tenant));
  if (DOCUMENT_ACTIONS.includes(body.action)) {
    valid(only(result, ['revision', 'source', 'detail']) && result.revision === body.expected_revision);
    checkDocument(result.source, body.action, body.args, tenant);
    if (result.detail !== undefined) {
      valid(only(result.detail, ['action', 'source_id', 'revision', 'index_state']) &&
        result.detail.source_id === result.source.source_id &&
        result.detail.revision === result.source.revision &&
        result.detail.index_state === result.source.index_state);
    }
  } else if (TERM_ACTIONS.includes(body.action)) {
    const d = result.detail;
    valid(result.revision === body.expected_revision && object(d) &&
      d.action === body.action && d.term === body.args.term);
    if (body.action === 'PREVIEW_TERM') {
      valid((!key || d.review_ref === key) && d.channel === body.channel && d.version === body.args.expected_version &&
        d.value === body.args.value && samePeriod(d, body.args) && instant(d.expires_at) &&
        evidence(d.before) && validImpact(d.affected) && Array.isArray(d.until_change) &&
        d.until_change.every(row => text(row.value) && period(row) &&
          Date.parse(row.valid_to) <= Date.parse(d.valid_from)));
    } else if (body.action === 'CHECK_TERM') {
      valid(instant(d.at) && Date.parse(d.at) === Date.parse(body.args.at) && evidence(d.answer));
    } else {
      valid(Number.isSafeInteger(d.revision) && d.revision > 0);
    }
  } else {
    valid(result.revision === body.expected_revision + 1 && object(result.detail) && result.source === undefined);
    if (result.question_bank_refresh !== undefined) {
      valid(Array.isArray(result.question_bank_refresh));
      for (const row of result.question_bank_refresh) checkDocument(row, 'REPLAY_SOURCE', undefined, tenant);
    }
  }
  return result;
}

const tick = (id, label) => `<label class="choice"><input type="checkbox" id="${id}">${label}</label>`;
const choices = (labels, selected) => rows(labels).map(([key, name]) =>
  `<option value="${key}"${key === selected ? ' selected' : ''}>${name}</option>`).join('');
const submit = (key, label) => `<button data-act="onboard" data-item="${key}" id="onboard-${key}">${label}</button>`;
const select = (id, label, options) => `<label for="${id}">${label}</label><select id="${id}">
  <option value="">請選擇</option>${options}</select>`;

function startForm() {
  const boxes = (name, labels) => rows(labels).map(([key, label]) => tick(name + key, label)).join('');
  const verticalBoxes = rows(VERTICAL_WORK_SERVICES).map(([key, svcs]) =>
    tick('work-' + key, `${valueOf(FIELD, key)}（${svcs.map(s => SERVICE[s]).join('／')}）`)).join('');
  return `<section class="card"><h3>開始導入</h3>
    <fieldset><legend>提供哪些服務？可複選</legend>${boxes('service-', SERVICE)}
      <label for="custom-service">其他業態名稱</label><input id="custom-service" maxlength="80">
      <label for="service-description">其他業態的服務說明</label><textarea id="service-description" maxlength="2000"></textarea>
      <p>其他業態會先建立待核對的草稿。請勿填寫個人資料或帳號密碼。</p></fieldset>
    <fieldset><legend>需要哪些協助？可複選</legend>${boxes('work-', WORK)}</fieldset>
    <fieldset><legend>各業態專屬工作（依上方已選服務勾選）</legend>${verticalBoxes}
      <p class="muted">自訂業態的既有版本、已登記來源與說明欄位會由系統併入工作與補問；純自訂且未勾選工作時由系統依共通項目與草案建立。</p></fieldset>
    ${submit('START', '儲存工作範圍')}</section>`;
}

function verticalCards(data, edit, { esc }) {
  return rows(data.verticals).map(([name, v], i) => {
    const stale = data.stale_verticals?.[name];
    return `<article class="card"><h3>${esc(name)} · ${esc(v.version)} · ${v.status === 'DRAFT' ? '業態草稿' : '已確認業態'}</h3>
      <p>容量模型　${esc(valueOf(MODEL, v.capacity_model) ?? '未設定')}</p>
      ${v.basis.map(b => `<p>${esc(valueOf(FIELD, b.field))} · ${b.category === 'live' ? '需查即時來源' : '可參考文件'}
        · ${esc(b.rationale)}（${esc(b.evidence_ref)}）</p>`).join('')}
      ${v.conflicts.map((c, n) => `<p>衝突　${esc(c.detail)}　${c.evidence_refs.map(esc).join('、')}</p>
        ${edit && !stale && v.status === 'DRAFT' ? tick(`resolve-${i}-${n}`, '已核對並解決此項衝突') : ''}`).join('')}
      ${stale ? `<p role="alert">其他渠道已修改業態。請同步後再核對。</p>
        ${edit ? submit('SYNC_VERTICAL-' + i, '同步目前版本') : ''}` :
        edit && v.status === 'DRAFT' ? `${select('capacity-' + i, '此服務的容量模型', choices(MODEL, v.capacity_model))}
        ${tick('vertical-ok-' + i, '已核對業態、欄位與容量模型，此設定會影響同業態的其他渠道')}
        ${submit('CONFIRM_VERTICAL-' + i, '確認業態並建立新版')}` : ''}</article>`;
  }).join('');
}

function documentResult(source, esc) {
  const change = source.index_change, measured = change?.measurement;
  const status = { FAILED: '對帳失敗', SKIPPED_WITHDRAWN: '來源已停用，略過對帳',
    UNKNOWN: '對帳結果未知', NOT_ELIGIBLE: '目前沒有可重播的事件' }[source.status];
  const bank = source.index_change_error ? '通知失敗，可重播原事件' : !change ? '尚無事件結果' :
    `${BANK[change.status]}${change.retryable ? '，可重播原事件' : ''}`;
  return `<article role="status"><p>來源 ${esc(source.source_id)} · 修訂 ${source.revision}</p>
    <p>索引　${INDEX[source.index_state]}${status ? ' · ' + status : ''}${source.retryable ? ' · 可再查核' : ''}</p>
    <p>題庫事件　${bank}</p>
    ${measured ? `<p>本次量測 ${measured.measured.length} 題，待補測 ${measured.incomplete.length} 題</p>` : ''}</article>`;
}

function receiptNote(receipt, data, esc) {
  if (receipt?.revision === undefined) return '';
  if (receipt.revision !== data.revision) return '<p role="alert">最新導入版本與收據不符，請重新查核。</p>';
  if (receipt.source) {
    const source = receipt.source;
    if (Array.isArray(data.documents)) {
      const doc = data.documents.find(d => d.source_id === source.source_id && d.revision === source.revision);
      const withdrawn = ['WITHDRAW_PENDING', 'DELETED'].includes(source.index_state);
      const matches = doc && (!withdrawn || Boolean(doc.revoked_at) ||
        ['WITHDRAW_PENDING', 'DELETED'].includes(doc.index_state));
      return matches ? documentResult(source, esc) : '<p role="alert">最新來源與收據不符，請重新查核。</p>';
    }
    const cited = data.answers.some(answer => answer.sources.some(row =>
      row.ref === source.source_id && row.version === source.revision));
    // 他處已撤回時，本分頁沒有撤回紀錄。重讀後應已不再引用該修訂。
    const matches = source.status === 'SKIPPED_WITHDRAWN' ? !cited :
      data.documentTargets.some(row => sameDocument(row, source)) &&
      !(cited && ['WITHDRAW_PENDING', 'DELETED'].includes(source.index_state));
    return matches ? documentResult(source, esc) : '<p role="alert">最新來源與收據不符，請重新查核。</p>';
  }
  if (TERM_ACTIONS.includes(receipt.detail?.action)) {
    const d = receipt.detail;
    if (d.action === 'PREVIEW_TERM') {
      return `<p role="status">已建立限期補充預覽（${esc(d.service)} · ${esc(SUBJECT[d.predicate] ?? d.predicate)}），確認範圍與下方適用期間後才生效。</p>`;
    }
    if (d.action === 'CHECK_TERM') {
      return `<p role="status">指定時點查核結果：${d.answer?.state === 'CONFIRMED' ? esc(d.answer.value) :
        d.answer?.state === 'CLARIFY' ? '來源衝突，待核對' : '無適用資料'}。</p>`;
    }
    if (d.action === 'SAVE_TERM') {
      return `<p role="status">已儲存第 ${esc(d.revision)} 版限期補充，原訂單維持成交時條件。</p>`;
    }
    return `<p role="status">已撤回限期補充（第 ${esc(d.revision)} 版），請核對下方最新狀態。</p>`;
  }
  return `<p role="status">已儲存第 ${esc(receipt.revision)} 版導入紀錄，請核對下方最新狀態。</p>
    ${(receipt.question_bank_refresh ?? []).map(row => documentResult(row, esc)).join('')}`;
}

function documentControls(data, edit, esc, deadline) {
  if (!DOCUMENT_CHANNELS.includes(data.channel)) return '<p>此渠道不支援受管文件操作。</p>';
  if (!data.managedDocuments) return '<p>離線旅程帳號無法操作受管文件。</p>';
  if (Array.isArray(data.documents)) {
    if (!data.documents.length) return '<p>此渠道目前沒有可核對的受管文件版本。</p>';
    return data.documents.map((doc, i) => {
      const can = action => edit && doc.actions.includes(action);
      return `<article><p>文件來源 ${esc(doc.source_id)} · 修訂 ${doc.revision} · ${esc(INDEX[doc.index_state] ?? doc.index_state)}
        · ${esc(USE[doc.state] ?? doc.state)}${doc.revoked_at ? ' · 已撤回 ' + deadline(doc.revoked_at) : ''}</p>
        ${doc.affected.length ? `<p>受影響工作：${doc.affected.map(row => `${esc(row.work_id)}（${row.next_action === 'RECONCILE' ? '需對帳' : '需重估'}）`).join('、')}</p>` : ''}
        ${can('RECONCILE_SOURCE') ? submit('RECONCILE_SOURCE-' + i, '查核原文件索引') : ''}
        ${can('REFRESH_QUESTIONS') ? submit('REFRESH_QUESTIONS-' + i, '更新題庫並補做量測') : ''}
        ${can('WITHDRAW_SOURCE') ? `<label for="withdraw-reason-${i}">撤回理由（撤回後停止檢索）</label>
          <textarea id="withdraw-reason-${i}" maxlength="500" required></textarea>
          ${submit('WITHDRAW_SOURCE-' + i, '撤回此文件來源')}` : ''}</article>`;
    }).join('');
  }
  if (!data.documentTargets.length) {
    return '<p>此渠道沒有可核對的文件來源識別（source_id）與整數修訂號（revision），無法操作文件。</p>';
  }
  return data.documentTargets.map((row, i) => `<article>
    <p>文件來源 ${esc(row.source_id)} · 修訂 ${row.revision}</p>
    ${row.replayOnly ? '<p>已提出撤回，只能查核原事件。</p>' : ''}
    ${edit && !row.replayOnly ? submit('RECONCILE_SOURCE-' + i, '重新索引並查核') : ''}
    ${edit ? submit('REPLAY_SOURCE-' + i, '重播來源事件並查核題庫') : ''}
    ${edit && !row.replayOnly ? `<label for="withdraw-reason-${i}">撤回理由（撤回後停止檢索）</label>
      <textarea id="withdraw-reason-${i}" maxlength="4000" required></textarea>
      ${submit('WITHDRAW_SOURCE-' + i, '撤回此文件來源')}` : ''}</article>`).join('');
}

function questionBanks(data, { esc }) {
  if (!Array.isArray(data.question_banks)) return '';
  if (!data.question_banks.length) return '<section class="card"><h3>自動題庫結果</h3><p>目前尚無適用此渠道的題庫。</p></section>';
  return `<section class="card"><h3>自動題庫結果</h3>
    ${data.question_banks.map(b => `<details open><summary>${esc(b.service_id)} · ${esc(b.language)}
      · ${esc(BANK_VIEW[b.status] ?? b.status)}${b.total !== undefined ? `（已量測 ${b.measured ?? 0}/${b.total}）` : ''}</summary>
      ${b.can_answer?.length ? `<p>可回答：${b.can_answer.map(q => esc(q.question)).join('、')}</p>` : ''}
      ${b.unreliable?.length ? `<p>結果不可靠：${b.unreliable.map(q => esc(q.question)).join('、')}</p>` : ''}
      ${b.not_measured?.length ? `<p>尚未量測：${b.not_measured.map(q => esc(q.question)).join('、')}</p>` : ''}
      ${b.missing?.length ? `<p>缺漏主題：${b.missing.map(m => esc(m.topic)).join('、')}</p>` : ''}
      ${b.conflicts?.length ? `<p>衝突問題：${b.conflicts.map(q => esc(q.question)).join('、')}</p>` : ''}
      ${b.questions?.length ? `<ul>${b.questions.map(q => `<li>${esc(q.text)}</li>`).join('')}</ul>` : ''}
      <p class="muted">自動題庫結果不構成正式驗收。</p></details>`).join('')}</section>`;
}

function termCards(data, edit, { esc, deadline }, receipt) {
  const list = data.supplements ?? [];
  if (!list.length) return '';
  const d = receipt?.detail;
  const retention = row => `${row.retention_basis === 'LEGAL' ? '法規保存' : '業務保存'}至 ${deadline(row.retain_until)}`;
  return `<section class="card"><h3>主管限期補充（原訂單不受覆蓋）</h3>
    ${list.map((row, i) => {
      const can = action => edit && row.actions.includes(action);
      const previewing = d?.action === 'PREVIEW_TERM' && d.term === row.term && d.version === row.version &&
        d.channel === data.channel && Date.parse(d.expires_at) > Date.now();
      return `<article><details open><summary>${esc(row.service)} · ${esc(SUBJECT[row.predicate] ?? row.predicate)} · 第 ${row.revision} 版</summary>
        <p>目前依據：${row.current.state === 'CONFIRMED' ? esc(row.current.value) :
          row.current.state === 'CLARIFY' ? '來源衝突，待核對' : '待確認'}</p>
        ${row.current.citations.map(c => `<p class="muted">摘錄「${esc(c.excerpt)}」（${deadline(c.valid_from)} 至 ${deadline(c.valid_to)}）</p>`).join('')}
        ${row.memory ? `<p>最新補充：${esc(USE[row.memory.state] ?? row.memory.state)}${row.memory.value ? ' · ' + esc(row.memory.value) : ''}</p>` : ''}
        ${row.affected.length ? `<p>受影響工作：${row.affected.map(a => `${esc(a.work_id)}（${a.next_action === 'RECONCILE' ? '需對帳' : '需重估'}）`).join('、')}</p>` : ''}
        ${can('CHECK_TERM') ? `<label for="term-at-${i}">指定查核時間（含時區 ISO）</label>
          <input id="term-at-${i}" maxlength="64">${submit('CHECK_TERM-' + i, '查核指定時間條件')}` : ''}
        ${can('PREVIEW_TERM') ? `<p>核准期限至 ${deadline(row.allowed_until)} · ${retention(row)}。正式系統條件重疊時將拒絕。</p>
          ${previewing ? `<p>預覽內容：${esc(d.value)}（${deadline(d.valid_from)} 至 ${deadline(d.valid_to)}）</p>
            ${d.until_change.length ? `<p>保留生效前已排定區段：${d.until_change.map(u => `${esc(u.value)}（${deadline(u.valid_from)} 至 ${deadline(u.valid_to)}）`).join('、')}</p>` : ''}
            ${submit('SAVE_TERM-' + i, '確認保存此範圍的補充')}` :
            `<label for="term-value-${i}">補充說明（勿填客人資料、即時價格或庫存）</label>
            <textarea id="term-value-${i}" maxlength="500"></textarea>
            <label for="term-from-${i}">適用開始</label><input type="datetime-local" id="term-from-${i}">
            <label for="term-to-${i}">適用結束</label><input type="datetime-local" id="term-to-${i}">
            ${submit('PREVIEW_TERM-' + i, '預覽限期補充')}`}` : ''}
        ${can('WITHDRAW_TERM') ? `<label for="term-withdraw-${i}">撤回理由</label>
          <textarea id="term-withdraw-${i}" maxlength="500"></textarea>
          ${submit('WITHDRAW_TERM-' + i, '確認撤回補充')}` : ''}</details></article>`;
    }).join('')}</section>`;
}

function sourceCards(data, edit, { esc, deadline }) {
  const list = keys => keys.map(k => esc(valueOf(FIELD, k))).join('、') || '無';
  const summarize = s => `<p>${esc(s.ref)} · ${esc(s.version)} · ${esc(READ[s.state])} · ${deadline(s.observed_at)}</p>
    <p>適用業態　${esc(s.vertical ?? '共用／目前服務')}　已讀欄位　${list(s.fields)}　操作責任　${list(s.operations)}</p>
    ${s.reason ? `<p>${esc(s.reason)}</p>` : ''}
    ${s.next_step ? `<p class="muted">建議處理　${esc(valueOf(NEXT, s.next_step))}</p>` : ''}`;
  const candidates = data.source_candidates ?? [];
  return `<section class="card"><h3>已登記來源與負責系統</h3>
    ${documentControls(data, edit, esc, deadline)}
    ${candidates.length && edit ? `<h4>可加入此渠道的已登記來源</h4>${candidates.map((s, i) => `<article>${summarize(s)}
      ${submit('SOURCE-' + i, '加入此來源')}</article>`).join('')}` : ''}
    ${data.sources.length ? data.sources.map(s => `<article>${summarize(s)}</article>`).join('') :
      '<p>此渠道目前尚無已讀取的來源紀錄。</p>'}
    ${rows(data.responsibilities).map(([field, account]) => `<p>${esc(valueOf(FIELD, field))} 的負責系統　
      ${esc(account ?? '尚未確認')}</p>`).join('')}
    ${rows(data.conflicts).map(([field, refs], i) => `<p>${esc(valueOf(FIELD, field))} 的負責系統有衝突　${refs.map(esc).join('、')}</p>
      ${edit ? `${select('account-' + i, '指定負責系統', refs.map((ref, n) =>
        `<option value="${n}">${esc(ref)}</option>`).join(''))}${submit('SELECT-' + i, '確認負責系統')}` : ''}`).join('')}
    <p>正式價格、即時可售、訂單、付款及退款均須查核指定系統，文字說明與導入演練不得取代正式授權或交易權威。</p></section>`;
}

function settings(data) {
  const liveInVerticals = new Set(Object.values(data.verticals ?? {}).flatMap(v => v.live_fields ?? []));
  return data.work.filter(key => !ONBOARDING_NON_TEXT_FIELDS.has(key)
    && !liveInVerticals.has(key)
    && !Object.values(data.operations).some(o => o.field === key)
    && !data.work_basis?.[key]?.some(b => b.category === 'live'));
}

function understanding(data, edit, { esc, deadline }) {
  const services = [...new Set(data.answers.map(a => a.service))];
  const answers = (row, label) => `<p>${esc(label)}　${row?.state === 'CONFIRMED' ? esc(row.value) :
    row?.state === 'CLARIFY' ? '來源衝突，待核對' : '待確認'}</p>
    ${(row?.sources ?? []).map(s => `<p class="muted">依據 ${esc(s.ref)} · 第 ${s.version} 版 · ${deadline(s.observed_at)}
      · ${esc(s.purpose)}</p>`).join('')}`;
  return `<section class="card"><h3>已理解的服務與責任關係</h3>
    <p>依本渠道的條件逐項核對。相似名稱不會合併，原訂單仍以成交時的條件為準。</p>
    ${services.map(name => {
      const byPredicate = new Map();
      for (const a of data.answers) {
        if (a.service === name && !byPredicate.has(a.predicate)) byPredicate.set(a.predicate, a);
      }
      const extras = [...byPredicate.values()].filter(a => !Object.hasOwn(ROLE, a.predicate));
      return `<details open><summary>${esc(name)}</summary>
        ${rows(ROLE).map(([role, label]) => answers(byPredicate.get(role), label)).join('')}
        ${extras.map(a => answers(a, SUBJECT[a.predicate])).join('')}</details>`;
    }).join('') || '<p>尚無已核對的服務、銷售、履約、收款、出票或通知關係。請先核對來源。</p>'}
    ${edit && data.work.includes('faq') ? `<label for="understand-service">希望查核的服務名稱</label>
      <input id="understand-service" maxlength="200">
      ${select('understand-subject', '查核項目', choices(SUBJECT))}
      ${submit('UNDERSTAND', '加入此渠道的查核項目')}` : ''}
    <h3>需要補充或釐清</h3>
    ${data.questions_to_ask.map(q => {
      const target = [q.service, q.predicate ? valueOf(SUBJECT, q.predicate) : ''].filter(Boolean).map(esc).join(' · ');
      return `<p>${esc(valueOf(FIELD, q.field))}${target ? ` · ${target}` : ''} · ${q.reason === 'CONFLICT' ? '衝突' :
        q.reason === 'MISSING_LIVE_SOURCE' ? '缺少即時來源' : '缺漏'}　${esc(q.detail)}
        ${Array.isArray(q.verticals) && q.verticals.length ? `（適用業態：${q.verticals.map(v => esc(valueOf(SERVICE, v))).join('、')}）` : ''}
        ${(q.evidence_refs ?? []).map(esc).join('、')}</p>`;
    }).join('') || '<p>目前沒有待補項目。</p>'}
    ${settings(data).map((key, i) => `<details${edit ? ' open' : ''}><summary>${esc(valueOf(FIELD, key))} ·
      ${esc(data.confirmations?.[key] ?? '尚無內部設定依據')}</summary>
      <p>只補充此渠道的店內設定，不會更改對客條件或指定交易結果。</p>
      ${edit ? `<label for="setting-${i}">新設定的依據編號</label><input id="setting-${i}" maxlength="200">
        ${submit('CONFIRM-' + i, '儲存設定依據')}` : ''}</details>`).join('')}</section>`;
}

const simulated = row => ['test', 'sandbox'].includes(row.environment) && text(row.account) && row.mode === 'SIMULATION';
const canSetPolicy = row => simulated(row) && row.next_step === 'SET_POLICY' && !row.policy;
const canEnable = row => simulated(row) && ['READY', 'PAUSED'].includes(row.state) &&
  !row.gaps.length && Date.parse(row.policy?.expires_at) > Date.now();
const rehearsals = data => [...Object.keys(data.operations).map(operation => ({ operation })),
  ...data.answers.filter(row => row.field === 'faq').map(({ service, predicate }) => ({ operation: 'faq', service, predicate }))];

function operations(data, edit, { esc, deadline }) {
  const history = data.rehearsal_history ?? [];
  const cases = rehearsals(data);
  const bindingLabel = row => row.vertical
    ? `${esc(valueOf(SERVICE, row.vertical))} · ${esc(row.vertical_version ?? '')}`
    : object(row.vertical_scope)
      ? `共用（${rows(row.vertical_scope).map(([k, v]) => `${esc(valueOf(SERVICE, k))}:${esc(v)}`).join('、')}）`
      : '未綁定';
  return `<section class="card"><h3>能力與演練</h3>
    <p>本頁的政策、啟用與演練只在隔離環境生效。正式訂位、付款、退款和通知都不會送出。</p>
    ${rows(data.operations).map(([key, row], i) => {
      const c = row.capability;
      return `<details><summary>${esc(key)} · ${esc(valueOf(OPERATION, row.state))} · ${esc(valueOf(NEXT, row.next_step))}</summary>
        <p>帳號　${esc(row.account ?? '未指定')} · 環境　${esc(row.environment ?? '未核對')} · 業態綁定　${bindingLabel(row)}</p>
        ${c ? `<p>技術支援　${esc(c.support)} · 帳號授權　${esc(c.authorization_state)} · 商家同意　${esc(c.merchant_consent)}
          · 營運可用性　${esc(c.operational_availability)}</p>` : '<p>尚無可核對的技術支援、帳號授權、商家同意與營運狀態。</p>'}
        ${row.gaps.length ? `<p>待處理　${row.gaps.map(esc).join('、')}</p>` : ''}
        ${row.policy?.expires_at ? `<p>演練政策有效至 ${deadline(row.policy.expires_at)}</p>` : ''}
        ${edit && canSetPolicy(row) ? `<label for="expiry-${i}">演練政策期限（裝置當地時間）</label>
          <input type="datetime-local" id="expiry-${i}">${submit('POLICY-' + i, '設定演練期限')}` : ''}
        ${edit && simulated(row) && row.policy && !row.policy.grant ? submit('WITHDRAW-' + i, '撤回此演練政策') : ''}
        ${edit && canEnable(row) ? submit('ENABLE-' + i, row.state === 'PAUSED' ? '恢復此演練' : '啟用此演練') : ''}
        ${edit && simulated(row) && row.state === 'ACTIVE_SIMULATION' ? submit('PAUSE-' + i, '暫停此演練') : ''}
        </details>`;
    }).join('')}
    ${edit && data.milestone === 'REHEARSAL' && cases.length ? `${select('scenario', '演練項目', cases.map((row, i) =>
      `<option value="${i}">${esc(row.operation === 'faq' ? row.service + ' · ' + SUBJECT[row.predicate] : row.operation)}</option>`).join(''))}
      <label for="scenario-ref">模擬情境編號</label><input id="scenario-ref" maxlength="200">
      ${submit('REHEARSE', '記錄演練結果')}` : ''}
    ${history.map(row => `<p>第 ${esc(row.revision)} 版 · ${deadline(row.recorded_at)} · ${esc(row.operation)}
      · ${esc(row.input_ref)} · 預期 ${esc(valueOf(NEXT, row.expected))}　${(row.gaps ?? []).map(esc).join('、')}</p>`).join('')}
    </section>`;
}

export function renderOnboarding({ data, actions, phase, route, pending, canCheckSource }, helpers, receipt) {
  const { esc } = helpers;
  if (phase === 'UNAVAILABLE') return `<p role="alert">${esc(data.detail)}</p>`;
  const channel = route.query?.channel ?? 'DIRECT';
  const edit = actions.includes('onboard');
  const header = `<p>目前渠道　${esc(valueOf(CHANNEL, channel))} · 第 ${data.revision} 版</p>
    <label for="onboard-channel">選取或輸入渠道識別</label>
    <input id="onboard-channel" list="onboard-channels" value="${esc(channel)}" maxlength="100">
    <datalist id="onboard-channels">${choices(CHANNEL)}</datalist>
    <button data-act="load-channel" id="load-channel-btn">讀取此渠道進度</button>
    ${!edit && !pending ? '<p>目前只能查閱導入紀錄。</p>' : ''}
    ${receiptNote(receipt, data, esc)}
    ${pending && DOCUMENT_ACTIONS.includes(pending.body.action) ? `<p role="alert">來源 ${esc(pending.body.args.source_id)}
      · 修訂 ${pending.body.args.revision} 的操作結果未知，請勿重送。</p>
      ${canCheckSource ? '<button data-act="check-source" id="check-source-btn">重播並查核原來源事件</button>' :
        '<p>目前版本或權限不足，無法查核原事件。</p>'}` : ''}`;
  if (phase === 'EMPTY') return header + (edit ? startForm() : '<p>此渠道尚未開始導入。</p>');
  const formatItem = k => Array.isArray(k)
    ? `${esc(k[0])} · ${esc(valueOf(SUBJECT, k[1]))}`
    : esc(valueOf(FIELD, k));
  const labels = list => list.map(formatItem).join('、');
  const next = Object.keys(STEP)[Object.keys(STEP).indexOf(data.milestone) + 1];
  return `${header}<section class="card"><h3>已儲存至${STEP[data.milestone]}</h3>
    <p>服務　${data.services.map(k => esc(valueOf(SERVICE, k))).join('、')}</p>
    <p>工作　${labels(data.work)}</p>
    ${rows(data.milestones).map(([key, step]) => `<details><summary>${esc(valueOf(STEP, key))} · 待補 ${step.missing.length} 項</summary>
      <p>已確認　${labels(step.completed) || '尚無'}</p><p>待補　${labels(step.missing) || '無'}</p></details>`).join('')}
    ${edit && next ? `<p>可略過缺項並稍後補充。前往下一階段不會授權或啟用服務。</p>
      ${submit('ADVANCE', '儲存並前往' + STEP[next])}` : ''}</section>
    ${verticalCards(data, edit, helpers)}${sourceCards(data, edit, helpers)}${questionBanks(data, helpers)}
    ${understanding(data, edit, helpers)}${termCards(data, edit, helpers, receipt)}${operations(data, edit, helpers)}`;
}

// 只接受目前卡片所示的對象。商家確認的資料不含身分、渠道憑證、來源內容或授權宣告。
export function onboardingChange(state, item, field, receipt) {
  const { data, route } = state;
  const channel = route.query?.channel ?? 'DIRECT';
  const [action, index] = String(item).split('-');
  const value = id => field(id)?.value?.trim();
  const yes = id => field(id)?.checked === true;
  const invalid = { error: '條件或版本已變更，請重新查核。' };
  const args = {};
  if (action === 'START' && data.state === 'EMPTY') {
    const builtins = Object.keys(SERVICE).filter(k => yes('service-' + k));
    args.services = [...builtins];
    const commonSelected = Object.keys(WORK).filter(k => yes('work-' + k));
    const verticalSelected = Object.keys(VERTICAL_WORK_SERVICES).filter(k => yes('work-' + k));
    const custom = value('custom-service');
    const description = value('service-description');
    if (custom || description) {
      args.description = description;
      if (!custom || !args.description || custom === '*' || Object.hasOwn(SERVICE, custom)) {
        return { error: '請填寫其他業態的名稱及說明，或選擇既有服務。' };
      }
      args.services.push(custom);
    }
    if (!args.services.length) return { error: '請至少選擇一種服務和一項工作。' };
    const allowedVertical = new Set(builtins.flatMap(svc => BUILTIN_WORK[svc] ?? []));
    const disallowed = verticalSelected.filter(k => !allowedVertical.has(k));
    if (disallowed.length) {
      return { error: `以下工作不適用於目前勾選的服務：${disallowed.map(k => valueOf(FIELD, k)).join('、')}。` };
    }
    const chosen = [...new Set([...commonSelected, ...verticalSelected])];
    if (chosen.length) {
      args.work = chosen;
    } else if (!custom) {
      return { error: '請至少選擇一種服務和一項工作。' };
    }
  } else if (!data.revision) return invalid;
  else if (DOCUMENT_ACTIONS.includes(action)) {
    if (Array.isArray(data.documents)) {
      const doc = data.documents[index];
      if (!doc || item !== `${action}-${index}` || !doc.actions.includes(action) ||
          value('onboard-channel') !== channel) return invalid;
      args.source_id = doc.source_id;
      args.revision = doc.revision;
      args.expected_version = doc.version;
      if (action === 'WITHDRAW_SOURCE') {
        args.reason = value('withdraw-reason-' + index);
        if (!args.reason || [...args.reason].length > 500) return { error: '請填寫 1 至 500 字的撤回理由。' };
      }
    } else {
      const row = data.documentTargets[index];
      if (!row || item !== `${action}-${index}` || (row.replayOnly && action !== 'REPLAY_SOURCE') ||
          value('onboard-channel') !== channel) return invalid;
      args.source_id = row.source_id;
      args.revision = row.revision;
      if (action === 'WITHDRAW_SOURCE') {
        args.reason = value('withdraw-reason-' + index);
        if (!args.reason) return { error: '請填寫撤回理由。' };
      }
    }
  } else if (action === 'SOURCE') {
    const row = data.source_candidates?.[index];
    if (!row || item !== `SOURCE-${index}`) return invalid;
    args.source = row.ref;
  } else if (TERM_ACTIONS.includes(action)) {
    const row = data.supplements?.[index];
    const required = action === 'SAVE_TERM' ? 'PREVIEW_TERM' : action;
    if (!row || item !== `${action}-${index}` || !row.actions.includes(required)) return invalid;
    args.term = row.term;
    args.expected_version = row.version;
    if (action === 'CHECK_TERM') {
      const at = value('term-at-' + index);
      if (!instant(at)) return { error: '請填寫含時區的 ISO 查核時間。' };
      args.at = at;
    } else if (action === 'WITHDRAW_TERM') {
      args.reason = value('term-withdraw-' + index);
      if (!args.reason || [...args.reason].length > 500) return { error: '請填寫 1 至 500 字的撤回理由。' };
    } else if (action === 'PREVIEW_TERM') {
      const textValue = value('term-value-' + index);
      const from = Date.parse(value('term-from-' + index));
      const to = Date.parse(value('term-to-' + index));
      if (!textValue || [...textValue].length > 500 || !(from > Date.now()) || !(to > from)) {
        return { error: '請填寫補充說明與有效的未來適用期間。' };
      }
      args.value = textValue;
      args.valid_from = new Date(from).toISOString();
      args.valid_to = new Date(to).toISOString();
    } else if (action === 'SAVE_TERM') {
      const d = receipt?.detail;
      if (d?.action !== 'PREVIEW_TERM' || d.term !== row.term || d.version !== row.version ||
          d.channel !== channel || !(Date.parse(d.expires_at) > Date.now())) return invalid;
      args.value = d.value;
      args.valid_from = d.valid_from;
      args.valid_to = d.valid_to;
      args.review_ref = d.review_ref;
    }
  } else if (action === 'CONFIRM_VERTICAL' || action === 'SYNC_VERTICAL') {
    const row = rows(data.verticals)[index]?.[1];
    if (!row || Boolean(data.stale_verticals?.[row.name]) !== (action === 'SYNC_VERTICAL')) return invalid;
    args.vertical = row.name;
    if (action === 'CONFIRM_VERTICAL') {
      if (row.status !== 'DRAFT') return invalid;
      const model = value('capacity-' + index);
      if (!Object.hasOwn(MODEL, model) || !yes('vertical-ok-' + index) ||
          !row.conflicts.every((_, n) => yes(`resolve-${index}-${n}`))) {
        return { error: '請先核對所有衝突，選擇容量模型並確認此版草稿。' };
      }
      args.expected_vertical_version = row.version;
      args.capacity_model = model;
      if (row.conflicts.length) args.resolved_conflicts = row.conflicts.map(c => c.field);
    }
  } else if (action === 'UNDERSTAND' && data.work.includes('faq')) {
    const service = value('understand-service'), predicate = value('understand-subject');
    if (!service || service === '*' || !Object.hasOwn(SUBJECT, predicate)) return { error: '請指定單一服務與查核項目。' };
    args.questions = [['faq', service, predicate]];
  } else if (action === 'SELECT') {
    const row = rows(data.conflicts)[index];
    if (!row) return invalid;
    args.field = row[0];
    args.account = row[1][value('account-' + index)];
    if (!text(args.account) || !row[1].includes(args.account)) return { error: '請先選擇負責系統。' };
  } else if (action === 'CONFIRM') {
    args.field = settings(data)[index];
    if (!args.field || ONBOARDING_NON_TEXT_FIELDS.has(args.field)) return invalid;
    args.answer_ref = value('setting-' + index);
    if (!args.answer_ref) return { error: '請填寫店內設定的依據編號。' };
  } else if (action === 'REHEARSE' && data.milestone === 'REHEARSAL') {
    const scenario = rehearsals(data)[value('scenario')];
    args.input_ref = value('scenario-ref');
    if (!object(scenario) || !args.input_ref) return { error: '請選擇演練項目並填寫模擬情境編號。' };
    Object.assign(args, scenario);
  } else if (['POLICY', 'WITHDRAW', 'ENABLE', 'PAUSE'].includes(action)) {
    const row = rows(data.operations)[index]?.[1];
    if (!row || !simulated(row) || (action === 'WITHDRAW' && (!row.policy || row.policy.grant)) ||
        (action === 'ENABLE' && !canEnable(row)) || (action === 'PAUSE' && row.state !== 'ACTIVE_SIMULATION')) return invalid;
    args.operation = row.operation;
    if (action === 'POLICY') {
      if (!canSetPolicy(row)) return invalid;
      const expiry = Date.parse(value('expiry-' + index));
      if (!(expiry > Date.now())) return { error: '演練政策必須設定未來期限。' };
      args.expires_at = new Date(expiry).toISOString();
    }
  } else if (action !== 'ADVANCE' || data.milestone === 'REHEARSAL') return invalid;
  return { body: { action, channel, expected_revision: data.revision, args } };
}
