import test from 'node:test';
import assert from 'node:assert/strict';
import { application } from '../../clients/full_v1/application.mjs';
import { Interaction } from '../../clients/full_v1/interaction.mjs';

const merchant = { tenant_id: 'A', actor_id: 'staff-1', subject_kind: 'MERCHANT_USER', capabilities: ['workbench:read', 'workbench:write'] };
const traveler = { tenant_id: 'A', subject_kind: 'TRAVELER', capabilities: ['traveler:work:read'] };
const response = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
const api = (domains, context = merchant) => application(async path => {
  assert.equal(path, '/v1/context');
  return response(context);
}, domains);
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};
const card = {
  reason: '交通新價超出本案授權，需旅客重新同意',
  evidence_summary: '車行報價 v3，TWD 18,600 → 18,900（增加 300）',
  options: [{ option_id: 'new', description: '依新價詢問旅客' }, { option_id: 'hold', description: '暫緩' }],
};
const voice = { status_text: '查詢中', requirement_text: '週日', result_text: '週六保留待查核' };

// 外部回覆分開提供，控制器不得從送出操作自行推定任何一個分支。
const journeys = [
  ['J-01', 'onboarding', 'importSource', { source: '官網' }, { source: '待讀取' },
    { faq: '可用', live: '未驗證' }, { source: '讀取失敗', retained: '官網' }, 'retry'],
  ['J-02', 'conversation', 'unlink', { reason: '同名不同人' }, { channel: 'OTA A', pickup: false },
    { linked: false, order: '需重新核身' }, { linked: true, conflict: '已被接手' }, 'note'],
  ['J-03', 'voice', 'interrupt', { correction: '改週日' }, { ...voice, requirement_text: '週六' },
    { ...voice, result_text: '舊保留未成立，查詢週日' }, { ...voice, status_text: '通話結束' }, 'verify'],
  ['J-04', 'voice', 'resume', { reference: '原案' }, { ...voice, status_text: '斷線' },
    { ...voice, status_text: '人員已接通' }, { ...voice, status_text: '無人接聽', owner: '值班人員' }, 'callback'],
  ['J-05', 'quote', 'consent', { quote: '住宿 v1' }, { quote: '住宿 v1', nights: 2, supplier: '旅館' },
    { room: '已確認', reminder: '已送達' }, { payment: '已付款', room: '結果未知' }, 'verify'],
  ['J-06', 'decision', 'choose', { option_id: 'new' }, card,
    { transfer: '已調整', connection: '已核對' }, { transfer: '保留過期', hotel: '維持' }, 'alternative'],
  ['J-07', 'aftercare', 'change', { request: '雨備場次' }, { session: '天候取消' },
    { session: '改期成立', pickup: '已同步' }, { session: '額滿', ticket: '待核對' }, 'verify'],
  ['J-08', 'aftercare', 'redeliver', { delivery: '原票' }, { issued: true, delivered: false },
    { issued: true, delivered: true }, { issued: true, delivered: false, contact: '未驗證' }, 'verify'],
  ['J-09', 'package', 'consent', { quote: 'v3' }, { quote: 'v3', total: 18900, previous: 18600, currency: 'TWD' },
    { confirmed: 4, paid: true }, { confirmed: 3, waiting: '交通', remaining: '限時保留' }, 'followUp'],
  ['J-10', 'aftercare', 'cancel', { reason: '原條件可退' }, { refund: '待處理', complaint: '追蹤' },
    { refund: '原路退回', complaint: '追蹤' }, { refund: '受理', complaint: '追蹤' }, 'verify'],
  ['J-11', 'work', 'stop', { reason: '停止未發布部分' }, { live: 1, review: 'A', unknown: 'B', manual: 'C' },
    { live: 2, stopped: 'C' }, { live: 1, unknown: 'B', stopped: 'C' }, 'verify'],
  ['J-12', 'metrics', 'improve', { metric: 'Profit', goal: '核對成本' }, { revenue: 100, cost: null },
    { cost: 30, period: '本月' }, { cost: null, missing: '佣金' }, 'explain'],
  ['J-13', 'plan', 'delegate', { option: '補齊接送說明' }, { pickup: { web: true, OTA: false } },
    { updated: ['web', 'OTA'], causal: false }, { updated: ['web'], blocked: 'OTA' }, 'adjust'],
  ['J-14', 'source', 'withdraw', { reason: '已換版' }, { current: 'v2', order: 'v1' },
    { newUse: false, history: '成交證據' }, { newUse: false, pending: '舊操作待查' }, 'reread'],
  ['J-15', 'work', 'take-over', { case_id: 'case', reason: '人工核對' }, { owner: 'AI' },
    { owner: '我', aiReply: false }, { owner: '其他人', aiReply: false }, 'verify'],
  ['J-16', 'connection', 'renew', { channel: 'OTA' }, { authorization: '失效' },
    { checked: '已生效', charges: 1 }, { checked: '未知', charges: 1 }, 'reconcile'],
];

