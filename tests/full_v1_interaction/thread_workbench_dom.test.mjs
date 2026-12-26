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
    click: (act, item) => {
      assert.ok(renderedActs.has(act), `[test double] 目前畫面上沒有 data-act="${act}" 可點擊`);
      if (item) assert.ok(appElement.innerHTML.includes(`data-act="${act}" data-item="${item}"`), `[test double] 沒有 ${item}`);
      return clickHandler({ preventDefault() {}, target: { closest: () => ({ dataset: { act, item } }) } });
    },
  };
}

const json = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
async function flush() { for (let i = 0; i < 6; i++) await new Promise(resolve => setImmediate(resolve)); }

const TENANT_A = { tenant_id: 'A', actor_id: 'staff-1', subject_kind: 'MERCHANT_USER', capabilities: ['workbench:read', 'workbench:write'] };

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
        // services/conversations/timeline_projection.py:994-1007 的真實形狀：沒有 l.id，
        // 證據本體的參照在 evidence_ref，來源中繼資料在 source。
        evidence_links: [{ tenant_id: 'A', schema_version: '1.1', source: { tenant_id: 'A', purpose: 'POLICY', usage: 'ACTIVE' },
          evidence_ref: { tenant_id: 'A', id: 'cite-1' }, payload_hash: 'a'.repeat(64), visibility: 'traveler_visible' }],
        owner_epoch: 3, owner_epoch_status: 'CURRENT',
        delivery_summary: { status: 'QUEUED', confirmed: false, work_notification_verified: false, attempts: [] }, audio: null },
    ],
    operations: [], authorizes_execution: false, read_only: true,
    ...overrides,
  };
}

// 只改租約，其他投影不變。
const leased = (data, ownership) => ({ ...data, header: { ...data.header, ownership: { ...data.header.ownership, ...ownership } } });
// 排隊等待真人接手。只有這個狀態可以接手（services/conversations/ownership.py 的 transition_lease）。
const QUEUED = { state: 'HUMAN_QUEUED', owner: { tenant_id: 'A', id: 'ai-1' }, human_connected: false,
  accepted_evidence: null, connected_evidence: null };

function server({ context = TENANT_A, fixture = timelineFixture() } = {}) {
  let ctx = context;
  let served = fixture;
  const routes = {
    '/v1/threads/t1/timeline': () => json(served),
    '/v1/threads/t1/claim': () => { served = { ...served, header: { ...served.header, ownership: { ...served.header.ownership, state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' }, owner_epoch: served.header.ownership.owner_epoch + 1 } } }; return json({ accepted: true }); },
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
  const srv = server({ fixture: leased(timelineFixture(), QUEUED) });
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
  const srv = server({ fixture: leased(timelineFixture(), QUEUED) });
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
    ownership: { ...timelineFixture().header.ownership, state: 'HUMAN_QUEUED', owner: { tenant_id: 'A', id: 'ai-1' },
      owner_epoch: 2, human_connected: false, accepted_evidence: null, connected_evidence: null } } });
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

// --- Codex 四輪獨審重現案例（P0 access_controls：跨租戶轉接收據殘留） ---
test('P0 access_controls：轉接收據按已驗證登入、tenant、Thread 隔離，登出換租戶、開別的 Thread 不殘留上一格的收據（跨租戶洩漏）', async () => {
  const srv = server();
  const { x, m } = await openThread(srv);
  x.e('transfer-session').value = 's1';
  await m.handle('transfer');
  await flush();
  assert.ok(x.e('threadApp').innerHTML.includes('已送出轉接請求'), '合法原頁：同一個已驗證登入、同一個 Thread 應該看得到剛送出的轉接結果');

  await m.handle('logout');
  await flush();

  const t2Fixture = {
    schema_version: '1.1', view_state: 'READY', has_omitted_items: false,
    header: {
      tenant_id: 'B', thread: { tenant_id: 'B', id: 't2' }, revision: 5, schema_version: '1.1', environment: 'MOCK',
      identity: { status: 'VERIFIED', verified: true, method: 'OTP', subject: null, active_identity_grant: null, authorizes_execution: false },
      ownership: { state: 'AI_ACTIVE', owner: { tenant_id: 'B', id: 'ai-1' }, owner_epoch: 1, expires_at: null,
        lease_active: true, human_connected: false, handoff_attempt: null, accepted_evidence: null, connected_evidence: null, authorizes_execution: false },
      cases: [], works: [], active_case: null, active_case_status: 'UNKNOWN', active_work: null, active_work_status: 'UNKNOWN',
      source_of_truth: 'SERVER_EVENT_LOG', uses_browser_storage: false, authorizes_execution: false,
    },
    sessions: [], events: [], operations: [], authorizes_execution: false, read_only: true,
  };
  srv.addRoute('/v1/threads/t2/timeline', () => json(t2Fixture));
  srv.setContext({ tenant_id: 'B', subject_kind: 'MERCHANT_USER', capabilities: ['workbench:read', 'workbench:write'] });

  x.e('login-owner').value = 'staffB';
  x.click('login');
  await flush();
  x.e('thread-id-input').value = 't2';
  x.click('open-thread');
  await flush();

  assert.equal(m.ui.state.data.header.tenant_id, 'B');
  assert.equal(m.ui.state.route.id, 't2');
  assert.ok(!x.e('threadApp').innerHTML.includes('已送出轉接請求'),
    '登出換租戶、開啟另一個 Thread 之後，不得殘留前一個已驗證登入、前一個 Thread 的轉接收據');
});

test('access_controls：同帳號換到不同 Thread，不沿用前一個 Thread 的轉接收據；回到合法原 Thread 仍正確顯示', async () => {
  const srv = server();
  const { x, m } = await openThread(srv);
  x.e('transfer-session').value = 's1';
  await m.handle('transfer');
  await flush();
  assert.ok(x.e('threadApp').innerHTML.includes('已送出轉接請求'));

  const t2Fixture = timelineFixture({ header: { ...timelineFixture().header, thread: { tenant_id: 'A', id: 't2' } },
    sessions: [], events: [] });
  srv.addRoute('/v1/threads/t2/timeline', () => json(t2Fixture));
  await m.handle('back');
  await flush();
  x.e('thread-id-input').value = 't2';
  x.click('open-thread');
  await flush();
  assert.equal(m.ui.state.route.id, 't2');
  assert.ok(!x.e('threadApp').innerHTML.includes('已送出轉接請求'), '同帳號換到不同 Thread 不應沿用另一個 Thread 的轉接收據');

  await m.handle('back');
  await flush();
  x.e('thread-id-input').value = 't1';
  x.click('open-thread');
  await flush();
  assert.equal(m.ui.state.route.id, 't1');
  assert.ok(x.e('threadApp').innerHTML.includes('已送出轉接請求'), '回到合法原 Thread 時收據仍應正確顯示，不是被整個清掉');
});

// --- Codex 四輪獨審重現案例（human_workflow：UNKNOWN 重送換鍵） ---
test('human_workflow：reply 逾時卡住解除後遇到切店失敗（STORE_MISMATCH），重開同一個 Thread 重送同一段內容仍沿用原 Idempotency-Key（跨導覽／失敗切店不得換鍵）', async () => {
  const srv = server();
  const { x, m } = await openThread(srv);
  const keys = [];
  const originalFetch = srv.fetchSession;
  let firstReplyLost = true;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/reply') {
      keys.push(options.headers['Idempotency-Key']);
      if (firstReplyLost) { firstReplyLost = false; throw new TypeError('network lost'); }
    }
    return originalFetch(path, options);
  };

  x.e('reply-causation').value = 'inbound-1';
  x.e('reply-text').value = 'hello';
  x.click('reply');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');

  x.click('recheck');
  await flush();
  x.click('recheck');
  await flush();
  assert.equal(m.ui.state.pending, undefined, '兩次重整都查無這段內容對應的事件，弱證據確定未套用，應解除卡住');

  x.click('back');
  await flush();
  // context 的 /v1/context 固定回傳 tenant A（server() 預設），切到 B 必然 STORE_MISMATCH。
  x.e('switch-tenant-input').value = 'B';
  x.click('switch-store');
  await flush();
  assert.equal(m.ui.state.context.tenant_id, 'A', '切店失敗後應回退到原本的身分');

  x.e('thread-id-input').value = 't1';
  x.click('open-thread');
  await flush();
  x.e('reply-causation').value = 'inbound-1';
  x.e('reply-text').value = 'hello';
  x.click('reply');
  await flush();

  assert.equal(keys.length, 2);
  assert.equal(keys[0], keys[1],
    '切店失敗、重新開啟同一個 Thread 之後，重送同一段內容應沿用原本的 Idempotency-Key，不能因為中途的切店失敗換成一把新的');
});

test('human_workflow：reply 逾時卡住解除後插入另一種動作（transfer），重送同一段回覆內容仍沿用原 Idempotency-Key（插入別動作不得互相覆寫）', async () => {
  const srv = server();
  const { x, m } = await openThread(srv);
  const keys = [];
  const originalFetch = srv.fetchSession;
  let firstReplyLost = true;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/reply') {
      keys.push(options.headers['Idempotency-Key']);
      if (firstReplyLost) { firstReplyLost = false; throw new TypeError('network lost'); }
    }
    return originalFetch(path, options);
  };

  x.e('reply-causation').value = 'inbound-1';
  x.e('reply-text').value = 'hello';
  x.click('reply');
  await flush();
  x.click('recheck');
  await flush();
  x.click('recheck');
  await flush();
  assert.equal(m.ui.state.pending, undefined);

  x.e('transfer-session').value = 's1';
  x.click('transfer');
  await flush();
  assert.ok(x.e('threadApp').innerHTML.includes('已送出轉接請求'), '插入的 transfer 動作本身應該正常送出');

  x.e('reply-causation').value = 'inbound-1';
  x.e('reply-text').value = 'hello';
  x.click('reply');
  await flush();

  assert.equal(keys.length, 2);
  assert.equal(keys[0], keys[1], '插入一個不同的動作（transfer）不應覆寫 reply 自己的重送記憶');
});

test('human_workflow：reply 逾時卡住解除後改送不同內容，視為新意圖、換發新的 Idempotency-Key（已確認後新意圖）', async () => {
  const srv = server();
  const { x, m } = await openThread(srv);
  const keys = [];
  const originalFetch = srv.fetchSession;
  let firstReplyLost = true;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/reply') {
      keys.push(options.headers['Idempotency-Key']);
      if (firstReplyLost) { firstReplyLost = false; throw new TypeError('network lost'); }
    }
    return originalFetch(path, options);
  };

  x.e('reply-causation').value = 'inbound-1';
  x.e('reply-text').value = 'hello';
  x.click('reply');
  await flush();
  x.click('recheck');
  await flush();
  x.click('recheck');
  await flush();

  x.e('reply-causation').value = 'inbound-1';
  x.e('reply-text').value = '內容不同，這是新的意圖，不是重送';
  x.click('reply');
  await flush();

  assert.equal(keys.length, 2);
  assert.notEqual(keys[0], keys[1], '內容不同就是新的意圖，必須換發新的 Idempotency-Key，不能沿用舊的');
});

// --- Codex 四輪獨審重現案例（human_workflow：release／claim 逾時中斷第二段 work 續辦） ---
// Codex 獨審接續二十二輪重現（第二十三輪）：這個部署沒有註冊 lease-evidence 路由（預設 404），
// 先前「連續兩次 404 視為 NO_CHANNEL」會讓這裡的弱證據判定直接自動續辦；見
// clients/full_v1/thread-workbench.mjs 的 leaseEvidenceOutcome() 說明，404 次數本身無法獨立
// 確認任何事，門檻已經移除。release 在 lease-evidence 查無 verified:true 時改為走人工確認
// （與 claim 同一套機制），這裡改為驗證「弱證據判定吻合後先呈現確認畫面、真人明確點擊才真的
// 送出 work.return-to-ai」，不是仍驗證自動送出。
test('human_workflow：release 送出後已生效但回應遺失（逾時），lease-evidence 查無強證據時改為呈現人工確認，真人明確點擊後才續辦 work.return-to-ai，不重送 release、不遺失人工摘要與未完事項', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } });
  const srv = server({ fixture });
  let releaseAttempts = 0;
  srv.addRoute('/v1/threads/t1/release', () => {
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_RESUME_PENDING', owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: false } } };
    return json({ state: 'AI_RESUME_PENDING' });
  });
  const originalFetch = srv.fetchSession;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/release') {
      releaseAttempts += 1;
      const result = await originalFetch(path, options); // 伺服器端真的生效了
      if (releaseAttempts === 1) throw new TypeError('response lost'); // 但這一次的回應遺失
      return result;
    }
    return originalFetch(path, options);
  };
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  let returnedProposal;
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', options => {
    returnToAiCalls += 1;
    returnedProposal = JSON.parse(options.body).ai_proposal;
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_ACTIVE', owner: { tenant_id: 'A', id: 'ai-2' }, owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: false } } };
    return json({ owner_epoch: srv.served.header.ownership.owner_epoch });
  });

  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.e('return-unresolved').value = 'todo';
  x.click('release');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL', '回應遺失，當下不能假裝已完成');
  assert.equal(returnToAiCalls, 0, '還沒查核確定 release 生效之前，不能提早續辦');

  x.click('recheck');
  await flush();
  assert.equal(returnToAiCalls, 0, '第一次重整只是第一次觀察，還不足以確定生效');

  x.click('recheck');
  await flush();
  // 連續兩次重整都觀察到同一組 owner_epoch／AI_RESUME_PENDING，弱證據判定吻合；但 lease-evidence
  // 從未查到 verified:true（這個部署根本沒有註冊這個端點），不能單憑弱證據自動續辦，改為呈現
  // 人工確認畫面。
  assert.equal(releaseAttempts, 1, '不能重送 release 本身——伺服器已生效，重送只會換來錯誤的狀態轉移或 409');
  assert.equal(returnToAiCalls, 0, '查無 lease-evidence 強證據，不能單憑弱證據自動送出 work.return-to-ai');
  assert.ok(x.e('threadApp').innerHTML.includes('hello'), '人工填寫的交還摘要仍須保留在確認畫面上');

  x.click('confirm-return-to-ai');
  await flush();
  assert.equal(returnToAiCalls, 1, '真人明確點擊確認後才續辦 work.return-to-ai');
  assert.deepEqual(returnedProposal, { summary: 'hello', unresolved: ['todo'] }, '逾時期間填寫的人工摘要與未完事項不能遺失');
  assert.equal(m.ui.state.route.group, 'thread');
  assert.equal(m.ui.state.data.header.ownership.state, 'AI_ACTIVE');
});

// --- Codex 九輪獨審重現案例（human_workflow：release 逾時查核期間，owner 在兩次重整之間改變，
//     跟 claim 同一道理，不得被誤判成本次 release 確定生效而自動續辦 work.return-to-ai） ---
test('human_workflow：release 送出後回應遺失（逾時），兩次重整觀察到的 owner 不同（雖然 owner_epoch／state 轉移形狀相同），不得當作本次 release 確定生效，不續辦 work.return-to-ai、不遺失人工摘要', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/release', () => {
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_RESUME_PENDING', owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: false } } };
    throw new TypeError('response lost');
  });
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', () => { returnToAiCalls += 1; return json({ accepted: true }); });

  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.e('return-unresolved').value = 'todo';
  x.click('release');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');
  x.click('recheck');
  await flush();
  // 第一次重整觀察到 owner 仍是 staff-1（fixture 預設）；第二次重整之前，owner 換成了 staff-2——
  // owner_epoch／state 的轉移形狀跟我們自己那次 release 若生效時一樣，但兩次觀察的 owner 不同，
  // 不能湊成「同一次操作的兩次確認」。
  srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
    owner: { tenant_id: 'A', id: 'staff-2' } } } };
  x.click('recheck');
  await flush();

  assert.equal(returnToAiCalls, 0, '兩次重整的 owner 不一致，不能確定是本次 release 生效，不得續辦 work.return-to-ai');
  assert.ok(m.ui.state.pending?.unknown, 'owner 不一致仍須保留查核入口，人工填寫的交還摘要與未完事項還沒遺失');
  assert.deepEqual(m.ui.state.actions, [], '查核期間不給任何操作');
});

// Codex 十二輪獨審重現：claim 側沒有 release 的 priorOwnerId 錨點，弱證據確定生效不能代表
// 「真的是本人這次 claim 生效」，不得自動對外送出一次真正的 work.take-over（見
// thread-workbench.mjs 的 maybeContinueWork()／confirm-take-over 說明）——即使這裡用的夾具
// 確實是本人這次操作真的生效，用戶端在查核層面仍然無從分辨，必須先呈現確認畫面，交由真人
// 明確點擊確認之後才送出，不是自動續辦。
test('human_workflow：claim 送出後已生效但回應遺失（逾時），查核確定生效後呈現確認畫面，真人明確點擊確認才續辦 work.take-over，不重送 claim、不自動送出', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS',
    ownership: { ...timelineFixture().header.ownership, state: 'HUMAN_QUEUED', owner: { tenant_id: 'A', id: 'ai-1' },
      owner_epoch: 2, human_connected: false, accepted_evidence: null, connected_evidence: null } } });
  const srv = server({ fixture });
  let claimAttempts = 0;
  srv.addRoute('/v1/threads/t1/claim', () => {
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' }, owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: true } } };
    return json({ state: 'HUMAN_ACTIVE' });
  });
  const originalFetch = srv.fetchSession;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/claim') {
      claimAttempts += 1;
      const result = await originalFetch(path, options);
      if (claimAttempts === 1) throw new TypeError('response lost');
      return result;
    }
    return originalFetch(path, options);
  };
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let takeOverCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/take-over', () => { takeOverCalls += 1; return json({ accepted: true }); });

  const { x, m } = await openThread(srv);
  x.e('take-over-reason').value = 'inbox';
  x.click('claim');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');
  x.click('recheck');
  await flush();
  x.click('recheck');
  await flush();

  assert.equal(claimAttempts, 1, '不能重送 claim 本身');
  assert.equal(takeOverCalls, 0, '查核確定生效不代表用戶端已核對是本人，不得自動送出 work.take-over');
  assert.equal(m.ui.state.data.header.ownership.state, 'HUMAN_ACTIVE');
  assert.ok(x.e('threadApp').innerHTML.includes('confirm-take-over-btn'), '應呈現確認畫面讓真人核對是不是本人');
  assert.ok(x.e('threadApp').innerHTML.includes('staff-1'), '確認畫面應顯示目前的 Owner，供真人核對是不是自己');

  x.click('confirm-take-over');
  await flush();
  assert.equal(takeOverCalls, 1, '真人明確點擊確認是本人之後才真正送出 work.take-over');
  assert.equal(m.ui.state.data.header.ownership.state, 'HUMAN_ACTIVE');
});

