// 工作台瀏覽器測試用的本機伺服器。只監聽 127.0.0.1，只提供 clients/full_v1 的原始檔與合成的
// /v1 回應。沒有真實帳號、個資、資料庫或外部渠道。
//
// 回應欄位對照正式來源，不自創：
// - timeline：services/conversations/timeline_projection.py 的 project_workbench_timeline()。
//   tests/full_v1_interaction/test_client.py 以正式投影逐層比對這裡的鍵，欄位漂移時 pytest 會失敗。
// - claim／release／reply／transfer 與三個 -evidence 查核：
//   services/application/threads.py 的 ThreadRuntime.workbench() 與 reply()。
// - context 與錯誤格式：services/application/http.py。
// - work status、take-over、return-to-ai：services/workbench/service.py、services/execution/engine.py。
// api.spec.mjs 的 SHAPE-01 以同一組動作逐項比對正式 API 的狀態碼、標頭與欄位，不一致時失敗。
import { randomUUID } from 'node:crypto';
import { createServer } from 'node:http';
import { readFileSync, readdirSync } from 'node:fs';

const CLIENT_DIR = new URL('../../clients/full_v1/', import.meta.url);
const TYPES = { html: 'text/html; charset=utf-8', mjs: 'text/javascript; charset=utf-8' };
export const clientFiles = readdirSync(CLIENT_DIR).filter(name => /\.(html|mjs)$/.test(name)).sort();
export const clientFile = name => readFileSync(new URL(name, CLIENT_DIR));

const uid = n => `7c9e6679-7425-40de-944b-${String(n).padStart(12, '0')}`;
export const TENANT = uid(1);
const ref = n => ({ tenant_id: TENANT, id: uid(n) });
export const ID = {
  tenant: TENANT, thread: uid(4), case: uid(2), voiceCase: uid(5), work: uid(73), task: uid(74), staff: uid(53), ai: uid(52),
  traveler: uid(51), attempt: uid(901), text: uid(31), voice: uid(33), inbound: uid(41), transcript: uid(42),
  aiReply: uid(43), humanReply: uid(45), delivery: uid(46), receipt: uid(48),
};
const AT = '2026-12-20T11:00:00Z';
const LATER = '2026-12-20T12:00:00Z';

// BusinessOperationKey（specs/domain/common/identifiers.schema.json）上限 200 字元，樣式允許整段沒有
// 斷行機會。長值案例用滿上限；provider 端識別碼沒有長度上限，取 160 字元。
export const LONG = {
  business_key: 'booking:create:' + 'SUPPLIER_CONFIRMATION_'.repeat(9).slice(0, 185),
  external_ref: 'msg_' + '9f86d081884c7d659a2feaa0c55ad015'.repeat(5).slice(0, 156),
  transfer_id: 'CA' + 'f2ca1bb6c7e907d06dafe4687e579fce'.repeat(5).slice(0, 158),
};

export const AUDIO_STATUSES = ['CONSENT_REQUIRED', 'NOT_RECORDED', 'REDACTED', 'EXPIRED', 'METADATA_ONLY',
  'DENIED', 'UNAVAILABLE', 'UNKNOWN'];
const blocked = access_status => ({ playable: false, audio_ref: null, access_status });

// 語音會話屬於同一 Thread 的另一案。真人接手的案件不能再由原通話提出轉接（正式 API 回 409），
// 只有仍由 AI 負責的案件可以。
const caseOf = channel_type => ({ tenant_id: TENANT, id: channel_type === 'VOICE' ? ID.voiceCase : ID.case });

function session(id, channel_type, overrides = {}) {
  return {
    session_id: id, conversation_id: uid(channel_type === 'VOICE' ? 13 : 11), channel_type,
    account: ref(channel_type === 'VOICE' ? 23 : 21), provider_session_ref: `sess-${channel_type.toLowerCase()}`,
    case: caseOf(channel_type), consent: null, raw_status: 'ACTIVE', connection_status: 'UNKNOWN',
    connected_confirmed: false, connected_evidence_ref: null, provider_result_ref: null, connected_at: null,
    ...(channel_type === 'VOICE' ? { audio: blocked('CONSENT_REQUIRED') } : {}), ...overrides,
  };
}

