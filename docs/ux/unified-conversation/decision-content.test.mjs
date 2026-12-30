/**
 * 長篇多語決策內容與實際提交選項綁定驗證（合成 HTTP 傳輸邊界）
 *
 * 任務身分：
 * - 母卡：FV1-INTERACTION-DESIGN（保留原交付與外部驗收，本檔不改原卡或其候選）
 * - 子卡：FV1-INTERACTION-DESIGN-DEV-5
 * - 基線：origin/dev（82d60e9，已包含 35ac8f88b446dd6057e5234107e4288efc0e1789 與
 *         docs/ux/unified-conversation/application-review.md）
 * - 接回位置：FV1-INTERACTION-DESIGN 的互動層 HTTP adapter 補驗佐證
 *
 * 驗證邊界與差距說明：
 * - 本檔直接載入正式 clients/full_v1/interaction.mjs 與 clients/full_v1/application.mjs，
 *   不注入任何替代 domain（application(fetchSession) 僅傳入單一傳輸層函式）。
 * - 僅在 HTTP fetchSession 邊界提供合成回應，重現 work → request-decision → submit → refresh
 *   的契約與欄位綁定；未使用真實 WSGI／HTTP 伺服器、PostgreSQL、耐久 worker 或外部供應商。
 * - 本檔不驗證真實 browser DOM 渲染、文字斷行／溢位、手機窄螢幕、縮放／reflow、觸控、
 *   鍵盤導覽、螢幕閱讀器、真實 Google 設計交付，且明確不認列 V1-AT-047 或 V1-AT-060。
 *
 * 執行方式：
 *   node --test docs/ux/unified-conversation/decision-content.test.mjs
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import { application } from '../../../clients/full_v1/application.mjs';
import { Interaction } from '../../../clients/full_v1/interaction.mjs';

const TENANT_A = 'tenant-tw-001';
const TENANT_B = 'tenant-tw-002';
const WORK_ID = 'work-tea-001';
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const MERCHANT_RW = {
  tenant_id: TENANT_A,
  subject_kind: 'MERCHANT_USER',
  capabilities: ['workbench:read', 'workbench:write'],
};

const MERCHANT_RO = {
  tenant_id: TENANT_A,
  subject_kind: 'MERCHANT_USER',
  capabilities: ['workbench:read'],
};

const MERCHANT_OTHER_TENANT = {
  tenant_id: TENANT_B,
  subject_kind: 'MERCHANT_USER',
  capabilities: ['workbench:read', 'workbench:write'],
};

const CUSTOMER_IMPACT_LONG = [
  '【正式改版影響摘要／Decision Impact Summary】',
  '本次申請將「京都宇治・午後茶席私人導覽（Uji Tea Ceremony Private Session）」由舊版方案調整為新版雙語接待內容，',
  '預計同步更新官網（WEB）與合作渠道（PARTNER）之可訂場次、價格換算參考（TWD 18,900 → 舊案 TWD 18,600，差額 +300；JPY ¥42,500 参考値）及改期條款。',
  '日本語案内：予約確定後の日程変更は出発48時間前まで無料、以降はキャンセル規定を適用します。',
  '한국어 안내: 예약 확정 후 일정 변경 시 고객 재동의가 필요하며, 기존 주문(v1)의 가격은 자동으로 덮어쓰이지 않습니다。',
  '請確認下列四項相近選項之時間、渠道與旅客通知範圍後再行提交；提交將綁定本版 revision 與 payload_hash，不得沿用舊表單。',
].join('\n');

const EVIDENCE_CONTENT_LONG = [
  '【供應商證據與報價來源／Evidence & Source Records】',
  '1. 車行報價單 v3（ref: quote-transfer-v3）：原接送時段 14:00 改為 14:30 備選，含中文／日本語／English 司機牌與無障礙上下車確認（備考：雨天備案・駅前ロータリー集合）。',
  '2. 茶席主理人回覆（ref: reply-host-20261221）：每日限量 4 名（容量不可超過 8），已附權利確認書 rights_confirmed=true 與原圖素材 asset_ref="tea-uji-winter-v2"。',
  '3. 合作渠道 OTA 授權核對：WEB 端可即時更新，PARTNER 端尚有 2 筆既有旅客訂單維持舊價（TWD 18,600），변경 시 고객 개별 안내 및 재동의 확인 필수。',
  '4. 風險提示：若核准「全部渠道立即改版至 14:00」，與 14:30 接送緩衝僅餘 0 分鐘，須由門市人工追蹤；若選擇暫緩，則維持原服務且不觸發任何外部寫入。',
].join('\n');

const OPTION_CATALOG = {
  approve_all_1400: {
    option_id: 'approve_all_1400',
    description: '核准改版並發布至 WEB 與 PARTNER（場次 14:00，套用新價 TWD 18,900，不另發既有訂單通知）',
  },
  approve_all_1430_notify: {
    option_id: 'approve_all_1430_notify',
    description: '核准改版並發布至 WEB 與 PARTNER（場次 14:30，套用新價 TWD 18,900，同步寄送既有訂單變更通知）',
  },
  approve_web_only_hold_ota: {
    option_id: 'approve_web_only_hold_ota',
    description: '核准改版僅發布至 WEB（場次 14:30，套用新價 TWD 18,900，PARTNER 維持舊價 TWD 18,600 暫緩同步）',
  },
  defer_keep_legacy_18600: {
    option_id: 'defer_keep_legacy_18600',
    description: '暫緩核准並維持 WEB 與 PARTNER 原服務（場次 14:00，維持舊價 TWD 18,600，不觸發任何外部更新）',
  },
};

const ORDER_A = [
  OPTION_CATALOG.approve_all_1400,
  OPTION_CATALOG.approve_all_1430_notify,
  OPTION_CATALOG.approve_web_only_hold_ota,
  OPTION_CATALOG.defer_keep_legacy_18600,
];

const ORDER_B = [
  OPTION_CATALOG.approve_web_only_hold_ota,
  OPTION_CATALOG.defer_keep_legacy_18600,
  OPTION_CATALOG.approve_all_1430_notify,
  OPTION_CATALOG.approve_all_1400,
];

const clone = structuredClone;
const jsonResponse = (status, data) => ({
  status,
  ok: status < 400,
  json: async () => clone(data),
});

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function makeDecisionEnvelope({
  tenantId = TENANT_A,
  workId = WORK_ID,
  decisionId = 'dec-multilingual-v1',
  revision = 1,
  payloadHash = 'sha256:synthetic-hash-multilingual-v1',
  nonce = 'nonce-approval-synthetic-001',
  expiresAt = '2099-06-01T12:00:00Z',
  options = ORDER_A,
  customerImpact = CUSTOMER_IMPACT_LONG,
  content = EVIDENCE_CONTENT_LONG,
  workStatus = 'WAITING_DECISION',
  workRevision = 3,
} = {}) {
  return {
    work: {
      tenant_id: tenantId,
      id: workId,
      work_id: workId,
      status: workStatus,
      work_type: 'SERVICE_REVISION',
      waiting_decision: { decision_ref: { tenant_id: tenantId, id: decisionId } },
      revision: workRevision,
    },
    decision: {
      tenant_id: tenantId,
      id: decisionId,
      work_id: { tenant_id: tenantId, id: workId },
      decision_type: 'SERVICE_REVISION_APPROVAL',
      revision,
      status: 'PENDING',
      options: clone(options),
      display_payload: {
        work_id: { tenant_id: tenantId, id: workId },
        customer_impact: customerImpact,
        content,
        channels: ['WEB', 'PARTNER'],
        price: { amount_minor_units: '18600', currency: 'TWD', currency_scale_ref: 'twd-v1' },
        asset_waived: true,
        rights_confirmed: false,
      },
      payload_hash: payloadHash,
      canonicalization_version: 'canonical-json-v1',
      target_revision: workRevision - 1,
      expires_at: expiresAt,
      requested_role: 'EMPLOYEE',
    },
    approval_nonce_id: nonce,
  };
}

/**
 * 建立僅覆蓋 HTTP fetchSession 邊界的合成傳輸層。
 * 不傳入 application() 第二參數（domains），確保所有請求皆經過正式 HTTP adapter。
 */
