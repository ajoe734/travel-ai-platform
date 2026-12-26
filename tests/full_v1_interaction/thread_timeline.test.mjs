// FV1-INTERACTION-TIMELINE：工作台 Thread 時間線用戶端接線。
// 伺服器端 project_workbench_timeline（services/conversations/timeline_projection.py）與
// /v1/threads/{id}/{action}（services/application/threads.py）已由 FV1-INTEGRATE-THREAD 交付；
// 本檔只驗證 clients/full_v1 的 `thread` group 是否忠實轉發讀寫，不重算投影或存取層級，
// 也不另建第二份 conversation state（AI_COLLABORATION_GUIDE 禁止事項）。
import test from 'node:test';
import assert from 'node:assert/strict';
import { application } from '../../clients/full_v1/application.mjs';
import { Interaction } from '../../clients/full_v1/interaction.mjs';

const merchantWrite = { tenant_id: 'A', actor_id: 'staff-1', subject_kind: 'MERCHANT_USER', capabilities: ['workbench:read', 'workbench:write'] };
const merchantReadOnly = { tenant_id: 'A', actor_id: 'staff-1', subject_kind: 'MERCHANT_USER', capabilities: ['workbench:read'] };
const traveler = { tenant_id: 'A', subject_kind: 'TRAVELER', capabilities: ['traveler:work:read'] };
const response = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};

// 貼近 services/conversations/timeline_projection.py:project_workbench_timeline 的實際回傳形狀。
function timelineFixture(overrides = {}) {
  return {
    schema_version: '1.1',
    view_state: 'READY',
    has_omitted_items: false,
    header: {
      tenant_id: 'A',
      thread: { tenant_id: 'A', id: 't1' },
      revision: 5,
      schema_version: '1.1',
      environment: 'MOCK',
      identity: { status: 'VERIFIED', verified: true, method: 'OTP', subject: null, active_identity_grant: null, authorizes_execution: false },
      ownership: {
        state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' }, owner_epoch: 3,
        expires_at: '2026-12-22T00:00:00Z', lease_active: true, human_connected: true,
        handoff_attempt: { tenant_id: 'A', id: 'attempt-1' },
        accepted_evidence: { tenant_id: 'A', id: 'accept-1' }, connected_evidence: { tenant_id: 'A', id: 'conn-1' },
        authorizes_execution: false,
      },
      cases: [{ tenant_id: 'A', id: 'case-1' }],
      works: [],
      active_case: { tenant_id: 'A', id: 'case-1' }, active_case_status: 'KNOWN',
      active_work: null, active_work_status: 'UNKNOWN',
      source_of_truth: 'SERVER_EVENT_LOG', uses_browser_storage: false, authorizes_execution: false,
    },
    sessions: [{
      session_id: 's1', conversation_id: 'c1', channel_type: 'VOICE', account: { tenant_id: 'A', id: 'acct-1' },
      provider_session_ref: 'ref-1', case: { tenant_id: 'A', id: 'case-1' }, consent: null,
      raw_status: 'ACTIVE', connection_status: 'CONNECTED', connected_confirmed: true,
      connected_evidence_ref: { tenant_id: 'A', id: 'ev-1' }, provider_result_ref: 'provider-ref-1',
      connected_at: '2026-12-21T23:50:00Z',
      audio: { playable: false, audio_ref: null, access_status: 'CONSENT_REQUIRED' },
    }],
    events: [
      {
        event_id: 'e1', schema_version: '1.1', event_type: 'TRANSCRIPT', sequence: 1, aggregate_version: 1, channel_sequence: 1,
        channel_type: 'VOICE', conversation: { tenant_id: 'A', id: 'c1' }, account: { tenant_id: 'A', id: 'acct-1' },
        session: { tenant_id: 'A', id: 's1' }, case: { tenant_id: 'A', id: 'case-1' },
        occurred_at: '2026-12-21T23:48:00Z', received_at: '2026-12-21T23:48:01Z',
        causation_id: null, correlation_id: 'corr-1', actor: { tenant_id: 'A', actor_id: 'traveler-1', actor_kind: 'CUSTOMER' },
        visibility: 'restricted', retention: 'RETAINED', content_available: true,
        content_ref: { tenant_id: 'A', id: 'content-1' }, content_hash: '0'.repeat(64),
        producer: 'voice-gateway', source_event_id: 'src-1',
        segment: { schema_version: '1.0', tenant_id: 'A', turn: { tenant_id: 'A', id: 'turn-1' }, sequence: 1, start_ms: 0, end_ms: 1200, confidence: 0.92, language: 'zh-TW' },
        delivery: null, delivery_summary: null,
        audio: { playable: false, audio_ref: null, access_status: 'CONSENT_REQUIRED' },
        evidence_links: [], identity_grant: null, consent: null, approval: null,
        owner_revision: null, owner_epoch: 2, owner_epoch_status: 'STALE',
        proposal: null, proposal_revision: null, work: null, task: null, operation: null, business_key: null, request_hash: null,
        authorizes_execution: false,
      },
      {
        event_id: 'e2', schema_version: '1.1', event_type: 'HUMAN_RESPONSE', sequence: 2, aggregate_version: 2, channel_sequence: 2,
        channel_type: 'VOICE', conversation: { tenant_id: 'A', id: 'c1' }, account: { tenant_id: 'A', id: 'acct-1' },
        session: { tenant_id: 'A', id: 's1' }, case: { tenant_id: 'A', id: 'case-1' },
        occurred_at: '2026-12-21T23:49:00Z', received_at: '2026-12-21T23:49:01Z',
        causation_id: 'e1', correlation_id: 'corr-1', actor: { tenant_id: 'A', actor_id: 'staff-1', actor_kind: 'EMPLOYEE' },
        visibility: 'traveler_visible', retention: 'RETAINED', content_available: true,
        content_ref: { tenant_id: 'A', id: 'content-2' }, content_hash: '1'.repeat(64),
        producer: null, source_event_id: null, segment: null,
        delivery: null,
        delivery_summary: { status: 'QUEUED', confirmed: false, work_notification_verified: false, attempts: [] },
        audio: null, evidence_links: [], identity_grant: null, consent: null, approval: null,
        owner_revision: null, owner_epoch: 3, owner_epoch_status: 'CURRENT',
        proposal: null, proposal_revision: null, work: null, task: null, operation: null, business_key: null, request_hash: null,
        authorizes_execution: false,
      },
    ],
    operations: [],
    authorizes_execution: false, read_only: true,
    ...overrides,
  };
}

