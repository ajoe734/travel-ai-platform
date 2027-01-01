import test from 'node:test';
import assert from 'node:assert/strict';
import { application } from '../../clients/full_v1/application.mjs';
import { validate, groups } from '../../clients/full_v1/forms.mjs';
import { Interaction } from '../../clients/full_v1/interaction.mjs';
import { mount } from '../../clients/full_v1/thread-workbench.mjs';
import { documentFixture, documentRef, versionedDocument, sourceReceipt, environment, onboardingFixture, reportFixture, improvementFixture } from './workbench_dom.mjs';

const merchant = { tenant_id: 'A', actor_id: 'staff-1', subject_kind: 'MERCHANT_USER', capabilities: ['workbench:read', 'workbench:write'] };
const traveler = { tenant_id: 'A', subject_kind: 'TRAVELER', capabilities: ['traveler:work:read'] };
const response = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
const client = (serve, context = merchant) => application(async (path, options) =>
  path === '/v1/context' ? response(context) : serve(path, options));
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};
const card = {
  id: 'review', work_id: 'd', status: 'PENDING', can_decide: true, revision: 2,
  payload_hash: 'v2', nonce: 'review-2', expires_at: '2099-01-01T00:00:00Z', amount: '18900', currency: 'TWD',
  reason: '交通新價超出本案授權，需旅客重新同意',
  evidence_summary: '車行報價 v3，TWD 18,600 → 18,900（增加 300）',
  impact: '等待旅客同意後才能派送',
  options: [{ option_id: 'new', description: '依新價詢問旅客' }, { option_id: 'hold', description: '暫緩' }],
};
const review = '/v1/bookings/d/challenge';
const route = { group: 'thread', id: 'case' };
const reply = text => ({ text, causation_id: 'inbound', expected_epoch: 4 });
const timeline = (tenant_id = 'A', id = route.id) => ({
  header: { tenant_id, thread: { tenant_id, id }, revision: 5, ownership: {
    state: 'HUMAN_ACTIVE', lease_active: true, owner: { id: 'staff-1', tenant_id }, owner_epoch: 4,
  } }, events: [], sessions: [],
});
const homeWork = tenant_id => ({ tenant_id, work_id: 'work-' + tenant_id, status: 'RUNNING', objective: '核對發車時間' });
const team = (tenant = 'A', send = () => assert.fail('沒有預期的請求')) => client((path, options) => {
  if (path === '/v1/workbench/home') return response({ items: [homeWork(tenant)] });
  if (path.endsWith('/timeline')) return response(timeline(tenant, path.split('/').at(-2)));
  return send(path, options);
}, { ...merchant, tenant_id: tenant });

const futureAt = '2099-06-01T00:00:00Z';
const pastAt = '2026-01-01T00:00:00Z';
const journeyId = '11111111-1111-4111-8111-111111111111';
const complaintId = '22222222-2222-4222-8222-222222222222';
const orderId = '33333333-3333-4333-8333-333333333333';
const refundId = '44444444-4444-4444-8444-444444444444';
const hash64 = 'a'.repeat(64);
const singleQuote = (overrides = {}) => ({
  kind: 'lodging', product_id: 'room-1', party_size: 2, units: 1,
  unit_price_minor_units: '5200', total_amount_minor_units: '10400',
  currency: 'TWD', currency_scale_ref: 'iso4217-TWD', terms: { cancel: 'free' },
  expires_at: futureAt, sources: {
    price: { observed_at: pastAt, expires_at: futureAt },
    inventory: { observed_at: pastAt, expires_at: futureAt },
  }, ...overrides,
});
const agencyQuote = (revision, amount, status = 'REQUESTED', supply_label = '部分確認') => ({
  kind: 'agency', revision, expires_at: futureAt, supply_label,
  totals_minor: { TWD: String(15000 + Number(amount)) },
  delta_minor: { TWD: revision > 2 ? '300' : '0' },
  lines: {
    hotel: { kind: 'lodging', status: 'CONFIRMED', amount: '10400', currency: 'TWD',
      currency_scale_ref: 'iso4217-TWD', units: 1, party_size: 2, expires_at: futureAt,
      sources: { price: { observed_at: pastAt, expires_at: futureAt }, inventory: { observed_at: pastAt, expires_at: futureAt } } },
    transfer: { kind: 'transport', status, amount, currency: 'TWD',
      currency_scale_ref: 'iso4217-TWD', units: 1, party_size: 2, expires_at: futureAt,
      sources: { price: { observed_at: pastAt, expires_at: futureAt }, inventory: { observed_at: pastAt, expires_at: futureAt } } },
    activity: { kind: 'activity', status: 'CONFIRMED', amount: '3200', currency: 'TWD',
      currency_scale_ref: 'iso4217-TWD', units: 1, party_size: 2, expires_at: futureAt,
      sources: { price: { observed_at: pastAt, expires_at: futureAt }, inventory: { observed_at: pastAt, expires_at: futureAt } } },
    ticket: { kind: 'ticket', status: 'CONFIRMED', amount: '1400', currency: 'TWD',
      currency_scale_ref: 'iso4217-TWD', units: 1, party_size: 2, expires_at: futureAt,
      sources: { price: { observed_at: pastAt, expires_at: futureAt }, inventory: { observed_at: pastAt, expires_at: futureAt } } },
  },
});
const travelerContactContext = { ...traveler, capabilities: [
  'traveler:work:read', 'traveler:contact:read', 'traveler:contact:message',
  'traveler:contact:human', 'traveler:complaint:read', 'traveler:complaint:reopen',
  'traveler:booking:confirm', 'traveler:refund:confirm',
] };
const refundPreviewData = (consent_status = 'PENDING') => ({
  id: refundId, order_id: orderId, revision: 2, payload_hash: hash64,
  amount: 5000, fee: 0, currency: 'TWD', currency_scale_ref: 'iso4217-TWD',
  route: 'original', expires_at: futureAt, consent_status,
});
const travelerComplaint = (status = 'RESOLVED', revision = 3, available_actions = ['reopen']) => ({
  id: complaintId, order_id: orderId, revision, status, channel: 'WEB',
  remedies: [], unresolved_items: ['原票送達查核'],
  ...(status === 'RESOLVED' ? { reopen_due_at: futureAt } : {}),
  available_actions,
});
const merchantComplaint = (status = 'OPEN', revision = 2, available_actions = ['follow-up']) => ({
  tenant_id: 'A', work_id: journeyId, id: complaintId, order_id: orderId, revision, status, channel: 'WEB',
  remedies: [], unresolved_items: ['雨備場次'], follow_up_due_at: futureAt, available_actions,
});

// 外部回覆分開提供，改走現行 thread／work／traveler／travelerWork／decision 正式路徑。
const formalJourneys = [
  {
    name: 'J-02 旅客詢問', context: travelerContactContext,
    route: { group: 'travelerWork', id: journeyId }, action: 'ask', body: { message: '確認接送時間' },
    readPath: '/v1/traveler/works/' + journeyId, postPath: '/v1/traveler/works/' + journeyId + '/ask',
    before: () => ({ work_id: journeyId, status: 'RUNNING', contact: { channel: 'WEB', status: 'AI_ACTIVE', owner_epoch: 1,
      events: [], receipts: [], available_actions: ['ask'] } }),
    after: key => ({ work_id: journeyId, status: 'RUNNING', contact: { channel: 'WEB', status: 'AI_ACTIVE', owner_epoch: 1,
      events: [{ event_id: key, sequence: 1, event_type: 'INBOUND_MESSAGE', channel_type: 'WEB', occurred_at: pastAt, content_available: true }],
      receipts: [], available_actions: ['ask'] } }),
    receipt: key => ({ work_id: journeyId, event_id: key, action: 'ask', outcome: 'CREATED', channel: 'WEB' }),
  },
  {
    name: 'J-03 旅客更正需求', context: travelerContactContext,
    route: { group: 'travelerWork', id: journeyId }, action: 'correct', body: { correction: '改週日入住' },
    readPath: '/v1/traveler/works/' + journeyId, postPath: '/v1/traveler/works/' + journeyId + '/correct',
    before: () => ({ work_id: journeyId, status: 'RUNNING', contact: { channel: 'WEB', status: 'AI_ACTIVE', owner_epoch: 1,
      events: [], receipts: [], available_actions: ['correct'] } }),
    after: key => ({ work_id: journeyId, status: 'RUNNING', contact: { channel: 'WEB', status: 'AI_ACTIVE', owner_epoch: 1,
      events: [{ event_id: key, sequence: 1, event_type: 'INBOUND_MESSAGE', channel_type: 'WEB', occurred_at: pastAt, content_available: true }],
      receipts: [], available_actions: ['correct'] } }),
    receipt: key => ({ work_id: journeyId, event_id: key, action: 'correct', outcome: 'CREATED', channel: 'WEB' }),
  },
  {
    name: 'J-04 旅客要求真人接手', context: travelerContactContext,
    route: { group: 'travelerWork', id: journeyId }, action: 'human', body: { expected_epoch: 2 },
    readPath: '/v1/traveler/works/' + journeyId, postPath: '/v1/traveler/works/' + journeyId + '/human',
    before: () => ({ work_id: journeyId, status: 'RUNNING', contact: { channel: 'WEB', status: 'AI_ACTIVE', owner_epoch: 2, available_actions: ['human'] } }),
    after: () => ({ work_id: journeyId, status: 'RUNNING', contact: { channel: 'WEB', status: 'HUMAN_REQUESTED', owner_epoch: 3, available_actions: [] } }),
    receipt: () => ({ work_id: journeyId, status: 'HUMAN_REQUESTED', owner_epoch: 3 }),
  },
  {
    name: 'J-05 旅客確認單項訂位', context: travelerContactContext, nonce: 'n-j05',
    route: { group: 'traveler', id: journeyId, orderId }, action: 'accept', body: { quote: 'q-j05' },
    readPath: '/v1/bookings/' + journeyId + '/challenge', postPath: '/v1/bookings/' + journeyId + '/confirm',
    before: () => ({ id: 'dec-j05', work_id: journeyId, revision: 1, payload_hash: hash64, nonce: 'n-j05',
      quote_id: 'q-j05', consent_status: 'PENDING', expires_at: futureAt, quote: singleQuote() }),
    after: () => ({ id: 'dec-j05', work_id: journeyId, revision: 2, payload_hash: hash64,
      quote_id: 'q-j05', consent_status: 'ACCEPTED', expires_at: futureAt, quote: singleQuote(),
      available_actions: ['payment-handoff', 'payment-return'] }),
    afterActions: ['payment-handoff', 'payment-return'],
    receipt: () => ({ work_id: journeyId, consent_status: 'ACCEPTED', status: 'WAITING_DECISION' }),
  },
  {
    name: 'J-06 商家決策核准', context: merchant, nonce: 'review-2',
    route: { group: 'decision', id: 'd' }, action: 'choose', body: { option_id: 'new' },
    readPath: review, postPath: '/v1/bookings/d/approve',
    before: () => card,
    after: () => ({ ...card, status: 'DECIDED', can_decide: false, nonce: undefined }),
    afterActions: [],
    receipt: () => ({ status: 'RUNNING' }),
  },
  {
    name: 'J-07 商家客訴跟催', context: merchant,
    route: { group: 'work', id: journeyId }, action: 'follow-up',
    body: { operation: 'FOLLOW_UP', complaint_id: complaintId, order_id: orderId, expected_revision: 2,
      expected_due_at: futureAt, unresolved_items: ['雨備場次'], waiting_for_customer: false },
    readPath: '/v1/workbench/works/' + journeyId + '/status', postPath: '/v1/journeys/' + journeyId + '/complain',
    before: () => ({ work_id: journeyId, work_type: 'BOOKING', order_ref: orderId, status: 'RUNNING', complaints: [merchantComplaint()] }),
    after: () => ({ work_id: journeyId, work_type: 'BOOKING', order_ref: orderId, status: 'RUNNING',
      complaints: [merchantComplaint('RESOLVING', 3, ['follow-up'])] }),
    receipt: () => ({ complaint_id: complaintId, revision: 3, status: 'RESOLVING' }),
  },
  {
    name: 'J-08 旅客客訴重開', context: travelerContactContext,
    route: { group: 'travelerWork', id: journeyId }, action: 'reopen',
    body: { operation: 'REOPEN', complaint_id: complaintId, expected_revision: 3, expected_due_at: futureAt,
      reason: '仍未收到原票', evidence: '信箱查無收據', unresolved_items: ['原票送達查核'] },
    readPath: '/v1/traveler/works/' + journeyId, postPath: '/v1/journeys/' + journeyId + '/complain',
    maskedBody: true,
    before: () => ({ work_id: journeyId, order_ref: orderId, status: 'COMPLETED',
      order: { status: 'CONFIRMED', payment_status: 'CAPTURED', supplier_booking_status: 'CONFIRMED', refunds: [] },
      complaint: travelerComplaint() }),
    after: () => ({ work_id: journeyId, order_ref: orderId, status: 'COMPLETED',
      order: { status: 'CONFIRMED', payment_status: 'CAPTURED', supplier_booking_status: 'CONFIRMED', refunds: [] },
      complaint: travelerComplaint('REOPENED', 4, []) }),
    receipt: () => ({ complaint_id: complaintId, revision: 4, status: 'REOPENED' }),
  },
  {
    name: 'J-09 旅客確認組合報價', context: travelerContactContext, nonce: 'n-j09',
    route: { group: 'traveler', id: journeyId }, action: 'accept', body: { quote: 'pkg-v3' },
    readPath: '/v1/bookings/' + journeyId + '/challenge', postPath: '/v1/bookings/' + journeyId + '/confirm',
    before: () => ({ id: 'dec-j09', work_id: journeyId, revision: 3, payload_hash: hash64, nonce: 'n-j09',
      quote_id: 'pkg-v3', consent_status: 'PENDING', expires_at: futureAt, quote: agencyQuote(3, '3900') }),
    after: () => ({ id: 'dec-j09', work_id: journeyId, revision: 4, payload_hash: hash64,
      quote_id: 'pkg-v3', consent_status: 'ACCEPTED', expires_at: futureAt, quote: agencyQuote(3, '3900') }),
    afterActions: [],
    receipt: () => ({ work_id: journeyId, consent_status: 'ACCEPTED', status: 'WAITING_SUPPLY' }),
  },
  {
    name: 'J-10 旅客確認原路退款試算', context: travelerContactContext, nonce: 'n-j10',
    route: { group: 'traveler', id: refundId, workId: journeyId, orderId, query: { purpose: 'refund' }, preview: refundPreviewData('PENDING') },
    action: 'accept', body: { quote: refundId },
    readPath: '/v1/refunds/' + refundId + '/challenge', postPath: '/v1/refunds/' + refundId + '/confirm',
    before: () => ({ ...refundPreviewData('PENDING'), nonce: 'n-j10' }),
    after: () => refundPreviewData('ACCEPTED'),
    afterRejects: 'STALE_PREVIEW',
    receipt: () => ({ preview_id: refundId, status: 'ACCEPTED' }),
  },
  {
    name: 'J-11 商家停止工作', context: merchant,
    route: { group: 'work', id: journeyId }, action: 'stop', body: { reason: '停止未發布部分' },
    readPath: '/v1/workbench/works/' + journeyId + '/status', postPath: '/v1/workbench/works/' + journeyId + '/stop',
    before: () => ({ work_id: journeyId, status: 'WAITING_EXTERNAL', stop_requested: false, available_actions: ['stop'] }),
    after: () => ({ work_id: journeyId, status: 'WAITING_EXTERNAL', stop_requested: true, available_actions: [] }),
    receipt: () => ({ work: { id: journeyId, tenant_id: 'A' }, cancelled: [], reconcile: [] }),
  },
  {
    name: 'J-15 商家工作接手', context: merchant,
    route: { group: 'work', id: journeyId }, action: 'take-over', body: { case_id: 'case-1', reason: '人工核對' },
    readPath: '/v1/workbench/works/' + journeyId + '/status', postPath: '/v1/workbench/works/' + journeyId + '/take-over',
    before: () => ({ work_id: journeyId, status: 'RUNNING', owner: { actor_kind: 'AI' } }),
    after: () => ({ work_id: journeyId, status: 'RUNNING', owner: { actor_kind: 'EMPLOYEE' } }),
    receipt: () => ({ owner_revision: 1 }),
  },
];