function createTransport({
  context = MERCHANT_RW,
  workStatus = 'WAITING_INPUT',
  workRevision = 2,
  onRequestDecision,
  onSubmitDecision,
} = {}) {
  let currentWorkStatus = workStatus;
  let currentWorkRevision = workRevision;
  const requests = [];
  const requestDecisionRequests = [];
  const submitRequests = [];
  let validSubmissions = 0;

  const fetchSession = async (path, options = {}) => {
    const method = options.method ?? 'GET';
    const headers = clone(options.headers ?? {});
    const rawBody = options.body;
    const parsedBody = rawBody === undefined ? undefined : JSON.parse(rawBody);
    const entry = { path, method, headers, rawBody, body: parsedBody };
    requests.push(entry);

    if (method === 'GET' && path === '/v1/context') {
      return jsonResponse(200, context);
    }

    if (method === 'GET' && path === '/v1/workbench/home') {
      return jsonResponse(200, { items: [], view_state: 'EMPTY' });
    }

    const statusMatch = /^\/v1\/workbench\/works\/([^/]+)\/status$/.exec(path);
    if (method === 'GET' && statusMatch) {
      const workId = decodeURIComponent(statusMatch[1]);
      return jsonResponse(200, {
        work_id: workId,
        id: workId,
        status: currentWorkStatus,
        work_type: 'SERVICE_REVISION',
        waiting_input: currentWorkStatus === 'WAITING_INPUT' ? { missing_fields: [] } : null,
        revision: currentWorkRevision,
        completion_record: null,
      });
    }

    const reqDecMatch = /^\/v1\/workbench\/works\/([^/]+)\/request-decision$/.exec(path);
    if (method === 'POST' && reqDecMatch) {
      requestDecisionRequests.push(entry);
      const result = onRequestDecision
        ? await onRequestDecision(entry)
        : makeDecisionEnvelope({ workId: decodeURIComponent(reqDecMatch[1]) });
      if (result.status !== undefined && result.body !== undefined) {
        return jsonResponse(result.status, result.body);
      }
      if (result.work?.status) currentWorkStatus = result.work.status;
      if (result.work?.revision) currentWorkRevision = result.work.revision;
      return jsonResponse(200, result);
    }

    const submitMatch = /^\/v1\/workbench\/decisions\/([^/]+)\/submit$/.exec(path);
    if (method === 'POST' && submitMatch) {
      submitRequests.push(entry);
      if (onSubmitDecision) {
        const result = await onSubmitDecision(entry, decodeURIComponent(submitMatch[1]));
        const status = result.status ?? 200;
        if (status < 400) {
          validSubmissions += 1;
          if (result.body?.status) currentWorkStatus = result.body.status;
        }
        return jsonResponse(status, result.body);
      }
      validSubmissions += 1;
      currentWorkStatus = 'RUNNING';
      currentWorkRevision += 1;
      return jsonResponse(200, {
        id: WORK_ID,
        work_id: WORK_ID,
        decision_id: decodeURIComponent(submitMatch[1]),
        selected_option_id: parsedBody.selected_option_id,
        status: 'RUNNING',
        revision: currentWorkRevision,
      });
    }

    return jsonResponse(404, { code: 'RESOURCE_NOT_FOUND', detail: `unhandled synthetic path: ${method} ${path}` });
  };

  return {
    api: application(fetchSession),
    requests,
    requestDecisionRequests,
    submitRequests,
    get validSubmissions() {
      return validSubmissions;
    },
    setWorkState(status, revision = currentWorkRevision + 1) {
      currentWorkStatus = status;
      currentWorkRevision = revision;
    },
  };
}