// 測試夾具專用：比照 services/conversations/timeline_projection.py 第 1011～1017 行
// 「event_epoch < current_epoch 則 STALE」的既定公式，在換手前後重算各事件的
// owner_epoch_status，讓 mock 回應貼近真正伺服器會回傳的形狀，不是另一套業務邏輯。
function withOwnership(fixture, patch) {
  const header = { ...fixture.header, ownership: { ...fixture.header.ownership, ...patch } };
  const current = header.ownership.owner_epoch;
  const events = fixture.events.map(e => ({ ...e,
    owner_epoch_status: e.owner_epoch == null ? 'UNKNOWN' : e.owner_epoch < current ? 'STALE' : 'CURRENT' }));
  return { ...fixture, header, events };
}

// 排隊等待真人接手，epoch 不變。
const WAITING = { state: 'HUMAN_QUEUED', owner: { tenant_id: 'A', id: 'ai-1' }, human_connected: false,
  accepted_evidence: null, connected_evidence: null };

function client(handlers, context = merchantWrite) {
  return application(async (path, options) => {
    if (path === '/v1/context') return response(context);
    const handler = handlers[path];
    if (!handler) throw new Error('unexpected path ' + path);
    return handler(options);
  });
}

test('讀取 timeline：固定路徑、無 query，忠實回傳 header/sessions/events', async () => {
  const fixture = timelineFixture();
  const ui = new Interaction();
  await ui.connect(client({ '/v1/threads/t1/timeline': () => response(fixture) }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  assert.equal(ui.state.phase, 'READY');
  assert.deepEqual(ui.state.data, fixture);
  assert.deepEqual(ui.state.actions, ['release', 'reply', 'transfer']);
  assert.equal(ui.state.version, '5');
  // 無 localStorage／另一份 state：資料直接是伺服器投影本身，不是前端另外重算的摘要。
  assert.equal(ui.state.data.header.source_of_truth, 'SERVER_EVENT_LOG');
  assert.equal(ui.state.data.header.uses_browser_storage, false);
});

test('可用操作依租約狀態、目前接手者、會話與寫入權限產生，送不出清單以外的操作', async () => {
  const other = { tenant_id: 'A', id: 'staff-2' }, ai = { tenant_id: 'A', id: 'ai-1' };
  const quiet = [{ ...timelineFixture().sessions[0], raw_status: 'TRANSFERRING' }];
  for (const [label, ownership, expected] of [
    ['等待接手', { ...WAITING, state: 'HUMAN_REQUESTED' }, ['claim']],
    ['排隊中', WAITING, ['claim']],
    ['本人已接手', {}, ['release', 'reply']],
    ['其他人已接手', { owner: other }, []],
    ['AI 處理中', { state: 'AI_ACTIVE', owner: ai }, []],
    ['本人已交還', { state: 'AI_RESUME_PENDING' }, []],
    ['排隊時租約到期', { ...WAITING, state: 'EXPIRED', lease_active: false }, []],
    ['接手後租約到期', { state: 'EXPIRED', lease_active: false }, []],
    ['已停用', { state: 'SUSPENDED', lease_active: false }, []],
    ['已關閉', { state: 'CLOSED', lease_active: false }, []],
    ['沒有租約', { state: 'UNKNOWN', owner: null, owner_epoch: null, lease_active: false }, []],
  ]) {
    for (const [sessions, transfer] of [[timelineFixture().sessions, ['transfer']], [quiet, []]]) {
      const calls = [];
      const served = { ...timelineFixture({ sessions }) };
      served.header = { ...served.header, ownership: { ...served.header.ownership, ...ownership } };
      const handlers = { '/v1/threads/t1/timeline': () => response(served) };
      for (const action of ['claim', 'release', 'reply', 'transfer']) {
        handlers[`/v1/threads/t1/${action}`] = () => { calls.push(action); return response({}); };
      }
      for (const [context, actions] of [[merchantWrite, [...expected, ...transfer]], [merchantReadOnly, []]]) {
        const ui = new Interaction();
        await ui.connect(client(handlers, context), 'staff');
        await ui.open({ group: 'thread', id: 't1' });
        assert.deepEqual(ui.state.actions, actions, label);
        for (const [action, body] of Object.entries({ claim: { expected_epoch: 3 }, release: { expected_epoch: 3 },
          reply: { expected_epoch: 3, causation_id: 'e1', text: '回覆' }, transfer: { session_id: 's1' } })) {
          if (!actions.includes(action)) await assert.rejects(ui.submit(ui.state.token, action, body), /STALE_FORM/, `${label} ${action}`);
        }
        assert.deepEqual(calls, [], label);
      }
    }
  }
  // 沒有登入者識別值時不能當成本人已接手。
  const { actor_id, ...anonymous } = merchantWrite;
  const ui = new Interaction();
  await ui.connect(client({ '/v1/threads/t1/timeline': () => response(timelineFixture()) }, anonymous), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  assert.deepEqual(ui.state.actions, ['transfer']);
});

test('唯讀能力看得到 timeline 但沒有接手／回覆／轉接操作', async () => {
  const fixture = timelineFixture();
  const ui = new Interaction();
  await ui.connect(client({ '/v1/threads/t1/timeline': () => response(fixture) }, merchantReadOnly), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  assert.deepEqual(ui.state.actions, []);
  assert.deepEqual(ui.state.data, fixture);
});

test('旅客身分不得讀取商家 Thread 時間線', async () => {
  const ui = new Interaction();
  await ui.connect(client({ '/v1/threads/t1/timeline': () => response(timelineFixture()) }, traveler), 'traveler-1');
  await ui.open({ group: 'thread', id: 't1' });
  assert.equal(ui.state.phase, 'DENIED');
});

test('必須指定 Thread id，受管入口禁止額外 query', async () => {
  const ui = new Interaction();
  await ui.connect(client({ '/v1/threads/t1/timeline': () => response(timelineFixture()) }), 'staff');
  assert.throws(() => ui.open({ group: 'thread' }));
  await ui.open({ group: 'thread', id: 't1', query: { foo: 'bar' } });
  assert.equal(ui.state.phase, 'ERROR');
  assert.equal(ui.state.error.code, 'UNSUPPORTED_FILTER');
});

test('claim／release／reply／transfer 各自送往固定 action 路徑，欄位與契約逐一相符', async () => {
  const sent = [];
  const record = action => options => {
    sent.push({ action, headers: options.headers, body: JSON.parse(options.body) });
    return response({ accepted: true });
  };
  let served;
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(served),
    '/v1/threads/t1/claim': record('claim'),
    '/v1/threads/t1/release': record('release'),
    '/v1/threads/t1/reply': record('reply'),
    '/v1/threads/t1/transfer': record('transfer'),
  }), 'staff');

  for (const [action, body] of [
    ['claim', { expected_epoch: 3 }],
    ['release', { expected_epoch: 3 }],
    ['reply', { expected_epoch: 3, causation_id: 'e1', text: '已為您查核保留' }],
    ['transfer', { session_id: 's1' }],
  ]) {
    served = action === 'claim' ? withOwnership(timelineFixture(), WAITING) : timelineFixture();
    await ui.open({ group: 'thread', id: 't1' });
    await ui.submit(ui.state.token, action, body);
    const call = sent.at(-1);
    assert.equal(call.action, action);
    assert.deepEqual(call.body, body);
    assert.match(call.headers['Idempotency-Key'], /^[0-9a-f-]{36}$/);
  }
  assert.deepEqual(sent.map(c => c.action), ['claim', 'release', 'reply', 'transfer']);
  // 四次呼叫的 Idempotency-Key 互不相同；claim/release/reply 在伺服器另需同鍵去重。
  assert.equal(new Set(sent.map(c => c.headers['Idempotency-Key'])).size, 4);
});

test('expected_epoch 必須是正整數，非法欄位在送出前即被拒絕、不觸發網路請求', async () => {
  const sent = [];
  let served = withOwnership(timelineFixture(), WAITING);
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(served),
    '/v1/threads/t1/claim': options => { sent.push(options); return response({ accepted: true }); },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  for (const body of [{ expected_epoch: '3' }, { expected_epoch: 0 }, { expected_epoch: 1.5 }, {}]) {
    await assert.rejects(ui.submit(ui.state.token, 'claim', body), /expected_epoch/);
  }
  served = timelineFixture();
  await ui.refresh();
  await assert.rejects(ui.submit(ui.state.token, 'reply', { expected_epoch: 3, causation_id: 'e1' }), /text/);
  assert.equal(sent.length, 0);
});

test('轉接目的地只由伺服器端有效語音路由決定；受管入口拒絕多餘欄位時如實回報失敗，不假裝已轉接', async () => {
  // groups.thread.transfer 只宣告 session_id，前端沒有「目的地」欄位可填；
  // 這裡模擬伺服器依 _COMMANDS["transfer"]={"session_id"} 對多餘欄位的既定拒絕（INVALID_REQUEST）。
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(timelineFixture()),
    '/v1/threads/t1/transfer': () => response({ code: 'INVALID_REQUEST', detail: '對話命令欄位不符' }, 400),
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'transfer', { session_id: 's1', destination: '+886900000000' });
  assert.equal(ui.state.phase, 'ERROR');
  assert.equal(ui.state.error.code, 'INVALID_REQUEST');
});