for (const j of formalJourneys) {
  for (const lost of [false, true]) test(j.name + (lost ? ' 例外 503' : ' 正常'), async () => {
    const ui = new Interaction();
    const sent = [];
    const receipt = deferred();
    let current = j.before();
    await ui.connect(client((path, options = {}) => {
      if (path === j.readPath) return response(current);
      assert.equal(path, j.postPath);
      sent.push(options);
      return receipt.promise;
    }, j.context), 'actor');
    await ui.open(j.route);
    const { token } = ui.state;
    const post = ui.submit(token, j.action, j.body);
    assert.equal(ui.state.phase, 'SUBMITTING');
    await assert.rejects(ui.submit(token, j.action, j.body));
    assert.equal(sent.length, 1);
    assert.equal(sent[0].method, 'POST');
    const key = sent[0].headers['Idempotency-Key'];
    assert.ok(key);
    if (j.nonce) assert.equal(sent[0].headers['X-Approval-Nonce'], j.nonce);
    if (lost) {
      receipt.resolve(response({ code: 'UNAVAILABLE' }, 503));
      await post;
      assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
      assert.equal(ui.state.pending.key, key);
      if (j.maskedBody) assert.equal(ui.state.pending.body, undefined);
      await ui.refresh();
      if (j.action === 'choose') assert.equal(ui.state.pending, undefined);
      else assert.equal(ui.state.pending?.key, key);
      await assert.rejects(ui.submit(token, j.action, j.body));
      assert.equal(sent.length, 1);
      return;
    }
    receipt.resolve(response(j.receipt(key)));
    await post;
    assert.equal(ui.state.phase, 'RECEIVED');
    assert.equal(ui.state.data, undefined);
    current = j.after(key);
    await ui.refresh();
    if (j.afterRejects) assert.equal(ui.state.error?.code, j.afterRejects);
    else if (j.afterActions) assert.deepEqual(ui.state.actions, j.afterActions);
    await assert.rejects(ui.submit(token, j.action, j.body));
    assert.equal(sent.length, 1);
  });
}

for (const status of [200, 409, 503]) test('J-15 Thread 回覆版本綁定，HTTP ' + status, async () => {
  const ui = new Interaction();
  const sent = [];
  const receipt = deferred();
  await ui.connect(team('A', (path, options) => {
    assert.equal(path, '/v1/threads/case/reply');
    sent.push(options);
    return receipt.promise;
  }), 'staff');
  await ui.open(route);
  const { token } = ui.state;
  const body = reply('核對發車時間');
  const post = ui.submit(token, 'reply', body);
  assert.equal(ui.state.phase, 'SUBMITTING');
  await assert.rejects(ui.submit(token, 'reply', body));
  assert.equal(sent.length, 1);
  assert.equal(sent[0].method, 'POST');
  assert.deepEqual(JSON.parse(sent[0].body), body);
  const key = sent[0].headers['Idempotency-Key'];
  assert.ok(key);
  receipt.resolve(response(status === 200 ? { accepted: true } : { code: 'OWNER_CHANGED' }, status));
  await post;
  assert.equal(ui.state.phase, ({ 200: 'RECEIVED', 409: 'ERROR', 503: 'CHECK_ORIGINAL' })[status]);
  await ui.refresh();
  if (status === 503) {
    assert.equal(ui.state.pending.key, key);
    assert.deepEqual(ui.state.actions, []);
  }
  await assert.rejects(ui.submit(token, 'reply', body));
  assert.equal(sent.length, 1);
});

test('切店、帳號、對話及登出各自隔離，舊表單與晚到結果失效', async () => {
  const ui = new Interaction();
  const first = team();
  await ui.connect(first, 'staff');
  await ui.open(route);
  const { token } = ui.state;
  ui.edit(token, 'reply', reply('草稿'));
  assert.equal(ui.draft('release'), undefined);
  await ui.open({ ...route, id: 'other' });
  assert.equal(ui.draft('reply'), undefined);
  for (const [tenant_id, owner] of [['A', 'other'], ['B', 'staff']]) {
    await ui.connect(team(tenant_id), owner);
    await ui.open(route);
    assert.equal(ui.draft('reply'), undefined);
    assert.throws(() => ui.edit(token, 'reply', reply('過期')));
  }
  const result = deferred();
  await ui.connect(client(() => result.promise), 'staff');
  const old = ui.open(route);
  assert.equal(ui.state.phase, 'LOADING');
  await ui.connect(first, 'staff');
  await ui.open(route);
  result.resolve(response({}, 403));
  await old;
  assert.equal(ui.draft('reply').text, '草稿');
  ui.logout();
  await ui.connect(first, 'staff');
  await ui.open(route);
  assert.equal(ui.draft('reply'), undefined);
});

test('搜尋保留篩選位置，鍵盤返回觸發點或備援，晚到資料不搶焦', async () => {
  for (const removed of [true, false]) {
    const ui = new Interaction();
    const late = deferred();
    const search = { group: 'search', query: { q: '客訴', limit: '5', cursor: 'next/1' } };
    const focus = { trigger: 'open-work-d', entry: 'title', fallback: 'works-heading' };
    const ids = ['a', 'b', 'c', 'd'];
    const notification = { notification_id: crypto.randomUUID(), slot: 'CHANGE', required: false,
      status: 'ACCEPTED', read: false, attempts: {}, receipts: {}, next_action: 'WAIT',
      attention: { state: 'UNREAD', until: null, version: 'a'.repeat(64), available_actions: ['mark-read'] } };
    let noticeReads = 0;
    await ui.connect(client((path, options) => {
      if (path === review) return response(card);
      assert.equal(options.method, 'GET');
      if (path === '/v1/works/w/notifications') return late.promise;
      if (path === '/v1/works/d/notifications') {
        noticeReads++;
        return response({ work_id: 'd', items: [notification] });
      }
      if (path === '/v1/links/work/d?source=notification') {
        return response({ source: 'notification', work: { work_id: 'd', status: 'RUNNING' } });
      }
      assert.equal(path, '/v1/search?' + new URLSearchParams(search.query));
      return response({ items: ids.map(work_id => ({ work_id, tenant_id: 'A', work_type: 'BOOKING',
        objective: '客訴跟進', status: 'WAITING_INPUT', matched_by: ['q'] })) });
    }), 'staff');
    await ui.open(search);
    assert.equal(ui.state.data.items[3].work_id, 'd');
    await ui.open({ group: 'decision', id: 'd' }, focus);
    assert.equal(ui.state.focus, 'title');
    assert.equal(ui.state.data.reason, card.reason);
    assert.equal(ui.state.data.nonce, undefined);
    if (removed) ids.pop();
    await ui.back(() => !removed);
    assert.equal(ui.state.focus, removed ? 'works-heading' : 'open-work-d');
    assert.equal(ui.state.data.items.findIndex(row => row.work_id === 'd'), removed ? -1 : 3);
    assert.deepEqual(ui.state.route.query, search.query);
    await ui.open({ group: 'notifications', id: 'd' });
    assert.equal(ui.state.data.items[0].attention.state, 'UNREAD');
    await ui.open({ group: 'link', id: 'd', query: { source: 'notification' } });
    assert.equal(ui.state.route.group, 'work');
    await ui.back();
    assert.equal(noticeReads, 2);
    assert.equal(ui.state.data.items[0].attention.state, 'UNREAD');
    assert.equal(ui.state.data.items[0].read, false);
    await ui.back();
    assert.deepEqual(ui.state.route, search);
    const request = ui.open({ group: 'notifications', id: 'w' }, focus);
    await ui.back();
    const returned = ui.state;
    late.resolve(response({ work_id: 'w', items: [] }));
    await request;
    assert.deepEqual(ui.state, returned);
  }
});

test('登入失效、撤權及唯讀身分都不得重用決策', async () => {
  for (const status of [401, 403]) {
    const ui = new Interaction();
    const sent = [];
    const serve = (path, options) => {
      if (path === review) return response(card);
      sent.push([path, options.headers['X-Approval-Nonce'], JSON.parse(options.body)]);
      return response({}, status);
    };
    await ui.connect(client(serve), 'staff');
    await ui.open({ group: 'decision', id: 'd' });
    const token = ui.state.token;
    await ui.submit(token, 'choose', { option_id: 'hold' });
    assert.deepEqual(sent, [['/v1/bookings/d/approve', card.nonce,
      { id: card.id, revision: 2, payload_hash: 'v2', option: 'hold' }]]);
    assert.equal(ui.state.phase, status === 401 ? 'EXPIRED' : 'DENIED');
    assert.equal(ui.state.data, undefined);
    assert.equal(ui.state.context, undefined);
    await ui.connect(client(serve, { ...merchant, capabilities: ['workbench:read'] }), 'staff');
    await ui.open({ group: 'decision', id: 'd' });
    assert.deepEqual(ui.state.actions, []);
    await assert.rejects(ui.submit(token, 'choose', { option_id: 'new' }));
    assert.equal(sent.length, 1);
  }
});

test('決策更新不沿用舊草稿，相同選項識別也須重選', async () => {
  const ui = new Interaction();
  let current = card;
  await ui.connect(client(path => { assert.equal(path, review); return response(current); }), 'staff');
  await ui.open({ group: 'decision', id: 'd' });
  const { token } = ui.state;
  ui.edit(token, 'choose', { option_id: 'hold' });
  current = { ...card, payload_hash: 'v3', revision: 3, nonce: 'review-3' };
  await ui.refresh();
  await assert.rejects(ui.submit(token, 'choose'));
  assert.equal(ui.draft('choose'), undefined);
});

const reporting = { ...merchant, actor_id: 'staff', available_views: ['metrics'] };
for (const stale of [false, true]) test('J-13 改善交辦' + (stale ? ' 版本失效' : ' 原工作查回'), async () => {
  const ui = new Interaction();
  const report = improvementFixture();
  const { option_id, option_version } = report.plans.options[0];
  const body = { option_id, option_version, objective: '減少旅客詢問接送時間' };
  const work_id = '10000000-0000-4000-8000-000000000001';
  const sent = [];
  await ui.connect(application(async (path, request) => {
    if (path === '/v1/context') return response(reporting);
    if (path === '/v1/metrics') return response(report);
    assert.equal(path, '/v1/metrics/plan');
    sent.push(request);
    if (stale) return response({ code: 'PLAN_CHANGED' }, 409);
    report.improvements.push({ work_id, objective: body.objective, status: 'RUNNING' });
    return response({ work_id, proposal_id: '10000000-0000-4000-8000-000000000002', status: 'RUNNING',
      mode: 'POLICY_AUTHORIZED', decision_id: null, decision_reason: null, replayed: false });
  }), 'staff');
  await ui.open({ group: 'metrics' });
  const { token } = ui.state;
  for (const altered of [{ option_id: 'other' }, { option_version: 'other' }, { objective: '' },
    { objective: '長'.repeat(501) }, { policy_version: 'old' }, { commercial_commitment_change: false }]) {
    await assert.rejects(ui.submit(token, 'plan', { ...body, ...altered }));
  }
  await ui.submit(token, 'plan', body);
  assert.equal(sent.length, 1);
  assert.ok(sent[0].headers['Idempotency-Key']);
  assert.deepEqual(JSON.parse(sent[0].body), body);
  assert.equal(ui.state.phase, stale ? 'ERROR' : 'RECEIVED');
  if (!stale) assert.equal(ui.state.receipt.work_id, work_id);
  await ui.refresh();
  assert.deepEqual(ui.state.data.improvements, report.improvements);
  await assert.rejects(ui.submit(token, 'plan', body));
});

for (const fail of [false, true]) test('J-12 查回經營總覽' + (fail ? ' 來源中斷' : ' 保留成本缺口'), async () => {
  const ui = new Interaction();
  const report = reportFixture();
  if (fail) {
    report.axes.Profit.state = 'SOURCE_FAILED';
    report.axes.Profit.gaps = [{ code: 'SOURCE_FAILED' }];
    report.breakdown.order = null;
  }
  const requests = [];
  await ui.connect(application(async (path, request) => {
    requests.push(path);
    assert.equal(request.method, 'GET');
    return response(path === '/v1/context' ? reporting : report);
  }), 'staff');
  await ui.open({ group: 'metrics' });
  assert.equal(ui.state.phase, 'PARTIAL');
  const data = ui.state.data;
  assert.equal(data.axes.Profit.state, fail ? 'SOURCE_FAILED' : 'PARTIAL');
  assert.equal(data.axes.Profit.observations[0].numerator.value, null);
  assert.equal(data.axes.Operations.observations[0].numerator.value, 0);
  await assert.rejects(ui.submit(ui.state.token, 'improve', { metric: 'Profit', goal: '核對成本' }));
  for (const query of [{ start: report.start }, { end: report.end }, { start: report.end, end: report.start },
    { start: '2026-02-31', end: report.end }, { start: report.start, end: report.end, timezone: 'UTC' }]) {
    await ui.open({ group: 'metrics', query });
    assert.equal(ui.state.error.code, 'UNSUPPORTED_FILTER');
  }
  assert.deepEqual(requests, ['/v1/context', '/v1/metrics']);
});

test('新查詢先完成，舊錯誤與過期回應不能覆蓋。缺資料與零不同', async () => {
  const ui = new Interaction();
  const slow = deferred();
  await ui.connect(application(async path => {
    if (path === '/v1/context') return response(reporting);
    if (path.includes('start=2026-10-01')) return slow.promise;
    if (path.includes('start=2026-11-01')) return response({ code: 'SOURCE_FAILED', trace_id: 't' }, 503);
    return response(reportFixture());
  }), 'staff');
  const period = start => ui.open({ group: 'metrics', query: { start, end: '2027-01-01' } });
  const old = period('2026-10-01');
  await period('2026-12-01');
  slow.resolve(response(reportFixture('2026-10-01')));
  await old;
  assert.equal(ui.state.phase, 'PARTIAL');
  assert.equal(ui.state.data.start, '2026-12-01');
  await period('2026-11-01');
  assert.equal(ui.state.phase, 'ERROR');
  assert.equal(ui.state.data, undefined);
  assert.equal(ui.state.error.trace_id, 't');
});

for (const patch of [{ evidence_summary: '' }, { options: [] }, { revision: undefined }, { nonce: '' },
  { payload_hash: '' }, { work_id: 'other' }]) {
  test('決策不得缺失或換用 ' + Object.keys(patch)[0], async () => {
    const ui = new Interaction();
    await ui.connect(client(path => {
      assert.equal(path, review);
      return response({ ...card, ...patch });
    }), 'staff');
    await ui.open({ group: 'decision', id: 'd' });
    assert.equal(ui.state.phase, 'ERROR');
    assert.deepEqual(ui.state.actions, []);
    await assert.rejects(ui.submit(ui.state.token, 'choose', { option_id: 'new' }));
  });
}

