// 據點管理的讀取投影與工作台內容。沿用原登入、路由、表單及異動查核。
import { activeMember, canExportSource, check, fields, instant, object, reviewable, text } from './forms.mjs';

const distinctRows = (rows, key) => Array.isArray(rows) && rows.every(row => text(row?.[key])) &&
  new Set(rows.map(row => row[key])).size === rows.length;
const PURPOSE = { SERVICE: '服務訊息', MARKETING: '行銷訊息' };
const CHANNEL = { DIRECT: '直營', WEB: '網站', APP: '應用程式', EMAIL: '電子郵件', LINE: 'LINE', SMS: '簡訊', VOICE: '語音' };
const NOTICE_CHANGE = { GRANTED: '重新同意', WITHDRAWN: '撤回同意' };

function billingDetails(data) {
  if (!data || !instant(data.before)) return null;
  const result = fields(data, ['before', 'missing_count']);
  const columns = {
    fees: ['id', 'contract_version_id', 'version', 'effective_at', 'expires_at', 'usage_kind', 'unit',
      'usage_quantity', 'included', 'position', 'rate_minor_units', 'occurred_at', 'issues'],
    usage: ['contract_version_id', 'usage_kind', 'unit', 'quantity'],
    settlements: ['id', 'entry_kind', 'reversal_of', 'refund_id', 'occurred_at'],
  };
  for (const [kind, names] of Object.entries(columns)) {
    if (!Array.isArray(data[kind]) || data[kind].some(row => !text(row?.amount_minor_units) ||
      !/^-?\d+$/.test(row.amount_minor_units) || !text(row.currency) || !text(row.currency_scale_ref))) return null;
    result[kind] = data[kind].map(row => fields(row, [...names, 'currency', 'currency_scale_ref', 'amount_minor_units']));
  }
  return result;
}

export function memberSettings(context, result, writable) {
  const roles = ['MANAGER', 'OPERATOR', 'VIEWER'];
  check(text(result.version) && distinctRows(result.members, 'member') && typeof result.can_recover === 'boolean' &&
    Array.isArray(result.audit), 'INVALID_RESPONSE');
  const members = result.members.map(row => {
    check(roles.includes(row.role) && typeof row.active === 'boolean' &&
      (row.expires_at === null || instant(row.expires_at)) && Array.isArray(row.changes) &&
      row.changes.every(c => c === 'REVOKE' || (roles.includes(c) && c !== row.role)), 'INVALID_MEMBER');
    const active = activeMember(row);
    const allow = writable && active && row.member !== context.actor_id;
    return { ...fields(row, ['member', 'role', 'expires_at']), active, changes: allow ? row.changes : [] };
  });
  const audit = result.audit.map(row => {
    check(Number.isSafeInteger(row?.seq) && text(row.actor_id) && text(row.subject) &&
      Object.hasOwn(AUDIT_ACTION, row.action) && instant(row.recorded_at), 'INVALID_AUDIT');
    return fields(row, ['seq', 'actor_id', 'subject', 'action', 'recorded_at']);
  });
  const sources = (result.sources ?? []).map(row => {
    check(text(row.source_id) && text(row.purpose) && text(row.version) && text(row.source_revision) &&
      Number.isSafeInteger(row.revision) && row.revision > 0 && instant(row.retain_until) &&
      (row.allowed_until === null || instant(row.allowed_until)) && text(row.retention_basis), 'INVALID_SOURCE');
    return { ...fields(row, ['source_id', 'purpose', 'revision', 'source_revision', 'version',
      'allowed_until', 'retain_until', 'retention_basis']), can_export: writable && canExportSource(row) };
  });
  check(distinctRows(sources, 'version'), 'INVALID_SOURCE');
  const notifications = (result.notifications ?? []).map(row => {
    check(text(row.status) && Number.isSafeInteger(row.count) && row.count >= 0, 'INVALID_NOTIFICATION');
    return fields(row, ['status', 'count']);
  });
  const notification_purposes = (result.notification_purposes ?? []).map(row => {
    check((Object.hasOwn(PURPOSE, row.purpose) || row.purpose === 'UNVERIFIED') &&
      typeof row.required === 'boolean' && !(row.required && row.purpose === 'MARKETING') &&
      Number.isSafeInteger(row.count) && row.count > 0, 'INVALID_NOTIFICATION');
    return fields(row, ['purpose', 'required', 'count']);
  });
  const notification_preferences = (result.notification_preferences ?? []).map(row => {
    check(row.tenant_id === context.tenant_id && row.actor_id === context.actor_id &&
      Object.hasOwn(CHANNEL, row.channel) && Object.hasOwn(PURPOSE, row.purpose) &&
      Number.isSafeInteger(row.revision) && row.revision > 0 && /^[0-9a-f]{64}$/.test(row.version) &&
      ['GRANTED', 'WITHDRAWN', 'EXPIRED'].includes(row.state) &&
      (instant(row.expires_at) || (row.expires_at === null && row.state === 'WITHDRAWN' && row.change === null)) &&
      (row.change === null || (row.state === 'GRANTED' && row.change === 'WITHDRAWN') ||
        (row.state === 'WITHDRAWN' && row.change === 'GRANTED')), 'INVALID_NOTIFICATION');
    const current = Date.parse(row.expires_at) > Date.now();
    return { ...fields(row, ['version', 'revision', 'channel', 'purpose', 'expires_at']),
      state: !current && row.state === 'GRANTED' ? 'EXPIRED' : row.state,
      change: writable && current ? row.change : null };
  });
  check(distinctRows(notification_preferences, 'version') &&
    new Set(notification_preferences.map(row => row.channel + '/' + row.purpose)).size === notification_preferences.length,
  'INVALID_NOTIFICATION');
  const can_recover = writable && result.can_recover;
  const actions = members.some(row => row.changes.length) ? ['permissions'] : [];
  if (can_recover) actions.push('recover');
  if (sources.some(row => row.can_export)) actions.push('export');
  if (notification_preferences.some(row => row.change)) actions.push('notifications');
  return { data: { version: result.version, members, audit, can_recover, sources, notifications,
    notification_preferences, notification_purposes, billing: billingDetails(result.billing) }, actions, version: result.version };
}