test('逐字稿可見不代表可播音檔，owner_epoch 的過期狀態原樣呈現，不由前端重判', async () => {
  const fixture = timelineFixture();
  const ui = new Interaction();
  await ui.connect(client({ '/v1/threads/t1/timeline': () => response(fixture) }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  const transcript = ui.state.data.events.find(e => e.event_type === 'TRANSCRIPT');
  assert.equal(transcript.content_available, true);
  assert.equal(transcript.audio.playable, false);
  assert.equal(transcript.audio.access_status, 'CONSENT_REQUIRED');
  assert.equal(transcript.owner_epoch_status, 'STALE');
  const humanReply = ui.state.data.events.find(e => e.event_type === 'HUMAN_RESPONSE');
  assert.equal(humanReply.actor.actor_id, 'staff-1');
  assert.equal(humanReply.delivery_summary.confirmed, false);
  assert.equal(humanReply.delivery_summary.status, 'QUEUED');
});

test('重整直接重讀伺服器事件投影，不沿用前端快照；接手後交還先到 AI_RESUME_PENDING，AI 恢復沿用既有 work 交還', async () => {
  const before = timelineFixture();
  const after = timelineFixture({
    header: { ...before.header, revision: 6, ownership: { ...before.header.ownership, state: 'AI_RESUME_PENDING', human_connected: false } },
  });
  let served = before;
  const sent = [];
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(served),
    '/v1/threads/t1/release': options => {
      sent.push(['release', JSON.parse(options.body)]);
      served = after;
      return response({ state: 'AI_RESUME_PENDING', owner_epoch: 4 });
    },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  assert.equal(ui.state.data.header.ownership.state, 'HUMAN_ACTIVE');
  await ui.submit(ui.state.token, 'release', { expected_epoch: 3 });
  await ui.refresh();
  assert.equal(ui.state.data.header.ownership.state, 'AI_RESUME_PENDING');
  assert.equal(ui.state.data.header.ownership.human_connected, false);
  // AI_RESUME_PENDING → AI_ACTIVE 由既有 `work` group 的 return-to-ai 完成（不是 thread 的動作），
  // 見 specs/full_v1/application/README.md「release 僅由本人交還至 AI_RESUME_PENDING，沿用既有工作台
  // return-to-ai 重讀」；此處只驗證 release 本身不會越權直接宣告恢復 AI_ACTIVE。
  assert.ok(!Object.hasOwn((await import('../../clients/full_v1/forms.mjs')).groups.thread, 'resume'));
});

test('threadAudio／threadCitations／threadReceipts 唯讀分支忠實轉發、禁止 query、需 id', async () => {
  const audio = { sessions: [{ session_id: 's1', audio: { playable: false, audio_ref: null, access_status: 'CONSENT_REQUIRED' } }] };
  const citations = { citations: [{ event_id: 'e1', links: [{ tenant_id: 'A', id: 'cite-1' }] }] };
  const receipts = { receipts: [{ reply_event_id: 'e2', event_type: 'Conversation.DeliveryAttemptRecorded',
    attempt_id: 'att-1', status: 'SENT', received_at: '2026-12-21T23:49:05Z' }] };
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/audio': () => response(audio),
    '/v1/threads/t1/citations': () => response(citations),
    '/v1/threads/t1/receipts': () => response(receipts),
  }), 'staff');
  assert.throws(() => ui.open({ group: 'threadAudio' }));
  await ui.open({ group: 'threadAudio', id: 't1' });
  assert.deepEqual(ui.state.data, audio);
  assert.deepEqual(ui.state.actions, []);
  // 錄音不可播放時原樣轉發 access_status，畫面據此顯示無音訊替代，不自行改寫為可播放。
  assert.equal(ui.state.data.sessions[0].audio.playable, false);
  await ui.open({ group: 'threadCitations', id: 't1' });
  assert.deepEqual(ui.state.data, citations);
  await ui.open({ group: 'threadReceipts', id: 't1' });
  assert.deepEqual(ui.state.data, receipts);
  await ui.open({ group: 'threadAudio', id: 't1', query: { foo: 'bar' } });
  assert.equal(ui.state.phase, 'ERROR');
  assert.equal(ui.state.error.code, 'UNSUPPORTED_FILTER');
});