// --- Codex 九輪獨審重現案例（human_workflow：claim 逾時查核期間別人先接手，owner 在兩次
//     重整之間改變，不得被誤判成本次 claim 確定生效而自動續辦 work.take-over） ---
test('human_workflow：claim 送出後回應遺失（逾時），相同 Case/Work 下別人先接手，兩次重整觀察到的 owner 不同（雖然 owner_epoch／state 轉移形狀相同），不得當作本次 claim 確定生效，不續辦 work.take-over、也不清除查核', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS',
    ownership: { ...timelineFixture().header.ownership, state: 'HUMAN_QUEUED', owner: { tenant_id: 'A', id: 'ai-1' },
      owner_epoch: 2, human_connected: false, accepted_evidence: null, connected_evidence: null } } });
  const srv = server({ fixture });
  let claimAttempts = 0;
  srv.addRoute('/v1/threads/t1/claim', () => {
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' }, owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: true } } };
    return json({ state: 'HUMAN_ACTIVE' });
  });
  const originalFetch = srv.fetchSession;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/claim') {
      claimAttempts += 1;
      const result = await originalFetch(path, options);
      if (claimAttempts === 1) throw new TypeError('response lost');
      return result;
    }
    return originalFetch(path, options);
  };
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let takeOverCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/take-over', () => { takeOverCalls += 1; return json({ accepted: true }); });

  const { x, m } = await openThread(srv);
  x.e('take-over-reason').value = 'inbox';
  x.click('claim');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');
  x.click('recheck');
  await flush();
  // 相同 Case/Work 下，在我們自己這次逾時 claim 的查核期間，別人（staff-2）先一步接手——owner_epoch
  // 與 state 的轉移形狀（epoch+1、HUMAN_ACTIVE）跟我們自己那次 claim 若生效時完全一樣，用戶端沒有
  // actor_id 可比對本人，但第一次重整觀察到的 owner（staff-1）跟這次（staff-2）不同，足以證明這兩次
  // 觀察不是「同一次操作的兩次確認」，不能湊成弱證據解除。
  srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
    owner: { tenant_id: 'A', id: 'staff-2' } } } };
  x.click('recheck');
  await flush();

  assert.equal(claimAttempts, 1, '不能重送 claim 本身');
  assert.equal(takeOverCalls, 0, '兩次重整的 owner 不一致，不能確定是本次 claim 生效，不得續辦 work.take-over');
  assert.ok(m.ui.state.pending?.unknown, 'owner 不一致仍須保留查核入口，不得悄悄清除；人工填寫的接手原因還沒遺失');
  assert.deepEqual(m.ui.state.actions, [], '查核期間不給任何操作');
  // owner 連續兩次不一致之後，是否會在 owner 穩定（連續兩次一致）後歸位，不在本案重現範圍：
  // 一旦穩定，用戶端仍無 actor_id 可比對是不是本人，與既有「claim 他人搶接」已知缺口（見
  // thread_timeline.test.mjs）同一道理，這裡只處理「兩次觀察還沒穩定」這個可由用戶端自行判定
  // 的子情境，不在此宣稱解決身分核對本身。
});

// --- Codex 十輪獨審重現案例（human_workflow：owner 真的改變過之後，新 owner 自己連續兩次穩定
//     不能反過來證明是我們原本那次 release 生效；修正前：A→B→B 第三次重整會誤判歸位續辦） ---
test('human_workflow：release 送出後回應遺失（逾時），owner 先改變（A→B）、之後維持穩定在 B（再多重整一次，B→B），仍不得當作本次 release 確定生效而續辦 work.return-to-ai（owner 曾經真的改變過，之後即使穩定也不能反過來證明是我們這次操作生效）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/release', () => {
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_RESUME_PENDING', owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: false } } };
    throw new TypeError('response lost');
  });
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', () => { returnToAiCalls += 1; return json({ accepted: true }); });

  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.e('return-unresolved').value = 'todo';
  x.click('release');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');
  x.click('recheck'); // 第一次：owner 仍是 staff-1（fixture 預設），建立候選，不是衝突。
  await flush();
  srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
    owner: { tenant_id: 'A', id: 'staff-2' } } } };
  x.click('recheck'); // 第二次：owner 從 staff-1 真的換成 staff-2，這是真正的衝突，不是單純過渡態。
  await flush();
  assert.equal(returnToAiCalls, 0, '衝突剛發生，還不能續辦');
  x.click('recheck'); // 第三次：owner 仍是 staff-2（沒有再變），若只是重置計數重新累積會在這裡湊成兩次一致而誤判歸位。
  await flush();

  assert.equal(returnToAiCalls, 0, 'owner 曾經真的改變過，新 owner 自己之後穩定不能反過來證明是我們這次 release 生效，不得續辦 work.return-to-ai');
  assert.ok(m.ui.state.pending?.unknown, 'owner 衝突之後仍須永久保留查核入口，人工填寫的交還摘要與未完事項還沒遺失');
  assert.deepEqual(m.ui.state.actions, [], '查核期間不給任何操作');
});

test('human_workflow：claim 送出後回應遺失（逾時），owner 先改變（A→B）、之後維持穩定在 B（再多重整一次，B→B），仍不得當作本次 claim 確定生效而續辦 work.take-over（同一道理，claim 側對稱案例）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS',
    ownership: { ...timelineFixture().header.ownership, state: 'HUMAN_QUEUED', owner: { tenant_id: 'A', id: 'ai-1' },
      owner_epoch: 2, human_connected: false, accepted_evidence: null, connected_evidence: null } } });
  const srv = server({ fixture });
  let claimAttempts = 0;
  srv.addRoute('/v1/threads/t1/claim', () => {
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' }, owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: true } } };
    return json({ state: 'HUMAN_ACTIVE' });
  });
  const originalFetch = srv.fetchSession;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/claim') {
      claimAttempts += 1;
      const result = await originalFetch(path, options);
      if (claimAttempts === 1) throw new TypeError('response lost');
      return result;
    }
    return originalFetch(path, options);
  };
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let takeOverCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/take-over', () => { takeOverCalls += 1; return json({ accepted: true }); });

  const { x, m } = await openThread(srv);
  x.e('take-over-reason').value = 'inbox';
  x.click('claim');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');
  x.click('recheck'); // 第一次：owner 是 staff-1（我們自己那次 claim 若生效時的 owner），建立候選。
  await flush();
  srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
    owner: { tenant_id: 'A', id: 'staff-2' } } } };
  x.click('recheck'); // 第二次：別人（staff-2）先接手，owner 真的從 staff-1 換成 staff-2，真正的衝突。
  await flush();
  assert.equal(takeOverCalls, 0, '衝突剛發生，還不能續辦');
  x.click('recheck'); // 第三次：owner 仍是 staff-2（沒有再變）。
  await flush();

  assert.equal(claimAttempts, 1, '不能重送 claim 本身');
  assert.equal(takeOverCalls, 0, 'owner 曾經真的改變過，新 owner（staff-2）自己之後穩定不能反過來證明是我們這次 claim 生效，不得續辦 work.take-over');
  assert.ok(m.ui.state.pending?.unknown, 'owner 衝突之後仍須永久保留查核入口，人工填寫的接手原因還沒遺失');
  assert.deepEqual(m.ui.state.actions, [], '查核期間不給任何操作');
});

// --- Codex 十一輪獨審重現案例（human_workflow：release 逾時查核期間，owner 從查核一開始就
//     已經是別人、且兩次重整之間從未變動過，即 B→B 而不是 A→B→B——十輪的 ownerConflict 只比對
//     「兩次觀察彼此是否一致」，若競爭轉移剛好搶在我們自己第一次重整之前就已落地，兩次觀察會
//     一開始就彼此一致，仍會誤續辦。最小重現：直接把這個競爭轉移寫進 release route handler
//     本身（伺服器端真實的單一次寫入，不是另外用 test 碼插入一次額外變動），兩次重整都讀到
//     同一個「別人的」owner） ---
test('human_workflow：release 送出後回應遺失（逾時），owner 從查核一開始就已經是別人且兩次重整之間從未變動過（B→B），仍不得當作本次 release 確定生效而續辦 work.return-to-ai（送出前讀到的 owner 跟查核期間觀察到的不一致，依 services/conversations/ownership.py 的 RETURN 轉移語意，確定不是我們這次 release 造成的轉移）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/release', () => {
    // 另一位員工（staff-2）的租約轉移剛好在我們自己這次逾時 release 的回應送達前就已落地；
    // owner_epoch／state 的轉移形狀跟我們自己那次 release 若生效時完全一樣。
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      owner: { tenant_id: 'A', id: 'staff-2' }, state: 'AI_RESUME_PENDING', owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: false } } };
    throw new TypeError('response lost');
  });
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', () => { returnToAiCalls += 1; return json({ accepted: true }); });

  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.e('return-unresolved').value = 'todo';
  x.click('release');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');
  x.click('recheck'); // 第一次重整就已經觀察到 owner 是 staff-2（不是我們送出前讀到的 staff-1）。
  await flush();
  x.click('recheck'); // 第二次重整，owner 仍是 staff-2，沒有變動——對 confirmWeak() 而言是「同一個方向連續兩次一致」。
  await flush();

  assert.equal(returnToAiCalls, 0, 'owner 從查核一開始就跟送出前不一致，確定不是我們這次 release 造成的轉移，不得續辦 work.return-to-ai');
});

// --- Codex 十二輪獨審重現案例（P0 human_workflow：claim 側同一道理的對稱情形——owner 從查核一
//     開始就已經是別人且從未變動過。claim 沒有 release 側可比對的「送出前 owner 應該原封不動」
//     錨點（claim 本來就該換人，見 interaction.mjs 的 sameDirection；services/conversations/
//     ownership.py 的 CLAIM 轉移本來就把 owner 改寫成 event.actor），用戶端也沒有 actor_id 可
//     核對新 owner 是否真的是自己（/v1/context 未回傳，見 services/application/http.py:287）。
//     round 11 把這個殘留風險記成「已知缺口」、斷言維持誤續辦（takeOverCalls===1）算通過——
//     等於放任 continuationApplied()／maybeContinueWork() 對一個真假不明的轉移自動送出一次
//     真正的 work.take-over（錯誤寫入，不只是顯示誤判）。round 12 改為：這個阻擋不需要等
//     /v1/context 補 actor_id 才能做——缺乏可驗證的錨點時，前端一律不自動續辦，只呈現確認
//     畫面交由真人核對目前的 Owner 是否真的是自己，本案例（owner 其實是別人）示範真人應該
//     看到查核中斷在「待確認」而不是已經自動送出。身分核對本身（分辨 staff-2 是不是我們）
//     仍是待 Supervisor 協調 services/ 契約補 actor_id 的已知缺口，但「不自動送出」已經是
//     可由本卡 write_scopes 達成、立即生效的防呆，不再等同視為已修正範圍之外。 ---
test('P0 human_workflow：claim 送出後回應遺失（逾時），owner 從查核一開始就已經是別人且從未變動過，用戶端沒有可比對的錨點，不得自動續辦 work.take-over，只能停在待真人確認的查核畫面', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS',
    ownership: { ...timelineFixture().header.ownership, state: 'HUMAN_QUEUED', owner: { tenant_id: 'A', id: 'ai-1' },
      owner_epoch: 2, human_connected: false, accepted_evidence: null, connected_evidence: null } } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/claim', () => {
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-2' }, owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: true } } };
    throw new TypeError('response lost');
  });
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let takeOverCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/take-over', () => { takeOverCalls += 1; return json({ accepted: true }); });

  const { x, m } = await openThread(srv);
  x.e('take-over-reason').value = 'inbox';
  x.click('claim');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');
  x.click('recheck');
  await flush();
  x.click('recheck');
  await flush();

  // owner_epoch／state 的轉移形狀吻合，兩次重整也彼此一致（弱證據確定生效），但實際 owner
  // 是別人（staff-2），用戶端無從分辨是不是本人——不得自動送出 work.take-over，只呈現確認
  // 畫面；人工填寫的接手原因保留在 pendingWorkContinuation 裡，不悄悄遺失。
  assert.equal(takeOverCalls, 0, '用戶端無法核對新 owner 是否真的是自己，不得自動續辦 work.take-over');
  assert.equal(m.ui.state.data.header.ownership.owner.id, 'staff-2');
  assert.ok(x.e('threadApp').innerHTML.includes('confirm-take-over-btn'), '應呈現確認畫面讓真人核對 Owner 是否是自己');
  assert.ok(x.e('threadApp').innerHTML.includes('staff-2'), '確認畫面應顯示目前的 Owner（staff-2），供真人察覺這不是自己');

  // 真人察覺 Owner 不是自己，明確選擇放棄續辦——不是自動歸位，也不是悄悄卡死。
  x.click('abandon-take-over');
  await flush();
  assert.equal(takeOverCalls, 0, '放棄續辦後仍不得送出 work.take-over');
  assert.ok(!x.e('threadApp').innerHTML.includes('confirm-take-over-btn'), '放棄後確認畫面應該收起');
});

// --- Codex 十三輪獨審重現（P0 human_workflow）：claim 弱證據確定生效、呈現確認畫面等待真人
//     明確點擊確認期間，真人切去查看引用／送達收據／錄音子頁；這段導覽不會經過
//     maybeContinueWork()（只有 recheck／claim／release 的呼叫路徑才會跑到那裡），單純是
//     open(threadAudio/threadCitations/threadReceipts) 再 back() 重新整理資料、重新呼叫
//     render()。伺服器上的活動 Work／Case／Owner／epoch／狀態在這段等待期間被別的操作改變後，
//     返回若只比對身分與 Thread 本身（修正前的 render()），確認按鈕仍會原樣呈現，真人點下去
//     送出的會是一次用舊接手原因、對著一個已經不相關的 Work 送出的真正 work.take-over 寫入。
//     以下共用的建置／到達確認畫面兩個 helper 複用自前面 686、919 行兩個既有測試的夾具與
//     server 路由設定，差異只在於到達確認畫面之後再額外做哪一步變動。 ---
function buildClaimPendingServer() {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS',
    ownership: { ...timelineFixture().header.ownership, state: 'HUMAN_QUEUED', owner: { tenant_id: 'A', id: 'ai-1' },
      owner_epoch: 2, human_connected: false, accepted_evidence: null, connected_evidence: null } } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/claim', () => {
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' }, owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: true } } };
    throw new TypeError('response lost');
  });
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  srv.addRoute('/v1/workbench/works/w2/status', () => json({ work_id: 'w2', status: 'BOOKING', work_type: 'BOOKING' }));
  const takeOverCalls = {};
  srv.addRoute('/v1/workbench/works/w1/take-over', () => { takeOverCalls.w1 = (takeOverCalls.w1 || 0) + 1; return json({ accepted: true }); });
  srv.addRoute('/v1/workbench/works/w2/take-over', () => { takeOverCalls.w2 = (takeOverCalls.w2 || 0) + 1; return json({ accepted: true }); });
  return { srv, takeOverCalls };
}

async function reachTakeOverConfirmation(srv) {
  const { x, m } = await openThread(srv);
  x.e('take-over-reason').value = 'inbox';
  x.click('claim');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');
  x.click('recheck');
  await flush();
  x.click('recheck');
  await flush();
  assert.ok(x.e('threadApp').innerHTML.includes('confirm-take-over-btn'), '查核確定生效後應先呈現確認畫面');
  return { x, m };
}

test('P0 human_workflow：claim 等待真人確認期間切去查看錄音子頁，伺服器活動 Work 由 w1 換成 w2，返回 Thread 後必須撤銷舊確認並提示真人（不得對已經不是目前活動 Work 的 w1 送出 work.take-over，也不把舊接手原因套到新的 w2 上）', async () => {
  const { srv, takeOverCalls } = buildClaimPendingServer();
  const { x, m } = await reachTakeOverConfirmation(srv);

  x.click('view-audio');
  await flush();
  // 另一位員工在真人等待確認期間把這個 Thread 的活動 Work 從 w1 換成了 w2（伺服器端單一次真實寫入）。
  srv.served = { ...srv.served, header: { ...srv.served.header, active_work: { tenant_id: 'A', id: 'w2' } } };
  x.click('back');
  await flush();

  assert.equal(m.ui.state.data.header.active_work.id, 'w2', '返回後應讀到最新的 w2');
  assert.ok(!x.e('threadApp').innerHTML.includes('confirm-take-over-btn'),
    'Work 已經換成別筆，舊的接手確認必須撤銷，不能繼續呈現確認按鈕');
  assert.ok(x.e('threadApp').innerHTML.includes('已自動撤銷'), '應提示真人舊確認已撤銷');
  assert.equal(takeOverCalls.w1 ?? 0, 0, '不得對已經不是目前活動 Work 的 w1 送出 work.take-over');
  assert.equal(takeOverCalls.w2 ?? 0, 0, '也不能把舊的接手原因悄悄套到新的 w2 上');
});

test('P0 human_workflow：claim 等待真人確認期間切去查看送達收據子頁，伺服器活動 Case 由 case-1 換成別的 Case，返回後必須撤銷舊確認，不得送出 work.take-over（Case 側對稱案例）', async () => {
  const { srv, takeOverCalls } = buildClaimPendingServer();
  const { x } = await reachTakeOverConfirmation(srv);

  x.click('view-receipts');
  await flush();
  srv.served = { ...srv.served, header: { ...srv.served.header, active_case: { tenant_id: 'A', id: 'case-2' } } };
  x.click('back');
  await flush();

  assert.ok(!x.e('threadApp').innerHTML.includes('confirm-take-over-btn'), 'Case 已經換成別筆，舊的接手確認必須撤銷');
  assert.equal(takeOverCalls.w1 ?? 0, 0, 'Case 不符，不得送出 work.take-over');
});

test('P0 human_workflow：claim 等待真人確認期間切去查看引用子頁，伺服器 Owner 換成別人（owner_epoch／狀態未變），返回後必須撤銷舊確認，不得送出 work.take-over（owner 側對稱案例：確認當下記下的是 staff-1，不是 priorOwnerId）', async () => {
  const { srv, takeOverCalls } = buildClaimPendingServer();
  const { x } = await reachTakeOverConfirmation(srv);

  x.click('view-citations');
  await flush();
  srv.served = { ...srv.served, header: { ...srv.served.header,
    ownership: { ...srv.served.header.ownership, owner: { tenant_id: 'A', id: 'staff-9' } } } };
  x.click('back');
  await flush();

  assert.ok(!x.e('threadApp').innerHTML.includes('confirm-take-over-btn'), 'Owner 已經換成別人，舊的接手確認必須撤銷');
  assert.equal(takeOverCalls.w1 ?? 0, 0, 'Owner 不符，不得送出 work.take-over');
});