for (const lost of [true, false]) test('J-11 停止後只能先讀回原任務 ' + (lost ? '回應遺失' : '已受理'), async () => {
  const ui = new Interaction();
  const sent = [];
  let stopped = false;
  await ui.connect(client((path, request) => {
    if (path === '/v1/workbench/works/w/status') {
      return response({ work_id: 'w', stop_requested: stopped, status: 'WAITING_EXTERNAL',
        available_actions: stopped ? [] : ['stop'], tasks: [
          { id: 'delayed', operation: 'publication.update', status: 'UNKNOWN' },
        ], view_state: 'PARTIAL', completion_record: null });
    }
    assert.equal(path, '/v1/workbench/works/w/stop');
    sent.push(request.headers['Idempotency-Key']);
    if (lost) throw new Error('中斷');
    return response({ work: { id: 'w', tenant_id: 'A' }, cancelled: [], reconcile: ['delayed'] });
  }), 'staff');
  await ui.open({ group: 'work', id: 'w' });
  const body = { reason: '停掉剩餘排程' };
  const { token } = ui.state;
  await ui.submit(token, 'stop', body);
  assert.equal(ui.state.phase, lost ? 'CHECK_ORIGINAL' : 'RECEIVED');
  await ui.refresh();
  assert.equal(ui.state.pending.key, sent[0]);
  assert.ok(sent[0]);
  await assert.rejects(ui.submit(ui.state.token, 'stop', body));
  stopped = true;
  await ui.refresh();
  assert.equal(ui.state.pending, undefined);
  assert.equal(ui.state.phase, 'PARTIAL');
  assert.equal(ui.state.data.tasks[0].status, 'UNKNOWN');
  assert.equal(ui.state.data.completion_record, null);
  await assert.rejects(ui.submit(token, 'stop', body));
  assert.equal(sent.length, 1);
});

test('舊對話的回覆晚到不覆蓋切店後資料，返回期間不可重送', async () => {
  const ui = new Interaction();
  const late = deferred();
  await ui.connect(team('A', () => late.promise), 'staff');
  await ui.open(route);
  const sent = ui.submit(ui.state.token, 'reply', reply('詢問日期'));
  await ui.refresh();
  assert.ok(!ui.state.actions.includes('reply'));
  await ui.connect(team('B'), 'staff');
  await ui.open(route);
  const next = ui.state;
  late.resolve(response({ accepted: true }));
  await sent;
  assert.deepEqual(ui.state, next);
});

test('已淘汰的舊群組與無用動作皆被拒收且零請求，旅客身分不能借用商家操作', async () => {
  const ui = new Interaction();
  const calls = [];
  const service = application(async path => {
    calls.push(path);
    if (path === '/v1/context') return response(merchant);
    return response({ work_id: 'work', status: 'RUNNING' });
  });
  await ui.connect(service, 'owner');
  const retiredGroups = ['outcomes', 'plan', 'knowledge', 'source', 'relationships',
    'quote', 'package', 'conversation', 'voice', 'aftercare'];
  for (const group of retiredGroups) {
    assert.equal(Object.hasOwn(groups, group), false);
    assert.throws(() => ui.open({ group, id: 'id' }), { code: 'INVALID_ROUTE' });
    await assert.rejects(service.read(merchant, { group, id: 'id' }), { code: 'CAPABILITY_UNAVAILABLE' });
    await assert.rejects(service.command(merchant, { group, id: 'id' }, { action: 'verify', body: {} }),
      { code: 'CAPABILITY_UNAVAILABLE' });
  }
  const deadActions = [
    ['work', 'verify', { operation: 'op-1' }],
    ['work', 'report', { result: 'ok' }],
    ['decision', 'clarify', { message: 'why' }],
    ['decision', 'alternative', { message: 'other' }],
    ['notifications', 'markRead', {}],
    ['thread', 'stop', {}],
  ];
  for (const [group, action, body] of deadActions) {
    assert.equal(Object.hasOwn(groups[group], action), false);
    assert.throws(() => validate(group, action, body), { code: 'INVALID_REQUEST' });
    await assert.rejects(service.command(merchant, { group, id: 'work' }, { action, body }),
      { code: 'CAPABILITY_UNAVAILABLE' });
  }
  assert.deepEqual(calls, ['/v1/context']);
  // 旅客身分不能借用商家會話操作。
  for (const action of ['ask', 'correct', 'attach', 'human', 'resume']) {
    const guestUi = new Interaction();
    await guestUi.connect({ context: async () => traveler, read: async () => ({ data: {}, actions: [action], version: '1' }) }, 'guest');
    await guestUi.open({ group: 'traveler', id: 'work' });
    assert.equal(guestUi.state.error?.code, 'INVALID_RESPONSE');
    assert.deepEqual(guestUi.state.actions, []);
  }
});

test('受管來源投影、限期補充與題庫衝突經預設入口驗證並阻擋過期版本', async () => {
  const docId = '22222222-2222-4222-8222-222222222222';
  const termId = '33333333-3333-4333-8333-333333333333';
  const start = '2099-06-01T00:00:00Z';
  const end = '2099-06-10T00:00:00Z';
  const obs = '2026-01-01T00:00:00Z';
  const baseView = {
    ...documentFixture(),
    can_change: true,
    source_candidates: [],
    documents: [{
      source_id: docId, revision: 1, service_id: 'room-deluxe', language: 'zh-TW', purpose: 'POLICY',
      visibility: 'traveler_visible', use: 'guest_terms', vertical: 'lodging', source_revision: 'rev-1',
      observed_at: obs, valid_until: end, state: 'AVAILABLE', index_state: 'INDEXED', revoked_at: null,
      affected: [{ work_id: 'w-1', next_action: 'REASSESS', task_id: null }],
      actions: ['REFRESH_QUESTIONS', 'WITHDRAW_SOURCE'], version: 'doc-v1',
    }],
    question_banks: [{
      service_id: 'room-deluxe', language: 'zh-TW', status: 'REFRESH_REQUIRED',
      measured: 1, total: 2, can_answer: [], unreliable: [], not_measured: [], missing: [], conflicts: [],
      questions: [{ question_id: 'q-1', code: 'CONFIRM_CONTENT', text: '請確認早餐時間' }],
    }],
    supplements: [{
      term: termId, version: 'term-v0', revision: 0, service: '含接送', predicate: 'transfer',
      current: { state: 'CONFIRMED', value: '原條件', citations: [{
        source_id: docId, revision: 1, kind: 'WEB', observed_at: obs, value: '原條件',
        excerpt: '原條件仍見網站', valid_from: obs, valid_to: end,
      }] },
      memory: null, history: [], actions: ['PREVIEW_TERM', 'CHECK_TERM'],
      allowed_until: end, retain_until: '2099-12-31T00:00:00Z', retention_basis: 'BUSINESS', affected: [],
    }],
  };
  const client = application(async (path, options) => {
    if (options.method === 'GET') return response(baseView);
    const body = JSON.parse(options.body);
    if (body.action === 'REFRESH_QUESTIONS') {
      return response({
        revision: 3,
        source: { source_id: docId, revision: 1, index_state: 'INDEXED',
          index_change: { bank_id: crypto.randomUUID(), status: 'VERTICAL_CONFLICT', retryable: false,
            refresh_status: null, measurement: null } },
        detail: { action: 'REFRESH_QUESTIONS', source_id: docId, revision: 1, index_state: 'INDEXED' },
      });
    }
    if (body.action === 'PREVIEW_TERM') {
      return response({
        revision: 3,
        detail: { action: 'PREVIEW_TERM', term: termId, review_ref: options.headers['Idempotency-Key'],
          channel: 'LINE', version: 'term-v0', value: '暫停接送', valid_from: start, valid_to: end,
          expires_at: start, before: baseView.supplements[0].current, affected: [], until_change: [] },
      });
    }
    return response({ revision: 3, detail: { action: body.action, term: termId, revision: 1 } });
  });
  const route = { group: 'onboarding', query: { channel: 'LINE' } };
  const loaded = await client.read(onboardingManager, route);
  assert.equal(loaded.view_state, 'READY');
  assert.equal(loaded.data.question_banks[0].status, 'REFRESH_REQUIRED');
  const refreshed = await client.command(onboardingManager, route, {
    action: 'onboard', version: '3', key: 'doc-refresh-1',
    body: { action: 'REFRESH_QUESTIONS', channel: 'LINE', expected_revision: 3,
      args: { source_id: docId, revision: 1, expected_version: 'doc-v1' } },
  });
  assert.equal(refreshed.source.index_change.status, 'VERTICAL_CONFLICT');
  const preview = await client.command(onboardingManager, route, {
    action: 'onboard', version: '3', key: 'term-prev-1',
    body: { action: 'PREVIEW_TERM', channel: 'LINE', expected_revision: 3,
      args: { term: termId, expected_version: 'term-v0', value: '暫停接送', valid_from: start, valid_to: end } },
  });
  assert.equal(preview.detail.review_ref, 'term-prev-1');
  await assert.rejects(client.command(onboardingManager, route, {
    action: 'onboard', version: '3', key: 'term-stale-1',
    body: { action: 'SAVE_TERM', channel: 'LINE', expected_revision: 3,
      args: { term: termId, expected_version: 'term-OLD', value: '暫停接送', valid_from: start, valid_to: end, review_ref: 'term-prev-1' } },
  }), { code: 'STALE_FORM' });
});

test('同登入的並行請求回報失效，已開啟的新內容也須清除', async () => {
  const ui = new Interaction();
  const result = deferred();
  await ui.connect(client(path => path === '/v1/works' ? result.promise : response(timeline())), 'staff');
  const old = ui.open({ group: 'works' });
  await ui.open(route);
  assert.equal(ui.state.phase, 'READY');
  result.resolve(response({}, 401));
  await old;
  assert.equal(ui.state.phase, 'EXPIRED');
  assert.equal(ui.state.data, undefined);
});

test('失敗可重讀原草稿，無識別的不同案件不得共享草稿', async () => {
  const ui = new Interaction();
  await ui.connect(team('A', () => response({ code: 'OWNER_CHANGED' }, 409)), 'staff');
  await ui.open(route);
  ui.edit(ui.state.token, 'reply', reply('待補件'));
  await ui.submit(ui.state.token, 'reply');
  assert.equal(ui.state.error.code, 'OWNER_CHANGED');
  await ui.refresh();
  assert.equal(ui.draft('reply').text, '待補件');
  assert.throws(() => ui.open({ group: 'thread' }));
});

const onboardingManager = { ...merchant, available_views: ['onboarding'] };