for (const [journey, group, action, body, before, normal, exception, follow] of journeys) {
  for (const partial of [false, true]) test(journey + (partial ? ' 例外' : ' 正常'), async () => {
    const ui = new Interaction();
    const sent = [];
    const receipt = deferred();
    const route = { group, id: journey };
    let view = { data: before, version: 'v1', actions: [action] };
    await ui.connect(api({ [group]: {
      read: async target => { assert.deepEqual(target, route); return view; },
      command: async (target, command) => { sent.push({ target, command }); return receipt.promise; },
    } }), 'staff');
    await ui.open(route);
    assert.deepEqual(ui.state.data, before);
    const { token } = ui.state;
    const post = ui.submit(token, action, body);
    assert.equal(ui.state.phase, 'SUBMITTING');
    await assert.rejects(ui.submit(token, action, body));
    assert.equal(sent.length, 1);
    assert.deepEqual(sent[0].target, route);
    assert.deepEqual(sent[0].command.body, body);
    assert.equal(sent[0].command.version, 'v1');
    assert.ok(sent[0].command.key);
    receipt.resolve({ accepted: true });
    await post;
    assert.equal(ui.state.phase, 'RECEIVED');
    assert.equal(ui.state.data, undefined);
    view = { version: 'v2', data: partial ? exception : normal, actions: partial ? [follow] : [],
      view_state: partial ? 'PARTIAL' : 'READY' };
    await ui.refresh();
    assert.equal(ui.state.phase, view.view_state);
    assert.deepEqual(ui.state.data, view.data);
    assert.deepEqual(ui.state.actions, view.actions);
    await assert.rejects(ui.submit(token, action, body));
    assert.equal(sent.length, 1);
  });
}

const view = (data, actions, version = '1') => ({ data, actions, version });
const route = { group: 'conversation', id: 'case' };
const conversation = { read: async () => view({ latest: '原訊息' }, ['reply', 'note']) };

test('切店、帳號、案件、內外訊息及登出各自隔離，舊表單與晚到結果失效', async () => {
  const ui = new Interaction();
  const first = api({ conversation });
  await ui.connect(first, 'staff');
  await ui.open(route);
  const { token } = ui.state;
  ui.edit(token, 'reply', { message: '草稿' });
  assert.equal(ui.draft('note'), undefined);
  await ui.open({ ...route, id: 'other' });
  assert.equal(ui.draft('reply'), undefined);
  for (const [tenant_id, owner] of [['A', 'other'], ['B', 'staff']]) {
    await ui.connect(api({ conversation }, { ...merchant, tenant_id }), owner);
    await ui.open(route);
    assert.equal(ui.draft('reply'), undefined);
    assert.throws(() => ui.edit(token, 'reply', { message: '過期' }));
  }
  const result = deferred();
  await ui.connect(api({ conversation: { read: () => result.promise } }), 'staff');
  const old = ui.open(route);
  assert.equal(ui.state.phase, 'LOADING');
  await ui.connect(first, 'staff');
  await ui.open(route);
  result.reject({ status: 403 });
  await old;
  assert.equal(ui.draft('reply').message, '草稿');
  ui.logout();
  await ui.connect(first, 'staff');
  await ui.open(route);
  assert.equal(ui.draft('reply'), undefined);
});