test('P0 human_workflow：claim 等待真人確認期間，另一次操作把 owner_epoch 再推進一次（狀態仍是 HUMAN_ACTIVE），返回後必須撤銷舊確認，不得送出 work.take-over（epoch 側對稱案例）', async () => {
  const { srv, takeOverCalls } = buildClaimPendingServer();
  const { x } = await reachTakeOverConfirmation(srv);

  x.click('view-audio');
  await flush();
  srv.served = { ...srv.served, header: { ...srv.served.header,
    ownership: { ...srv.served.header.ownership, owner_epoch: srv.served.header.ownership.owner_epoch + 1 } } };
  x.click('back');
  await flush();

  assert.ok(!x.e('threadApp').innerHTML.includes('confirm-take-over-btn'), 'epoch 已經被別的操作再推進一次，舊的接手確認必須撤銷');
  assert.equal(takeOverCalls.w1 ?? 0, 0, 'epoch 不符，不得送出 work.take-over');
});

test('P0 human_workflow：claim 等待真人確認期間，Thread 的 ownership 狀態已經不再是 HUMAN_ACTIVE，返回後必須撤銷舊確認，不得送出 work.take-over（狀態側對稱案例）', async () => {
  const { srv, takeOverCalls } = buildClaimPendingServer();
  const { x } = await reachTakeOverConfirmation(srv);

  x.click('view-receipts');
  await flush();
  srv.served = { ...srv.served, header: { ...srv.served.header,
    ownership: { ...srv.served.header.ownership, state: 'AI_RESUME_PENDING' } } };
  x.click('back');
  await flush();

  assert.ok(!x.e('threadApp').innerHTML.includes('confirm-take-over-btn'), '狀態已經不再是 HUMAN_ACTIVE，舊的接手確認必須撤銷');
  assert.equal(takeOverCalls.w1 ?? 0, 0, '狀態不符，不得送出 work.take-over');
});

test('P0 human_workflow／access_controls：claim 等待真人確認期間伺服器撤權（403 SCOPE_DENIED），畫面必須回到登入提示並撤銷舊確認，不得送出 work.take-over', async () => {
  const { srv, takeOverCalls } = buildClaimPendingServer();
  const { x, m } = await reachTakeOverConfirmation(srv);

  const originalFetch = srv.fetchSession;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/timeline') return json({ code: 'SCOPE_DENIED' }, 403);
    return originalFetch(path, options);
  };
  x.click('recheck');
  await flush();

  assert.equal(m.ui.state.phase, 'DENIED');
  assert.ok(!x.e('threadApp').innerHTML.includes('confirm-take-over-btn'), '撤權後必須回到登入提示，不能繼續呈現確認按鈕');
  assert.equal(takeOverCalls.w1 ?? 0, 0, '撤權後不得送出 work.take-over');
});

test('human_workflow：claim 等待真人確認期間，所有欄位（Thread／Case／Work／Owner／epoch／狀態／權限）都未變動，真人點擊確認仍只送出一次 work.take-over（回歸：確認新增的重新核對不得誤擋正常路徑）', async () => {
  const { srv, takeOverCalls } = buildClaimPendingServer();
  const { x, m } = await reachTakeOverConfirmation(srv);

  x.click('view-citations');
  await flush();
  x.click('back');
  await flush();
  assert.ok(x.e('threadApp').innerHTML.includes('confirm-take-over-btn'), '所有欄位未變，確認畫面應該維持呈現，不得被誤撤銷');

  x.click('confirm-take-over');
  await flush();
  assert.equal(takeOverCalls.w1 ?? 0, 1, '所有欄位未變，真人確認後應該真的送出一次 work.take-over');
  assert.equal(m.ui.state.data.header.ownership.state, 'HUMAN_ACTIVE');
});

// --- Codex 十四輪獨審重現（P0 human_workflow）：十三輪只在 render() 被重新觸發時（recheck、
//     子頁導覽＋返回）才會跑 continuationStillPending()；真人完全沒有離開確認畫面、沒有觸發任何
//     render() 的情況下，伺服器端被直接改動，先前的 confirm-take-over 分支只拿 render() 當下
//     已經快取在 ui.state.data?.header 裡的那份舊投影核對，完全沒有真的重讀一次原 Thread，確認
//     按鈕點下去仍會送出一次對著舊 Work 的真正 work.take-over。以下四項重用上面的
//     buildClaimPendingServer()／reachTakeOverConfirmation() 到達確認畫面，差異只在於到達確認
//     畫面之後完全不導覽、直接點擊 confirm-take-over（或在點擊當下才讓伺服器回應改變）。 ---
test('P0 human_workflow：claim 等待真人確認期間完全沒有離開確認畫面，伺服器端被直接改動（active_work 從 w1 換成 w2），點擊確認仍必須先重讀原 Thread 並偵測失配，不得對已經不是目前活動 Work 的 w1 送出 work.take-over（Codex 十四輪獨審重現：不離開確認畫面本身不會觸發既有 render() 的重新核對）', async () => {
  const { srv, takeOverCalls } = buildClaimPendingServer();
  const { x, m } = await reachTakeOverConfirmation(srv);

  // 真人完全沒有離開確認畫面（不經過 view-audio／view-citations／view-receipts ＋ back），
  // 伺服器端單一次真實寫入把活動 Work 從 w1 換成 w2。
  srv.served = { ...srv.served, header: { ...srv.served.header, active_work: { tenant_id: 'A', id: 'w2' } } };
  x.click('confirm-take-over');
  await flush();

  assert.equal(takeOverCalls.w1 ?? 0, 0, '確認按鈕點擊必須重讀原 Thread，發現 Work 已換成 w2，不得對 w1 送出 work.take-over');
  assert.equal(takeOverCalls.w2 ?? 0, 0, '也不能把舊的接手原因悄悄套到新的 w2 上');
  assert.equal(m.ui.state.data.header.active_work.id, 'w2', '點擊確認時應該真的重讀到最新的 w2，不是沿用舊快取');
  assert.ok(!x.e('threadApp').innerHTML.includes('confirm-take-over-btn'), 'Work 已經換成別筆，舊的接手確認必須撤銷');
  assert.ok(x.e('threadApp').innerHTML.includes('已自動撤銷'), '應提示真人舊確認已撤銷');
});

test('P0 human_workflow／access_controls：claim 等待真人確認期間完全沒有離開確認畫面，點擊確認當下伺服器才撤權（403 SCOPE_DENIED），必須回到登入提示，不得送出 work.take-over', async () => {
  const { srv, takeOverCalls } = buildClaimPendingServer();
  const { x, m } = await reachTakeOverConfirmation(srv);

  const originalFetch = srv.fetchSession;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/timeline') return json({ code: 'SCOPE_DENIED' }, 403);
    return originalFetch(path, options);
  };
  x.click('confirm-take-over');
  await flush();

  assert.equal(m.ui.state.phase, 'DENIED');
  assert.ok(!x.e('threadApp').innerHTML.includes('confirm-take-over-btn'), '撤權後必須回到登入提示，不能繼續呈現確認按鈕');
  assert.equal(takeOverCalls.w1 ?? 0, 0, '撤權後不得送出 work.take-over');
});

test('P0 human_workflow：claim 等待真人確認期間完全沒有離開確認畫面，點擊確認當下重讀原 Thread 失敗（非撤權的一般錯誤），必須顯示錯誤畫面，不得假裝核對通過而送出 work.take-over', async () => {
  const { srv, takeOverCalls } = buildClaimPendingServer();
  const { x, m } = await reachTakeOverConfirmation(srv);

  const originalFetch = srv.fetchSession;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/timeline') return json({ code: 'CHANNEL_UNAVAILABLE', detail: '渠道暫時不可用' }, 503);
    return originalFetch(path, options);
  };
  x.click('confirm-take-over');
  await flush();

  assert.equal(m.ui.state.phase, 'ERROR');
  assert.ok(x.e('threadApp').innerHTML.includes('CHANNEL_UNAVAILABLE'));
  assert.equal(takeOverCalls.w1 ?? 0, 0, '讀取失敗時不得假裝核對通過而送出 work.take-over');
});

test('human_workflow：claim 等待真人確認期間，真人在確認畫面原地連點兩下確認按鈕，第一次點擊的重讀仍在進行中時第二次點擊必須被擋下，只送出一次 work.take-over（連點防護）', async () => {
  const { srv, takeOverCalls } = buildClaimPendingServer();
  const { x, m } = await reachTakeOverConfirmation(srv);

  x.click('confirm-take-over');
  x.click('confirm-take-over'); // 緊接著連點第二下：此時第一次點擊觸發的重讀仍在進行中，尚未重新 render()。
  await flush();

  assert.equal(takeOverCalls.w1 ?? 0, 1, '連點只能真正送出一次 work.take-over');
  assert.equal(m.ui.state.data.header.ownership.state, 'HUMAN_ACTIVE');
});

// --- timeline_projection：事件授權明細、工具操作彙總、異質收據清單 ---
test('timeline_projection：approval／proposal 只是參照，忠實顯示 id 與 revision，不杜撰裡面沒有的核准或拒絕明細', async () => {
  const fixture = timelineFixture({ events: [...timelineFixture().events,
    { event_id: 'e3', event_type: 'HUMAN_RESPONSE', occurred_at: '2026-12-21T23:50:00Z', visibility: 'traveler_visible',
      actor: { tenant_id: 'A', actor_id: 'staff-1', actor_kind: 'EMPLOYEE' }, content_available: true, segment: null,
      evidence_links: [], owner_epoch: 3, owner_epoch_status: 'CURRENT', delivery_summary: null, audio: null,
      approval: { tenant_id: 'A', id: 'approval-1' } },
    { event_id: 'e4', event_type: 'AI_RESPONSE', occurred_at: '2026-12-21T23:51:00Z', visibility: 'traveler_visible',
      actor: { tenant_id: 'A', actor_id: 'ai-1', actor_kind: 'AI_AGENT' }, content_available: true, segment: null,
      evidence_links: [], owner_epoch: 3, owner_epoch_status: 'CURRENT', delivery_summary: null, audio: null,
      proposal: { tenant_id: 'A', id: 'proposal-1' }, proposal_revision: 2 }] });
  const srv = server({ fixture });
  const { x } = await openThread(srv);
  const html = x.e('threadApp').innerHTML;
  assert.ok(html.includes('核准依據 approval-1'));
  assert.ok(html.includes('提案依據 proposal-1') && html.includes('revision 2'));
});

test('timeline_projection：TOOL_RECEIPT／DELIVERY 事件忠實顯示 work／task／operation／business_key／送達嘗試明細，不當成空白的回覆收據', async () => {
  const fixture = timelineFixture({ events: [...timelineFixture().events,
    { event_id: 'e5', event_type: 'TOOL_RECEIPT', occurred_at: '2026-12-21T23:52:00Z', visibility: 'internal',
      actor: { tenant_id: 'A', actor_id: 'sys-1', actor_kind: 'SYSTEM' }, content_available: true, segment: null,
      evidence_links: [], owner_epoch: 3, owner_epoch_status: 'CURRENT', delivery_summary: null, audio: null,
      work: { tenant_id: 'A', id: 'w1' }, task: { tenant_id: 'A', id: 'task-1' }, operation: 'book',
      business_key: 'booking:create:1', request_hash: 'f'.repeat(64) },
    { event_id: 'e6', event_type: 'DELIVERY', occurred_at: '2026-12-21T23:53:00Z', visibility: 'traveler_visible',
      actor: { tenant_id: 'A', actor_id: 'chan-1', actor_kind: 'CHANNEL_PRINCIPAL' }, content_available: true, segment: null,
      evidence_links: [], owner_epoch: 3, owner_epoch_status: 'CURRENT', delivery_summary: null, audio: null,
      delivery: { tenant_id: 'A', attempt: 1, status: 'DELIVERED', external_ref: 'msg-ext-1' } }],
    operations: [{ operation: 'book', business_key: 'booking:create:1', task_id: 'task-1', work_id: 'w1', case_id: 'case-1',
      request_hash: 'f'.repeat(64), transaction_status: 'UNKNOWN', authorizes_execution: false }] });
  const srv = server({ fixture });
  // /receipts 端點回傳同一種異質清單，貼近 services/application/threads.py:219-233。
  srv.addRoute('/v1/threads/t1/receipts', () => json({ receipts: [
    { event_id: 'e5', event_type: 'TOOL_RECEIPT', work: { tenant_id: 'A', id: 'w1' }, task: { tenant_id: 'A', id: 'task-1' },
      operation: 'book', business_key: 'booking:create:1' },
    { event_id: 'e6', event_type: 'DELIVERY', delivery: { tenant_id: 'A', attempt: 1, status: 'DELIVERED', external_ref: 'msg-ext-1' } },
    { reply_event_id: 'e2', event_type: 'Conversation.DeliveryAttemptRecorded', attempt_id: 'att-1', status: 'SENT', received_at: '2026-12-21T23:49:05Z' },
  ] }));
  const { x } = await openThread(srv);
  const html = x.e('threadApp').innerHTML;
  assert.ok(html.includes('工具操作 book'));
  assert.ok(html.includes('business_key booking:create:1'));
  assert.ok(html.includes('送達嘗試 #1 DELIVERED'));
  assert.ok(html.includes('外部編號 msg-ext-1'));
  assert.ok(html.includes('工具操作彙總'));
  assert.ok(html.includes('交易狀態 UNKNOWN'));

  x.click('view-receipts');
  await flush();
  const receiptsHtml = x.e('threadApp').innerHTML;
  assert.ok(receiptsHtml.includes('工具收據 e5') && receiptsHtml.includes('operation book'), 'TOOL_RECEIPT 不應顯示成空白的回覆收據欄位');
  assert.ok(receiptsHtml.includes('送達收據 e6') && receiptsHtml.includes('DELIVERED'), 'DELIVERY 不應顯示成空白的回覆收據欄位');
  assert.ok(receiptsHtml.includes('att-1'), '真正的回覆收據仍正常顯示');
});

test('access_controls：沒有可下載錄音、也沒有可讀文字替代內容時，誠實標註，不宣稱已有文字轉錄可替代', async () => {
  const closedVoice = { session_id: 's2', conversation_id: 'c2', channel_type: 'VOICE', account: { tenant_id: 'A', id: 'acct-1' },
    provider_session_ref: 'ref-2', case: { tenant_id: 'A', id: 'case-1' }, consent: null,
    raw_status: 'CLOSED', connection_status: 'CLOSED', connected_confirmed: false,
    connected_evidence_ref: null, provider_result_ref: null, connected_at: null,
    audio: { playable: false, audio_ref: null, access_status: 'NOT_RECORDED' } };
  const fixture = timelineFixture({ sessions: [...timelineFixture().sessions, closedVoice] });
  const srv = server({ fixture });
  const { x } = await openThread(srv);
  x.click('view-audio');
  await flush();
  const html = x.e('threadApp').innerHTML;
  assert.ok(html.includes('這段沒有錄音'));
  assert.ok(html.includes('目前也沒有可呈現的文字替代內容'), '不能宣稱有文字轉錄可替代卻什麼都不顯示');
  assert.ok(!html.includes('僅有文字轉錄'), '沒有真的可讀文字內容時不能宣稱已有文字轉錄替代');
});

// 語音會話的狀態見 db/migrations/0006_voice_multimedia_handoff.up.sql。正式 API 送出轉接後回傳
// TRANSFERRING，先前沒有對應文字，Session 列與一般未接通無法區分。
test('timeline_projection：語音會話轉接中、連線中與斷線各有自己的狀態文字', async () => {
  const labels = { TRANSFERRING: '轉接中（尚未接通）', CONNECTING: '未接通（連線中）', DISCONNECTED: '已斷線' };
  const sessions = Object.keys(labels).map((status, i) => ({ ...timelineFixture().sessions[0], session_id: `v${i}`,
    channel_type: 'VOICE', raw_status: status, connection_status: status, connected_confirmed: false }));
  const { x } = await openThread(server({ fixture: timelineFixture({ sessions }) }));
  const rows = x.e('threadApp').innerHTML.split('<li class="session"').slice(1);
  Object.values(labels).forEach((label, i) => assert.ok(rows[i].includes(label), label));
});

// Codex 十九輪獨審重現（access_controls）：DENIED（這位檢視者本身沒有播放權限或範圍不符，
// 即撤權／層級不足）與 UNAVAILABLE（符合播放資格但這筆錄音沒有 audio_ref 可用）先前都落到
// AUDIO_FALLBACK 的 UNKNOWN 通用文字（見 services/conversations/timeline_projection.py 的
// _evaluate_audio_access access_status 窮盡列舉），把「明確被拒絕」或「確定沒有檔案」誤呈現
// 成「狀態不明」。
test('access_controls：DENIED（撤權／層級不足）顯示明確的拒絕原因，不是通用的「無法判定」', async () => {
  const deniedVoice = { session_id: 's3', conversation_id: 'c3', channel_type: 'VOICE', account: { tenant_id: 'A', id: 'acct-1' },
    provider_session_ref: 'ref-3', case: { tenant_id: 'A', id: 'case-1' }, consent: null,
    raw_status: 'ACTIVE', connection_status: 'UNKNOWN', connected_confirmed: false,
    connected_evidence_ref: null, provider_result_ref: null, connected_at: null,
    audio: { playable: false, audio_ref: null, access_status: 'DENIED' } };
  const fixture = timelineFixture({ sessions: [...timelineFixture().sessions, deniedVoice] });
  const srv = server({ fixture });
  const { x } = await openThread(srv);
  x.click('view-audio');
  await flush();
  const html = x.e('threadApp').innerHTML;
  assert.ok(html.includes('沒有播放這段錄音的權限'), 'DENIED 必須明確顯示權限不足／撤權，不是「無法判定」');
  assert.ok(!html.includes('目前無法判定錄音存取狀態'), 'DENIED 不應落到 UNKNOWN 的通用文字');
});

test('access_controls：UNAVAILABLE（符合播放資格但沒有錄音檔案）顯示明確原因，不是通用的「無法判定」', async () => {
  const unavailableVoice = { session_id: 's4', conversation_id: 'c4', channel_type: 'VOICE', account: { tenant_id: 'A', id: 'acct-1' },
    provider_session_ref: 'ref-4', case: { tenant_id: 'A', id: 'case-1' }, consent: null,
    raw_status: 'ACTIVE', connection_status: 'UNKNOWN', connected_confirmed: false,
    connected_evidence_ref: null, provider_result_ref: null, connected_at: null,
    audio: { playable: false, audio_ref: null, access_status: 'UNAVAILABLE' } };
  const fixture = timelineFixture({ sessions: [...timelineFixture().sessions, unavailableVoice] });
  const srv = server({ fixture });
  const { x } = await openThread(srv);
  x.click('view-audio');
  await flush();
  const html = x.e('threadApp').innerHTML;
  assert.ok(html.includes('沒有可播放的錄音檔案'), 'UNAVAILABLE 必須明確顯示沒有錄音檔案，不是「無法判定」');
  assert.ok(!html.includes('目前無法判定錄音存取狀態'), 'UNAVAILABLE 不應落到 UNKNOWN 的通用文字');
});