function event(event_id, event_type, sequence, overrides = {}) {
  return {
    event_id, schema_version: '1.1', event_type, sequence, aggregate_version: sequence, channel_sequence: sequence,
    channel_type: 'LINE', conversation: ref(11), account: ref(21), session: { tenant_id: TENANT, id: ID.text },
    case: { tenant_id: TENANT, id: ID.case }, occurred_at: `2026-12-20T10:0${sequence % 10}:00Z`, received_at: AT,
    causation_id: null, correlation_id: uid(50), actor: { actor_kind: 'CUSTOMER', actor_id: ID.traveler },
    visibility: 'traveler_visible', retention: 'RETAINED', content_available: true, content_ref: ref(60 + sequence),
    content_hash: String(sequence % 10).repeat(64), producer: null, source_event_id: null, segment: null,
    delivery: null, delivery_summary: null, audio: null, evidence_links: [], identity_grant: null, consent: null,
    approval: null, owner_revision: null, owner_epoch: null, owner_epoch_status: 'UNKNOWN', proposal: null,
    proposal_revision: null, work: null, task: null, operation: null, business_key: null, request_hash: null,
    authorizes_execution: false, ...overrides,
  };
}

const summary = (status = 'UNKNOWN', confirmed = false) =>
  ({ status, confirmed, work_notification_verified: false, attempts: [] });

function humanReply(event_id, sequence, epoch) {
  return event(event_id, 'HUMAN_RESPONSE', sequence, { causation_id: ID.inbound,
    actor: { actor_kind: 'EMPLOYEE', actor_id: ID.staff, on_behalf_of_case_owner_revision: 1 },
    owner_revision: 1, owner_epoch: epoch, delivery_summary: summary() });
}

function transcript(event_id, sequence, access_status) {
  return event(event_id, 'TRANSCRIPT', sequence, { channel_type: 'VOICE', conversation: ref(13), account: ref(23),
    session: { tenant_id: TENANT, id: ID.voice }, case: caseOf('VOICE'), visibility: 'restricted', producer: 'voice-gw',
    source_event_id: `asr-${sequence}`, audio: blocked(access_status),
    segment: { schema_version: '1.0', tenant_id: TENANT, turn: ref(70), sequence: 1, start_ms: 0, end_ms: 1200,
      confidence: 0.91, language: 'zh-TW' } });
}

function events({ business_key, external_ref }, transcripts) {
  return [
    event(ID.inbound, 'INBOUND_MESSAGE', 1, { producer: 'line', source_event_id: 'line-1', identity_grant: ref(605) }),
    ...transcripts.map((status, i) => transcript(i ? uid(420 + i) : ID.transcript, 2, status)),
    event(ID.aiReply, 'AI_RESPONSE', 3, { causation_id: ID.inbound, owner_revision: 0, owner_epoch: 1,
      actor: { actor_kind: 'AI_AGENT', actor_id: ID.ai, on_behalf_of_case_owner_revision: 0 },
      proposal: ref(710), proposal_revision: 1, delivery_summary: summary(),
      evidence_links: [{ schema_version: '1.1', tenant_id: TENANT, evidence_ref: ref(88), payload_hash: 'b'.repeat(64),
        visibility: 'traveler_visible', authorizes_execution: false,
        source: { schema_version: '1.0', tenant_id: TENANT, source: ref(80), account: ref(21), scope: ref(81),
          external_ref: 'doc-80', source_revision: 'v1', observed_at: AT, purpose: 'POLICY', usage: 'ACTIVE' } }] }),
    { ...humanReply(ID.humanReply, 5, 1), approval: ref(720), delivery_summary: summary('ACCEPTED') },
    event(ID.delivery, 'DELIVERY', 6, { causation_id: ID.humanReply, producer: 'line', source_event_id: 'acc-1',
      actor: { actor_kind: 'CHANNEL_PRINCIPAL', actor_id: uid(54) },
      delivery: { schema_version: '1.0', tenant_id: TENANT, attempt: 1, status: 'ACCEPTED', external_ref } }),
    event(ID.receipt, 'TOOL_RECEIPT', 8, { causation_id: ID.aiReply, visibility: 'internal', producer: 'executor',
      source_event_id: 'exec-1', actor: { actor_kind: 'SYSTEM', actor_id: uid(55) }, owner_revision: 1, owner_epoch: 2,
      work: { tenant_id: TENANT, id: ID.work }, task: { tenant_id: TENANT, id: ID.task }, operation: 'book',
      business_key, request_hash: 'f'.repeat(64) }),
  ];
}