async function openWorkAndRequestDecision(ui, transport, { expiresAt = '2099-06-01T12:00:00Z' } = {}) {
  await ui.connect(transport.api, 'staff-tw-01');
  await ui.open({ group: 'work', id: WORK_ID });
  assert.equal(ui.state.phase, 'READY');
  assert.ok(ui.state.actions.includes('request-decision'));
  const workToken = ui.state.token;
  await ui.submit(workToken, 'request-decision', { expires_at: expiresAt });
  return { workToken, decisionToken: ui.state.token };
}

test('長篇多語決策內容與相近選項描述：交換順序後選非首項，逐欄核對送出契約', async () => {
  const scenarios = [
    {
      label: '順序 A',
      decisionId: 'dec-order-a-001',
      revision: 1,
      payloadHash: 'sha256:synthetic-hash-order-a-v1',
      nonce: 'nonce-approval-order-a-001',
      options: ORDER_A,
      selectIndex: 2, // approve_web_only_hold_ota（非首項）
    },
    {
      label: '順序 B（交換順序）',
      decisionId: 'dec-order-b-002',
      revision: 2,
      payloadHash: 'sha256:synthetic-hash-order-b-v2',
      nonce: 'nonce-approval-order-b-002',
      options: ORDER_B,
      selectIndex: 2, // approve_all_1430_notify（非首項，與順序 A 不同）
    },
  ];

  // 確認兩個情境的首項與所選非首項確實互換且不相同
  assert.notEqual(ORDER_A[0].option_id, ORDER_B[0].option_id);
  assert.notEqual(ORDER_A[2].option_id, ORDER_B[2].option_id);
  assert.ok([...CUSTOMER_IMPACT_LONG].length > 200);
  assert.ok([...EVIDENCE_CONTENT_LONG].length > 200);

  const seenIdempotencyKeys = new Set();

  for (const s of scenarios) {
    const chosen = s.options[s.selectIndex];
    assert.notEqual(chosen.option_id, s.options[0].option_id, `${s.label} 必須選取非首項`);

    const transport = createTransport({
      onRequestDecision: () =>
        makeDecisionEnvelope({
          decisionId: s.decisionId,
          revision: s.revision,
          payloadHash: s.payloadHash,
          nonce: s.nonce,
          options: s.options,
        }),
    });

    const ui = new Interaction();
    const { decisionToken } = await openWorkAndRequestDecision(ui, transport);

    // 核對畫面狀態與服務端長篇多語內容、選項描述及順序完全一致（無截斷或亂碼）
    assert.equal(ui.state.phase, 'READY', `${s.label} 應進入 READY`);
    assert.deepEqual(ui.state.actions, ['submit']);
    assert.equal(ui.state.version, s.revision);
    assert.equal(ui.state.data.reason, CUSTOMER_IMPACT_LONG);
    assert.equal(ui.state.data.evidence_summary, EVIDENCE_CONTENT_LONG);
    assert.deepEqual(ui.state.data.options, s.options);
    assert.equal(ui.state.data.options[s.selectIndex].option_id, chosen.option_id);
    assert.equal(ui.state.data.options[s.selectIndex].description, chosen.description);
    assert.notEqual(ui.state.data.options[0].option_id, chosen.option_id);

    // 故意夾帶偽造欄位，確認 adapter 一律採用已核對的決策綁定值
    await ui.submit(decisionToken, 'submit', {
      selected_option_id: chosen.option_id,
      if_match_revision: 999,
      if_match_payload_hash: 'tampered-hash',
      approval_nonce_id: 'tampered-nonce',
    });

    assert.equal(transport.requestDecisionRequests.length, 1);
    assert.equal(transport.submitRequests.length, 1);
    assert.equal(transport.validSubmissions, 1);

    const reqDecKey = transport.requestDecisionRequests[0].headers['Idempotency-Key'];
    const submitReq = transport.submitRequests[0];
    const submitKey = submitReq.headers['Idempotency-Key'];

    assert.equal(submitReq.method, 'POST');
    assert.equal(submitReq.path, `/v1/workbench/decisions/${encodeURIComponent(s.decisionId)}/submit`);
    assert.equal(submitReq.headers['Content-Type'], 'application/json');
    assert.equal(submitReq.headers['X-Approval-Nonce'], s.nonce);
    assert.match(submitKey, UUID_RE);
    assert.notEqual(submitKey, reqDecKey);
    assert.equal(seenIdempotencyKeys.has(submitKey), false, '跨情境提交必須使用不同冪等鍵');
    seenIdempotencyKeys.add(submitKey);

    // 逐欄核對實際送出的 JSON body（不得含偽造或多餘欄位）
    assert.deepEqual(JSON.parse(submitReq.rawBody), {
      selected_option_id: chosen.option_id,
      if_match_revision: s.revision,
      if_match_payload_hash: s.payloadHash,
    });

    assert.equal(ui.state.phase, 'RECEIVED');
    assert.deepEqual(ui.state.actions, []);
    assert.equal(ui.state.receipt.status, 'RUNNING');

    await ui.refresh();
    assert.equal(ui.state.phase, 'READY');
    assert.equal(ui.state.data.status, 'RUNNING');
  }
});