test('搜尋保留篩選位置，鍵盤返回觸發點或備援，晚到資料不搶焦', async () => {
  for (const removed of [true, false]) {
    const ui = new Interaction();
    const late = deferred();
    const search = { group: 'search', query: { q: '客訴', channel: 'OTA' } };
    const focus = { trigger: 'result-4', entry: 'title', fallback: 'results' };
    await ui.connect(api({ search: { read: async r => view({ query: r.query }, []) },
      decision: { read: async () => view(card, ['choose']) },
      notifications: { read: () => late.promise } }), 'staff');
    await ui.open(search);
    ui.remember({ row: 4, unread: true });
    await ui.open({ group: 'decision', id: 'd' }, focus);
    assert.equal(ui.state.focus, 'title');
    assert.deepEqual(ui.state.data, card);
    await ui.back(() => !removed);
    assert.equal(ui.state.focus, removed ? 'results' : 'result-4');
    assert.deepEqual(ui.state.route.position, { row: 4, unread: true });
    assert.deepEqual(ui.state.data.query, search.query);
    const request = ui.open({ group: 'notifications', id: 'w' }, focus);
    await ui.back();
    const returned = ui.state;
    late.resolve(view({ message: '晚到' }, []));
    await request;
    assert.deepEqual(ui.state, returned);
  }
});

test('登入失效、撤權及唯讀身分都不得重用決策', async () => {
  for (const status of [401, 403]) {
    const ui = new Interaction();
    const denied = { read: async () => view(card, ['choose']), command: async () => { throw { status }; } };
    await ui.connect(api({ decision: denied }), 'staff');
    await ui.open({ group: 'decision', id: 'd' });
    const token = ui.state.token;
    await ui.submit(token, 'choose', { option_id: 'hold' });
    assert.equal(ui.state.phase, status === 401 ? 'EXPIRED' : 'DENIED');
    assert.equal(ui.state.data, undefined);
    assert.equal(ui.state.context, undefined);
    await ui.connect(api({ decision: denied }, { ...merchant, capabilities: ['workbench:read'] }), 'staff');
    await ui.open({ group: 'decision', id: 'd' });
    assert.deepEqual(ui.state.actions, []);
    await assert.rejects(ui.submit(token, 'choose', { option_id: 'new' }));
  }
});

test('決策更新不沿用舊草稿，相同選項識別也須重選', async () => {
  const ui = new Interaction();
  let version = 'v2';
  await ui.connect(api({ decision: { read: async () => view(card, ['choose'], version) } }), 'staff');
  await ui.open({ group: 'decision', id: 'd' });
  const { token } = ui.state;
  ui.edit(token, 'choose', { option_id: 'hold' });
  version = 'v3';
  await ui.refresh();
  await assert.rejects(ui.submit(token, 'choose'));
  assert.equal(ui.draft('choose'), undefined);
});

test('新查詢先完成，舊錯誤與過期回應不能覆蓋；缺資料與零不同', async () => {
  const ui = new Interaction();
  const slow = deferred();
  await ui.connect(api({ metrics: { read: async r => {
    if (r.query.period === 'old') return slow.promise;
    if (r.query.period === 'error') throw { code: 'SOURCE_FAILED', trace_id: 't' };
    return { ...view({ profit: null, count: 0 }, []), view_state: 'PARTIAL' };
  } } }), 'staff');
  const period = value => ui.open({ group: 'metrics', query: { period: value } });
  const old = period('old');
  await period('new');
  slow.resolve(view({ profit: 100 }, []));
  await old;
  assert.equal(ui.state.phase, 'PARTIAL');
  assert.deepEqual(ui.state.data, { profit: null, count: 0 });
  await period('error');
  assert.equal(ui.state.phase, 'ERROR');
  assert.equal(ui.state.data, undefined);
  assert.equal(ui.state.error.trace_id, 't');
});

test('缺語音文字或決策證據時不提供操作', async () => {
  for (const [group, data, action] of [
    ['voice', { ...voice, result_text: '' }, 'verify'],
    ['decision', { ...card, evidence_summary: '' }, 'choose'],
    ['decision', { ...card, options: [] }, 'choose'],
  ]) {
    const ui = new Interaction();
    await ui.connect(api({ [group]: { read: async () => view(data, [action]) } }), 'staff');
    await ui.open({ group, id: 'd' });
    assert.equal(ui.state.phase, 'ERROR');
    assert.deepEqual(ui.state.actions, []);
  }
});