// --- Codex 五輪獨審重現案例（P0 access_controls：pendingWorkContinuation 跨租戶寫入） ---
test('P0 access_controls：release 逾時卡住的 work 續辦記憶綁定已驗證登入的 tenant；切店後開到另一個租戶同 id 的 Thread，不得被誤判成原本的 release 查核確定生效，不得對它送出 work.return-to-ai（跨租戶寫入）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/release', () => {
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_RESUME_PENDING', owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: false } } };
    return json({ state: 'AI_RESUME_PENDING' });
  });
  const originalFetch = srv.fetchSession;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/release') {
      await originalFetch(path, options); // 伺服器端真的生效了
      throw new TypeError('response lost'); // 但這一次的回應遺失
    }
    return originalFetch(path, options);
  };
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  let returnedProposal;
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', options => {
    returnToAiCalls += 1;
    returnedProposal = JSON.parse(options.body).ai_proposal;
    return json({ owner_epoch: 99 });
  });

  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.e('return-unresolved').value = 'todo';
  x.click('release');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL', '回應遺失，當下不能假裝已完成');
  assert.equal(returnToAiCalls, 0);

  await m.handle('back');
  await flush();

  const TENANT_B = { tenant_id: 'B', subject_kind: 'MERCHANT_USER', capabilities: ['workbench:read', 'workbench:write'] };
  srv.setContext(TENANT_B);
  // 0015_conversation_thread.up.sql 主鍵是 (tenant_id, id)：B 租戶剛好也有一個 id 相同的 Thread
  // t1，而且它的 ownership 轉移形狀（AI_RESUME_PENDING、epoch 4）恰好與 A 租戶那次卡住的 release
  // 完全一樣——這不是刻意挑選的巧合測資，是主鍵設計本身就允許的真實情境。
  srv.served = {
    schema_version: '1.1', view_state: 'READY', has_omitted_items: false,
    header: {
      tenant_id: 'B', thread: { tenant_id: 'B', id: 't1' }, revision: 5, schema_version: '1.1', environment: 'MOCK',
      identity: { status: 'VERIFIED', verified: true, method: 'OTP', subject: null, active_identity_grant: null, authorizes_execution: false },
      ownership: { state: 'AI_RESUME_PENDING', owner: { tenant_id: 'B', id: 'ai-1' }, owner_epoch: 4, expires_at: null,
        lease_active: true, human_connected: false, handoff_attempt: null, accepted_evidence: null, connected_evidence: null, authorizes_execution: false },
      cases: [{ tenant_id: 'B', id: 'case-1' }], works: [{ tenant_id: 'B', id: 'w1' }],
      active_case: { tenant_id: 'B', id: 'case-1' }, active_case_status: 'KNOWN',
      active_work: { tenant_id: 'B', id: 'w1' }, active_work_status: 'IN_PROGRESS',
      source_of_truth: 'SERVER_EVENT_LOG', uses_browser_storage: false, authorizes_execution: false,
    },
    sessions: [], events: [], operations: [], authorizes_execution: false, read_only: true,
  };

  x.e('switch-tenant-input').value = 'B';
  x.click('switch-store');
  await flush();
  assert.equal(m.ui.state.context.tenant_id, 'B');

  x.e('thread-id-input').value = 't1';
  x.click('open-thread');
  await flush();
  assert.equal(m.ui.state.data.header.tenant_id, 'B');

  await m.handle('recheck');
  await flush();

  assert.equal(m.ui.state.phase, 'READY');
  assert.equal(m.ui.state.data.header.tenant_id, 'B', '仍停在 B 租戶這個 Thread，沒有被悄悄導去別的畫面');
  assert.equal(returnToAiCalls, 0, '不同租戶同 id 的 Thread 不得被誤判成原本卡住的 release 查核確定生效，不得對它送出 work.return-to-ai');
  assert.equal(returnedProposal, undefined);
});

// --- Codex 五輪獨審重現案例（human_workflow：UNKNOWN 兩次空查解除後，插入別內容再重送原內容換鍵） ---
test('human_workflow：reply 逾時卡住兩次空查解除後，先插入另一段不同內容的回覆、再重送最初那段內容，仍須沿用最初的 Idempotency-Key（記憶不能只記「最近一次」）', async () => {
  const srv = server();
  const { x, m } = await openThread(srv);
  const keys = [];
  const originalFetch = srv.fetchSession;
  let firstReplyLost = true;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/reply') {
      keys.push(options.headers['Idempotency-Key']);
      if (firstReplyLost) { firstReplyLost = false; throw new TypeError('network lost'); }
    }
    return originalFetch(path, options);
  };

  x.e('reply-causation').value = 'inbound-1';
  x.e('reply-text').value = 'hello';
  x.click('reply');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');

  x.click('recheck');
  await flush();
  x.click('recheck');
  await flush();
  assert.equal(m.ui.state.pending, undefined, '兩次重整都查無這段內容對應的事件，弱證據確定未套用，應解除卡住');

  x.e('reply-causation').value = 'inbound-1';
  x.e('reply-text').value = 'other';
  x.click('reply');
  await flush();
  assert.ok(m.ui.state.data.events.some(e => e.event_type === 'HUMAN_RESPONSE' && e.event_id === keys[1]), '插入的另一段內容應該正常送出成功');

  x.e('reply-causation').value = 'inbound-1';
  x.e('reply-text').value = 'hello';
  x.click('reply');
  await flush();

  assert.equal(keys.length, 3);
  assert.equal(keys[0], keys[2],
    '重送的是跟最初那次完全相同的內容（hello），即使中間插入過另一段不同內容的回覆，也必須找回最初那把 Idempotency-Key，不能因為記憶只存「最近一次」而換成一把新的——原本逾時的那次請求可能稍後才真正落地，換鍵重送會讓它與這次重送變成兩筆重複的人工回覆');
});

// --- Codex 五輪獨審重現案例（human_workflow：release 查核確定生效後，續辦 work.return-to-ai 本身又逾時中斷） ---
// Codex 獨審接續二十二輪重現（第二十三輪）：同前一項，lease-evidence 未部署時改為人工確認，
// 這裡額外驗證「真人確認後續辦的 work.return-to-ai 本身又逾時」時既有的查核入口／間接確認
// 恢復行為不受影響。
test('human_workflow：release 查核確定生效（lease-evidence 未部署，真人明確確認後）、續辦 work.return-to-ai 本身又逾時卡住時，保留人工資訊與查核入口，不悄悄落回首頁；原 Thread 顯示已經生效後能從查核畫面恢復（take-over／return-to-ai 失敗與恢復）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/release', () => {
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_RESUME_PENDING', owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: false } } };
    return json({ state: 'AI_RESUME_PENDING' });
  });
  let releaseAttempts = 0;
  const originalFetch = srv.fetchSession;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/release') {
      releaseAttempts += 1;
      const result = await originalFetch(path, options); // 伺服器端真的生效了
      if (releaseAttempts === 1) throw new TypeError('response lost'); // 但這一次的回應遺失
      return result;
    }
    return originalFetch(path, options);
  };
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', () => {
    returnToAiCalls += 1;
    throw new TypeError('lost'); // work.return-to-ai 這次送出本身也逾時
  });

  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.e('return-unresolved').value = 'todo';
  x.click('release');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');
  assert.equal(returnToAiCalls, 0, '還沒查核確定 release 生效之前，不能提早續辦');

  x.click('recheck');
  await flush();
  assert.equal(returnToAiCalls, 0, '第一次重整只是第一次觀察，還不足以確定生效');

  x.click('recheck');
  await flush();
  // release 連續兩次重整確定生效（弱證據），但 lease-evidence 未部署，查無強證據，改為呈現
  // 人工確認畫面，真人明確點擊後才續辦 work.return-to-ai，這次送出本身又逾時失敗。
  assert.equal(releaseAttempts, 1, '不能重送 release 本身');
  assert.equal(returnToAiCalls, 0, '查無強證據，先呈現人工確認，不能自動送出');
  x.click('confirm-return-to-ai');
  await flush();
  assert.equal(returnToAiCalls, 1, '真人明確點擊確認後應該嘗試續辦一次 work.return-to-ai');
  assert.equal(m.ui.state.route.group, 'work', '卡在 work 路由，還沒有查核確定結果');
  let html = x.e('threadApp').innerHTML;
  assert.ok(html.includes('Work 操作查核中'), '不能悄悄落回首頁，必須保留人工資訊與查核入口');
  assert.ok(!/id="thread-id-input"/.test(html), '不是首頁畫面');

  x.click('recheck');
  await flush();
  assert.equal(returnToAiCalls, 1, '重讀原 Thread 還看不到生效，不能對同一個 work 資源盲目重送');
  html = x.e('threadApp').innerHTML;
  assert.ok(html.includes('Work 操作查核中'), '查無證據，維持查核中');

  // 其實伺服器端的 work.return-to-ai 已經套用成功，只是客戶端一直沒收到回應——這會反映在原
  // Thread 的 ownership 上（AI_ACTIVE、epoch 再往前推進一次）。
  srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
    state: 'AI_ACTIVE', owner: { tenant_id: 'A', id: 'ai-2' }, owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: false } } };
  x.click('recheck');
  await flush();

  assert.equal(m.ui.state.route.group, 'thread', '原 Thread 顯示已經生效後，應該從查核畫面恢復回 Thread');
  assert.equal(m.ui.state.data.header.ownership.state, 'AI_ACTIVE');
  assert.equal(m.ui.state.data.header.ownership.owner_epoch, 5);
});

// --- Codex 六輪獨審重現案例（P0 human_workflow：同店另一操作造成相同轉移形狀但換了別的 Work） ---
test('P0 human_workflow：release 完全未套用，同店另一操作恰好造成一模一樣的 ownership 轉移但換了別的 active_work，不得被誤判成這次 release 查核確定生效、不得對換掉的 Work 送出 return-to-ai（當前關聯核對）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } });
  const srv = server({ fixture });
  // 這次 release 完全未套用——伺服器端根本沒有處理過它，不是「生效但回應遺失」。
  srv.addRoute('/v1/threads/t1/release', () => { throw new TypeError('network lost'); });
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  let returnedProposal;
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', options => {
    returnToAiCalls += 1;
    returnedProposal = JSON.parse(options.body).ai_proposal;
    return json({ owner_epoch: 99 });
  });

  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.e('return-unresolved').value = 'todo';
  x.click('release');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');

  // 同一個 Thread 上，一個完全無關的操作（例如別人把這個 Thread 的 active_work 換成了 w2）
  // 恰好造成跟這次 release 查核在等的一模一樣的 ownership 轉移形狀——不是這次 release 真的生效。
  srv.served = { ...srv.served, header: { ...srv.served.header,
    ownership: { ...srv.served.header.ownership, state: 'AI_RESUME_PENDING', owner_epoch: 4, human_connected: false },
    active_work: { tenant_id: 'A', id: 'w2' } } };

  x.click('recheck');
  await flush();
  assert.equal(returnToAiCalls, 0, '第一次重整只是第一次觀察，還不足以確定任何事');
  x.click('recheck');
  await flush();

  assert.equal(returnToAiCalls, 0, '目前的 active_work 已經換成別的 Work，不能證明是這次 release 查核確定生效，不得對它送出 return-to-ai');
  assert.equal(returnedProposal, undefined);
});

// --- Codex 六輪獨審重現案例（human_workflow：舊的 work pending 殘留永久鎖住同一個 Work 資源） ---
// Codex 獨審接續二十二輪重現（第二十三輪）：lease-evidence 未部署，release 改為人工確認，
// 這裡額外驗證真人確認後，續辦的 work.return-to-ai 透過重讀原 Thread 間接確認成功，查核殘留
// 仍會正常釋放，不會永久鎖住同一個 Work 資源之後的其他動作。
test('human_workflow：release 的 work.return-to-ai（lease-evidence 未部署，真人明確確認後）透過重讀原 Thread 間接確認成功後，同一個 Work 之後的新 claim 真的能再次送出 work.take-over，不被舊的查核殘留永久鎖住（釋放已確認的 pending）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/release', () => {
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_RESUME_PENDING', owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: false } } };
    return json({ state: 'AI_RESUME_PENDING' });
  });
  let releaseAttempts = 0;
  const originalFetch = srv.fetchSession;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/release') {
      releaseAttempts += 1;
      const result = await originalFetch(path, options); // 伺服器端真的生效了
      if (releaseAttempts === 1) throw new TypeError('response lost'); // 但這一次的回應遺失
      return result;
    }
    return originalFetch(path, options);
  };
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  // 這次 return-to-ai 本身送出也逾時——只能靠重讀原 Thread 間接確認，不是用 Interaction 自己的
  // verify/reconcile 解除。
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', () => { returnToAiCalls += 1; throw new TypeError('lost'); });

  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.e('return-unresolved').value = 'todo';
  x.click('release');
  await flush();
  x.click('recheck');
  await flush();
  x.click('recheck');
  await flush();
  assert.equal(returnToAiCalls, 0, '查無 lease-evidence 強證據，先呈現人工確認，不能自動送出');
  x.click('confirm-return-to-ai');
  await flush();
  assert.equal(returnToAiCalls, 1, '真人明確點擊確認後才續辦 work.return-to-ai');
  assert.equal(m.ui.state.route.group, 'work', '還卡在 work 查核畫面，return-to-ai 本身的回應還沒確認');

  // 伺服器端其實已經成功，只是客戶端一直沒收到回應——反映在原 Thread 的 ownership 上。
  srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
    state: 'AI_ACTIVE', owner: { tenant_id: 'A', id: 'ai-2' }, owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: false } } };
  x.click('recheck');
  await flush();
  assert.equal(m.ui.state.route.group, 'thread', '原 Thread 顯示已經生效後，應該從查核畫面恢復回 Thread');
  assert.equal(m.ui.state.data.header.ownership.state, 'AI_ACTIVE');

  // 同一個 Work（w1）之後再次被接手：上一輪 return-to-ai 已經透過重讀原 Thread 間接確認成功，
  // 不能讓它在 Interaction 內部留下的查核殘留永久擋住這個 Work 資源之後任何動作（不分哪一種）。
  let takeOverCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/take-over', () => { takeOverCalls += 1; return json({ accepted: true }); });
  // 旅客再次要求真人並排入佇列後，才有下一次接手。
  srv.served = leased(srv.served, { ...QUEUED, owner_epoch: srv.served.header.ownership.owner_epoch + 2 });
  x.click('recheck');
  await flush();
  x.e('take-over-reason').value = 'new';
  x.click('claim');
  await flush();
  assert.equal(takeOverCalls, 1, '上一輪 return-to-ai 已經確認生效，這次全新的 claim 應該能真的送出 work.take-over，不被舊的 pending 卡住');
});

// --- Codex 七輪獨審重現案例（P0 human_workflow：work.return-to-ai 間接確認也要核對當前關聯，
//     不能只看 ownership 轉移形狀） ---
test('P0 human_workflow：release 的 work.return-to-ai 逾時後，重讀原 Thread 發現 ownership 轉移形狀吻合，但目前的 active_work 已經換成別的 Work，不能證明是這次 w1 的 return-to-ai 真的生效，必須保留 w1 查核，不得悄悄解除（當前關聯核對：return-to-ai）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/release', () => {
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_RESUME_PENDING', owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: false } } };
    return json({ state: 'AI_RESUME_PENDING' });
  });
  let releaseAttempts = 0;
  const originalFetch = srv.fetchSession;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/release') {
      releaseAttempts += 1;
      const result = await originalFetch(path, options); // 伺服器端真的生效了
      if (releaseAttempts === 1) throw new TypeError('response lost'); // 但這一次的回應遺失
      return result;
    }
    return originalFetch(path, options);
  };
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  // 這次 return-to-ai 本身送出也逾時——只能靠重讀原 Thread 間接確認。
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', () => { returnToAiCalls += 1; throw new TypeError('lost'); });

  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.e('return-unresolved').value = 'todo';
  x.click('release');
  await flush();
  x.click('recheck');
  await flush();
  x.click('recheck');
  await flush();
  assert.equal(returnToAiCalls, 0, '查無 lease-evidence 強證據，先呈現人工確認，不能自動送出');
  x.click('confirm-return-to-ai');
  await flush();
  assert.equal(returnToAiCalls, 1, '真人明確點擊確認後才續辦 work.return-to-ai');
  assert.equal(m.ui.state.route.group, 'work', '還卡在 work 查核畫面，return-to-ai 本身的回應還沒確認');

  // 伺服器端 ownership 轉移形狀跟這次 w1 return-to-ai 查核在等的一模一樣（AI_ACTIVE、
  // fromEpoch+2），但同時間這個 Thread 的 active_work 已經換成別的 Work（w2）——這可能是
  // 完全無關的別的動作造成，不是這次 w1 的 return-to-ai 真的生效的證據，不能單憑 ownership
  // 轉移形狀就解除 w1 的查核（與六輪 release 查核當前關聯核對同一道理，這裡換成
  // return-to-ai 的間接確認路徑）。
  srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
    state: 'AI_ACTIVE', owner: { tenant_id: 'A', id: 'ai-2' }, owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: false },
    active_work: { tenant_id: 'A', id: 'w2' } } };
  x.click('recheck');
  await flush();

  assert.equal(m.ui.state.route.group, 'work', '目前的 active_work 已經換成別的 Work，不能證明是這次 w1 的 return-to-ai 真的生效，必須保留查核');
  assert.equal(m.ui.state.route.id, 'w1');

  await m.ui.open({ group: 'work', id: 'w1' });
  assert.equal(m.ui.state.phase, 'READY');
  assert.equal(m.ui.state.pending?.unknown, true, '不能悄悄解除 w1 的查核與人工資訊');
});

// --- Codex 八輪獨審重現案例（P0 human_workflow：returnToAiConfirmed 只比對 active_work，
//     沒有像 continuationCurrent() 一樣同時核對 active_case，同店另一操作換了 active_case
//     仍會被誤判成這次 w1 的 return-to-ai 真的生效） ---
test('P0 human_workflow：release 的 work.return-to-ai 逾時後，重讀原 Thread 發現 ownership 轉移形狀吻合、active_work 仍是 w1，但目前的 active_case 已經換成別的 Case，不能證明是這次 w1 的 return-to-ai 真的生效，必須保留 w1 查核，不得悄悄解除（當前關聯核對：return-to-ai 換 Case）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/release', () => {
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_RESUME_PENDING', owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: false } } };
    return json({ state: 'AI_RESUME_PENDING' });
  });
  let releaseAttempts = 0;
  const originalFetch = srv.fetchSession;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/release') {
      releaseAttempts += 1;
      const result = await originalFetch(path, options); // 伺服器端真的生效了
      if (releaseAttempts === 1) throw new TypeError('response lost'); // 但這一次的回應遺失
      return result;
    }
    return originalFetch(path, options);
  };
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', () => { returnToAiCalls += 1; throw new TypeError('lost'); });

  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.e('return-unresolved').value = 'todo';
  x.click('release');
  await flush();
  x.click('recheck');
  await flush();
  x.click('recheck');
  await flush();
  assert.equal(returnToAiCalls, 0, '查無 lease-evidence 強證據，先呈現人工確認，不能自動送出');
  x.click('confirm-return-to-ai');
  await flush();
  assert.equal(returnToAiCalls, 1, '真人明確點擊確認後才續辦 work.return-to-ai');
  assert.equal(m.ui.state.route.group, 'work', '還卡在 work 查核畫面，return-to-ai 本身的回應還沒確認');

  // 伺服器端 ownership 轉移形狀、active_work 都跟這次 w1 return-to-ai 查核在等的一模一樣，
  // 但同時間這個 Thread 的 active_case 已經換成別的 Case（case-2）——這可能是完全無關的
  // 別的動作造成，不是這次 w1 的 return-to-ai 真的生效的證據。
  srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
    state: 'AI_ACTIVE', owner: { tenant_id: 'A', id: 'ai-2' }, owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: false },
    active_case: { tenant_id: 'A', id: 'case-2' } } };
  x.click('recheck');
  await flush();

  assert.equal(m.ui.state.route.group, 'work', '目前的 active_case 已經換成別的 Case，不能證明是這次 w1 的 return-to-ai 真的生效，必須保留查核');
  assert.equal(m.ui.state.route.id, 'w1');

  await m.ui.open({ group: 'work', id: 'w1' });
  assert.equal(m.ui.state.phase, 'READY');
  assert.equal(m.ui.state.pending?.unknown, true, '不能悄悄解除 w1 的查核與人工資訊');
});