test('決策換版後舊草稿與舊 token 失效，相同 option_id 集合亦須重選', async () => {
  let decisionCall = 0;
  const transport = createTransport({
    onRequestDecision: () => {
      decisionCall += 1;
      return decisionCall === 1
        ? makeDecisionEnvelope({
            decisionId: 'dec-rev-1',
            revision: 1,
            payloadHash: 'sha256:synthetic-hash-rev-1',
            nonce: 'nonce-rev-1',
            options: ORDER_A,
          })
        : makeDecisionEnvelope({
            decisionId: 'dec-rev-2',
            revision: 2,
            payloadHash: 'sha256:synthetic-hash-rev-2',
            nonce: 'nonce-rev-2',
            options: ORDER_B,
          });
    },
  });

  const ui = new Interaction();
  const { decisionToken: token1 } = await openWorkAndRequestDecision(ui, transport);
  ui.edit(token1, 'submit', { selected_option_id: 'approve_all_1430_notify' });
  assert.deepEqual(ui.draft('submit'), { selected_option_id: 'approve_all_1430_notify' });

  // 模擬後端仍為 WAITING_INPUT 後重新產生新版決策卡
  transport.setWorkState('WAITING_INPUT', 4);
  await ui.refresh();
  await ui.submit(ui.state.token, 'request-decision', { expires_at: '2099-06-01T12:00:00Z' });
  const token2 = ui.state.token;

  assert.equal(ui.draft('submit'), undefined, '新版決策卡不得沿用舊版草稿');
  await assert.rejects(ui.submit(token1, 'submit'), { code: 'STALE_FORM' });
  assert.equal(transport.submitRequests.length, 0);
  assert.equal(transport.validSubmissions, 0);

  // 於新版決策卡重新選取非首項（ORDER_B 索引 1）並以草稿送出
  ui.edit(token2, 'submit', { selected_option_id: 'defer_keep_legacy_18600' });
  await ui.submit(token2, 'submit');

  assert.equal(transport.submitRequests.length, 1);
  assert.equal(transport.validSubmissions, 1);
  const submitReq = transport.submitRequests[0];
  assert.equal(submitReq.path, '/v1/workbench/decisions/dec-rev-2/submit');
  assert.equal(submitReq.headers['X-Approval-Nonce'], 'nonce-rev-2');
  assert.deepEqual(JSON.parse(submitReq.rawBody), {
    selected_option_id: 'defer_keep_legacy_18600',
    if_match_revision: 2,
    if_match_payload_hash: 'sha256:synthetic-hash-rev-2',
  });
});