test('工作與通知分開，接手、交回、停止及導入送往各自端點', async () => {
  const ui = new Interaction();
  const sent = [];
  const client = application(async (path, options) => {
    if (path === '/v1/context') return response(onboardingManager);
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
    if (path === '/v1/onboarding/commands') return response({ revision: 1, detail: {} });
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
  const body = { action: 'START', channel: 'OTA', expected_revision: 0, args: { services: ['lodging'], work: ['faq'] } };
  await ui.submit(ui.state.token, 'onboard', body);
  assert.deepEqual(sent.at(-1), ['/v1/onboarding/commands', body]);
});

test('受管與離線登入從相同導入路徑讀取現行渠道版本，過期或跨渠道表單不送出', async () => {
  for (const capabilities of [merchant.capabilities, [...merchant.capabilities, 'journeys:offline']]) {
    const ui = new Interaction();
    const calls = [];
    const client = application(async (path, options) => {
      if (path === '/v1/context') return response({ ...onboardingManager, capabilities });
      calls.push({ path, method: options.method, body: options.body && JSON.parse(options.body) });
      if (options.method === 'POST') return response({ revision: 4, detail: {} });
      return response({ ...onboardingFixture(), revision: calls.length === 1 ? 3 : 4 });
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
      if (path === '/v1/context') return response(onboardingManager);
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
    [{ ...onboardingManager, capabilities: ['workbench:read'] }, { revision: 0, state: 'EMPTY', milestone: 'SCOPE' }, 'EMPTY'],
    [{ ...onboardingManager, capabilities: ['workbench:write'] }, {}, 'DENIED'],
    [{ ...onboardingManager, subject_kind: 'PARTNER' }, {}, 'DENIED'],
    [onboardingManager, {}, 'ERROR'], [onboardingManager, { revision: -1 }, 'ERROR'],
    [onboardingManager, { revision: 1, channel: 'OTA', milestone: 'SCOPE' }, 'ERROR'],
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
  const shops = team;
  await ui.connect(shops('A'), 'staff');
  await ui.open(route);
  ui.edit(ui.state.token, 'reply', reply('內部'));
  await ui.switchStore(shops('C'), 'B');
  assert.equal(ui.state.context.tenant_id, 'A');
  assert.equal(ui.state.switchError, 'STORE_MISMATCH');
  assert.equal(ui.draft('reply').text, '內部');
  await ui.switchStore(shops('B'), 'B');
  assert.equal(ui.state.context.tenant_id, 'B');
  assert.equal(ui.state.data.items[0].tenant_id, 'B');
  assert.throws(() => ui.back());
  await ui.open(route);
  assert.equal(ui.draft('reply'), undefined);
});

test('切換尚未完成就登出，不得再恢復店家', async () => {
  const ui = new Interaction();
  await ui.connect(team(), 'staff');
  const waiting = deferred();
  const request = ui.switchStore({ context: () => waiting.promise }, 'B');
  assert.equal(ui.state.context, undefined);
  waiting.reject({ status: 403 });
  ui.logout();
  await request;
  assert.equal(ui.state.phase, 'SIGNED_OUT');
});

test('J-09 四分項改版後，舊同意及竄改版本皆不得送出，等待確認仍維持部分確認', async () => {
  const ui = new Interaction();
  const sent = [];
  let rev = 2;
  let hash = 'b'.repeat(64);
  let nonce = 'pkg-nonce-2';
  let status = 'REQUESTED';
  let consent_status = 'PENDING';
  let quoteId = 'pkg-v2';
  await ui.connect(client((path, options = {}) => {
    if (path === '/v1/bookings/bundle/challenge') {
      return response({ id: 'pkg-dec', work_id: 'bundle', revision: rev, payload_hash: hash,
        ...(consent_status === 'PENDING' ? { nonce } : {}), quote_id: quoteId, consent_status,
        expires_at: futureAt, quote: agencyQuote(rev, rev === 2 ? '3600' : '3900', status) });
    }
    if (path === '/v1/bookings/bundle/confirm') {
      sent.push({ headers: options.headers, body: JSON.parse(options.body) });
      consent_status = 'ACCEPTED';
      return response({ work_id: 'bundle', consent_status: 'ACCEPTED', status: 'WAITING_SUPPLY' });
    }
    assert.equal(path, '/v1/traveler/works/bundle');
    return response({ work_id: 'bundle', status: 'WAITING_EXTERNAL',
      booking: { quote_id: quoteId, consent_status, expires_at: futureAt, quote: agencyQuote(rev, '3900', status) } });
  }, travelerContactContext), 'guest');
  await ui.open({ group: 'traveler', id: 'bundle' });
  const old = ui.state;
  assert.equal(old.data.booking.quote.lines.transfer.amount, '3600');
  ui.edit(old.token, 'accept', { quote: 'pkg-v2' });
  rev = 3;
  hash = 'c'.repeat(64);
  nonce = 'pkg-nonce-3';
  quoteId = 'pkg-v3';
  await ui.refresh();
  assert.equal(old.data.booking.quote.lines.transfer.amount, '3600');
  assert.equal(ui.state.data.booking.quote.lines.transfer.amount, '3900');
  assert.equal(ui.draft('accept'), undefined);
  await assert.rejects(ui.submit(old.token, 'accept', { quote: 'pkg-v2' }));
  await assert.rejects(ui.submit(ui.state.token, 'accept', { quote: 'pkg-v2' }));
  await ui.submit(ui.state.token, 'accept', { quote: 'pkg-v3' });
  assert.deepEqual(sent.map(c => [c.headers['X-Approval-Nonce'], c.body.revision, c.body.payload_hash]),
    [['pkg-nonce-3', 3, hash]]);
  status = 'WAITING_SUPPLIER';
  await ui.open({ group: 'travelerWork', id: 'bundle' });
  assert.equal(ui.state.data.booking.quote.lines.transfer.status, 'WAITING_SUPPLIER');
  assert.equal(ui.state.data.booking.quote.supply_label, '部分確認');
  assert.notEqual(ui.state.data.status, 'COMPLETED');
});

test('沒有對話版本或未啟用服務時不提供寫入', async () => {
  const ui = new Interaction();
  const data = timeline();
  delete data.header.revision;
  await ui.connect(client(() => response(data)), 'staff');
  await ui.open(route);
  assert.equal(ui.state.error.code, 'MISSING_VERSION');
  assert.deepEqual(ui.state.actions, []);
  await ui.open({ group: 'settings' });
  assert.equal(ui.state.error.code, 'CAPABILITY_UNAVAILABLE');
  assert.deepEqual(ui.state.actions, []);
});

test('切店找不到本人、登入過期或無法查回原店讀權時不恢復舊頁', async () => {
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
    const draft = reply('只供本人續填');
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

const storeAt = '2026-12-20T00:00:00Z';
const storeEnd = '2099-03-01T12:00:00Z';
const storeMerchant = { tenant_id: 'A', actor_id: 'staff-1', subject_kind: 'MERCHANT_USER',
  capabilities: ['workbench:read', 'workbench:write'] };
const storeJson = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });

function storeServer(initial) {
  const routes = new Map();
  const srv = {
    context: initial.context,
    addRoute(path, fn) { routes.set(path, fn); },
    async fetchSession(path, options = {}) {
      if (path === '/v1/context' && (!options.method || options.method === 'GET')) {
        return storeJson(srv.context);
      }
      const handler = routes.get(path);
      if (!handler) throw new Error('unexpected route: ' + path);
      return handler(options);
    },
  };
  return srv;
}

async function openStore(group, data, context = {}) {
  const current = { ...storeMerchant, available_views: [group], ...context };
  const srv = storeServer({ context: current });
  const d = { ...environment(), calls: [], srv, data };
  srv.addRoute('/v1/' + group, () => storeJson(d.data));
  d.m = mount(d.doc, (path, options) => {
    d.calls.push({ path, ...options });
    return srv.fetchSession(path, options);
  });
  d.html = () => d.e('threadApp').innerHTML;
  d.input('login-owner', 'staff');
  await d.click('login');
  d.home = d.html();
  if (d.home.includes('id="open-' + group + '-btn"')) await d.click('open-store-view', group);
  return d;
}

function roster() {
  return { version: 'team-1', can_recover: true, audit: [], members: [
    { member: 'staff-1', role: 'MANAGER', active: true, expires_at: null, changes: [] },
    { member: 'staff-2', role: 'OPERATOR', active: true, expires_at: storeEnd,
      changes: ['VIEWER', 'REVOKE'], login: 'hidden-login' },
  ] };
}

function channels(overrides = {}) {
  const proof = { support: 'SUPPORTED', authorization_state: 'ACTIVE', merchant_consent: 'GRANTED',
    operational_availability: 'AVAILABLE', checked_at: storeAt, gaps: [] };
  return { accounts: [{ account_id: 'ota-1', channel: 'OTA', environment: 'TEST', version: 'account-1',
    operations: [{ ...proof, operation: 'publication.read', side_effect: 'READ', actions: [] },
      { ...proof, operation: 'publication.update', side_effect: 'WRITE', actions: ['pause'],
        publication_enabled: true, pending: {}, credentials: 'hidden-credentials', ...overrides }],
    affected_works: [{ work_id: 'work-1', task_id: 'task-2', operation: 'publication.update',
      task_status: 'UNKNOWN', source_status: 'PENDING', business_key: 'hidden-business-key' }] }] };
}

function standingRule() {
  const scope = id => ({ tenant_id: 'A', id });
  const item = { item_id: 'rooms', operation: 'availability.read', purpose: 'AVAILABILITY', channel: 'OTA',
    resource_revision: 2, account: 'ota-1', resource_ref: scope('order-1'), expires_at: storeEnd,
    amount: { amount_minor_units: '150', currency: 'TWD', currency_scale_ref: 'twd-v1' } };
  return { rule: 'rule-1', version: 'version-1', revision: 3, status: 'PENDING', approval_id: null,
    approved_by: null, approved_at: null, remaining: null, control_sequence: 0, referenced_cases: [],
    payload_hash: 'a'.repeat(64), actions: ['preview', 'withdraw'],
    conditions: { schema_version: '1.0', canonicalization_version: 'travel-canonical-json-v1', tenant_id: 'A',
      work_id: scope('work-1'), work_revision: 1, owner_revision: 0, target_type: 'ORDER', target_id: scope('order-1'),
      target_revision: 2, service_or_policy_version: 'availability-v1',
      operation: item.operation, purpose: item.purpose, expires_at: storeEnd, data_purpose: '查房',
      customer_impact: '核對房量 <未下單>', required_consent_refs: [], approval_option_id: 'approve',
      manifest_items: [item], max_uses: 2, principal_kind: 'AI_AGENT', resource_scope: 'TENANT_TARGET_TYPE' } };
}

function pausedRule() {
  return { ...standingRule(), status: 'PAUSED', approval_id: 'a1', approved_by: { actor_id: 'staff-1' },
    approved_at: storeAt, effective_expires_at: storeEnd, remaining: 1, control_sequence: 1, actions: ['resume', 'withdraw'] };
}

function retainedSource() {
  return { source_id: 'source-1', revision: 2, source_revision: 'source-r2', purpose: 'BOOKING', version: 'export-v2',
    allowed_until: storeEnd, retain_until: storeEnd, retention_basis: '依原用途保存', can_export: true };
}

const notificationPath = '/v1/settings/notifications';
const preference = (changes = {}) => ({ tenant_id: 'A', actor_id: 'staff-1', channel: 'LINE', purpose: 'MARKETING',
  revision: 3, version: 'a'.repeat(64), state: 'GRANTED', expires_at: storeEnd, change: 'WITHDRAWN', ...changes });

for (const partial of [false, true]) {
  test('J-16 ' + (partial ? '例外' : '正常'), async () => {
    const ui = new Interaction();
    const sent = [];
    const data = channels({ publication_enabled: false, actions: ['renew'] });
    data.accounts[0].affected_works = [];
    const client = application(async (path, options = {}) => {
      if (path === '/v1/context') return storeJson({ ...storeMerchant, available_views: ['connection'] });
      sent.push({ path, method: options.method ?? 'GET', body: options.body && JSON.parse(options.body),
        key: options.headers?.['Idempotency-Key'] });
      if (path === '/v1/connection/renew') {
        if (partial) return storeJson({ code: 'VERSION_CONFLICT' }, 409);
        return storeJson({ status: 'RESUMED', revision: 2 });
      }
      if (path === '/v1/connection') {
        if (!partial && sent.some(r => r.path === '/v1/connection/renew')) {
          const next = channels({ publication_enabled: true, actions: ['pause'] });
          next.accounts[0].version = 'account-2';
          next.accounts[0].affected_works = [];
          return storeJson(next);
        }
        return storeJson(data);
      }
      throw new Error('unexpected ' + path);
    });
    await ui.connect(client, 'staff');
    await ui.open({ group: 'connection' });
    const body = { account_id: 'ota-1', operation: 'publication.update', expected_version: 'account-1' };
    await ui.submit(ui.state.token, 'renew', body);
    if (partial) {
      assert.equal(ui.state.phase, 'ERROR');
      assert.equal(ui.state.error.code, 'VERSION_CONFLICT');
    } else {
      assert.equal(ui.state.phase, 'RECEIVED');
      assert.deepEqual(ui.state.receipt, { status: 'RESUMED', revision: 2 });
      await ui.refresh();
      assert.equal(ui.state.data.accounts[0].operations[1].publication_enabled, true);
    }
    const post = sent.find(r => r.method === 'POST');
    assert.deepEqual([post.path, post.body], ['/v1/connection/renew', body]);
    assert.ok(post.key);
  });
}

test('application 只收 fetchSession，無視任何額外參數，未授權零請求並拒絕舊失效動作', async () => {
  assert.equal(application.length, 1);
  const fake = { read: async () => assert.fail('不可呼叫注入 read'), command: async () => assert.fail('不可呼叫注入 command') };
  const calls = [];
  const client = application(async (path, options = {}) => {
    calls.push({ path, method: options.method ?? 'GET' });
    if (path === '/v1/context') return storeJson({ ...storeMerchant, available_views: ['rules', 'settings', 'connection'] });
    if (path === '/v1/rules') return storeJson({ rules: [] });
    if (path === '/v1/settings') return storeJson({ version: 'v1', members: [], audit: [], can_recover: false });
    if (path === '/v1/connection') return storeJson({ accounts: [] });
    if (path === '/v1/workbench/works/w/status') return storeJson({ work_id: 'w', status: 'RUNNING' });
    if (path === '/v1/bookings/d/challenge') return storeJson({ ...card, work_id: 'd' });
    if (path === '/v1/threads/case/timeline') return storeJson(timeline());
    throw new Error('unexpected ' + path);
  }, { work: fake, decision: fake, thread: fake, home: fake, notifications: fake, rules: fake, settings: fake, connection: fake });
  for (const group of ['rules', 'settings', 'connection']) {
    await assert.rejects(() => client.read(storeMerchant, { group }), { code: 'CAPABILITY_UNAVAILABLE' });
  }
  assert.equal(calls.length, 0);
  const ui = new Interaction();
  await ui.connect(client, 'staff');
  for (const group of ['rules', 'settings', 'connection']) {
    await ui.open({ group });
    assert.equal(ui.state.phase, group === 'settings' ? 'READY' : 'EMPTY');
  }
  await ui.open({ group: 'work', id: 'w' });
  await ui.open({ group: 'decision', id: 'd' });
  await ui.open(route);
  assert.deepEqual(calls.map(c => c.path), [
    '/v1/context', '/v1/rules', '/v1/settings', '/v1/connection',
    '/v1/workbench/works/w/status', '/v1/bookings/d/challenge', '/v1/threads/case/timeline',
  ]);
  for (const [group, action] of [
    ['connection', 'connect'], ['connection', 'inspect'], ['connection', 'reconcile'],
    ['settings', 'correct'], ['settings', 'erase'], ['settings', 'notify'], ['settings', 'dispute'],
  ]) {
    await assert.rejects(() => client.command({ ...storeMerchant, available_views: [group] },
      { group }, { action, body: {}, key: 'k1' }));
  }
});

test('據點功能只依當次登入授予的頁面顯示，不能用工作台寫入權推論角色', async () => {
  for (const group of ['settings', 'connection', 'rules']) {
    for (const context of [{ available_views: [] }, { actor_id: undefined }, { capabilities: ['workbench:write'] }]) {
      const d = await openStore(group, {}, context);
      assert.doesNotMatch(d.home, /open-settings-btn|open-connection-btn|open-rules-btn/);
      await d.m.handle('open-store-view', group);
      await d.m.ui.open({ group });
      assert.deepEqual(d.m.ui.state.actions, []);
      assert.deepEqual(d.calls.map(row => row.path), ['/v1/context']);
    }
    const payload = group === 'settings' ? roster() : group === 'connection' ? channels() : { rules: [standingRule()] };
    const r = await openStore(group, payload, { capabilities: ['workbench:read'] });
    assert.equal(r.m.ui.state.phase, 'READY');
    assert.deepEqual(r.m.ui.state.actions, []);
    assert.doesNotMatch(r.html(), /member-role-|recover-btn|data-act="pause"|data-act="renew"|data-act="preview"/);
    await r.m.ui.open({ group, query: { tenant_id: 'other' } });
    assert.equal(r.m.ui.state.error.code, 'UNSUPPORTED_FILTER');
    assert.equal(r.calls.length, 2);
  }
});

test('成員到期後保留交接，停止提交過期角色異動及顯示已失效的通知同意', async t => {
  let now = Date.parse('2030-03-01T11:59:59Z');
  t.mock.method(Date, 'now', () => now);
  const team = roster();
  const end = '2030-03-01T12:00:00Z';
  team.members[1].expires_at = end;
  const d = await openStore('settings', { ...team, notification_preferences: [preference({ expires_at: end })] });
  d.input('member-role-staff-2', 'VIEWER');
  now = Date.parse(end);
  await d.click('permissions', 'staff-2');
  assert.equal(d.calls.length, 2);
  assert.match(d.e('store-error').textContent, /期限已不適用/);
  await d.click('recheck');
  assert.match(d.html(), /營運人員　權限已失效/);
  assert.match(d.html(), /第 3 版 · 已失效/);
  assert.doesNotMatch(d.html(), /member-role-staff-2|已同意|data-act="notifications"/);
  assert.deepEqual(d.m.ui.state.actions, ['recover']);
});

test('變更成員前核對當前版本、對象與角色，不傳登入識別，不可自行賦權', async () => {
  const team = roster();
  team.members[0].changes = ['REVOKE'];
  team.members.push({ member: 'staff-3', role: 'VIEWER', active: false, expires_at: storeAt, changes: ['MANAGER'] });
  const d = await openStore('settings', team);
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /hidden-login|member-role-staff-1|member-role-staff-3/);
  assert.match(d.html(), /權限已失效/);
  const { token } = d.m.ui.state;
  const body = { member: 'staff-2', change: 'VIEWER', expected_version: team.version };
  for (const change of [{ member: 'staff-1' }, { member: 'staff-3' }, { member: 'unknown' }, { change: 'MANAGER' },
    { change: 'OPERATOR' }, { expected_version: 'older' }, { login: 'other' }]) {
    await assert.rejects(d.m.ui.submit(token, 'permissions', { ...body, ...change }));
  }
  await d.click('permissions', body.member);
  assert.match(d.e('store-error').textContent, /請先選擇/);
  assert.equal(d.calls.length, 2);
  d.srv.addRoute('/v1/settings/permissions', () => {
    team.version = 'team-2';
    Object.assign(team.members[1], { role: 'VIEWER', changes: ['REVOKE'] });
    return storeJson({ status: 'APPLIED', reassigned_work_ids: ['handoff-1'] });
  });
  d.input('member-role-staff-2', 'VIEWER');
  await Promise.all([d.click('permissions', body.member), d.click('permissions', body.member)]);
  assert.deepEqual(JSON.parse(d.calls.at(-2).body), body);
  assert.equal(d.calls.filter(row => row.method === 'POST').length, 1);
  assert.match(d.html(), /已交接 1 件工作。 handoff-1/);
  assert.equal(d.e('member-role-staff-2').value, '');
  await assert.rejects(d.m.ui.submit(token, 'permissions', body));
  await d.click('recheck');
  assert.doesNotMatch(d.html(), /handoff-1/);
});

test('成員變更回執與重讀的權限不同時，區分交接紀錄與目前有效的角色', async () => {
  for (const change of ['VIEWER', 'REVOKE']) {
    const d = await openStore('settings', roster());
    d.srv.addRoute('/v1/settings/permissions', () => {
      d.data.version = 'team-3';
      return storeJson({ status: 'APPLIED', reassigned_work_ids: ['handoff-2'] });
    });
    d.input('member-role-staff-2', change);
    await d.click('permissions', 'staff-2');
    assert.match(d.html(), /收到交接紀錄，但目前成員權限與這次變更不符/);
    assert.match(d.html(), /handoff-2/);
    assert.match(d.html(), /營運人員　權限有效/);
    assert.doesNotMatch(d.html(), /已套用變更|resend-store/);
    assert.deepEqual(d.calls.slice(-2).map(r => r.method), ['POST', 'GET']);
    await d.click('recheck');
    assert.doesNotMatch(d.html(), /handoff-2/);
  }
});

test('名冊異動回覆遺失時先查核，仍是相同版本才能由本人使用原鍵重試', async () => {
  const d = await openStore('settings', roster());
  d.srv.addRoute('/v1/settings/permissions', () => { throw new Error('回覆中斷'); });
  d.input('member-role-staff-2', 'REVOKE');
  await d.click('permissions', 'staff-2');
  assert.match(d.html(), /結果未知/);
  assert.doesNotMatch(d.html(), /data-act="permissions"|recover-btn/);
  assert.equal(d.calls.at(-1).path, '/v1/settings');
  assert.equal(d.calls.filter(row => row.method === 'POST').length, 1);
  d.srv.addRoute('/v1/settings/permissions', () => {
    d.data.version = 'team-2';
    Object.assign(d.data.members[1], { active: false, changes: [] });
    return storeJson({ status: 'APPLIED', reassigned_work_ids: [] });
  });
  await d.click('resend-store');
  const [first, second] = d.calls.filter(row => row.method === 'POST');
  assert.ok(first.headers['Idempotency-Key']);
  assert.deepEqual(first, second);
  assert.match(d.html(), /權限已失效/);
  assert.doesNotMatch(d.html(), /resend-store|結果未知/);
});

test('重新查到新版時不重送失權工作交接，也不把版本變更當自己的成功回執', async () => {
  const d = await openStore('settings', roster());
  d.srv.addRoute('/v1/settings/recover', () => {
    d.data.version = 'newer';
    return storeJson({}, 503);
  });
  await d.click('recover');
  assert.deepEqual(JSON.parse(d.calls.at(-2).body), { expected_version: 'team-1' });
  assert.match(d.html(), /無法從最新狀態判定/);
  assert.doesNotMatch(d.html(), /resend-store|已套用變更/);
  await d.m.handle('resend-store');
  assert.equal(d.calls.filter(row => row.method === 'POST').length, 1);
});

test('渠道逐項顯示能力、商家同意、授權、可用性與受影響工作，不能操作其他帳號', async () => {
  const data = channels();
  const other = structuredClone(data.accounts[0]);
  other.account_id = 'ota-2';
  other.operations[1].actions = [];
  data.accounts.push(other);
  const d = await openStore('connection', data);
  for (const part of ['技術能力', '商家同意', '帳號授權', '營運狀態', '連線帳號', 'work-1', 'task-2', 'UNKNOWN', storeAt]) {
    assert.ok(d.html().includes(part), part);
  }
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /hidden-|pause-ota-2/);
  await d.m.handle('pause', 'ota-2');
  await d.m.handle('pause', 'unlisted');
  assert.equal(d.calls.length, 2);
  d.srv.addRoute('/v1/connection/pause', () => {
    data.accounts[0].version = 'account-2';
    Object.assign(data.accounts[0].operations[1], { publication_enabled: false, actions: [], pending: { UNKNOWN: 2 } });
    return storeJson({ status: 'PAUSED', revision: 2 });
  });
  await d.click('pause', 'ota-1');
  assert.match(d.html(), /結果未知 2/);
  assert.match(d.html(), /後續發布已暫停/);
  assert.doesNotMatch(d.html(), /data-act="renew"/);
});

test('發布設定已開啟也須核對讀寫能力，連線失效時仍能暫停', async () => {
  for (const gap of ['read', 'write', 'missing', null]) {
    const data = channels();
    const ops = data.accounts[0].operations;
    if (gap === 'read') ops[0].gaps = ['UNVERIFIED'];
    if (gap === 'write') Object.assign(ops[1], { authorization_state: 'EXPIRED', gaps: ['AUTHORIZATION_EXPIRED'] });
    if (gap === 'missing') ops.shift();
    const d = await openStore('connection', data);
    assert.equal(d.html().includes('已允許後續發布'), gap === null);
    if (gap) assert.match(d.html(), /發布設定已開啟，讀取或寫入條件尚未核實/);
    assert.match(d.html(), /data-act="pause"/);
    assert.doesNotMatch(d.html(), /data-act="renew"/);
  }
});

test('帳號證據不足、商家不同意、讀取服務降級或可能仍在派送時不能恢復發布', async () => {
  for (const block of ['read', 'grant', 'consent', 'task', 'DISPATCHING', 'PENDING', 'UNKNOWN']) {
    const data = channels();
    const account = data.accounts[0];
    const [read, write] = account.operations;
    Object.assign(write, { actions: ['renew'], publication_enabled: false });
    if (block !== 'task') account.affected_works = [];
    if (block === 'read') read.gaps = ['DEGRADED'];
    if (block === 'grant') write.authorization_state = 'EXPIRED';
    if (block === 'consent') write.merchant_consent = 'WITHDRAWN';
    if (['DISPATCHING', 'PENDING', 'UNKNOWN'].includes(block)) write.pending = { [block]: 1 };
    const d = await openStore('connection', data);
    assert.equal(d.m.ui.state.phase, 'READY');
    assert.match(d.html(), /連線帳號　ota-1/);
    assert.doesNotMatch(d.html(), /data-act="renew"/);
    await d.m.handle('renew', 'ota-1');
    assert.ok(!d.calls.some(request => request.method === 'POST'));
  }
});

test('服務衝突後只能查回原連線，撤權時清空畫面，不重送或曝光錯誤內文', async () => {
  const d = await openStore('connection', channels());
  d.srv.addRoute('/v1/connection/pause', () => storeJson({ code: 'VERSION_CONFLICT', detail: 'hidden' }, 409));
  await d.click('pause', 'ota-1');
  assert.match(d.html(), /據點資料已變更/);
  assert.doesNotMatch(d.html(), /hidden|ota-1/);
  await d.click('recheck');
  assert.equal(d.calls.at(-1).path, '/v1/connection');
  d.srv.addRoute('/v1/connection', () => storeJson({ code: 'SCOPE_DENIED' }, 403));
  await d.click('recheck');
  assert.equal(d.m.ui.state.phase, 'DENIED');
  assert.doesNotMatch(d.html(), /ota-1|work-1|task-2/);
  assert.equal(d.calls.filter(row => row.method === 'POST').length, 1);
});

test('名冊與連線沒有資料、帳號重複、跨店或回應不完整時沒有可誤按的操作', async () => {
  for (const group of ['settings', 'connection']) {
    const empty = group === 'settings' ? { version: 'v1', members: [], audit: [], can_recover: false } : { accounts: [] };
    const d = await openStore(group, empty);
    assert.match(d.html(), /目前.*(沒有|尚無)/);
    assert.deepEqual(d.m.ui.state.actions, []);
    const valid = group === 'settings' ? roster() : channels();
    const rows = valid.members ?? valid.accounts;
    for (const invalid of [{ ...valid, tenant_id: 'other' }, {},
      { ...valid, [valid.members ? 'members' : 'accounts']: [...rows, rows[0]] }]) {
      d.data = invalid;
      await d.click('recheck');
      assert.equal(d.m.ui.state.phase, 'ERROR');
      assert.doesNotMatch(d.html(), /ota-1|staff-2|recover-btn/);
    }
  }
});

test('規則先核對授權分項、金額、期限與顧客影響，僅明確勾選後能批准相同版本', async () => {
  const row = standingRule();
  const d = await openStore('rules', { rules: [row] });
  const body = { rule: row.rule, expected_version: row.version };
  for (const field of ['查房', 'ota-1', '核對房量 &lt;未下單&gt;', '150', 'twd-v1', '次數上限 2']) {
    assert.ok(d.html().includes(field), field);
  }
  await assert.rejects(d.m.ui.submit(d.m.ui.state.token, 'save', body));
  d.srv.addRoute('/v1/rules/preview', () => storeJson({ ...row, coverage: 'SINGLE_EFFECTIVE_RULE', nonce: 'private-preview' }));
  await d.click('preview', row.rule);
  assert.deepEqual(d.m.ui.state.actions, ['save']);
  assert.match(d.html(), /按目前條件核准後，只有這條規則適用/);
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /private-preview|internal-key/);
  await d.click('save', row.rule);
  assert.match(d.e('store-error').textContent, /勾選確認/);
  const token = d.m.ui.state.token;
  for (const patch of [{ rule: 'other' }, { expected_version: 'stale' }, { conditions: {} }, { max_uses: 20 }]) {
    await assert.rejects(d.m.ui.submit(token, 'save', { ...body, ...patch }));
  }
  d.srv.addRoute('/v1/rules/save', () => {
    Object.assign(row, { status: 'ACTIVE', approval_id: 'a1', approved_at: storeAt, effective_expires_at: storeEnd,
      approved_by: { actor_id: 'staff-1' }, remaining: 2, actions: ['pause', 'withdraw'] });
    return storeJson({ status: 'APPROVED', rule: row.rule, approval_id: 'a1', revision: row.revision });
  });
  d.e('rule-confirmed').checked = true;
  await Promise.all([d.click('save', row.rule), d.click('save', row.rule)]);
  const sent = d.calls.filter(call => call.method === 'POST');
  assert.deepEqual(sent.map(call => call.path), ['/v1/rules/preview', '/v1/rules/save']);
  assert.deepEqual(JSON.parse(sent[0].body), body);
  assert.deepEqual(JSON.parse(sent[1].body), { ...body, revision: row.revision, payload_hash: row.payload_hash });
  assert.equal(sent[1].headers['X-Approval-Nonce'], 'private-preview');
  assert.equal(d.calls.at(-1).path, '/v1/rules');
  assert.match(d.html(), /已記錄核准/);
  assert.match(d.html(), /授權中/);
  await assert.rejects(d.m.ui.submit(token, 'save', body));
});

test('規則預覽保留跨版本重疊段並拒收內部敏感欄位或重複鍵', async () => {
  const row = standingRule();
  const segment = { rule: 'old-rule', revision: 1, policy_version: 'availability-v0', status: 'ACTIVE',
    effective: true, operation: 'availability.read', purpose: 'AVAILABILITY', channel: 'OTA', account: 'ota-1',
    resource_scope: 'TENANT_TARGET_TYPE', remaining: 1, effective_expires_at: storeEnd,
    scheduled_revocation_at: storeEnd, referenced_cases: [{ case_id: 'c1', work_id: 'w1', issued_at: storeAt, dispatched: false }] };
  const d = await openStore('rules', { rules: [row] });
  d.srv.addRoute('/v1/rules/preview', () => storeJson({ ...row, coverage: 'SINGLE_EFFECTIVE_RULE',
    nonce: 'private-preview', overlapping_rules: [segment] }));
  await d.click('preview', row.rule);
  assert.match(d.html(), /id="rule-overlapping"/);
  assert.match(d.html(), /old-rule[\s\S]*availability-v0[\s\S]*授權中（生效中）[\s\S]*剩餘 1[\s\S]*排定撤回[\s\S]*引用案件 1 筆/);
  assert.doesNotMatch(d.html(), /只有這條規則適用|private-preview/);
  for (const bad of [[{ ...segment, root_business_key: 'secret' }], [{ ...segment, approval_id: 'a0' }],
    [{ ...segment, authorization_id: 'auth-0' }], [segment, segment]]) {
    const r = await openStore('rules', { rules: [standingRule()] });
    r.srv.addRoute('/v1/rules/preview', () => storeJson({ ...standingRule(), coverage: 'SINGLE_EFFECTIVE_RULE',
      nonce: 'private', overlapping_rules: bad }));
    await r.click('preview', row.rule);
    assert.ok(!r.m.ui.state.actions.includes('save'));
    assert.equal(r.m.ui.state.previousChange, true);
    assert.doesNotMatch(r.html() + JSON.stringify(r.m.ui.state), /rule-overlapping|secret|auth-0|private|核准此版本/);
  }
});

test('衝突的已核准規則保留暫停動作，暫停其中一筆後另一筆恢復授權中，無批准或零剩餘不提供暫停', async () => {
  const approvedConflict = (rule, approval_id, version) => ({
    ...standingRule(), rule, version, status: 'CONFLICT', approval_id,
    approved_by: { actor_id: 'staff-1' }, approved_at: storeAt, effective_expires_at: storeEnd,
    remaining: 1, control_sequence: 0, actions: ['pause', 'resume', 'withdraw'],
  });
  const first = approvedConflict('rule-1', 'a1', 'version-1');
  const second = approvedConflict('rule-2', 'a2', 'version-2');
  const d = await openStore('rules', { rules: [first, second] });
  assert.deepEqual(d.m.ui.state.data.rules.map(row => [row.rule, row.status, row.actions]), [
    ['rule-1', 'CONFLICT', ['pause', 'withdraw']],
    ['rule-2', 'CONFLICT', ['pause', 'withdraw']],
  ]);
  assert.deepEqual(d.m.ui.state.actions, ['pause', 'withdraw']);
  assert.match(d.html(), /id="pause-rule-1"[\s\S]*id="pause-rule-2"/);
  assert.doesNotMatch(d.html(), /data-act="resume"/);
  d.srv.addRoute('/v1/rules/pause', () => {
    Object.assign(first, { status: 'PAUSED', version: 'version-1b', control_sequence: 1, actions: ['withdraw'] });
    Object.assign(second, { status: 'ACTIVE', version: 'version-2b', actions: ['pause', 'withdraw'] });
    return storeJson({ status: 'PAUSED', rule: 'rule-1', approval_id: 'a1', control_sequence: 1 });
  });
  await d.click('pause', 'rule-1');
  assert.equal(d.calls.at(-2).path, '/v1/rules/pause');
  assert.equal(d.calls.at(-1).path, '/v1/rules');
  assert.match(d.html(), /已暫停原授權/);
  assert.match(d.html(), /已暫停[\s\S]*授權中/);
  assert.deepEqual(d.m.ui.state.data.rules.map(row => [row.rule, row.status, row.actions]), [
    ['rule-1', 'PAUSED', ['withdraw']],
    ['rule-2', 'ACTIVE', ['pause', 'withdraw']],
  ]);
  assert.match(d.html(), /id="pause-rule-2"/);
  assert.doesNotMatch(d.html(), /data-act="resume"|id="pause-rule-1"/);

  const pendingConflict = { ...standingRule(), rule: 'rule-3', version: 'version-3',
    status: 'CONFLICT', approval_id: null, remaining: null, actions: ['pause', 'withdraw'] };
  const exhaustedConflict = { ...approvedConflict('rule-4', 'a3', 'version-4'),
    remaining: 0, actions: ['pause', 'withdraw'] };
  const neg = await openStore('rules', { rules: [pendingConflict, exhaustedConflict] });
  assert.deepEqual(neg.m.ui.state.data.rules.map(row => [row.rule, row.status, row.actions]), [
    ['rule-3', 'CONFLICT', ['withdraw']],
    ['rule-4', 'CONFLICT', ['withdraw']],
  ]);
  assert.doesNotMatch(neg.html(), /data-act="pause"|data-act="resume"/);
});

test('規則資料有額外敏感欄位、跨店參照或不完整的分項時，不提供核准或顯示條件', async () => {
  const link = { case_id: 'hidden', work_id: 'work', issued_at: storeAt, dispatched: false };
  for (const change of [r => r.nonce = 'hidden', r => r.conditions.manifest_items[0].secret = 'hidden',
    r => delete r.referenced_cases, r => r.referenced_cases.push({ ...link, dispatched: 'false' }),
    r => r.referenced_cases.push({ ...link, authorization_id: 'hidden' }),
    r => r.conditions.subject = { tenant_id: 'B', id: 'hidden' }, r => r.conditions.work_id.tenant_id = 'B',
    r => r.conditions.target_id.id = '', r => r.conditions.manifest_items[0].resource_ref.tenant_id = 'B',
    r => r.conditions.manifest_items[0].expires_at = storeAt, r => r.conditions.customer_impact = '']) {
    const row = standingRule();
    change(row);
    const d = await openStore('rules', { rules: [row] });
    assert.equal(d.m.ui.state.phase, 'ERROR');
    assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /hidden|核對房量|核准此版本/);
    await assert.rejects(d.m.ui.submit(d.m.ui.state.token, 'preview', { rule: row.rule, expected_version: row.version }));
    assert.equal(d.calls.length, 2);
  }
});

test('拒絕錯誤版次、雜湊、用量、顧客影響或缺失的預覽識別，重整後也不能沿用舊版', async () => {
  for (const change of [r => r.version = 'older', r => r.revision++, r => r.payload_hash = 'b'.repeat(64),
    r => r.conditions.max_uses++, r => r.conditions.customer_impact = '改變承諾', r => delete r.nonce,
    r => delete r.coverage, r => r.coverage = 'BLOCKED_BY_AMBIGUITY', r => r.coverage = 'SINGLE_RULE_EXHAUSTED',
    r => r.coverage = 'NO_ACTIVE_RULE']) {
    const row = standingRule();
    const d = await openStore('rules', { rules: [row] });
    const preview = { ...structuredClone(row), coverage: 'SINGLE_EFFECTIVE_RULE', nonce: 'private' };
    change(preview);
    d.srv.addRoute('/v1/rules/preview', () => storeJson(preview));
    await d.click('preview', row.rule);
    assert.ok(!d.m.ui.state.actions.includes('save'));
    assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /private|核准此版本|只有這條規則適用/);
    await d.click('recheck');
    d.srv.addRoute('/v1/rules/preview', () => storeJson({ ...row, coverage: 'SINGLE_EFFECTIVE_RULE', nonce: 'private' }));
    await d.click('preview', row.rule);
    assert.ok(d.m.ui.state.actions.includes('save'));
    const { token } = d.m.ui.state;
    await d.click('recheck');
    await assert.rejects(d.m.ui.submit(token, 'save', { rule: row.rule, expected_version: row.version }));
  }
});