const RULE_STATE = { PENDING: '待核准', ACTIVE: '授權中', PAUSED: '已暫停', EXHAUSTED: '次數已用完',
  EXPIRED: '已逾期', WITHDRAWN: '已撤回', UNVERIFIED: '尚未核實', CONFLICT: '適用規則衝突', CHANGED: '內容已變更' };

const OVERLAP_KEYS = ['rule', 'revision', 'policy_version', 'status', 'effective', 'operation', 'purpose',
  'channel', 'account', 'resource_scope', 'remaining', 'effective_expires_at', 'referenced_cases',
  'scheduled_revocation_at'];
const OVERLAP_KEY_SET = new Set(OVERLAP_KEYS);

// 驗證 #639 F2 preview 回傳的跨版本重疊規則，嚴格拒收任何內部識別或未知欄位。
export function overlappingRules(rows) {
  check(Array.isArray(rows), 'INVALID_RULE');
  const seen = new Set();
  return rows.map(row => {
    check(object(row) && Object.keys(row).every(key => OVERLAP_KEY_SET.has(key)), 'INVALID_RULE');
    check(text(row.rule) && Number.isSafeInteger(row.revision) && row.revision > 0 &&
      text(row.policy_version) && Object.hasOwn(RULE_STATE, row.status) &&
      typeof row.effective === 'boolean' && text(row.operation) && text(row.purpose) &&
      text(row.channel) && text(row.account) && text(row.resource_scope) &&
      Number.isSafeInteger(row.remaining) && row.remaining >= 0 && instant(row.effective_expires_at) &&
      (row.scheduled_revocation_at === undefined || instant(row.scheduled_revocation_at)) &&
      Array.isArray(row.referenced_cases) && row.referenced_cases.every(link =>
        object(link) && Object.keys(link).length === 4 && text(link.case_id) && text(link.work_id) &&
        instant(link.issued_at) && typeof link.dispatched === 'boolean'), 'INVALID_RULE');
    const key = JSON.stringify([row.rule, row.revision, row.policy_version]);
    check(!seen.has(key), 'INVALID_RULE');
    seen.add(key);
    return fields(row, OVERLAP_KEYS);
  });
}