test('無效選項、選項描述冒充識別碼、以及不完整或跨租戶決策卡皆不得送出', async () => {
  const transport = createTransport();
  const ui = new Interaction();
  const { decisionToken } = await openWorkAndRequestDecision(ui, transport);

  await assert.rejects(ui.submit(decisionToken, 'submit', { selected_option_id: 'nonexistent-option' }), {
    code: 'INVALID_OPTION',
  });
  await assert.rejects(
    ui.submit(decisionToken, 'submit', { selected_option_id: ORDER_A[2].description }),
    { code: 'INVALID_OPTION' },
  );
  await assert.rejects(ui.submit(decisionToken, 'submit', { selected_option_id: '   ' }), {
    code: 'selected_option_id',
  });
  assert.equal(transport.submitRequests.length, 0);
  assert.equal(transport.validSubmissions, 0);

  // 合法非首項仍可正常送出
  await ui.submit(decisionToken, 'submit', { selected_option_id: ORDER_A[2].option_id });
  assert.equal(transport.submitRequests.length, 1);
  assert.equal(transport.validSubmissions, 1);

  // 合成異常 request-decision 回應：驗證客戶端 fail-closed 拒收且零提交
  const invalidCases = [
    {
      label: '重複 option_id（應觸發 INCOMPLETE_DECISION）',
      envelope: makeDecisionEnvelope({
        options: [ORDER_A[0], { ...ORDER_A[1], option_id: ORDER_A[0].option_id }],
      }),
    },
    {
      label: '選項 description 空白（應觸發 INCOMPLETE_DECISION）',
      envelope: makeDecisionEnvelope({
        options: [ORDER_A[0], { option_id: 'approve_all_1430_notify', description: '   ' }],
      }),
    },
    {
      label: 'customer_impact 空白（應觸發 INCOMPLETE_DECISION）',
      envelope: makeDecisionEnvelope({ customerImpact: '  ' }),
    },
    {
      label: 'evidence content 空白（應觸發 INCOMPLETE_DECISION）',
      envelope: makeDecisionEnvelope({ content: '' }),
    },
    {
      label: '跨租戶 decision.tenant_id', error: 'INVALID_DECISION',
      envelope: { ...makeDecisionEnvelope(), decision: makeDecisionEnvelope({ tenantId: TENANT_B }).decision },
    },
    {
      label: '不匹配的 decision.work_id.id', error: 'INVALID_DECISION',
      envelope: { ...makeDecisionEnvelope(), decision: makeDecisionEnvelope({ workId: 'work-other-999' }).decision },
    },
  ];

  for (const item of invalidCases) {
    // 確保 cross-tenant 測試僅改變 decision，不動 work 外層路徑
    const badTransport = createTransport({
      onRequestDecision: () => item.envelope,
    });
    const badUi = new Interaction();
    await openWorkAndRequestDecision(badUi, badTransport);
    // FV1-UI-WORKSPACE 在驗完決定後才遞增版本。異常回應應保留原因、可查核且不能提交。
    assert.equal(badUi.state.phase, 'CHECK_ORIGINAL', item.label);
    assert.equal(badUi.state.error.code, item.error ?? 'INCOMPLETE_DECISION', item.label);
    assert.deepEqual(badUi.state.actions, [], `${item.label} 不得開放 submit`);
    await assert.rejects(
      badUi.submit(badUi.state.token, 'submit', { selected_option_id: ORDER_A[0].option_id }),
      { code: 'STALE_FORM' },
    );
    assert.equal(badTransport.submitRequests.length, 0);
    assert.equal(badTransport.validSubmissions, 0);
  }
});