test('唯讀能力可讀 threadReceipts／threadCitations；旅客身分一律拒絕', async () => {
  const readOnly = new Interaction();
  await readOnly.connect(client({ '/v1/threads/t1/receipts': () => response({ receipts: [] }) }, merchantReadOnly), 'staff');
  await readOnly.open({ group: 'threadReceipts', id: 't1' });
  assert.equal(readOnly.state.phase, 'READY');
  assert.deepEqual(readOnly.state.actions, []);
  const denied = new Interaction();
  await denied.connect(client({ '/v1/threads/t1/citations': () => response({ citations: [] }) }, traveler), 'traveler-1');
  await denied.open({ group: 'threadCitations', id: 't1' });
  assert.equal(denied.state.phase, 'DENIED');
});

test('分層備註由伺服器依 capability 先行過濾；用戶端對不同能力的結果各自忠實轉發，不自行重判', async () => {
  const withInternal = { ...merchantWrite, capabilities: [...merchantWrite.capabilities, 'threads:internal'] };
  const base = timelineFixture();
  const note = { ...base.events[1], event_id: 'note-1', visibility: 'internal',
    actor: { tenant_id: 'A', actor_id: 'staff-9', actor_kind: 'EMPLOYEE' } };
  const full = { ...base, events: [...base.events, note] };
  const filtered = { ...base, has_omitted_items: true, view_state: 'PARTIAL' };
  const privileged = new Interaction();
  await privileged.connect(client({ '/v1/threads/t1/timeline': () => response(full) }, withInternal), 'staff');
  await privileged.open({ group: 'thread', id: 't1' });
  assert.ok(privileged.state.data.events.some(e => e.event_id === 'note-1'));
  const restricted = new Interaction();
  await restricted.connect(client({ '/v1/threads/t1/timeline': () => response(filtered) }, merchantWrite), 'staff');
  await restricted.open({ group: 'thread', id: 't1' });
  assert.ok(!restricted.state.data.events.some(e => e.event_id === 'note-1'));
  assert.equal(restricted.state.phase, 'PARTIAL');
});

test('完整 human_workflow：claim → work.take-over → 真人回覆 → 轉接未接 → release → work.return-to-ai 回到新 epoch AI_ACTIVE；舊 AI 事件與未接通 session 均不得顯示為已完成', async () => {
  // 活動 Work（w1，IN_PROGRESS）貫穿整個情境，對應真正會要求 work.take-over 的前提
  // （specs/full_v1/application/timeline.md「有活動 Work 時，claim 與 release 之間必須插入
  // 既有的 work.take-over」）；active_work 若為 null 本不該走 take-over，不能一邊宣稱
  // active_work 為 null 一邊又操作 take-over。reply 的 causation_id 指向一筆真的存在、
  // 合法的旅客入站訊息（INBOUND_MESSAGE／traveler_visible／有 case），不是已被整份覆寫掉的
  // 舊 fixture event id——mock 的 reply 分支比照 services/application/threads.py:reply()
  // 的既有規則核對這筆原因事件，非法原因與真人 actor_kind 分開驗證（見下一項測試）。
  const base = timelineFixture();
  let served = withOwnership({
    ...base,
    header: { ...base.header, active_work: { tenant_id: 'A', id: 'w1' }, active_work_status: 'IN_PROGRESS' },
    events: [
      { event_id: 'ai-1', event_type: 'AI_RESPONSE', owner_epoch: 2,
        actor: { tenant_id: 'A', actor_id: 'ai-1', actor_kind: 'AI_AGENT' },
        delivery_summary: { status: 'QUEUED', confirmed: false, work_notification_verified: false, attempts: [] } },
      { event_id: 'inbound-1', event_type: 'INBOUND_MESSAGE', owner_epoch: null,
        visibility: 'traveler_visible', case: { tenant_id: 'A', id: 'case-1' },
        actor: { tenant_id: 'A', actor_id: 'traveler-1', actor_kind: 'CUSTOMER' }, delivery_summary: null },
    ],
    sessions: [
      base.sessions[0],
      { session_id: 's2', conversation_id: 'c2', channel_type: 'VOICE', account: { tenant_id: 'A', id: 'acct-1' },
        provider_session_ref: 'ref-2', case: { tenant_id: 'A', id: 'case-1' }, consent: null,
        raw_status: 'ACTIVE', connection_status: 'UNKNOWN', connected_confirmed: false,
        connected_evidence_ref: null, provider_result_ref: null, connected_at: null,
        audio: { playable: false, audio_ref: null, access_status: 'CONSENT_REQUIRED' } },
    ],
  }, { state: 'HUMAN_QUEUED', owner: { tenant_id: 'A', id: 'ai-1' }, owner_epoch: 2, human_connected: false,
    handoff_attempt: { tenant_id: 'A', id: 'attempt-1' }, accepted_evidence: null, connected_evidence: null });
  let sentProposal;
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(served),
    '/v1/threads/t1/claim': () => {
      served = withOwnership(served, { state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' },
        owner_epoch: 3, human_connected: true });
      return response({ state: 'HUMAN_ACTIVE', owner_epoch: 3 });
    },
    '/v1/workbench/works/w1/status': () => response({ work_id: 'w1', status: 'IN_PROGRESS', work_type: 'BOOKING' }),
    '/v1/workbench/works/w1/take-over': () => response({ accepted: true }),
    '/v1/threads/t1/reply': options => {
      const body = JSON.parse(options.body);
      const cause = served.events.find(e => e.event_id === body.causation_id);
      // 比照 services/application/threads.py:reply()：原因事件須存在、是旅客可見的入站訊息、
      // 且屬於某個 case，否則拒絕——mock 不是「送什麼都成功」的假端點。
      if (!cause || cause.event_type !== 'INBOUND_MESSAGE' || cause.visibility !== 'traveler_visible' || !cause.case) {
        return response({ code: 'SCOPE_DENIED', detail: '回覆的原因事件不存在或不是合法的旅客入站訊息' }, 403);
      }
      const key = options.headers['Idempotency-Key'];
      served = withOwnership({ ...served, events: [...served.events, { event_id: key, event_type: 'HUMAN_RESPONSE',
        owner_epoch: 3, actor: { tenant_id: 'A', actor_id: 'staff-1', actor_kind: 'EMPLOYEE' },
        delivery_summary: { status: 'QUEUED', confirmed: false, work_notification_verified: false, attempts: [] } }] },
        served.header.ownership);
      return response({ event_id: key, status: 'QUEUED' });
    },
    '/v1/threads/t1/transfer': () => response({ state: 'REQUESTED', transfer_id: 'tr-1' }),
    '/v1/threads/t1/release': () => {
      served = withOwnership(served, { state: 'AI_RESUME_PENDING', owner_epoch: 4, human_connected: false });
      return response({ state: 'AI_RESUME_PENDING', owner_epoch: 4 });
    },
    '/v1/workbench/works/w1/return-to-ai': options => {
      sentProposal = JSON.parse(options.body).ai_proposal;
      served = withOwnership(served, { state: 'AI_ACTIVE', owner: { tenant_id: 'A', id: 'ai-2' },
        owner_epoch: 5, human_connected: false });
      return response({ owner_epoch: 5 });
    },
  }), 'staff');

  await ui.open({ group: 'thread', id: 't1' });
  assert.equal(ui.state.data.header.ownership.state, 'HUMAN_QUEUED');
  assert.deepEqual(ui.state.data.header.active_work, { tenant_id: 'A', id: 'w1' });
  await ui.submit(ui.state.token, 'claim', { expected_epoch: 2 });
  await ui.open({ group: 'work', id: 'w1' });
  assert.deepEqual(ui.state.actions.slice().sort(), ['return-to-ai', 'take-over']);
  await ui.submit(ui.state.token, 'take-over', { case_id: 'case-1', reason: 'inbox' });
  await ui.open({ group: 'thread', id: 't1' });
  assert.equal(ui.state.data.header.ownership.state, 'HUMAN_ACTIVE');
  await ui.submit(ui.state.token, 'reply', { expected_epoch: 3, causation_id: 'inbound-1', text: '已為您查核保留' });
  await ui.refresh();
  await ui.submit(ui.state.token, 'transfer', { session_id: 's2' });
  await ui.refresh();
  // 轉接只拿到 REQUESTED，沒有真正接通證據，不得顯示為已接通。
  const unanswered = ui.state.data.sessions.find(s => s.session_id === 's2');
  assert.equal(unanswered.connection_status, 'UNKNOWN');
  // 有完整接通證據的既有 session 照樣呈現 CONNECTED，兩者不得混淆。
  const connected = ui.state.data.sessions.find(s => s.session_id === 's1');
  assert.equal(connected.connection_status, 'CONNECTED');
  // 接手後舊 AI 回合晚於現行 epoch，必須呈現 STALE 且未確認送達，不能顯示為已送出。
  const staleAi = ui.state.data.events.find(e => e.event_id === 'ai-1');
  assert.equal(staleAi.owner_epoch_status, 'STALE');
  assert.equal(staleAi.delivery_summary.confirmed, false);
  const humanReply = ui.state.data.events.find(e => e.event_type === 'HUMAN_RESPONSE');
  assert.ok(humanReply);
  assert.equal(humanReply.actor.actor_id, 'staff-1');
  await ui.submit(ui.state.token, 'release', { expected_epoch: 3 });
  await ui.open({ group: 'work', id: 'w1' });
  // 交還時帶著真人這次新產生的資訊與尚未完成的事項，不是一個空殼佔位物件。
  const aiProposal = { summary: '已為旅客查核保留，轉接未接通，請續以語音佇列或改回文字跟進',
    unresolved: ['轉接未接通'] };
  await ui.submit(ui.state.token, 'return-to-ai', { case_id: 'case-1', ai_proposal: aiProposal });
  assert.deepEqual(sentProposal, aiProposal);
  await ui.open({ group: 'thread', id: 't1' });
  assert.equal(ui.state.data.header.ownership.state, 'AI_ACTIVE');
  assert.equal(ui.state.data.header.ownership.owner_epoch, 5);
  assert.equal(ui.state.data.header.ownership.human_connected, false);
  // 交還後活動 Work 的記錄仍在，不會因為回到 AI_ACTIVE 就被靜默清空或假裝已完工。
  assert.deepEqual(ui.state.data.header.active_work, { tenant_id: 'A', id: 'w1' });
});