// 顯示及核准同一份完整條件。若授權範圍、分項或期限不能可靠辨識，不提供該版本的操作。
export function rulesView(context, result, writable) {
  check(distinctRows(result.rules, 'rule'), 'INVALID_RULE');
  const actions = new Set();
  const bound = ref => ref?.tenant_id === context.tenant_id && text(ref.id) && Object.keys(ref).length === 2;
  const rules = result.rules.map(row => {
    const p = row.conditions;
    const item = p?.manifest_items?.[0];
    check(Object.hasOwn(RULE_STATE, row.status) && text(row.version) && text(row.payload_hash) &&
      Number.isSafeInteger(row.revision) && row.revision > 0 && p?.tenant_id === context.tenant_id &&
      reviewable(p, context.tenant_id) && bound(p.work_id) && bound(p.target_id) && bound(item?.resource_ref) &&
      Array.isArray(p.manifest_items) && p.manifest_items.length === 1 && text(item.account) && text(item.channel) &&
      Array.isArray(p.required_consent_refs) && !p.required_consent_refs.length && text(p.approval_option_id) &&
      text(p.service_or_policy_version) && text(p.data_purpose) && text(p.customer_impact) &&
      Number.isSafeInteger(p.target_revision) && p.target_revision > 0 && text(item.item_id) &&
      Number.isSafeInteger(item.resource_revision) && item.resource_revision > 0 &&
      text(p.operation) && item.operation === p.operation && text(p.purpose) && item.purpose === p.purpose &&
      instant(p.expires_at) && item.expires_at === p.expires_at && text(p.principal_kind) &&
      Number.isSafeInteger(p.max_uses) && p.max_uses > 0 && text(p.target_type) &&
      (row.remaining === null || (Number.isSafeInteger(row.remaining) && row.remaining >= 0 && row.remaining <= p.max_uses)) &&
      Number.isSafeInteger(row.control_sequence) && row.control_sequence >= 0 &&
      Array.isArray(row.actions) && !Object.hasOwn(row, 'nonce'), 'INVALID_RULE');
    const scheduled = row.scheduled_revocation_at;
    check(scheduled === undefined || (text(row.approval_id) && instant(scheduled) &&
      !row.actions.includes('withdraw')), 'INVALID_RULE');
    const cases = row.referenced_cases;
    check(Array.isArray(cases) && cases.every(link => text(link?.case_id) && text(link.work_id) &&
      instant(link.issued_at) && typeof link.dispatched === 'boolean' && Object.keys(link).length === 4), 'INVALID_RULE');
    const { root_business_key, ...conditions } = p;
    const effective = row.effective_expires_at;
    check(row.approval_id ? text(row.approval_id) && instant(effective) &&
      Date.parse(effective) <= Date.parse(p.expires_at) : effective === undefined, 'INVALID_RULE');
    const current = Date.parse(effective ?? p.expires_at) > Date.now();
    const scheduledTimeReached = scheduled !== undefined && Date.parse(scheduled) <= Date.now();
    const allowed = writable && current && !scheduledTimeReached ? row.actions.filter(action =>
      (action === 'preview' && row.status === 'PENDING' && !row.approval_id) ||
      (action === 'pause' && ['ACTIVE', 'CONFLICT'].includes(row.status) && row.remaining > 0 && text(row.approval_id)) ||
      (action === 'resume' && row.status === 'PAUSED' && row.control_sequence > 0 &&
        row.remaining > 0 && text(row.approval_id)) ||
      (action === 'withdraw' && (['ACTIVE', 'CONFLICT', 'PENDING', 'EXHAUSTED'].includes(row.status) ||
        (row.status === 'PAUSED' && text(row.approval_id))))) : [];
    for (const action of allowed) actions.add(action);
    return { ...fields(row, ['rule', 'version', 'revision', 'payload_hash',
        'approval_id', 'approved_at', 'effective_expires_at', 'remaining', 'control_sequence', 'scheduled_revocation_at']),
      status: !current && ['PENDING', 'ACTIVE', 'PAUSED'].includes(row.status) ? 'EXPIRED' : row.status,
      approved_by: row.approved_by?.actor_id, referenced_cases: cases, conditions, actions: allowed };
  });
  return { data: { rules }, actions: [...actions], view_state: rules.length ? 'READY' : 'EMPTY' };
}

