/* Demo-only stand-in backend for the workbench page. Copied from tests/workbench_frontend_test.cjs (FakeWorkbenchServer),
   a plain-JS mirror of services/workbench/service.py's state machine. Not the real backend: no data leaves the browser. */
(function () {
const TENANT_ID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
const CHANNEL_DISPLAY = { NEW: 'not_started', VALIDATING: 'not_started', READY: 'not_started', EXECUTING: 'pending', WAITING: 'pending', UNKNOWN: 'pending', DONE: 'live', FAILED: 'rejected', CANCELLED: 'cancelled' };

function sortedKeysJson(obj) {
  // Stand-in canonicalization: good enough for a deterministic test hash,
  // not a claim of cross-language SD §3.2 compliance (that is
  // services/workbench/canonical_json.py's job on the real backend).
  return JSON.stringify(obj, Object.keys(obj).sort());
}

class FakeWorkbenchServer {
  constructor() {
    this.works = new Map();
    this.decisions = new Map();
    this.drafts = new Map();
    this.tasks = new Map(); // work_id -> { group: {...}, children: [{channel, status}] }
    this.seq = 0;
  }

  _id() { return 'id-' + (++this.seq); }

  propose(tenantId, caseId, actor, fields) {
    if (fields.capacity < 1 || fields.capacity > 8) throw httpError(422, 'INVALID_SERVICE_REVISION_FIELD', 'capacity out of range');
    if (fields.duration_minutes < 15 || fields.duration_minutes > 300) throw httpError(422, 'INVALID_SERVICE_REVISION_FIELD', 'duration out of range');
    if (Number(fields.price.amount_minor_units) < 1) throw httpError(422, 'INVALID_SERVICE_REVISION_FIELD', 'price must be positive');
    const workId = this._id();
    const work = { tenant_id: tenantId, id: workId, case_id: caseId, objective: '核准並發布服務改版：' + fields.name, status: 'WAITING_INPUT', missing_fields: ['asset_ref', 'rights_confirmed'] };
    this.works.set(workId, work);
    this.drafts.set(workId, fields);
    return work;
  }

  submitInput(tenantId, workId, body) {
    const draft = this.drafts.get(workId);
    if (body.asset_ref) { draft.asset_ref = body.asset_ref; draft.rights_confirmed = !!body.rights_confirmed; delete draft.asset_waived; }
    else if (body.asset_waived) { draft.asset_waived = true; delete draft.asset_ref; delete draft.rights_confirmed; }
    else if (body.rights_confirmed) { draft.rights_confirmed = true; }
    const work = this.works.get(workId);
    if (!draft.asset_ref && !draft.asset_waived) work.missing_fields = ['asset_ref', 'rights_confirmed'];
    else if (draft.asset_ref && !draft.rights_confirmed) work.missing_fields = ['rights_confirmed'];
    else work.missing_fields = [];
    return work;
  }

  requestDecision(tenantId, workId, body) {
    const draft = this.drafts.get(workId);
    const work = this.works.get(workId);
    if (work.missing_fields.length) throw httpError(422, 'MISSING_REQUIRED_INPUT', 'still missing input');
    if (!body || !body.expires_at) throw httpError(422, 'INVALID_SERVICE_REVISION_FIELD', 'expires_at is required per specs/workbench/api-contract.md');
    const decisionId = this._id();
    const payloadHash = 'hash-' + sortedKeysJson(draft).length + '-' + draft.content.length;
    const decision = {
      tenant_id: tenantId, id: decisionId, work_id: workId, status: 'PENDING', revision: 1,
      options: [{ option_id: 'approve', description: '核准並發布' }, { option_id: 'defer', description: '先不核准' }],
      display_payload: draft, payload_hash: payloadHash,
    };
    this.decisions.set(decisionId, decision);
    work.status = 'WAITING_DECISION';
    work.decision_id = decisionId;
    return { work, decision };
  }

  submitDecision(tenantId, decisionId, body) {
    const decision = this.decisions.get(decisionId);
    if (!decision) throw httpError(404, 'WORK_NOT_FOUND', 'no such decision');
    if (decision.status !== 'PENDING') throw httpError(409, 'DECISION_NOT_PENDING', 'already decided');
    if (decision.revision !== body.if_match_revision || decision.payload_hash !== body.if_match_payload_hash) {
      throw httpError(409, 'AUTHORIZATION_STALE', 'stale decision content');
    }
    decision.status = body.selected_option_id === 'approve' ? 'APPROVED' : 'REJECTED';
    const work = this.works.get(decision.work_id);
    if (decision.status === 'APPROVED') {
      work.status = 'RUNNING';
      this.tasks.set(work.id, { group: { status: 'EXECUTING' }, children: decision.display_payload.channels.map((c) => ({ channel: c, status: 'NEW' })) });
    } else {
      work.status = 'CANCELLED';
      work.cancellation_reason = '商家不核准此次改版';
    }
    return work;
  }

  // -- test-only: never reached through the frontend's fetch() calls -----
  advanceExecution(workId) {
    const entry = this.tasks.get(workId);
    if (!entry) return;
    for (const child of entry.children) {
      if (child.status === 'NEW') { child.status = 'WAITING'; continue; }
      if (child.status === 'WAITING' && child._review === 'LIVE_VERIFIED') { child.status = 'DONE'; continue; }
      if (child.status === 'WAITING' && child._review === 'REJECTED') { child.status = 'FAILED'; continue; }
      if (child.status === 'WAITING' && child._review === 'LOST') { child.status = 'UNKNOWN'; continue; }
      if (child.status === 'UNKNOWN' && child._review === 'LIVE_VERIFIED') { child.status = 'DONE'; continue; }
      if (child.status === 'UNKNOWN' && child._review === 'REJECTED') { child.status = 'FAILED'; continue; }
    }
    const work = this.works.get(workId);
    const statuses = entry.children.map((c) => c.status);
    if (statuses.every((s) => s === 'DONE')) { work.status = 'COMPLETED'; work.completed_at = 'TEST-COMPLETED-AT-2026-11-27T02:00:00Z'; }
    else if (statuses.some((s) => s === 'FAILED') && statuses.some((s) => s === 'DONE')) work.status = 'PARTIAL';
    else if (statuses.some((s) => s === 'WAITING' || s === 'UNKNOWN')) {
      work.status = 'WAITING_EXTERNAL';
      work.waiting_reason = statuses.some((s) => s === 'UNKNOWN') ? 'RESULT_UNKNOWN' : 'KNOWN_PENDING';
    }
  }

  simulateReview(workId, channel, outcome) {
    const entry = this.tasks.get(workId);
    const child = entry.children.find((c) => c.channel === channel);
    child._review = outcome;
  }

  workStatus(workId) {
    const work = this.works.get(workId);
    const entry = this.tasks.get(workId) || { children: [] };
    const channels = {};
    for (const child of entry.children) channels[child.channel] = CHANNEL_DISPLAY[child.status];
    return { status: work.status, channels, partial_summary: work.status === 'PARTIAL' ? {
      completed_items: entry.children.filter((c) => c.status === 'DONE').map((c) => c.channel),
      incomplete_items: entry.children.filter((c) => c.status !== 'DONE').map((c) => ({ item: c.channel, reason: 'channel rejected' })),
    } : undefined, failure: work.status === 'FAILED' ? { reason: 'all channels failed' } : undefined, cancellation: work.cancellation_reason ? { reason: work.cancellation_reason } : undefined,
      completion_record: work.status === 'COMPLETED' ? { completed_at: work.completed_at } : undefined,
      waiting_external: work.status === 'WAITING_EXTERNAL' ? { waiting_reason: work.waiting_reason } : undefined };
  }

  home(tenantId) {
    return [...this.works.values()].filter((w) => w.tenant_id === tenantId).map((work) => {
      if (work.status === 'WAITING_INPUT') return { work_id: work.id, status: work.status, objective: work.objective, missing_fields: work.missing_fields };
      if (work.status === 'WAITING_DECISION') {
        const decision = this.decisions.get(work.decision_id);
        return { work_id: work.id, status: work.status, objective: work.objective, decision_card: { decision_id: decision.id, revision: decision.revision, payload_hash: decision.payload_hash, display_payload: decision.display_payload } };
      }
      return { work_id: work.id, status: work.status, objective: work.objective, work_status: this.workStatus(work.id) };
    });
  }
}

function httpError(status, code, detail) { const e = new Error(detail); e.httpStatus = status; e.code = code; return e; }

function fetchFactory(server) {
  return async (url, opts) => {
    const u = new URL(url, 'http://workbench.invalid');
    const method = (opts && opts.method) || 'GET';
    const body = opts && opts.body ? JSON.parse(opts.body) : {};
    try {
      let payload;
      if (method === 'GET' && u.pathname === '/v1/workbench/home') payload = server.home(u.searchParams.get('tenant_id'));
      else if (method === 'POST' && u.pathname === '/v1/workbench/works') payload = server.propose(body.tenant_id, body.case_id, body.actor, body.fields);
      else if (method === 'POST' && /\/v1\/workbench\/works\/[^/]+\/input$/.test(u.pathname)) payload = server.submitInput(body.tenant_id, u.pathname.split('/')[4], body);
      else if (method === 'POST' && /\/v1\/workbench\/works\/[^/]+\/request-decision$/.test(u.pathname)) payload = server.requestDecision(body.tenant_id, u.pathname.split('/')[4], body);
      else if (method === 'POST' && /\/v1\/workbench\/decisions\/[^/]+\/submit$/.test(u.pathname)) payload = server.submitDecision(body.tenant_id, u.pathname.split('/')[4], body);
      else throw httpError(404, 'WORK_NOT_FOUND', 'unknown route');
      return { ok: true, status: 200, json: async () => payload };
    } catch (err) {
      return { ok: false, status: err.httpStatus || 500, json: async () => ({ code: err.code, detail: err.message }) };
    }
  };
}
const server = new FakeWorkbenchServer();
const fake = fetchFactory(server);
window.fetch = async (url, opts) => {
  const r = await fake(String(url), opts);
  const payload = await r.json();
  return new Response(JSON.stringify(payload), { status: r.status, headers: { 'Content-Type': 'application/json' } });
};
window.demoChannels = {
  running() { return [...server.tasks.keys()].filter((id) => !['COMPLETED', 'PARTIAL', 'FAILED', 'CANCELLED'].includes(server.works.get(id).status)); },
  review(outcome) {
    for (const id of this.running()) {
      server.advanceExecution(id); // dispatch: NEW -> WAITING
      for (const c of server.tasks.get(id).children) server.simulateReview(id, c.channel, outcome);
      server.advanceExecution(id);
    }
    return window.workbench && window.workbench.refresh();
  },
  split() {
    for (const id of this.running()) {
      server.advanceExecution(id);
      const [first, ...rest] = server.tasks.get(id).children;
      if (first) server.simulateReview(id, first.channel, 'LIVE_VERIFIED');
      for (const c of rest) server.simulateReview(id, c.channel, 'REJECTED');
      server.advanceExecution(id);
    }
    return window.workbench && window.workbench.refresh();
  },
};
})();