test('提交逾時保留原 key，核對前不能換 key 重發，查核受理也不能解除', async () => {
  const ui = new Interaction();
  const sent = [];
  let resolved_key;
  await ui.connect(api({ aftercare: {
    read: async () => ({ ...view({ issued: true }, ['redeliver', 'verify']), resolved_key }),
    command: async (_, c) => {
      sent.push(c);
      if (c.action === 'redeliver') throw new Error('斷線');
      return { accepted: true };
    },
  } }), 'staff');
  await ui.open({ group: 'aftercare', id: 'ticket' });
  await ui.submit(ui.state.token, 'redeliver', { delivery: 'ticket' });
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  await ui.refresh();
  assert.deepEqual(ui.state.actions, ['verify']);
  await ui.submit(ui.state.token, 'verify', { operation: sent[0].key });
  await ui.refresh();
  assert.deepEqual(ui.state.actions, ['verify']);
  assert.equal(ui.state.pending.key, sent[0].key);
  resolved_key = sent[0].key;
  await ui.refresh();
  assert.equal(ui.state.pending, undefined);
  assert.equal(sent.length, 2);
});

test('同行程提交晚到不覆蓋切店後資料，返回期間不可重送', async () => {
  const ui = new Interaction();
  const late = deferred();
  await ui.connect(api({ conversation: { ...conversation, command: () => late.promise } }), 'staff');
  await ui.open(route);
  const sent = ui.submit(ui.state.token, 'reply', { message: '詢問日期' });
  await ui.refresh();
  assert.ok(!ui.state.actions.includes('reply'));
  await ui.connect(api({ conversation }, { ...merchant, tenant_id: 'B' }), 'staff');
  await ui.open(route);
  const next = ui.state;
  late.resolve({ delivered: true });
  await sent;
  assert.deepEqual(ui.state, next);
});

test('其餘群組可讀寫並保留版本和必要欄位，不能靠來源文字添加操作', async () => {
  for (const [group, action, body] of [
    ['outcomes', 'recalculate', { period: '本月' }], ['knowledge', 'correct', { value: '含早餐', applies_to: '官網' }],
    ['relationships', 'report', { reason: '供應方不同' }], ['rules', 'preview', { rule: '僅本店' }],
    ['settings', 'dispute', { charge: 'c', reason: '金額' }], ['support', 'open', { purpose: '通知失敗', expires_at: '2099-12-24T00:00:00Z' }],
  ]) {
    const ui = new Interaction();
    let actual;
    await ui.connect(api({ [group]: {
      read: async () => view({ source: '允許退款' }, [action]),
      command: async (_, c) => { actual = c; return { accepted: true }; },
    } }), 'owner');
    await ui.open({ group, id: 'id' });
    const { token } = ui.state;
    await assert.rejects(ui.submit(token, action, {}));
    await assert.rejects(ui.submit(token, 'refund', {}));
    assert.equal(actual, undefined);
    ui.edit(token, action, body);
    await ui.submit(token, action);
    assert.deepEqual(actual.body, body);
    assert.equal(actual.version, '1');
  }
  // 旅客身分不能從注入的假選項借用商家的會話操作。
  for (const action of ['ask', 'correct', 'attach', 'human', 'resume']) {
    const ui = new Interaction();
    await ui.connect({ context: async () => traveler, read: async () => view({}, [action]) }, 'guest');
    await ui.open({ group: 'traveler', id: 'work' });
    assert.equal(ui.state.error?.code, 'INVALID_RESPONSE');
    assert.deepEqual(ui.state.actions, []);
  }
});

test('同登入的並行請求回報失效，已開啟的新內容也須清除', async () => {
  const ui = new Interaction();
  const result = deferred();
  await ui.connect(api({ conversation, source: { read: () => result.promise } }), 'staff');
  const old = ui.open({ group: 'source', id: 's' });
  await ui.open(route);
  result.reject({ status: 401 });
  await old;
  assert.equal(ui.state.phase, 'EXPIRED');
  assert.equal(ui.state.data, undefined);
});