test('P0 human_workflow：release 的 work.return-to-ai 逾時後，重讀原 Thread 發現 ownership 轉移形狀吻合、active_work 仍是 w1，但目前的 active_case 已經解除關聯變成 UNKNOWN，不能證明是這次 w1 的 return-to-ai 真的生效，必須保留 w1 查核，不得悄悄解除（當前關聯核對：return-to-ai 解除 Case 關聯）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/release', () => {
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_RESUME_PENDING', owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: false } } };
    return json({ state: 'AI_RESUME_PENDING' });
  });
  let releaseAttempts = 0;
  const originalFetch = srv.fetchSession;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/release') {
      releaseAttempts += 1;
      const result = await originalFetch(path, options); // 伺服器端真的生效了
      if (releaseAttempts === 1) throw new TypeError('response lost'); // 但這一次的回應遺失
      return result;
    }
    return originalFetch(path, options);
  };
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', () => { returnToAiCalls += 1; throw new TypeError('lost'); });

  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.e('return-unresolved').value = 'todo';
  x.click('release');
  await flush();
  x.click('recheck');
  await flush();
  x.click('recheck');
  await flush();
  assert.equal(returnToAiCalls, 0, '查無 lease-evidence 強證據，先呈現人工確認，不能自動送出');
  x.click('confirm-return-to-ai');
  await flush();
  assert.equal(returnToAiCalls, 1, '真人明確點擊確認後才續辦 work.return-to-ai');
  assert.equal(m.ui.state.route.group, 'work', '還卡在 work 查核畫面，return-to-ai 本身的回應還沒確認');

  // 伺服器端 ownership 轉移形狀、active_work 都跟這次 w1 return-to-ai 查核在等的一模一樣，
  // 但同時間這個 Thread 的 active_case 已經解除關聯變成 UNKNOWN／null——這可能是完全無關的
  // 別的動作造成，不是這次 w1 的 return-to-ai 真的生效的證據。
  srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
    state: 'AI_ACTIVE', owner: { tenant_id: 'A', id: 'ai-2' }, owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: false },
    active_case: null, active_case_status: 'UNKNOWN' } };
  x.click('recheck');
  await flush();

  assert.equal(m.ui.state.route.group, 'work', '目前的 active_case 已經解除變成 UNKNOWN，不能證明是這次 w1 的 return-to-ai 真的生效，必須保留查核');
  assert.equal(m.ui.state.route.id, 'w1');

  await m.ui.open({ group: 'work', id: 'w1' });
  assert.equal(m.ui.state.phase, 'READY');
  assert.equal(m.ui.state.pending?.unknown, true, '不能悄悄解除 w1 的查核與人工資訊');
});

// --- Codex 六輪獨審重現案例（human_workflow：兩次完全成功、互不相關的 reply 被誤判成重送） ---
test('human_workflow：兩次完全成功、沒有逾時的獨立 reply 送出同樣內容，必須各自產生新的事件，不得因為沿用重送記憶而被伺服器當成 duplicate reply（確認後新意圖）', async () => {
  const srv = server();
  const { x, m } = await openThread(srv);
  const keys = [];
  const originalFetch = srv.fetchSession;
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/reply') keys.push(options.headers['Idempotency-Key']);
    return originalFetch(path, options);
  };

  x.e('reply-causation').value = 'inbound-1';
  x.e('reply-text').value = 'hello';
  await m.handle('reply');
  await flush();
  assert.equal(m.ui.state.phase, 'READY');

  x.e('reply-causation').value = 'inbound-1';
  x.e('reply-text').value = 'hello';
  await m.handle('reply');
  await flush();
  assert.equal(m.ui.state.phase, 'READY');

  assert.equal(keys.length, 2);
  assert.notEqual(keys[0], keys[1],
    '兩次都是完全成功、沒有逾時的獨立送出，即使內容相同也必須是兩個不同的事件，不能因為沿用重送記憶而被伺服器判成 duplicate reply 擋下');
  assert.equal(m.ui.state.data.events.filter(e => e.event_id === keys[0] || e.event_id === keys[1]).length, 2,
    '兩筆都必須真的成為獨立的事件');
});

// --- FV1-INTERACTION-TIMELINE 十九輪：services/application/threads.py 新增 lease-evidence／
//     transfer-evidence 兩個唯讀核對動作，接線既有的 read_lease_operation_evidence／
//     read_transfer_attempt_evidence，解除連續十八輪的服務層缺口。下列三項驗證用戶端實際
//     呼叫這兩個新端點、以其結果短路既有弱證據查核，以及端點未部署／查核未通過時完全不影響
//     既有流程（不是取代，是補一條更快、更可信的管道）。---
test('P0 human_workflow：claim 逾時後，伺服器端 lease-evidence 核對 verified:true，單次 recheck 就能解除查核並呈現確認畫面，不需要湊滿兩次弱證據觀察', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS',
    ownership: { ...timelineFixture().header.ownership, state: 'HUMAN_REQUESTED', owner: null,
      owner_epoch: 2, human_connected: false, handoff_attempt: { tenant_id: 'A', id: 'attempt-1' },
      accepted_evidence: null, connected_evidence: null } } });
  const srv = server({ fixture });
  let claimAttempts = 0;
  srv.addRoute('/v1/threads/t1/claim', () => {
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' }, owner_epoch: srv.served.header.ownership.owner_epoch + 1, human_connected: true } } };
    return json({ state: 'HUMAN_ACTIVE' });
  });
  const originalFetch = srv.fetchSession;
  let claimKey;
  const leaseEvidenceCalls = [];
  srv.fetchSession = async (path, options) => {
    if (path === '/v1/threads/t1/claim') {
      claimKey = options.headers['Idempotency-Key'];
      claimAttempts += 1;
      const result = await originalFetch(path, options);
      if (claimAttempts === 1) throw new TypeError('response lost');
      return result;
    }
    return originalFetch(path, options);
  };
  srv.addRoute('/v1/threads/t1/lease-evidence', options => {
    leaseEvidenceCalls.push(JSON.parse(options.body));
    return json({ verified: true, state: 'HUMAN_ACTIVE', resulting_epoch: 3 });
  });
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let takeOverCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/take-over', () => { takeOverCalls += 1; return json({ accepted: true }); });

  const { x, m } = await openThread(srv);
  x.e('take-over-reason').value = 'inbox';
  x.click('claim');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');

  x.click('recheck');
  await flush();

  assert.equal(claimAttempts, 1, '不能重送 claim 本身');
  assert.equal(leaseEvidenceCalls.length, 1, '只在卡住的 claim 真的是我們自己記下 attempt 的那一筆時才查核');
  assert.deepEqual(leaseEvidenceCalls[0], { event_id: claimKey, kind: 'CLAIM',
    attempt_id: 'attempt-1', expected_epoch: 2 },
    'lease-evidence 送出的 event_id／attempt_id／expected_epoch 必須是原本那次 claim 實際使用的值，不是查核當下另外猜的');
  assert.equal(takeOverCalls, 0, 'verified:true 只解除查核，不代表用戶端已核對是本人，仍需真人明確點擊確認才送出 work.take-over');
  assert.ok(x.e('threadApp').innerHTML.includes('confirm-take-over-btn'),
    '單次 recheck（不是既有弱證據機制要求的兩次）就應該呈現確認畫面，因為 lease-evidence 已經是伺服器端核對過的結果');

  x.click('confirm-take-over');
  await flush();
  assert.equal(takeOverCalls, 1);
});

test('P0 human_workflow：release 逾時後，伺服器端 lease-evidence 連續核對 verified:false，即使既有弱證據機制（連續兩次一致觀察）自己判定弱 RESOLVED，也不得單憑這個判定對 Work 送出 return-to-ai；原鍵一旦真的查核到 verified:true 才放行續辦（Codex 十九輪獨審重現：弱判定在查核前清除 pending，不能憑相同狀態把別次同 actor 操作當本次成功）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } });
  const srv = server({ fixture });
  // 只有第一次 release 逾時（回應遺失）；同一個 actor 之後重新操作一次 release（不同的
  // expected_epoch、不同的 Idempotency-Key）必須正常完成，不被第一筆未核實的攔阻永久鎖住。
  let releaseAttempts = 0;
  srv.addRoute('/v1/threads/t1/release', () => {
    releaseAttempts += 1;
    const owner_epoch = srv.served.header.ownership.owner_epoch + 1;
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_RESUME_PENDING', owner_epoch, human_connected: false } } };
    if (releaseAttempts === 1) throw new TypeError('response lost');
    return json({ state: 'AI_RESUME_PENDING', owner_epoch });
  });
  let leaseEvidenceCalls = 0;
  srv.addRoute('/v1/threads/t1/lease-evidence', () => {
    leaseEvidenceCalls += 1;
    return json({ verified: false, state: null, resulting_epoch: null });
  });
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', () => { returnToAiCalls += 1; return json({ accepted: true }); });

  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.e('return-unresolved').value = 'todo';
  x.click('release');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');

  x.click('recheck');
  await flush();
  assert.ok(leaseEvidenceCalls >= 1, '卡住期間應該嘗試用 lease-evidence 主動查核');
  assert.equal(returnToAiCalls, 0, 'verified:false 不是「確定未套用」，必須維持查核，不得視為確定結果');
  assert.ok(m.ui.state.pending?.unknown, '第一次重整（不論 lease-evidence 查核結果為何）都還不足以靠既有弱證據機制解除');

  // 第二次重整：既有弱證據機制（threadReconciliation／confirmWeak）連續觀察到兩次一致的
  // 轉移形狀，會在 ui.refresh() 內部自己判定弱 RESOLVED（這是它既有的既知殘留風險，見
  // interaction.mjs 的說明：無法排除「別次同一個 actor 的操作恰好造成一模一樣的轉移形
  // 狀」）。lease-evidence 這次依然明確回報 verified:false——這代表伺服器端已經用更可信
  // 的原始 event_id／attempt 核對過，不是「這個查核管道暫時用不了」。即使畫面因為弱證據
  // 解除而恢復正常（READY、pending 清空），也不能讓它驅動一次真正對 Work 送出的
  // work.return-to-ai 寫入。
  x.click('recheck');
  await flush();
  assert.equal(returnToAiCalls, 0,
    '原鍵（lease-evidence 已明確查核為 verified:false 的這一筆）未核實，即使弱證據機制自己判定弱 RESOLVED，也禁止自動對 Work 送出寫入');
  assert.equal(x.e('return-summary').value, 'hello', '人工填寫的交還摘要仍須保留，不因弱判定清空而遺失');

  // 同一個 actor 之後又接手，重新操作一次 release（不同的 expected_epoch、不同的 Idempotency-Key）：
  // 這是一次全新、合法的操作，不得被第一筆未核實的攔阻永久鎖住——這次直接成功（不逾時），
  // 走的是 submit() 的 RECEIVED 分支，不經過 lease-evidence，必須正常續辦 return-to-ai。
  srv.served = leased(srv.served, { state: 'HUMAN_ACTIVE', owner_epoch: srv.served.header.ownership.owner_epoch + 4 });
  x.click('recheck');
  await flush();
  x.click('release');
  await flush();
  assert.equal(releaseAttempts, 2, '第二次操作必須真的送出 release（不同鍵），不是被攔阻而完全不送');
  assert.equal(returnToAiCalls, 1, '合法的新一次 release 必須正常續辦 work.return-to-ai，不受第一筆未核實攔阻影響');
});

// Codex 二十一輪獨審重現（P0 human_workflow）：先前查不查核 lease-evidence 看的是
// ui.state.pending 還在不在；既有弱證據機制（threadReconciliation／confirmWeak）連續兩次
// 一致觀察就會把 pending 自己解除，這個解除跟 lease-evidence 查核管道本身暫時失敗
// （CHANNEL_UNAVAILABLE 503，不是明確的 verified:false，也不是端點未部署的 404）完全無關、
// 彼此獨立；pending 一旦被解除，recheck 就不再呼叫 lease-evidence（查核管道永遠卡住、原鍵
// 再也查不到任何結果），且 maybeContinueWork() 會誤判「沒有明確查核為 verified:false」而對
// Work 送出一次真正的 return-to-ai，即使原鍵從頭到尾都沒有被 lease-evidence 真正核對過。
test('P0 human_workflow：release 逾時後，lease-evidence 查核管道連續暫時失敗（CHANNEL_UNAVAILABLE），即使既有弱證據機制自己把 pending 解除，仍須繼續每次 recheck 都嘗試查核、不得對 Work 送出 return-to-ai；原鍵之後查到明確 verified:true 才續辦一次，且保留人工填寫的交還摘要（Codex 二十一輪獨審重現）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/release', () => {
    const owner_epoch = srv.served.header.ownership.owner_epoch + 1;
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_RESUME_PENDING', owner_epoch, human_connected: false } } };
    throw new TypeError('response lost');
  });
  let leaseEvidenceCalls = 0;
  srv.addRoute('/v1/threads/t1/lease-evidence', () => {
    leaseEvidenceCalls += 1;
    // 前兩次查核管道本身暫時不可用；第三次才真的查到明確結果。
    if (leaseEvidenceCalls < 3) return json({ code: 'CHANNEL_UNAVAILABLE' }, 503);
    return json({ verified: true, state: 'AI_RESUME_PENDING', resulting_epoch: 4 });
  });
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', () => { returnToAiCalls += 1; return json({ accepted: true }); });

  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.e('return-unresolved').value = 'todo';
  x.click('release');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');

  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 1);
  assert.equal(returnToAiCalls, 0, '查核管道暫時失敗，不是確定結果，不得送出 return-to-ai');

  // 第二次 recheck：既有弱證據機制可能已經連續兩次觀察到一致的轉移形狀、自己判定弱
  // RESOLVED（pending 被解除），但 lease-evidence 這次依然只是查核管道暫時失敗，不是明確
  // verified:false／verified:true，也不能被這個解除動作擋住、不再嘗試查核。
  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 2, '不論既有弱證據機制是否已經把 pending 解除，查核管道暫時失敗期間每次 recheck 仍須繼續嘗試 lease-evidence');
  assert.equal(returnToAiCalls, 0, '原鍵仍未查核到明確結果，即使畫面因弱證據解除而顯示正常，也不得送出 return-to-ai');
  assert.equal(x.e('return-summary').value, 'hello', '人工填寫的交還摘要仍須保留，不因弱判定或查核暫時失敗而遺失');

  // 第三次 recheck：lease-evidence 終於查到明確的 verified:true，必須續辦一次 return-to-ai。
  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 3);
  assert.equal(returnToAiCalls, 1, 'lease-evidence 一旦明確查到 verified:true 必須續辦 return-to-ai');

  // 第四次 recheck：原鍵已經查到明確結果並續辦完成，不得重複查核或重複送出。
  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 3, '原鍵已經查到明確結果，不應該再被重複查核');
  assert.equal(returnToAiCalls, 1, '不得對同一筆已經續辦過的 return-to-ai 重複送出');
});

// Codex 二十二輪獨審重現（P0 human_workflow）：先前把任一次 404 都當成「這個部署根本沒有
// 這個端點」，不分這是這一筆查核從未拿到過任何回應、還是已經拿到過明確 verified:false（證明
// 端點確實存在）之後才出現的 404。第一次已經確認有查核管道，第二次 404 不能反過來證明原鍵
// 查核到了確定結果——應該繼續當成查核管道本身的暫時狀況，維持查核、不得讓既有弱證據機制
// 誤放行續辦；之後連續幾次 404 也一樣，直到真的查到 verified:true 才續辦一次。
test('P0 human_workflow：release 逾時後，lease-evidence 第一次已查到 verified:false（證明端點存在），之後接連幾次 404，不得被誤判成「這個部署沒有這個端點」而退回弱證據放行 return-to-ai；之後查到明確 verified:true 才續辦一次，且保留人工填寫的交還摘要（Codex 二十二輪獨審重現：單次 404 誤判 NO_CHANNEL 放行 return-to-ai）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/release', () => {
    const owner_epoch = srv.served.header.ownership.owner_epoch + 1;
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_RESUME_PENDING', owner_epoch, human_connected: false } } };
    throw new TypeError('response lost');
  });
  let leaseEvidenceCalls = 0;
  srv.addRoute('/v1/threads/t1/lease-evidence', () => {
    leaseEvidenceCalls += 1;
    // 第一次明確查到 verified:false（證明這個部署確實有這個端點）；接著兩次都是 404
    // （RESOURCE_NOT_FOUND，不是明確的 verified 結果，也不是「這個部署沒有這個端點」——
    // 第一次已經證明過有）；第四次才終於查到明確的 verified:true。
    if (leaseEvidenceCalls === 1) return json({ verified: false, state: null, resulting_epoch: null });
    if (leaseEvidenceCalls < 4) return json({ code: 'RESOURCE_NOT_FOUND' }, 404);
    return json({ verified: true, state: 'AI_RESUME_PENDING', resulting_epoch: 4 });
  });
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', () => { returnToAiCalls += 1; return json({ accepted: true }); });

  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.e('return-unresolved').value = 'todo';
  x.click('release');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');

  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 1);
  assert.equal(returnToAiCalls, 0, 'verified:false 不是「確定未套用」，必須維持查核');

  // 第二次 recheck：lease-evidence 這次回 404，但第一次已經證明過這個端點存在；既有弱證據
  // 機制可能已經連續兩次觀察到一致的轉移形狀、自己判定弱 RESOLVED（pending 被解除），這個
  // 404 不得被誤判成「這個部署沒有這個端點」而退回弱證據，也不得被這個解除動作擋住、不再
  // 嘗試查核。
  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 2, '端點已確認存在，404 不得被當成未部署而停止查核');
  assert.equal(returnToAiCalls, 0, '單次 404 不能證明原鍵查核到確定結果，不得退回弱證據放行 return-to-ai');

  // 第三次 recheck：再一次 404，仍須繼續查核。
  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 3, '連續多次 404（端點已確認存在）仍須繼續每次 recheck 都嘗試查核');
  assert.equal(returnToAiCalls, 0, '原鍵仍未查核到明確結果，不得送出 return-to-ai');
  assert.equal(x.e('return-summary').value, 'hello', '人工填寫的交還摘要仍須保留，不因連續 404 而遺失');

  // 第四次 recheck：終於查到明確的 verified:true，必須續辦一次 return-to-ai。
  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 4);
  assert.equal(returnToAiCalls, 1, 'lease-evidence 一旦明確查到 verified:true 必須續辦 return-to-ai');

  // 第五次 recheck：原鍵已經查到明確結果並續辦完成，不得重複查核或重複送出。
  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 4, '原鍵已經查到明確結果，不應該再被重複查核');
  assert.equal(returnToAiCalls, 1, '不得對同一筆已經續辦過的 return-to-ai 重複送出');
});