function publicationReady(operations) {
  const verified = (name, side) => operations.some(op => op.operation === name && op.side_effect === side &&
    op.support === 'SUPPORTED' && op.authorization_state === 'ACTIVE' && op.merchant_consent === 'GRANTED' &&
    op.operational_availability === 'AVAILABLE' && op.checked_at && !op.gaps.length);
  return verified('publication.update', 'WRITE') && verified('publication.read', 'READ');
}

export function channelConnections(result, writable) {
  check(distinctRows(result.accounts, 'account_id'), 'INVALID_RESPONSE');
  const actions = new Set();
  const accounts = result.accounts.map(account => {
    check(text(account.version) && text(account.channel) && text(account.environment) &&
      distinctRows(account.operations, 'operation') && Array.isArray(account.affected_works), 'INVALID_ACCOUNT');
    const affected_works = account.affected_works.map(row => {
      check(text(row?.work_id) && text(row.task_id) && text(row.operation) && text(row.task_status), 'INVALID_WORK');
      return fields(row, ['work_id', 'task_id', 'operation', 'task_status', 'source_status']);
    });
    const operations = account.operations.map(op => {
      check(text(op.support) && (op.checked_at === null || instant(op.checked_at)) &&
        Array.isArray(op.gaps) && op.gaps.every(text) && Array.isArray(op.actions) &&
        (op.pending === undefined || (object(op.pending) && Object.entries(op.pending).every(([name, count]) =>
          ['DISPATCHING', 'PENDING', 'UNKNOWN'].includes(name) && Number.isSafeInteger(count) && count > 0))),
      'INVALID_OPERATION');
      const writing = op.operation === 'publication.update' && typeof op.publication_enabled === 'boolean';
      if (writing) check(object(op.pending), 'INVALID_OPERATION');
      const allowed = writing && writable ? op.actions.filter(action => action === 'pause' ? op.publication_enabled :
        action === 'renew' && !op.publication_enabled && publicationReady(account.operations) &&
          !Object.keys(op.pending).length &&
          !affected_works.some(row => ['EXECUTING', 'UNKNOWN', 'WAITING', 'VERIFYING', 'PARTIAL'].includes(row.task_status))) : [];
      for (const action of allowed) actions.add(action);
      return { ...fields(op, ['operation', 'side_effect', 'support', 'authorization_state', 'merchant_consent',
        'operational_availability', 'checked_at', 'gaps', 'publication_enabled', 'pending']), actions: allowed };
    });
    return { ...fields(account, ['account_id', 'version', 'channel', 'environment']), operations, affected_works };
  });
  return { data: { accounts }, actions: [...actions], view_state: accounts.length ? 'READY' : 'EMPTY' };
}

export const MEMBER_ROLE = { MANAGER: '管理者', OPERATOR: '營運人員', VIEWER: '檢視者', REVOKE: '撤回權限' };
const AUDIT_ACTION = { MEMBER: '成員權限變更', REASSIGN: '工作交接', REASSIGN_REPLY: '回覆交接',
  NOTIFICATION_WITHDRAWN: '撤回本人通知同意', NOTIFICATION_GRANTED: '重新同意本人通知',
  CONSENT: '用途同意', EXPORT: '來源參照匯出', WITHDRAW: '撤回同意', PAUSE_PUBLICATION: '暫停發布', RESUME_PUBLICATION: '恢復發布' };
const CAPABILITY = {
  SUPPORTED: '支援', UNSUPPORTED: '不支援', UNVERIFIED: '未核實', ACTIVE: '有效', MISSING: '缺少',
  EXPIRED: '已失效', REVOKED: '已撤回', GRANTED: '已同意', WITHDRAWN: '已撤回', AVAILABLE: '可用',
  DEGRADED: '服務降級', UNAVAILABLE: '不可用', MANUAL: '需要人工', STALE: '證據逾期', RATE_LIMITED: '已限流',
  AUTHORIZATION_REVOKED: '帳號授權已撤回', AUTHORIZATION_EXPIRED: '帳號授權已失效',
  AUTHORIZATION_MISSING: '缺少帳號授權', CONSENT_MISSING: '缺少商家同意', MISSING_POLICY: '缺少政策',
  CONSENT_WITHDRAWN: '商家同意已撤回', POLICY_CHANGED: '政策已變更', DISPATCH_STOPPED: '已停止派送',
  PROVIDER_UNAVAILABLE: '供應商連線尚未開放，請核對此帳號的連接設定與操作權限',
};
export const STORE_CONFIRM = { permissions: '確認變更成員權限', recover: '檢查並交接失權成員的工作',
  notifications: '儲存本人通知選擇',
  pause: '暫停後續發布', renew: '恢復後續發布', export: '匯出已授權的來源參照',
  preview: '核對授權條件', save: '核准此版本', resume: '恢復此規則', withdraw: '撤回此規則' };

