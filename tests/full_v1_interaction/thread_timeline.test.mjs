// FV1-INTERACTION-TIMELINE：工作台 Thread 時間線用戶端接線。
// 伺服器端 project_workbench_timeline（services/conversations/timeline_projection.py）與
// /v1/threads/{id}/{action}（services/application/threads.py）已由 FV1-INTEGRATE-THREAD 交付；
// 本檔只驗證 clients/full_v1 的 `thread` group 是否忠實轉發讀寫，不重算投影或存取層級，
// 也不另建第二份 conversation state（AI_COLLABORATION_GUIDE 禁止事項）。
import test from 'node:test';
import assert from 'node:assert/strict';
import { application } from '../../clients/full_v1/application.mjs';
import { Interaction } from '../../clients/full_v1/interaction.mjs';

const merchantWrite = { tenant_id: 'A', subject_kind: 'MERCHANT_USER', capabilities: ['workbench:read', 'workbench:write'] };
const merchantReadOnly = { tenant_id: 'A', subject_kind: 'MERCHANT_USER', capabilities: ['workbench:read'] };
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
        causation_id: null, correlation_id: 'corr-1', actor: { tenant_id: 'A', id: 'traveler-1', actor_kind: 'CUSTOMER' },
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
        causation_id: 'e1', correlation_id: 'corr-1', actor: { tenant_id: 'A', id: 'staff-1', actor_kind: 'EMPLOYEE' },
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
  assert.deepEqual(ui.state.actions, ['claim', 'release', 'reply', 'transfer']);
  assert.equal(ui.state.version, '5');
  // 無 localStorage／另一份 state：資料直接是伺服器投影本身，不是前端另外重算的摘要。
  assert.equal(ui.state.data.header.source_of_truth, 'SERVER_EVENT_LOG');
  assert.equal(ui.state.data.header.uses_browser_storage, false);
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
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(timelineFixture()),
    '/v1/threads/t1/claim': record('claim'),
    '/v1/threads/t1/release': record('release'),
    '/v1/threads/t1/reply': record('reply'),
    '/v1/threads/t1/transfer': record('transfer'),
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });

  for (const [action, body] of [
    ['claim', { expected_epoch: 3 }],
    ['release', { expected_epoch: 3 }],
    ['reply', { expected_epoch: 3, causation_id: 'e1', text: '已為您查核保留' }],
    ['transfer', { session_id: 's1' }],
  ]) {
    await ui.submit(ui.state.token, action, body);
    const call = sent.at(-1);
    assert.equal(call.action, action);
    assert.deepEqual(call.body, body);
    assert.match(call.headers['Idempotency-Key'], /^[0-9a-f-]{36}$/);
    await ui.refresh();
  }
  assert.deepEqual(sent.map(c => c.action), ['claim', 'release', 'reply', 'transfer']);
  // 四次呼叫的 Idempotency-Key 互不相同；claim/release/reply 在伺服器另需同鍵去重。
  assert.equal(new Set(sent.map(c => c.headers['Idempotency-Key'])).size, 4);
});

