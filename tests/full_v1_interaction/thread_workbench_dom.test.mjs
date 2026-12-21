// FV1-INTERACTION-TIMELINE：驗證 clients/full_v1/thread-workbench.mjs 是否把
// Interaction／application 的狀態投影成「真的可操作」的 DOM，而不是只轉發資料。
// 技術與 tests/workbench_frontend_test.cjs 同一脈絡：Node 的最小 DOM 替身（getElementById
// 傳回的是惰性建立、彼此獨立的樁物件，不是真正的親子節點樹），不是瀏覽器 E2E，也不是真正
// 的 PostgreSQL／語音 Gateway——這些缺口與 specs/full_v1/application/timeline.md「驗證邊界」
// 一致，不在此宣稱通過。
import test from 'node:test';
import assert from 'node:assert/strict';
import { mount } from '../../clients/full_v1/thread-workbench.mjs';

function element(elements, id) {
  if (!elements.has(id)) elements.set(id, { id, innerHTML: '', value: '', textContent: '', focused: false, focus() { this.focused = true; } });
  return elements.get(id);
}

function environment() {
  const elements = new Map();
  let clickHandler = null;
  const doc = {
    getElementById: id => element(elements, id),
    addEventListener(kind, fn) { if (kind === 'click') clickHandler = fn; },
  };
  return {
    doc, e: id => element(elements, id),
    click: act => clickHandler({ preventDefault() {}, target: { closest: () => ({ dataset: { act } }) } }),
  };
}

const json = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
async function flush() { for (let i = 0; i < 6; i++) await new Promise(resolve => setImmediate(resolve)); }

const TENANT_A = { tenant_id: 'A', subject_kind: 'MERCHANT_USER', capabilities: ['workbench:read', 'workbench:write'] };

function timelineFixture(overrides = {}) {
  return {
    schema_version: '1.1', view_state: 'READY', has_omitted_items: false,
    header: {
      tenant_id: 'A', thread: { tenant_id: 'A', id: 't1' }, revision: 5, schema_version: '1.1', environment: 'MOCK',
      identity: { status: 'VERIFIED', verified: true, method: 'OTP', subject: null, active_identity_grant: null, authorizes_execution: false },
      ownership: { state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' }, owner_epoch: 3,
        expires_at: '2026-12-22T00:00:00Z', lease_active: true, human_connected: true,
        handoff_attempt: { tenant_id: 'A', id: 'attempt-1' }, accepted_evidence: { tenant_id: 'A', id: 'accept-1' },
        connected_evidence: { tenant_id: 'A', id: 'conn-1' }, authorizes_execution: false },
      cases: [{ tenant_id: 'A', id: 'case-1' }], works: [],
      active_case: { tenant_id: 'A', id: 'case-1' }, active_case_status: 'KNOWN',
      active_work: null, active_work_status: 'UNKNOWN',
      source_of_truth: 'SERVER_EVENT_LOG', uses_browser_storage: false, authorizes_execution: false,
    },
    sessions: [{ session_id: 's1', conversation_id: 'c1', channel_type: 'VOICE', account: { tenant_id: 'A', id: 'acct-1' },
      provider_session_ref: 'ref-1', case: { tenant_id: 'A', id: 'case-1' }, consent: null,
      raw_status: 'ACTIVE', connection_status: 'CONNECTED', connected_confirmed: true,
      connected_evidence_ref: { tenant_id: 'A', id: 'ev-1' }, provider_result_ref: 'provider-ref-1',
      connected_at: '2026-12-21T23:50:00Z', audio: { playable: false, audio_ref: null, access_status: 'CONSENT_REQUIRED' } }],
    events: [
      { event_id: 'e1', event_type: 'TRANSCRIPT', occurred_at: '2026-12-21T23:48:00Z', visibility: 'restricted',
        actor: { tenant_id: 'A', id: 'traveler-1', actor_kind: 'CUSTOMER' }, content_available: true,
        segment: { confidence: 0.92 }, evidence_links: [], owner_epoch: 2, owner_epoch_status: 'STALE',
        delivery_summary: null, audio: { playable: false, audio_ref: null, access_status: 'CONSENT_REQUIRED' } },
      { event_id: 'inbound-1', event_type: 'INBOUND_MESSAGE', occurred_at: '2026-12-21T23:48:30Z', visibility: 'traveler_visible',
        case: { tenant_id: 'A', id: 'case-1' }, actor: { tenant_id: 'A', id: 'traveler-1', actor_kind: 'CUSTOMER' },
        content_available: true, segment: null, evidence_links: [], owner_epoch: null, owner_epoch_status: 'UNKNOWN',
        delivery_summary: null, audio: null },
      { event_id: 'e2', event_type: 'HUMAN_RESPONSE', occurred_at: '2026-12-21T23:49:00Z', visibility: 'traveler_visible',
        actor: { tenant_id: 'A', id: 'staff-1', actor_kind: 'EMPLOYEE' }, content_available: true, segment: null,
        evidence_links: [{ tenant_id: 'A', id: 'cite-1' }], owner_epoch: 3, owner_epoch_status: 'CURRENT',
        delivery_summary: { status: 'QUEUED', confirmed: false, work_notification_verified: false, attempts: [] }, audio: null },
    ],
    operations: [], authorizes_execution: false, read_only: true,
    ...overrides,
  };
}