// Codex 獨審接續二十二輪重現（P0 human_workflow，候選 feb593554757d2d43743def38536b40c9f1fe68f
// 退修）：上一項回歸只涵蓋「已經查到 verified:false 之後才出現的 404」，沒有涵蓋「查核這一筆
// 從頭到尾第一次呼叫就是 404」——二十二輪的修正把「從未確認過端點存在」時收到的第一次 404
// 直接判成 NO_CHANNEL、清空 pendingLeaseAttempt 誤放行 return-to-ai。單次 404 不足以證明這個
// 部署沒有這個端點（leaseEvidenceOutcome() 改為要求連續兩次一致觀察才算數，與這個檔案裡弱證據
// 機制本身的既有慣例一致）。這裡第一次是 404（尚未達到門檻，必須繼續查核），第二次才查到明確
// verified:false（證明端點確實存在），第三次又是一次 404（已確認端點存在後的 404，沿用二十二
// 輪既有行為，不得被誤判成未部署），第四次終於查到 verified:true；全程都不得誤放行，只有最後
// 查到 verified:true 才續辦一次。
test('P0 human_workflow：release 逾時後，lease-evidence 第一次就是 404（查核這一筆從未呼叫成功過，尚未連續兩次，不得判成未部署）、之後才查到 verified:false（證明端點存在）、再一次 404、最後才查到明確 verified:true，全程不得被誤判放行 return-to-ai，只有明確核實才續辦一次（Codex 獨審接續二十二輪重現：首次 404 誤判 NO_CHANNEL 放行 return-to-ai）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/release', () => {
    const owner_epoch = srv.served.header.ownership.owner_epoch + 1;
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_RESUME_PENDING', owner_epoch, human_connected: false } } };
    throw new TypeError('response lost');
  });
  let leaseEvidenceCalls = 0;
  srv.addRoute('/v1/threads/t1/lease-evidence', () => {
    leaseEvidenceCalls += 1;
    // 第一次：從未查核成功過，單次 404（RESOURCE_NOT_FOUND，尚未連續兩次）。第二次：明確
    // verified:false（證明端點存在）。第三次：verified:false 之後再一次 404。第四次：終於查到
    // verified:true。
    if (leaseEvidenceCalls === 1) return json({ code: 'RESOURCE_NOT_FOUND' }, 404);
    if (leaseEvidenceCalls === 2) return json({ verified: false, state: null, resulting_epoch: null });
    if (leaseEvidenceCalls === 3) return json({ code: 'RESOURCE_NOT_FOUND' }, 404);
    return json({ verified: true, state: 'AI_RESUME_PENDING', resulting_epoch: 4 });
  });
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', () => { returnToAiCalls += 1; return json({ accepted: true }); });

  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.e('return-unresolved').value = 'todo';
  x.click('release');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');

  // 第一次 recheck：從未查核成功過的第一次呼叫就是 404，尚未連續兩次，不得判成 NO_CHANNEL
  // 而清空 pendingLeaseAttempt、退回弱證據誤放行。
  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 1);
  assert.equal(returnToAiCalls, 0, '查核這一筆的第一次呼叫就 404，單一樣本不能證明這個部署沒有這個端點，不得退回弱證據放行 return-to-ai');

  // 第二次 recheck：查到明確 verified:false（證明端點存在），但這不是「確定未套用」，仍須
  // 繼續查核；pendingLeaseAttempt 必須仍在，證明第一次的 404 沒有被誤判成 NO_CHANNEL 清空。
  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 2, 'pendingLeaseAttempt 不得因單次 404 被清空，下次 recheck 仍須真的發出查核請求');
  assert.equal(returnToAiCalls, 0, 'verified:false 不是「確定未套用」，必須維持查核');
  assert.equal(x.e('return-summary').value, 'hello', '人工填寫的交還摘要仍須保留');

  // 第三次 recheck：verified:false 之後又一次 404，端點已確認存在，一樣只是查核管道暫時
  // 失敗，不是「端點不存在」。
  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 3, 'verified:false 之後出現的 404 同樣不得被當成未部署而停止查核');
  assert.equal(returnToAiCalls, 0, '原鍵仍未查核到明確結果，不得送出 return-to-ai');

  // 第四次 recheck：終於查到明確的 verified:true，必須續辦一次 return-to-ai。
  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 4);
  assert.equal(returnToAiCalls, 1, 'lease-evidence 一旦明確查到 verified:true 必須續辦 return-to-ai');

  // 第五次 recheck：原鍵已經查到明確結果並續辦完成，不得重複查核或重複送出。
  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 4, '原鍵已經查到明確結果，不應該再被重複查核');
  assert.equal(returnToAiCalls, 1, '不得對同一筆已經續辦過的 return-to-ai 重複送出');
});

// Codex 獨審接續二十二輪重現（第二十三輪，候選 69c19db3d979f6c91b15bf74b719f0feb919f322
// 退修）：上一項回歸只涵蓋「第一次 404 尚未連續兩次」與「端點已確認存在後的 404」兩種情境，
// 沒有涵蓋「從未確認過端點存在時，連續兩次 404 恰好都發生在真正查到 verified:false 之前」——
// 這正是二十二輪修正把門檻定成「連續兩次」之後，仍可以構造出來的序列：門檻在查到任何明確
// 結果之前就先被觸發，對一筆從未查核到任何明確結果的原鍵誤放行 return-to-ai。把上一項回歸的
// 模擬回應從 404→verified:false→404→verified:true 換成 404→404→verified:false→verified:true
// （只調換第二、三次的回應，其餘不變）即可重現：先在本輪修正前的程式碼上驗證第二次 recheck
// 後 returnToAiCalls 從預期 0 變成實際 1；套用本輪修正（lease-evidence 不再用 404 次數判斷
// NO_CHANNEL）後，不論 404 與明確結果出現的先後順序為何，都只有真正查到 verified:true 才會
// 自動續辦一次，不再受到「剛好連續幾次都是 404」這個巧合影響。
test('P0 human_workflow：release 逾時後，lease-evidence 連續兩次都是 404、接著才查到 verified:false（證明端點存在）、最後查到明確 verified:true，即使 404 恰好發生在查到任何明確結果之前，也不得被誤判成未部署而放行 return-to-ai，只有明確核實才續辦一次（第二十三輪重現：連續兩次 404 的門檻可以用同一手法在真正查到結果前被觸發，不再用 404 次數判斷）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/release', () => {
    const owner_epoch = srv.served.header.ownership.owner_epoch + 1;
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_RESUME_PENDING', owner_epoch, human_connected: false } } };
    throw new TypeError('response lost');
  });
  let leaseEvidenceCalls = 0;
  srv.addRoute('/v1/threads/t1/lease-evidence', () => {
    leaseEvidenceCalls += 1;
    // 第一、二次：從未查核成功過，連續兩次都是 404（RESOURCE_NOT_FOUND）——這正是先前「連續
    // 兩次視為 NO_CHANNEL」的門檻。第三次：才查到明確 verified:false（證明端點存在）。
    // 第四次：終於查到 verified:true。
    if (leaseEvidenceCalls <= 2) return json({ code: 'RESOURCE_NOT_FOUND' }, 404);
    if (leaseEvidenceCalls === 3) return json({ verified: false, state: null, resulting_epoch: null });
    return json({ verified: true, state: 'AI_RESUME_PENDING', resulting_epoch: 4 });
  });
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', () => { returnToAiCalls += 1; return json({ accepted: true }); });

  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.e('return-unresolved').value = 'todo';
  x.click('release');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');

  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 1);
  assert.equal(returnToAiCalls, 0, '第一次查核從未呼叫成功過，單一樣本不能證明任何事');

  // 第二次 recheck：連續第二次 404——先前版本的門檻在這裡就會判成 NO_CHANNEL、清空
  // pendingLeaseAttempt，疊加弱證據機制剛好也達到兩次一致觀察，誤放行 return-to-ai；而這一筆
  // 查核其實在下一次就會查到明確的 verified:false，證明這個部署確實有這個端點，連續兩次 404
  // 只是巧合，不是真的沒有這個端點。
  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 2, 'pendingLeaseAttempt 不得因任意次數的 404 被清空，下次 recheck 仍須真的發出查核請求');
  assert.equal(returnToAiCalls, 0, '連續兩次 404 不能證明這個部署沒有這個端點，不得退回弱證據放行 return-to-ai');
  assert.equal(x.e('return-summary').value, 'hello', '人工填寫的交還摘要仍須保留，不因連續 404 而遺失');

  // 第三次 recheck：查到明確 verified:false，證明端點確實存在，但仍非「確定未套用」。
  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 3);
  assert.equal(returnToAiCalls, 0, 'verified:false 不是「確定未套用」，必須維持查核');

  // 第四次 recheck：終於查到明確的 verified:true，必須續辦一次 return-to-ai。
  x.click('recheck');
  await flush();
  assert.equal(leaseEvidenceCalls, 4);
  assert.equal(returnToAiCalls, 1, 'lease-evidence 一旦明確查到 verified:true 必須續辦 return-to-ai');
});

// Codex 獨審接續二十二輪重現（第二十三輪，候選 69c19db3d979f6c91b15bf74b719f0feb919f322
// 退修）：上一輪把「連續兩次 404 視為 NO_CHANNEL」當成相容無端點部署的獨立依據，但重複的
// RESOURCE_NOT_FOUND 本身無法獨立確認「這個部署沒有這個端點」——`sed '2052s/=== 2/=== 3/;
// 2053s/=== 3/=== 2/' thread_workbench_dom.test.mjs` 把上一項回歸的模擬回應換成
// 404→404→false→true 就重現：連續兩次 404 的門檻在真正查到 verified:false 之前就先觸發，
// 對一筆從未查核到任何明確結果的原鍵誤放行 return-to-ai（見 leaseEvidenceOutcome() 的說明，
// 不再提高門檻次數，門檻次數這個方向治標不治本）。從未部署 lease-evidence 這個端點的環境
// （例如沒有註冊這條路由的既有部署）現在不會再被判成 NO_CHANNEL：lease-evidence 會一路
// 保持 FAILED（與逾時／5xx／網路同一處理），原鍵與人工填寫的交還摘要安全停留在查核中，
// 不會因為任意次數的 404 就自動交還；但既有弱證據機制（owner_epoch／狀態連續兩次一致觀察）
// 仍會判定轉移形狀吻合，改為呈現明確的人工確認（見 renderContinuationConfirmation()／
// maybeContinueWork() 的說明），真人核對後明確點擊才真的送出 work.return-to-ai，不是繼續
// 自動放行、也不是永遠卡住查無出口。
test('P0 human_workflow：release 逾時後，lease-evidence 連續多次都是 404（從未部署這個端點），任意次數的 404 都不得自動視為 NO_CHANNEL 放行 return-to-ai；改為安全停留並呈現人工確認，真人明確點擊後才續辦（Codex 獨審接續二十二輪重現：相容無端點部署改走人工確認，不再靠 404 次數自動交還）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/release', () => {
    const owner_epoch = srv.served.header.ownership.owner_epoch + 1;
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_RESUME_PENDING', owner_epoch, human_connected: false } } };
    throw new TypeError('response lost');
  });
  // 刻意不註冊 /v1/threads/t1/lease-evidence——模擬從未部署這個端點的環境，伺服器端回
  // 既有預設的 404（RESOURCE_NOT_FOUND，見 server() 的說明）。
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'BOOKING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', () => { returnToAiCalls += 1; return json({ accepted: true }); });

  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.e('return-unresolved').value = 'todo';
  x.click('release');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');

  x.click('recheck');
  await flush();
  assert.equal(returnToAiCalls, 0, '第一次查核從未呼叫成功過，弱證據機制也還只是第一次觀察，都不足以放行');

  x.click('recheck');
  await flush();
  assert.equal(returnToAiCalls, 0, '連續兩次 404 不得被自動視為 NO_CHANNEL 放行 return-to-ai，即使弱證據機制已經判定轉移形狀吻合，也要先呈現人工確認');
  assert.ok(x.e('threadApp').innerHTML.includes('hello'), '人工填寫的交還摘要仍須保留在確認畫面上');

  // 第三、四次 recheck：再多幾次 404，安全停留，絕不能因為次數增加就改變行為、自動放行。
  x.click('recheck');
  await flush();
  x.click('recheck');
  await flush();
  assert.equal(returnToAiCalls, 0, '任意次數的 404 都不得自動放行，必須安全停留並持續呈現人工確認');

  x.click('confirm-return-to-ai');
  await flush();
  assert.equal(returnToAiCalls, 1, '真人明確點擊確認後才真的送出 return-to-ai');
  assert.equal(m.ui.state.route.group, 'thread', 'return-to-ai 送出成功（RECEIVED），應該從查核畫面恢復回原 Thread');
});

test('human_workflow：轉接送出後（REQUESTED），真人點擊查核轉接結果會呼叫 transfer-evidence（用 attempt_id，不是顯示用的 transfer_id）並更新畫面為實際查核到的接通狀態', async () => {
  const srv = server();
  const { x, m } = await openThread(srv);
  srv.addRoute('/v1/threads/t1/transfer', () => json({ state: 'REQUESTED', transfer_id: 'tr-remote-1', attempt_id: 'ta-local-1' }));
  const evidenceCalls = [];
  srv.addRoute('/v1/threads/t1/transfer-evidence', options => {
    evidenceCalls.push(JSON.parse(options.body));
    return json({ status: 'CONNECTED', connected: true, connected_at: '2026-12-22T00:00:00Z' });
  });

  x.e('transfer-session').value = 's1';
  x.click('transfer');
  await flush();
  assert.ok(x.e('threadApp').innerHTML.includes('已送出轉接請求'));
  assert.ok(x.e('threadApp').innerHTML.includes('check-transfer-btn'));

  x.click('check-transfer');
  await flush();
  assert.equal(evidenceCalls.length, 1);
  assert.deepEqual(evidenceCalls[0], { case_id: 'case-1', session_id: 's1', attempt_id: 'ta-local-1' },
    'transfer-evidence 必須用 attempt_id（本地值），不是回應裡顯示用的 transfer_id（provider 端遠端編號）');
  assert.ok(x.e('threadApp').innerHTML.includes('已查核接通'), '查核到真的接通時要改顯示查核結果，不是一直停在「尚未接通」');
  assert.equal(m.ui.state.phase, 'READY', '查核轉接結果只更新畫面，不影響 Interaction 本身的狀態機');
});

// Codex 十九輪獨審重現（human_workflow）：先前 case_id 取自 header.active_case，不是這個
// session 自己的 case（services/application/threads.py:201-215 的轉接授權與
// read_transfer_attempt_evidence 的查核範圍都是按 session 本身核對）。預設 fixture 的
// active_case 剛好也是 case-1，掩蓋了這個問題；這裡改成 active_case=null，驗證查核仍會
// 送出、且用的是 session 自己的 case，不是（根本不存在的）active_case。
test('human_workflow：header.active_case=null 時，轉接查核仍會送出、且 case_id 取自這個 session 自己的 case（Codex 十九輪獨審重現：原本完全不送查核）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header, active_case: null, active_case_status: 'UNKNOWN' } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/transfer', () => json({ state: 'REQUESTED', transfer_id: 'tr-remote-3', attempt_id: 'ta-local-3' }));
  const evidenceCalls = [];
  srv.addRoute('/v1/threads/t1/transfer-evidence', options => {
    evidenceCalls.push(JSON.parse(options.body));
    return json({ status: 'CONNECTED', connected: true, connected_at: '2026-12-22T00:00:00Z' });
  });

  const { x } = await openThread(srv);
  x.e('transfer-session').value = 's1';
  x.click('transfer');
  await flush();
  x.click('check-transfer');
  await flush();
  assert.equal(evidenceCalls.length, 1, '沒有活動 Case 不代表這個 session 自己沒有 case，查核仍應送出');
  assert.deepEqual(evidenceCalls[0], { case_id: 'case-1', session_id: 's1', attempt_id: 'ta-local-3' },
    'case_id 必須是這個 session 自己的 case（case-1），不是 header.active_case（這裡是 null）');
});

test('human_workflow：header.active_case 換成別的 Case 時，轉接查核的 case_id 仍是這個 session 自己的 case，不是換掉的 active_case（Codex 十九輪獨審重現：原本送錯 case_id）', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_case: { tenant_id: 'A', id: 'case-2' }, active_case_status: 'KNOWN' } });
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/transfer', () => json({ state: 'REQUESTED', transfer_id: 'tr-remote-4', attempt_id: 'ta-local-4' }));
  const evidenceCalls = [];
  srv.addRoute('/v1/threads/t1/transfer-evidence', options => {
    evidenceCalls.push(JSON.parse(options.body));
    return json({ status: 'CONNECTED', connected: true, connected_at: '2026-12-22T00:00:00Z' });
  });

  const { x } = await openThread(srv);
  x.e('transfer-session').value = 's1';
  x.click('transfer');
  await flush();
  x.click('check-transfer');
  await flush();
  assert.equal(evidenceCalls.length, 1);
  assert.deepEqual(evidenceCalls[0], { case_id: 'case-1', session_id: 's1', attempt_id: 'ta-local-4' },
    'case_id 仍須是這個 session 自己的 case（case-1），不是 header.active_case（這裡是 case-2）');
});