test('expected_epoch 必須是正整數，非法欄位在送出前即被拒絕、不觸發網路請求', async () => {
  const sent = [];
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(timelineFixture()),
    '/v1/threads/t1/claim': options => { sent.push(options); return response({ accepted: true }); },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  const { token } = ui.state;
  for (const body of [{ expected_epoch: '3' }, { expected_epoch: 0 }, { expected_epoch: 1.5 }, {}]) {
    await assert.rejects(ui.submit(token, 'claim', body));
  }
  await assert.rejects(ui.submit(token, 'reply', { expected_epoch: 3, causation_id: 'e1' }));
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
  assert.equal(humanReply.actor.id, 'staff-1');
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
    actor: { tenant_id: 'A', id: 'staff-9', actor_kind: 'EMPLOYEE' } };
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
  let served = withOwnership({
    ...timelineFixture(),
    events: [{ event_id: 'ai-1', event_type: 'AI_RESPONSE', owner_epoch: 2,
      actor: { tenant_id: 'A', id: 'ai-1', actor_kind: 'AI_AGENT' },
      delivery_summary: { status: 'QUEUED', confirmed: false, work_notification_verified: false, attempts: [] } }],
    sessions: [
      timelineFixture().sessions[0],
      { session_id: 's2', conversation_id: 'c2', channel_type: 'VOICE', account: { tenant_id: 'A', id: 'acct-1' },
        provider_session_ref: 'ref-2', case: { tenant_id: 'A', id: 'case-1' }, consent: null,
        raw_status: 'ACTIVE', connection_status: 'UNKNOWN', connected_confirmed: false,
        connected_evidence_ref: null, provider_result_ref: null, connected_at: null,
        audio: { playable: false, audio_ref: null, access_status: 'CONSENT_REQUIRED' } },
    ],
  }, { state: 'AI_ACTIVE', owner: { tenant_id: 'A', id: 'ai-1' }, owner_epoch: 2, human_connected: false,
    handoff_attempt: null, accepted_evidence: null, connected_evidence: null });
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
      const key = options.headers['Idempotency-Key'];
      served = withOwnership({ ...served, events: [...served.events, { event_id: key, event_type: 'HUMAN_RESPONSE',
        owner_epoch: 3, actor: { tenant_id: 'A', id: 'staff-1', actor_kind: 'EMPLOYEE' },
        delivery_summary: { status: 'QUEUED', confirmed: false, work_notification_verified: false, attempts: [] } }] },
        served.header.ownership);
      return response({ event_id: key, status: 'QUEUED' });
    },
    '/v1/threads/t1/transfer': () => response({ state: 'REQUESTED', transfer_id: 'tr-1' }),
    '/v1/threads/t1/release': () => {
      served = withOwnership(served, { state: 'AI_RESUME_PENDING', owner_epoch: 4, human_connected: false });
      return response({ state: 'AI_RESUME_PENDING', owner_epoch: 4 });
    },
    '/v1/workbench/works/w1/return-to-ai': () => {
      served = withOwnership(served, { state: 'AI_ACTIVE', owner: { tenant_id: 'A', id: 'ai-2' },
        owner_epoch: 5, human_connected: false });
      return response({ owner_epoch: 5 });
    },
  }), 'staff');

  await ui.open({ group: 'thread', id: 't1' });
  assert.equal(ui.state.data.header.ownership.state, 'AI_ACTIVE');
  await ui.submit(ui.state.token, 'claim', { expected_epoch: 2 });
  await ui.open({ group: 'work', id: 'w1' });
  assert.deepEqual(ui.state.actions.slice().sort(), ['return-to-ai', 'take-over']);
  await ui.submit(ui.state.token, 'take-over', { case_id: 'case-1', reason: 'inbox' });
  await ui.open({ group: 'thread', id: 't1' });
  assert.equal(ui.state.data.header.ownership.state, 'HUMAN_ACTIVE');
  await ui.submit(ui.state.token, 'reply', { expected_epoch: 3, causation_id: 'e1', text: '已為您查核保留' });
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
  assert.equal(humanReply.actor.id, 'staff-1');
  await ui.submit(ui.state.token, 'release', { expected_epoch: 3 });
  await ui.open({ group: 'work', id: 'w1' });
  await ui.submit(ui.state.token, 'return-to-ai', { case_id: 'case-1', ai_proposal: {} });
  await ui.open({ group: 'thread', id: 't1' });
  assert.equal(ui.state.data.header.ownership.state, 'AI_ACTIVE');
  assert.equal(ui.state.data.header.ownership.owner_epoch, 5);
  assert.equal(ui.state.data.header.ownership.human_connected, false);
});