test('批准回覆中斷後重查原規則，不以舊識別重試、不自行重建批准', async () => {
  const row = standingRule();
  const d = await openStore('rules', { rules: [row] });
  d.srv.addRoute('/v1/rules/preview', () => storeJson({ ...row, coverage: 'SINGLE_EFFECTIVE_RULE', nonce: 'private' }));
  d.srv.addRoute('/v1/rules/save', () => { throw new Error('中斷'); });
  await d.click('preview', row.rule);
  d.e('rule-confirmed').checked = true;
  await d.click('save', row.rule);
  assert.equal(d.calls.at(-1).path, '/v1/rules');
  assert.ok(!d.m.ui.state.actions.includes('save'));
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /resend-store|private|已記錄核准/);
  await assert.rejects(d.m.ui.resend(d.m.ui.state.token));
  assert.equal(d.calls.filter(call => call.path === '/v1/rules/save').length, 1);
});

test('原批准比決策提前到期，開啟期間屆期也不能沿用恢復或撤回', async t => {
  const row = pausedRule();
  row.effective_expires_at = '2030-03-01T12:00:00Z';
  let now = Date.parse(row.effective_expires_at) - 1000;
  t.mock.method(Date, 'now', () => now);
  const d = await openStore('rules', { rules: [row] });
  assert.deepEqual(d.m.ui.state.actions, ['resume', 'withdraw']);
  assert.match(d.html(), /批准有效至/);
  now += 1000;
  for (const action of ['resume', 'withdraw']) {
    await assert.rejects(d.m.ui.submit(d.m.ui.state.token, action, { rule: row.rule, expected_version: row.version }));
  }
  assert.equal(d.calls.length, 2);
  await d.click('recheck');
  assert.match(d.html(), /已逾期/);
  assert.doesNotMatch(d.html(), /data-act="resume"|data-act="withdraw"/);
});