function renderBilling(billing, { esc, deadline, amountOf }) {
  if (!billing) return '<p role="status">費用明細待查核，請稍後重新查詢。</p>';
  const price = row => amountOf(row, row.amount_minor_units) + '　' + esc(row.currency_scale_ref);
  const time = row => instant(row.occurred_at) ? deadline(row.occurred_at) : '';
  const contract = row => {
    const period = instant(row.effective_at) ? `自 ${deadline(row.effective_at)} ${instant(row.expires_at) ?
      '至 ' + deadline(row.expires_at) + '（不含）' : '起，未列截止時間'}` : '期間待核對';
    const verified = Array.isArray(row.issues) && !row.issues.length &&
      [row.included, row.position, row.rate_minor_units].every(value => text(value) && /^\d+$/.test(value));
    return `<p>合約 ${esc(row.contract_version_id)}　版本 ${esc(row.version)}　${period}</p>
      <p>${verified ? `包含 ${esc(row.included)} ${esc(row.unit)}　此筆為第 ${esc(row.position)} ${esc(row.unit)}
        超額單價 ${amountOf(row, row.rate_minor_units)}` : '費率待核對'}</p>`;
  };
  return `<p>截止時間（不含）　${deadline(billing.before)}　待補成本 ${esc(billing.missing_count)} 筆</p>
    <h4>用量</h4><ul>${billing.usage.map(row => `
      <li>${esc(row.usage_kind)}　${esc(row.quantity)} ${esc(row.unit)}　${price(row)}
        合約版本 ${esc(row.contract_version_id)}</li>`).join('') || '<li>尚無用量明細。</li>'}</ul>
    <h4>計費紀錄</h4><ul>${billing.fees.map(row => `<li>${time(row)}　${esc(row.id)}　${esc(row.usage_kind)}
      ${esc(row.usage_quantity)} ${esc(row.unit)}　${price(row)}
      ${contract(row)}${row.issues?.length ? '　待查核 ' + row.issues.map(esc).join('、') : ''}</li>`).join('') ||
      '<li>尚無計費紀錄。合約費率待核對。</li>'}</ul>
    <h4>結算及沖回</h4><ul>${billing.settlements.map(row => `<li>${time(row)}　${esc(row.id)}
      ${esc(row.entry_kind)}　${price(row)}
      ${row.reversal_of ? `　沖回原紀錄 ${esc(row.reversal_of)}　退款 ${esc(row.refund_id)}` : ''}</li>`).join('') ||
      '<li>尚無結算紀錄。</li>'}</ul>`;
}