test('claim 的 POST 已生效但回應遺失：refresh 核對 owner_epoch 與租約狀態後解除卡住的 pending，不假裝已知結果', async () => {
  let served = withOwnership(timelineFixture(),
    { state: 'AI_ACTIVE', owner: { tenant_id: 'A', id: 'ai-1' }, owner_epoch: 1, human_connected: false,
      handoff_attempt: null, accepted_evidence: null, connected_evidence: null });
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(served),
    '/v1/threads/t1/claim': () => {
      served = withOwnership(served, { state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' },
        owner_epoch: 2, human_connected: true });
      throw new TypeError('network lost after the server already committed the claim');
    },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'claim', { expected_epoch: 1 });
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  assert.deepEqual(ui.state.actions, []);
  await ui.refresh();
  assert.equal(ui.state.data.header.ownership.state, 'HUMAN_ACTIVE');
  assert.equal(ui.state.data.header.ownership.owner_epoch, 2);
  assert.equal(ui.state.pending, undefined);
  assert.deepEqual(ui.state.actions, ['claim', 'release', 'reply', 'transfer']);
});

test('claim 確定未套用（owner_epoch 與租約狀態都未變）：refresh 核對後安全清除 pending，允許換新 key 重送', async () => {
  const served = withOwnership(timelineFixture(),
    { state: 'HUMAN_REQUESTED', owner: { tenant_id: 'A', id: 'ai-1' }, owner_epoch: 1, human_connected: false,
      handoff_attempt: { tenant_id: 'A', id: 'attempt-1' }, accepted_evidence: null, connected_evidence: null });
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(served),
    '/v1/threads/t1/claim': () => { throw new TypeError('network lost before anything applied'); },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'claim', { expected_epoch: 1 });
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  await ui.refresh();
  assert.equal(ui.state.pending, undefined);
  assert.deepEqual(ui.state.actions, ['claim', 'release', 'reply', 'transfer']);
});

test('release 的 POST 已生效但回應遺失：refresh 核對 owner_epoch 與租約狀態後解除卡住的 pending', async () => {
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
  assert.equal(ui.state.data.header.ownership.state, 'AI_RESUME_PENDING');
  assert.equal(ui.state.data.header.ownership.owner_epoch, 4);
  assert.equal(ui.state.pending, undefined);
  assert.deepEqual(ui.state.actions, ['claim', 'release', 'reply', 'transfer']);
});

test('release 確定未套用（owner_epoch 與租約狀態都未變）：refresh 核對後安全清除 pending，允許換新 key 重送', async () => {
  const served = withOwnership(timelineFixture(),
    { state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' }, owner_epoch: 3, human_connected: true });
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(served),
    '/v1/threads/t1/release': () => { throw new TypeError('network lost before anything applied'); },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'release', { expected_epoch: 3 });
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  await ui.refresh();
  assert.equal(ui.state.pending, undefined);
  assert.deepEqual(ui.state.actions, ['claim', 'release', 'reply', 'transfer']);
});

test('reply 的 POST 已生效但回應遺失：refresh 比對 event_id 是否等於原 Idempotency-Key（即伺服器收據）解除 pending', async () => {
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

test('reply 真的沒有生效時，refresh 查無對應 event_id，安全清除 pending 可換新 key 重送', async () => {
  const fixture = timelineFixture();
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(fixture),
    '/v1/threads/t1/reply': () => { throw new TypeError('network lost, nothing ever applied'); },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'reply', { expected_epoch: 3, causation_id: 'e1', text: '已查核' });
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  await ui.refresh();
  assert.equal(ui.state.pending, undefined);
  assert.deepEqual(ui.state.actions, ['claim', 'release', 'reply', 'transfer']);
});

test('transfer 沒有可查核的收據：未確認前維持卡住，不得只靠猜測解除（已知缺口，見 timeline.md）', async () => {
  const fixture = timelineFixture();
  const ui = new Interaction();
  await ui.connect(client({
    '/v1/threads/t1/timeline': () => response(fixture),
    '/v1/threads/t1/transfer': () => { throw new TypeError('network lost'); },
  }), 'staff');
  await ui.open({ group: 'thread', id: 't1' });
  await ui.submit(ui.state.token, 'transfer', { session_id: 's1' });
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  await ui.refresh();
  assert.ok(ui.state.pending.unknown);
  assert.deepEqual(ui.state.actions, []);
});

test('claim 送出中被撤權，直接進入 DENIED，不停留在 Thread 的 pending', async () => {
  const fixture = timelineFixture();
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