test('舊 token、離開頁面、重新整理與並行雙送皆不得增加有效提交', async () => {
  // 1. 並行雙送：第一筆尚未回覆前，重複送出須被拒，回覆後僅 1 筆有效提交
  const inFlight = deferred();
  const doubleTransport = createTransport({
    onSubmitDecision: async (entry) => {
      await inFlight.promise;
      return {
        status: 200,
        body: {
          id: WORK_ID,
          work_id: WORK_ID,
          selected_option_id: entry.body.selected_option_id,
          status: 'RUNNING',
        },
      };
    },
  });

  const ui = new Interaction();
  const { workToken, decisionToken } = await openWorkAndRequestDecision(ui, doubleTransport);

  // request-decision 前的舊 workToken 不得用來送出 submit
  await assert.rejects(
    ui.submit(workToken, 'submit', { selected_option_id: ORDER_A[1].option_id }),
    { code: 'STALE_FORM' },
  );
  assert.equal(doubleTransport.submitRequests.length, 0);

  const firstSubmit = ui.submit(decisionToken, 'submit', { selected_option_id: ORDER_A[1].option_id });
  assert.equal(ui.state.phase, 'SUBMITTING');
  await assert.rejects(
    ui.submit(decisionToken, 'submit', { selected_option_id: ORDER_A[1].option_id }),
    { code: 'STALE_FORM' },
  );
  assert.equal(doubleTransport.submitRequests.length, 1);

  inFlight.resolve();
  await firstSubmit;
  assert.equal(ui.state.phase, 'RECEIVED');
  assert.equal(doubleTransport.validSubmissions, 1);

  await assert.rejects(
    ui.submit(decisionToken, 'submit', { selected_option_id: ORDER_A[1].option_id }),
    { code: 'STALE_FORM' },
  );
  assert.equal(doubleTransport.submitRequests.length, 1);
  assert.equal(doubleTransport.validSubmissions, 1);

  // 2. 離開頁面與重新整理皆使舊 decisionToken 失效
  const navTransport = createTransport();
  const navUi = new Interaction();
  const { decisionToken: navToken1 } = await openWorkAndRequestDecision(navUi, navTransport);
  await navUi.open({ group: 'home' });
  await assert.rejects(
    navUi.submit(navToken1, 'submit', { selected_option_id: ORDER_A[2].option_id }),
    { code: 'STALE_FORM' },
  );
  assert.equal(navTransport.submitRequests.length, 0);

  navTransport.setWorkState('WAITING_INPUT', 5);
  await navUi.open({ group: 'work', id: WORK_ID });
  await navUi.submit(navUi.state.token, 'request-decision', { expires_at: '2099-06-01T12:00:00Z' });
  const navToken2 = navUi.state.token;
  await navUi.refresh();
  await assert.rejects(
    navUi.submit(navToken2, 'submit', { selected_option_id: ORDER_A[2].option_id }),
    { code: 'STALE_FORM' },
  );
  assert.equal(navTransport.submitRequests.length, 0);
  assert.equal(navTransport.validSubmissions, 0);
});