export function renderMembers({ data, actions, context, pending }, helpers, receipt) {
  const { esc, deadline, notifications } = helpers;
  return `<p>權限僅適用目前店家。成員失去權限時，須查核仍由他負責的工作。</p>
    ${!data.members.length ? '<p>目前沒有可查看的成員。</p>' : ''}
    ${data.members.map(row => {
      const id = esc(row.member);
      return `<section class="card">
        <h3>${id}${row.member === context.actor_id ? '（本人）' : ''}</h3>
        <p>${MEMBER_ROLE[row.role]}　${row.active ? '權限有效' : '權限已失效'}</p>
        <p>${row.expires_at ? '授權期限　' + deadline(row.expires_at) : '未設定到期日'}</p>
        ${actions.includes('permissions') && row.changes.length ? `
          <label for="member-role-${id}">變更為</label>
          <select id="member-role-${id}"><option value="">請選擇</option>
          ${row.changes.map(change => `<option value="${change}">${MEMBER_ROLE[change]}</option>`).join('')}</select>
          <button data-act="permissions" data-item="${id}" id="permissions-${id}">${STORE_CONFIRM.permissions}</button>` : ''}
      </section>`;
    }).join('')}
    ${actions.includes('recover') ? `<button data-act="recover" id="recover-btn">${STORE_CONFIRM.recover}</button>` : ''}
    <h3>資料用途及保存</h3>
    ${data.sources.map(row => `<section class="card">
      <h4>來源 ${esc(row.source_id)}　版本 ${row.revision}（${esc(row.source_revision)}）</h4>
      <p>用途　${esc(row.purpose)}　可使用至 ${row.allowed_until ? deadline(row.allowed_until) : '未提供期限'}</p>
      <p>保存依據　${esc(row.retention_basis)}　保存至 ${deadline(row.retain_until)}</p>
      ${actions.includes('export') && row.can_export ?
        `<button data-act="export" data-item="${esc(row.version)}" id="export-${esc(row.version)}">${STORE_CONFIRM.export}</button>` :
        '<p>目前無法匯出此用途的來源。</p>'}
      ${receipt?.status === 'EXPORTED_REFERENCE' && row.can_export && receipt.id === row.source_id &&
        receipt.revision === row.revision && receipt.purpose === row.purpose && receipt.source_revision === row.source_revision ?
        `<p role="status">已取得來源參照　${esc(receipt.fragment_ref)}。此處不提供原文。</p>` : ''}
    </section>`).join('') || '<p>尚無可查看的資料用途紀錄。</p>'}
    <h3>本店通知進度</h3>
    <ul>${data.notifications.map(row =>
      `<li>${esc(notifications[row.status] ?? row.status)}　${row.count} 筆</li>`).join('') || '<li>尚無通知紀錄。</li>'}</ul>
    <ul>${data.notification_purposes.map(row => `<li>${row.required ? '完成工作所需' : '其他'} ·
      ${PURPOSE[row.purpose] ?? '用途待核對'}　${row.count} 筆</li>`).join('')}</ul>
    <h3>我的通知偏好</h3>
    ${receipt?.preferenceChanged ? '<p role="alert">沒有查到同一渠道及用途的變更，請重新查核。</p>' : ''}
    <p>只影響我本人在此店的已驗證渠道。撤回後該用途停止新派送，已送出的訊息仍須查核。
      行銷與服務同意分開，停止服務訊息可能影響必要通知。無法替旅客或其他成員同意。</p>
    ${data.notification_preferences.map(row => {
      const name = CHANNEL[row.channel] + ' · ' + PURPOSE[row.purpose];
      const saved = receipt?.version === row.version && receipt.status === row.state && receipt.revision === row.revision;
      return `<section class="card"><h4>${name}</h4><p>第 ${row.revision} 版 · ${CAPABILITY[row.state]}
        ${row.expires_at && row.state !== 'WITHDRAWN' ? ' · 期限 ' + deadline(row.expires_at) : ''}</p>
        ${saved ? `<p role="status">已核對${name}，目前${CAPABILITY[row.state]}。</p>` : ''}
        ${pending?.action === 'notifications' && pending.body.expected_version === row.version ?
          `<p>待查核的選擇　${NOTICE_CHANGE[pending.body.change]}　${name}</p>` : ''}
        ${row.change && actions.includes('notifications') ? `<label><input type="checkbox" id="notice-${row.version}">
          我確認${NOTICE_CHANGE[row.change]}以${CHANNEL[row.channel]}接收${PURPOSE[row.purpose]}${row.change === 'GRANTED' ?
            '，期限至 ' + deadline(row.expires_at) : ''}</label>
          <button data-act="notifications" data-item="${row.version}" id="notifications-${row.version}">${NOTICE_CHANGE[row.change]}</button>` :
          '<p>目前只能查閱，請核對用途同意、渠道期限或本人權限。</p>'}</section>`;
    }).join('') || '<p>尚無可核對的本人渠道及用途，無法在此變更通知偏好。</p>'}
    <h3>用量與費用</h3>${renderBilling(data.billing, helpers)}
    <h3>最近異動</h3>
    ${!data.audit.length ? '<p>尚無異動紀錄。</p>' : `<ol>${data.audit.map(row =>
      `<li>${deadline(row.recorded_at)}　${AUDIT_ACTION[row.action]}　操作人 ${esc(row.actor_id)}　對象 ${esc(row.subject)}</li>`).join('')}</ol>`}`;
}

