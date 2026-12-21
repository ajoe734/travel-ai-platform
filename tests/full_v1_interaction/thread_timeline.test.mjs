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