// Codex 十九輪獨審重現（access_controls）：recheck／check-transfer 兩個唯讀查核入口先前直接
// api.command() 並吞掉所有錯誤，401/403（SESSION_INVALID／SCOPE_DENIED）時既不清除受限資料
// 也不停止續辦；check-transfer 甚至會讓畫面停在 READY、繼續顯示舊的轉接收據與旅客資料。
test('P0 access_controls：轉接結果查核（check-transfer）遇到 403 SCOPE_DENIED 必須清除受限資料並回到登入提示，不得停在 READY 繼續顯示舊資料', async () => {
  const srv = server();
  srv.addRoute('/v1/threads/t1/transfer', () => json({ state: 'REQUESTED', transfer_id: 'tr-remote-5', attempt_id: 'ta-local-5' }));
  srv.addRoute('/v1/threads/t1/transfer-evidence', () => json({ code: 'SCOPE_DENIED' }, 403));

  const { x, m } = await openThread(srv);
  x.e('transfer-session').value = 's1';
  x.click('transfer');
  await flush();
  assert.ok(x.e('threadApp').innerHTML.includes('check-transfer-btn'));

  x.click('check-transfer');
  await flush();
  assert.equal(m.ui.state.phase, 'DENIED', '403 SCOPE_DENIED 必須終止身分，不得停在 READY');
  assert.ok(!x.e('threadApp').innerHTML.includes('traveler-1'), '撤權後不得繼續顯示受限的旅客資料');
  assert.ok(!x.e('threadApp').innerHTML.includes('check-transfer-btn'), '撤權後不得繼續顯示查核按鈕讓真人誤以為還能操作');
});

test('P0 access_controls：claim 逾時查核（recheck 呼叫 lease-evidence）遇到 401 SESSION_INVALID 必須清除受限資料並要求重新登入，不得停在查核中讓真人以為還在等待', async () => {
  const fixture = leased(timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' } }), QUEUED);
  const srv = server({ fixture });
  srv.addRoute('/v1/threads/t1/claim', () => { throw new TypeError('response lost'); });
  srv.addRoute('/v1/threads/t1/lease-evidence', () => json({ code: 'SESSION_INVALID' }, 401));

  const { x, m } = await openThread(srv);
  x.e('take-over-reason').value = 'inbox';
  x.click('claim');
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');

  x.click('recheck');
  await flush();
  assert.equal(m.ui.state.phase, 'EXPIRED', '401 SESSION_INVALID 必須終止身分、要求重新登入，不得停在查核中');
  assert.ok(!x.e('threadApp').innerHTML.includes('traveler-1'), '登入逾時後不得繼續顯示受限的旅客資料');
});

test('access_controls：轉接結果查核遇到暫時性失敗（逾時／5xx）維持目前顯示並標記可重試，不冒充查核結果、也不清除資料', async () => {
  const srv = server();
  srv.addRoute('/v1/threads/t1/transfer', () => json({ state: 'REQUESTED', transfer_id: 'tr-remote-6', attempt_id: 'ta-local-6' }));
  srv.addRoute('/v1/threads/t1/transfer-evidence', () => json({ code: 'CHANNEL_UNAVAILABLE' }, 503));

  const { x, m } = await openThread(srv);
  x.e('transfer-session').value = 's1';
  x.click('transfer');
  await flush();
  x.click('check-transfer');
  await flush();
  assert.equal(m.ui.state.phase, 'READY', '暫時性失敗不是身分終止，不得登出或撤權');
  assert.ok(x.e('threadApp').innerHTML.includes('上次查核暫時失敗，請重試'), '暫時性失敗須明確提示可重試，不是悄悄維持原樣');
  assert.ok(x.e('threadApp').innerHTML.includes('check-transfer-btn'), '仍須保留可重試的查核入口');
});

test('human_workflow：交還續辦 work.return-to-ai 送出中再按一次交還，結果不明後仍能查核回 Thread，不遺失這筆續辦', async () => {
  const fixture = timelineFixture({ header: { ...timelineFixture().header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'KNOWN' } });
  const srv = server({ fixture });
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'RUNNING', work_type: 'BOOKING' }));
  let returnToAiCalls = 0;
  let lose;
  srv.addRoute('/v1/workbench/works/w1/return-to-ai', () => {
    returnToAiCalls += 1;
    srv.served = { ...srv.served, header: { ...srv.served.header, ownership: { ...srv.served.header.ownership,
      state: 'AI_ACTIVE', owner: { tenant_id: 'A', id: 'ai-2' }, owner_epoch: 5, human_connected: false } } };
    return new Promise((_, reject) => { lose = () => reject(new TypeError('response lost')); });
  });
  const { x, m } = await openThread(srv);
  x.e('return-summary').value = 'hello';
  x.click('release');
  await flush();
  assert.equal(returnToAiCalls, 1);
  x.click('release'); // return-to-ai 尚未回應，畫面仍是原本的 Thread
  await flush();
  lose();
  await flush();
  assert.equal(m.ui.state.phase, 'CHECK_ORIGINAL');
  x.click('recheck');
  await flush();
  assert.equal(returnToAiCalls, 1, '不得重送 work.return-to-ai');
  assert.equal(m.ui.state.route.group, 'thread', '重讀 Thread 已能確認生效，不得永遠停在查核畫面');
  assert.equal(m.ui.state.data.header.ownership.state, 'AI_ACTIVE');
});

// --- VOICE-E2E-TRAVEL-01-DEV-62：併入 Work 的結果不明時查核原事件，租約衝突不登出 ---
// ledger 代表伺服器已提交的 work.taken_over。同一個 epoch 只成立一次，後到者得到 409。
function takeOverServer() {
  const header = timelineFixture().header;
  const srv = server({ fixture: timelineFixture({ header: { ...header,
    active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'KNOWN',
    ownership: { ...header.ownership, state: 'HUMAN_QUEUED', owner: { tenant_id: 'A', id: 'ai-1' } } } }) });
  const moveTo = ownership => { srv.served = { ...srv.served, header: { ...srv.served.header,
    ownership: { ...srv.served.header.ownership, ...ownership } } }; };
  const s = { srv, moveTo, ledger: [], takeOvers: [], checks: [],
    commit(body) {
      if (s.ledger.length || srv.served.header.ownership.owner_epoch !== body.expected_lease.owner_epoch) {
        return json({ code: 'VERSION_CONFLICT', detail: '租約已變動，請重新讀取' }, 409);
      }
      s.ledger.push(body);
      return json({ owner_revision: 1 });
    } };
  s.answer = s.commit;
  s.evidence = body => json({ verified: s.ledger.length === 1 && body.owner_epoch === 4 });
  srv.addRoute('/v1/threads/t1/claim', () => {
    moveTo({ state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' }, owner_epoch: 4 });
    return json({ state: 'HUMAN_ACTIVE', owner_epoch: 4 });
  });
  srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'RUNNING', work_type: 'BOOKING' }));
  srv.addRoute('/v1/workbench/works/w1/take-over', options => {
    const body = JSON.parse(options.body);
    s.takeOvers.push(body);
    return s.answer(body);
  });
  srv.addRoute('/v1/threads/t1/takeover-evidence', options => {
    const body = JSON.parse(options.body);
    s.checks.push(body);
    return s.evidence(body);
  });
  return s;
}

const lost = () => { throw new TypeError('response lost'); };

async function claimWith(s, reason = '旅客要求改期') {
  const { x, m } = await openThread(s.srv);
  x.e('take-over-reason').value = reason;
  x.click('claim');
  await flush();
  return { x, m, html: () => x.e('threadApp').innerHTML, press: async act => { x.click(act); await flush(); } };
}

test('take-over 已生效但回應遺失：以原租約查核到本人的事件後回 Thread，不重送，之後仍可交還', async () => {
  const s = takeOverServer();
  s.answer = body => { s.commit(body); return lost(); };
  const { m, html, press } = await claimWith(s);
  assert.ok(html().includes('Work 操作查核中') && html().includes('旅客要求改期'));
  assert.equal(s.checks.length, 0, '沒有按下重新查核前不查');
  await press('recheck');
  assert.deepEqual(s.checks, [{ case_id: 'case-1', work_id: 'w1', attempt_id: 'attempt-1', owner_epoch: 4 }]);
  assert.equal(m.ui.state.route.group, 'thread');
  assert.equal(m.ui.state.data.header.ownership.state, 'HUMAN_ACTIVE');
  assert.equal(s.takeOvers.length, 1);
  // 卡住的 #pending 已釋放，同一個 Work 的下一個操作送得出去。
  let returned = 0;
  s.srv.addRoute('/v1/workbench/works/w1/return-to-ai', () => {
    returned += 1;
    s.moveTo({ state: 'AI_ACTIVE', owner: { tenant_id: 'A', id: 'ai-1' }, owner_epoch: 6 });
    return json({ owner_epoch: 6 });
  });
  await press('release');
  assert.equal(returned, 1);
  assert.equal(m.ui.state.data.header.ownership.state, 'AI_ACTIVE');
});

test('take-over 沒有送達：尚未查到與查核失敗都保留原因，只有真人按下才再送一次', async () => {
  const s = takeOverServer();
  s.answer = lost;
  const { x, m, html, press } = await claimWith(s, '沒有送達的原因');
  for (let i = 0; i < 2; i++) {
    await press('recheck');
    assert.ok(html().includes('尚未查到') && html().includes('沒有送達的原因') && html().includes('resend-take-over-btn'));
  }
  // 查核管道或 Work 讀取暫時失敗時，不提供再次送出，原因與查核入口仍在。
  const evidence = s.evidence;
  s.evidence = () => json({ code: 'CHANNEL_UNAVAILABLE' }, 503);
  s.srv.addRoute('/v1/workbench/works/w1/status', () => json({ code: 'CHANNEL_UNAVAILABLE' }, 503));
  await press('recheck');
  assert.ok(html().includes('查核暫時失敗') && html().includes('沒有送達的原因') && html().includes('recheck-btn'));
  assert.ok(!html().includes('resend-take-over-btn'));
  s.evidence = evidence;
  s.srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'RUNNING', work_type: 'BOOKING' }));
  await press('recheck');
  assert.equal(s.takeOvers.length, 1, '反覆查核不得自動重送');
  s.answer = s.commit;
  x.click('resend-take-over');
  x.click('resend-take-over'); // 連按只算一次
  await flush();
  assert.equal(s.takeOvers.length, 2);
  assert.deepEqual(s.takeOvers[1], s.takeOvers[0], '再次送出的內容與租約必須和原請求相同');
  assert.equal(s.ledger.length, 1);
  assert.equal(m.ui.state.route.group, 'thread');
});

test('再次送出前原 take-over 已晚到：伺服器回 409，查核到原事件後回 Thread，不顯示成失敗', async () => {
  const s = takeOverServer();
  s.answer = lost;
  const { m, press } = await claimWith(s);
  await press('recheck');
  s.commit(s.takeOvers[0]); // 原請求這時才到
  s.answer = s.commit;
  await press('resend-take-over');
  assert.equal(s.takeOvers.length, 2);
  assert.equal(s.ledger.length, 1);
  assert.equal(m.ui.state.route.group, 'thread');
  assert.equal(m.ui.state.phase, 'READY');
});

test('take-over 前租約已變動：409 顯示衝突且不登出，重試回到 Thread，不再送出', async () => {
  const s = takeOverServer();
  s.answer = body => { s.moveTo({ state: 'AI_RESUME_PENDING', owner_epoch: 5 }); return s.commit(body); };
  const { m, html, press } = await claimWith(s);
  assert.ok(html().includes('VERSION_CONFLICT') && !html().includes('login-btn'));
  assert.ok(!html().includes('resend-take-over-btn'));
  await press('recheck');
  assert.equal(m.ui.state.route.group, 'thread');
  assert.equal(m.ui.state.data.header.ownership.owner_epoch, 5);
  assert.ok(!html().includes('confirm-take-over-btn'));
  assert.equal(s.takeOvers.length, 1);
});

test('併入 Work 前讀不到 Work：請求沒有送出，重試後回 Thread 由真人確認再續辦，原因不遺失', async () => {
  const s = takeOverServer();
  s.srv.addRoute('/v1/workbench/works/w1/status', () => json({ code: 'CHANNEL_UNAVAILABLE' }, 503));
  const { html, press } = await claimWith(s, '還沒送出的原因');
  assert.equal(s.takeOvers.length, 0);
  s.srv.addRoute('/v1/workbench/works/w1/status', () => json({ work_id: 'w1', status: 'RUNNING', work_type: 'BOOKING' }));
  await press('recheck');
  assert.ok(html().includes('confirm-take-over-btn') && html().includes('還沒送出的原因'));
  assert.equal(s.takeOvers.length, 0);
  await press('confirm-take-over');
  assert.deepEqual(s.takeOvers.map(b => b.reason), ['還沒送出的原因']);
  assert.equal(s.ledger.length, 1);
});

test('take-over 查核遇到撤權或登出後才回應，都不留接手原因也不續辦', async () => {
  const s = takeOverServer();
  s.answer = lost;
  const denied = await claimWith(s, '不得留下的原因');
  s.evidence = () => json({ code: 'SCOPE_DENIED' }, 403);
  await denied.press('recheck');
  assert.equal(denied.m.ui.state.phase, 'DENIED');
  assert.ok(!denied.html().includes('不得留下的原因'));

  const late = takeOverServer();
  late.answer = body => { late.commit(body); return lost(); };
  let answer;
  late.evidence = () => new Promise(resolve => { answer = () => resolve(json({ verified: true })); });
  const left = await claimWith(late);
  await left.press('recheck');
  await left.press('logout');
  answer();
  await flush();
  assert.equal(left.m.ui.state.phase, 'SIGNED_OUT');
  assert.ok(left.html().includes('login-btn'));
});

test('take-over 送出中按重新整理會被忽略，結果不明後仍停在查核畫面', async () => {
  const s = takeOverServer();
  let drop;
  s.answer = body => { s.commit(body); return new Promise((_, reject) => { drop = () => reject(new TypeError('response lost')); }); };
  const { m, html, press } = await claimWith(s);
  await press('recheck'); // 畫面仍是原本的 Thread
  drop();
  await flush();
  assert.ok(html().includes('Work 操作查核中'));
  await press('recheck');
  assert.equal(m.ui.state.route.group, 'thread');
  assert.equal(s.takeOvers.length, 1);
});

// --- VOICE-E2E-TRAVEL-01-DEV-63：轉接的結果不明時以原鍵查核，尚未查到時由真人以同鍵再送 ---
// ledger 代表伺服器已成立的 voice_transfer，以鍵為主鍵。同一通話轉接中或鍵已用過都是 409。
function transferServer() {
  const srv = server();
  const s = { srv, ledger: new Map(), sent: [], checks: [],
    commit(key, { session_id }) {
      if (s.ledger.has(key) || [...s.ledger.values()].includes('REQUESTED')) {
        return json({ code: 'THREAD_CONFLICT', detail: '對話狀態或證據不符，請重新讀取' }, 409);
      }
      assert.equal(session_id, 's1');
      s.ledger.set(key, 'REQUESTED');
      return json({ state: 'REQUESTED', transfer_id: `tr-${s.ledger.size}`, attempt_id: key });
    } };
  s.answer = s.commit;
  s.evidence = body => {
    const status = s.ledger.get(body.attempt_id) ?? null;
    return json({ status, connected: status === 'CONNECTED', connected_at: status === 'CONNECTED' ? '2026-12-26T00:00:00Z' : null });
  };
  srv.addRoute('/v1/threads/t1/transfer', options => {
    const key = options.headers['Idempotency-Key'], body = JSON.parse(options.body);
    s.sent.push({ key, body });
    return s.answer(key, body);
  });
  srv.addRoute('/v1/threads/t1/transfer-evidence', options => {
    s.checks.push(JSON.parse(options.body));
    return s.evidence(s.checks.at(-1));
  });
  return s;
}

async function transferWith(s) {
  const { x, m } = await openThread(s.srv);
  const press = async act => { x.click(act); await flush(); };
  const transfer = async () => { x.e('transfer-session').value = 's1'; await press('transfer'); };
  await transfer();
  return { x, m, press, transfer, html: () => x.e('threadApp').innerHTML };
}

const unresolved = html => assert.ok(!/已查核|轉接失敗|已送出轉接|THREAD_CONFLICT|未送出|transfer-submit/.test(html), '結果不明時不得顯示成功、失敗、衝突或確定未送出');

for (const [status, shown] of [['REQUESTED', '已查核尚未接通（REQUESTED）'], ['RINGING', '已查核尚未接通（RINGING）'],
  ['CONNECTED', '已查核接通<'], ['FAILED', '已查核未接通（失敗）']]) {
  test(`轉接已生效但回應遺失：以原鍵查到 ${status}，顯示這次轉接的狀態並恢復操作，不重送`, async () => {
    const s = transferServer();
    s.answer = (key, body) => { s.commit(key, body); return lost(); };
    const { m, html, press } = await transferWith(s);
    unresolved(html());
    assert.equal(s.checks.length, 0, '沒有按下重新查核前不查');
    s.ledger.set(s.sent[0].key, status);
    await press('recheck');
    assert.deepEqual(s.checks, [{ case_id: 'case-1', session_id: 's1', attempt_id: s.sent[0].key }]);
    assert.ok(html().includes(shown), html().match(/上次轉接結果.*/)?.[0]);
    assert.ok(!/transfer_id|undefined|null/.test(html().match(/上次轉接結果.*/)[0]), '沒有供應商端編號時不得印出空值');
    assert.equal(m.ui.state.pending, undefined);
    assert.ok(html().includes('claim-btn') && html().includes('reply-submit'));
    assert.equal(s.sent.length, 1);
  });
}

test('轉接查明為 FAILED 後，對同一通話再次轉接使用新鍵並成立', async () => {
  const s = transferServer();
  s.answer = (key, body) => { s.commit(key, body); return lost(); };
  const { html, press, transfer } = await transferWith(s);
  await press('recheck');
  s.ledger.set(s.sent[0].key, 'FAILED');
  await press('check-transfer');
  assert.ok(html().includes('已查核未接通（失敗）'));
  s.answer = s.commit;
  await transfer();
  assert.notEqual(s.sent[1].key, s.sent[0].key);
  assert.deepEqual([...s.ledger.values()], ['FAILED', 'REQUESTED']);
  assert.ok(html().includes('已送出轉接請求（transfer_id tr-2）'));
});

test('轉接沒有送達：反覆查核只顯示尚未查到，查核失敗不提供再送，真人按下後以同鍵只成立一筆', async () => {
  const s = transferServer();
  s.answer = lost;
  const { x, m, html, press } = await transferWith(s);
  for (let i = 0; i < 2; i++) {
    await press('recheck');
    assert.ok(html().includes('尚未查到') && html().includes('resend-transfer-btn'));
    unresolved(html());
  }
  const evidence = s.evidence;
  s.evidence = () => json({ code: 'CHANNEL_UNAVAILABLE' }, 503);
  await press('recheck');
  assert.ok(html().includes('轉接查核暫時失敗') && html().includes('recheck-btn') && !html().includes('resend-transfer-btn'));
  unresolved(html());
  s.evidence = evidence;
  await press('recheck');
  assert.equal(s.sent.length, 1, '反覆查核不得自動重送');
  s.answer = s.commit;
  x.click('resend-transfer');
  x.click('resend-transfer'); // 連按只算一次
  await flush();
  assert.equal(s.sent.length, 2);
  assert.deepEqual(s.sent[1], s.sent[0], '再送的鍵與內容必須和原請求相同');
  assert.equal(s.ledger.size, 1);
  assert.ok(html().includes('已送出轉接請求（transfer_id tr-1）'));
  assert.equal(m.ui.state.pending, undefined);
  await press('check-transfer');
  assert.deepEqual(s.checks.at(-1), { case_id: 'case-1', session_id: 's1', attempt_id: s.sent[0].key });
});