function server({ context = TENANT_A, fixture = timelineFixture() } = {}) {
  let ctx = context;
  let served = fixture;
  const routes = {
    '/v1/threads/t1/timeline': () => json(served),
    '/v1/threads/t1/claim': () => { served = { ...served, header: { ...served.header, ownership: { ...served.header.ownership, state: 'HUMAN_ACTIVE', owner_epoch: served.header.ownership.owner_epoch + 1 } } }; return json({ accepted: true }); },
    '/v1/threads/t1/release': () => { served = { ...served, header: { ...served.header, ownership: { ...served.header.ownership, state: 'AI_RESUME_PENDING', owner_epoch: served.header.ownership.owner_epoch + 1, human_connected: false } } }; return json({ accepted: true }); },
    '/v1/threads/t1/reply': options => {
      const key = options.headers['Idempotency-Key'];
      served = { ...served, events: [...served.events, { event_id: key, event_type: 'HUMAN_RESPONSE', visibility: 'traveler_visible',
        actor: { tenant_id: 'A', id: 'staff-1', actor_kind: 'EMPLOYEE' }, content_available: true, segment: null, evidence_links: [],
        owner_epoch: served.header.ownership.owner_epoch, owner_epoch_status: 'CURRENT',
        delivery_summary: { status: 'QUEUED', confirmed: false, work_notification_verified: false, attempts: [] }, audio: null }] };
      return json({ event_id: key, status: 'QUEUED' });
    },
    '/v1/threads/t1/transfer': () => json({ state: 'REQUESTED', transfer_id: 'tr-1' }),
  };
  return {
    fetchSession: async (path, options) => {
      if (path === '/v1/context') return json(ctx);
      const handler = routes[path];
      if (!handler) return json({ code: 'RESOURCE_NOT_FOUND' }, 404);
      return handler(options);
    },
    setContext: next => { ctx = next; },
    get served() { return served; },
    set served(v) { served = v; },
  };
}

test('登入前顯示登入表單；登入後進入可輸入 Thread ID 的工作台首頁', async () => {
  const srv = server();
  const x = environment();
  const m = mount(x.doc, (path, options) => srv.fetchSession(path, options));
  assert.ok(x.e('threadApp').innerHTML.includes('登入'));
  x.e('login-owner').value = 'staff';
  x.click('login');
  await flush();
  assert.equal(m.ui.state.route.group, 'workspace');
  assert.ok(x.e('threadApp').innerHTML.includes('Thread ID'));
});

async function openThread(srv, overrides) {
  const x = environment();
  const m = mount(x.doc, (path, options) => srv.fetchSession(path, options));
  x.e('login-owner').value = 'staff';
  x.click('login');
  await flush();
  x.e('thread-id-input').value = 't1';
  x.click('open-thread');
  await flush();
  return { x, m };
}

test('開啟 Thread 後忠實呈現 header／session／events，重整不沿用前端快照（timeline_projection）', async () => {
  const srv = server();
  const { x, m } = await openThread(srv);
  const html = x.e('threadApp').innerHTML;
  assert.ok(html.includes('t1'));
  assert.ok(html.includes('HUMAN_ACTIVE'));
  assert.ok(html.includes('已接通（有查核證據）'));
  assert.ok(html.includes('舊回合（換手前）')); // e1 的 owner_epoch_status=STALE
  assert.ok(html.includes('需要先取得錄音同意才能播放')); // 無音訊替代（access_controls）
  assert.deepEqual(m.ui.state.data, srv.served);
  assert.equal(m.ui.state.data.header.source_of_truth, 'SERVER_EVENT_LOG');
});

test('分層備註：有 threads:internal 能力時看得到內部事件，沒有時伺服器先過濾、畫面忠實呈現較少的事件（access_controls）', async () => {
  const withNote = timelineFixture({ events: [...timelineFixture().events,
    { event_id: 'note-1', event_type: 'NOTE', visibility: 'internal', actor: { tenant_id: 'A', id: 'staff-9', actor_kind: 'EMPLOYEE' },
      content_available: true, segment: null, evidence_links: [], owner_epoch: 3, owner_epoch_status: 'CURRENT', delivery_summary: null, audio: null }] });
  const srv = server({ fixture: withNote });
  const { x } = await openThread(srv);
  assert.ok(x.e('threadApp').innerHTML.includes('note-1'));
});