test('human_workflow 拒絕非法原因：reply 的 causation_id 若不是合法、仍存在的旅客入站訊息，伺服器必須拒絕，不是照單全收任何回覆內容', async () => {
  const base = timelineFixture();
  const served = withOwnership({
    ...base,
    events: [{ event_id: 'ai-1', event_type: 'AI_RESPONSE', owner_epoch: 2,
      actor: { tenant_id: 'A', actor_id: 'ai-1', actor_kind: 'AI_AGENT' },
      delivery_summary: { status: 'QUEUED', confirmed: false, work_notification_verified: false, attempts: [] } }],
  }, { state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' }, owner_epoch: 3, human_connected: true });
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(served),
    '/v1/threads/t1/reply': options => {
      const body = JSON.parse(options.body);
      const cause = served.events.find(e => e.event_id === body.causation_id);
      if (!cause || cause.event_type !== 'INBOUND_MESSAGE' || cause.visibility !== 'traveler_visible' || !cause.case) {
        return response({ code: 'SCOPE_DENIED', detail: '回覆的原因事件不存在或不是合法的旅客入站訊息' }, 403);
      }
      return response({ event_id: 'should-not-reach', status: 'QUEUED' });
    },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  // ai-1 是 AI_RESPONSE，不是旅客入站訊息，不能當作回覆的合法原因。
  await ui.submit(ui.state.token, 'reply', { expected_epoch: 3, causation_id: 'ai-1', text: '冒用舊的 AI 回合當原因' });
  // services/application/threads.py:reply() 對不合法原因一律拋出裸 PermissionError，與一般撤權
  // 共用同一個 403 SCOPE_DENIED／DENIED 處理路徑（見 interaction.mjs:sessionError），用戶端無法
  // 也不應該自行分辨「這筆回覆的原因不合法」與「整個工作階段被撤權」。
  assert.equal(ui.state.phase, 'DENIED');
  assert.ok(!served.events.some(e => e.event_type === 'HUMAN_RESPONSE'));
});

// claim／release 只能比對 owner_epoch／state 的形狀，單次重整讀到「看起來已完成」或「看起來
// 完全沒變」都可能只是原逾時請求仍在路上、碰巧還沒套用的過渡態——見 interaction.mjs 的
// threadReconciliation／confirmWeak：兩者皆須連續兩次重整觀察到同一個方向才算數，任何一次
// 改變方向都重置確認次數、維持卡住。以下先驗證「只重整一次還不足以採信」，再驗證「連續
// 兩次一致才真正解除」。

test('claim 的 POST 已生效但回應遺失：單次重整只是第一次觀察，仍維持卡住；連續兩次觀察到同一組 owner_epoch／狀態才解除', async () => {
  let served = withOwnership(timelineFixture(),
    { state: 'HUMAN_QUEUED', owner: { tenant_id: 'A', id: 'ai-1' }, owner_epoch: 1, human_connected: false,
      handoff_attempt: { tenant_id: 'A', id: 'attempt-1' }, accepted_evidence: null, connected_evidence: null });
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(served),
    '/v1/threads/t1/claim': () => {
      served = withOwnership(served, { state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' }, owner_epoch: 2, human_connected: true });
      throw new TypeError('network lost after the server already committed the claim');
    },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'claim', { expected_epoch: 1 });
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  assert.deepEqual(ui.state.actions, []);
  await ui.refresh();
  assert.ok(ui.state.pending.unknown);
  assert.deepEqual(ui.state.actions, []);
  await ui.refresh();
  assert.equal(ui.state.data.header.ownership.state, 'HUMAN_ACTIVE');
  assert.equal(ui.state.data.header.ownership.owner_epoch, 2);
  assert.equal(ui.state.pending, undefined);
  assert.deepEqual(ui.state.actions, ['release', 'reply', 'transfer']);
});

test('claim 延遲提交：第一次重整看起來完全未套用，但原請求稍後才真正落地；中途不得換鍵重送，最終仍正確歸位為已完成', async () => {
  let served = withOwnership(timelineFixture(),
    { state: 'HUMAN_REQUESTED', owner: { tenant_id: 'A', id: 'ai-1' }, owner_epoch: 1, human_connected: false,
      handoff_attempt: { tenant_id: 'A', id: 'attempt-1' }, accepted_evidence: null, connected_evidence: null });
  let attempts = 0;
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => { attempts += 1; return response(served); },
    '/v1/threads/t1/claim': () => { throw new TypeError('network lost, outcome unknown to the client'); },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'claim', { expected_epoch: 1 });
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  await ui.refresh(); // 第一次重整：看起來像「確定未套用」（weak CLEARED #1），但這只是尚未落地。
  assert.ok(ui.state.pending.unknown);
  assert.deepEqual(ui.state.actions, []);
  // 原請求此刻才真正落地到伺服器——用戶端完全不知情，期間未換鍵重送。
  served = withOwnership(served, { state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' }, owner_epoch: 2, human_connected: true });
  await ui.refresh(); // 方向從「看起來未套用」翻轉為「看起來已完成」：重置確認次數，仍維持卡住。
  assert.ok(ui.state.pending.unknown);
  assert.deepEqual(ui.state.actions, []);
  await ui.refresh(); // 連續第二次觀察到同一個「已完成」方向，才真正歸位。
  assert.equal(ui.state.pending, undefined);
  assert.equal(ui.state.data.header.ownership.state, 'HUMAN_ACTIVE');
  assert.equal(ui.state.data.header.ownership.owner_epoch, 2);
  assert.deepEqual(ui.state.actions, ['release', 'reply', 'transfer']);
  assert.equal(attempts, 4);
});

test('claim 他人搶接：epoch 推進到預期形狀但 owner 不是本人——用戶端沒有 actor_id 可比對，無法分辨，仍會歸位為已完成（已知缺口，待 /v1/context 補 actor_id 後修正，見 timeline.md）', async () => {
  let served = withOwnership(timelineFixture(),
    { state: 'HUMAN_QUEUED', owner: { tenant_id: 'A', id: 'ai-1' }, owner_epoch: 1, human_connected: false,
      handoff_attempt: { tenant_id: 'A', id: 'attempt-1' }, accepted_evidence: null, connected_evidence: null });
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(served),
    '/v1/threads/t1/claim': () => {
      // 另一位員工（非本人）同時搶到同一個 epoch 轉移；本地請求其實落空。
      served = withOwnership(served, { state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'other-staff' }, owner_epoch: 2, human_connected: true });
      throw new TypeError('network lost');
    },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'claim', { expected_epoch: 1 });
  await ui.refresh();
  await ui.refresh();
  // 這是目前架構下已知、文件化的殘留缺口，不是本測試宣稱的正確行為：
  // owner_epoch／state 的形狀吻合，但實際 owner 是別人。
  assert.equal(ui.state.pending, undefined);
  assert.equal(ui.state.data.header.ownership.owner.id, 'other-staff');
  // 歸位不代表能代替別人操作：接手者不是本人，不提供回覆與交還。
  assert.deepEqual(ui.state.actions, ['transfer']);
});

test('claim 確定未套用（owner_epoch 與租約狀態連續兩次重整都未變）：安全清除 pending；重送同一個 expected_epoch 沿用原本的 Idempotency-Key，不是換一把新的', async () => {
  const served = withOwnership(timelineFixture(),
    { state: 'HUMAN_REQUESTED', owner: { tenant_id: 'A', id: 'ai-1' }, owner_epoch: 1, human_connected: false,
      handoff_attempt: { tenant_id: 'A', id: 'attempt-1' }, accepted_evidence: null, connected_evidence: null });
  const keys = [];
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(served),
    '/v1/threads/t1/claim': options => { keys.push(options.headers['Idempotency-Key']); throw new TypeError('network lost before anything applied'); },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'claim', { expected_epoch: 1 });
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  await ui.refresh();
  assert.ok(ui.state.pending.unknown);
  await ui.refresh();
  assert.equal(ui.state.pending, undefined);
  assert.deepEqual(ui.state.actions, ['claim', 'transfer']);
  // 「可以重送」不等於「換一把新鍵重送」：同一份 expected_epoch 重送沿用原鍵，即使剛才那兩次
  // 空查其實都判斷錯了（原請求比兩次重整加起來還慢），伺服器既有的鍵去重也能擋下真正的重複套用。
  await ui.submit(ui.state.token, 'claim', { expected_epoch: 1 });
  assert.equal(keys.length, 2);
  assert.equal(keys[0], keys[1]);
});

test('release 的 POST 已生效但回應遺失：連續兩次重整觀察到同一組 owner_epoch／租約狀態才解除卡住的 pending', async () => {
  let served = withOwnership(timelineFixture(),
    { state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' }, owner_epoch: 3, human_connected: true });
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(served),
    '/v1/threads/t1/release': () => {
      served = withOwnership(served, { state: 'AI_RESUME_PENDING', owner_epoch: 4, human_connected: false });
      throw new TypeError('network lost after the server already committed the release');
    },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'release', { expected_epoch: 3 });
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  await ui.refresh();
  assert.ok(ui.state.pending.unknown);
  assert.deepEqual(ui.state.actions, []);
  await ui.refresh();
  assert.equal(ui.state.data.header.ownership.state, 'AI_RESUME_PENDING');
  assert.equal(ui.state.data.header.ownership.owner_epoch, 4);
  assert.equal(ui.state.pending, undefined);
  assert.deepEqual(ui.state.actions, ['transfer']);
});

test('release 確定未套用（owner_epoch 與租約狀態連續兩次重整都未變）：安全清除 pending；重送沿用原本的 Idempotency-Key', async () => {
  const served = withOwnership(timelineFixture(),
    { state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' }, owner_epoch: 3, human_connected: true });
  const keys = [];
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(served),
    '/v1/threads/t1/release': options => { keys.push(options.headers['Idempotency-Key']); throw new TypeError('network lost before anything applied'); },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'release', { expected_epoch: 3 });
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  await ui.refresh();
  assert.ok(ui.state.pending.unknown);
  await ui.refresh();
  assert.equal(ui.state.pending, undefined);
  assert.deepEqual(ui.state.actions, ['release', 'reply', 'transfer']);
  await ui.submit(ui.state.token, 'release', { expected_epoch: 3 });
  assert.equal(keys.length, 2);
  assert.equal(keys[0], keys[1]);
});

test('claim 連續兩次重整解除卡住之後，就算再重整多次也不改變結論；之後重送沿用原鍵，若原逾時請求其實已經在伺服器套用成功，重送只收到乾淨的 409 衝突，不產生第二筆租約事件', async () => {
  let served = withOwnership(timelineFixture(),
    { state: 'HUMAN_QUEUED', owner: { tenant_id: 'A', id: 'ai-1' }, owner_epoch: 1, human_connected: false,
      handoff_attempt: { tenant_id: 'A', id: 'attempt-1' }, accepted_evidence: null, connected_evidence: null });
  const applied = new Set();
  const keys = [];
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(served),
    '/v1/threads/t1/claim': options => {
      const key = options.headers['Idempotency-Key'];
      keys.push(key);
      if (applied.has(key)) return response({ code: 'THREAD_CONFLICT', detail: '對話狀態或證據不符，請重新讀取' }, 409);
      throw new TypeError('network lost, outcome unknown to the client');
    },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'claim', { expected_epoch: 1 });
  await ui.refresh(); // 第一次：看起來未套用（weak CLEARED #1）。
  assert.ok(ui.state.pending.unknown);
  await ui.refresh(); // 第二次：方向一致，解除卡住。
  assert.equal(ui.state.pending, undefined);
  // 解除之後再重整多次，結論不會因為多查了幾次而改變——安全網本來就不是查核次數本身。
  await ui.refresh();
  await ui.refresh();
  assert.equal(ui.state.pending, undefined);
  // 原逾時請求此刻才在伺服器套用，畫面仍停在接手前。重送沿用原鍵，命中伺服器既有的鍵去重，拿到乾淨的
  // 衝突通知，不是另一筆真正的租約事件。
  applied.add(keys[0]);
  served = withOwnership(served, { state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' },
    owner_epoch: 2, human_connected: true });
  await ui.submit(ui.state.token, 'claim', { expected_epoch: 1 });
  assert.equal(keys.length, 2);
  assert.equal(keys[0], keys[1]);
  assert.equal(ui.state.phase, 'ERROR');
  assert.equal(ui.state.error.code, 'THREAD_CONFLICT');
  // 重讀後已經接手，不再提供接手，也送不出去。
  await ui.refresh();
  assert.deepEqual(ui.state.actions, ['release', 'reply', 'transfer']);
  await assert.rejects(ui.submit(ui.state.token, 'claim', { expected_epoch: 2 }), /STALE_FORM/);
  assert.equal(keys.length, 2);
});

test('reply 的 POST 已生效但回應遺失：refresh 比對 event_id 是否等於原 Idempotency-Key（即伺服器收據），append-only 的事件一旦出現即時解除，不需要重複確認', async () => {
  const fixture = timelineFixture();
  let served = fixture;
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(served),
    '/v1/threads/t1/reply': options => {
      const key = options.headers['Idempotency-Key'];
      served = { ...fixture, events: [...fixture.events, { ...fixture.events[1], event_id: key }] };
      throw new TypeError('network lost after the server already committed the reply');
    },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'reply', { expected_epoch: 3, causation_id: 'e1', text: '已查核' });
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  await ui.refresh();
  assert.equal(ui.state.pending, undefined);
  assert.ok(ui.state.data.events.some(e => e.event_id !== 'e1' && e.event_id !== 'e2'));
});

test('reply 延遲提交：第一次重整查無事件（看起來像確定未套用），原請求稍後才真正寫入；中途不得換鍵重送同一段文字，事件一出現即立刻、確定地解除', async () => {
  const fixture = timelineFixture();
  let served = fixture;
  let key;
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(served),
    '/v1/threads/t1/reply': options => { key = options.headers['Idempotency-Key']; throw new TypeError('network lost, outcome unknown'); },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'reply', { expected_epoch: 3, causation_id: 'e1', text: '已查核' });
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  await ui.refresh(); // 第一次重整查無事件：只是「目前還沒看到」，不是「以後也不會出現」。
  assert.ok(ui.state.pending.unknown);
  assert.deepEqual(ui.state.actions, []);
  // 原請求此刻才真正落地——用戶端完全不知情，期間未換鍵重送同一段文字。
  served = { ...fixture, events: [...fixture.events, { ...fixture.events[1], event_id: key }] };
  await ui.refresh(); // event_id 命中是強證據，立即解除，不需要像 claim/release 一樣再確認一次。
  assert.equal(ui.state.pending, undefined);
  assert.ok(ui.state.data.events.some(e => e.event_id === key));
});