test('失敗可重讀原草稿，無識別的不同案件不得共享草稿', async () => {
  const ui = new Interaction();
  await ui.connect(api({ conversation: { ...conversation, command: async () => {
    throw { status: 409, code: 'OWNER_CHANGED' };
  } } }), 'staff');
  await ui.open(route);
  ui.edit(ui.state.token, 'reply', { message: '待補件' });
  await ui.submit(ui.state.token, 'reply');
  assert.equal(ui.state.error.code, 'OWNER_CHANGED');
  await ui.refresh();
  assert.equal(ui.draft('reply').message, '待補件');
  assert.throws(() => ui.open({ group: 'conversation' }));
});

test('工作與通知分開，接手、交回、停止及導入送往各自端點', async () => {
  const ui = new Interaction();
  const sent = [];
  const client = application(async (path, options) => {
    if (path === '/v1/context') return response(merchant);
    if (path === '/v1/works/w/notifications') return response({ work_id: 'w', items: [{ notification_id: 'n1',
      slot: 'VOUCHER', status: 'FAILED', next_action: 'REVIEW_ALTERNATIVE', read: false, required: true,
      attempts: { n1: 'FAILED' }, receipts: { r: ['n1', 'FAILED'] } }] });
    if (path === '/v1/onboarding?channel=OTA') return response({ revision: 0, milestone: 'SCOPE', state: 'EMPTY' });
    if (path.endsWith('/status')) {
      const stopped = sent.some(([path]) => path.endsWith('/stop'));
      return response({ work_id: 'w', status: 'WAITING_EXTERNAL', completion_record: null,
        available_actions: stopped ? [] : ['stop'], stop_requested: stopped });
    }
    sent.push([path, JSON.parse(options.body)]);
    if (path.endsWith('/stop')) return response({ work: { id: 'w', tenant_id: 'A' }, cancelled: [], reconcile: [] });
    return response({ accepted: true });
  });
  await ui.connect(client, 'staff');
  await ui.open({ group: 'notifications', id: 'w' });
  assert.equal(ui.state.data.items[0].status, 'FAILED');
  await ui.open({ group: 'work', id: 'w' });
  for (const [action, body] of [
    ['take-over', { case_id: 'c', reason: '旅客要求' }],
    ['return-to-ai', { case_id: 'c', ai_proposal: {} }],
    ['stop', { reason: '停止後續' }],
  ]) {
    await ui.submit(ui.state.token, action, body);
    assert.deepEqual(sent.at(-1), ['/v1/workbench/works/w/' + action, body]);
    await ui.refresh();
    assert.equal(ui.state.data.completion_record, null);
  }
  assert.equal(ui.state.data.stop_requested, true);
  assert.ok(!ui.state.actions.includes('stop'));
  await ui.open({ group: 'onboarding', query: { channel: 'OTA' } });
  assert.equal(ui.state.phase, 'EMPTY');
  const body = { action: 'START', channel: 'OTA', expected_revision: 0, args: { services: ['hotel'], work: ['faq'] } };
  await ui.submit(ui.state.token, 'onboard', body);
  assert.deepEqual(sent.at(-1), ['/v1/onboarding/commands', body]);
});

test('受管與離線登入從相同導入路徑讀取現行渠道版本，過期或跨渠道表單不送出', async () => {
  for (const capabilities of [merchant.capabilities, [...merchant.capabilities, 'journeys:offline']]) {
    const ui = new Interaction();
    const calls = [];
    const client = application(async (path, options) => {
      if (path === '/v1/context') return response({ ...merchant, capabilities });
      calls.push({ path, method: options.method, body: options.body && JSON.parse(options.body) });
      return response({ revision: calls.length === 1 ? 3 : 4, channel: 'DIRECT', milestone: 'SCOPE' });
    });
    await ui.connect(client, 'staff');
    await ui.open({ group: 'onboarding' });
    assert.equal(ui.state.phase, 'READY');
    assert.equal(ui.state.version, '3');
    assert.deepEqual(ui.state.actions, ['onboard']);
    const body = { action: 'ADVANCE', channel: 'DIRECT', expected_revision: 3 };
    for (const change of [{ expected_revision: 2 }, { channel: 'OTA' }]) {
      await assert.rejects(ui.submit(ui.state.token, 'onboard', { ...body, ...change }), { code: 'STALE_FORM' });
    }
    await ui.submit(ui.state.token, 'onboard', body);
    assert.equal(ui.state.phase, 'RECEIVED');
    await ui.refresh();
    assert.equal(ui.state.version, '4');
    const get = { path: '/v1/onboarding?channel=DIRECT', method: 'GET', body: undefined };
    assert.deepEqual(calls, [get, { path: '/v1/onboarding/commands', method: 'POST', body }, get]);
  }
});