const TERM = { tenant_id: '店家', work_id: '工作', work_revision: '工作版次', owner_revision: '負責人版次',
  schema_version: '格式版本', canonicalization_version: '內容比對版本', approval_option_id: '核准選項',
  vertical: '業態', vertical_version: '業態版次', vertical_scope: '共用業態與版本', amount: '金額上限',
  subject: '適用對象', actor_id: '識別碼', actor_kind: '身分', on_behalf_of_case_owner_revision: '負責人版本',
  beneficiary_or_commodity: '受益人或商品', cost_bearer: '費用負擔', asset_usage_and_rights_version: '素材用途及權利版本',
  target_type: '適用類別', target_id: '標的', target_revision: '標的版次', operation: '操作',
  service_or_policy_version: '服務或政策版本', purpose: '用途', data_purpose: '資料用途',
  customer_impact: '顧客影響', max_uses: '次數上限', principal_kind: '執行身分', resource_scope: '適用範圍',
  expires_at: '有效期限', item_id: '項目', channel: '渠道', account: '帳號', resource_ref: '資源',
  resource_revision: '資源版次', manifest_items: '授權分項', required_consent_refs: '必要同意',
  amount_minor_units: '金額（最小單位）', currency: '幣別', currency_scale_ref: '金額量尺' };

function ruleTerms(value, { esc, deadline }) {
  const term = item => {
    if (Array.isArray(item)) return item.map(term).join('') || '無';
    if (!object(item)) return esc(item ?? '未指定');
    if (text(item.tenant_id) && text(item.id) && Object.keys(item).length === 2) return esc(item.id);
    return '<dl>' + Object.entries(item).map(([key, entry]) =>
      `<dt>${esc(TERM[key] ?? key)}</dt><dd>${key === 'expires_at' && instant(entry) ? deadline(entry) : term(entry)}</dd>`).join('') + '</dl>';
  };
  return term(value);
}

function ruleReceipt(rules, receipt, esc) {
  if (!receipt) return '';
  const row = rules.find(rule => rule.rule === receipt.rule);
  const approved = receipt.status === 'APPROVED';
  const matched = row?.status === (approved ? 'ACTIVE' : receipt.status) &&
    (receipt.status === 'WITHDRAWN' || (row.approval_id === receipt.approval_id &&
      (approved ? row.revision === receipt.revision : row.control_sequence === receipt.control_sequence)));
  if (!matched) return '<p role="alert">最新規則狀態與收據不符，請重新查核。</p>';
  const result = { APPROVED: '已記錄核准', PAUSED: '已暫停原授權', ACTIVE: '已恢復原授權', WITHDRAWN: '已撤回規則' };
  return `<p role="status">${result[receipt.status]}　${esc(receipt.rule)}</p>`;
}

export function renderRules({ data, actions }, helpers, receipt) {
  const { esc, deadline } = helpers;
  return `<p>暫停後可在原授權期限內恢復，沿用剩餘次數。撤回後無法恢復。</p>
    ${ruleReceipt(data.rules, receipt, esc)}
    ${data.rules.filter(row => !data.preview || row.rule === data.preview).map(row => {
      const id = esc(row.rule);
      const available = data.preview ? actions : row.actions.filter(key => actions.includes(key));
      return `<section class="card">
        <h3>${esc(row.conditions.operation)}　${RULE_STATE[row.status]}</h3>
        <p>規則 ${id}　第 ${row.revision} 版</p>
        ${row.approval_id ? `<p>核准 ${esc(row.approval_id)}　核准人 ${esc(row.approved_by)}
          ${instant(row.approved_at) ? deadline(row.approved_at) : ''}　批准有效至 ${deadline(row.effective_expires_at)}</p>` : ''}
        ${row.scheduled_revocation_at ? `<p>撤回生效時間　${deadline(row.scheduled_revocation_at)}${Date.parse(row.scheduled_revocation_at) <= Date.now() ? '，請重新查核目前狀態。' : ''}</p>` : ''}
        <p>次數上限 ${row.conditions.max_uses}　剩餘 ${row.remaining ?? '尚未核發'}</p>
        ${row.referenced_cases.length ? `<h4>引用案件</h4>
          <p>暫停或撤回會阻擋尚未派送的操作。已派送的操作須依原紀錄查核結果。</p>
          <ul>${row.referenced_cases.map(link => `<li>案件 ${esc(link.case_id)}　工作 ${esc(link.work_id)}
            授權時間 ${deadline(link.issued_at)}　${link.dispatched ? '已派送' : '尚未派送'}</li>`).join('')}</ul>` : ''}
        ${ruleTerms(row.conditions, helpers)}
        ${data.preview ? `${data.overlapping_rules?.length ? `<div class="notice" id="rule-overlapping">
            <h4>跨版本重疊規則</h4>
            <ul>${data.overlapping_rules.map(seg => `<li>規則 ${esc(seg.rule)}　第 ${seg.revision} 版　政策 ${esc(seg.policy_version)}　${RULE_STATE[seg.status]}（${seg.effective ? '生效中' : '未生效'}）　剩餘 ${seg.remaining}　有效至 ${deadline(seg.effective_expires_at)}${seg.scheduled_revocation_at ? `　排定撤回 ${deadline(seg.scheduled_revocation_at)}` : ''}　引用案件 ${seg.referenced_cases.length} 筆</li>`).join('')}</ul>
          </div>` : '<p>按目前條件核准後，只有這條規則適用。</p>'}
          <label class="choice"><input type="checkbox" id="rule-confirmed">我已核對本版本全部範圍、期限及次數</label>` : ''}
        ${available.map(action => `<button data-act="${action}" data-item="${id}" id="${action}-${id}">${action === 'pause' ?
          '暫停此規則' : STORE_CONFIRM[action]}</button>`).join('')}
      </section>`;
    }).join('') || '<p>目前沒有可查看的持續授權規則。</p>'}`;
}