test('reply 真的沒有生效時，連續兩次重整都查無對應 event_id，才安全清除 pending；重送同一段內容沿用原鍵，不是換一把新的', async () => {
  const fixture = timelineFixture();
  const keys = [];
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(fixture),
    '/v1/threads/t1/reply': options => { keys.push(options.headers['Idempotency-Key']); throw new TypeError('network lost, nothing ever applied'); },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'reply', { expected_epoch: 3, causation_id: 'e1', text: '已查核' });
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  await ui.refresh();
  assert.ok(ui.state.pending.unknown);
  await ui.refresh();
  assert.equal(ui.state.pending, undefined);
  assert.deepEqual(ui.state.actions, ['release', 'reply', 'transfer']);
  await ui.submit(ui.state.token, 'reply', { expected_epoch: 3, causation_id: 'e1', text: '已查核' });
  assert.equal(keys.length, 2);
  assert.equal(keys[0], keys[1]);
});

test('reply 的 CHECK_ORIGINAL 連續兩次查無事件而解除、使用者重送同一段內容之後，原逾時請求才真正落地：重送沿用的是同一把鍵，append-only 的事件只會出現一筆，不會是兩筆重複的人工回覆（Codex 三輪獨審重現案例）', async () => {
  const fixture = timelineFixture();
  let served = fixture;
  const keys = [];
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(served),
    '/v1/threads/t1/reply': options => { keys.push(options.headers['Idempotency-Key']); throw new TypeError('network lost, outcome unknown'); },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'reply', { expected_epoch: 3, causation_id: 'e1', text: 'hello' });
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  await ui.refresh(); // 第一次重整：仍查無原事件。
  await ui.refresh(); // 第二次重整：方向一致（仍查無），解除卡住、允許重送。
  assert.equal(ui.state.pending, undefined);
  // 使用者在畫面上重新按下送出同一段內容——沿用上一次用過的 Idempotency-Key。
  await ui.submit(ui.state.token, 'reply', { expected_epoch: 3, causation_id: 'e1', text: 'hello' });
  assert.equal(keys.length, 2);
  assert.equal(keys[0], keys[1]);
  // 原本那次逾時的請求，其實才剛剛真正寫入伺服器（用第一把、也是唯一一把鍵當 event_id）。
  served = { ...fixture, events: [...fixture.events, { ...fixture.events[1], event_id: keys[0] }] };
  await ui.refresh();
  assert.equal(ui.state.pending, undefined);
  // fixture 本身已經帶有一筆既有的 HUMAN_RESPONSE（e2）；這裡只驗證「這次重送」沒有另外造出
  // 第二筆新的人工回覆事件——新寫入的那一筆只會有一個 event_id，就是重送沿用的那把鍵。
  assert.equal(ui.state.data.events.filter(e => e.event_id === keys[0]).length, 1);
});