test('導入服務未組裝時顯示原因且不開放寫入，登入失效、拒絕和伺服器錯誤各自呈現', async () => {
  for (const [status, phase] of [[422, 'UNAVAILABLE'], [401, 'EXPIRED'], [403, 'DENIED'], [503, 'ERROR']]) {
    const calls = [];
    const ui = new Interaction();
    await ui.connect(application(async (path, options) => {
      if (path === '/v1/context') return response(merchant);
      calls.push([path, options.method]);
      return { ok: false, status, json: async () => ({ code: 'CAPABILITY_UNAVAILABLE', detail: '尚未組裝導入服務' }) };
    }), 'staff');
    await ui.open({ group: 'onboarding', query: { channel: 'OTA & CRM' } });
    assert.equal(ui.state.phase, phase);
    assert.deepEqual(ui.state.actions, []);
    if (status === 422) assert.equal(ui.state.data.detail, '尚未組裝導入服務');
    await assert.rejects(ui.submit(ui.state.token, 'onboard', {}), { code: 'STALE_FORM' });
    assert.deepEqual(calls, [['/v1/onboarding?channel=OTA%20%26%20CRM', 'GET']]);
  }
});

test('導入使用現有商家範圍，唯讀無命令，未授權不讀資料，缺版本或渠道不符不得寫入', async () => {
  for (const [context, data, phase] of [
    [{ ...merchant, capabilities: ['workbench:read'] }, { revision: 0, state: 'EMPTY' }, 'EMPTY'],
    [{ ...merchant, capabilities: ['workbench:write'] }, {}, 'DENIED'],
    [{ ...merchant, subject_kind: 'PARTNER' }, {}, 'DENIED'],
    [merchant, {}, 'ERROR'], [merchant, { revision: -1 }, 'ERROR'],
    [merchant, { revision: 1, channel: 'OTA' }, 'ERROR'],
  ]) {
    const ui = new Interaction();
    const calls = [];
    await ui.connect(application(async path => {
      if (path === '/v1/context') return response(context);
      calls.push(path);
      return response(data);
    }), 'staff');
    await ui.open({ group: 'onboarding' });
    assert.equal(ui.state.phase, phase);
    assert.deepEqual(ui.state.actions, []);
    assert.deepEqual(calls, phase === 'DENIED' ? [] : ['/v1/onboarding?channel=DIRECT']);
  }
});

test('切店未取得目標範圍時重新驗證原店，成功才載入新店總覽', async () => {
  const ui = new Interaction();
  const shops = tenant_id => api({ conversation, home: {
    read: async () => view({ items: [tenant_id] }, []),
  } }, { ...merchant, tenant_id });
  await ui.connect(shops('A'), 'staff');
  await ui.open(route);
  ui.edit(ui.state.token, 'note', { message: '內部' });
  await ui.switchStore(shops('C'), 'B');
  assert.equal(ui.state.context.tenant_id, 'A');
  assert.equal(ui.state.switchError, 'STORE_MISMATCH');
  assert.equal(ui.draft('note').message, '內部');
  await ui.switchStore(shops('B'), 'B');
  assert.equal(ui.state.context.tenant_id, 'B');
  assert.deepEqual(ui.state.data.items, ['B']);
  assert.throws(() => ui.back());
  await ui.open(route);
  assert.equal(ui.draft('note'), undefined);
});

test('切換尚未完成就登出，不得再恢復店家', async () => {
  const ui = new Interaction();
  await ui.connect(api({}), 'staff');
  const waiting = deferred();
  const request = ui.switchStore({ context: () => waiting.promise }, 'B');
  assert.equal(ui.state.context, undefined);
  waiting.reject({ status: 403 });
  ui.logout();
  await request;
  assert.equal(ui.state.phase, 'SIGNED_OUT');
});