test('已過期決策反例：預先過期、時間推進後過期、以及伺服器 409 拒收', async (t) => {
  // 子情境 A：回應已過期的 expires_at
  const expiredTransport = createTransport({
    onRequestDecision: () => makeDecisionEnvelope({ expiresAt: '2020-01-01T00:00:00Z' }),
  });
  const uiA = new Interaction();
  await assert.rejects(openWorkAndRequestDecision(uiA, expiredTransport, {
    expiresAt: '2020-01-01T00:00:00Z',
  }), { code: 'EXPIRED_DECISION' });
  assert.equal(expiredTransport.requestDecisionRequests.length, 0);
  // 即使請求的期限有效，若回來的決定已過期且與請求不符，也不得交付給商家操作。
  const { decisionToken: tokenA } = await openWorkAndRequestDecision(uiA, expiredTransport);
  assert.equal(uiA.state.phase, 'CHECK_ORIGINAL');
  assert.equal(uiA.state.error.code, 'INVALID_DECISION');
  await assert.rejects(
    uiA.submit(tokenA, 'submit', { selected_option_id: ORDER_A[2].option_id }),
    { code: 'STALE_FORM' },
  );
  assert.equal(expiredTransport.submitRequests.length, 0);
  assert.equal(expiredTransport.validSubmissions, 0);

  // 子情境 B：載入時未過期，等待期間時間推進越過 expires_at
  let fakeNow = Date.parse('2099-06-01T11:59:00Z');
  t.mock.method(Date, 'now', () => fakeNow);

  const tickingTransport = createTransport({
    onRequestDecision: () => makeDecisionEnvelope({ expiresAt: '2099-06-01T12:00:00Z' }),
  });
  const uiB = new Interaction();
  const { decisionToken: tokenB } = await openWorkAndRequestDecision(uiB, tickingTransport, {
    expiresAt: '2099-06-01T12:00:00Z',
  });
  fakeNow = Date.parse('2099-06-01T12:00:01Z');
  await assert.rejects(
    uiB.submit(tokenB, 'submit', { selected_option_id: ORDER_A[1].option_id }),
    { code: 'EXPIRED_DECISION' },
  );
  assert.equal(tickingTransport.submitRequests.length, 0);
  assert.equal(tickingTransport.validSubmissions, 0);

  // 子情境 C：時鐘偏差下客戶端放行，但伺服器回傳 409 DECISION_NOT_PENDING
  const skewedTransport = createTransport({
    onRequestDecision: () => makeDecisionEnvelope({ expiresAt: '2099-06-02T12:00:00Z' }),
    onSubmitDecision: () => ({
      status: 409,
      body: { code: 'DECISION_NOT_PENDING', detail: 'decision expired on server clock' },
    }),
  });
  const uiC = new Interaction();
  const { decisionToken: tokenC } = await openWorkAndRequestDecision(uiC, skewedTransport, {
    expiresAt: '2099-06-02T12:00:00Z',
  });
  await uiC.submit(tokenC, 'submit', { selected_option_id: ORDER_A[2].option_id });
  assert.equal(uiC.state.phase, 'ERROR');
  assert.equal(uiC.state.error.code, 'DECISION_NOT_PENDING');
  assert.deepEqual(uiC.state.actions, []);
  assert.equal(skewedTransport.submitRequests.length, 1);
  assert.equal(skewedTransport.validSubmissions, 0);

  await assert.rejects(
    uiC.submit(tokenC, 'submit', { selected_option_id: ORDER_A[2].option_id }),
    { code: 'STALE_FORM' },
  );
  assert.equal(skewedTransport.submitRequests.length, 1);
  assert.equal(skewedTransport.validSubmissions, 0);
});