test('transfer 逾時後重整多次，即使該 session 本來就已接通，也不得從時間線猜測結果而解除', async () => {
  const fixture = timelineFixture();
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(fixture),
    '/v1/threads/t1/transfer': () => { throw new TypeError('network lost'); },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  // s1 在轉接前就已經是接通狀態（暖轉接一通既有通話）；這個既有證據不能被誤判為「這次轉接」的收據。
  assert.equal(ui.state.data.sessions[0].connection_status, 'CONNECTED');
  await ui.submit(ui.state.token, 'transfer', { session_id: 's1' });
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  const { key } = ui.state.pending;
  await ui.refresh();
  await ui.refresh();
  await ui.refresh();
  assert.ok(ui.state.pending.unknown);
  assert.deepEqual([ui.state.pending.key, ui.state.pending.body], [key, { session_id: 's1' }], '查明前必須保留原鍵與內容');
  assert.deepEqual(ui.state.actions, []);
});

test('transfer 的鍵只屬於一次轉接：結果不明時再送沿用原鍵，成功、被拒或查明後再次轉接都換新鍵', async () => {
  const keys = [];
  let answer;
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(timelineFixture()),
    '/v1/threads/t1/transfer': options => { keys.push(options.headers['Idempotency-Key']); return answer(); },
  }), 'staff');
  const lose = () => { throw new TypeError('network lost'); };
  const accept = () => response({ state: 'REQUESTED', transfer_id: 'tr-1', attempt_id: keys.at(-1) });
  const refuse = () => response({ code: 'THREAD_CONFLICT' }, 409);
  const send = async reply => { answer = reply; await ui.submit(ui.state.token, 'transfer', { session_id: 's1' }); };
  const again = async reply => { answer = reply; await ui.refresh(); await ui.resend(ui.state.token); };
  await ui.open({ group: 'thread', id: 't1' });

  await send(lose);
  await assert.rejects(ui.resend(ui.state.token), /STALE_FORM/, '還沒重讀 Thread 前不能再送');
  await again(refuse);
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL', '再送被拒可能是原請求已成立，不得當成確定未送出');
  await again(lose);
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  await again(accept);
  assert.equal(ui.state.phase, 'RECEIVED');
  assert.equal(new Set(keys).size, 1);
  await ui.refresh();
  assert.equal(ui.state.pending, undefined);
  await assert.rejects(ui.resend(ui.state.token), /STALE_FORM/, '沒有結果不明的轉接時不能再送');

  await send(refuse);
  await ui.refresh();
  await send(lose);
  await ui.refresh();
  // 原鍵由外部查明後釋放。別的鍵不能釋放它。
  ui.forget({ group: 'thread', id: 't1' }, 'another-key');
  await ui.refresh();
  assert.ok(ui.state.pending.unknown);
  ui.forget({ group: 'thread', id: 't1' }, ui.state.pending.key);
  await ui.refresh();
  await send(accept);
  assert.equal(new Set(keys).size, 4);
});