test('J-09 四分項改版後，舊同意及竄改版本皆不得送出，等待通知不結案', async () => {
  const ui = new Interaction();
  const sent = [];
  const items = [
    { service: '住宿', price: 10400, state: '已確認' },
    { service: '交通', price: 3600, state: '詢價' },
    { service: '體驗', price: 3200, state: '已確認' },
    { service: '票券', price: 1400, state: '已確認' },
  ];
  let current = view({ quote: 'v2', total: 18600, currency: 'TWD', items }, ['consent'], 'r2');
  await ui.connect(api({ package: {
    read: async () => current,
    command: async (_, c) => { sent.push(c); return { accepted: true }; },
  } }), 'agent');
  await ui.open({ group: 'package', id: 'bundle' });
  const old = ui.state;
  ui.edit(old.token, 'consent', { quote: 'v2' });
  items[1] = { service: '交通', price: 3900, state: '新報價' };
  current = view({ quote: 'v3', total: 18900, currency: 'TWD', items }, ['consent'], 'r3');
  await ui.refresh();
  assert.equal(old.data.items[1].price, 3600);
  assert.equal(ui.state.data.items[1].price, 3900);
  assert.equal(ui.draft('consent'), undefined);
  await assert.rejects(ui.submit(old.token, 'consent', { quote: 'v2' }));
  await assert.rejects(ui.submit(ui.state.token, 'consent', { quote: 'v2' }));
  await ui.submit(ui.state.token, 'consent', { quote: 'v3' });
  assert.deepEqual(sent.map(c => [c.version, c.body.quote]), [['r3', 'v3']]);
  items[1].state = '待供應回覆';
  current = { ...view({ items, notification: '未送達', completed: false }, ['followUp'], 'r4'), view_state: 'PARTIAL' };
  await ui.refresh();
  assert.deepEqual(ui.state.data.items, items);
  assert.equal(ui.state.data.completed, false);
  assert.deepEqual(ui.state.actions, ['followUp']);
});

test('無動作版本的投影不接受寫入，未接通的能力不顯示成功', async () => {
  const ui = new Interaction();
  await ui.connect(api({ conversation: { read: async () => ({ data: {}, actions: ['reply'] }) } }), 'staff');
  await ui.open(route);
  assert.equal(ui.state.error.code, 'MISSING_VERSION');
  await ui.open({ group: 'settings' });
  assert.equal(ui.state.error.code, 'CAPABILITY_UNAVAILABLE');
  assert.deepEqual(ui.state.actions, []);
});

test('切店找不到本人、登入過期或無法查回原店讀權時不恢復舊頁', async () => {
  const team = (tenant_id = 'A') => api({ conversation, home: {
    read: async () => view({ items: [tenant_id] }, []),
  } }, { ...merchant, tenant_id });
  for (const [first, fallback, expected] of [
    [response({ ...merchant, actor_id: undefined, tenant_id: 'B' }), undefined, 'DENIED'],
    [response({ ...merchant, tenant_id: 'B', subject_kind: 'PARTNER' }), undefined, 'DENIED'],
    [response({}, 401), undefined, 'EXPIRED'],
    [response({}, 403), undefined, 'DENIED'],
    [response(merchant), response({ ...merchant, capabilities: [] }), 'DENIED'],
    [response(merchant), response({}, 503), 'DENIED'],
  ]) {
    const ui = new Interaction();
    const reads = [response(merchant), first, ...(fallback ? [fallback] : [])];
    const expectedCount = reads.length;
    let count = 0;
    const managed = application(async path => {
      ++count;
      assert.equal(path, '/v1/context');
      return reads.shift();
    });
    await ui.connect(team(), 'staff');
    await ui.open(route);
    const draft = { message: '只供本人續填' };
    ui.edit(ui.state.token, 'reply', draft);
    await ui.connect(managed, 'staff');
    await ui.switchStore(managed, 'B');
    assert.equal(count, expectedCount);
    assert.equal(ui.state.phase, expected);
    assert.equal(ui.state.context, undefined);
    assert.equal(ui.state.route, undefined);
    assert.deepEqual(ui.state.actions, []);
    assert.deepEqual(reads, []);
    assert.throws(() => ui.draft('reply'), { code: 'STALE_FORM' });
    await ui.connect(team(), 'staff');
    await ui.open(route);
    assert.deepEqual(ui.draft('reply'), expected === 'EXPIRED' ? draft : undefined);
  }
});