export function renderConnections({ data, actions }, { esc, deadline }) {
  const capabilityLabel = value => esc(CAPABILITY[value] ?? value ?? '尚無可核對資料');
  return `<p>暫停只阻擋後續發布，已送出的項目仍需查核。恢復發布不會自動送出工作或更新供應商憑證。</p>
    ${!data.accounts.length ? '<p>目前店家尚無可查看的連線帳號。</p>' : ''}
    ${data.accounts.map(account => `<section class="card">
      <h3>${esc(account.channel)}　${esc(account.environment)}</h3>
      <p>連線帳號　${esc(account.account_id)}</p>
      ${account.operations.map(op => `<h4>${esc(op.operation)}　${op.side_effect === 'WRITE' ? '寫入' : op.side_effect === 'READ' ? '讀取' : '未核實'}</h4>
        <dl><dt>技術能力</dt><dd>${capabilityLabel(op.support)}</dd>
        <dt>帳號授權</dt><dd>${capabilityLabel(op.authorization_state)}</dd>
        <dt>商家同意</dt><dd>${capabilityLabel(op.merchant_consent)}</dd>
        <dt>營運狀態</dt><dd>${capabilityLabel(op.operational_availability)}</dd>
        <dt>最近查核</dt><dd>${op.checked_at ? deadline(op.checked_at) : '尚無紀錄'}</dd></dl>
        ${op.gaps.length ? `<p class="notice">需要處理　${op.gaps.map(capabilityLabel).join('、')}</p>` : ''}
        ${typeof op.publication_enabled === 'boolean' ? `<p>${!op.publication_enabled ? '後續發布已暫停' :
          publicationReady(account.operations) ? '已允許後續發布' : '發布設定已開啟，讀取或寫入條件尚未核實。請檢查連線與授權。'}</p>
          <p>派送中 ${op.pending?.DISPATCHING ?? 0}　待回覆 ${op.pending?.PENDING ?? 0}　結果未知 ${op.pending?.UNKNOWN ?? 0}</p>` : ''}
        ${op.actions.filter(action => actions.includes(action)).map(action =>
          `<button data-act="${action}" data-item="${esc(account.account_id)}" id="${action}-${esc(account.account_id)}">${STORE_CONFIRM[action]}</button>`).join('')}`).join('')}
      <h4>受影響工作</h4>
      ${account.affected_works.length ? `<ul>${account.affected_works.map(row =>
        `<li>工作 ${esc(row.work_id)}　分項 ${esc(row.task_id)}　${esc(row.operation)}　${esc(row.task_status)}　${esc(row.source_status)}</li>`).join('')}</ul>` :
        '<p>目前未列出受影響工作。</p>'}
    </section>`).join('')}`;
}