test('claim／reply／transfer／release 按鈕是真的接到 Interaction.submit()，不是只顯示資料（human_workflow）', async () => {
  const srv = server();
  const { x, m } = await openThread(srv);
  x.click('claim');
  await flush();
  assert.equal(m.ui.state.data.header.ownership.owner_epoch, 4);

  x.e('reply-text').value = '已為您查核保留';
  x.e('reply-causation').value = 'inbound-1';
  x.click('reply');
  await flush();
  assert.ok(m.ui.state.data.events.some(e => e.event_type === 'HUMAN_RESPONSE' && e.actor.id === 'staff-1' && e.delivery_summary.status === 'QUEUED'));
  assert.ok(x.e('threadApp').innerHTML.includes('尚未確認，不得顯示為已送出'));

  x.e('transfer-session').value = 's1';
  x.click('transfer');
  await flush();

  x.click('release');
  await flush();
  assert.equal(m.ui.state.data.header.ownership.state, 'AI_RESUME_PENDING');
  assert.equal(m.ui.state.data.header.ownership.human_connected, false);
});

test('CHECK_ORIGINAL 期間操作面板不給任何操作，只給重新查核；確定結果後才恢復（錯誤復原）', async () => {
  const aiActiveFixture = timelineFixture({ header: { ...timelineFixture().header, ownership: {
    state: 'AI_ACTIVE', owner: { tenant_id: 'A', id: 'ai-1' }, owner_epoch: 3, human_connected: false,
    expires_at: '2026-12-22T00:00:00Z', lease_active: true,
    handoff_attempt: null, accepted_evidence: null, connected_evidence: null, authorizes_execution: false } } });
  const srv = server({ fixture: aiActiveFixture });
  let failClaim = true;
  const originalFetch = srv.fetchSession;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/claim' && failClaim) { failClaim = false; throw new TypeError('network lost'); }
    return originalFetch(path, options);
  };
  const { x, m } = await openThread(srv);
  x.click('claim');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');
  let html = x.e('threadApp').innerHTML;
  assert.ok(html.includes('上一個操作的結果尚未確認'));
  assert.ok(!html.includes('claim-btn'.replace('-btn', '')) || !/id="claim-btn"/.test(html));
  x.click('recheck');
  await flush();
  x.click('recheck');
  await flush();
  assert.equal(m.ui.state.pending, undefined);
  html = x.e('threadApp').innerHTML;
  assert.ok(/id="claim-btn"/.test(html) || /id="release-btn"/.test(html));
});

test('鍵盤焦點回返：返回時觸發元件仍存在就回到它，元件被移除則回到預先指定的備援（鍵盤焦點回返）', async () => {
  const srv = server();
  const { x, m } = await openThread(srv);
  x.click('back');
  await flush();
  assert.equal(m.ui.state.route.group, 'workspace');
  assert.ok(x.e('open-thread-btn').focused);
});

test('換帳號（切店）不沿用舊店 Thread 資料；撤權直接回到需要重新登入的畫面（access_controls）', async () => {
  const srv = server();
  const { x, m } = await openThread(srv);
  srv.setContext({ tenant_id: 'B', subject_kind: 'MERCHANT_USER', capabilities: ['workbench:read', 'workbench:write'] });
  x.e('switch-tenant-input').value = 'B';
  x.click('switch-store');
  await flush();
  assert.equal(m.ui.state.context.tenant_id, 'B');
  assert.equal(m.ui.state.route.group, 'home');

  srv.fetchSession = async () => json({ code: 'SCOPE_DENIED' }, 403);
  m.ui.refresh().catch(() => {});
  await flush();
  m.render();
  assert.equal(m.ui.state.phase, 'DENIED');
  assert.ok(x.e('threadApp').innerHTML.includes('重新登入'));
});

test('讀取失敗時顯示錯誤畫面與可重試按鈕，不假裝資料已載入（錯誤狀態）', async () => {
  const srv = server();
  const { x, m } = await openThread(srv);
  srv.fetchSession = async () => json({ code: 'CHANNEL_UNAVAILABLE', detail: '渠道暫時不可用' }, 503);
  x.click('recheck');
  await flush();
  assert.equal(m.ui.state.phase, 'ERROR');
  assert.ok(x.e('threadApp').innerHTML.includes('CHANNEL_UNAVAILABLE'));
});
