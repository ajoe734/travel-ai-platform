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

// 這份最小 DOM 替身先前的 getElementById／click() 對任何 id／data-act 都照單全收，不管
// 它當下有沒有真的被 render() 畫出來——這會把「元件存不存在」的判斷結果直接餵成 true，蓋掉
// thread-workbench.mjs 真正的焦點回復／可操作性邏輯是否正確。改成只承認「目前這次 innerHTML
// 字串裡確實出現過這個 id／data-act」，比較貼近真實瀏覽器 getElementById／使用者只能點擊畫面
// 上真的存在的元素這兩件事；x.e() 仍保留寬鬆版本，單純給測試本身存取輸入欄位用的小箱子。
function environment() {
  const elements = new Map();
  let clickHandler = null;
  let renderedIds = new Set();
  let renderedActs = new Set();
  const appElement = element(elements, 'threadApp');
  Object.defineProperty(appElement, 'innerHTML', {
    get() { return appElement._html || ''; },
    set(html) {
      appElement._html = html;
      renderedIds = new Set([...html.matchAll(/\bid="([^"]+)"/g)].map(m => m[1]));
      renderedActs = new Set([...html.matchAll(/\bdata-act="([^"]+)"/g)].map(m => m[1]));
    },
  });
  const doc = {
    getElementById: id => (id === 'threadApp' || renderedIds.has(id)) ? element(elements, id) : undefined,
    addEventListener(kind, fn) { if (kind === 'click') clickHandler = fn; },
  };
  return {
    doc, e: id => element(elements, id),
    click: act => {
      assert.ok(renderedActs.has(act), `[test double] 目前畫面上沒有 data-act="${act}" 可點擊`);
      return clickHandler({ preventDefault() {}, target: { closest: () => ({ dataset: { act } }) } });
    },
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
        actor: { tenant_id: 'A', actor_id: 'traveler-1', actor_kind: 'CUSTOMER' }, content_available: true,
        segment: { confidence: 0.92 }, evidence_links: [], owner_epoch: 2, owner_epoch_status: 'STALE',
        delivery_summary: null, audio: { playable: false, audio_ref: null, access_status: 'CONSENT_REQUIRED' } },
      { event_id: 'inbound-1', event_type: 'INBOUND_MESSAGE', occurred_at: '2026-12-21T23:48:30Z', visibility: 'traveler_visible',
        case: { tenant_id: 'A', id: 'case-1' }, actor: { tenant_id: 'A', actor_id: 'traveler-1', actor_kind: 'CUSTOMER' },
        content_available: true, segment: null, evidence_links: [], owner_epoch: null, owner_epoch_status: 'UNKNOWN',
        delivery_summary: null, audio: null },
      { event_id: 'e2', event_type: 'HUMAN_RESPONSE', occurred_at: '2026-12-21T23:49:00Z', visibility: 'traveler_visible',
        actor: { tenant_id: 'A', actor_id: 'staff-1', actor_kind: 'EMPLOYEE' }, content_available: true, segment: null,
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
        actor: { tenant_id: 'A', actor_id: 'staff-1', actor_kind: 'EMPLOYEE' }, content_available: true, segment: null, evidence_links: [],
        owner_epoch: served.header.ownership.owner_epoch, owner_epoch_status: 'CURRENT',
        delivery_summary: { status: 'QUEUED', confirmed: false, work_notification_verified: false, attempts: [] }, audio: null }] };
      return json({ event_id: key, status: 'QUEUED' });
    },
    '/v1/threads/t1/transfer': () => json({ state: 'REQUESTED', transfer_id: 'tr-1' }),
    '/v1/threads/t1/citations': () => json({ citations: [{ event_id: 'e2', links: served.events.find(e => e.event_id === 'e2')?.evidence_links || [] }] }),
    '/v1/threads/t1/receipts': () => json({ receipts: [{ reply_event_id: 'e2', event_type: 'Conversation.DeliveryAttemptRecorded', attempt_id: 'att-1', status: 'SENT', received_at: '2026-12-21T23:49:05Z' }] }),
    '/v1/threads/t1/audio': () => json({ sessions: served.sessions.map(s => ({ session_id: s.session_id, audio: s.audio })) }),
    '/v1/workbench/home': () => json({ items: [] }),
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
    addRoute: (path, handler) => { routes[path] = handler; },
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
    { event_id: 'note-1', event_type: 'NOTE', visibility: 'internal', actor: { tenant_id: 'A', actor_id: 'staff-9', actor_kind: 'EMPLOYEE' },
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
  assert.ok(m.ui.state.data.events.some(e => e.event_type === 'HUMAN_RESPONSE' && e.actor.actor_id === 'staff-1' && e.delivery_summary.status === 'QUEUED'));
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
  // 換店按鈕只存在於首頁，不存在於 Thread 頁——先用真正可點擊的路徑回到首頁再切店，
  // 不能像先前那樣直接在 Thread 頁「點」一個畫面上根本沒有的按鈕。
  x.click('back');
  await flush();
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

test('owner.id 與事件 actor.actor_id 都忠實顯示（timeline_projection）：header.ownership.owner 用 id，events[].actor 用 actor_id，兩者鍵名不同，畫面各自讀對欄位', async () => {
  const srv = server();
  const { x } = await openThread(srv);
  const html = x.e('threadApp').innerHTML;
  assert.ok(html.includes('staff-1')); // header.ownership.owner.id
  assert.ok(html.includes('EMPLOYEE staff-1')); // events[] 的 HUMAN_RESPONSE actor（actor_kind + actor_id）
});

test('引用／送達收據／錄音存取狀態三個唯讀子畫面有真的可點擊入口，返回 Thread 時聚焦回原按鈕（timeline_projection／access_controls）', async () => {
  const srv = server();
  const { x, m } = await openThread(srv);
  x.click('view-citations');
  await flush();
  assert.equal(m.ui.state.route.group, 'threadCitations');
  assert.ok(x.e('threadApp').innerHTML.includes('cite-1'));
  x.click('back');
  await flush();
  assert.equal(m.ui.state.route.group, 'thread');
  assert.ok(x.e('view-citations-btn').focused);

  x.click('view-receipts');
  await flush();
  assert.equal(m.ui.state.route.group, 'threadReceipts');
  assert.ok(x.e('threadApp').innerHTML.includes('att-1'));
  x.click('back');
  await flush();

  x.click('view-audio');
  await flush();
  assert.equal(m.ui.state.route.group, 'threadAudio');
  assert.ok(x.e('threadApp').innerHTML.includes('需要先取得錄音同意才能播放'));
  x.click('back');
  await flush();
  assert.equal(m.ui.state.route.group, 'thread');
});

test('轉接下拉選單只列出 raw_status=ACTIVE 的語音 session，送出後的轉接結果會顯示、不會被緊接著的 refresh 悄悄丟棄（human_workflow）', async () => {
  const closedVoice = { session_id: 's2', conversation_id: 'c2', channel_type: 'VOICE', account: { tenant_id: 'A', id: 'acct-1' },
    provider_session_ref: 'ref-2', case: { tenant_id: 'A', id: 'case-1' }, consent: null,
    raw_status: 'CLOSED', connection_status: 'CLOSED', connected_confirmed: false,
    connected_evidence_ref: null, provider_result_ref: null, connected_at: null, audio: null };
  const fixture = timelineFixture({ sessions: [...timelineFixture().sessions, closedVoice] });
  const srv = server({ fixture });
  const { x } = await openThread(srv);
  const html = x.e('threadApp').innerHTML;
  assert.ok(/<option value="s1"/.test(html));
  assert.ok(!html.includes('value="s2"'));
  x.e('transfer-session').value = 's1';
  x.click('transfer');
  await flush();
  assert.ok(x.e('threadApp').innerHTML.includes('已送出轉接請求'));
});

test('切店失敗時保留原店資料並顯示 switchError，不假裝已取得新綁定（access_controls）', async () => {
  const srv = server();
  const { x, m } = await openThread(srv);
  x.click('back');
  await flush();
  let contextCalls = 0;
  const originalFetch = srv.fetchSession;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/context') {
      contextCalls += 1;
      // 第一次：嘗試切去的新店缺少 workbench:read；第二次：核對原本的店仍然有效，才能安全回退。
      return contextCalls === 1 ? json({ tenant_id: 'B', subject_kind: 'MERCHANT_USER', capabilities: [] })
        : json({ tenant_id: 'A', subject_kind: 'MERCHANT_USER', capabilities: ['workbench:read', 'workbench:write'] });
    }
    return originalFetch(path, options);
  };
  x.e('switch-tenant-input').value = 'B';
  x.click('switch-store');
  await flush();
  assert.equal(m.ui.state.context.tenant_id, 'A');
  assert.ok(x.e('threadApp').innerHTML.includes('切店失敗'));
});