const problem = (status, code, detail, retryable = false) => ({ status, json: {
  type: `https://travel.example.invalid/problems/${code}`, title: code, status, detail, code, retryable } });
export const DENIED = problem(403, 'SCOPE_DENIED', '目前身分沒有此工作範圍');
export const UNAVAILABLE = problem(503, 'CHANNEL_UNAVAILABLE', '渠道暫時不可用，請先查核收據');
const CONFLICT = problem(409, 'THREAD_CONFLICT', '對話狀態或證據不符，請重新讀取');
const LEASE_CONFLICT = problem(409, 'VERSION_CONFLICT', '租約已變動，請重新讀取');
const INVALID = problem(400, 'INVALID_REQUEST', '對話命令欄位不符');
const NOT_FOUND = problem(404, 'RESOURCE_NOT_FOUND', '找不到資源或目前無權存取');
const ok = json => ({ status: 200, json });
// 正式 API 只接受小寫標準 UUID 作為冪等鍵。
const KEY = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;

// 每個案例各有一份獨立狀態。calls 記錄瀏覽器實際送達的請求，供案例核對寫入次數。
export class Scenario {
  constructor({ long = false, voiceAudio = ['CONSENT_REQUIRED', 'CONSENT_REQUIRED'], transcriptAudio = ['CONSENT_REQUIRED'] } = {}) {
    this.calls = [];
    this.revoked = false;
    this.faults = {};
    this.applied = [];
    this.takeovers = [];
    this.transfers = [];
    this.transferStatuses = ['REQUESTED', 'CONNECTED'];
    this.refs = long ? LONG : { business_key: `booking:create:${uid(75)}`, external_ref: 'msg-ext-1', transfer_id: 'pbx-transfer-1' };
    this.ownership = { state: 'HUMAN_QUEUED', owner: { tenant_id: TENANT, id: ID.ai }, owner_epoch: 2, expires_at: LATER,
      lease_active: true, human_connected: false, handoff_attempt: { tenant_id: TENANT, id: ID.attempt },
      accepted_evidence: null, connected_evidence: null, authorizes_execution: false };
    // 收件匣只有這次排隊的認領證據，與 api_server.py 的 claims() 相同。
    this.claimEpoch = this.ownership.owner_epoch;
    this.sessions = [session(ID.text, 'LINE'),
      ...voiceAudio.map((status, i) => session(i ? uid(330 + i) : ID.voice, 'VOICE', { audio: blocked(status) }))];
    this.events = events(this.refs, transcriptAudio);
  }

  // 下一次命中 action 時改變回應。apply=true 代表伺服器已生效，只有回應沒有正常送達。
  // cut=true 送出標頭後中斷本文：瀏覽器已收到回應標頭，網路層不會自行重送。
  // gate 為 Promise，解除前暫停回應，用來固定「讀取中」與「送出中」的時序。
  fault(action, options) { this.faults[action] = options; }

  posts(action) {
    return this.calls.filter(c => c.method === 'POST' && (action === undefined || c.action === action));
  }

  // 會改變狀態的寫入，不含唯讀查核。
  writes() { return this.posts().filter(c => !c.action.endsWith('-evidence')); }