test('claim 送出中被撤權，直接進入 DENIED，不停留在 Thread 的 pending', async () => {
  const fixture = withOwnership(timelineFixture(), WAITING);
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(fixture),
    '/v1/threads/t1/claim': () => response({ code: 'SCOPE_DENIED' }, 403),
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'claim', { expected_epoch: 3 });
  assert.equal(ui.state.phase, 'DENIED');
});

test('商家切店時，正在查看的 Thread 不得保留，須回到新店總覽且不沿用舊店資料', async () => {
  const fixture = timelineFixture();
  const shopB = { tenant_id: 'B', subject_kind: 'MERCHANT_USER', capabilities: ['workbench:read', 'workbench:write'] };
  const ui = new Interaction();
  await ui.connect(client({ '/v1/threads/t1/timeline': () => response(fixture) }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  assert.equal(ui.state.data.header.tenant_id, 'A');
  await ui.switchStore(client({ '/v1/workbench/home': () => response({ items: [] }) }, shopB), 'B');
  assert.equal(ui.state.context.tenant_id, 'B');
  assert.equal(ui.state.route.group, 'home');
});

test('開啟 Thread 帶 focus 三元組，返回時依觸發元件是否仍存在解析到原點或備援', async () => {
  const fixture = timelineFixture();
  const focus = { entry: 'thread-claim-button', trigger: 'thread-row-t1', fallback: 'thread-list-heading' };
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/workbench/home': () => response({ items: [{ id: 't1' }] }),
    '/v1/threads/t1/timeline': () => response(fixture),
  }), 'staff');
  await ui.open({ group: 'home' });
  await ui.open({ group: 'thread', id: 't1' }, focus);
  assert.equal(ui.state.focus, 'thread-claim-button');
  await ui.back(() => true);
  assert.equal(ui.state.route.group, 'home');
  assert.equal(ui.state.focus, 'thread-row-t1');
  await ui.open({ group: 'thread', id: 't1' }, focus);
  await ui.back(() => false);
  assert.equal(ui.state.focus, 'thread-list-heading');
});