const managedA = { ...merchant, login_ref: 'f'.repeat(32), store_label: '海行', store_snapshot: 'a'.repeat(64),
  store_choices: [{ tenant_id: 'B', label: '山海', selection_id: 'b'.repeat(32) }] };
const managedB = { ...managedA, tenant_id: 'B', store_label: '山海', store_snapshot: 'b'.repeat(64), store_choices: [] };

test('受管選店拒絕換人、換登入、快照未變、逾時後僅見舊店和未授權目的店', async () => {
  for (const [post, reread] of [
    [response({ ...managedB, actor_id: 'stranger' })],
    [response({ ...managedB, login_ref: 'c'.repeat(32) })],
    [response({ ...managedB, store_snapshot: managedA.store_snapshot })],
    [response({ ...managedB, tenant_id: 'C' })],
    [response({ ...managedB, capabilities: [] })],
    [response({}, 409), response({ ...managedA, login_ref: 'e'.repeat(32) })],
    [response({}, 409), response({ ...managedA, store_snapshot: 'e'.repeat(64) })],
    [response({}, 503), response(managedA)],
    [response({}, 503), response({ ...managedB, login_ref: 'c'.repeat(32) })],
    [response({}, 503), response({}, 503)],
  ]) {
    const ui = new Interaction();
    const replies = [response(managedA), post, reread];
    const calls = [];
    const managed = application(async (path, options) => {
      calls.push([path, options.method, options.signal instanceof AbortSignal]);
      return replies.shift();
    });
    await ui.connect(managed, 'staff');
    await assert.rejects(ui.switchStore(managed, 'B'), { code: 'INVALID_STORE' });
    await ui.switchStore(managed, managedA.store_choices[0].selection_id);
    assert.equal(ui.state.phase, 'DENIED');
    assert.equal(ui.state.context, undefined);
    assert.deepEqual(calls, (reread ? ['GET', 'POST', 'GET'] : ['GET', 'POST']).map(method => ['/v1/context', method, true]));
  }
});

test('受管選店拒絕重複或格式不符的目錄，所有讀寫都用發起畫面的快照', async () => {
  const [row] = managedA.store_choices;
  for (const choices of [[row, row], [{ ...row, tenant_id: 'A' }], [{ ...row, selection_id: 'B' }],
    [{ ...row, permission: 'admin' }], [row, { ...row, tenant_id: 'C' }]]) {
    const ui = new Interaction();
    await ui.connect(application(async path => {
      assert.equal(path, '/v1/context');
      return response({ ...managedA, store_choices: choices });
    }), 'staff');
    assert.equal(ui.state.phase, 'DENIED');
  }
  const requests = [];
  const managed = application(async (path, options) => {
    requests.push([path, options.headers['X-Store-Snapshot']]);
    return response(path.endsWith('home') ? { items: [] } : { accepted: true });
  });
  await managed.read(managedB, { group: 'home' });
  await managed.command(managedA, { group: 'thread', id: 'case' },
    { action: 'reply', body: { expected_epoch: 1, causation_id: 'm1', text: '原回覆' }, key: 'original-key' });
  assert.deepEqual(requests, [['/v1/workbench/home', managedB.store_snapshot],
    ['/v1/threads/case/reply', managedA.store_snapshot]]);
});

test('受管選店回應晚於登出及再次登入，不能載入舊目的店', async () => {
  const team = tenant_id => api({ conversation, home: {
    read: async () => view({ items: [tenant_id] }, []),
  } }, { ...merchant, tenant_id });
  const ui = new Interaction();
  const pending = deferred();
  const paths = [];
  const managed = application(async (path, options) => {
    paths.push([path, options.method]);
    return options.method === 'POST' ? pending.promise : response(managedA);
  });
  await ui.connect(managed, 'staff');
  const switching = ui.switchStore(managed, managedA.store_choices[0].selection_id);
  ui.logout();
  await ui.connect(team('C'), 'staff');
  const current = ui.state;
  pending.resolve(response(managedB));
  await switching;
  assert.deepEqual(ui.state, current);
  assert.deepEqual(paths, [['/v1/context', 'GET'], ['/v1/context', 'POST']]);
});