  timeline() {
    const epoch = this.ownership.owner_epoch;
    const status = e => e.owner_epoch === null ? 'UNKNOWN' : e.owner_epoch < epoch ? 'STALE' : 'CURRENT';
    const work = { tenant_id: TENANT, id: ID.work };
    return {
      schema_version: '1.1', view_state: 'READY', has_omitted_items: false,
      header: {
        tenant_id: TENANT, thread: { tenant_id: TENANT, id: ID.thread }, revision: this.events.length,
        schema_version: '1.1', environment: 'MOCK',
        identity: { status: 'VERIFIED', verified: true, method: 'OTP', subject: { tenant_id: TENANT, id: ID.traveler },
          active_identity_grant: ref(605), authorizes_execution: false },
        ownership: this.ownership, cases: [caseOf('LINE'), caseOf('VOICE')], works: [work],
        active_case: { tenant_id: TENANT, id: ID.case }, active_case_status: 'KNOWN',
        active_work: work, active_work_status: 'KNOWN',
        source_of_truth: 'SERVER_EVENT_LOG', uses_browser_storage: false, authorizes_execution: false,
      },
      sessions: this.sessions,
      events: this.events.map(e => ({ ...e, owner_epoch_status: status(e) })),
      operations: [{ operation: 'book', business_key: this.refs.business_key, task_id: ID.task, work_id: ID.work,
        case_id: ID.case, request_hash: 'f'.repeat(64), transaction_status: 'UNKNOWN', authorizes_execution: false }],
      authorizes_execution: false, read_only: true,
    };
  }