test('排定撤回在原表單開啟期間生效後，停止送出恢復命令', async t => {
  const row = { ...pausedRule(), scheduled_revocation_at: '2030-03-01T12:00:00Z', actions: ['resume'] };
  let now = Date.parse(row.scheduled_revocation_at) - 1000;
  t.mock.method(Date, 'now', () => now);
  const d = await openStore('rules', { rules: [row] });
  assert.deepEqual(d.m.ui.state.actions, ['resume']);
  now += 1000;
  await assert.rejects(d.m.ui.submit(d.m.ui.state.token, 'resume', { rule: row.rule, expected_version: row.version }));
  assert.equal(d.calls.length, 2);
  await d.click('recheck');
  assert.match(d.html(), /請重新查核目前狀態/);
  assert.doesNotMatch(d.html(), /data-act="resume"/);
});

test('已批准規則缺少可信期限或超過決策期限時隱藏操作', async () => {
  for (const end of [undefined, 'bad', '2100-01-01T00:00:00Z']) {
    const row = { ...pausedRule(), effective_expires_at: end };
    const d = await openStore('rules', { rules: [row] });
    assert.doesNotMatch(d.html(), /data-act="resume"|data-act="withdraw"/);
    assert.equal(d.calls.length, 2);
  }
});

test('暫停規則僅能恢復原批准的目前版本，回覆中斷後查到新版本即禁止重送', async () => {
  const row = pausedRule();
  const d = await openStore('rules', { rules: [row] });
  const body = { rule: row.rule, expected_version: row.version };
  assert.deepEqual(d.m.ui.state.actions, ['resume', 'withdraw']);
  assert.match(d.html(), /已暫停/);
  const { token } = d.m.ui.state;
  for (const patch of [{ rule: 'other' }, { expected_version: 'stale' }, { approval_id: 'a2' }, { remaining: 2 }]) {
    await assert.rejects(d.m.ui.submit(token, 'resume', { ...body, ...patch }));
  }
  assert.equal(d.calls.length, 2);
  d.srv.addRoute('/v1/rules/resume', () => {
    Object.assign(row, { status: 'ACTIVE', version: 'version-2', control_sequence: 2, actions: ['pause', 'withdraw'] });
    throw new Error('中斷');
  });
  await Promise.all([d.click('resume', row.rule), d.click('resume', row.rule)]);
  const [request] = d.calls.filter(r => r.method === 'POST');
  assert.equal(request.path, '/v1/rules/resume');
  assert.deepEqual(JSON.parse(request.body), body);
  assert.ok(request.headers['Idempotency-Key']);
  assert.equal(d.calls.at(-1).path, '/v1/rules');
  assert.deepEqual(d.m.ui.state.actions, ['pause', 'withdraw']);
  assert.equal(d.m.ui.state.data.rules[0].approval_id, 'a1');
  assert.match(d.html(), /剩餘 1/);
  assert.doesNotMatch(d.html(), /已恢復原授權|resend-store/);
  await assert.rejects(d.m.ui.submit(token, 'resume', body));
  await assert.rejects(d.m.ui.resend(d.m.ui.state.token));
  assert.equal(d.calls.filter(r => r.method === 'POST').length, 1);
});

test('已過期、已用罄、缺原批准、無寫權或控制序號無效時不能恢復規則', async () => {
  for (const update of [r => r.approval_id = null, r => r.remaining = 0, r => r.status = 'WITHDRAWN',
    r => r.conditions.expires_at = r.conditions.manifest_items[0].expires_at = storeAt,
    r => r.control_sequence = -1, r => r.control_sequence = '1', r => r.control_sequence = 0,
    r => delete r.control_sequence, r => r.control_sequence = Number.MAX_SAFE_INTEGER + 1, null]) {
    const row = pausedRule();
    update?.(row);
    const d = await openStore('rules', { rules: [row] }, update ? {} : { capabilities: ['workbench:read'] });
    assert.doesNotMatch(d.html(), /data-act="resume"/);
    await assert.rejects(d.m.ui.submit(d.m.ui.state.token, 'resume', { rule: row.rule, expected_version: row.version }));
    assert.equal(d.calls.length, 2);
  }
});

test('同名規則寫後重讀，批准識別、決策版本或控制序號變動不可把收據套給新規則', async () => {
  for (const [action, patch] of [['save', { revision: 4 }], ['save', { approval_id: 'a2' }],
    ['pause', { control_sequence: 3 }], ['resume', { approval_id: 'a2' }], ['resume', { control_sequence: 4 }]]) {
    const row = action === 'save' ? standingRule() : pausedRule();
    if (action === 'pause') Object.assign(row, { status: 'ACTIVE', actions: ['pause'], control_sequence: 0 });
    const d = await openStore('rules', { rules: [row] });
    if (action === 'save') {
      d.srv.addRoute('/v1/rules/preview', () => storeJson({ ...row, coverage: 'SINGLE_EFFECTIVE_RULE', nonce: 'private' }));
      await d.click('preview', row.rule);
      d.e('rule-confirmed').checked = true;
    }
    d.srv.addRoute('/v1/rules/' + action, () => {
      const status = action === 'pause' ? 'PAUSED' : 'ACTIVE';
      const sequence = action === 'pause' ? 1 : 2;
      const receipt = action === 'save' ? { status: 'APPROVED', revision: row.revision } : { status, control_sequence: sequence };
      Object.assign(row, { status, approval_id: 'a1', approved_by: { actor_id: 'staff-1' }, approved_at: storeAt,
        effective_expires_at: storeEnd, control_sequence: action === 'save' ? 0 : sequence, remaining: 1, actions: [], ...patch });
      return storeJson({ ...receipt, rule: row.rule, approval_id: 'a1', affected: ['internal-id'] });
    });
    await d.click(action, row.rule);
    assert.equal(d.calls.at(-1).path, '/v1/rules');
    assert.match(d.html(), /規則狀態與收據不符/);
    assert.doesNotMatch(d.html(), /已記錄核准|已暫停原授權|已恢復原授權|internal-id/);
  }
});

test('匯出核對來源用途與版本，重讀後撤回或改版即不呈現舊參照', async () => {
  for (const changed of ['revoke', 'revision', 'current']) {
    const row = retainedSource();
    const d = await openStore('settings', { ...roster(), sources: [row] });
    const body = { range: row.source_id, purpose: row.purpose, expected_version: row.version };
    for (const patch of [{ range: 'other' }, { purpose: 'MARKETING' }, { expected_version: d.data.version }, { raw: true }]) {
      await assert.rejects(d.m.ui.submit(d.m.ui.state.token, 'export', { ...body, ...patch }));
    }
    d.srv.addRoute('/v1/settings/export', () => {
      const receipt = { status: 'EXPORTED_REFERENCE', id: row.source_id, revision: row.revision,
        purpose: row.purpose, source_revision: row.source_revision, fragment_ref: 'reference-2', raw_content: 'hidden' };
      if (changed === 'revoke') row.can_export = false;
      if (changed === 'revision') Object.assign(row, { revision: 3, version: 'v3', source_revision: 'r3' });
      return storeJson(receipt);
    });
    await d.click('export', row.version);
    assert.deepEqual(JSON.parse(d.calls.at(-2).body), body);
    assert.equal(d.calls.at(-1).path, '/v1/settings');
    assert.equal(d.html().includes('reference-2'), changed === 'current');
    assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /hidden/);
    await d.click('recheck');
    assert.doesNotMatch(d.html(), /reference-2/);
  }
});

test('保存期限與用途授權分開，逾期不可匯出，其他收件人只計數，沖回仍顯示原幣別、量尺與原交易', async () => {
  const row = { ...retainedSource(), allowed_until: storeAt };
  const settlement = { id: 'reversal', amount_minor_units: '-80', currency: 'TWD', currency_scale_ref: 'scale-v2',
    entry_kind: 'REVERSAL', reversal_of: 'original', refund_id: 'refund', occurred_at: storeAt, beneficiary: 'private' };
  const d = await openStore('settings', { ...roster(), sources: [row], notifications: [{ status: 'DELIVERED',
    count: 4, channel: 'private' }], billing: { before: storeEnd, fees: [], usage: [], settlements: [settlement], missing_count: 1 } });
  for (const value of ['依原用途保存', '無法匯出', '4 筆', '-80', 'TWD', 'scale-v2', '沖回原紀錄 original', '退款 refund']) {
    assert.ok(d.html().includes(value), value);
  }
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /private|data-act="export"/);
  await assert.rejects(d.m.ui.submit(d.m.ui.state.token, 'export',
    { range: row.source_id, purpose: row.purpose, expected_version: row.version }));
  assert.equal(d.calls.length, 2);
  d.data.billing = null;
  await d.click('recheck');
  assert.match(d.html(), /費用明細待查核/);
  assert.ok(d.m.ui.state.actions.includes('permissions'));
});

test('費用依核對結果列出合約期間、包含量和超額費率，未核實的費率不得當成零元', async () => {
  const fee = { id: 'fee-1', contract_version_id: 'contract-1', version: 'v3', usage_kind: '通知',
    usage_quantity: '1', unit: '則', included: '30', position: '31', occurred_at: storeAt,
    effective_at: '2026-01-01T00:00:00Z', expires_at: '2027-01-01T00:00:00Z',
    rate_minor_units: '12', amount_minor_units: '12', currency: 'TWD', currency_scale_ref: 'twd-v1',
    issues: [], source_id: 'private-source' };
  const billing = { before: storeEnd, usage: [], settlements: [], missing_count: 0,
    fees: [fee, { ...fee, id: 'fee-2', issues: ['UNVERIFIABLE'], rate_minor_units: '7777' }] };
  const d = await openStore('settings', { ...roster(), billing });
  for (const value of ['contract-1', 'v3', fee.effective_at, fee.expires_at, '包含 30 則', '第 31 則',
    '超額單價 12 TWD', '費率待核對']) assert.ok(d.html().includes(value), value);
  assert.doesNotMatch(d.html(), /7777|超額單價 0/);
  assert.doesNotMatch(JSON.stringify(d.m.ui.state), /private-source/);
});