test('撤權（revoke／403／降唯讀）、401 失效與重新登入後舊操作與草稿全數失效', async () => {
  // 子情境 A：主動 revoke()
  const revokeTransport = createTransport();
  const uiA = new Interaction();
  const { decisionToken: tokenA } = await openWorkAndRequestDecision(uiA, revokeTransport);
  uiA.edit(tokenA, 'submit', { selected_option_id: ORDER_A[2].option_id });
  uiA.revoke();
  assert.equal(uiA.state.phase, 'DENIED');
  assert.equal(uiA.state.data, undefined);
  assert.equal(uiA.state.context, undefined);
  assert.deepEqual(uiA.state.actions, []);
  await assert.rejects(
    uiA.submit(tokenA, 'submit', { selected_option_id: ORDER_A[2].option_id }),
    { code: 'STALE_FORM' },
  );
  assert.equal(revokeTransport.submitRequests.length, 0);
  assert.equal(revokeTransport.validSubmissions, 0);

  // 子情境 B：送出時遭遇 HTTP 403 SCOPE_DENIED，並改以唯讀身分重新連線
  const deniedTransport = createTransport({
    onSubmitDecision: () => ({ status: 403, body: { code: 'SCOPE_DENIED' } }),
  });
  const uiB = new Interaction();
  const { decisionToken: tokenB } = await openWorkAndRequestDecision(uiB, deniedTransport);
  await uiB.submit(tokenB, 'submit', { selected_option_id: ORDER_A[1].option_id });
  assert.equal(uiB.state.phase, 'DENIED');
  assert.equal(uiB.state.data, undefined);
  assert.equal(uiB.state.context, undefined);
  assert.equal(deniedTransport.validSubmissions, 0);

  const roTransport = createTransport({ context: MERCHANT_RO });
  await uiB.connect(roTransport.api, 'staff-tw-01');
  await uiB.open({ group: 'work', id: WORK_ID });
  assert.deepEqual(uiB.state.actions, []);
  await assert.rejects(uiB.submit(tokenB, 'submit', { selected_option_id: ORDER_A[1].option_id }), {
    code: 'STALE_FORM',
  });
  await assert.rejects(
    uiB.submit(uiB.state.token, 'submit', { selected_option_id: ORDER_A[1].option_id }),
    { code: 'STALE_FORM' },
  );
  assert.equal(deniedTransport.submitRequests.length, 1);
  assert.equal(roTransport.submitRequests.length, 0);

  // 子情境 C：送出時遭遇 HTTP 401 SESSION_INVALID
  const expiredAuthTransport = createTransport({
    onSubmitDecision: () => ({ status: 401, body: { code: 'SESSION_INVALID' } }),
  });
  const uiC = new Interaction();
  const { decisionToken: tokenC } = await openWorkAndRequestDecision(uiC, expiredAuthTransport);
  await uiC.submit(tokenC, 'submit', { selected_option_id: ORDER_A[2].option_id });
  assert.equal(uiC.state.phase, 'EXPIRED');
  assert.equal(uiC.state.data, undefined);
  assert.equal(uiC.state.context, undefined);
  assert.equal(expiredAuthTransport.validSubmissions, 0);
  await assert.rejects(
    uiC.submit(tokenC, 'submit', { selected_option_id: ORDER_A[2].option_id }),
    { code: 'STALE_FORM' },
  );
  assert.equal(expiredAuthTransport.submitRequests.length, 1);

  // 子情境 D1：登出後同一使用者重新登入，舊 token 與舊草稿（即使相同決策識別）皆失效
  const sameDecision = makeDecisionEnvelope({
    decisionId: 'dec-relogin-same',
    revision: 1,
    payloadHash: 'sha256:synthetic-hash-relogin',
    nonce: 'nonce-relogin-001',
  });
  const reloginTransport = createTransport({ onRequestDecision: () => sameDecision });
  const uiD1 = new Interaction();
  const { decisionToken: oldTokenD1 } = await openWorkAndRequestDecision(uiD1, reloginTransport);
  uiD1.edit(oldTokenD1, 'submit', { selected_option_id: ORDER_A[2].option_id });
  uiD1.logout();
  assert.equal(uiD1.state.phase, 'SIGNED_OUT');

  reloginTransport.setWorkState('WAITING_INPUT', 2);
  await uiD1.connect(reloginTransport.api, 'staff-tw-01');
  await uiD1.open({ group: 'work', id: WORK_ID });
  await assert.rejects(
    uiD1.submit(oldTokenD1, 'submit', { selected_option_id: ORDER_A[2].option_id }),
    { code: 'STALE_FORM' },
  );
  await assert.rejects(
    uiD1.submit(uiD1.state.token, 'submit', { selected_option_id: ORDER_A[2].option_id }),
    { code: 'STALE_FORM' },
  );
  await uiD1.submit(uiD1.state.token, 'request-decision', { expires_at: '2099-06-01T12:00:00Z' });
  assert.equal(uiD1.draft('submit'), undefined, '登出重登後不得保留舊草稿');
  assert.equal(reloginTransport.submitRequests.length, 0);
  assert.equal(reloginTransport.validSubmissions, 0);

  // 子情境 D2：不經 logout 直接切換為其他使用者／租戶重新連線，舊 token 與舊草稿同樣隔離
  const tenantATransport = createTransport({
    context: MERCHANT_RW,
    onRequestDecision: () => makeDecisionEnvelope({ tenantId: TENANT_A, decisionId: 'dec-iso-1' }),
  });
  const tenantBTransport = createTransport({
    context: MERCHANT_OTHER_TENANT,
    onRequestDecision: () => makeDecisionEnvelope({ tenantId: TENANT_B, decisionId: 'dec-iso-1' }),
  });
  const uiD2 = new Interaction();
  const { decisionToken: oldTokenD2 } = await openWorkAndRequestDecision(uiD2, tenantATransport);
  uiD2.edit(oldTokenD2, 'submit', { selected_option_id: ORDER_A[3].option_id });

  await uiD2.connect(tenantBTransport.api, 'staff-tw-02');
  await uiD2.open({ group: 'work', id: WORK_ID });
  await assert.rejects(
    uiD2.submit(oldTokenD2, 'submit', { selected_option_id: ORDER_A[3].option_id }),
    { code: 'STALE_FORM' },
  );
  await uiD2.submit(uiD2.state.token, 'request-decision', { expires_at: '2099-06-01T12:00:00Z' });
  assert.equal(uiD2.draft('submit'), undefined, '跨使用者／跨租戶重連後不得沿用舊草稿');
  assert.equal(tenantATransport.submitRequests.length, 0);
  assert.equal(tenantBTransport.submitRequests.length, 0);
  assert.equal(tenantATransport.validSubmissions, 0);
  assert.equal(tenantBTransport.validSubmissions, 0);
});