  #read(action) {
    const timeline = this.timeline();
    if (action === 'timeline') return ok(timeline);
    if (action === 'audio') {
      return ok({ sessions: timeline.sessions.filter(s => s.audio).map(s => ({ session_id: s.session_id, audio: s.audio })) });
    }
    if (action === 'citations') {
      return ok({ citations: timeline.events.filter(e => e.evidence_links.length)
        .map(e => ({ event_id: e.event_id, links: e.evidence_links })) });
    }
    if (action === 'receipts') {
      return ok({ receipts: [...timeline.events.filter(e => ['TOOL_RECEIPT', 'DELIVERY'].includes(e.event_type)),
        { reply_event_id: ID.humanReply, event_type: 'Conversation.DeliveryAttemptRecorded', attempt_id: uid(970),
          status: 'ACCEPTED', received_at: AT }] });
    }
    return NOT_FOUND;
  }

  #lease(kind, body, key) {
    const lease = this.ownership;
    if (Object.keys(body).join() !== 'expected_epoch') return INVALID;
    if (body.expected_epoch !== lease.owner_epoch || this.applied.some(a => a.event_id === key)) return CONFLICT;
    if (kind === 'CLAIM') {
      if (body.expected_epoch !== this.claimEpoch) return DENIED;
      Object.assign(lease, { state: 'HUMAN_ACTIVE', owner: { tenant_id: TENANT, id: ID.staff }, human_connected: true,
        accepted_evidence: ref(902), connected_evidence: ref(903) });
    } else {
      if (lease.state !== 'HUMAN_ACTIVE') return CONFLICT;
      Object.assign(lease, { state: 'AI_RESUME_PENDING', human_connected: false });
    }
    lease.owner_epoch += 1;
    this.applied.push({ event_id: key, kind, attempt_id: lease.handoff_attempt.id, expected_epoch: body.expected_epoch,
      state: lease.state, resulting_epoch: lease.owner_epoch });
    return ok({ state: lease.state, owner_epoch: lease.owner_epoch });
  }

  #command(action, body, key) {
    if (['claim', 'release', 'reply', 'transfer'].includes(action) && !KEY.test(key)) return INVALID;
    if (action === 'claim' || action === 'release') return this.#lease(action === 'claim' ? 'CLAIM' : 'RETURN', body, key);
    if (action === 'reply') {
      if (Object.keys(body).sort().join() !== 'causation_id,expected_epoch,text' || !body.text.trim()) return INVALID;
      if (body.causation_id !== ID.inbound) return DENIED;
      if (this.ownership.state !== 'HUMAN_ACTIVE' || body.expected_epoch !== this.ownership.owner_epoch ||
          this.events.some(e => e.event_id === key)) return CONFLICT;
      this.events.push(humanReply(key, this.events.length + 3, body.expected_epoch));
      return ok({ event_id: key, status: 'QUEUED' });
    }
    if (action === 'transfer') {
      if (Object.keys(body).join() !== 'session_id') return INVALID;
      const voice = this.sessions.find(s => s.session_id === body.session_id && s.channel_type === 'VOICE');
      if (!voice) return DENIED;
      if (voice.raw_status !== 'ACTIVE' || this.transfers.some(t => t.attempt_id === key)) return CONFLICT;
      Object.assign(voice, { raw_status: 'TRANSFERRING', connection_status: 'TRANSFERRING' });
      this.transfers.push({ attempt_id: key, session_id: voice.session_id, case_id: voice.case.id });
      return ok({ state: 'REQUESTED', transfer_id: this.refs.transfer_id, attempt_id: key });
    }
    if (action === 'lease-evidence') {
      const hit = this.applied.find(a => ['event_id', 'kind', 'attempt_id', 'expected_epoch'].every(k => a[k] === body[k]));
      return ok({ verified: !!hit, state: hit?.state ?? null, resulting_epoch: hit?.resulting_epoch ?? null });
    }
    if (action === 'takeover-evidence') {
      const fields = ['attempt_id', 'case_id', 'owner_epoch', 'work_id'];
      if (Object.keys(body).sort().join() !== fields.join()) return INVALID;
      return ok({ verified: this.takeovers.some(t => fields.every(k => t[k] === body[k])) });
    }
    if (action === 'transfer-evidence') {
      const fields = ['attempt_id', 'case_id', 'session_id'];
      if (Object.keys(body).sort().join() !== fields.join()) return INVALID;
      if (!this.transfers.some(t => fields.every(k => t[k] === body[k]))) {
        return ok({ status: null, connected: false, connected_at: null });
      }
      const status = this.transferStatuses.length > 1 ? this.transferStatuses.shift() : this.transferStatuses[0];
      const connected = status === 'CONNECTED';
      // 接通後原 AI 通話結束，接通證據留在會話上，不代表目前仍在通話。
      if (connected) {
        Object.assign(this.sessions.find(s => s.session_id === body.session_id), { raw_status: 'CLOSED', connection_status: 'CLOSED', connected_at: AT,
          connected_evidence_ref: { tenant_id: TENANT, id: body.attempt_id }, provider_result_ref: 'pbx-bridge-1' });
      }
      return ok({ status, connected, connected_at: connected ? AT : null });
    }
    return NOT_FOUND;
  }

  #work(action, body) {
    if (action === 'status') {
      return ok({ work_id: ID.work, status: 'RUNNING', channels: {}, waiting_input: null, waiting_decision: null,
        waiting_external: null, partial_summary: null, failure: null, cancellation: null, completion_record: null,
        completion_evidence: [], attempts: {}, escalations: [] });
    }
    const lease = this.ownership;
    const expected = { thread_id: ID.thread, attempt_id: lease.handoff_attempt?.id, owner_epoch: lease.owner_epoch };
    if (body.case_id !== ID.case) return DENIED;
    if (Object.keys(expected).some(k => body.expected_lease?.[k] !== expected[k])) return LEASE_CONFLICT;
    if (action === 'take-over' && lease.state === 'HUMAN_ACTIVE' &&
        !this.takeovers.some(t => t.owner_epoch === lease.owner_epoch)) {
      this.takeovers.push({ case_id: ID.case, work_id: ID.work, attempt_id: expected.attempt_id, owner_epoch: lease.owner_epoch });
      return ok({ owner_revision: 2, scopes: ['REPLY', 'EXECUTION'], cancelled: [], reconcile: [],
        work: { tenant_id: TENANT, id: ID.work, case_id: caseOf('LINE'), work_type: 'BOOKING', objective: '合成行程',
          completion_contract_version: 'v1', completion_conditions: {}, principal: {}, status: 'RUNNING', revision: 1,
          created_at: AT, updated_at: AT } });
    }
    if (action === 'return-to-ai' && lease.state === 'AI_RESUME_PENDING' && body.ai_proposal) {
      Object.assign(lease, { state: 'AI_ACTIVE', owner: { tenant_id: TENANT, id: ID.ai }, owner_epoch: lease.owner_epoch + 1,
        handoff_attempt: null, accepted_evidence: null, connected_evidence: null });
      const source = { price: 1800 };
      return ok({ owner_revision: 3, owner_epoch: lease.owner_epoch,
        reads: { updates: ref(980), sources: ref(981), authorization: ref(982), work: ref(983), receipts: ref(984) },
        snapshot: { updates: this.events.map(e => [e.event_id, e.sequence, e.event_type, e.content_hash]),
          grants: [[uid(605), 1, LATER, 1, 'VERIFIED']], work: [{ id: ID.work, revision: 1, status: 'RUNNING' }],
          work_events: { [ID.work]: 1 }, authorization: [[uid(985), null]], revocations: null, tasks: null, receipts: null },
        merged: { ...source, ...body.ai_proposal }, conflicts: [], reread_required: true, human_current: source });
    }
    return LEASE_CONFLICT;
  }

  respond(method, path, key, body) {
    if (this.revoked) return DENIED;
    if (method === 'GET' && path === '/v1/context') {
      return ok({ tenant_id: TENANT, subject_kind: 'MERCHANT_USER', actor_id: ID.staff,
        capabilities: ['threads:internal', 'threads:pii', 'threads:restricted', 'threads:transcript', 'workbench:read', 'workbench:write'] });
    }
    const [, group, id, action] = path.match(/^\/v1\/(threads|workbench\/works)\/([^/]+)\/([^/]+)$/) ?? [];
    if (group === 'threads' && id === ID.thread) {
      return method === 'GET' ? this.#read(action) : this.#command(action, body, key);
    }
    if (group === 'workbench/works' && id === ID.work && (method === 'GET') === (action === 'status')) return this.#work(action, body);
    return NOT_FOUND;
  }

  async handle(method, path, key, body) {
    const action = path.split('/').at(-1);
    this.calls.push({ method, path, action, key, body });
    const fault = this.faults[action];
    if (fault) {
      delete this.faults[action];
      if (fault.apply) this.respond(method, path, key, body);
      await fault.gate;
      if (fault.cut) return { cut: true };
      if (fault.response) return fault.response;
    }
    return this.respond(method, path, key, body);
  }
}