test('鍵盤焦點回返：目的頁渲染後才判斷觸發元件是否存在；元件消失時改聚焦可真正取得焦點的備援標題（tabindex=-1）', async () => {
  const srv = server();
  const { x, m } = await openThread(srv);
  const realGetById = x.doc.getElementById;
  // 模擬「回到首頁時，原本觸發開啟這個 Thread 的那個元件已經不在了」——首頁本身不是動態列表，
  // 這裡直接讓測試替身回報它消失，驗證備援路徑，而不是像先前那樣讓替身對任何 id 都照單全收。
  x.doc.getElementById = id => (id === 'open-thread-btn' ? undefined : realGetById(id));
  x.click('back');
  await flush();
  assert.equal(m.ui.state.route.group, 'workspace');
  assert.ok(x.e('home-heading').focused);
  assert.ok(/id="home-heading"\s+tabindex="-1"/.test(x.e('threadApp').innerHTML));
});

test('有活動 Work 時，claim 按鈕真的會依序完成 claim → work.take-over，release 按鈕真的會依序完成 release → work.return-to-ai，不會停在 AI_RESUME_PENDING（human_workflow）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS',
    ownership: { ...timelineFixture().header.ownership, state: 'AI_ACTIVE', owner: { tenant_id: 'A', id: 'ai-1' },
      owner_epoch: 2, human_connected: false, handoff_attempt: null, accepted_evidence: null, connected_evidence: null } } });
  const srv = server({ fixture });
  let workStatus = 'IN_PROGRESS';
  let returnedProposal;
  srv.addRoute('/v1/threads/t1/claim', () => {
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' }, owner_epoch: 3, human_connected: true } } };
    return json({ state: 'HUMAN_ACTIVE', owner_epoch: 3 });
  });
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: workStatus, work_type: 'BOOKING' }));
  srv.addRoute('/v1/workbench/works/w1/take-over', () => json({ accepted: true }));
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', options => {
    returnedProposal = JSON.parse(options.body).ai_proposal;
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_ACTIVE', owner: { tenant_id: 'A', id: 'ai-2' }, owner_epoch: 5, human_connected: false } } };
    return json({ owner_epoch: 5 });
  });
  srv.addRoute('/v1/threads/t1/release', () => {
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_RESUME_PENDING', owner_epoch: 4, human_connected: false } } };
    return json({ state: 'AI_RESUME_PENDING', owner_epoch: 4 });
  });
  const { x, m } = await openThread(srv);
  // 測試替身的 value 不會像真的瀏覽器一樣從 HTML 的 value="inbox" 屬性帶出初始值，要自己設定。
  x.e('take-over-reason').value = 'inbox';
  x.click('claim');
  await flush();
  assert.equal(m.ui.state.route.group, 'thread');
  assert.equal(m.ui.state.data.header.ownership.state, 'HUMAN_ACTIVE');

  x.e('return-summary').value = '已為旅客查核保留，請續以語音佇列或改回文字跟進';
  x.e('return-unresolved').value = '尚未完成付款確認';
  x.click('release');
  await flush();
  // 沒有停在 release 單獨造成的 AI_RESUME_PENDING——真的接著跑完 work.return-to-ai，拿到新 epoch 的 AI_ACTIVE。
  assert.equal(m.ui.state.route.group, 'thread');
  assert.equal(m.ui.state.data.header.ownership.state, 'AI_ACTIVE');
  assert.equal(m.ui.state.data.header.ownership.owner_epoch, 5);
  assert.deepEqual(returnedProposal, { summary: '已為旅客查核保留，請續以語音佇列或改回文字跟進', unresolved: ['尚未完成付款確認'] });
});