test('通知偏好只允許已核實的本人用途，沒有權源、唯讀或逾時不會提供寫入動作', async () => {
  for (const [row, context] of [[null, {}], [preference({ expires_at: storeAt }), {}],
    [preference(), { capabilities: ['workbench:read'] }],
    [preference({ state: 'WITHDRAWN', expires_at: null, change: null }), {}]]) {
    const x = await openStore('settings', { ...roster(), notification_preferences: row ? [row] : [] }, context);
    assert.match(x.html(), /目前只能查閱|尚無可核對的本人渠道及用途/);
    assert.doesNotMatch(x.html(), /data-act="notifications"/);
    await x.m.handle('notifications', row?.version);
    assert.equal(x.calls.length, 2);
  }
});

test('通知設定拒絕異店、代簽、用途不實、渠道不明、混淆必要性的投影', async () => {
  for (const patch of [{ tenant_id: 'B' }, { actor_id: 'staff-2' }, { channel: 'private:contact' },
    { purpose: 'OTHER' }, { revision: 0 }, { state: 'WITHDRAWN' }, { change: 'GRANTED' },
    { expires_at: null }, { state: 'EXPIRED', change: 'GRANTED' }]) {
    const x = await openStore('settings', { ...roster(), notification_preferences: [preference(patch)] });
    assert.equal(x.m.ui.state.phase, 'ERROR');
    assert.doesNotMatch(x.html(), /private:contact|data-act="notifications"/);
  }
  const invalid = await openStore('settings', { ...roster(),
    notification_purposes: [{ purpose: 'MARKETING', required: true, count: 6 }] });
  assert.equal(invalid.m.ui.state.phase, 'ERROR');
  const dup = await openStore('settings', { ...roster(),
    notification_preferences: [preference(), preference({ version: 'c'.repeat(64) })] });
  assert.equal(dup.m.ui.state.phase, 'ERROR');
});

test('本人通知保存前明示確認，請求不含渠道身分、用途、到期或他人識別', async () => {
  const row = preference({ channel_id: 'private:contact', connector_account_id: 'protected-account' });
  const x = await openStore('settings', { ...roster(), notification_preferences: [row] });
  assert.doesNotMatch(x.html() + JSON.stringify(x.m.ui.state), /private:contact|protected-account/);
  await x.click('notifications', row.version);
  assert.match(x.e('store-error').textContent, /請核對本人的渠道/);
  const body = { change: 'WITHDRAWN', expected_version: row.version };
  for (const change of [{ change: 'GRANTED' }, { expected_version: x.data.version }, { actor_id: 'staff-2' },
    { channel_id: 'other' }, { purpose: 'SERVICE' }, { expires_at: storeEnd }]) {
    await assert.rejects(x.m.ui.submit(x.m.ui.state.token, 'notifications', { ...body, ...change }));
  }
  assert.equal(x.calls.length, 2);
  x.e('notice-' + row.version).checked = true;
  x.srv.addRoute(notificationPath, () => {
    const next = preference({ version: 'c'.repeat(64), revision: 4, change: 'GRANTED', state: 'WITHDRAWN' });
    x.data.notification_preferences = [next];
    return storeJson({ status: next.state, version: next.version, revision: next.revision });
  });
  await x.click('notifications', row.version);
  assert.equal(x.calls.at(-2).path, notificationPath);
  assert.deepEqual(JSON.parse(x.calls.at(-2).body), body);
  assert.equal(x.calls.at(-1).path, '/v1/settings');
  assert.match(x.html(), /已核對LINE · 行銷訊息，目前已撤回/);
  assert.match(x.html(), /重新同意以LINE接收行銷訊息，期限至/);
});

test('重讀後用途、渠道或版本不一致不能當作本次偏好已保存', async () => {
  for (const patch of [{ purpose: 'SERVICE' }, { channel: 'WEB' }, { revision: 5 }]) {
    const row = preference();
    const x = await openStore('settings', { ...roster(), notification_preferences: [row] });
    x.e('notice-' + row.version).checked = true;
    x.srv.addRoute(notificationPath, () => {
      const next = preference({ version: 'b'.repeat(64), revision: 4, change: 'GRANTED', state: 'WITHDRAWN', ...patch });
      x.data.notification_preferences = [next];
      return storeJson({ status: next.state, version: next.version, revision: next.revision });
    });
    await x.click('notifications', row.version);
    assert.match(x.html(), /沒有查到同一渠道及用途/);
    assert.doesNotMatch(x.html(), /已核對LINE|已核對網站/);
  }
});

test('通知同意的回覆中斷只查核目前版本，同版人工重試沿用原鍵，過版後沒有重試', async () => {
  const row = preference();
  const x = await openStore('settings', { ...roster(), notification_preferences: [row] });
  x.e('notice-' + row.version).checked = true;
  x.srv.addRoute(notificationPath, () => { throw new Error('回應中斷'); });
  await x.click('notifications', row.version);
  assert.equal(x.calls.at(-1).path, '/v1/settings');
  assert.match(x.html(), /待查核的選擇　撤回同意　LINE · 行銷訊息/);
  const first = x.calls.at(-2);
  x.data.notification_preferences = [];
  await x.click('resend-store');
  assert.deepEqual(x.calls.at(-2), first);
  assert.match(x.html(), /無法從最新狀態判定/);
  assert.doesNotMatch(x.html(), /已核對LINE|resend-store/);
});

test('受管選店 A→B→A 切店時三組讀寫均附 X-Store-Snapshot 且舊店版本失效', async () => {
  const views = ['settings', 'connection', 'rules'];
  const ctxA1 = { ...managedA, actor_id: 'staff-1', available_views: views, store_snapshot: '1'.repeat(64),
    store_choices: [{ tenant_id: 'B', label: '山海', selection_id: '2'.repeat(32) }] };
  const ctxB = { ...managedB, actor_id: 'staff-1', available_views: ['connection'], store_snapshot: '3'.repeat(64),
    store_choices: [{ tenant_id: 'A', label: '海行', selection_id: '4'.repeat(32) }] };
  const ctxA2 = { ...managedA, actor_id: 'staff-1', available_views: views, store_snapshot: '5'.repeat(64),
    store_choices: [{ tenant_id: 'B', label: '山海', selection_id: '6'.repeat(32) }] };
  const contexts = [ctxA1, ctxB, ctxA2];
  let idx = 0;
  const snapshots = [];
  const managed = application(async (path, options = {}) => {
    if (path === '/v1/context') {
      if (options.method === 'POST') idx++;
      return storeJson(contexts[idx]);
    }
    snapshots.push([path, options.method ?? 'GET', options.headers?.['X-Store-Snapshot']]);
    if (path === '/v1/settings') return storeJson(roster());
    if (path === '/v1/connection') return storeJson(channels());
    if (path === '/v1/rules') return storeJson({ rules: [standingRule()] });
    if (path === '/v1/connection/pause') return storeJson({ status: 'PAUSED', revision: 2 });
    throw new Error('unexpected ' + path);
  });
  const ui = new Interaction();
  await ui.connect(managed, 'staff');
  for (const group of views) {
    await ui.open({ group });
    assert.equal(snapshots.at(-1)[2], ctxA1.store_snapshot);
  }
  await ui.switchStore(managed, ctxA1.store_choices[0].selection_id);
  await assert.rejects(() => ui.open({ group: 'settings' }).then(() => {
    assert.equal(ui.state.error?.code, 'CAPABILITY_UNAVAILABLE');
    throw ui.state.error;
  }), { code: 'CAPABILITY_UNAVAILABLE' });
  await ui.open({ group: 'connection' });
  assert.equal(snapshots.at(-1)[2], ctxB.store_snapshot);
  await ui.switchStore(managed, ctxB.store_choices[0].selection_id);
  await ui.open({ group: 'connection' });
  assert.equal(snapshots.at(-1)[2], ctxA2.store_snapshot);
  const { token } = ui.state;
  await ui.submit(token, 'pause', { account_id: 'ota-1', operation: 'publication.update', expected_version: 'account-1' });
  assert.deepEqual(snapshots.at(-1), ['/v1/connection/pause', 'POST', ctxA2.store_snapshot]);
});

test('J-01 正常（受管導入、多業態確認與同步）', async () => {
  const ui = new Interaction();
  const sent = [];
  let rev = 0;
  let state = { revision: 0, milestone: 'SCOPE', state: 'EMPTY' };
  const client = application(async (path, options = {}) => {
    if (path === '/v1/context') return response(onboardingManager);
    sent.push([path, options.method ?? 'GET', options.body && JSON.parse(options.body), options.headers]);
    if (options.method === 'POST') {
      const body = JSON.parse(options.body);
      rev += 1;
      if (body.action === 'START') {
        state = { ...onboardingFixture(), revision: rev, services: body.args.services, work: body.args.work,
          verticals: { dive: { name: 'dive', version: 'v1', status: 'DRAFT', owner_scope: { tenant_id: 'A', merchant_id: 'A' },
            capacity_model: null, basis: [], conflicts: [] } } };
      } else if (body.action === 'CONFIRM_VERTICAL') {
        state = { ...state, revision: rev, verticals: { dive: { ...state.verticals.dive, version: 'v2',
          status: 'CONFIRMED', capacity_model: body.args.capacity_model } } };
      }
      return response({ revision: rev, detail: {} });
    }
    return response(state);
  });
  await ui.connect(client, 'staff');
  await ui.open({ group: 'onboarding' });
  assert.equal(ui.state.phase, 'EMPTY');
  const start = { action: 'START', channel: 'DIRECT', expected_revision: 0, args: { services: ['lodging', 'dive'], work: ['faq', 'booking'] } };
  await ui.submit(ui.state.token, 'onboard', start);
  assert.ok(sent.at(-1)[3]['Idempotency-Key']);
  await ui.refresh();
  assert.equal(ui.state.version, '1');
  const confirm = { action: 'CONFIRM_VERTICAL', channel: 'DIRECT', expected_revision: 1,
    args: { vertical: 'dive', expected_vertical_version: 'v1', capacity_model: 'TIMESLOT' } };
  await ui.submit(ui.state.token, 'onboard', confirm);
  await ui.refresh();
  assert.equal(ui.state.version, '2');
  assert.equal(ui.state.data.verticals.dive.status, 'CONFIRMED');
});

test('J-01 例外（跨渠道版本過期與缺項衝突，須同步並寫後重讀）', async () => {
  const ui = new Interaction();
  let state = { ...onboardingFixture(), revision: 2, services: ['dive'],
    verticals: { dive: { name: 'dive', version: 'v1', status: 'DRAFT', owner_scope: { tenant_id: 'A', merchant_id: 'A' },
      capacity_model: null, basis: [], conflicts: [] } },
    stale_verticals: { dive: { channel_version: 'v1', latest_version: 'v2', latest_status: 'CONFIRMED', next_step: 'SYNC_VERTICAL' } },
    questions_to_ask: [{ field: 'booking', reason: 'MISSING_LIVE_SOURCE', detail: '缺少即時來源', evidence_refs: [] }] };
  const client = application(async (path, options = {}) => {
    if (path === '/v1/context') return response(onboardingManager);
    if (options.method === 'POST') {
      const body = JSON.parse(options.body);
      assert.equal(body.action, 'SYNC_VERTICAL');
      state = { ...state, revision: 3, stale_verticals: {}, verticals: {
        dive: { ...state.verticals.dive, version: 'v2', status: 'CONFIRMED', capacity_model: 'TIMESLOT' } } };
      return response({ revision: 3, detail: { synced: { dive: { from_version: 'v1', to_version: 'v2', status: 'CONFIRMED' } } } });
    }
    return response(state);
  });
  await ui.connect(client, 'staff');
  await ui.open({ group: 'onboarding' });
  await ui.submit(ui.state.token, 'onboard', { action: 'SYNC_VERTICAL', channel: 'DIRECT', expected_revision: 2, args: { vertical: 'dive' } });
  await ui.refresh();
  assert.equal(ui.state.version, '3');
  assert.deepEqual(ui.state.data.stale_verticals, {});
  assert.equal(ui.state.data.verticals.dive.status, 'CONFIRMED');
  assert.equal(ui.state.data.questions_to_ask[0].reason, 'MISSING_LIVE_SOURCE');
});

test('導入入口拒絕假注入，已移除的舊動作、萬用渠道與無效命令遭拒收', async () => {
  assert.deepEqual(Object.keys(groups.onboarding), ['onboard']);
  for (const fakeAct of ['importSource', 'retry']) {
    assert.throws(() => validate('onboarding', fakeAct, { source: '官網' }), { code: 'INVALID_REQUEST' });
  }
  for (const bad of [
    { action: 'REFRESH_QUESTIONS', channel: 'DIRECT', expected_revision: 1, args: {} },
    { action: 'CONFIRM_VERTICAL', channel: '*', expected_revision: 1, args: {} },
    { action: 'ADVANCE', channel: 'DIRECT', expected_revision: 1, args: {}, extra: 1 },
    ...['seller', 'fulfiller', 'collector', 'issuer', 'notifier', 'collection', 'fulfillment',
      'breakfast', 'transfer', 'meeting', 'description', 'table_availability'].map(field => ({
      action: 'CONFIRM', channel: 'DIRECT', expected_revision: 1, args: { field, answer_ref: '任意文字' },
    })),
  ]) {
    assert.throws(() => validate('onboarding', 'onboard', bad));
  }
  for (const command of ['RECONCILE_SOURCE', 'WITHDRAW_SOURCE', 'REPLAY_SOURCE', 'REFRESH_QUESTIONS']) {
    const args = command === 'WITHDRAW_SOURCE' ? { ...versionedDocument, reason: '過期' } : versionedDocument;
    const body = { action: command, channel: 'LINE', expected_revision: 3, args };
    validate('onboarding', 'onboard', body);
    for (const patch of [{ revision: 0 }, { revision: '7' }, { revision: true }, { revision: 1.5 },
      { revision: Number.MAX_SAFE_INTEGER + 1 }, { source_id: '顯示編號' }, { run_id: '決定題庫' },
      { tenant_id: 'A' }, { ingestion_connector: true }, { reason: '  ' }, { expected_version: '   ' }]) {
      assert.throws(() => validate('onboarding', 'onboard', { ...body, args: { ...args, ...patch } }));
    }
    const withoutVersion = { ...args };
    delete withoutVersion.expected_version;
    assert.throws(() => validate('onboarding', 'onboard', { ...body, args: withoutVersion }), { code: 'INVALID_REQUEST' });
    if (command === 'WITHDRAW_SOURCE') {
      assert.throws(() => validate('onboarding', 'onboard', { ...body, args: versionedDocument }));
      assert.throws(() => validate('onboarding', 'onboard', { ...body, args: { ...versionedDocument, reason: 'x'.repeat(501) } }),
        { code: 'INVALID_REQUEST' });
    }
  }
  let injectedCalled = false;
  let fetched = false;
  const client = application(async path => {
    if (path === '/v1/context') return response(onboardingManager);
    fetched = true;
    assert.equal(path, '/v1/onboarding?channel=DIRECT');
    return response(onboardingFixture());
  }, {
    onboarding: {
      read: async () => { injectedCalled = true; return { data: { fake: true }, version: '1', actions: [] }; },
      command: async () => { injectedCalled = true; return { fake: true }; },
    },
  });
  const ui = new Interaction();
  await ui.connect(client, 'staff');
  await ui.open({ group: 'onboarding' });
  assert.equal(injectedCalled, false);
  assert.equal(fetched, true);
  assert.equal(ui.state.version, '3');
  await assert.rejects(client.read(onboardingManager, { group: 'onboarding', query: { channel: '*' } }), { code: 'UNSUPPORTED_FILTER' });
  await assert.rejects(client.read(onboardingManager, { group: 'onboarding', id: 'x' }), { code: 'UNSUPPORTED_FILTER' });
});