// 監聽位址固定為 127.0.0.1，埠由系統配發，每個案例各起一份。
export async function startServer(scenario) {
  const server = createServer(async (request, response) => {
    const { pathname } = new URL(request.url, 'http://127.0.0.1');
    response.setHeader('Cache-Control', 'no-store');
    if (!pathname.startsWith('/v1/')) {
      const name = pathname.slice(1);
      if (request.method !== 'GET' || !clientFiles.includes(name)) return response.writeHead(404).end();
      return response.writeHead(200, { 'Content-Type': TYPES[name.split('.').at(-1)] }).end(clientFile(name));
    }
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    const body = chunks.length ? JSON.parse(Buffer.concat(chunks)) : undefined;
    const result = await scenario.handle(request.method, pathname, request.headers['idempotency-key'], body);
    // 不重用連線，避免瀏覽器把閒置連線中斷當成可自行重送的請求。
    response.setHeader('Connection', 'close');
    const trace = randomUUID();
    response.setHeader('X-Trace-Id', trace);
    response.setHeader('Content-Type', result.status >= 400 ? 'application/problem+json' : 'application/json');
    if (result.cut) {
      response.writeHead(200, { 'Content-Length': 4096 });
      return response.write('{', () => response.destroy());
    }
    const json = result.status >= 400 ? { ...result.json, trace_id: trace } : result.json;
    response.writeHead(result.status).end(JSON.stringify(json));
  });
  await new Promise((resolve, reject) => server.once('error', reject).listen(0, '127.0.0.1', resolve));
  const { address, port } = server.address();
  return {
    address, url: `http://127.0.0.1:${port}`,
    close: () => new Promise(resolve => { server.close(resolve); server.closeAllConnections(); }),
  };
}