test('再次送出前原轉接已晚到：伺服器回 409，先以原鍵查到結果，不顯示成衝突', async () => {
  const s = transferServer();
  s.answer = lost;
  const { m, html, press } = await transferWith(s);
  await press('recheck');
  s.commit(s.sent[0].key, s.sent[0].body); // 原請求這時才到
  s.answer = s.commit;
  await press('resend-transfer');
  assert.equal(s.sent.length, 2);
  assert.equal(s.ledger.size, 1);
  assert.ok(html().includes('已查核尚未接通（REQUESTED）') && !html().includes('THREAD_CONFLICT'));
  assert.equal(m.ui.state.phase, 'READY');
});

test('再次送出被拒或供應商結果不明，且原鍵仍查不到：維持尚未查到，不顯示衝突也不釋放', async () => {
  const s = transferServer();
  s.answer = lost;
  const { m, html, press } = await transferWith(s);
  await press('recheck');
  // 409 但證據矛盾、供應商已受理但本地未提交，查核都沒有狀態。
  for (const reply of [() => json({ code: 'THREAD_CONFLICT' }, 409), () => json({ code: 'CHANNEL_UNAVAILABLE' }, 503), lost]) {
    s.answer = reply;
    await press('resend-transfer');
    assert.ok(html().includes('尚未查到'));
    unresolved(html());
    assert.equal(m.ui.state.pending.key, s.sent[0].key);
  }
  assert.equal(new Set(s.sent.map(c => c.key)).size, 1);
});

test('轉接查核或再送遇到 401、403 時清空受限資料', async () => {
  for (const [code, status, phase] of [['SESSION_INVALID', 401, 'EXPIRED'], ['SCOPE_DENIED', 403, 'DENIED']]) {
    for (const act of ['recheck', 'resend-transfer']) {
      const s = transferServer();
      s.answer = lost;
      const { m, html, press } = await transferWith(s);
      if (act === 'resend-transfer') await press('recheck');
      s.evidence = s.answer = () => json({ code }, status);
      await press(act);
      assert.equal(m.ui.state.phase, phase, `${act} ${status}`);
      assert.ok(html().includes('login-btn') && !html().includes('traveler-1') && !html().includes('尚未查到'));
    }
  }
});

test('轉接查核期間登出、換帳號、離開或重新整理，晚到的結果都不套用', async () => {
  for (const leave of ['logout', 'switch', 'back', 'recheck']) {
    const s = transferServer();
    s.answer = (key, body) => { s.commit(key, body); return lost(); };
    const { x, m, html, press } = await transferWith(s);
    let late;
    const evidence = s.evidence;
    s.evidence = body => new Promise(resolve => { late = () => resolve(evidence(body)); });
    await press('recheck');
    s.evidence = () => json({ code: 'CHANNEL_UNAVAILABLE' }, 503);
    if (leave === 'recheck') await m.handle('recheck');
    else if (leave === 'back') await m.handle('back');
    else await m.handle('logout');
    if (leave === 'switch') {
      x.e('login-owner').value = 'staff-2';
      await press('login');
      x.e('thread-id-input').value = 't1';
      await press('open-thread');
    }
    const before = html();
    late();
    await flush();
    assert.equal(html(), before, leave);
    assert.ok(!html().includes('上次轉接結果：已查核'), leave);
    if (leave === 'switch') assert.ok(html().includes('claim-btn') && !html().includes('recheck-btn'), '別人的待查操作不得帶到新登入');
    if (leave !== 'back') continue;
    // 回到原 Thread 仍是待查，再查一次才顯示。
    s.evidence = evidence;
    x.e('thread-id-input').value = 't1';
    await press('open-thread');
    await press('recheck');
    assert.ok(html().includes('已查核尚未接通（REQUESTED）'));
    assert.equal(s.sent.length, 1);
  }
});

test('登出後以同一身分重新登入，結果不明的轉接仍以原鍵查核與再送', async () => {
  const s = transferServer();
  s.answer = lost;
  const { x, press } = await transferWith(s);
  await press('recheck');
  await press('logout');
  x.e('login-owner').value = 'staff';
  await press('login');
  x.e('thread-id-input').value = 't1';
  await press('open-thread');
  assert.ok(!x.e('threadApp').innerHTML.includes('resend-transfer-btn'), '重新登入後須先查核才能再送');
  await press('recheck');
  s.answer = s.commit;
  await press('resend-transfer');
  assert.equal(s.sent[1].key, s.sent[0].key);
  assert.equal(s.ledger.size, 1);
});

test('先前 claim 的查核結果不得釋放之後才送出、結果不明的轉接', async () => {
  const s = transferServer();
  s.answer = lost;
  s.srv.addRoute('/v1/threads/t1/claim', () => { throw new TypeError('response lost'); });
  s.srv.addRoute('/v1/threads/t1/lease-evidence', () => json({ code: 'CHANNEL_UNAVAILABLE' }, 503));
  const { x, m } = await openThread(s.srv);
  const press = async act => { x.click(act); await flush(); };
  s.srv.served = leased(s.srv.served, QUEUED);
  await press('recheck');
  await press('claim');
  await press('recheck');
  await press('recheck'); // 弱證據解除 claim，lease-evidence 仍沒有結果
  x.e('transfer-session').value = 's1';
  await press('transfer');
  s.srv.addRoute('/v1/threads/t1/lease-evidence', () => json({ verified: true }));
  await press('recheck');
  assert.equal(m.ui.state.pending?.key, s.sent[0].key);
  assert.ok(x.e('threadApp').innerHTML.includes('尚未查到'));
});

// --- VOICE-E2E-TRAVEL-01-DEV-66：可用操作依租約與登入者產生，重點原位置不再送出 ---
const inert = (html, id) => new RegExp(`<button id="${id}" aria-disabled="true"`).test(html);
const live = (html, id) => new RegExp(`<button id="${id}" data-act=`).test(html);

test('接手與交還成立後，同一按鈕留在原位但不能再送出，未送出的輸入與轉接收據都保留', async () => {
  const srv = server({ fixture: leased(timelineFixture(), QUEUED) });
  const calls = [];
  const fetch = srv.fetchSession;
  srv.fetchSession = (path, options) => { if (options.method === 'POST') calls.push(path.split('/').at(-1)); return fetch(path, options); };
  const { x, m } = await openThread(srv);
  const html = () => x.e('threadApp').innerHTML;
  const shown = () => ['claim-btn', 'release-btn', 'reply-submit'].map(id => live(html(), id) ? id : inert(html(), id) ? '' : assert.fail(id));
  // 事件處理與畫面看同一份清單：直接呼叫 handle() 也不會送出畫面沒有提供的操作。
  const again = async act => { await m.handle(act); await flush(); };
  assert.deepEqual(shown(), ['claim-btn', '', '']);
  await again('release');
  await again('reply');
  x.e('transfer-session').value = 's1';
  x.click('transfer');
  await flush();
  x.e('reply-text').value = '尚未送出的回覆';
  x.click('claim');
  await flush();
  assert.deepEqual(shown(), ['', 'release-btn', 'reply-submit']);
  assert.ok(html().includes('您已接手，可以回覆或交還。'));
  await again('claim');
  assert.deepEqual(calls, ['transfer', 'claim']);
  assert.ok(html().includes('已送出轉接請求'));
  x.click('release');
  await flush();
  assert.deepEqual(shown(), ['', '', '']);
  await again('release');
  await again('claim');
  assert.deepEqual(calls, ['transfer', 'claim', 'release']);
  assert.equal(m.ui.state.phase, 'READY');
  assert.equal(x.e('reply-text').value, '尚未送出的回覆');
  assert.ok(html().includes('已送出轉接請求'));
});

test('其他人持有租約或租約到期時說明原因，不提供接手、回覆與交還', async () => {
  for (const [ownership, reason] of [
    [{ owner: { tenant_id: 'A', id: 'staff-2' } }, '已由其他人員接手，您不能代為回覆或交還。'],
    [{ state: 'AI_ACTIVE', owner: { tenant_id: 'A', id: 'ai-1' } }, '目前由 AI 處理，沒有等待接手的要求。'],
    [{ state: 'AI_RESUME_PENDING' }, '已交還，等待恢復 AI 處理。'],
    [{ state: 'EXPIRED', lease_active: false }, '目前沒有有效的租約'],
  ]) {
    const { x } = await openThread(server({ fixture: leased(timelineFixture(), ownership) }));
    const html = x.e('threadApp').innerHTML;
    assert.ok(html.includes(reason), reason);
    for (const id of ['claim-btn', 'release-btn', 'reply-submit']) assert.ok(inert(html, id), `${reason} ${id}`);
  }
});

test('上一通已轉接而同一 Thread 還有另一通時，重點送出轉接不會自動換成另一通', async () => {
  const [call] = timelineFixture().sessions;
  const srv = server({ fixture: timelineFixture({ sessions: [call, { ...call, session_id: 's2' }] }) });
  const sent = [];
  srv.addRoute('/v1/threads/t1/transfer', options => {
    const { session_id } = JSON.parse(options.body);
    sent.push(session_id);
    srv.served = { ...srv.served, sessions: srv.served.sessions.map(s => s.session_id === session_id ? { ...s, raw_status: 'TRANSFERRING' } : s) };
    return json({ state: 'REQUESTED', transfer_id: 'tr-1', attempt_id: options.headers['Idempotency-Key'] });
  });
  const { x, m } = await openThread(srv);
  const transfer = async id => { x.e('transfer-session').value = id; x.click('transfer'); await flush(); };
  assert.ok(!x.e('threadApp').innerHTML.includes('請選擇要轉接的通話'));
  await transfer('s1');
  assert.ok(x.e('threadApp').innerHTML.includes('<option value="">請選擇要轉接的通話</option>'));
  await transfer('');
  assert.deepEqual(sent, ['s1']);
  assert.equal(m.ui.state.phase, 'READY');
  await transfer('s2');
  assert.deepEqual(sent, ['s1', 's2']);
});

// --- 必要處理事項 ---
const DECISIONS = {
  w9: { kind: 'booking', id: 'd1', work_id: 'w9', options: [{ option_id: 'approve', description: '核准這份訂位' }] },
  p1: { kind: 'refund', id: 'p1', work_id: 'w1', options: [{ option_id: 'APPROVE_EXCEPTION', description: '同意本次例外' },
    { option_id: 'KEEP_ORIGINAL', description: '維持原條件' }] },
};

// 兩筆待決定的伺服器替身。欄位與 services/application/decisions.py 相同，正式行為由資料庫與瀏覽器案例核對。
async function openDecisions({ context = TENANT_A, change = {} } = {}) {
  const srv = server({ context });
  const cards = Object.fromEntries(Object.entries(DECISIONS).map(([key, card]) => [key, { ...card, revision: 1,
    payload_hash: key.repeat(32), status: 'PENDING', can_decide: true, selected_option_id: null, decided_by: null, work_status: 'RUNNING',
    amount: '3600', currency: 'TWD', expires_at: '2099-12-20T12:00:00Z', reason: `<原因> ${key}`, evidence_summary: `證據 ${key}`,
    impact: `影響 ${key}`, ...change }]));
  const sent = [];
  srv.addRoute('/v1/decisions', () => json({ view_state: 'READY', items: Object.entries(cards)
    .filter(([, card]) => card.status === 'PENDING').map(([id, card]) => ({ ...card, id })) }));
  for (const [key, action] of [['w9', 'approve'], ['p1', 'decide']]) {
    const base = `/v1/${cards[key].kind}s/${key}`;
    srv.addRoute(`${base}/challenge`, () => json({ ...cards[key], ...(cards[key].status === 'PENDING' && cards[key].can_decide ? { nonce: `n-${key}` } : {}) }));
    srv.addRoute(`${base}/${action}`, options => {
      const body = JSON.parse(options.body);
      sent.push({ path: `${base}/${action}`, body, headers: options.headers });
      if (cards[key].status !== 'PENDING') return json({ code: 'VERSION_CONFLICT', detail: '決策已處理' }, 409);
      Object.assign(cards[key], { status: body.option === 'KEEP_ORIGINAL' ? 'REJECTED' : 'APPROVED', selected_option_id: body.option, decided_by: 'staff-1' });
      return json({ status: 'RUNNING' });
    });
  }
  const x = environment();
  const m = mount(x.doc, (path, options) => srv.fetchSession(path, options));
  x.e('login-owner').value = 'staff';
  x.click('login');
  await flush();
  x.click('open-decisions');
  await flush();
  return { srv, x, m, cards, sent, html: () => x.e('threadApp').innerHTML,
    async open(key) { x.click('open-decision', key); await flush(); },
    async choose(index) {
      for (const i of [0, 1]) x.e(`decision-option-${i}`).checked = i === index;
      x.click('choose');
      await flush();
    } };
}

test('必要處理事項列出訂位與退款，開啟後看得到原因、證據、影響、金額、期限與具體選項', async () => {
  const d = await openDecisions();
  assert.match(d.html(), /<h3>訂位/);
  assert.match(d.html(), /<h3>退款/);
  await d.open('p1');
  for (const part of ['&lt;原因&gt; p1', '證據 p1', '影響 p1', '3600 TWD', '2099-12-20T12:00:00Z', '同意本次例外', '維持原條件', 'p1'.repeat(32)]) {
    assert.ok(d.html().includes(part), part);
  }
  assert.ok(d.x.e('decision-heading').focused);
  assert.ok(!d.html().includes(' checked'), '不得預選任何決定');
});

test('決定綁定畫面上的版本與確認，成立後顯示結果，不宣稱外部已完成', async () => {
  for (const [key, index, path, option, shown] of [['w9', 0, '/v1/bookings/w9/approve', 'approve', '供應商的查核結果'],
    ['p1', 0, '/v1/refunds/p1/decide', 'APPROVE_EXCEPTION', '仍須旅客確認'], ['p1', 1, '/v1/refunds/p1/decide', 'KEEP_ORIGINAL', '不會執行這筆操作']]) {
    const d = await openDecisions();
    await d.open(key);
    await d.choose(index);
    assert.equal(d.sent.length, 1);
    const [{ body, headers, path: used }] = d.sent;
    assert.equal(used, path);
    assert.deepEqual(body, { id: d.cards[key].id, revision: 1, payload_hash: key.repeat(32), option });
    assert.equal(headers['X-Approval-Nonce'], `n-${key}`);
    assert.match(headers['Idempotency-Key'], /^[0-9a-f-]{36}$/);
    assert.ok(d.html().includes(shown) && d.html().includes('由您決定'));
    assert.ok(!d.html().includes('id="choose-btn"'));
    d.x.click('back');
    await flush();
    assert.ok(!d.html().includes(`data-item="${key}"`));
  }
});

test('沒有選擇不送出，送出中再按只算一次', async () => {
  const d = await openDecisions();
  await d.open('p1');
  await d.choose();
  assert.equal(d.sent.length, 0);
  assert.ok(d.html().includes('請先選擇一項決定'));
  d.x.e('decision-option-0').checked = true;
  d.x.click('choose');
  d.x.click('choose');
  await flush();
  assert.equal(d.sent.length, 1);
});

test('過期、內容變更或他人已處理時不能送出，被拒後顯示目前狀態', async () => {
  for (const [status, label] of [['EXPIRED', '已過期'], ['CHANGED', '內容已變更'], ['REVOKED', '原同意已撤回']]) {
    const d = await openDecisions();
    await d.open('p1');
    d.cards.p1.status = status;
    await d.choose(0);
    assert.ok(d.html().includes('這次決定沒有成立：決策已處理'), status);
    assert.ok(d.html().includes(label) && !d.html().includes('id="choose-btn"'), status);
  }
  // 停在畫面期間到期，不送出。
  const late = await openDecisions({ change: { expires_at: '2020-01-01T00:00:00Z' } });
  await late.open('p1');
  await late.choose(0);
  assert.equal(late.sent.length, 0);
  assert.ok(late.html().includes('這次決定沒有成立'));
});

test('決定的回應中斷：查核到原決定就顯示結果，沒有送達則說明後由真人重新選擇', async () => {
  for (const applied of [true, false]) {
    const d = await openDecisions();
    await d.open('p1');
    const fetchSession = d.srv.fetchSession;
    d.srv.fetchSession = async (path, options) => {
      if (path.endsWith('/decide')) {
        if (applied) await fetchSession(path, options);
        throw new TypeError('network lost');
      }
      return fetchSession(path, options);
    };
    await d.choose(0);
    assert.ok(d.html().includes('結果尚未確認，請勿重新送出'));
    assert.ok(!d.html().includes('id="choose-btn"'));
    // 查核本身失敗時不清除，之後仍能說明。
    d.srv.fetchSession = async () => json({ code: 'CHANNEL_UNAVAILABLE' }, 503);
    d.x.click('recheck');
    await flush();
    assert.ok(d.html().includes('CHANNEL_UNAVAILABLE'));
    d.srv.fetchSession = fetchSession;
    d.x.click('recheck');
    await flush();
    assert.equal(d.html().includes('沒有查到上次送出的決定'), !applied);
    assert.equal(d.html().includes('id="choose-btn"'), !applied);
    if (!applied) await d.choose(1);
    assert.equal(d.sent.length, 1);
    assert.ok(d.html().includes(applied ? '已同意' : '已拒絕'));
  }
});

test('不是店長或只有檢視權限時說明原因，不提供送出。撤權清空內容', async () => {
  const operator = await openDecisions({ change: { can_decide: false } });
  await operator.open('p1');
  assert.ok(operator.html().includes('只有店長可以決定') && !operator.html().includes('id="choose-btn"'));
  const reader = await openDecisions({ context: { ...TENANT_A, capabilities: ['workbench:read'] } });
  assert.ok(reader.html().includes('只能查看') && !reader.html().includes('data-act="open-decision"'));
  for (const [status, text] of [[403, '工作階段已被收回'], [401, '登入逾時']]) {
    const d = await openDecisions();
    await d.open('p1');
    d.srv.fetchSession = async () => json({}, status);
    await d.choose(0);
    assert.ok(d.html().includes(text) && !d.html().includes('證據 p1'));
  }
});

test('入口沒有接通決定服務時顯示原因，不當成沒有待辦', async () => {
  const srv = server();
  srv.addRoute('/v1/decisions', () => json({ code: 'CAPABILITY_UNAVAILABLE', detail: '這個入口尚未接通訂位與退款決定' }, 422));
  const x = environment();
  mount(x.doc, (path, options) => srv.fetchSession(path, options));
  x.e('login-owner').value = 'staff';
  x.click('login');
  await flush();
  x.click('open-decisions');
  await flush();
  assert.ok(x.e('threadApp').innerHTML.includes('尚未接通訂位與退款決定'));
  assert.ok(!x.e('threadApp').innerHTML.includes('目前沒有需要您決定'));
});