test('導入權限門檻：無 available_views、無 actor_id、非主管角色零請求拒收，唯讀主管無寫入', async () => {
  for (const context of [
    { ...merchant, available_views: [] },
    { ...onboardingManager, actor_id: undefined },
    { ...onboardingManager, capabilities: ['workbench:write'] },
    { ...merchant, subject_kind: 'PARTNER', available_views: ['onboarding'] },
  ]) {
    let calls = 0;
    const client = application(async path => {
      if (path === '/v1/context') return response(context);
      calls += 1;
      return response(onboardingFixture());
    });
    const ui = new Interaction();
    await ui.connect(client, 'staff');
    await ui.open({ group: 'onboarding' });
    assert.equal(calls, 0);
    assert.deepEqual(ui.state.actions, []);
  }
  const client = application(async path => response(path === '/v1/context'
    ? { ...onboardingManager, capabilities: ['workbench:read'] }
    : onboardingFixture()));
  const ui = new Interaction();
  await ui.connect(client, 'staff');
  await ui.open({ group: 'onboarding' });
  assert.equal(ui.state.phase, 'READY');
  assert.deepEqual(ui.state.actions, []);
});

async function documentContract() {
  const route = { group: 'onboarding', query: { channel: 'LINE' } };
  const command = { action: 'onboard', version: '3', key: 'source-key',
    body: { action: 'RECONCILE_SOURCE', channel: 'LINE', expected_revision: 3, args: versionedDocument } };
  const receipt = sourceReceipt();
  const source = { ...receipt.source, status: 'SUCCEEDED', retryable: false };
  let view = documentFixture(), result = { revision: 3, source };
  const requests = [];
  const client = application(async (path, options) => {
    requests.push([path, options.method]);
    return response(options.method === 'GET' ? view : result);
  }, { onboarding: { command: () => assert.fail('不可由注入的領域代送') } });
  const send = () => client.command(onboardingManager, route, command);
  assert.deepEqual(await send(), result);
  assert.deepEqual(requests, [['/v1/onboarding?channel=LINE', 'GET'], ['/v1/onboarding/commands', 'POST']]);
  const skipped = { ...documentRef, index_state: 'WITHDRAW_PENDING', status: 'SKIPPED_WITHDRAWN', retryable: false };
  result = { revision: 3, source: skipped };
  assert.deepEqual(await send(), result);
  for (const patch of [{ revision: 8 }, { retryable: true }, { index_change: source.index_change }]) {
    result = { revision: 3, source: { ...skipped, ...patch } };
    await assert.rejects(send(), { code: 'INVALID_RESPONSE' });
  }
  for (const patch of [{ revision: 4 }, { detail: {} }, { source: null }, { channel: 'WEB' }]) {
    result = { revision: 3, source, ...patch };
    await assert.rejects(send(), { code: 'INVALID_RESPONSE' });
  }
  const event = source.index_change;
  for (const patch of [
    { source_id: crypto.randomUUID() }, { revision: 8 }, { revision: '7' }, { index_state: 'DELETED' },
    { status: 'UNKNOWN' }, { index_change: null }, { retryable: 'false' }, { index_change_error: 'fail' },
    { tenant_id: 'B' }, { channel: 'WEB' }, { index_change: { ...event, status: 'INCOMPLETE' } },
    { index_change: { ...event, measurement: { ...event.measurement, run_id: event.measurement.run_id + 'x' } } },
    { index_change: { ...event, measurement: { ...event.measurement, token: '不可顯示' } } },
    { index_change: { ...event, measurement: { ...event.measurement, errors: ['TimeoutError'] } } },
    { index_change: { ...event, measurement: { ...event.measurement, incomplete: event.measurement.measured } } },
  ]) {
    result = { revision: 3, source: { ...source, ...patch } };
    await assert.rejects(send(), { code: 'INVALID_RESPONSE' });
  }
  requests.length = 0;
  for (const update of [
    data => data.revision++,
    data => data.documents = [],
    data => delete data.documents,
    data => data.documents[0].revision++,
    data => data.documents[0].version = 'doc-v2',
    data => data.documents[0].actions = [],
    data => data.can_change = false,
    data => data.documents[0].vertical = 'agency',
  ]) {
    view = documentFixture();
    update(view);
    await assert.rejects(send(), { code: update.toString().includes('can_change') || update.toString().includes('vertical') ? 'INVALID_SOURCE' : 'STALE_FORM' });
  }
  view = documentFixture();
  view.scope.tenant_id = 'B';
  await assert.rejects(send(), { code: 'INVALID_RESPONSE' });
  view = documentFixture();
  view.channel = 'WEB';
  await assert.rejects(send(), { code: 'INVALID_RESPONSE' });
  assert.equal(requests.some(([, method]) => method === 'POST'), false);
}

async function checkLostIndexResponse() {
  const route = { group: 'onboarding', query: { channel: 'LINE' } };
  const replay = { action: 'REPLAY_SOURCE', channel: 'LINE', expected_revision: 3, args: versionedDocument };
  for (const action of ['RECONCILE_SOURCE', 'REPLAY_SOURCE']) {
    for (const index_state of ['PENDING', 'LAGGING', 'FAILED']) {
      const ui = new Interaction(), posts = [];
      const client = application(async (path, { method, body }) => {
        if (path === '/v1/context') return response(onboardingManager);
        if (method === 'GET') return response(documentFixture({ index_state, actions: ['RECONCILE_SOURCE', 'WITHDRAW_SOURCE'] }));
        posts.push(JSON.parse(body));
        if (posts.length === 1) {
          if (action === 'RECONCILE_SOURCE') throw new Error('對帳回應遺失');
          return response({}, 503);
        }
        return response({ revision: 3, source: { ...documentRef, index_state,
          status: 'NOT_ELIGIBLE', retryable: false, index_change: null } });
      });
      await ui.connect(client, 'merchant');
      await ui.open(route);
      const original = { ...replay, action };
      await ui.submit(ui.state.token, 'onboard', original);
      assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
      await ui.refresh();
      assert.ok(ui.state.canCheckSource);
      assert.deepEqual(ui.state.actions, []);
      await assert.rejects(ui.resend(ui.state.token), { code: 'STALE_FORM' });
      await ui.checkSource(ui.state.token);
      assert.equal(ui.state.receipt.source.status, 'NOT_ELIGIBLE');
      await ui.refresh();
      assert.deepEqual(posts, [original, replay]);
      assert.equal(ui.state.pending, undefined, `${action} / ${index_state}`);
      assert.deepEqual(ui.state.actions, ['onboard']);
    }
  }
  for (const index_state of ['PENDING', 'LAGGING']) {
    const ui = new Interaction(), posts = [];
    let withdrawn = false;
    const client = application(async (path, { method, body }) => {
      if (path === '/v1/context') return response(onboardingManager);
      if (method === 'GET') {
        return response(documentFixture(withdrawn
          ? { index_state: 'DELETED', revoked_at: '2026-12-21T00:00:00Z', state: 'WITHDRAWN', actions: [], version: 'doc-v2' }
          : { index_state, actions: ['RECONCILE_SOURCE', 'WITHDRAW_SOURCE'] }));
      }
      posts.push(JSON.parse(body));
      if (posts.length === 1) throw new Error('撤回回應遺失');
      if (!withdrawn) {
        return response({ revision: 3, source: { ...documentRef, index_state,
          status: 'NOT_ELIGIBLE', retryable: false, index_change: null } });
      }
      return response(sourceReceipt('DELETED', 'UNCHANGED'));
    });
    await ui.connect(client, 'merchant');
    await ui.open(route);
    const original = { action: 'WITHDRAW_SOURCE', channel: 'LINE', expected_revision: 3,
      args: { ...versionedDocument, reason: '下架' } };
    await ui.submit(ui.state.token, 'onboard', original);
    assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
    await ui.refresh();
    assert.equal(ui.state.canCheckSource, true);
    assert.equal(ui.state.previousChange, undefined);
    assert.deepEqual(ui.state.actions, []);
    await ui.checkSource(ui.state.token);
    assert.equal(ui.state.receipt.source.status, 'NOT_ELIGIBLE');
    await ui.refresh();
    assert.equal(ui.state.canCheckSource, true);
    assert.equal(ui.state.pending.body.action, 'WITHDRAW_SOURCE');
    assert.deepEqual(ui.state.actions, []);
    withdrawn = true;
    await ui.refresh();
    await ui.checkSource(ui.state.token);
    assert.equal(ui.state.receipt.source.index_state, 'DELETED');
    await ui.refresh();
    assert.equal(ui.state.pending, undefined);
    assert.deepEqual(ui.state.actions, ['onboard']);
    assert.deepEqual(posts, [original, replay, { ...replay, args: { ...documentRef, expected_version: 'doc-v2' } }]);
  }
}

async function documentSelection({ relogin = false, missing = false } = {}) {
  const ui = new Interaction();
  const route = { group: 'onboarding', query: { channel: 'LINE' } };
  const withdrawal = { action: 'WITHDRAW_SOURCE', channel: 'LINE', expected_revision: 3,
    args: { ...versionedDocument, reason: '停止使用' } };
  const choices = { A: 'a'.repeat(32), B: 'b'.repeat(32) };
  const posts = [], wait = deferred();
  let tenant = 'A', selection = 1, allowed = true, withheld = false, pause = false;
  let login = 'e'.repeat(32);
  const client = application(async (path, { method, body, headers }) => {
    if (path === '/v1/context') {
      if (method === 'POST') {
        tenant = JSON.parse(body).selection_id === choices.A ? 'A' : 'B';
        selection++;
      }
      const other = tenant === 'A' ? 'B' : 'A';
      return response({ ...onboardingManager, tenant_id: tenant, login_ref: login,
        ...(allowed ? {} : { capabilities: ['workbench:read'] }),
        store_label: tenant, store_snapshot: String(selection).repeat(64),
        store_choices: [{ tenant_id: other, label: other, selection_id: choices[other] }] });
    }
    assert.equal(headers['X-Store-Snapshot'], String(selection).repeat(64));
    if (path === '/v1/workbench/home') return response({ items: [] });
    if (method === 'GET') {
      if (pause) await wait.promise;
      const view = documentFixture(withheld
        ? { index_state: 'WITHDRAW_PENDING', revoked_at: '2026-12-21T00:00:00Z',
          state: 'WITHDRAWN', actions: ['REFRESH_QUESTIONS'], version: 'doc-v2' }
        : {});
      if (withheld) {
        Object.assign(view, { sources: [], answers: [], ...(missing && { documents: [] }) });
      }
      if (tenant !== 'A') Object.assign(view, { sources: [], answers: [], documents: [] });
      if (!allowed) {
        view.can_change = false;
        view.documents = view.documents.map(doc => ({ ...doc, actions: [] }));
      }
      view.scope = { tenant_id: tenant, merchant_id: tenant };
      return response(view);
    }
    posts.push(JSON.parse(body));
    if (!withheld) {
      withheld = true;
      throw new Error('撤回回應遺失');
    }
    return response(sourceReceipt('DELETED', 'UNCHANGED'));
  });
  await ui.connect(client, 'merchant');
  await ui.open(route);
  assert.equal(ui.state.data.documentTargets, undefined);
  pause = true;
  const beforePost = ui.submit(ui.state.token, 'onboard', withdrawal);
  ui.logout();
  wait.resolve();
  await beforePost;
  assert.deepEqual(posts, []);
  pause = false;
  await ui.connect(client, 'merchant');
  await ui.open(route);
  await ui.submit(ui.state.token, 'onboard', withdrawal);
  await ui.refresh();
  assert.equal(ui.state.canCheckSource, missing ? undefined : true);
  if (relogin) {
    if (missing) {
      assert.equal(ui.state.previousChange, true);
      assert.equal(ui.state.pending, undefined);
    }
    ui.logout();
    login = 'f'.repeat(32);
    selection++;
    await ui.connect(client, 'merchant');
    await ui.open(route);
    assert.equal(ui.state.data.documentTargets, undefined);
    if (missing) {
      assert.deepEqual(ui.state.data.documents, []);
      assert.equal(ui.state.previousChange, undefined);
      assert.deepEqual(ui.state.actions, ['onboard']);
      assert.equal(ui.state.pending, undefined);
      await assert.rejects(ui.checkSource(ui.state.token), { code: 'STALE_FORM' });
      await assert.rejects(ui.submit(ui.state.token, 'onboard', withdrawal), { code: 'STALE_FORM' });
      assert.deepEqual(posts, [withdrawal]);
      return;
    }
    assert.equal(ui.state.canCheckSource, true);
    assert.equal(ui.state.pending.body.args.reason, undefined);
    await ui.checkSource(ui.state.token);
    assert.equal(ui.state.receipt.source.index_state, 'DELETED');
    assert.deepEqual(posts, [
      withdrawal,
      { ...withdrawal, action: 'REPLAY_SOURCE', args: { ...documentRef, expected_version: 'doc-v2' } },
    ]);
    return;
  }
  await ui.switchStore(client, choices.B);
  await ui.open(route);
  assert.deepEqual(ui.state.data.documents, []);
  assert.equal(ui.state.pending, undefined);
  await ui.switchStore(client, choices.A);
  allowed = false;
  await ui.recheckContext();
  await ui.open(route);
  assert.equal(ui.state.pending, undefined);
  assert.equal(ui.state.canCheckSource, undefined);
  assert.deepEqual(ui.state.actions, []);
  assert.deepEqual(ui.state.data.documents[0].actions, []);
  await assert.rejects(ui.checkSource(ui.state.token), { code: 'STALE_FORM' });
  allowed = true;
  await ui.recheckContext();
  await ui.open(route);
  await ui.checkSource(ui.state.token);
  assert.equal(ui.state.receipt.source.index_state, 'DELETED');
  assert.deepEqual(posts, [
    withdrawal,
    { ...withdrawal, action: 'REPLAY_SOURCE', args: { ...documentRef, expected_version: 'doc-v2' } },
  ]);
}

test('導入收據驗遞增版與 detail，文件收據驗原版、來源、渠道及分項量測，拒絕跨店和敏感欄位', async () => {
  await documentContract();
  await documentSelection();
  await documentSelection({ relogin: true });
  await documentSelection({ relogin: true, missing: true });
  await checkLostIndexResponse();
  for (const badReceipt of [
    { revision: 9, detail: {} }, { revision: 4 }, { revision: 4, detail: {}, source: {} },
    { revision: 4, detail: {}, question_bank_refresh: [sourceReceipt().source, {}] },
    { revision: 4, detail: { tenant_id: 'B' } },
    { revision: 4, detail: { api_key: 'leak' } },
  ]) {
    const client = application(async (path, options = {}) => {
      if (path === '/v1/context') return response(onboardingManager);
      if (options.method === 'POST') return response(badReceipt);
      return response(onboardingFixture());
    });
    await assert.rejects(
      client.command(onboardingManager, { group: 'onboarding' }, {
        action: 'onboard', version: '3', key: 'k-1',
        body: { action: 'ADVANCE', channel: 'DIRECT', expected_revision: 3, args: {} },
      }),
      { code: 'INVALID_RESPONSE' },
    );
  }
});
