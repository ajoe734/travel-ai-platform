// FV1-INTERACTION-TIMELINE：工作台 Thread 時間線的實際可操作畫面。
// 這個模組直接消費既有 `application.mjs`／`interaction.mjs`（不另建第二份 conversation
// state），把 `Interaction.state` 投影成 DOM，並把真人點擊轉回 `Interaction.submit()`／
// `open()`／`back()`／`switchStore()`／`logout()` 既有呼叫——不是另一套手寫的 fetch 重試
// 或假完成計時器。沒有正式視覺稿，這裡只保證「可操作」與「資料忠實呈現」，排版与配色
// 待設計（specs/full_v1/application/timeline.md）。
//
// 點開特定事件才讀取內容，每次向同一工作台重新確認存取權。
// - events[].approval／proposal 都只是 {tenant_id,id} 的參照（services/conversations/
//   timeline_projection.py:1085-1095，對照 tests/full_v1/workbench/test_timeline_projection.py
//   的夾具），沒有 reason／options／status／核准或拒絕結果等欄位可讀；APPROVAL_REQUEST／
//   DECISION 這類事件型別在目前的服務層根本不存在。畫面忠實呈現「這筆事件掛著哪個授權或提案
//   參照」已是目前資料能給的全部，不能編造裡面沒有的核准／拒絕明細。
//
// /v1/context 現在含呼叫者自己的 actor_id；services/application/threads.py 新增
// lease-evidence／transfer-evidence／takeover-evidence 三個唯讀核對動作，分別接線
// services.conversations.lease_operation_evidence.read_lease_operation_evidence、
// services.conversations.transfer_evidence.read_transfer_attempt_evidence 與
// services.conversations.work_takeover_evidence.read_work_takeover_evidence。
// 前兩項由本頁查核，Work 由 Interaction.checkWorkLease() 查核。唯讀查核不另建待查鍵，
// 核實原事件後以 Interaction.forget() 解除該鍵。
import { application, availableView, revisionCard, transferable, WORK_SEARCH } from './application.mjs';
import {
  DOCUMENT_ACTIONS, TRAVELER_MESSAGE_ACTIONS,
  activeMember, canMarkNotification, canReopen, complaintAction, currentQuote, identifier,
  reportReference, scheduleCommands, storeChangeAllowed, supportSession, text, travelerMessageAction, validate,
} from './forms.mjs';
import { MEMBER_ROLE, STORE_CONFIRM as MERCHANT_CONFIRM, renderMembers, renderConnections, renderRules } from './merchant.mjs';
import { onboardingChange, renderOnboarding } from './onboarding.mjs';
import { RECOVERY_ACTION, improvementTerms, renderImprovementResults, renderMetrics, renderSupport, renderSupportSession, reportPeriod } from './operations.mjs';
import { Interaction, isWorkLease } from './interaction.mjs';

const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

// services/conversations/timeline_projection.py:_evaluate_audio_access 的 access_status
// 窮盡列舉（PLAYABLE 另外在 audioLine() 處理，不落到這個備援表）：DENIED 是「這位檢視者
// 本身沒有播放權限或範圍不符」（撤權／層級不足），UNAVAILABLE 是「符合播放資格但這筆錄音
// 根本沒有 audio_ref 可用」——兩者都不是「無法判定」，先前漏了這兩種，一律落到 UNKNOWN
// 的通用文字，會把「明確被拒絕」誤呈現成「狀態不明」。
const AUDIO_FALLBACK = {
  CONSENT_REQUIRED: '需要先取得錄音同意才能播放。',
  NOT_RECORDED: '這段沒有錄音。',
  REDACTED: '錄音已依保留政策刪除。',
  EXPIRED: '錄音保存期限已過。',
  METADATA_ONLY: '僅保留錄音中繼資料，無法播放。',
  DENIED: '目前身分或範圍沒有播放這段錄音的權限（已撤權或層級不足）。',
  UNAVAILABLE: '這段沒有可播放的錄音檔案。',
  UNKNOWN: '目前無法判定錄音存取狀態。',
};

const VISIBILITY_LABEL = { traveler_visible: '旅客可見', internal: '內部備註', restricted: '分層限制' };
const EPOCH_LABEL = { STALE: '舊回合（換手前）', CURRENT: '目前回合', UNKNOWN: '不計入換手' };
// sessions[].connection_status：'CONNECTED' 以外，伺服器原樣回傳 raw_status（FAILED／REQUESTED／
// CLOSED…）或 'UNKNOWN'（見 services/conversations/timeline_projection.py）。語音會話的完整狀態見
// db/migrations/0006_voice_multimedia_handoff.up.sql。用戶端只負責忠實
// 呈現這些既有狀態的中文標籤，不自行合併或重判。
const CONNECTION_LABEL = { CONNECTED: '已接通（有查核證據）', FAILED: '未接通（失敗）',
  REQUESTED: '未接通（請求中）', CONNECTING: '未接通（連線中）', TRANSFERRING: '轉接中（尚未接通）',
  DISCONNECTED: '已斷線', CLOSED: '已結束', UNKNOWN: '未接通' };

function connectionLabel(session) {
  return CONNECTION_LABEL[session.connection_status] || CONNECTION_LABEL.UNKNOWN;
}

function audioLine(audio) {
  if (!audio) return '無錄音資訊';
  if (audio.playable) return '可在逐字稿事件查核錄音。';
  return AUDIO_FALLBACK[audio.access_status] || AUDIO_FALLBACK.UNKNOWN;
}

function playableRecording(event) {
  return event.event_type === 'TRANSCRIPT' && event.audio?.playable === true;
}

function eventContent(event) {
  if (!['TRANSCRIPT', 'INBOUND_MESSAGE', 'HUMAN_RESPONSE', 'AI_RESPONSE'].includes(event.event_type)) return '';
  const id = esc(event.event_id);
  const label = event.event_type === 'TRANSCRIPT' ? '查看逐字稿' : '查看正文';
  const text = event.content_available ? `<button id="open-text-${id}" data-act="event-text" data-item="${id}" aria-expanded="false"
    aria-controls="content-text-${id}">${label}</button>
    <div class="content-text" id="content-text-${id}" role="status"></div>`
    : '<div class="muted">無可讀文字</div>';
  if (!playableRecording(event)) return text;
  return text + `<button id="open-audio-${id}" data-act="event-audio" data-item="${id}" aria-expanded="false"
      aria-controls="player-${id}">載入錄音</button>
    <audio id="player-${id}" aria-label="本段錄音" controls preload="none" hidden></audio>
    <div class="muted" id="content-audio-${id}" role="status"></div>`;
}

function renderSession(s) {
  return `<li class="session" data-session-id="${esc(s.session_id)}">
    <strong>${esc(s.channel_type)}</strong>　${esc(s.session_id)}
    <span class="badge ${s.connection_status === 'CONNECTED' ? 'ok' : 'wait'}">${connectionLabel(s)}</span>
    <div class="muted">${esc(audioLine(s.audio))}</div>
  </li>`;
}

// 事件可能掛著的授權明細：approval／proposal 只是 {tenant_id,id} 參照（見本檔開頭已知缺口
// 說明），TOOL_RECEIPT 掛 work／task／operation／business_key／request_hash（services/
// conversations/timeline_projection.py:1052-1076），DELIVERY 掛自己的 delivery（attempt／
// status／external_ref，與掛在 AI_RESPONSE／HUMAN_RESPONSE 上的 delivery_summary 是兩件事，
// 不能共用同一個讀法）。忠實列出這些參照，不是補出裡面沒有的核准／拒絕原因。
function eventDetailLines(e) {
  const lines = [];
  if (e.approval) lines.push(`核准依據 ${esc(e.approval.id)}`);
  if (e.proposal) lines.push(`提案依據 ${esc(e.proposal.id)}${e.proposal_revision != null ? `（revision ${esc(String(e.proposal_revision))}）` : ''}`);
  if (e.event_type === 'TOOL_RECEIPT' && e.operation) {
    lines.push(`工具操作 ${esc(e.operation)}（business_key ${esc(e.business_key)}，work ${esc(e.work?.id)}，task ${esc(e.task?.id)}）`);
  }
  if (e.event_type === 'DELIVERY' && e.delivery) {
    lines.push(`送達嘗試 #${esc(String(e.delivery.attempt))} ${esc(e.delivery.status)}${e.delivery.external_ref ? `（外部編號 ${esc(e.delivery.external_ref)}）` : ''}`);
  }
  return lines.map(line => `<div class="muted">${line}</div>`).join('');
}

function renderEvent(e) {
  const epochBadge = e.owner_epoch_status ? `<span class="badge ${e.owner_epoch_status === 'STALE' ? 'wait' : 'gray'}">${esc(EPOCH_LABEL[e.owner_epoch_status] || e.owner_epoch_status)}</span>` : '';
  const visBadge = e.visibility ? `<span class="badge gray">${esc(VISIBILITY_LABEL[e.visibility] || e.visibility)}</span>` : '';
  const confidence = e.segment?.confidence != null ? `　可信度 ${esc(String(Math.round(e.segment.confidence * 100)))}%` : '';
  const citations = e.evidence_links?.length ? `　引用 x${e.evidence_links.length}` : '';
  const delivery = e.delivery_summary
    ? `<div class="muted">送達：${esc(e.delivery_summary.status)}${e.delivery_summary.confirmed ? '（已確認）' : '（尚未確認，不得顯示為已送出）'}</div>`
    : '';
  // 編號與時間要列在事件上：窄螢幕的回覆對象下拉選單只有一行，放不下完整選項，靠這裡對照。
  // 逐字稿事件可以有自己的錄音紀錄，存取狀態不一定等於所屬 session（timeline_projection.py 的
  // _resolve_audio_access()），原因要各自顯示。
  // 事件的 actor 是 services/conversations/text.py 寫入的原始形狀（actor_id，不是 id）；
  // header.ownership.owner 才是用 id——兩者鍵名不同，不能共用同一個讀法。
  return `<li class="event" data-event-id="${esc(e.event_id)}">
    <div>${esc(e.actor?.actor_kind)} ${esc(e.actor?.actor_id)}　<em>${esc(e.event_type)}</em> ${visBadge} ${epochBadge}${confidence}${citations}</div>
    <div class="muted">${esc(e.event_id)}　${esc(e.occurred_at || '')}</div>
    ${eventContent(e)}
    ${e.audio ? `<div class="muted">錄音：${esc(audioLine(e.audio))}</div>` : ''}
    ${eventDetailLines(e)}
    ${delivery}
  </li>`;
}

function inboundOptions(events) {
  return (events || [])
    .filter(e => e.event_type === 'INBOUND_MESSAGE' && e.visibility === 'traveler_visible')
    .map(e => `<option value="${esc(e.event_id)}">${esc(e.event_id)}（${esc(e.occurred_at || '')}）</option>`)
    .join('');
}

// 目前的租約為什麼可以或不可以接手、回覆與交還。只說明狀態，能否操作一律看 actions。
function leaseNote(context, ownership) {
  if (!ownership?.lease_active) return '目前沒有有效的租約，不能接手、回覆或交還。';
  if (ownership.state === 'HUMAN_ACTIVE') {
    return ownership.owner?.id === context.actor_id ? '您已接手，可以回覆或交還。' : '已由其他人員接手，您不能代為回覆或交還。';
  }
  return { AI_ACTIVE: '目前由 AI 處理，沒有等待接手的要求。', HUMAN_REQUESTED: '等待真人接手，接手後才能回覆或交還。',
    HUMAN_QUEUED: '等待真人接手，接手後才能回覆或交還。', AI_RESUME_PENDING: '已交還，等待恢復 AI 處理。' }[ownership.state] ?? '';
}

// evidence 由 /v1/threads/{id}/transfer-evidence（services.conversations.transfer_evidence.
// read_transfer_attempt_evidence）逐次核對這一次轉接嘗試（以 attempt_id 本身，不是
// session 目前是否接通）得到；未查核過，或查核後仍是 UNKNOWN，都只能顯示剛送出時的
// REQUESTED／FAILED，不能把 session 當下的連線狀態冒充成這次轉接的結果。transfer_id
// （provider 端遠端編號）只用來給真人對照顯示，不是查核用的鍵。回應中斷後以原鍵查回的收據
// 沒有這個編號，不顯示。
function renderTransferReceipt(receipt) {
  if (!receipt) return '';
  const remote = receipt.transfer_id ? `transfer_id ${esc(receipt.transfer_id)}` : '';
  const only = remote && `（${remote}）`, also = remote && `，${remote}`;
  // checkError：上一次點擊「查核轉接結果」遇到暫時性失敗（逾時／5xx／網路，不是 401/403——
  // 那會直接清空整筆 receipt，見 handle() 的 check-transfer 分支），不是查核後確定的結果，
  // 維持原本顯示的同時明確提示可以重試，不冒充成功或失敗。
  const retryHint = receipt.checkError ? '<p class="notice" role="alert">上次查核暫時失敗，請重試。</p>' : '';
  if (receipt.evidence) {
    const { status, connected } = receipt.evidence;
    if (connected) return `${retryHint}<p class="muted">上次轉接結果：已查核接通${only}</p>`;
    if (status === 'FAILED') return `${retryHint}<p class="muted">上次轉接結果：已查核未接通（失敗${also}）</p>`;
    if (status) return `${retryHint}<p class="muted">上次轉接結果：已查核尚未接通（${esc(status)}${also}）
      <button data-act="check-transfer" id="check-transfer-btn">重新查核轉接結果</button></p>`;
  }
  const label = receipt.state === 'REQUESTED' ? `已送出轉接請求${only}，尚未接通` :
    receipt.state === 'FAILED' ? '轉接失敗，未接通' : esc(receipt.state);
  const action = receipt.state === 'REQUESTED'
    ? '<button data-act="check-transfer" id="check-transfer-btn">查核轉接結果</button>' : '';
  return `${retryHint}<p class="muted">上次轉接結果：${label}</p>${action}`;
}

// 工作沿用這次轉接的本地操作鍵。其他通話的接通狀態與供應商編號都不能作為依據。
function failedTransferWork({ context, data, route, pending }, receipt) {
  if (pending || route?.group !== 'thread' || !identifier(receipt?.attempt_id) ||
      receipt.attempt_id !== receipt.localAttempt || receipt.checkError || !receipt.caseId ||
      data?.header?.tenant_id !== context.tenant_id || data.header.thread?.id !== route.id ||
      data.header.thread.tenant_id !== context.tenant_id) return;
  const session = data.sessions?.find(s => s.session_id === receipt.sessionId);
  if (session?.channel_type !== 'VOICE' || session.case?.id !== receipt.caseId ||
      session.case.tenant_id !== context.tenant_id) return;
  const failed = receipt.evidence ? receipt.state === 'REQUESTED' && receipt.evidence.status === 'FAILED' &&
    receipt.evidence.connected === false && receipt.evidence.connected_at === null : receipt.state === 'FAILED';
  if (failed) return receipt.attempt_id;
}

// data.operations（services/conversations/timeline_projection.py:1248，與 data.events 一起
// 隨主要的 timeline 讀取回來，不是另一個端點）：依 operation／business_key 去重後的工具操作
// 彙總；transaction_status 目前伺服器固定回 'UNKNOWN'（同檔 1069 行），忠實顯示，不能自己
// 判斷成功或失敗。
function renderOperations(operations) {
  if (!operations?.length) return '';
  return `
  <section class="card">
    <h3>工具操作彙總</h3>
    <ul id="operations-list">${operations.map(op => `<li>${esc(op.operation)}　business_key ${esc(op.business_key)}　work ${esc(op.work_id)}　task ${esc(op.task_id)}　交易狀態 ${esc(op.transaction_status)}</li>`).join('')}</ul>
  </section>`;
}

// claim 側弱證據查核確定生效時沒有 release 的 priorOwnerId 錨點可以自動排除「剛好是別人取得
// 同一個轉移形狀」（已知缺口，見 continuationApplied() 與 maybeContinueWork() 的說明），不能悄悄
// 自動送出一次真正的 work.take-over；改為明確呈現查核結果、交由真人核對目前的 Owner 是否真的是
// 自己之後再按鈕確認，接手原因與查核資訊都還保留在畫面上，不是悄悄消失。
//
// Codex 獨審接續二十二輪重現（第二十三輪）：release 先前查到 lease-evidence 連續 404 達到門檻
// 時會直接自動續辦，理由（404 次數可以獨立確認端點不存在）已經不成立，見
// leaseEvidenceOutcome()／maybeContinueWork() 的說明。release 在 lease-evidence 還沒有查到
// verified:true（pendingLeaseAttempt 仍未解除）時，現在走同一套人工確認：明確呈現「查無強證據、
// 但弱證據已判定轉移形狀吻合」，交由真人核對後決定是否繼續，人工填寫的交還摘要與未完事項同樣
// 保留在畫面上。
function renderContinuationConfirmation(continuation) {
  if (!continuation) return '';
  if (continuation.act === 'claim') {
    return `
  <div class="notice" role="alert">
    claim 查核已確定生效（Owner ${esc(continuation.confirmedOwnerId)}、epoch ${esc(String(continuation.fromEpoch + 1))}），
    但用戶端無法核對這是不是您本人（已知缺口，見 specs/full_v1/application/timeline.md）。
    請先核對上方 Owner 欄位確實是您本人，再決定是否繼續併入既有 Work（work.take-over，原因：
    ${esc(continuation.reason || '')}）。
    <button data-act="confirm-take-over" id="confirm-take-over-btn">確認是本人，繼續 work.take-over</button>
    <button data-act="abandon-take-over" id="abandon-take-over-btn">不是本人，放棄續辦</button>
  </div>`;
  }
  return `
  <div class="notice" role="alert">
    release 的原始操作查核（lease-evidence）目前查不到明確的 verified:true（可能是這個部署尚未
    提供這個查核端點、或查核管道暫時失敗——重複的失敗本身都不足以獨立確認任何一種情況，見
    specs/full_v1/application/timeline.md），但既有弱證據機制（owner_epoch／狀態連續兩次一致
    觀察）已經判定轉移形狀吻合（Owner ${esc(continuation.confirmedOwnerId)}、epoch
    ${esc(String(continuation.fromEpoch + 1))}）。請人工核對後再決定是否繼續交還（work.return-to-ai，
    摘要：${esc(continuation.proposal?.summary || '')}）。
    <button data-act="confirm-return-to-ai" id="confirm-return-to-ai-btn">核對後確認，繼續 work.return-to-ai</button>
    <button data-act="abandon-return-to-ai" id="abandon-return-to-ai-btn">放棄續辦</button>
  </div>`;
}

function workNotifications(route) {
  return route.source === 'notification' ? '' :
    '<button data-act="open-notifications" id="open-notifications-btn">查看工作通知</button>';
}

// 跨登入只剩查核識別時，即使查不到也沒有可重送的接手原因。
function renderWorkCheck({ route, data, phase, workCheck, canRetry }, pending) {
  const check = phase === 'ERROR' ? 'FAILED' : workCheck;
  const reason = pending.action === 'take-over' && pending.body.reason;
  const notice = {
    NOT_FOUND: '尚未查到這次併入 Work 的紀錄。請求可能沒有送達，也可能還在處理中。',
    FAILED: '查核暫時失敗，請稍後重新查核。',
  }[check] || '上一個操作的結果尚未確認，請勿重新送出。';
  return `
  <h2 id="${route.leaseThreadId ? 'home-heading' : 'work-heading'}" tabindex="-1">Work 操作查核中</h2>
  <div class="notice" role="alert">${notice}<button data-act="recheck" id="recheck-btn">重新查核</button></div>
  ${reason ? `<p>接手原因：${esc(reason)}</p>` : ''}
  ${canRetry ? `
  <p class="muted">再次送出會使用同一份租約與原因，已經生效時伺服器會拒絕，不會併入兩次。</p>
  <button data-act="resend-take-over" id="resend-take-over-btn">再次送出併入 Work</button>` : ''}
  ${data?.work_id === route.id ? workNotifications(route) : ''}
  <button data-act="back" id="back-btn">返回</button>
  <button data-act="logout" id="logout-btn">登出</button>`;
}

// Thread 上的操作結果不明。轉接另有以原鍵查核的結果：只有明確「尚未查到」才提供再次送出，而且一定
// 由真人按下。查核成功時不會停在這裡。
const TRANSFER_CHECK = {
  NOT_FOUND: '尚未查到這次轉接的紀錄。請求可能沒有送達，也可能還在處理中，或紀錄有待核對。',
  FAILED: '轉接查核暫時失敗，請稍後重新查核。',
};
function renderUnresolved(pending, transferCheck) {
  const check = transferCheck?.key === pending.key ? transferCheck.outcome : undefined;
  return `<div class="notice" role="alert">${TRANSFER_CHECK[check] || '上一個操作的結果尚未確認，請勿重新送出。'}<button data-act="recheck" id="recheck-btn">重新查核</button></div>
  ${check === 'NOT_FOUND' ? `
  <p class="muted">再次送出會使用原本的識別碼與同一通話，原請求已經成立時伺服器會拒絕，不會轉接兩次。</p>
  <button data-act="resend-transfer" id="resend-transfer-btn">再次送出轉接</button>` : ''}`;
}

function renderThread(state, lastTransferReceipt, pendingConfirmation, continuationRevokedNotice, transferCheck) {
  const { data, actions, pending, error } = state;
  // 送出失敗的當下（#fail()）Interaction 還沒有機會重新讀取投影，此時 state.data 還不存在——
  // 這不是「資料遺失」，是「原本就還沒查到最新結果」，必須先讓真人查核，不能假裝畫面仍完整。
  if (!data) {
    return `
    <h2 id="thread-heading" tabindex="-1">Thread</h2>
    <div class="notice" role="alert">
      上一個操作的結果尚未確認，請勿重新送出。${error ? `（${esc(error.code)}：${esc(error.detail || '')}）` : ''}
      <button data-act="recheck" id="recheck-btn">重新查核</button>
    </div>
    <button data-act="back" id="back-btn">返回</button>
    <button data-act="logout" id="logout-btn">登出</button>`;
  }
  const h = data.header;
  const stuck = pending?.unknown;
  const writable = !pending && state.context.capabilities.includes('workbench:write');
  // 目前不能做的操作留在原位但不能按，欄位也保留。否則接手成立後交還會移到接手的位置，連點的下一下就會
  // 送出交還。用 aria-disabled 而不是 disabled，焦點才能留在剛才操作的按鈕。
  const button = (act, id, label) => `<button id="${id}" ${actions.includes(act)
    ? `data-act="${act}"` : 'aria-disabled="true" aria-describedby="lease-note"'}>${label}</button>`;
  const activeWork = h.active_work;
  const transferTargets = transferable(data.sessions);
  const followup = failedTransferWork(state, lastTransferReceipt);
  // 上次轉接的通話已不在清單時，由真人重新選擇，不自動換成另一通電話。
  const chooseTarget = lastTransferReceipt && !transferTargets.some(s => s.session_id === lastTransferReceipt.sessionId);
  return `
  <h2 id="thread-heading" tabindex="-1">Thread ${esc(h.thread?.id)}</h2>
  ${stuck ? renderUnresolved(pending, transferCheck) : ''}
  ${continuationRevokedNotice ? `<div class="notice" role="alert">${esc(continuationRevokedNotice)}</div>` : ''}
  ${renderContinuationConfirmation(pendingConfirmation)}
  <section class="card">
    <p>租戶 ${esc(h.tenant_id)}　環境 ${esc(h.environment)}</p>
    <p>身分查核：${esc(h.identity?.status)}（${esc(h.identity?.method)}）</p>
    <p>Owner：${esc(h.ownership?.owner?.id)}　${esc(h.ownership?.state)}　epoch ${esc(String(h.ownership?.owner_epoch))}　接通：${h.ownership?.human_connected ? '是' : '否'}</p>
    <p>活動 Case：${esc(h.active_case?.id ?? '無')}（${esc(h.active_case_status)}）　活動 Work：${esc(activeWork?.id ?? '無')}（${esc(h.active_work_status)}）</p>
  </section>
  <section class="card">
    <h3>Session</h3>
    <ul id="sessions-list">${(data.sessions || []).map(renderSession).join('')}</ul>
  </section>
  <section class="card">
    <h3>事件</h3>
    <ol id="events-list">${(data.events || []).map(renderEvent).join('')}</ol>
    ${data.has_omitted_items ? '<p class="muted">部分項目因權限層級被伺服器省略。</p>' : ''}
  </section>
  ${renderOperations(data.operations)}
  <section class="card">
    <h3>相關資料</h3>
    <button data-act="view-citations" id="view-citations-btn">查看引用</button>
    <button data-act="view-receipts" id="view-receipts-btn">查看送達收據</button>
    <button data-act="view-audio" id="view-audio-btn">查看錄音存取狀態</button>
  </section>
  <section class="card" id="actions-panel">
    <h3>操作</h3>
    ${writable ? `
      <p id="lease-note" class="muted">${leaseNote(state.context, h.ownership)}</p>
      <div class="row">
        ${button('claim', 'claim-btn', '接手（claim）')}
        ${activeWork ? `
          <label for="take-over-reason">接手後併入既有 Work（work.take-over）的原因</label>
          <input id="take-over-reason" value="inbox" required aria-describedby="claim-error">
          <span id="claim-error" role="alert"></span>` : ''}
      </div>
      <div class="row">
        ${button('release', 'release-btn', '交還（release）')}
        ${activeWork ? `
          <label for="return-summary">交還給 AI 的摘要（work.return-to-ai 的 ai_proposal.summary）</label>
          <textarea id="return-summary" rows="2"></textarea>
          <label for="return-unresolved">尚未完成的事項（每行一項）</label>
          <textarea id="return-unresolved" rows="2"></textarea>` : ''}
      </div>
      <div class="row">
        <label for="reply-causation">回覆對象（旅客訊息）</label>
        <select id="reply-causation">${inboundOptions(data.events)}</select>
        <label for="reply-text">回覆內容</label>
        <textarea id="reply-text" rows="2"></textarea>
        ${button('reply', 'reply-submit', '送出回覆')}
      </div>
      <div class="row">
        <label for="transfer-session">轉接的 session（僅列可轉接：ACTIVE 的語音渠道）</label>
        ${transferTargets.length
          ? `<select id="transfer-session">${chooseTarget ? '<option value="">請選擇要轉接的通話</option>' : ''}${transferTargets.map(s => `<option value="${esc(s.session_id)}">${esc(s.session_id)}</option>`).join('')}</select>
             <button data-act="transfer" id="transfer-submit">送出轉接</button>`
          : '<p class="muted">目前沒有可轉接的語音 session。</p>'}
        ${renderTransferReceipt(lastTransferReceipt)}
      </div>` : '<p class="muted">目前身分或狀態沒有可操作的項目。</p>'}
    ${followup ? `<button data-act="open-work" data-item="${esc(followup)}" id="open-work-${esc(followup)}">查看未接通的跟催工作</button>` : ''}
  </section>
  <button data-act="recheck" id="thread-refresh-btn">重新整理</button>
  <button data-act="back" id="back-btn">返回</button>
  <button data-act="logout" id="logout-btn">登出</button>
  `;
}

// evidence_links 的真實形狀（services/conversations/timeline_projection.py:994-1007，對照
// tests/full_v1/workbench/test_timeline_projection.py 的夾具）沒有 `id` 欄位——link.evidence_ref
// 才是指向證據本體的 {tenant_id,id} 參照（schema 1.0 的舊連結甚至整個沒有 evidence_ref），
// link.source 才是來源中繼資料（purpose／usage／external_ref…）。先前讀 l.id 永遠是
// undefined，不是忠實呈現、是讀錯欄位。
function renderCitationLink(l) {
  const ref = l.evidence_ref ? esc(l.evidence_ref.id) : '（schema 1.0 連結，無 evidence_ref）';
  const purpose = l.source?.purpose ? `　${esc(l.source.purpose)}` : '';
  return `${ref}${purpose}（${esc(VISIBILITY_LABEL[l.visibility] || l.visibility)}）`;
}

function renderCitations(state, threadId) {
  const citations = state.data?.citations || [];
  return `
  <h2 id="citations-heading" tabindex="-1">Thread ${esc(threadId)} · 引用</h2>
  <section class="card">
    <ul>${citations.length ? citations.map(c => `<li>${esc(c.event_id)}　引用：${c.links?.length ? c.links.map(renderCitationLink).join('、') : '（無）'}</li>`).join('') : '<li class="muted">沒有引用</li>'}</ul>
  </section>
  <button data-act="back" id="back-btn">返回 Thread</button>`;
}

// receipts 是異質清單（services/application/threads.py:219-233）：真正的回覆送達收據有
// reply_event_id／attempt_id／status／received_at；但 TOOL_RECEIPT／DELIVERY 這兩種事件型別
// 是直接把投影過的原始事件塞進同一個陣列，鍵名是 event_id／event_type，沒有 reply_event_id
// 也沒有 attempt_id——先前一律用 reply 收據的讀法顯示，這兩種事件只會看到空欄，不是真的
// 沒有收據內容可顯示。
function renderReceiptItem(r) {
  if (r.reply_event_id) {
    return `<li>${esc(r.reply_event_id)}　${esc(r.event_type)}　attempt ${esc(r.attempt_id)}　${esc(r.status)}　${esc(r.received_at || '')}</li>`;
  }
  if (r.event_type === 'TOOL_RECEIPT') {
    return `<li>工具收據 ${esc(r.event_id)}　operation ${esc(r.operation)}　business_key ${esc(r.business_key)}　work ${esc(r.work?.id)}　task ${esc(r.task?.id)}</li>`;
  }
  if (r.event_type === 'DELIVERY' && r.delivery) {
    return `<li>送達收據 ${esc(r.event_id)}　attempt ${esc(r.delivery.attempt)}　${esc(r.delivery.status)}${r.delivery.external_ref ? `　外部編號 ${esc(r.delivery.external_ref)}` : ''}</li>`;
  }
  return `<li>${esc(r.event_id ?? r.reply_event_id)}　${esc(r.event_type)}</li>`;
}

function renderReceipts(state, threadId) {
  const receipts = state.data?.receipts || [];
  return `
  <h2 id="receipts-heading" tabindex="-1">Thread ${esc(threadId)} · 送達收據</h2>
  <section class="card">
    <ul>${receipts.length ? receipts.map(renderReceiptItem).join('') : '<li class="muted">沒有送達收據</li>'}</ul>
  </section>
  <button data-act="back" id="back-btn">返回 Thread</button>`;
}

function renderAudio(state, threadId) {
  const sessions = state.data?.sessions || [];
  return `
  <h2 id="audio-heading" tabindex="-1">Thread ${esc(threadId)} · 錄音存取狀態</h2>
  <section class="card">
    <ul>${sessions.length ? sessions.map(s => `<li>${esc(s.session_id)}　${esc(audioLine(s.audio))}</li>`).join('') : '<li class="muted">沒有 session</li>'}</ul>
  </section>
  <button data-act="back" id="back-btn">返回 Thread</button>`;
}

// 必要處理事項：待商家決定的訂位與退款。內容與選項全部取自伺服器，這裡只負責呈現與送出選項。
// 視覺稿尚未交付，沿用 Thread 畫面的樣式，待設計審查。
const DECISION_KIND = { booking: '訂位', refund: '退款' };
const DECISION_STATUS = {
  PENDING: '等待決定', APPROVED: '已同意', REJECTED: '已拒絕', EXPIRED: '已過期，不能再決定',
  CHANGED: '內容已變更，不能沿用這份內容決定', REVOKED: '原同意已撤回', SUPERSEDED: '已有新版本，不能沿用這份內容決定',
};
// 決定成立不等於外部已完成。
const DECISION_NEXT = {
  booking: '決定已記錄。訂位是否成立仍以供應商的查核結果為準。',
  refund: '決定已記錄。退款仍須旅客確認，款項是否退回以原付款渠道的查核結果為準。',
};
const amountOf = (d, value = d.amount) => `${esc(value)} ${esc(d.currency)}（最小單位）`;
const deadline = (value, timeZone) => `<time datetime="${esc(value)}">${esc(new Date(value).toLocaleString('zh-TW', { timeZone, year: 'numeric',
  month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false, timeZoneName: 'short' }))}</time>`;

function renderDecisions(state) {
  const { items, unavailable, paused } = state.data;
  const writable = state.context.capabilities.includes('workbench:write');
  return `
  <h2 id="decisions-heading" tabindex="-1">必要處理事項</h2>
  ${items.length ? `<section class="card"><ul id="decisions-list">${items.map(d => `<li>
    <h3>${DECISION_KIND[d.kind] ?? esc(d.kind)}　${amountOf(d)}</h3>
    <p>${esc(d.reason)}</p>
    <p class="muted">期限 ${deadline(d.expires_at)}</p>
    ${writable ? `<button data-act="open-decision" data-item="${esc(d.id)}" id="open-decision-${esc(d.id)}">查看並決定${DECISION_KIND[d.kind] ?? ''}</button>` : ''}
  </li>`).join('')}</ul></section>` : unavailable || paused ? '' : '<p id="decisions-empty">目前沒有需要您決定的訂位或退款。</p>'}
  ${unavailable ? `<p class="notice" id="decisions-unavailable">${items.length ? '另' : ''}有 ${esc(String(unavailable))} 筆的原報價或試算無法核對，不能在這裡決定。須重新報價或重新試算。</p>` : ''}
  ${paused ? `<p class="notice" id="decisions-paused">${items.length || unavailable ? '另' : ''}有 ${esc(String(paused))} 筆因渠道暫停而無法處理。渠道恢復後，請重新整理再查看。</p>` : ''}
  ${items.length && !writable ? '<p class="muted">目前身分只能查看，不能決定。</p>' : ''}
  <button data-act="recheck" id="decisions-refresh-btn">重新整理</button>
  <button data-act="back" id="back-btn">返回</button>
  <button data-act="logout" id="logout-btn">登出</button>`;
}

function decisionPanel(options, action) {
  return `
  <section class="card" id="decision-panel">
    <fieldset>
      <legend>請選擇一項決定</legend>
      ${options.map((o, i) => `<label class="choice" for="decision-option-${i}"><input type="radio" name="decision-option" id="decision-option-${i}">${esc(o.description)}</label>`).join('')}
    </fieldset>
    <button data-act="${action}" id="${action}-btn">送出決定</button>
  </section>`;
}

function renderDecision(state, notice) {
  const { data: d, actions, context } = state;
  if (!d) { // 送出後結果不明。重讀之前沒有可信的內容可以顯示。
    return `
    <h2 id="decision-heading" tabindex="-1">決定</h2>
    <div class="notice" role="alert">這次決定的結果尚未確認，請勿重新送出。<button data-act="recheck" id="recheck-btn">重新查核</button></div>
    <button data-act="back" id="back-btn">返回</button>
    <button data-act="logout" id="logout-btn">登出</button>`;
  }
  const kind = DECISION_KIND[d.kind] ?? '';
  // 其他狀態的決策不屬於這份內容，所選的選項不是這一筆的決定。
  const chosen = ['APPROVED', 'REJECTED', 'REVOKED'].includes(d.status) &&
    d.options?.find(o => o.option_id === d.selected_option_id);
  const pending = d.status === 'PENDING';
  return `
  <h2 id="decision-heading" tabindex="-1">${kind}決定</h2>
  ${notice ? `<div class="notice" role="alert" id="decision-notice">${esc(notice)}</div>` : ''}
  <section class="card">
    <p id="decision-status"><span class="badge ${pending ? 'wait' : 'gray'}">${esc(DECISION_STATUS[d.status] ?? d.status)}</span></p>
    ${chosen ? `<p>決定內容：${esc(chosen.description)}${d.decided_by ? `（${d.decided_by === context.actor_id ? '由您決定' : `由 ${esc(d.decided_by)} 決定`}）` : ''}</p>` : ''}
    ${['APPROVED', 'REJECTED'].includes(d.status) ? `<p>${d.status === 'APPROVED' ? DECISION_NEXT[d.kind] ?? '' : '決定已記錄，不會執行這筆操作。'}</p>` : ''}
    <dl>
      <dt>原因</dt><dd>${esc(d.reason)}</dd>
      <dt>證據摘要</dt><dd>${esc(d.evidence_summary)}</dd>
      <dt>影響</dt><dd>${esc(d.impact)}</dd>
      <dt>金額</dt><dd>${amountOf(d)}</dd>
      ${d.kind === 'refund' ? `<dt>需裁量額</dt><dd>${amountOf(d, d.discretionary)}</dd>` : ''}
      <dt>期限</dt><dd>${deadline(d.expires_at)}</dd>
      <dt>工作</dt><dd>${esc(d.work_id)}（${esc(d.work_status)}）</dd>
    </dl>
    <p class="muted">內容版本 ${esc(String(d.revision))}　${esc(d.payload_hash)}</p>
  </section>
  ${actions.includes('choose') ? decisionPanel(d.options, 'choose') : pending ? '<p>只有店長可以決定，請交給店長處理。</p>' : ''}
  <button data-act="recheck" id="decision-refresh-btn">重新整理</button>
  <button data-act="back" id="back-btn">返回</button>
  <button data-act="logout" id="logout-btn">登出</button>`;
}

const WORK_STATUS = {
  DRAFT: '草稿', WAITING_INPUT: '等待補件', WAITING_DECISION: '等待決定', RUNNING: '執行中',
  WAITING_EXTERNAL: '等待外部回覆', VERIFYING: '查核中', PARTIAL: '部分完成',
  COMPLETED: '已完成', FAILED: '未成功', CANCELLED: '已取消',
};
const CHANNEL_STATUS = {
  not_started: '尚未開始', pending: '等待查核', live: '已確認生效', rejected: '未通過', cancelled: '已取消',
};
const NOTIFICATION_SLOT = {
  VOUCHER: '憑證', CONFIRMATION: '訂位確認', PRE_TRIP: '行前提醒', PICKUP: '接送提醒',
  FOLLOW_UP: '後續提醒', CHANGE: '變更通知', CANCELLATION: '取消通知',
};
const NOTIFICATION_STATUS = {
  PENDING: '尚未派送', QUEUED: '已排入派送', UNKNOWN: '送達結果未知', ACCEPTED: '已受理，尚未確認送達', FAILED: '派送失敗', DELIVERED: '已送達',
};
const NOTIFICATION_NEXT = {
  NONE: '無待辦', SCHEDULED: '已排定派送', WAIT: '等待送達回執', RECONCILE: '先查核原派送，請勿重送',
  SEND: '等候派送', RESEND_NOTIFICATION: '待補送通知', SUPERSEDED: '已由新版本取代', REVIEW_ALTERNATIVE: '需要人工檢視替代方式',
};

const NOTICE_WRITES = { 'mark-read': '標為本人已讀', snooze: '暫緩本人提醒至預定派送時間' };

function renderNotifications({ phase, data, context, route, actions, pending, canRetry }) {
  const items = data?.items ?? [];
  const personal = items.length > 0 && items.every(n => n.attention);
  const unread = items.filter(n => n.attention?.state === 'UNREAD').length;
  return `
  <h2 id="notifications-heading" tabindex="-1">工作通知</h2>
  <p class="muted">店家 ${esc(context.tenant_id)}　工作 ${esc(route.id)}</p>
  ${phase === 'UNAVAILABLE' ? '<p role="alert">目前無法讀取通知，請稍後重新查核。</p>' :
    phase === 'EMPTY' ? '<p>此工作目前沒有通知。</p>' :
    `<p>送達與已讀分開記錄。請開啟原工作查看處理結果。</p>
    ${personal ? `<p role="status">本人未讀 ${unread} 則。個人註記不會改變派送時間、收件人回執或工作進度。</p>` : ''}
    ${pending?.unknown ? `<p role="alert">上次個人註記結果尚未確認，請核對最新提醒。</p>
      ${canRetry ? '<button data-act="resend-attention" id="resend-attention-btn">重試原註記</button>' : ''}` : ''}
    <ul>${items.map(n => `<li class="card">
      <h3>${esc(NOTIFICATION_SLOT[n.slot] ?? n.slot)}　${n.required ? '必要通知' : '一般通知'}</h3>
      ${n.due_at ? `<p>預定派送時間 ${deadline(n.due_at)}</p>` : ''}
      <p><span class="badge">${esc(NOTIFICATION_STATUS[n.status])}</span>　收件人回執　${n.read ? '已讀' : '未讀'}</p>
      <p>派送 ${Object.keys(n.attempts).length} 次，回執 ${Object.keys(n.receipts).length} 筆</p>
      ${n.unlinked?.length || n.quarantined?.length ? '<p>部分回執尚待核對。</p>' : ''}
      <p>後續處理　${esc(NOTIFICATION_NEXT[n.next_action] ?? n.next_action)}</p>
      ${n.attention ? `<p>${n.attention.state === 'SNOOZED' ? '本人暫緩至 ' + deadline(n.attention.until) :
        n.attention.state === 'READ' ? '本人已讀' : '本人未讀'}</p>
      ${Object.entries(NOTICE_WRITES).filter(([act]) => actions.includes(act) && canMarkNotification(data, act,
        { notification_id: n.notification_id, if_match_version: n.attention.version })).map(([act, label]) =>
        `<button data-act="${act}" data-item="${esc(n.notification_id)}" id="${act}-${esc(n.notification_id)}">${label}</button>`).join('')}` : ''}
      <button data-act="open-notified-work" data-item="${esc(n.notification_id)}" id="open-notified-work-${esc(n.notification_id)}"
        aria-label="從${esc(NOTIFICATION_SLOT[n.slot] ?? n.slot)}查看原工作">查看原工作</button>
    </li>`).join('')}</ul>`}
  <button data-act="recheck" id="recheck-btn">重新查核</button>
  <button data-act="back" id="back-btn">返回工作詳情</button>
  <button data-act="logout" id="logout-btn">登出</button>`;
}

function readyForReview(work) {
  return work.work_type === 'SERVICE_REVISION' && work.status === 'WAITING_INPUT' &&
    (work.waiting_input?.missing_fields ?? work.missing_fields)?.length === 0;
}

function workStatus(work) {
  if (work.status === 'COMPLETED' && (work.completed === false || work.view_state === 'PARTIAL')) return '仍有項目待核對';
  if (readyForReview(work)) return '補件已齊，等待送審';
  return WORK_STATUS[work.status] ?? work.status;
}

const TASK_STATUS = {
  NEW: '尚未開始', VALIDATING: '檢查中', READY: '待執行', EXECUTING: '執行中', WAITING: '已受理，等待外部處理',
  VERIFYING: '驗證中', UNKNOWN: '結果未知，先查核原操作', DONE: '已核對', FAILED: '未成功',
  CANCELLED: '已取消', PARTIAL: '部分完成',
};
const TASK_OPERATION = {
  'publication.update': '發布變更', 'publication.read': '查核發布', 'notification.send': '派送通知',
  'booking.create': '建立訂位', 'booking.cancel': '取消訂位', 'refund.create': '原路退款',
};
const ATTEMPT_KIND = { DISPATCH: '送出', RECONCILE: '查回', VERIFY: '驗證' };
const OUTCOME = { SUCCEEDED: '成功', FAILED: '未成功', UNKNOWN: '結果未知', PENDING: '已受理，等待外部處理' };
const ACTOR = { AI_AGENT: '助理', EMPLOYEE: '商家人員', HUMAN_MERCHANT: '商家人員', SYSTEM: '系統', CUSTOMER: '旅客', PARTNER: '合作渠道' };
const ENVIRONMENT = { SANDBOX: '測試環境', MOCK: '模擬環境', PRODUCTION: '正式環境' };
const actorLabel = actor => esc(ACTOR[actor?.actor_kind] ?? actor?.actor_kind ?? '尚未指定');

function channelProgress(data) {
  const channels = Object.entries(data?.channels ?? {});
  if (!channels.length) return '';
  const verified = channels.filter(([, status]) => status === 'live').length;
  return `<p>渠道 ${verified}/${channels.length} 已核對生效</p>
    <ul>${channels.map(([channel, status]) =>
      `<li>${esc(channel)}　${esc(CHANNEL_STATUS[status] ?? status)}</li>`).join('')}</ul>`;
}

const CONTROL_LABEL = { ACTIVE: '已啟用', PAUSED: '已暫停', STOPPED: '已停止' };
const CONTROL_ACTION = { ACTIVE: '恢復排程', PAUSED: '暫停排程', STOPPED: '停止排程（無法恢復）',
  REPORT_MANUAL: '回報已在原系統處理' };
const PATCH_LABEL = { title: '標題', description: '說明', listed: '上下架', sales_terms: '銷售條件', assets: '素材摘要' };
const SCHEDULE_STATE = {
  SCHEDULED: '已排定', PENDING: '等待外部回覆', UNKNOWN: '結果未知', CANCELLED: '已取消',
  SENT: '已送出', DONE: '本次已完成',
};

function renderManual(m) {
  if (!m) return '';
  if (m.state === 'SOURCE_REQUIRED') return '<p>尚未取得可核實的原渠道識別，請先核對來源。</p>';
  if (m.state === 'RESTRICTED') return '<p>原渠道的授權或批准條件已改變，請重新核對。</p>';
  const label = { MANUAL_REQUIRED: '請由有權人員在原系統處理', AWAITING_VERIFICATION: '已收到人工回報，待渠道查回',
    VERIFIED: '原渠道已獨立核對', DIFFERENT: '原渠道現況與批准內容不同，請核對差異' };
  return `<h4>${label[m.state]}</h4>
    <p>原系統識別 ${esc(m.source)}　${esc(ENVIRONMENT[m.environment])}　帳號 ${esc(m.connector_account_id)}</p>
    <p>服務 ${esc(m.service_id)}　核准版本 ${esc(m.target_version)}　期限 ${deadline(m.expires_at)}</p>
    <dl>${Object.entries(m.target).map(([k, value]) =>
      `<dt>${PATCH_LABEL[k]}</dt><dd>${k === 'listed' ? (value ? '上架' : '下架') :
        esc(k === 'assets' ? value.join('、') : value)}</dd>`).join('')}</dl>
    <p>${esc(m.verification)}</p>
    ${m.report ? `<p>人工證據 ${esc(m.report.ref)}　回報時間 ${deadline(m.report.reported_at)}</p>` : ''}
    ${m.readback ? `<p>渠道查回證據 ${esc(m.readback.id)}　驗證時間 ${deadline(m.readback.verified_at)}</p>` : ''}`;
}

function renderPeriod(rule) {
  const action = { DISPATCH: '核對批准後發布', CHECK: '查核原渠道', RECONCILE: '查回已送出的操作' };
  const outcome = { LIVE: '已核對生效', MATCH: '與批准內容相符', DIFFERENT: '與批准內容不同',
    UNVERIFIED: '缺少可驗證結果', BLOCKED: '執行受阻', PENDING: '等待渠道審核', UNKNOWN: '結果未知', FAILED: '已確認失敗' };
  const { source, timezone, interval_seconds: seconds, last_result: last } = rule;
  const frequency = seconds % 3600 === 0 ? `${seconds / 3600} 小時` :
    seconds % 60 === 0 ? `${seconds / 60} 分鐘` : `${seconds} 秒`;
  return `<p>${rule.mode === 'UPDATE' ? '發布一次，生效後持續查核' : '僅查核原渠道'}　每 ${frequency}　
    ${rule.notify === 'EXCEPTIONS' ? '異常時通知' : '彙入摘要'}</p>
    <p>${source ? `系統來源 ${esc(source.id)}　來源版本 ${source.revision}` : '原批准或來源待核對'}　核准版本 ${rule.target_version}</p>
    <p>時區 ${esc(timezone)}　規則期限 ${deadline(rule.expires_at, timezone)}</p>
    ${rule.next_action ? `<p>下次預定${action[rule.next_action]}　${deadline(rule.next_at, timezone)}</p>` :
      '<p>目前沒有下一次預定動作。</p>'}
    ${last ? `<p>最近結果　${action[last.action]}　${outcome[last.outcome]}　${deadline(last.at, timezone)}</p>` :
      '<p>尚無執行結果。</p>'}`;
}

function renderSchedule(task, actions) {
  const s = task.schedule;
  if (!s) return '';
  const id = esc(task.task_id);
  const allowed = actions.includes('schedule') ? scheduleCommands(task) : [];
  return `<p>排程${esc(CONTROL_LABEL[s.control] ?? s.control)}　${esc(SCHEDULE_STATE[s.schedule_state] ?? s.schedule_state)}</p>
    ${s.rule ? renderPeriod(s.rule) : s.due_at ? `<p>${s.control === 'ACTIVE' && s.schedule_state === 'SCHEDULED' ? '下次預定時間' : '原定時間'} ${deadline(s.due_at)}</p>` : ''}
    ${s.reconcile ? '<p>已送出的操作仍須查核。</p>' : ''}
    ${renderManual(s.manual)}
    ${allowed.length ? `<label for="schedule-command-${id}">${esc(task.channel)} 排程操作</label>
      <select id="schedule-command-${id}"><option value="">請選擇操作</option>
        ${allowed.map(command => `<option value="${command}">${CONTROL_ACTION[command]}</option>`).join('')}
      </select>
      ${allowed.includes('REPORT_MANUAL') ? `<label for="schedule-evidence-${id}">回報時填寫原系統證據識別</label>
        <input id="schedule-evidence-${id}" maxlength="128" autocomplete="off">
        <p class="muted">只留下人工證據，仍待渠道獨立查回。請勿輸入網址、憑證或客戶資料。</p>` : ''}
      ${allowed.some(c => c !== 'REPORT_MANUAL') ? '<p class="muted">只影響後續觸發。恢復後仍須重新核對發布條件。</p>' : ''}
      <button data-act="schedule" data-item="${id}" id="schedule-${id}">確認${esc(task.channel)}排程操作</button>` : ''}`;
}

function renderProgress(data, actions) {
  const wait = data.waiting_external, partial = data.partial_summary;
  const record = data.completion_record;
  const evidence = data.completion_evidence ?? data.evidence ?? [];
  const tasks = new Map((data.tasks ?? []).map(task => [task.id, task]));
  for (const task of data.publication_tasks ?? []) tasks.set(task.task_id, { ...tasks.get(task.task_id), ...task });
  for (const [id, attempts] of Object.entries(data.attempts ?? {})) {
    if (attempts.length && !tasks.has(id)) tasks.set(id, {});
  }
  const taskName = id => {
    const task = tasks.get(id);
    if (!task?.operation) return `分項 ${esc(id)}`;
    return [task.channel, TASK_OPERATION[task.operation] ?? task.operation].filter(Boolean).map(esc).join('　');
  };
  const actor = wait?.responsible ?? data.waiting_input?.requested_from ?? data.owner;
  const matchingTasks = states => [...tasks].filter(([id, t]) => states.includes(t.status) &&
    !data.reconcile?.includes(id) && !t.schedule?.reconcile).map(([id]) => taskName(id));
  const unsent = matchingTasks(['NEW', 'VALIDATING', 'READY']);
  const done = matchingTasks(['DONE']);
  const progress = `
    ${actor ? `<p>接續處理　${actorLabel(actor)}</p>` : ''}
    ${data.completion_conditions?.length ? `<h3>完成條件</h3><ul>${data.completion_conditions.map(condition =>
      `<li>${esc(condition)}</li>`).join('')}</ul>` : ''}
    ${wait ? `<p class="notice">${wait.waiting_reason === 'RESULT_UNKNOWN' ? '外部結果未知，請先查核原操作，勿重送。' :
      '外部已受理，等待處理結果。'}${wait.next_check_at ? `下次查核 ${deadline(wait.next_check_at)}` : ''}</p>` : ''}
    ${partial ? `<p>截至 ${deadline(partial.as_of)}，已完成 ${partial.completed_items.map(esc).join('、')}</p>
      <ul>${partial.incomplete_items.map(item => `<li>${esc(item.item)} 尚未完成，${esc(item.reason)}
        ${item.follow_up_work_ref ? `　後續工作 ${esc(item.follow_up_work_ref.id)}` : ''}</li>`).join('')}</ul>` : ''}
    ${data.failure ? `<p>未成功原因　${esc(data.failure.reason)}</p>` : ''}
    ${data.cancellation ? `<p>取消原因　${esc(data.cancellation.reason)}</p>` : ''}
    ${data.stop_requested ? '<p class="notice">已記錄停止要求。已生效的變更保留，已送出的操作繼續查核。</p>' : ''}
    ${actions.includes('stop') && unsent.length ? `<p>未送出，停止時將取消　${unsent.join('、')}</p>` : ''}
    ${data.reconcile?.length ? `<p>已送出，仍須查核　${data.reconcile.map(taskName).join('、')}</p>` : ''}
    ${actions.includes('stop') && done.length ? `<p>已完成，停止後保留　${done.join('、')}</p>` : ''}
    ${(data.escalations ?? []).map(e => `<p>${e.status === 'RESOLVED' ? '已處理' : '需要人工處理'}　${esc(e.reason)}
      （${actorLabel(e.owner)}，期限 ${deadline(e.due_at)}）</p>`).join('')}
    ${data.segments?.length ? `<h3>供應分項　${esc(data.supply_label)}</h3><ul>${data.segments.map(s =>
      `<li>${esc(s.id)}　第 ${esc(s.revision)} 版　${s.status === 'CONFIRMED' ? '已確認' : esc(s.status)}
        ${s.evidence_id ? `　證據 ${esc(s.evidence_id)}` : '　尚無查核證據'}
        ${data.impacts?.[s.id] ? `<p>${esc(data.impacts[s.id])}</p>` : ''}</li>`).join('')}</ul>` : ''}
    ${data.notifications?.length ? `<h3>通知進度</h3><ul>${data.notifications.map(n =>
      `<li>${n.required_for_completion ? '必要通知' : '一般通知'}　${esc(n.channel)}　${esc(NOTIFICATION_STATUS[n.status] ?? n.status)}
        ${n.evidence_id ? `證據 ${esc(n.evidence_id)}` : '尚無送達證據'}</li>`).join('')}</ul>` : ''}
    ${tasks.size ? `<h3>分項進度</h3><ul>${[...tasks].map(([id, task]) => {
      const observations = task.observations ?? (data.attempts?.[id] ?? []).flatMap(a =>
        (a.observations.length ? a.observations : [{}]).map(o => ({ ...o, attempt_kind: a.attempt_kind,
          attempt_no: a.attempt_no, started_at: a.started_at })));
      return `<li><strong>${taskName(id)}</strong>　${esc(TASK_STATUS[task.status] ?? task.status)}
        ${renderSchedule(task, actions)}
        ${observations.length ? `<ol>${observations.map(o => `<li>第 ${esc(o.attempt_no)} 次
          ${esc(ATTEMPT_KIND[o.attempt_kind] ?? o.attempt_kind)}
          ${o.started_at ? deadline(o.started_at) : ''}
          ${o.outcome ? `　${esc(OUTCOME[o.outcome] ?? o.outcome)}` : '尚無回覆'}
          ${o.observed_at ? `　觀測 ${deadline(o.observed_at)}` : ''}</li>`).join('')}</ol>` : ''}
      </li>`;
    }).join('')}</ul>` : ''}
    ${evidence.length ? `<h3>查核證據</h3><ul>${evidence.map(e => `<li>
      ${e.task_id ? taskName(e.task_id.id ?? e.task_id) : '整件工作'}　
      ${e.evidence_type === 'CHANNEL_PUBLICATION_READBACK' ? '渠道發布查回' : esc(e.evidence_type)}
      ${esc(ENVIRONMENT[e.environment] ?? e.environment)}
      ${e.source_revision ? `來源版本 ${esc(e.source_revision)}` : ''}
      ${e.observed_at ? `觀測 ${deadline(e.observed_at)}` : ''}
      ${e.verified_at ? `驗證 ${deadline(e.verified_at)}` : ''}
      <p class="muted">證據 ${esc(e.id)}${record?.evidence_refs.some(ref => ref.id === e.id) ? '　已列入完成紀錄' : ''}</p>
    </li>`).join('')}</ul>` : ''}
    ${record ? `<p>完成時間 ${deadline(record.completed_at)}　驗證版本 ${esc(record.verifier_version)}</p>` : ''}`;
  return progress.trim() ? `<section class="card">${progress}</section>` : '';
}

function canOpenProposal({ route, data, context }) {
  return ['home', 'works', 'search'].includes(route?.group) && !route.draftId && !!data?.items && data.view_state !== 'UNAVAILABLE' &&
    context.subject_kind === 'MERCHANT_USER' && context.capabilities.includes('workbench:write');
}

const WORK_KIND = { BOOKING: '訂位', SERVICE_REVISION: '服務改版', IMPROVEMENT: '改善', VOICE_TRANSFER_FOLLOWUP: '語音轉接跟催' };
const searchField = k => ({ q: 'work-query', work_type: 'work-type' }[k] ?? 'work-' + k.replace('_', '-'));

function searchFilters(query) {
  return Object.entries(WORK_SEARCH).map(([k, label]) => {
    const id = searchField(k), value = query[k] ?? '';
    const title = `<label for="${id}">${k === 'q' ? '搜尋' : ''}${label}</label>`;
    if (k === 'status' || k === 'work_type') {
      const labels = k === 'status' ? WORK_STATUS : WORK_KIND;
      return title + `<select id="${id}"><option value="">全部</option>${Object.entries(labels).map(([code, name]) =>
        `<option value="${code}"${value === code ? ' selected' : ''}>${name}</option>`).join('')}</select>`;
    }
    return title + `<input type="${k === 'date' ? 'date' : 'search'}" id="${id}" value="${esc(value)}" autocomplete="off">`;
  }).join('');
}

function renderWorks(state) {
  const { route, data, context, phase } = state;
  const count = status => data.items.filter(w => w.status === status && !readyForReview(w)).length;
  const unavailable = phase === 'UNAVAILABLE', partial = phase === 'PARTIAL';
  return `
  <h2 id="works-heading" tabindex="-1">工作清單</h2>
  <p class="muted">店家 ${esc(context.tenant_id)}</p>
  ${unavailable ? '<p role="alert">暫時無法讀取工作，請重新查核。</p>' :
    `${partial ? '<p role="status">目前只取得部分結果，請稍後重新查核。</p>' : ''}
    ${data.items.length ? `<p>本頁 ${data.items.length} 項工作，待補件 ${count('WAITING_INPUT')} 項，待決定 ${count('WAITING_DECISION')} 項，查核中 ${count('VERIFYING')} 項。</p>` : ''}`}
  ${canOpenProposal(state) ? '<button data-act="open-proposal" id="open-proposal-btn">交代服務改版</button>' : ''}
  <section class="card">
    ${searchFilters(route.query ?? {})}
    <p class="muted">渠道與原訂單號須完整相符，可輸入供應商訂單號或訂單識別。</p>
    <button data-act="search-works" id="search-works-btn">搜尋</button>
    ${unavailable ? '' : data.items.length ? `<ul>${data.items.map(w => `<li>
      <h3>${esc(w.objective)}</h3>
      <p><span class="badge">${esc(workStatus(w))}</span>　${esc(w.work_id)}</p>
      ${!w.matched_by && w.updated_at ? `<p>更新於 ${deadline(w.updated_at)}</p>` : ''}
      ${w.input_due_at && !readyForReview(w) ? `<p>補件期限 ${deadline(w.input_due_at)}</p>` : ''}
      ${w.decision_card?.expires_at ? `<p>決定期限 ${deadline(w.decision_card.expires_at)}</p>` : ''}
      ${w.matched_by ? `<p>${esc(WORK_KIND[w.work_type] ?? w.work_type)}　符合${Object.keys(WORK_SEARCH)
        .filter(k => w.matched_by.includes(k)).map(k => WORK_SEARCH[k]).join('、')}</p>
        ${w.updated_at ? `<p>更新於 ${deadline(w.updated_at)}　渠道 ${esc(w.channels?.join('、') || '尚無紀錄')}</p>` : ''}` : ''}
      ${w.work_status?.work_id === w.work_id ? channelProgress(w.work_status) : ''}
      <button data-act="open-work" data-item="${esc(w.work_id)}" id="open-work-${esc(w.work_id)}"
        aria-label="查看工作 ${esc(w.objective || w.work_id)}">查看工作</button>
    </li>`).join('')}</ul>` : partial ? '' : `<p>${route.group === 'search' ? '沒有符合的工作。' : '目前沒有工作。'}</p>`}
    ${!unavailable && data.next_cursor ? '<button data-act="next-works" id="next-works-btn">下一頁</button>' : ''}
    ${route.draftId ? '' : '<button data-act="recheck" id="recheck-btn">重新查核</button>'}
  </section>
  ${route.group === 'home' ? '' : `<button data-act="back" id="back-btn">返回</button>
  <button data-act="logout" id="logout-btn">登出</button>`}`;
}

const PROPOSAL_DRAFT = 'service-revision';
const PROPOSAL_REQUIRED = {
  case: '案件', due: '補件期限', name: '服務名稱', merchant: '發布內容', amount: '金額', currency: '幣別',
  scale: '幣別量尺參考', duration: '服務時間', capacity: '人數上限', times: '可用時段', note: '現場說明',
};
const PROPOSAL_FIELDS = ['intent', ...Object.keys(PROPOSAL_REQUIRED)];
const PROPOSAL_CHANNELS = ['WEB', 'PARTNER'];
const PROPOSAL_ERRORS = {
  case_id: '請選擇目前可用的案件。', due_at: '請填寫晚於現在的補件期限。',
  name: '請填寫 1 至 200 字的服務名稱。', content: '請填寫 10 至 4,000 字的發布原文。',
  price: '請核對最小單位金額（正整數）、三碼大寫幣別與幣別量尺參考。',
  capacity: '請填寫 1 至 8 人的整數人數。', duration_minutes: '請填寫 15 至 300 分鐘的整數時間。',
  available_times: '請填寫 1 至 200 字的可用時段。', onsite_note: '請填寫 1 至 200 字的現場說明。',
  channels: '請選擇至少一個發布渠道。',
};

// 交代只留在 Interaction 草稿。既有服務要求 merchant_text 與對外發布內容逐字相同。
function proposalBody(d) {
  const due = new Date(d.due);
  return { case_id: d.case, due_at: due.getTime() > Date.now() ? due.toISOString() : '', merchant_text: d.merchant,
    fields: { name: d.name, content: d.merchant,
      price: { amount_minor_units: d.amount, currency: d.currency, currency_scale_ref: d.scale },
      duration_minutes: Number(d.duration), capacity: Number(d.capacity), available_times: d.times,
      onsite_note: d.note, channels: d.channels } };
}

const proposalError = code => PROPOSAL_ERRORS[code === 'merchant_text' ? 'content' : code] ?? '請核對送出內容。';

function proposalNext(draft) {
  const missing = Object.keys(PROPOSAL_REQUIRED).filter(key => !draft[key].trim()).map(key => PROPOSAL_REQUIRED[key]);
  if (!draft.channels.length) missing.push('發布渠道');
  if (missing.length) return '下一步請補上' + missing.join('、') + '。';
  try {
    validate('home', 'propose', proposalBody(draft));
  } catch (error) {
    return proposalError(error.code);
  }
  return '下一步可建立工作，補齊素材與使用權或選擇不使用素材，再核對改版內容並決定是否核准。';
}

function renderProposal(state) {
  const { data, actions, pending, context } = state;
  const form = actions.includes('propose');
  return `
  <h2 id="proposal-heading" tabindex="-1">交代服務改版</h2>
  <p class="muted">店家 ${esc(context.tenant_id)}</p>
  ${pending ? `<p role="alert" class="notice">建立工作的結果尚未確認。請查核工作清單，請勿重新送出。</p>
    ${data?.items ? renderWorks(state) : ''}` : !form ?
    '<p role="status">目前沒有可交代的案件。請確認這家店有可用的未結案件，且您有權處理。</p>' : `
  <section class="card">
    <label for="proposal-intent">交代原文（選填，僅供自己整理改版需求）</label>
    <textarea id="proposal-intent" rows="3" autocomplete="off" aria-describedby="proposal-privacy"
      placeholder="想調整哪一項服務？有哪些條件要保留？"></textarea>
    <p class="muted" id="proposal-privacy">原文不會送出、寫入工作或用作發布內容，也不代表核准。
      草稿只暫存於此分頁，限同一帳號與店家續填。換案、建立成功、登出、撤權或重新載入頁面就會清除。</p>
    <h3>本次改版範圍</h3>
    <p id="proposal-scope"></p>
    <p id="proposal-next" role="status"></p>
  </section>
  <section class="card">
    <h3>要發布的服務內容</h3>
    <label for="proposal-case">既有案件（更換案件會清除已填內容）</label>
    <select id="proposal-case"><option value="">請選擇案件</option>${data.available_cases.map(c =>
      `<option value="${esc(c.case_id)}">${esc(c.label)}（${esc(c.case_id)}）</option>`).join('')}</select>
    <label for="proposal-due">補件期限（裝置當地時間）</label>
    <input type="datetime-local" id="proposal-due">
    <label for="proposal-name">服務名稱</label>
    <input id="proposal-name">
    <label for="proposal-merchant">發布原文（核准後供旅客查看，10 至 4,000 字）</label>
    <textarea id="proposal-merchant" rows="4"></textarea>
  </section>
  <section class="card">
    <h3>價格與服務條件</h3>
    <p>請依定價與預約系統填寫已確認的資料。每個渠道都要查回核准版本已生效，工作才算完成。</p>
    <label for="proposal-amount">金額（幣別最小單位，正整數）</label>
    <input id="proposal-amount" inputmode="numeric">
    <label for="proposal-currency">幣別（三碼大寫）</label>
    <input id="proposal-currency">
    <label for="proposal-scale">幣別量尺參考（由定價系統提供）</label>
    <input id="proposal-scale">
    <label for="proposal-duration">服務時間（15 至 300 分鐘）</label>
    <input type="number" min="15" max="300" id="proposal-duration">
    <label for="proposal-capacity">人數上限（1 至 8 人）</label>
    <input type="number" min="1" max="8" id="proposal-capacity">
    <label for="proposal-times">可用時段</label>
    <input id="proposal-times">
    <label for="proposal-note">現場說明</label>
    <input id="proposal-note">
    <fieldset><legend>發布渠道</legend>
      ${PROPOSAL_CHANNELS.map(c => `<label class="choice"><input type="checkbox" id="proposal-${c}">${c}</label>`).join('')}
    </fieldset>
    <p id="work-error" role="alert" tabindex="-1"></p>
    <button data-act="propose" id="propose-btn">建立工作並補件</button>
  </section>`}
  ${!form ? '<button data-act="recheck" id="recheck-btn">重新查核</button>' : ''}
  <button data-act="back" id="back-btn">返回工作清單${form ? '（保留草稿）' : ''}</button>
  <button data-act="logout" id="logout-btn">登出</button>`;
}

function renderRevisionDecision(d, canSubmit, canReview = false) {
  const p = d.display_payload;
  const improvement = d.decision_type === 'IMPROVEMENT_COMMERCIAL_DECISION';
  const expired = d.status === 'PENDING' && Date.parse(d.expires_at) <= Date.now();
  return `
  <section class="card">
    <h3>${improvement ? '營運改善決定' : '服務變更決定'}</h3>
    <p>${esc(DECISION_STATUS[expired ? 'EXPIRED' : d.status] ?? d.status)}</p>
    <dl>
      ${improvement ? improvementTerms(p, esc) : `<dt>發布內容</dt><dd>${esc(p.content)}</dd>
      <dt>素材</dt><dd>${p.asset_waived ? '本次不使用素材' : esc(p.asset_ref)}</dd>`}
      <dt>影響</dt><dd>${esc(p.customer_impact)}</dd>
      ${p.price ? `<dt>價格</dt><dd>${amountOf(p.price, p.price.amount_minor_units)}　${esc(p.price.currency_scale_ref)}</dd>` : ''}
      ${p.available_times ? `<dt>時段、長度及人數</dt><dd>${esc(p.available_times)}，${esc(p.duration_minutes)} 分鐘，最多 ${esc(p.capacity)} 人</dd>` : ''}
      ${p.onsite_note ? `<dt>現場說明</dt><dd>${esc(p.onsite_note)}</dd>` : ''}
      <dt>期限</dt><dd>${deadline(d.expires_at)}</dd>
    </dl>
    <p class="muted">內容版本 ${esc(d.revision)}　${esc(d.payload_hash)}</p>
    ${!canSubmit && !expired ? '<p>目前為唯讀摘要。需要重新核對這一版內容才能送出決定。</p>' : ''}
    ${canReview && !expired ? '<button data-act="request-decision" id="request-decision-btn">重新核對這一版</button>' : ''}
  </section>
  ${canSubmit && !expired ? decisionPanel(d.options, 'submit') : ''}`;
}

function renderTransferFollowup(context, route, data) {
  const info = data?.transfer_followup;
  if (data?.work_type !== 'VOICE_TRANSFER_FOLLOWUP' || info?.tenant_id !== context.tenant_id ||
      info.work_id !== route.id || !info.case_id || info.case_id !== data.case_id || !info.session_id ||
      !Array.isArray(data.voice) || (route.source === 'thread' &&
        (route.transferCase !== info.case_id || route.transferSession !== info.session_id))) return;
  const session = data.voice.find(s => s?.id === info.session_id);
  const reason = { NO_ON_DUTY: '當時無人值班', TRANSFER_FAILED: '轉接失敗，未接通' };
  const plan = { IN_SESSION_ONLY: '僅限原通話', CALLBACK: '曾安排回電', MESSAGE: '曾安排訊息回覆' };
  const next = {
    ORIGINAL_CALL: '先確認原通話仍在進行，只能在原通話內回覆。',
    WAIT_FOR_RECONTACT: '原通話目前無法回覆，請等旅客重新接續或取得新授權。',
    RECHECK_PERMISSION: '聯絡前須重新核對現任負責人、政策、授權期限及撤回狀態。',
    EXPIRED: '原聯絡授權已過期，須重新核對責任與政策並取得新授權。',
    RECHECK_CASE: '原案或責任版本已變更或無法確認，須重新核對目前負責人、案件及聯絡授權。',
  };
  if (!['ACTIVE', 'CLOSED', 'TRANSFERRING', 'DISCONNECTED', 'CONNECTING'].includes(session?.status) ||
      !Object.keys(reason).includes(info.reason) || !Object.keys(plan).includes(info.mode) ||
      !Object.keys(next).includes(info.next_action) ||
      !['EMPLOYEE', 'AI_AGENT', 'HUMAN_MERCHANT', 'SYSTEM'].includes(info.responsible_kind)) return;
  const allowed = ['RECHECK_CASE'];
  if (info.mode === 'IN_SESSION_ONLY') {
    if (data.status === 'RUNNING') allowed.push(session.status === 'ACTIVE' ? 'ORIGINAL_CALL' : 'WAIT_FOR_RECONTACT');
  } else {
    allowed.push('EXPIRED');
    if (data.status === 'RUNNING') allowed.push('RECHECK_PERMISSION');
  }
  if (!allowed.includes(info.next_action)) return;
  return `<section class="card">
    <h3>語音轉接跟催</h3>
    <p>${reason[info.reason]}。原負責人　${ACTOR[info.responsible_kind]}</p>
    <p>當時的回覆安排　${plan[info.mode]}。安排本身無法證明已接通或送達。</p>
    <p>下一步　${next[info.next_action]}</p>
    <p class="muted">此頁僅供查閱，無法據此聯絡旅客。完成跟催須有原案回覆送達證據。</p>
  </section>`;
}

function renderWork({ actions, context, data, pending, route, canRetry }, notice) {
  const followup = renderTransferFollowup(context, route, data);
  if (!followup && (route.source === 'thread' || data?.work_type === 'VOICE_TRANSFER_FOLLOWUP')) {
    return `<h2 id="work-heading" tabindex="-1">語音轉接跟催</h2>
      <p role="alert">無法核實原轉接、通話或回覆安排，請重新查核。請勿據此聯絡旅客。</p>
      <button data-act="recheck" id="recheck-btn">重新查核</button>
      <button data-act="back" id="back-btn">返回</button><button data-act="logout" id="logout-btn">登出</button>`;
  }
  const preview = actions.includes('submit');
  const card = revisionCard(context, route.id, data);
  const review = actions.includes('request-decision');
  return `
  <h2 id="work-heading" tabindex="-1">工作詳情</h2>
  <p class="muted">店家 ${esc(context.tenant_id)}　工作 ${esc(route.id)}</p>
  ${pending ? canRetry && complaintAction(pending.action) ?
    '<p class="notice" role="alert">已查核同版客訴，操作結果仍未知。</p><button data-act="resend-complaint" id="resend-complaint-btn">以原識別碼重試本次操作</button>' :
    '<p class="notice" role="alert">上次操作的結果尚未確認。請查核原工作，請勿重新送出。</p>' : ''}
  <p role="alert" id="work-error" tabindex="-1">${esc(notice ?? '')}</p>
  ${data && !preview ? `<section class="card">
    <h3>${esc(data.objective)}</h3>
    <p><span class="badge">${esc(workStatus(data))}</span></p>
    ${data.revision ? `<p>工作版本 ${esc(data.revision)}${data.updated_at ? `　更新於 ${deadline(data.updated_at)}` : ''}</p>` : ''}
    ${data.case_id ? `<p class="muted">案件 ${esc(data.case_id)}</p>` : ''}
    ${channelProgress(data)}
    ${data.waiting_input?.due_at ? `<p>補件期限 ${deadline(data.waiting_input.due_at)}</p>` : ''}
    ${(data.threads ?? []).map(id => `<button data-act="open-thread" data-item="${esc(id)}"
      id="open-thread-${esc(id)}">查看相關對話 ${esc(id)}</button>`).join('')}
    ${workNotifications(route)}
  </section>${followup ?? ''}${renderProgress(data, actions)}${renderComplaint(data.complaints?.[0], actions, true)}
    ${renderImprovementResults(data, { esc, deadline }, actions)}` : ''}
  ${actions.includes('input') ? `<section class="card">
    <h3>補齊發布素材</h3>
    <label for="work-asset-ref">素材參考</label>
    <input id="work-asset-ref" value="${esc(data.waiting_input.asset_ref)}">
    <label class="choice"><input type="checkbox" id="work-rights-confirmed">已確認上述素材的使用權</label>
    <label class="choice"><input type="checkbox" id="work-asset-waived">本次改版不使用素材</label>
    <button data-act="input" id="work-input-btn">送出補件</button>
  </section>` : ''}
  ${review && data.status === 'WAITING_INPUT' ? `<section class="card">
    <h3>建立服務變更決定</h3>
    <label for="work-expires-at">決定期限（裝置當地時間）</label>
    <input type="datetime-local" id="work-expires-at">
    <button data-act="request-decision" id="request-decision-btn">建立決定並核對內容</button>
  </section>` : ''}
  ${preview ? renderRevisionDecision(data, true) : card ? renderRevisionDecision(card, false, review) : ''}
  ${!card && data?.work_type === 'SERVICE_REVISION' && data.status === 'WAITING_DECISION' ?
    '<p role="alert">目前無法核對這份決定與工作的關聯，請重新查核。</p>' : ''}
  ${actions.includes('stop') ? `<section class="card">
    <h3>停止後續工作</h3>
    <p>只取消未送出的部分。已送出的操作繼續查核，已完成的結果不會撤銷。已成立的訂位不會取消。</p>
    <label for="stop-reason">停止原因</label>
    <input id="stop-reason" required>
    <button data-act="stop" id="stop-btn">確認停止後續工作</button>
  </section>` : ''}
  ${!context.capabilities.includes('workbench:write') ? '<p>目前身分只能查看工作。</p>' : ''}
  ${preview ? '<p class="muted">離開後需重新核對這一版。</p>' : '<button data-act="recheck" id="recheck-btn">重新查核</button>'}
  <button data-act="back" id="back-btn">${route.source === 'notification' ? '返回工作通知' :
    route.source === 'thread' ? '返回原對話' :
    route.source === 'support' ? '返回操作查核' : route.source === 'metrics' ? '返回經營總覽' : '返回工作清單'}</button>
  <button data-act="logout" id="logout-btn">登出</button>`;
}

const CONSENT = {
  PENDING: '尚待本人同意', ACCEPTED: '已記錄本人同意', EXPIRED: '報價已逾期，請重新詢價',
  UNAVAILABLE: '目前無法確認這份報價，請重新查核',
};
const ORDER_STATUS = { PENDING: '處理中', CONFIRMED: '已確認', COMPLETED: '已完成',
  CHANGE_PENDING: '變更中', CANCELLED: '已取消', EXCEPTION: '需要協助' };
const SUPPLY_STATUS = { NOT_REQUESTED: '尚未送出', REQUESTED: '已送出', HELD: '暫時保留', ON_HOLD: '暫時保留',
  PENDING: '待回覆', CONFIRMED: '已確認', CANCEL_REQUESTED: '已提出取消', CANCELLED: '已取消', EXPIRED: '已到期',
  UNKNOWN: '結果未知，請先查核', DECLINED: '未接受' };
const PAYMENT_STATUS = { NOT_REQUESTED: '尚未請款', PENDING: '處理中', AUTHORIZED: '已授權，尚未收款',
  CAPTURED: '已確認收款', VOIDED: '已作廢', UNKNOWN: '結果未知，請先查核' };
const REFUND_STATUS = { RESERVED: '已受理', SUBMITTED: '已送出', PENDING: '處理中', UNKNOWN: '結果未知，請先查核',
  SUCCEEDED: '已確認原路退回', FAILED: '未成功', CANCELLED: '已取消' };
const OFFER_KIND = { lodging: '住宿', transport: '交通', experience: '體驗', ticket: '票券', travel_service: '旅遊服務' };
const SERVICE_DETAIL = {
  seller: '銷售方', fulfiller: '履約方', collector: '收款方', notifier: '通知方', service_at: '服務時間',
  timezone: '時區', includes: '包含', excludes: '不包含', cancellation: '取消條件',
  connection_impact: '銜接影響', cancellation_impact: '取消影響',
};
const OFFER_TERMS = { check_in: '入住', check_out: '退房', rooms: '房間數', guests_per_room: '每房人數',
  kind: '類別', vehicles: '車輛數', passengers_per_vehicle: '每車人數', venue: '地點' };

function describe(value, labels) {
  return Object.entries(labels).filter(([key]) => value?.[key] !== undefined)
    .map(([key, label]) => `<dt>${label}</dt><dd>${esc(value[key])}</dd>`).join('');
}

function renderOffer(offer) {
  return `<dl>
    <dt>服務</dt><dd>${esc(OFFER_KIND[offer.kind] ?? offer.kind)}　${esc(offer.product_id)}</dd>
    <dt>人數與數量</dt><dd>${esc(offer.party_size)} 人，${esc(offer.units)} 單位</dd>
    ${offer.unit_price_minor_units ? `<dt>單價</dt><dd>${amountOf(offer, offer.unit_price_minor_units)}</dd>` : ''}
    <dt>金額</dt><dd>${amountOf(offer, offer.amount ?? offer.total_amount_minor_units)}　${esc(offer.currency_scale_ref)}</dd>
    ${describe(offer.terms, OFFER_TERMS)}
    ${describe(offer.detail ?? offer.terms?.service_detail, SERVICE_DETAIL)}
    ${offer.depends_on?.length ? `<dt>銜接項目</dt><dd>${esc(offer.depends_on.join('、'))}</dd>` : ''}
    ${offer.expires_at ? `<dt>報價有效至</dt><dd>${deadline(offer.expires_at)}</dd>` : ''}
    ${offer.payment_route ? `<dt>付款途徑</dt><dd>${esc(offer.payment_route)}</dd>` : ''}
    ${[['price', '價格'], ['inventory', '名額']].map(([key, label]) => {
      const s = offer.sources?.[key];
      return s?.observed_at && s.expires_at ?
        `<dt>${label}查詢</dt><dd>${deadline(s.observed_at)}，有效至 ${deadline(s.expires_at)}</dd>` :
        `<dt>${label}查詢</dt><dd>暫無可核對的來源時間</dd>`;
    }).join('')}
    ${offer.hold_until ? `<dt>保留期限</dt><dd>${deadline(offer.hold_until)}</dd>` : ''}
  </dl>`;
}

function renderBooking(booking) {
  const q = booking.quote;
  const invalid = booking.consent_status === 'PENDING' && !currentQuote(booking);
  return `<section class="card">
    <h3>${q.kind === 'agency' ? `組合報價 第 ${esc(q.revision)} 版` : '本次報價'}</h3>
    <p class="muted">報價 ${esc(booking.quote_id)}　確認期限 ${deadline(booking.expires_at)}</p>
    <p role="status">${invalid ? '報價或來源已到期或不完整，請重新詢價。' : CONSENT[booking.consent_status]}</p>
    ${q.kind === 'agency' ? `
      <p>供應結果　${esc(q.supply_label)}</p>
      <ul>${Object.entries(q.totals_minor).map(([currency, value]) =>
        `<li>合計 ${amountOf({ currency }, value)}</li>`).join('')}
      ${Object.entries(q.delta_minor).map(([currency, value]) =>
        `<li>與前版差額 ${amountOf({ currency }, value)}</li>`).join('')}</ul>
      <ol>${Object.entries(q.lines).map(([id, line]) => `<li>
        <h4>${esc(id)}　${esc(SUPPLY_STATUS[line.status] ?? line.status)}${line.changed ? '　已改版' : ''}</h4>
        ${line.affected ? '<p>需核對本項或後續銜接。</p>' : ''}
        ${line.next_action ? `<p>下一步　${esc(line.next_action)}</p>` : ''}
        ${line.previous ? `<details><summary>與前版比較</summary>${renderOffer(line.previous)}</details>` : ''}
        ${renderOffer(line)}</li>`).join('')}</ol>` : renderOffer(q)}
    <p class="muted">同意只適用這一版。訂位、收款與通知各有查核結果。</p>
  </section>`;
}

function renderTravelerOrder(order) {
  return `<section class="card">
    <h3>原訂單</h3>
    <dl><dt>訂單狀態</dt><dd>${esc(ORDER_STATUS[order.status] ?? order.status)}</dd>
    <dt>供應商訂位</dt><dd>${esc(SUPPLY_STATUS[order.supplier_booking_status] ?? order.supplier_booking_status)}</dd>
    <dt>付款</dt><dd>${esc(PAYMENT_STATUS[order.payment_status] ?? order.payment_status)}</dd></dl>
    ${order.aftercare?.length ? `<h4>行程異動與通知</h4>
      <ul>${order.aftercare.map(renderRemedy).join('')}</ul>
      ${order.aftercare.some(r => r.operation === 'RESEND') ?
        '<p>補送使用原憑證，尚未收到時請回原渠道查核。</p>' : ''}` : ''}
    ${order.refunds.length ? `<h4>原路退款</h4><ul>${order.refunds.map(r => `<li>
      ${amountOf(r, r.amount_minor_units)}　${esc(r.currency_scale_ref)}　${esc(REFUND_STATUS[r.state] ?? r.state)}
      <p>退款通知　${esc(NOTIFICATION_STATUS[r.notification] ?? r.notification ?? '尚無送達紀錄')}</p>
    </li>`).join('')}</ul>` : ''}
  </section>`;
}

function canReviewBooking({ context, data, route }) {
  return route?.group === 'travelerWork' && data?.work_id === route.id && data.booking &&
    context.subject_kind === 'TRAVELER' && context.capabilities.includes('traveler:booking:confirm') &&
    (currentQuote(data.booking) || (data.booking.consent_status === 'ACCEPTED' && data.order && data.order_ref));
}

function canReviewRefund({ route, data, awaitingRefund }) {
  const preview = data?.refund_preview;
  return route?.group === 'travelerWork' && data?.work_id === route.id && !awaitingRefund &&
    preview?.consent_status === 'PENDING' && Date.parse(preview.expires_at) > Date.now();
}

function renderRefundPreview(preview) {
  return `<section class="card">
    <h3>原付款途徑全額退款</h3>
    <p>訂單 ${esc(preview.order_id)}　版本 ${esc(preview.revision)}</p>
    <p>退款金額　${amountOf(preview)}　${esc(preview.currency_scale_ref)}</p>
    <p>手續費　${amountOf(preview, preview.fee)}</p>
    <p>試算有效至　${deadline(preview.expires_at)}</p>
    <p>${preview.consent_status === 'ACCEPTED' ? '已同意退款，等待查核原付款途徑的結果。' :
      '同意後才會處理退款。退款進度與通知送達分別顯示。'}</p>
  </section>`;
}

const CHANNEL_NAME = { WEB: '網站文字', LINE: 'LINE 文字', EMAIL: '電子郵件', VOICE: '語音' };
const COMPLAINT_STATUS = { OPEN: '已受理', CHECKING: '查核中', WAITING_CUSTOMER: '等待旅客回覆',
  WAITING_MERCHANT: '等待商家回覆', WAITING_CHANNEL: '等待渠道回覆', RESOLVING: '處理中',
  RESOLVED: '已解決', CLOSED: '已結案', ESCALATED: '已升級處理', REOPENED: '已重開' };
const CREDIT_STATUS = { ACTIVE: '已生效', UNKNOWN: '結果未知', PENDING: '待發放', EXHAUSTED: '已用完',
  EXPIRED: '已到期', REVOKED: '已撤回', FAILED: '未發放' };
const REMEDY_KIND = { REFUND: '原路退款', CREDIT_GRANT: '抵用額度', RESCHEDULE: '改期', CANCEL: '取消',
  RESEND: '補送憑證', REMINDER: '行前提醒', IN_TRIP: '旅中通知' };

function renderRemedy(r) {
  const status = r.state === 'SUCCEEDED' ? '已執行' : REFUND_STATUS[r.state];
  const notification = r.delivery === 'FAILED' ? '未送達' : NOTIFICATION_STATUS[r.delivery];
  return `<li>
    ${esc(REMEDY_KIND[r.operation] ?? '售後處理')}　${esc(status ?? '待查核')}
    ${r.refund ? `<p>退款結果　${esc(REFUND_STATUS[r.refund] ?? '待查核')}</p>` : ''}
    ${r.credit ? `<p>抵用額度${esc(CREDIT_STATUS[r.credit] ?? '待查核')}</p>` : ''}
    <p>通知${esc(notification ?? '尚無送達紀錄')}</p>
    ${r.next_run_at ? `<p>下次查核　${deadline(r.next_run_at)}</p>` : ''}
  </li>`;
}

function renderHandling(c, actions) {
  return `${c.pending_remedies ? '<p>仍有補救或通知待查核，暫時無法結案。</p>' : ''}
    ${actions.includes('follow-up') ? `<h4>安排跟催</h4>
      <p>下次跟催期限　${deadline(c.follow_up_due_at)}</p>
      <label for="follow-items">待查項目，每行一項</label>
      <textarea id="follow-items" maxlength="4000" required>${esc((c.unresolved_items ?? []).join('\n'))}</textarea>
      <label class="choice"><input type="checkbox" id="wait-for-customer">正在等待旅客回覆</label>
      <button data-act="follow-up" id="follow-up-btn">記錄跟催</button>` : ''}
    ${actions.includes('resolve') ? `<h4>確認客訴結案</h4>
      ${(c.unresolved_items ?? []).map((text, i) =>
        `<label class="choice"><input type="checkbox" id="cleared-${i}">已處理　${esc(text)}</label>`).join('')}
      <label for="resolution-reason">結案理由，旅客可以查看</label>
      <textarea id="resolution-reason" maxlength="4000" required></textarea>
      <label class="choice"><input type="checkbox" id="resolve-confirm">我已核對這筆客訴，確認沒有未處理的爭議</label>
      <button data-act="resolve" id="resolve-btn">記錄結案理由並結案</button>` : ''}`;
}

function renderComplaint(c, actions, merchant = false) {
  if (!c) return '';
  return `<section class="card">
    <h3>客訴進度　${esc(COMPLAINT_STATUS[c.status] ?? '待查核')}</h3>
    <p>${esc(CHANNEL_NAME[c.channel])}　已驗證原訂單　版本 ${esc(c.revision)}</p>
    ${merchant ? `<p>原訂單 ${esc(c.order_id)}</p>` : ''}
    <dl>${describe(c, { claim: merchant ? '旅客主張' : '您的問題', expectation: '期望結果', resolution_reason: '結案理由',
      previous_resolution: '前次結案理由', reason: '重開原因' })}</dl>
    ${c.due_at ? `<p>跟催期限　${deadline(c.due_at)}</p>
      <ul>${c.unresolved_items.map(item => `<li>待查　${esc(item)}</li>`).join('')}</ul>` : ''}
    ${c.remedies.length ? `<h4>補救與通知</h4><ul>${c.remedies.map(renderRemedy).join('')}</ul>
      <p>補救完成後，客訴仍須另行確認結案。</p>` : ''}
    ${merchant ? renderHandling(c, actions) : actions.includes('reopen') && canReopen(c) ? `<h4>提供新證據</h4>
      <p>重開後的跟催期限　${deadline(c.reopen_due_at)}</p>
      <label for="reopen-reason">重開原因</label>
      <textarea id="reopen-reason" maxlength="4000" required></textarea>
      <label for="reopen-evidence">新證據摘要，請勿填寫卡號或密碼</label>
      <textarea id="reopen-evidence" maxlength="4000" required></textarea>
      <label for="reopen-pending">待查項目，每行一項</label>
      <textarea id="reopen-pending" maxlength="4000" required></textarea>
      <button data-act="reopen" id="reopen-btn">重開這筆客訴</button>` : ''}
  </section>`;
}

const TRAVELER_EVENT_LABEL = {
  INBOUND_MESSAGE: '旅客訊息', AI_RESPONSE: 'AI 助理回覆', HUMAN_RESPONSE: '真人客服回覆',
};
const SESSION_STATUS_LABEL = {
  CONNECTING: '連線中', ACTIVE: '進行中', TRANSFERRING: '轉接中', DISCONNECTED: '已斷線', CLOSED: '已結束',
};
const ATTACHMENT_PURPOSE_LABEL = {
  INQUIRY_ATTACHMENT: '詢價補充', BOOKING_DOCUMENT: '訂位文件', COMPLAINT_EVIDENCE: '客訴證據',
};
const ATTACHMENT_KIND_LABEL = { IMAGE: '圖片', DOCUMENT: '文件', AUDIO: '音訊', VIDEO: '影片' };

function renderTravelerContact(contact) {
  if (!contact) return '<p class="muted">此處僅提供行程查核。如需協助，請回到原服務渠道。</p>';
  const status = {
    AI_ACTIVE: '目前由 AI 助理服務。',
    HUMAN_REQUESTED: '已要求真人，等待接手。請在原對話等候。',
    HUMAN_QUEUED: '正在排隊，尚未接通真人。請在原對話等候。',
    HUMAN_ACTIVE: '真人已接手，請回到原對話接續。',
    AI_RESUME_PENDING: '真人已交還對話，等待 AI 助理接續。',
  };
  const showSessions = contact.sessions?.length &&
    (contact.sessions.some(s => s.channel === 'VOICE') || contact.sessions.length > 1);
  return `<section class="card">
    <h3>${esc(contact.brand ?? '原服務渠道')}</h3>
    <p>目前媒介　${CHANNEL_NAME[contact.channel]}</p>
    <p role="status">${status[contact.status]}</p>
    ${showSessions ? `<p class="muted">渠道接續　${contact.sessions.map(s =>
      `${esc(CHANNEL_NAME[s.channel] ?? s.channel)}（${esc(SESSION_STATUS_LABEL[s.status] ?? s.status)}）`).join(' → ')}</p>` : ''}
    ${contact.channel === 'VOICE' ? '<p>請沿原通話繼續。此頁不會啟用麥克風。</p>' : ''}
    ${contact.status === 'AI_ACTIVE' && contact.channel !== 'VOICE' && !contact.available_actions?.includes('human') ?
      '<p>目前無法從這裡要求真人，請使用原渠道的聯絡方式。</p>' : ''}
    ${contact.events?.length ? `<h4>對話紀錄</h4><ul id="traveler-events-list">${contact.events.map(e => `
      <li data-traveler-event-id="${esc(e.event_id)}">
        <span>${esc(TRAVELER_EVENT_LABEL[e.event_type] ?? e.event_type)}　${esc(CHANNEL_NAME[e.channel_type] ?? e.channel_type)}　${deadline(e.occurred_at)}</span>
        ${e.content_available ?
          `<button data-act="traveler-event-text" data-item="${esc(e.event_id)}" id="traveler-open-text-${esc(e.event_id)}" aria-expanded="false">查看正文</button>` :
          '<span class="muted">無可讀正文</span>'}
        <div id="traveler-event-content-${esc(e.event_id)}" class="content-preview"></div>
      </li>`).join('')}</ul>` : ''}
    ${contact.receipts?.length ? `<h4>補件收據</h4><ul id="traveler-receipts-list">${contact.receipts.map(r =>
      `<li data-traveler-receipt-id="${esc(r.event_id)}">已收到補件　${deadline(r.occurred_at)}</li>`).join('')}</ul>` : ''}
  </section>`;
}

function renderTravelerConversationForms(actions, pending, canRetry, contact) {
  const retryButtons = TRAVELER_MESSAGE_ACTIONS
    .filter(a => canRetry && pending?.action === a)
    .map(a => `<button data-act="resend-${a}" id="resend-${a}-btn">已查核，重試同一${
      { ask: '提問', correct: '更正', attach: '補件', resume: '接續' }[a]}</button>`).join('');
  const attachments = contact?.attachments ?? [];
  const hasAny = TRAVELER_MESSAGE_ACTIONS.some(a => actions.includes(a) && (a !== 'attach' || attachments.length > 0));
  if (!hasAny && !retryButtons) return '';
  return `<section class="card" id="traveler-conversation-forms">
    <h3>對話互動</h3>
    ${retryButtons}
    ${actions.includes('ask') ? `<div class="subform">
      <label for="traveler-ask-message">提出問題</label>
      <textarea id="traveler-ask-message" maxlength="4000"></textarea>
      <button data-act="ask" id="traveler-ask-btn">送出詢問</button>
    </div>` : ''}
    ${actions.includes('correct') ? `<div class="subform">
      <label for="traveler-correct-text">更正需求</label>
      <textarea id="traveler-correct-text" maxlength="4000"></textarea>
      <button data-act="correct" id="traveler-correct-btn">送出更正</button>
    </div>` : ''}
    ${actions.includes('attach') && attachments.length > 0 ? `<div class="subform">
      <label for="traveler-attach-id">選擇已上傳的補件</label>
      <select id="traveler-attach-id">${attachments.map(a =>
        `<option value="${esc(a.attachment_id)}">${esc(a.label)}（${esc(ATTACHMENT_PURPOSE_LABEL[a.purpose] ?? a.purpose)}／${esc(ATTACHMENT_KIND_LABEL[a.media_kind] ?? a.media_kind)}）</option>`).join('')}</select>
      <label for="traveler-attach-note">補件說明</label>
      <textarea id="traveler-attach-note" maxlength="1000"></textarea>
      <button data-act="attach" id="traveler-attach-btn">送出補件</button>
    </div>` : ''}
    ${actions.includes('resume') ? `<div class="subform">
      <label for="traveler-resume-ref">前次文字／語音參考</label>
      <input id="traveler-resume-ref" maxlength="200" autocomplete="off">
      <label for="traveler-resume-message">接續內容</label>
      <textarea id="traveler-resume-message" maxlength="4000"></textarea>
      <button data-act="resume" id="traveler-resume-btn">送出接續</button>
    </div>` : ''}
  </section>`;
}

function renderTraveler(state, payment, verifyNotice) {
  const { route, context, data, actions, pending } = state;
  const footer = '<button data-act="logout" id="logout-btn">登出</button>';
  if (route.group === 'workspace') return `
    <h2 id="home-heading" tabindex="-1">我的行程</h2>
    ${context.capabilities.includes('traveler:contact:verify') ? `<section class="card" id="traveler-verify-card">
      <h3>身分驗證</h3>
      <p class="muted">未完成驗證並連結案件前，無法讀取私人訂單內容。</p>
      <label for="verify-challenge-id">驗證挑戰編號</label>
      <input id="verify-challenge-id" autocomplete="off">
      <label for="verify-code">驗證碼</label>
      <input id="verify-code" type="password" autocomplete="one-time-code" maxlength="128">
      <p id="traveler-verify-status" role="status">${esc(verifyNotice?.text ?? '')}</p>
      <button data-act="verify-traveler" id="verify-traveler-btn">送出驗證</button>
      ${pending?.action === 'verify' ? '<button data-act="recheck-verify" id="recheck-verify-btn">重新查核驗證狀態</button>' : ''}
    </section>` : ''}
    ${context.capabilities.includes('traveler:work:read') ? `<section class="card">
      <label for="traveler-work-id">通知上的工作編號</label>
      <input id="traveler-work-id" autocomplete="off" value="${esc(verifyNotice?.workId ?? '')}">
      <p id="traveler-error" tabindex="-1" role="alert"></p>
      <button data-act="open-traveler-work" id="open-traveler-work-btn">查看我的行程</button>
    </section>` : '<p role="alert">目前身分無法查看行程。</p>'}
    ${footer}`;
  const editing = route.group === 'traveler';
  const refund = data?.refund_preview;
  return `
    <div id="traveler-result">
    <h2 id="traveler-heading" tabindex="-1">${editing ? (refund ? '核對原路退款' : '核對訂位與付款') : '我的行程'}</h2>
    ${editing ? '' : renderTravelerContact(data?.contact)}
    <p class="muted">工作 ${esc(data?.work_id ?? route.workId ?? route.id)}${data?.order_ref || route.orderId ? `　訂單 ${esc(data?.order_ref ?? route.orderId)}` : ''}</p>
    ${data?.status ? `<p>工作進度　${esc(workStatus(data))}</p>` : ''}
    ${data?.customer_message ? `<p>${esc(data.customer_message)}</p>` : ''}
    ${data?.next_step ? `<p>下一步　${esc(data.next_step)}</p>` : ''}
    ${data?.order ? renderTravelerOrder(data.order) : ''}
    ${refund ? renderRefundPreview(refund) : ''}
    ${data?.booking ? renderBooking(data.booking) : ''}
    </div>
    ${editing ? '' : renderTravelerConversationForms(actions, pending, state.canRetry, data?.contact)}
    ${editing ? '' : renderComplaint(data?.complaint, actions)}
    ${pending ? `<p class="notice" role="alert">${state.canDismissPending ?
      '上次登出前送出的訊息尚未確認收到（原文未跨登入保留）。請先重新查核；若確認未送達，可解除後重新輸入。' :
      state.canRetry ? '已查核原工作，要求結果仍未知。' :
      '上次操作結果未知，請先查核原工作，不要重新送出。'}</p>` : ''}
    ${state.canDismissPending && pending?.unknown ?
      '<button data-act="dismiss-traveler-pending" id="dismiss-traveler-pending-btn">確認原訊息未送達，解除並重新輸入</button>' : ''}
    ${actions.includes('human') ? '<button data-act="human" id="human-btn">要求真人協助</button>' : ''}
    ${state.canRetry && pending?.action === 'human' ?
      '<button data-act="resend-human" id="resend-human-btn">已查核，重試同一要求</button>' : ''}
    ${state.canRetry && pending?.action === 'reopen' ?
      '<button data-act="resend-reopen" id="resend-reopen-btn">已查核，重試同一重開要求</button>' : ''}
    ${!editing && data?.work_id === route.id ?
      '<button data-act="save-traveler" id="save-traveler-btn">下載行程文字副本</button>' : ''}
    ${state.awaitingRefund ? '<p class="notice" role="alert">退款同意結果未知，請重新查核原行程，勿再次送出。</p>' : ''}
    ${canReviewRefund(state) ? '<button data-act="review-refund" id="review-refund-btn">核對原路退款</button>' : ''}
    ${canReviewBooking(state) ? `<button data-act="review-booking" id="review-booking-btn">${data.booking.consent_status === 'ACCEPTED' ?
      '查看付款與查核選項' : '核對這一版報價'}</button>` : ''}
    <p id="traveler-error" tabindex="-1" role="alert"></p>
    ${actions.includes('accept') && refund && Date.parse(refund.expires_at) > Date.now() ? `
      <label class="choice"><input type="checkbox" id="consent-confirmed">我已核對原訂單、退款金額、手續費與原付款途徑</label>
      <button data-act="accept" id="accept-btn">同意這一版原路退款</button>` : ''}
    ${actions.includes('accept') && data?.booking && currentQuote(data.booking) ? `
      <label class="choice"><input type="checkbox" id="consent-confirmed">我已核對本版價格、服務範圍及取消條件</label>
      <button data-act="accept" id="accept-btn">同意這一版報價</button>` : ''}
    ${payment?.link_ref ? `<section class="card" role="status">
      <h3>已交接付款，尚待查核</h3>
      <p>受管參考　${esc(payment.link_ref)}</p><p>途徑　${esc(payment.route)}</p>
      <p>交接金額　${amountOf(payment, payment.amount_minor)}</p>
    </section>` : ''}
    ${payment?.payment_status ? `<p role="status">原單查核結果　付款 ${esc(PAYMENT_STATUS[payment.payment_status] ?? payment.payment_status)}
      ，訂位 ${esc(SUPPLY_STATUS[payment.supplier_booking_status] ?? payment.supplier_booking_status)}</p>` : ''}
    ${actions.includes('payment-handoff') && !payment ? '<button data-act="payment-handoff" id="payment-handoff-btn">交接至原付款途徑</button>' : ''}
    ${actions.includes('payment-return') ? '<button data-act="payment-return" id="payment-return-btn">返回後查核原單</button>' : ''}
    ${editing && !pending && data?.booking?.consent_status === 'ACCEPTED' && !actions.length ?
      '<p>目前沒有可用的付款操作，請返回原行程查看進度。</p>' : ''}
    <button data-act="recheck" id="recheck-btn">重新查核</button>
    <button data-act="back" id="back-btn">${editing ? '返回我的行程' : '返回查詢'}</button>
    ${footer}`;
}

const STORE_VIEWS = { onboarding: '商家導入', settings: '成員與交接', connection: '渠道連線', rules: '持續授權規則',
  metrics: '經營總覽', support: '維運與查核' };
function renderStore(state, receipt) {
  const { pending, route } = state;
  const body = { onboarding: renderOnboarding, settings: renderMembers, connection: renderConnections, rules: renderRules,
    metrics: renderMetrics, support: renderSupport }[route.group];
  const assigned = receipt?.reassigned_work_ids;
  const mismatch = receipt?.permissionChanged;
  return `<h2 id="store-heading" tabindex="-1">${STORE_VIEWS[route.group]}</h2>
    <p class="muted">店家 ${esc(state.context.tenant_id)}</p>
    ${assigned ? `<p role="${mismatch ? 'alert' : 'status'}">${mismatch ?
      '收到交接紀錄，但目前成員權限與這次變更不符。請核對下方名冊。' : '已套用變更，'}已交接 ${assigned.length} 件工作。 ${assigned.map(esc).join('、')}</p>` : ''}
    ${route.group === 'connection' && receipt?.revision ? `<p role="status">已記錄第 ${receipt.revision} 版發布設定，請核對下方最新狀態。</p>` : ''}
    ${state.previousChange ? '<p role="alert">設定或權限已變更，無法從最新狀態判定上次操作是否生效。請核對目前資料。</p>' : ''}
    ${pending && !DOCUMENT_ACTIONS.includes(pending.body.action) ? `<p class="notice" role="alert">上次操作結果未知。已重新查核原設定，請先核對下方內容。</p>
      ${state.canRetry ? `<p>${route.group === 'rules' && pending.action === 'pause' ? '暫停此規則' : STORE_CONFIRM[pending.action]}
        ${esc(pending.body.member ?? pending.body.account_id ?? pending.body.rule ?? pending.body.range ??
          pending.body.objective ?? pending.body.task_id ?? pending.body.action)}
        ${MEMBER_ROLE[pending.body.change] ?? ''}</p>
        <button data-act="resend-store" id="resend-store-btn">以原識別碼重試同一變更</button>` : ''}` : ''}
    <p id="store-error" tabindex="-1" role="alert"></p>
    ${body(state, { esc, deadline, amountOf, workStatus, notifications: NOTIFICATION_STATUS, refunds: REFUND_STATUS }, receipt)}
    <button data-act="recheck" id="recheck-btn">重新查核</button>
    <button data-act="back" id="back-btn">${route.query?.task_id ? '返回維運清單' : '返回工作台'}</button>
    <button data-act="logout" id="logout-btn">登出</button>`;
}

function renderStoreSwitch(context) {
  if (!context.actor_id) return '';
  const choices = context.store_choices;
  if (choices?.length === 0) return '<p class="muted">目前只有此店可用。</p>';
  return `<section class="card">
    ${choices ? `<label for="store-choice">切換店家</label>
      <select id="store-choice"><option value="">請選擇店家</option>${choices.map(row =>
        `<option value="${esc(row.selection_id)}">${esc(row.label)}</option>`).join('')}</select>` :
      `<label for="switch-tenant-input">請先在登入系統切換店家，再輸入目的店代碼核對</label>
      <input id="switch-tenant-input" autocomplete="off">`}
    <p id="switch-error" role="alert"></p>
    <button data-act="switch-store" id="switch-store-btn">${choices ? '切換店家' : '重新核對店家'}</button>
  </section>`;
}

function renderHome(state) {
  const canRead = state.context?.subject_kind === 'MERCHANT_USER' && state.context.capabilities.includes('workbench:read');
  const views = Object.keys(STORE_VIEWS).filter(group => availableView(state.context, group));
  return `
  <h2 id="home-heading" tabindex="-1">工作台</h2>
  <p class="muted">店家 ${esc(state.context?.store_label ?? state.context?.tenant_id)}
    ${state.context?.actor_id ? `　使用者 ${esc(state.context.actor_id)}` : ''}</p>
  ${state.switchError ? `<div class="notice" role="alert">切店失敗，已重新核對原店權限。${state.switchError === 'VERSION_CONFLICT' ?
    '選店清單已更新，請重新選擇。' : `（${esc(state.switchError)}）`}</div>` : ''}
  ${canRead ? `<section class="card">
    <label for="thread-id-input">Thread ID</label>
    <input id="thread-id-input">
    <button data-act="open-thread" id="open-thread-btn">開啟 Thread</button>
  </section>
  <section class="card">
    <h3>必要處理事項</h3>
    <p class="muted">等待您決定的訂位與退款。</p>
    <button data-act="open-decisions" id="open-decisions-btn">查看必要處理事項</button>
  </section>
  ${state.route.group === 'home' && state.data?.items ? renderWorks(state) : '<button data-act="open-works" id="open-works-btn">查看工作清單</button>'}
  ${views.length ? `<section class="card"><h3>據點管理</h3>${views.map(group =>
    `<button data-act="open-store-view" data-item="${group}" id="open-${group}-btn">${STORE_VIEWS[group]}</button>`).join('')}</section>` : ''}
  ${renderStoreSwitch(state.context)}` : '<p>目前身分無法使用商家工作台。</p>'}
  <button data-act="logout" id="logout-btn">登出</button>
  `;
}

function renderLogin(message) {
  return `
  <h2 id="home-heading" tabindex="-1">登入</h2>
  ${message ? `<p class="notice">${esc(message)}</p>` : ''}
  <label for="login-owner">使用者</label>
  <input id="login-owner">
  <button data-act="login" id="login-btn">登入</button>
  `;
}

function renderError(state) {
  const { receipt, lastReport } = state;
  const work = state.route?.group === 'work';
  const store = Object.hasOwn(STORE_VIEWS, state.route?.group);
  const traveler = state.context?.subject_kind === 'TRAVELER';
  const detail = state.error?.detail || (work && state.error?.code === 'VERSION_CONFLICT' ?
    '工作或排程已更新，請重新查核目前狀態。' : '');
  return `
  <h2 id="home-heading" tabindex="-1">發生錯誤</h2>
  ${lastReport ? `<p>報表更新失敗。上次取得 ${esc(lastReport.start)} 至 ${esc(lastReport.end)}（迄日不計）
    ${esc(lastReport.timezone)} 的報表，資料截至 ${deadline(lastReport.as_of, lastReport.timezone)}。</p>` : ''}
  ${state.route?.group === 'metrics' && receipt?.work_id ? `<p role="status">${receipt.replayed ? '已查回原工作' : '已交辦改善工作'}
    ${esc(receipt.work_id)}。尚未查到最新狀態，請重新查核，無須再次交辦。</p>` : ''}
  <p class="notice" role="alert">${traveler ? (['STALE_QUOTE', 'VERSION_CONFLICT'].includes(state.error?.code) ?
    state.route?.group === 'travelerWork' ? '對話已更新，請重新查核接手進度。' :
    '報價或訂單已更新，請返回原行程重新核對。' : '目前無法讀取這筆行程，請核對工作編號與可用權限。') :
    store ? (state.error?.code === 'STALE_TASK' ? '原操作的最新紀錄尚未讀回，請重新查核，勿重複補送。' :
      state.error?.code === 'VERSION_CONFLICT' ? '據點資料已變更，請重新查核目前設定。' :
      state.route?.group === 'onboarding' && state.error?.code === 'INVALID_TERM' ?
        '限期補充的範圍、期間或正式系統條件不符，請重新核對。' :
      state.route?.group === 'onboarding' && state.error?.code === 'INVALID_ANSWER' ?
        '無法核對導入答案與引用。請檢查來源識別（source_id）、整數修訂號（revision）和引用內容。' :
      state.route?.group === 'onboarding' && state.error?.code === 'STALE_FORM' ?
        '導入版本、文件修訂或授權已變更，請重新查核。' :
      state.route?.group === 'onboarding' &&
        ['INVALID_REQUEST', 'CAPABILITY_UNAVAILABLE'].includes(state.error?.code) && state.error?.detail ?
        esc(state.error.detail) : '目前無法使用此據點功能，請返回工作台或重新查核。') :
    state.route?.group === 'link' ? '此工作連結無法使用，請返回原畫面重新查核。' :
    state.route?.group === 'notifications' ? (state.error?.code === 'VERSION_CONFLICT' ?
      '通知內容已變更，請重新查核再註記。' : '通知讀取失敗，請重新查核。') :
    ['NETWORK', 'TIMEOUT'].includes(state.error?.code) ? '目前無法連線，請檢查網路後重試。' :
    esc(state.error?.code) + '：' + esc(detail)}</p>
  <button data-act="recheck" id="recheck-btn">${work || traveler || store ? '重新查核' : '重試'}</button>
  <button data-act="back" id="back-btn">返回</button>
  <button data-act="logout" id="logout-btn">登出</button>
  `;
}

const STORE_CONFIRM = { ...MERCHANT_CONFIRM, ...RECOVERY_ACTION, plan: '交辦改善方案', onboard: '儲存原渠道的同版導入變更' };
const STORE_WRITES = Object.keys(STORE_CONFIRM);
const WORK_WRITES = ['propose', 'follow-up', 'resolve', 'input', 'request-decision', 'submit', 'stop', 'schedule', 'observe'];
const TRAVELER_WRITES = ['accept', 'payment-handoff', 'payment-return', 'human', 'reopen', ...TRAVELER_MESSAGE_ACTIONS];
const WRITES = ['claim', 'release', 'reply', 'transfer', 'choose', 'inspect', ...STORE_WRITES, ...WORK_WRITES, ...TRAVELER_WRITES, ...Object.keys(NOTICE_WRITES)];
const HEADINGS = ['home-heading', 'store-heading', 'decisions-heading', 'decision-heading', 'proposal-heading', 'works-heading', 'work-heading',
  'traveler-heading', 'notifications-heading', 'thread-heading', 'citations-heading', 'receipts-heading', 'audio-heading'];
const THREAD_INPUTS = ['take-over-reason', 'return-summary', 'return-unresolved', 'reply-causation', 'reply-text', 'transfer-session'];
const THREAD_SUBVIEWS = { threadCitations: renderCitations, threadReceipts: renderReceipts, threadAudio: renderAudio };

// Codex 十三輪獨審重現（P0 human_workflow）：claim 弱證據確定生效、呈現確認畫面等待真人明確
// 點擊確認期間，真人切去查看引用／送達收據／錄音子頁，伺服器上的活動 Work／Case／Owner／
// epoch／狀態在這段等待期間被別的操作改變（例如另一位員工把這個 Thread 的 Work 換了別筆），
// 真人再按返回回到 Thread——這不會經過 maybeContinueWork()（只有 recheck／claim／release 的
// 呼叫路徑才會跑到那裡），單純的子頁導覽＋返回只會重新整理資料、重新呼叫 render()。先前
// render() 算出要不要顯示確認畫面時只比對身分與 Thread 本身，完全沒有重新核對 Case／Work／
// Owner／epoch／狀態——確認按鈕會原樣呈現，真人點下去送出的會是一次用舊接手原因、對著一個
// 已經不是目前活動 Work 的 Work 送出的真正 work.take-over 寫入，不是單純顯示過期。release
// 的人工確認（第二十三輪新增，見 maybeContinueWork() 的說明）走同一套 render() 撤銷檢查，
// 沿用同一個通知產生方式，只是改用這筆續辦自己的 act 決定要提示「重新操作 claim」還是
// 「重新操作 release」。
function continuationRevokedNoticeFor(act) {
  const label = act === 'claim' ? '接手' : '交還';
  return `上一筆等待確認的${label}已經不符合目前的 Thread 狀態` +
    `（Case／Work／Owner／epoch／狀態或權限已變動），已自動撤銷，請重新操作 ${act}。`;
}

export function mount(doc, fetchSession) {
  const ui = new Interaction();
  const api = application(fetchSession);
  const root = doc.getElementById('threadApp');
  const field = id => doc.getElementById(id);
  // Interaction.back() 的 exists() 檢查在目的頁渲染「之前」就要做決定，當下只能查到正在離開、
  // 即將被整個換掉的那一頁，而觸發元件多半屬於目的頁（例如首頁列表上的按鈕），此時必然查不到。
  // 真正能回答「觸發元件在目的頁是否還在」的時機是目的頁 render() 之後；這裡記下這次返回的觸發
  // 元件，在渲染完成後重新核對一次目的地 DOM，而不是只信任 render() 之前已經決定好、而且必然
  // 偏向備援的那個結果。
  let returnTrigger;
  // 已套用過 Interaction 指定焦點的那次讀取。同一次讀取之後的重繪不再把焦點拉回標題。
  let focusedToken;
  // Interaction 會捨棄舊回應。DOM 也須保留新登入已開始編輯的欄位與焦點。
  let sessionGeneration = 0;
  // 轉接收據與續辦共用 Interaction 的原操作歸屬。請求是否仍有效則另外核對 token。
  const transferReceipts = new Map();
  // 結果不明的轉接最近一次查核：{ key, outcome }。鍵與內容仍以 Interaction 的 #pending 為準。
  let transferCheck;
  // 決定畫面的說明與查核只屬於原登入、店家和決定。
  let decisionNotice;
  let leaseConflictToken;
  let paymentReceipt;
  let storeReceipt;
  let travelerDownload;
  let verifyNotice;

  // render() 會換掉整個畫面，原本有焦點的元件隨之消失，瀏覽器會把焦點丟回 body。依序還原：
  // 返回時的觸發元件、開啟畫面時指定的入口、重繪前的同一個元件，都不在就落到畫面標題。
  // 重繪前焦點不在畫面內（首次載入）時不主動搶焦點。
  function focusAfterRender(focused) {
    const { focus, token } = ui.state;
    const targets = [returnTrigger, token === focusedToken ? undefined : focus];
    if (focused) targets.push(focused, ...HEADINGS);
    returnTrigger = undefined;
    focusedToken = token;
    const id = targets.find(target => target && field(target));
    if (id) field(id).focus();
  }

  // 重繪後，剛才按下的位置（before）只能是同一個按鈕或沒有按鈕，連點的下一下才不會按到登出或另一個寫入。
  // 同一個按鈕還在就捲回原位，否則把蓋到這個位置的按鈕往下移。焦點已移到別處時不捲動。
  let pressed;
  function keepPlace(before) {
    const { innerHeight } = doc.defaultView;
    if (before.bottom <= 0 || before.top >= innerHeight) return;
    const same = field(pressed), active = doc.activeElement;
    if (same && (active === same || active === doc.body)) {
      doc.defaultView.scrollBy(0, same.getBoundingClientRect().top - before.top);
    }
    for (const el of root.querySelectorAll('button')) {
      const box = el.getBoundingClientRect();
      if (el === same || box.bottom <= before.top || box.top >= before.bottom ||
          box.right <= before.left || box.left >= before.right) continue;
      const margin = parseFloat(doc.defaultView.getComputedStyle(el).marginTop);
      el.style.marginTop = `${margin + before.bottom - box.top + 8}px`;
      return; // 之後的按鈕隨版面一起下移。
    }
  }

  // 同一個 Thread 畫面重繪時保留還沒送出的輸入，讀取期間打的字不會消失。伺服器已接受的內容由
  // accepted() 先還原成預設值，不會被當成未送出的輸入留下。
  let shownThread;
  function accepted(submitted) {
    for (const [id, value] of Object.entries(submitted)) {
      const el = field(id);
      if (el && el.value === value) el.value = el.defaultValue ?? '';
    }
  }

  // 文字和錄音授權相互獨立，僅保留畫面目前開啟的各一筆。
  const opened = new Map();
  function closeContent(kind, message = '') {
    const current = opened.get(kind);
    if (!current) return;
    opened.delete(kind);
    current.controller.abort();
    clearTimeout(current.timer);
    if (current.player) {
      current.player.onerror = null;
      current.player.pause();
      current.player.removeAttribute('src');
      current.player.load();
      current.player.hidden = true;
      if (current.url) URL.revokeObjectURL(current.url);
    }
    current.note.textContent = message;
    current.button.textContent = current.label;
    current.button.setAttribute('aria-expanded', 'false');
  }

  function clearContent() {
    for (const kind of [...opened.keys()]) closeContent(kind);
    if (travelerDownload) {
      URL.revokeObjectURL(travelerDownload);
      travelerDownload = undefined;
    }
  }

  async function viewContent(kind, id) {
    const state = ui.state;
    const startGen = sessionGeneration;
    if (state.route?.group !== 'thread' || !state.context || doc.hidden) return;
    const event = state.data?.events?.find(row => row.event_id === id);
    if (!event || (kind === 'audio' ? !playableRecording(event) : !event.content_available)) return;
    const active = opened.get(kind);
    closeContent(kind);
    if (active?.id === id) return;
    const button = field(`open-${kind}-${id}`), note = field(`content-${kind}-${id}`);
    const player = kind === 'audio' ? field(`player-${id}`) : null;
    if (!button || !note || (kind === 'audio' && !player)) return;
    const current = { id, note, player, button, label: button.textContent, controller: new AbortController() };
    opened.set(kind, current);
    const route = { group: 'threadContent', id: state.route.id, query: { event: id, kind } };
    const owns = () => opened.get(kind) === current && sessionGeneration === startGen;
    const unavailable = kind === 'text' ? '目前無法讀取這段文字。'
      : event.content_available ? '無法播放這段錄音，可另查逐字稿。' : '無法播放這段錄音。';
    button.textContent = kind === 'audio' ? '關閉錄音' : '收起文字';
    button.setAttribute('aria-expanded', 'true');
    note.textContent = '正在查核存取權…';

    async function read(verify) {
      // 斷線、查核逾時、切店、登出和換頁都清掉原內容。晚到的回應沒有資格更新另一張卡。
      current.timer = setTimeout(() => { if (owns()) closeContent(kind, unavailable); }, 5000);
      try {
        const { data } = await api.read(state.context, route, { signal: current.controller.signal, verify });
        if (!owns()) return;
        if (doc.hidden || ui.state.token !== state.token ||
            ui.state.context?.tenant_id !== state.context.tenant_id ||
            ui.state.context?.store_snapshot !== state.context.store_snapshot) {
          return closeContent(kind);
        }
        clearTimeout(current.timer);
        if (!verify) {
          if (player) {
            note.textContent = '';
            player.onerror = () => { if (owns()) closeContent(kind, unavailable); };
            current.url = URL.createObjectURL(data);
            player.src = current.url;
            player.hidden = false;
          } else note.textContent = data.text;
        }
        current.timer = setTimeout(() => read(true), 2000);
      } catch (error) {
        if (!owns()) return;
        closeContent(kind, unavailable);
        if (error.status === 401 && ui.invalidateOn(error)) render();
      }
    }
    await read(false);
  }

  doc.addEventListener('visibilitychange', () => { if (doc.hidden) clearContent(); });
  doc.defaultView?.addEventListener('pagehide', clearContent);

  function render() {
    clearContent();
    const state = ui.state;
    if (paymentReceipt?.token !== state.token) paymentReceipt = undefined;
    if (storeReceipt?.token !== state.token) storeReceipt = undefined;
    const threadId = state.route?.id;
    // 身分真正終止時（登出、撤權、逾時重新登入）清掉所有按身分隔離的畫面記憶，不留殘跡給
    // 下一個登入或不同租戶的畫面。
    if (['SIGNED_OUT', 'DENIED', 'EXPIRED'].includes(state.phase)) {
      returnTrigger = undefined;
      transferReceipts.clear(); transferCheck = undefined; decisionNotice = undefined;
      paymentReceipt = undefined;
      storeReceipt = undefined;
      leases.clear();
    } else if (state.context && !state.context.capabilities.includes('workbench:write')) {
      // 切回時可能只剩讀權。保留查核原事件的識別，不能在日後恢復寫權時自動送出舊摘要。
      for (const [key, lease] of leases) {
        if (!ui.ownsResource(key)) continue;
        if (lease.pendingLeaseAttempt?.attempt) lease.continuation = undefined;
        else leases.delete(key);
      }
      for (const key of transferReceipts.keys()) {
        if (ui.ownsResource(key)) transferReceipts.delete(key);
      }
    }
    const focused = doc.activeElement?.id;
    const pendingWorkContinuation = currentLease()?.continuation;
    const pendingWork = state.route?.group === 'work' && ui.pendingWork();
    const leaseNotice = state.token === leaseConflictToken ?
      '原租約已失效或變更，無法確認上次操作是否生效。請依目前狀態操作。' : undefined;
    const before = pressed && field(pressed)?.getBoundingClientRect();
    const thread = state.route?.group === 'thread' && state.data
      ? ui.resourceKey() : undefined;
    const inputs = thread && thread === shownThread ? THREAD_INPUTS.map(id => [id, field(id)?.value]) : [];
    shownThread = thread;
    if (state.phase === 'SIGNED_OUT') root.innerHTML = renderLogin();
    else if (state.phase === 'EXPIRED') root.innerHTML = renderLogin('登入逾時，請重新登入。');
    else if (state.phase === 'ERROR' && !state.context) root.innerHTML = renderLogin('無法確認登入狀態，請重新登入。');
    else if (state.phase === 'DENIED') root.innerHTML = renderLogin('目前身分沒有這個範圍的存取權，或工作階段已被收回，請重新登入。');
    else if (state.phase === 'LOADING') root.innerHTML = state.switching ?
      '<p id="home-heading" tabindex="-1" role="status">店家切換中…</p><button data-act="logout" id="logout-btn">登出</button>' :
      '<p id="home-heading" tabindex="-1" role="status">讀取中…</p><button data-act="logout" id="logout-btn">登出</button>';
    else if (isWorkLease(pendingWork?.action) && state.context.capabilities.includes('workbench:write')) {
      root.innerHTML = renderWorkCheck(state, pendingWork);
    }
    else if (supportSession(state.context)) root.innerHTML = renderSupportSession(state, { esc, deadline });
    else if (state.phase === 'ERROR') root.innerHTML = renderError(state);
    else if (state.context?.subject_kind === 'TRAVELER') {
      root.innerHTML = renderTraveler(state, paymentReceipt, verifyNotice);
      const consent = field('consent-confirmed');
      if (consent) consent.checked = false;
    }
    else if (state.route?.group === 'home' && state.route.draftId === PROPOSAL_DRAFT) {
      root.innerHTML = renderProposal(state);
      if (state.actions.includes('propose')) restoreProposal(state);
    }
    else if (['works', 'search'].includes(state.route?.group)) root.innerHTML = renderWorks(state);
    else if (state.route?.group === 'notifications') root.innerHTML = renderNotifications(state);
    else if (Object.hasOwn(STORE_VIEWS, state.route?.group)) {
      root.innerHTML = renderStore(state, state.receipt ?? storeReceipt);
      if (field('onboard-channel')) field('onboard-channel').value = state.route.query?.channel ?? 'DIRECT';
      if (state.route.group === 'onboarding') {
        const docCount = state.data?.documents?.length ?? 0;
        for (let i = 0; i < docCount; i++) {
          const reason = field('withdraw-reason-' + i);
          if (reason) reason.value = '';
        }
        state.data?.supplements?.forEach((_, i) => {
          for (const prefix of ['term-value-', 'term-from-', 'term-to-', 'term-withdraw-', 'term-at-']) {
            if (field(prefix + i)) field(prefix + i).value = '';
          }
        });
        Object.values(state.data?.verticals ?? {}).forEach((v, i) => {
          if (field('vertical-ok-' + i)) field('vertical-ok-' + i).checked = false;
          (v.conflicts ?? []).forEach((_, n) => {
            if (field(`resolve-${i}-${n}`)) field(`resolve-${i}-${n}`).checked = false;
          });
        });
      }
      for (const row of state.data?.members ?? []) {
        const role = field('member-role-' + row.member);
        if (role) role.value = '';
      }
      for (const row of state.data?.notification_preferences ?? []) {
        const box = field('notice-' + row.version);
        if (box) box.checked = false;
      }
      if (state.route.group === 'metrics') {
        field('report-start').value = state.data.start;
        field('report-end').value = state.data.end;
        const goals = state.actions.includes('plan') ? ui.draft('plan')?.goals : undefined;
        for (const row of state.data.options) {
          const goal = field('goal-' + row.option_id);
          if (goal) goal.value = goals?.find(item => item.option_id === row.option_id &&
            item.option_version === row.option_version)?.objective ?? row.title;
        }
      }
      if (field('rule-confirmed')) field('rule-confirmed').checked = false;
    }
    else if (state.route?.group === 'work') root.innerHTML = renderWork(state, leaseNotice);
    else if (state.route?.group === 'decisions') root.innerHTML = renderDecisions(state);
    else if (state.route?.group === 'decision') {
      const notice = decisionNotice?.token === state.token ? decisionNotice.text :
        state.decisionNotFound ? '沒有查到上次送出的決定，這筆仍在等待決定。請重新選擇，只有先到的一筆會成立。' : undefined;
      root.innerHTML = renderDecision(state, notice);
    }
    else if (THREAD_SUBVIEWS[state.route?.group]) root.innerHTML = THREAD_SUBVIEWS[state.route.group](state, threadId);
    else if (state.route?.group === 'thread') {
      // 不論這次 render() 是怎麼被觸發的（recheck、子頁返回、或任何其他重整），只要還有一筆
      // 等待真人確認的續辦（claim 或 release，見 maybeContinueWork() 的說明），就在這裡重新
      // 核對一次目前的投影是否仍與確認當下一致；不一致就撤銷並提示真人，不是只比對身分與
      // Thread——見 continuationRevokedNoticeFor() 旁的說明。
      let pendingConfirmation, continuationRevokedNotice;
      if (pendingWorkContinuation?.awaitingConfirmation && pendingWorkContinuation.threadId === threadId) {
        if (continuationStillPending(pendingWorkContinuation, state)) {
          pendingConfirmation = pendingWorkContinuation;
        } else {
          continuationRevokedNotice = continuationRevokedNoticeFor(pendingWorkContinuation.act);
          leases.delete(thread);
        }
      }
      root.innerHTML = renderThread(state, transferReceipts.get(thread), pendingConfirmation,
        continuationRevokedNotice ?? leaseNotice, transferCheck);
    }
    else root.innerHTML = renderHome(state);
    for (const [id, value] of inputs) {
      const el = field(id);
      if (!el || value === undefined) continue;
      const initial = el.value;
      el.value = value;
      // 下拉選單的選項可能已隨新資料消失，此時維持新畫面的預設選項。
      if (el.value !== value) el.value = initial;
    }
    if (state.phase !== 'LOADING') focusAfterRender(focused);
    if (before) keepPlace(before);
  }

  async function guarded(action) {
    const generation = sessionGeneration;
    try {
      const result = action();
      const { phase, route, switching } = ui.state;
      if (phase === 'LOADING' && !switching && ['works', 'search', 'home', 'metrics', 'support'].includes(route?.group)) render();
      await result;
    } catch { /* 狀態已由 Interaction 更新或維持原樣，下面重繪。 */ }
    // 還在讀取代表另一個較晚的操作接手了畫面，由它完成時重繪，不先換成沒有任何操作的畫面。
    if (generation === sessionGeneration && ui.state.phase !== 'LOADING') render();
  }

  // Thread 租約及尚未送出的人工輸入按原 Thread 隔離。第二段一旦送出就只以 Work 待查鍵為準。
  const leases = new Map();
  function currentLease() {
    if (ui.state.route?.group === 'thread') return leases.get(ui.resourceKey());
  }

  // pendingLeaseAttempt 獨立保留最初送出的 event_id、attempt、action 與 epoch。
  // 弱證據可能先解除 Interaction 的 pending，仍須查核原事件才可自動交還。
  // Codex 獨審接續二十二輪重現（第二十三輪，候選 69c19db3d979f6c91b15bf74b719f0feb919f322
  // 退修）：二十一、二十二輪陸續把「尚未確認過端點存在時，連續幾次 404 才算數」的門檻從 1
  // 提高到 2，但重複的 RESOURCE_NOT_FOUND 本身無法獨立確認「這個部署沒有這個端點」或「原鍵
  // 已經查核到確定結果」——任何固定門檻都能用同樣手法構造出「門檻次數以內剛好都是 404、
  // 門檻之後才查到明確結果」的序列（`sed '2052s/=== 2/=== 3/;2053s/=== 3/=== 2/'
  // thread_workbench_dom.test.mjs` 把既有回歸的模擬回應換成 404→404→false→true 就重現：
  // 門檻＝2 在真正查到 verified:false 之前就先被兩次 404 觸發，對一筆從未查核到任何明確結果
  // 的原鍵誤放行 return-to-ai）。不再提高門檻次數——這個方向治標不治本。改為徹底不再用
  // 404 的次數本身判斷「這個部署是否具備這個端點」：404（不論是否已確認過端點存在、不論第
  // 幾次）一律與逾時／5xx／網路同一處理（FAILED，維持 pendingLeaseAttempt，下次 recheck
  // 繼續查核）——任意次數的 404 都保留原鍵記憶與人工填寫的摘要，只有真正查到 verified:true
  // 這個強證據才會自動續辦一次；lease-evidence 本身因此不再對外產生「確定這個部署沒有這個
  // 端點」的判斷。
  //
  // 這個管道因此可能永遠查不到明確結果（例如這個部署真的從未部署這個端點，見下方
  // maybeContinueWork() 對 release 新增的人工確認分支，以及既有相容測試改為驗證「安全停留
  // ／改走明確人工確認」，不是改為驗證「仍然自動交還」）。claim 本來就一律要求真人明確點擊
  // 確認（見 maybeContinueWork() 的既有說明：沒有 actor_id 錨點可以自動排除「剛好是別人取得
  // 同一個轉移形狀」），release 現在在 lease-evidence 從未查到 verified:true 時也走同一條
  // 人工確認路徑，不再無條件信任「弱證據 2 次一致觀察＋lease-evidence 連續 404」這個組合
  // 自動送出真正的 work.return-to-ai 寫入；一旦真的查到 verified:true，兩者都仍會用這個
  // 強證據略過人工確認直接續辦（release 維持既有自動續辦，claim 仍要求確認——claim 缺 actor_id
  // 錨點的既知殘留風險與 lease-evidence 是否查得到端點無關，見 continuationApplied() 的說明）。
  async function leaseEvidenceOutcome(threadId, context, attempt) {
    const kind = { claim: 'CLAIM', release: 'RETURN' }[attempt?.action];
    if (!kind || !attempt.attempt || !Number.isSafeInteger(attempt.expected_epoch)) return { outcome: 'NO_CHANNEL' };
    try {
      const result = await api.command(context, { group: 'thread', id: threadId }, { action: 'lease-evidence',
        body: { event_id: attempt.key, kind, attempt_id: attempt.attempt.id, expected_epoch: attempt.expected_epoch } });
      return { outcome: result?.verified === true ? 'VERIFIED' : 'UNVERIFIED' };
    } catch (error) {
      return { outcome: 'FAILED', error };
    }
  }

  // 光是 ownership.state／owner_epoch 剛好轉成續辦在等的形狀，不能證明「是這次 claim／release
  // 真的生效了」——同一個 Thread 上，別的操作（例如別人換了這個 Thread 的 active_work）剛好
  // 造成一模一樣的轉移形狀也完全可能，尤其租約逾時後重新被別人取得時。目前關聯（active_case／
  // active_work 是否還是續辦記住的那一個）是唯一能額外核對、用來排除「這個轉移其實是別的事件
  // 造成的」的既有欄位；不吻合就不是這次續辦的證據，寧可放棄續辦也不能對一個已經不相關的
  // Case／Work 送出 work.take-over／return-to-ai。
  function continuationCurrent(continuation, header) {
    return header?.active_case?.id === continuation.caseId && header?.active_work?.id === continuation.workId;
  }

  // claim／release 側確認之後（awaitingConfirmation=true）畫面會持續呈現這筆續辦，直到真人
  // 明確點擊確認或放棄；但確認之前的任何一次 render 或送出之前，都可能讀到一個已經不是當初
  // 核對確認畫面那一刻的新投影——真人在這段等待期間切去查看引用／收據／錄音子頁，伺服器上的
  // Case／Work／Owner／epoch／狀態被別的操作改變後再按返回，不會經過 maybeContinueWork()
  // （只有 recheck／claim／release 的呼叫路徑才會跑到那裡）。這裡重新核對 Thread（由呼叫端
  // 比對 threadId）、Case、Work（continuationCurrent）、Owner（跟當初呈現確認畫面時記下的
  // confirmedOwnerId 比，不是跟 priorOwnerId 比——claim 本來就該換成新 owner，release 應用後
  // confirmedOwnerId 必然等於 priorOwnerId，見 continuationApplied() 的 release 分支）、epoch
  // 與狀態（必須仍是這個動作對應的目標狀態且 epoch 仍是 fromEpoch+1，不能是又被別的操作推進
  // 過的新轉移）、以及寫入權限（actions 只列出下一步可做的操作，成立後不再包含這個動作本身，因此
  // 直接看登入的權限，並且沒有另一筆未完成的操作）。任何一項不符，一律視為這筆確認已經失效，由
  // 呼叫端撤銷並提示真人，不自動送出、也不把舊人工資訊套到新的 Work 上。
  function continuationStillPending(continuation, { data, context, pending }) {
    const header = data?.header;
    if (!continuation?.awaitingConfirmation) return false;
    if (currentLease()?.continuation !== continuation) return false;
    if (!continuationCurrent(continuation, header)) return false;
    if (pending || !context.capabilities.includes('workbench:write')) return false;
    const ownership = header?.ownership;
    const target = continuation.act === 'claim' ? 'HUMAN_ACTIVE' : 'AI_RESUME_PENDING';
    return !!ownership && ownership.owner?.id === continuation.confirmedOwnerId &&
      ownership.state === target && ownership.owner_epoch === continuation.fromEpoch + 1;
  }

  // Codex 十一輪獨審重現：owner 若從查核一開始就已經是「別人」且從未在兩次重整之間變動過
  // （例如 release 逾時查核期間，另一位員工的租約轉移剛好在我們自己第一次重整之前就已落地，
  // 之後維持穩定），interaction.mjs 的 confirmWeak() 會把這兩次穩定觀察判定為弱 RESOLVED
  // （owner 一致性檢查比對的是「兩次觀察彼此是否一致」，不是「跟我們自己送出前的 owner 是否
  // 一致」——見 confirmWeak() 註解的既知殘留風險），讓這裡的 continuationApplied() 在完全沒有
  // 核對 owner 的情況下對一個其實不是我們這次 release 造成的轉移自動續辦 work.return-to-ai。
  // release 不像 claim 需要換人（方向翻轉本來就該換 owner，見 interaction.mjs 的 sameDirection），
  // services/conversations/ownership.py:96-97 的 RETURN 轉移本身要求 `event.actor ==
  // current["owner"]` 且 result 不改寫 owner 欄位——任何一次真正由我們自己這次 release 造成的
  // AI_RESUME_PENDING，owner 必然原封不動等於我們送出 release 之前讀到的那個 owner（因為伺服器
  // 只接受「交還者就是目前的 owner」這一種 RETURN）；owner 若跟送出前不同，不論兩次觀察是否
  // 彼此一致，都確定不是我們這次 release 造成的轉移，寧可放棄續辦（continuation 留在人工查核，
  // 人工填寫的交還摘要與未完事項不遺失）。claim 沒有這個可比對的錨點——claim 成功後 owner 本來
  // 就會換成送出者本人，但用戶端不知道自己的 actor_id（/v1/context 未提供，見
  // services/application/http.py:287 與 specs/full_v1/application/timeline.md 已知缺口），
  // 無法比對新 owner 是否真的是自己，這部分殘留風險只能靠伺服器契約補齊，不在本卡 write_scopes
  // 內用猜測解決。
  //
  // Codex 十二輪獨審重現：release 有 priorOwnerId 錨點可以直接排除，claim 沒有——但「沒有錨點
  // 可以自動排除」不等於「可以直接當作自動排除了」。十一輪只把 claim 側這個殘留風險記成已知
  // 缺口、測試斷言維持誤續辦（`takeOverCalls === 1`）照樣算通過，等於放任 `maybeContinueWork()`
  // 對一個真假不明的轉移自動送出一次真正的 work.take-over（把接手原因併到一個可能根本不是我們
  // 租約的 Work，是一次真正的錯誤寫入，不是單純顯示誤判）。這個風險不需要等伺服器新增 actor_id
  // 才能在前端擋下：見下面 maybeContinueWork() 對 claim 動作改為要求真人明確點擊確認，才會真的
  // 呼叫 continueWork()，而不是這裡再新增猜不出來的核對條件。
  function continuationApplied(continuation, header) {
    if (!continuation || !header?.ownership || currentLease()?.continuation !== continuation ||
        !continuationCurrent(continuation, header)) return false;
    if (continuation.act === 'release' && header.ownership.owner?.id !== continuation.priorOwnerId) return false;
    const target = continuation.act === 'claim' ? 'HUMAN_ACTIVE' : 'AI_RESUME_PENDING';
    return header.ownership.state === target && header.ownership.owner_epoch === continuation.fromEpoch + 1;
  }

  // 只有從 Thread 暫時切來的續辦才自動返回。清單、搜尋、通知開啟的詳情留在原工作。
  function finishWork(route, outcome) {
    const reading = route.leaseThreadId ? ui.back() : ui.refresh();
    if (outcome === 'CLEARED') leaseConflictToken = ui.state.token;
    return reading;
  }

  async function recheckWork() {
    const { route } = ui.state;
    const reading = ui.refresh();
    const { token } = ui.state;
    await reading;
    const state = ui.state;
    if (state.token !== token || !state.context?.capabilities.includes('workbench:write')) return;
    const pending = ui.pendingWork();
    if (!isWorkLease(pending?.action)) {
      // 原工作讀取失敗而尚未送出，或伺服器明確拒絕。回到原對話，重新核對能否續辦。
      if (route.leaseThreadId && state.phase === 'READY' && !pending) {
        await ui.back();
        await maybeContinueWork();
      }
      return;
    }
    const result = await ui.checkWorkLease(token);
    if (ui.state.token === token && result?.settled) await finishWork(route, result.outcome);
  }

  // 新一輪接手可在查明舊鍵已失效後繼續。交還則仍須查到目前這份租約的本人接手事件。
  let checkingLease;
  async function beforeLeaseChange(act, pending) {
    const { route, data, token } = ui.state;
    const { active_work, active_case, ownership } = data.header;
    const work = { group: 'work', id: active_work.id };
    const expected = pending.body.expected_lease;
    const originalTakeover = pending.action === 'take-over' && expected && expected.attempt_id === ownership.handoff_attempt?.id &&
      expected.owner_epoch === ownership.owner_epoch;
    if (pending.unknown && isWorkLease(pending.action) && expected?.thread_id === route.id &&
        pending.body.case_id === active_case?.id && (act === 'claim' || originalTakeover)) {
      // 查核期間 Thread 仍可操作。同頁連按須等第一筆完成，離頁後的新查核不受舊頁影響。
      if (checkingLease === token) return false;
      checkingLease = token;
      try {
        const result = await ui.checkWorkLease(token);
        if (!result || ui.state.token !== token) return false;
        if (result.settled) {
          if (result.sameLease && (act === 'claim' || result.outcome === 'VERIFIED')) return true;
          await finishWork(route, result.outcome);
          return false;
        }
      } finally {
        if (checkingLease === token) checkingLease = undefined;
      }
    }
    await ui.open({ ...work, leaseThreadId: route.id },
      { entry: 'home-heading', trigger: act + '-btn', fallback: 'thread-heading' });
    return false;
  }

  async function continueWork(continuation) {
    if (currentLease()?.continuation !== continuation) return;
    const thread = ui.resourceKey();
    const route = { group: 'work', id: continuation.workId, leaseThreadId: continuation.threadId };
    const reading = ui.open(route);
    const { token } = ui.state;
    await reading;
    if (ui.state.token !== token || leases.get(thread)?.continuation !== continuation) return;
    const expected_lease = { thread_id: continuation.threadId, attempt_id: continuation.attempt?.id ?? null,
      owner_epoch: continuation.fromEpoch + 1 };
    const [action, body] = continuation.act === 'claim' ?
      ['take-over', { case_id: continuation.caseId, reason: continuation.reason, expected_lease }] :
      ['return-to-ai', { case_id: continuation.caseId, ai_proposal: continuation.proposal, expected_lease }];
    if (!ui.state.actions.includes(action)) return;
    const request = ui.submit(token, action, body);
    const sent = ui.state;
    // 只有通過驗證並建立 Work 原鍵，才能交由 Interaction 追蹤。之後 Thread 不得再續送一次。
    if (sent.phase !== 'SUBMITTING' || sent.pending?.action !== action) return request;
    leases.delete(thread);
    const received = await request;
    const result = ui.state;
    if (result.phase === 'RECEIVED' && result.token === received) return finishWork(route);
    // 明確拒絕也可能是先前同一租約已經成立。查不到則保留衝突，不能當作失聯重送。
    if (result.token !== sent.token || result.phase !== 'ERROR' || action !== 'take-over') return;
    const checked = await ui.checkWorkLease(result.token, sent.pending);
    if (ui.state.token === result.token && checked?.outcome === 'VERIFIED') await finishWork(route);
  }

  // transfer-evidence 核對的 case_id 範圍是 session 自己的 case（services/conversations/
  // timeline_projection.py 的 session.case），不是 Thread 當下的 active_case：同一個 Thread 可能有
  // 多個 Case，也可能沒有活動 Case。
  const caseOf = (data, session_id) => data?.sessions?.find(s => s.session_id === session_id)?.case?.id;
  const transferEvidence = (context, threadId, { caseId, sessionId, attempt_id }) =>
    api.command(context, { group: 'thread', id: threadId }, { action: 'transfer-evidence',
      body: { case_id: caseId, session_id: sessionId, attempt_id } });

  // 重讀 Thread 後，仍結果不明的轉接以原鍵查核。鍵與會話取自 Interaction 保留的原請求，案件取自
  // 剛重讀的同一會話。查到就留下收據並釋放卡住的操作，查不到或查核失敗都維持結果不明。
  async function checkTransfer() {
    const { route, context, token, data, pending } = ui.state;
    if (route?.group !== 'thread' || !data || !pending?.unknown || pending.action !== 'transfer') return;
    const receipt = { state: 'REQUESTED', attempt_id: pending.key, localAttempt: pending.key, sessionId: pending.body.session_id,
      caseId: caseOf(data, pending.body.session_id) };
    let evidence, failure;
    if (receipt.caseId) { // 沒有案件就沒有完整的查核範圍，不能宣稱查過。
      try { evidence = await transferEvidence(context, route.id, receipt); } catch (error) { failure = error; }
    }
    // 查核期間登出、切店、離開或重新整理都會換掉 token，晚到的結果不套用。
    if (ui.state.token !== token || (failure && ui.invalidateOn(failure))) return;
    if (!evidence?.status) {
      transferCheck = { key: pending.key, outcome: evidence?.status === null ? 'NOT_FOUND' : 'FAILED' };
      return;
    }
    transferCheck = undefined;
    transferReceipts.set(ui.resourceKey(), { ...receipt, evidence });
    ui.forget(route, pending.key);
    await ui.refresh();
  }

  // recheck 確定了卡住的 claim／release 到底有沒有生效之後，若正好有一筆等待續辦的 Work，
  // 依查核結果決定續辦或放棄（放棄不是遺失——是這次 claim／release 確定沒有生效，使用者
  // 本來就可以、也應該重新操作，下一次送出會設定一筆新的 continuation）。
  //
  // 續辦本身（work.take-over／return-to-ai）送出後也可能逾時，卡在 work 路由；這種情況不能
  // 對同一個 work 資源自動重送，只查核原操作（take-over 查原事件，return-to-ai 重讀原 Thread），
  // 查不到證據就維持查核中，不假裝已經解決。
  //
  // Codex 十二輪獨審重現：claim 側沒有 release 的 priorOwnerId 錨點（見 continuationApplied()
  // 的說明），`continuationApplied()` 對 claim 回傳 true 只代表「轉移形狀連續兩次一致」，不代表
  // 「真的是我們這次 claim 生效」——用戶端沒有 actor_id 可排除「剛好是別人取得同一個轉移形狀」
  // 這個已知缺口。不能因為缺乏伺服器契約就放任自動送出一次真正的 work.take-over（那是一次真正
  // 的錯誤寫入，不只是顯示誤判）；也不能因為缺乏錨點就乾脆放棄這筆續辦（會悄悄弄丟人工填寫的
  // 接手原因，讓真人以為操作已經結束）。claim 改為交由真人明確點擊確認（見 handle() 的
  // confirm-take-over／abandon-take-over 分支）才真的呼叫 continueWork()，查核畫面與人工資訊
  // 持續保留。
  //
  // Codex 獨審接續二十二輪重現（第二十三輪）：release 先前只要 priorOwnerId 可驗證就無條件
  // 自動續辦，理由是「lease-evidence 連續 404 達到門檻代表這個部署真的沒有這個端點，退回
  // 純弱證據機制」——但見 leaseEvidenceOutcome() 的說明，404 的次數本身無法獨立確認這件事，
  // 門檻已經移除；lease-evidence 現在只會在真正查到 verified:true 時才清空 pendingLeaseAttempt
  // 解除攔阻。這代表 pendingLeaseAttempt 可能因為這個部署真的從未部署這個端點而永遠查不到
  // verified:true——這種情況不能無限期靜靜卡住不給任何出口（人工填寫的交還摘要與未完事項
  // 雖然保留，但真人也需要知道「查不到強證據，但弱證據已經判定轉移形狀吻合」這件事，自己決定
  // 要不要繼續），也不能像先前一樣把「弱證據吻合＋查無法證實端點不存在」直接當成足以自動送出
  // 一次真正的 work.return-to-ai 寫入。release 現在在 pendingLeaseAttempt 仍未解除（lease-
  // evidence 還沒查到 verified:true）時，與 claim 走同一條人工確認路徑（見下面
  // renderContinuationConfirmation()／handle() 的 confirm-return-to-ai／abandon-return-to-ai
  // 分支），不自動呼叫 continueWork()；一旦 lease-evidence 真正查到 verified:true（或這個
  // attempt 本身從一開始就沒有可查核的 attempt，attempt.attempt 為 null，沿用既有純弱證據
  // 機制)，pendingLeaseAttempt 已經清空，才用這個強證據略過人工確認直接續辦——claim 缺
  // actor_id 錨點的既知殘留風險與 lease-evidence 是否查得到端點無關，即使查到 verified:true
  // 仍要求人工確認（見 continuationApplied() 的說明），release 則沒有這個殘留風險，强證據
  // 到手即可直接續辦。
  async function maybeContinueWork() {
    const lease = currentLease();
    const continuation = lease?.continuation;
    if (!continuation) return;
    if (ui.state.route?.group === 'thread' && ui.state.route.id === continuation.threadId) {
      if (ui.state.phase !== 'READY' || ui.state.pending) return;
      // lease-evidence（leaseEvidenceOutcome()／recheck 分支）按原始 event_id／attempt／
      // expected_epoch 查核持久化歷史，比 continuationApplied() 單純比對「轉移形狀連續兩次
      // 一致」更可信——後者承認無法排除「別次同一個 actor 的操作恰好造成一模一樣的轉移
      // 形狀」（見 interaction.mjs 既有說明）。只要這個 Thread／已驗證登入還有一筆尚未解除的
      // pendingLeaseAttempt（存在本身就代表還沒查到明確的 verified:true——見該記憶宣告處與
      // leaseEvidenceOutcome() 的說明，404 不再能讓這筆記憶被清空），這筆原鍵就還沒有強證據，
      // 不能單憑 continuationApplied() 的弱證據自動對 Work 送出真正的寫入。attempt.attempt
      // 本身是 null（例如第一次從 AI_ACTIVE claim，當下還沒有任何 handoff attempt 可核對）時
      // pendingLeaseAttempt 不會被設定，維持既有純弱證據機制（release 直接續辦、claim 仍要求
      // 確認，見下方）。
      const unresolved = lease.pendingLeaseAttempt?.attempt;
      if (!continuationApplied(continuation, ui.state.data?.header)) {
        // 轉移形狀還不吻合：若這筆查核仍可能查到強證據，保留這筆續辦與人工資訊繼續等待，
        // 不是確定失敗；否則（純弱證據，從一開始就沒有可查核的 attempt）才真的放棄。
        if (!unresolved) leases.delete(ui.resourceKey());
        return;
      }
      if (!unresolved && continuation.act === 'release') { await continueWork(continuation); return; }
      lease.continuation = { ...continuation, awaitingConfirmation: true,
        confirmedOwnerId: ui.state.data.header.ownership.owner?.id };
      return;
    }
  }

  function warnWork(message) {
    const notice = field('work-error');
    notice.textContent = message;
    notice.focus();
  }

  // 三種決定共用 DEV-71 選項、單次送出及原頁查核。HTTP 契約分別綁定選項欄位與批准。
  async function submitDecision(action) {
    const { token, data, route } = ui.state;
    const work = route.group === 'work';
    const generation = sessionGeneration;
    const identity = ui.resourceKey();
    const option = data.options.find((_, i) => field(`decision-option-${i}`)?.checked);
    if (!option) {
      const text = '請先選擇一項決定，再送出。';
      if (work) return warnWork(text);
      decisionNotice = { token, text };
      return render();
    }
    return guarded(async () => {
      decisionNotice = undefined;
      let refusal;
      try {
        await ui.submit(token, action, { [work ? 'selected_option_id' : 'option_id']: option.option_id });
      } catch (error) { refusal = error; }
      const next = ui.state;
      if (generation !== sessionGeneration || ui.resourceKey() !== identity || next.phase === 'CHECK_ORIGINAL') return;
      if (next.phase === 'ERROR') {
        if (work) return; // 工作版本衝突由原工作頁提示，保留人工查核入口。
        refusal = next.error;
      }
      if (!refusal && next.phase !== 'RECEIVED') return;
      const refresh = ui.refresh();
      const reading = ui.state.token;
      await refresh;
      if (!work && refusal && ui.state.token === reading && ui.state.phase === 'READY') {
        decisionNotice = { token: reading, text: `這次決定沒有成立：${refusal.detail || '這份內容已不能送出'}。以下是目前狀態。` };
      }
    });
  }

  function proposalDraft() {
    const draft = Object.fromEntries(PROPOSAL_FIELDS.map(key => [key, field(`proposal-${key}`).value]));
    draft.channels = PROPOSAL_CHANNELS.filter(c => field(`proposal-${c}`).checked);
    return draft;
  }

  function showProposalScope({ data, context }, draft) {
    const selected = data.available_cases.find(c => c.case_id === draft.case);
    const scope = [`店家 ${context.tenant_id}`, selected ? `${selected.label}（${selected.case_id}）` : '尚未選擇案件',
      draft.name.trim() || '尚未填寫服務名稱', draft.channels.join('、') || '尚未選擇渠道'];
    field('proposal-scope').textContent = scope.join('　');
    const next = field('proposal-next'), message = proposalNext(draft);
    if (next.textContent !== message) next.textContent = message;
    field('work-error').textContent = '';
  }

  function restoreProposal(state) {
    const draft = ui.draft('propose') ?? {};
    for (const key of PROPOSAL_FIELDS) field(`proposal-${key}`).value = draft[key] ?? '';
    for (const c of PROPOSAL_CHANNELS) field(`proposal-${c}`).checked = !!draft.channels?.includes(c);
    showProposalScope(state, proposalDraft());
  }

  async function submitWork(action, item) {
    const { data, route, token, canRetry, pending } = ui.state;
    const generation = sessionGeneration;
    if (action === 'propose' ? route.draftId !== PROPOSAL_DRAFT : route.group !== 'work') return;
    let body;
    const retry = action === 'resend-complaint';
    if (retry) {
      if (!canRetry || !complaintAction(pending?.action)) return;
    } else if (complaintAction(action)) {
      const c = data.complaints?.[0];
      if (!c?.available_actions?.includes(action)) return;
      body = { complaint_id: c.id, order_id: c.order_id, expected_revision: c.revision };
      if (action === 'follow-up') {
        const items = field('follow-items').value.split('\n').map(s => s.trim()).filter(Boolean);
        if (!items.length || new Set(items).size !== items.length) return warnWork('請填入不重複的待查項目。');
        if (Date.parse(c.follow_up_due_at) <= Date.now()) return warnWork('跟催期限已失效，請重新查核原工作。');
        Object.assign(body, { operation: 'FOLLOW_UP', expected_due_at: c.follow_up_due_at,
          unresolved_items: items, waiting_for_customer: field('wait-for-customer').checked });
      } else {
        const items = c.unresolved_items ?? [];
        if (!field('resolve-confirm').checked || !items.every((_, i) => field('cleared-' + i).checked)) {
          return warnWork('請逐項核對目前待查內容，確認已處理所有爭議。');
        }
        const reason = field('resolution-reason').value.trim();
        if (!reason) return warnWork('請填寫旅客可以查看的結案理由。');
        Object.assign(body, { operation: 'RESOLVE', resolution_reason: reason, cleared_items: items });
      }
    } else if (action === 'propose') {
      body = proposalBody(proposalDraft());
    } else if (action === 'stop') {
      const reason = field('stop-reason').value.trim();
      if (!reason) return warnWork('請提供停止工作的原因。');
      body = { reason };
    } else if (action === 'observe') {
      const row = data.improvements?.find(candidate => candidate.id === item);
      const control = field('observe-action-' + item)?.value;
      if (!row || !['EXTEND', 'STOP'].includes(control)) return warnWork('請選擇延長觀察或停止追蹤。');
      const plan = row.observation.plan;
      body = { work_id: route.id, proposal_id: item, expected_revision: row.revision,
        sequence: plan.sequence ?? 0, control };
      if (control === 'EXTEND') {
        body.end = field('observe-end-' + item)?.value;
        if (!reportPeriod({ start: plan.end, end: body.end })) return warnWork('請選擇晚於原迄日的日期。');
      }
    } else if (action === 'schedule') {
      const task = data.publication_tasks.find(t => t.task_id === item);
      const command = field(`schedule-command-${item}`)?.value;
      if (!scheduleCommands(task).includes(command)) return warnWork('請選擇目前可用的排程異動。');
      body = { task_id: item, command, expected_control: task.schedule.control, expected_sequence: task.schedule.sequence };
      if (command === 'REPORT_MANUAL') {
        const ref = field(`schedule-evidence-${item}`)?.value.trim();
        if (!reportReference(ref)) return warnWork('請輸入原系統的證據識別，限 128 字以內，不接受網址。');
        Object.assign(body, { evidence_ref: ref, if_match_version: task.schedule.manual.version });
      }
    } else if (action === 'input') {
      const asset_ref = field('work-asset-ref').value;
      const rights_confirmed = field('work-rights-confirmed').checked === true;
      const waived = field('work-asset-waived').checked;
      if (waived && (asset_ref || rights_confirmed)) return warnWork('不使用素材時，請清空參考並取消勾選使用權。');
      if (!waived && !asset_ref.trim()) return warnWork('請提供素材參考，或選擇本次不使用素材。');
      body = waived ? { asset_waived: true } : { asset_ref, rights_confirmed };
    } else if (action === 'request-decision' && data.status === 'WAITING_DECISION') {
      if (!(Date.parse(data.decision_card.expires_at) > Date.now())) return warnWork('決定已過期，請重新查核。');
      body = { expires_at: data.decision_card.expires_at };
    } else if (action === 'request-decision') {
      const expires = new Date(field('work-expires-at').value);
      if (!(expires.getTime() > Date.now())) return warnWork('請填寫晚於現在的決定期限。');
      body = { expires_at: expires.toISOString() };
    } else return;
    try {
      if (retry) await ui.resend(token);
      else await ui.submit(token, action, body);
    } catch (error) {
      // Forms 在送出前拒絕欄位時保留輸入與原畫面。HTTP 失敗由 Interaction 的狀態顯示。
      if (token === ui.state.token) warnWork(proposalError(error.code));
      return;
    }
    if (generation !== sessionGeneration) return;
    return guarded(async () => {
      const state = ui.state;
      if ((retry || complaintAction(action) || ['stop', 'schedule', 'observe'].includes(action)) && state.phase === 'CHECK_ORIGINAL' &&
          state.route?.group === 'work' && state.route.id === route.id) return ui.refresh();
      if (state.phase !== 'RECEIVED') return;
      // 建立後直接以原編號重讀，返回時回到來源清單，不能回到已交代的表單。
      if (action === 'propose' && state.route.draftId === PROPOSAL_DRAFT) {
        await ui.open({ group: 'work', id: state.receipt.id, caseId: body.case_id },
          { entry: 'work-heading', trigger: 'open-proposal-btn', fallback: 'works-heading' }, { replace: true });
      } else if (state.route.group === 'work' && state.route.id === route.id) await ui.refresh();
    });
  }

  async function viewTravelerContent(id) {
    const state = ui.state;
    const startGen = sessionGeneration;
    if (state.route?.group !== 'travelerWork' || !state.context || doc.hidden) return;
    const event = state.data?.contact?.events?.find(row => row.event_id === id);
    if (!event?.content_available) return;
    const active = opened.get('travelerText');
    closeContent('travelerText');
    if (active?.id === id) return;
    const button = field(`traveler-open-text-${id}`), note = field(`traveler-event-content-${id}`);
    if (!button || !note) return;
    const current = { id, note, player: null, button, label: button.textContent, controller: new AbortController() };
    opened.set('travelerText', current);
    const route = { group: 'travelerContent', id: state.route.id, query: { event: id, kind: 'text' } };
    const owns = () => opened.get('travelerText') === current && sessionGeneration === startGen;
    const unavailable = '目前無法讀取這段文字。';
    button.textContent = '收起文字';
    button.setAttribute('aria-expanded', 'true');
    note.textContent = '正在查核存取權…';

    async function read(verify) {
      current.timer = setTimeout(() => { if (owns()) closeContent('travelerText', unavailable); }, 5000);
      try {
        const { data } = await api.read(state.context, route, { signal: current.controller.signal, verify });
        if (!owns()) return;
        if (doc.hidden || ui.state.token !== state.token ||
            ui.state.context?.tenant_id !== state.context.tenant_id) {
          return closeContent('travelerText');
        }
        clearTimeout(current.timer);
        if (!verify) note.textContent = data.text;
        current.timer = setTimeout(() => read(true), 2000);
      } catch (error) {
        if (!owns()) return;
        closeContent('travelerText', unavailable);
        if (error.status === 401 && ui.invalidateOn(error)) render();
      }
    }
    await read(false);
  }

  async function submitTraveler(action) {
    const { token, route, data, actions, canRetry, pending } = ui.state;
    const warn = message => {
      const notice = field('traveler-error');
      notice.textContent = message;
      notice.focus();
    };
    const retry = action.startsWith('resend-');
    const command = retry ? action.slice(7) : action;
    if (travelerMessageAction(command)) {
      if (route?.group !== 'travelerWork' || (retry ? !canRetry || pending?.action !== command : !actions.includes(command))) return;
      let body;
      if (!retry) {
        if (command === 'ask') {
          const message = field('traveler-ask-message')?.value.trim();
          if (!message) return warn('請輸入想詢問的內容。');
          body = { message };
        } else if (command === 'correct') {
          const correction = field('traveler-correct-text')?.value.trim();
          if (!correction) return warn('請輸入欲更正的內容。');
          body = { correction };
        } else if (command === 'attach') {
          const attachment_id = field('traveler-attach-id')?.value;
          const note = field('traveler-attach-note')?.value.trim();
          const selected = data?.contact?.attachments?.find(a => a.attachment_id === attachment_id);
          if (!selected || !note) {
            return warn('請選擇已上傳的受管附件並填寫補件說明。');
          }
          body = { attachment_id: selected.attachment_id, purpose: selected.purpose, note };
        } else {
          const reference = field('traveler-resume-ref')?.value.trim();
          const message = field('traveler-resume-message')?.value.trim();
          if (!reference || !message) return warn('請填寫前次參考與接續內容。');
          body = { reference, message };
        }
      }
      return guarded(async () => {
        if (retry) await ui.resend(token);
        else await ui.submit(token, command, body);
        const current = ui.state;
        if (current.route?.group === route.group && current.route.id === route.id &&
            ['RECEIVED', 'CHECK_ORIGINAL'].includes(current.phase)) await ui.refresh();
      });
    }
    if (command === 'human' || command === 'reopen') {
      if (route?.group !== 'travelerWork' || (retry ? !canRetry || pending?.action !== command : !actions.includes(command))) return;
      let body;
      if (!retry && command === 'reopen') {
        const c = data.complaint;
        if (!canReopen(c)) return warn('跟催期限已失效，請重新查核原行程。');
        const reason = field('reopen-reason').value.trim();
        const evidence = field('reopen-evidence').value.trim();
        const items = field('reopen-pending').value.split('\n').map(s => s.trim()).filter(Boolean);
        if (!reason || !evidence || !items.length || new Set(items).size !== items.length) {
          return warn('請輸入重開原因、新證據摘要和不重複的待查項目。');
        }
        body = { operation: 'REOPEN', complaint_id: c.id, expected_revision: c.revision,
          expected_due_at: c.reopen_due_at, reason, evidence, unresolved_items: items };
      }
      return guarded(async () => {
        if (retry) await ui.resend(token);
        else await ui.submit(token, action, body ?? { expected_epoch: data.contact.owner_epoch });
        const current = ui.state;
        if (current.route?.group === route.group && current.route.id === route.id &&
            ['RECEIVED', 'CHECK_ORIGINAL'].includes(current.phase)) await ui.refresh();
      });
    }
    const refund = data?.refund_preview;
    if (route.group !== 'traveler' || (!data?.booking && !(refund && action === 'accept')) ||
        (action === 'payment-handoff' && paymentReceipt)) return;
    if (action === 'accept') {
      if (refund && Date.parse(refund.expires_at) <= Date.now()) return warn('退款試算已失效，請返回原行程重新查核。');
      if (!refund && !currentQuote(data.booking)) return warn('這份報價已失效，請重新查核。');
      if (!field('consent-confirmed')?.checked) return warn(refund ?
        '請核對退款金額、費用與原付款途徑並勾選同意。' : '請先核對本版報價與條件並勾選同意。');
    }
    return guarded(async () => {
      await ui.submit(token, action, action === 'accept' ? { quote: data.quote } : {});
      const result = ui.state;
      if (result.route?.group !== 'traveler' || result.route.id !== route.id) return;
      if (result.phase === 'CHECK_ORIGINAL') return refund ? ui.back() : ui.refresh();
      if (result.phase !== 'RECEIVED') return;
      if (action === 'accept') return ui.back();
      const { receipt } = result;
      if (action === 'payment-return') await ui.back();
      else await ui.refresh();
      const current = ui.state;
      if (current.token === result.token + 1 && current.route?.id === route.id && current.data &&
          (current.route.orderId ?? current.data.order_ref) === receipt.order_id) {
        paymentReceipt = { token: current.token, ...receipt };
      }
    });
  }

  async function recheckTravelerVerify(workId, fallbackText) {
    await ui.recheckContext();
    const next = ui.state.context;
    if (next?.subject_kind === 'TRAVELER' && next.capabilities.includes('traveler:work:read')) {
      verifyNotice = {
        text: workId ? '身分驗證完成，已可繼續查詢本人案件。' : '已重新查核，身分驗證完成，請輸入通知上的工作編號查詢本人案件。',
        ...(workId ? { workId } : {}),
      };
    } else if (next) {
      verifyNotice = { text: fallbackText ?? '驗證結果尚未確認，請重新查核。' };
    } else {
      verifyNotice = undefined;
    }
  }

  async function refreshStore(receipt, { preference, permission } = {}) {
    const { route, token } = ui.state;
    if (route.group === 'metrics' || !receipt) return ui.refresh();
    await ui.refresh();
    const current = ui.state;
    if (current.token !== token + 1 || current.route?.group !== route.group) return;
    if (current.data) {
      if (preference && !current.data.notification_preferences.some(row =>
        row.version === receipt.version && row.revision === preference.revision + 1 &&
        row.revision === receipt.revision && row.channel === preference.channel &&
        row.purpose === preference.purpose && row.state === preference.change)) {
        storeReceipt = { token: current.token, preferenceChanged: true };
        return;
      }
      storeReceipt = { ...receipt, token: current.token };
      if (permission) {
        const row = current.data.members.find(member => member.member === permission.member);
        storeReceipt.permissionChanged = current.data.version === permission.expected_version || !row ||
          (permission.change === 'REVOKE' ? row.active : !activeMember(row) || row.role !== permission.change);
      }
    }
  }

  async function submitStore(action, item) {
    const { route, data, token, canRetry } = ui.state;
    const generation = sessionGeneration;
    const resource = ui.resourceKey();
    if (!data || !Object.hasOwn(STORE_VIEWS, route?.group)) return;
    const retry = action === 'resend-store';
    if (retry && !canRetry) return;
    let body;
    if (!retry) {
      if (route.group === 'onboarding') {
        if (action !== 'onboard') return;
        const change = onboardingChange(ui.state, item, field, storeReceipt);
        if (change.error) {
          field('store-error').textContent = change.error;
          return field('store-error').focus();
        }
        body = change.body;
      } else if (route.group === 'support') {
        if (!data.task_id || data.task_id !== item) return;
        body = { task_id: item, expected_revision: data.revision };
      } else if (route.group === 'metrics') {
        const option = data.options.find(row => row.option_id === item);
        if (!option || action !== 'plan') return;
        const objective = field('goal-' + item)?.value.trim();
        if (!objective || [...objective].length > 500) {
          field('store-error').textContent = '請輸入 1 至 500 字的工作目標。';
          return field('store-error').focus();
        }
        body = { option_id: item, option_version: option.option_version, objective };
      } else if (route.group === 'rules') {
        const row = data.rules.find(rule => rule.rule === item);
        if (!row) return;
        if (action === 'save' && !field('rule-confirmed')?.checked) {
          field('store-error').textContent = '請核對本版本的授權範圍並勾選確認。';
          return field('store-error').focus();
        }
        body = { rule: item, expected_version: row.version };
      } else if (route.group === 'settings' && action === 'notifications') {
        const row = data.notification_preferences.find(p => p.version === item);
        if (!row?.change) return;
        if (!field('notice-' + item)?.checked) {
          field('store-error').textContent = '請核對本人的渠道、通知用途與期限，並勾選確認。';
          return field('store-error').focus();
        }
        body = { expected_version: row.version, change: row.change };
      } else if (route.group === 'settings' && action === 'export') {
        const source = data.sources.find(row => row.version === item);
        if (!source) return;
        body = { range: source.source_id, purpose: source.purpose, expected_version: source.version };
      } else if (route.group === 'settings') {
        body = { expected_version: data.version };
        if (action === 'permissions') {
          body.member = item;
          body.change = field('member-role-' + item)?.value;
          if (!body.change) {
            field('store-error').textContent = '請先選擇要變更的角色或撤回權限。';
            return field('store-error').focus();
          }
        }
      } else {
        const account = data.accounts.find(row => row.account_id === item);
        if (!account) return;
        body = { account_id: item, operation: 'publication.update', expected_version: account.version };
      }
      if (!storeChangeAllowed(route.group, data, action, body)) {
        field('store-error').textContent = '目前條件或期限已不適用，請重新查核。';
        return field('store-error').focus();
      }
    }
    const sent = retry ? ui.state.pending : { action, body };
    const preference = sent.action === 'notifications' &&
      data.notification_preferences.find(row => row.version === sent.body.expected_version);
    return guarded(async () => {
      if (retry) await ui.resend(token);
      else await ui.submit(token, action, body);
      const result = ui.state;
      if (generation !== sessionGeneration || ui.resourceKey() !== resource) return;
      if (result.phase === 'CHECK_ORIGINAL') return ui.refresh();
      if (result.phase !== 'RECEIVED') return;
      return refreshStore(result.receipt, { preference, permission: sent.action === 'permissions' && sent.body });
    });
  }

  async function handle(act, item) {
    if (act === 'event-text' || act === 'event-audio') return viewContent(act.slice(6), item);
    if (act === 'traveler-event-text') return viewTravelerContent(item);
    // 送出或讀取期間畫面仍是舊的，按鈕還按得到。此時的寫入不成立，直接忽略：若照常往下走，
    // claim／release 會先覆寫還在進行的續辦記憶，續辦結果不明時就再也查核不回來。
    if (WRITES.includes(act) && !ui.state.actions.includes(act)) return;
    if (ui.state.phase === 'SUBMITTING' && (WORK_WRITES.includes(ui.state.pending?.action) ||
        TRAVELER_WRITES.includes(ui.state.pending?.action) ||
        STORE_WRITES.includes(ui.state.pending?.action) || ['verify', 'inspect'].includes(ui.state.pending?.action) ||
        Object.hasOwn(NOTICE_WRITES, ui.state.pending?.action)) && act !== 'logout') return;
    clearContent();
    if (act === 'login' || act === 'logout') {
      ++sessionGeneration;
      verifyNotice = undefined;
      return guarded(() => act === 'login' ? ui.connect(api, field('login-owner').value) : ui.logout());
    }
    if (act === 'inspect' && supportSession(ui.state.context)) {
      const fieldId = field('approval-id');
      const approval_id = fieldId.value.trim();
      if (!identifier(approval_id)) {
        field('store-error').textContent = '請輸入完整的核准編號。';
        return field('store-error').focus();
      }
      fieldId.value = '';
      return guarded(() => ui.submit(ui.state.token, 'inspect', { approval_id }));
    }
    if (act === 'report-period' && ui.state.route?.group === 'metrics' && ui.state.data) {
      const query = { start: field('report-start').value, end: field('report-end').value };
      if (!reportPeriod(query)) {
        field('store-error').textContent = '請確認起日早於迄日，迄日當天不列入統計。';
        return field('store-error').focus();
      }
      returnTrigger = 'report-period-btn';
      return guarded(() => ui.open({ group: 'metrics', query }, undefined, { replace: true }));
    }
    if (act === 'trace-operation' && ui.state.route?.group === 'support') {
      const row = ui.state.data?.items?.find(task => task.task_id === item);
      if (!row) return;
      return guarded(() => ui.open({ group: 'support', query: { task_id: item }, workId: row.work_id, operation: row.operation },
        { entry: 'store-heading', trigger: 'trace-' + item, fallback: 'back-btn' }));
    }
    if (act === 'open-store-view') {
      const { route, context } = ui.state;
      if (!['workspace', 'home'].includes(route?.group) || route.draftId ||
          !Object.hasOwn(STORE_VIEWS, item) || !availableView(context, item)) return;
      return guarded(() => ui.open({ group: item },
        { entry: 'store-heading', trigger: 'open-' + item + '-btn', fallback: 'home-heading' }));
    }
    if (act === 'load-channel' && ui.state.route?.group === 'onboarding') {
      const channel = field('onboard-channel')?.value?.trim();
      if (!channel || channel === '*' || [...channel].length > 100) {
        field('store-error').textContent = '請指定單一渠道以查核或續辦。';
        return field('store-error').focus();
      }
      return guarded(() => ui.open({ group: 'onboarding', query: { channel } }, undefined, { replace: true }));
    }
    if (act === 'check-source' && ui.state.canCheckSource) {
      const { token, route } = ui.state;
      if (field('onboard-channel')?.value?.trim() !== route.query?.channel) {
        field('store-error').textContent = '請先讀取此渠道進度。';
        return field('store-error').focus();
      }
      return guarded(async () => {
        const received = await ui.checkSource(token);
        if (ui.state.token === received && ui.state.phase === 'RECEIVED') return refreshStore(ui.state.receipt);
      });
    }
    if (Object.hasOwn(STORE_VIEWS, ui.state.route?.group) &&
        (STORE_WRITES.includes(act) || act === 'resend-store')) return submitStore(act, item);
    if (act === 'verify-traveler') {
      const { route, context, token, actions } = ui.state;
      if (route?.group !== 'workspace' || context?.subject_kind !== 'TRAVELER' ||
          !context.capabilities.includes('traveler:contact:verify') || !actions.includes('verify')) return;
      const challenge_id = field('verify-challenge-id')?.value.trim();
      const code = field('verify-code')?.value.trim();
      if (!identifier(challenge_id) || !code || code.length > 128) {
        verifyNotice = { text: '請輸入有效的驗證挑戰編號與驗證碼。' };
        return render();
      }
      if (field('verify-code')) field('verify-code').value = '';
      return guarded(async () => {
        await ui.submit(token, 'verify', { challenge_id, code });
        const result = ui.state;
        if (result.phase === 'RECEIVED') {
          const r = result.receipt;
          if (r.status === 'VERIFIED') {
            await recheckTravelerVerify(r.work_id, '驗證已送出，但目前身分尚未取得行程讀取權限，無法查詢案件。');
          } else {
            const labels = { FAILED: '驗證碼不符，未連結任何訂單。',
              EXPIRED: '驗證挑戰已過期，請重新取得。', MISMATCH: '驗證資料不符，未連結任何訂單。' };
            verifyNotice = { text: labels[r.status] ?? '驗證未完成。' };
            await ui.refresh();
          }
        } else if (result.phase === 'CHECK_ORIGINAL') {
          await recheckTravelerVerify(undefined, '驗證結果尚未確認，請重新查核。');
        } else if (result.phase === 'ERROR' && result.error?.code === 'CHALLENGE_ALREADY_USED') {
          await recheckTravelerVerify(undefined, '此驗證挑戰已使用，請重新查核或重新取得驗證碼。');
        }
      });
    }
    if (act === 'recheck-verify' && ui.state.route?.group === 'workspace' &&
        ui.state.context?.subject_kind === 'TRAVELER') {
      return guarded(() => recheckTravelerVerify(undefined, '驗證結果尚未確認，請重新查核。'));
    }
    if (act === 'open-traveler-work') {
      const { route, context } = ui.state;
      if (route?.group !== 'workspace' || context?.subject_kind !== 'TRAVELER' ||
          !context.capabilities.includes('traveler:work:read')) return;
      const id = field('traveler-work-id').value.trim();
      if (!id || /[/?#\\]/.test(id) || ['.', '..'].includes(id)) {
        field('traveler-error').textContent = '請輸入通知中的工作編號。';
        return field('traveler-error').focus();
      }
      return guarded(() => ui.open({ group: 'travelerWork', id },
        { entry: 'traveler-heading', trigger: 'open-traveler-work-btn', fallback: 'home-heading' }));
    }
    if (act === 'review-booking' && canReviewBooking(ui.state)) {
      const { route, data } = ui.state;
      return guarded(() => ui.open({ group: 'traveler', id: route.id,
        quoteId: data.booking.quote_id, orderId: data.order_ref },
      { entry: 'traveler-heading', trigger: 'review-booking-btn', fallback: 'back-btn' }));
    }
    if (act === 'review-refund' && canReviewRefund(ui.state)) {
      const { data } = ui.state;
      return guarded(() => ui.open({ group: 'traveler', id: data.refund_preview.id, query: { purpose: 'refund' },
        preview: data.refund_preview, orderId: data.order_ref, workId: data.work_id },
      { entry: 'traveler-heading', trigger: 'review-refund-btn', fallback: 'back-btn' }));
    }
    if (act === 'save-traveler') {
      const { context, route, data } = ui.state;
      if (context?.subject_kind !== 'TRAVELER' || route?.group !== 'travelerWork' || data?.work_id !== route.id) return;
      // 只保留當頁可讀的行程結果。私有確認、交接連結、未顯示的回應欄位均不在此區。
      const summary = field('traveler-result')?.innerText;
      if (!summary) return;
      const link = doc.createElement('a');
      const copy = new Blob([summary, '\n\n此為查核當時的副本。最新結果請回到原行程查核。'], { type: 'text/plain;charset=utf-8' });
      link.href = travelerDownload = URL.createObjectURL(copy);
      link.download = '我的行程.txt';
      return link.click();
    }
    if (act === 'dismiss-traveler-pending') {
      const { route, pending, canDismissPending } = ui.state;
      if (route?.group !== 'travelerWork' || !pending?.unknown || !canDismissPending ||
          !travelerMessageAction(pending.action)) return;
      return guarded(async () => {
        ui.forget(route, pending.key);
        await ui.refresh();
      });
    }
    if (TRAVELER_WRITES.includes(act) || ['resend-human', 'resend-reopen',
      ...TRAVELER_MESSAGE_ACTIONS.map(a => 'resend-' + a)].includes(act)) return submitTraveler(act);
    if (act === 'recheck' && ui.state.context?.subject_kind === 'TRAVELER') {
      return guarded(() => ui.state.route?.group === 'workspace'
        ? recheckTravelerVerify(undefined, '驗證結果尚未確認，請重新查核。')
        : ui.refresh());
    }
    if (act === 'switch-store') {
      const { context, route } = ui.state;
      if (!['workspace', 'home'].includes(route?.group) || route.draftId || context?.subject_kind !== 'MERCHANT_USER') return;
      const choices = context.store_choices;
      const input = field(choices ? 'store-choice' : 'switch-tenant-input');
      if (!input) return;
      const destination = input.value.trim();
      if (!destination || (choices && !choices.some(row => row.selection_id === destination))) {
        field('switch-error').textContent = choices ? '請先選擇店家。' : '請輸入要核對的店家代碼。';
        return input.focus();
      }
      const generation = ++sessionGeneration;
      transferCheck = undefined;
      return guarded(async () => {
        const switching = ui.switchStore(api, destination);
        render();
        await switching;
        if (generation === sessionGeneration && ['home', 'workspace'].includes(ui.state.route?.group)) returnTrigger = 'home-heading';
      });
    }
    if (act === 'open-thread') {
      const { route, data } = ui.state;
      const fromWork = route?.group === 'work';
      if (fromWork && !data?.threads?.includes(item)) return;
      const id = fromWork ? item : field('thread-id-input')?.value;
      if (!id) return;
      return guarded(() => ui.open({ group: 'thread', id },
        { entry: 'thread-heading', trigger: fromWork ? `open-thread-${id}` : 'open-thread-btn',
          fallback: fromWork ? 'work-heading' : 'home-heading' }));
    }
    if (act === 'open-decisions') {
      return guarded(() => ui.open({ group: 'decisions' },
        { entry: 'decisions-heading', trigger: 'open-decisions-btn', fallback: 'home-heading' }));
    }
    if (act === 'open-works') {
      return guarded(() => ui.open({ group: 'works' },
        { entry: 'works-heading', trigger: 'open-works-btn', fallback: 'home-heading' }));
    }
    if (act === 'open-proposal' && canOpenProposal(ui.state)) {
      return guarded(() => ui.open({ group: 'home', draftId: PROPOSAL_DRAFT },
        { entry: 'proposal-heading', trigger: 'open-proposal-btn', fallback: 'works-heading' }));
    }
    if (act === 'search-works' || act === 'next-works') {
      const { route, data } = ui.state;
      if (!['home', 'works', 'search'].includes(route?.group)) return;
      const next = act === 'next-works';
      if (next && !data?.next_cursor) return;
      const query = next ? { ...route.query } : Object.fromEntries(Object.keys(WORK_SEARCH).map(k =>
        [k, field(searchField(k))?.value?.trim()]).filter(([, value]) => value));
      if (next) query.cursor = data.next_cursor;
      const searching = Object.keys(WORK_SEARCH).some(k => query[k]);
      return guarded(() => ui.open({ group: searching ? 'search' : 'works', query },
        { entry: 'works-heading', trigger: `${act}-btn`, fallback: 'work-query' }));
    }
    if (act === 'open-work') {
      const { route, data } = ui.state;
      if (route?.group === 'thread') {
        const receipt = transferReceipts.get(ui.resourceKey());
        if (!item || failedTransferWork(ui.state, receipt) !== item) return;
        return guarded(() => ui.open({ group: 'work', id: item, source: 'thread',
          transferCase: receipt.caseId, transferSession: receipt.sessionId },
        { entry: 'work-heading', trigger: `open-work-${item}`, fallback: 'thread-heading' }));
      }
      const trace = route?.group === 'support' && data?.task_id && data.work_id === item;
      const plan = route?.group === 'metrics' && data?.improvements?.some(w => w.work_id === item);
      if (!trace && !plan && (!['home', 'works', 'search'].includes(route?.group) || !data?.items?.some(w => w.work_id === item))) return;
      return guarded(() => ui.open({ group: 'work', id: item, ...(trace || plan ? { source: route.group } : {}) },
        { entry: 'work-heading', trigger: `open-work-${item}`, fallback: trace || plan ? 'store-heading' : 'works-heading' }));
    }
    if (Object.hasOwn(NOTICE_WRITES, act) || act === 'resend-attention') {
      const { route, token, canRetry, data } = ui.state;
      const generation = sessionGeneration;
      const identity = ui.resourceKey();
      if (route?.group !== 'notifications' || data?.work_id !== route.id) return;
      const note = data.items?.find(n => n.notification_id === item);
      const retry = act === 'resend-attention';
      if (retry ? !canRetry : !note?.attention?.available_actions.includes(act)) return;
      return guarded(async () => {
        if (retry) await ui.resend(token);
        else await ui.submit(token, act, { notification_id: item, if_match_version: note.attention.version });
        const next = ui.state;
        if (generation === sessionGeneration && ui.resourceKey() === identity &&
            ['RECEIVED', 'CHECK_ORIGINAL'].includes(next.phase)) await ui.refresh();
      });
    }
    if (act === 'open-notifications') {
      const { route, data } = ui.state;
      if (route?.group !== 'work' || route.source === 'notification' || data?.work_id !== route.id) return;
      return guarded(() => ui.open({ group: 'notifications', id: route.id },
        { entry: 'notifications-heading', trigger: 'open-notifications-btn', fallback: 'work-heading' }));
    }
    if (act === 'open-notified-work') {
      const { route, data } = ui.state;
      if (route?.group !== 'notifications' || data?.work_id !== route.id ||
          !data.items?.some(n => n.notification_id === item)) return;
      return guarded(() => ui.open({ group: 'link', id: route.id, query: { source: 'notification' } },
        { entry: 'work-heading', trigger: `open-notified-work-${item}`, fallback: 'notifications-heading' }));
    }
    if (act === 'recheck' && (['notifications', 'link', 'home', 'works', 'search'].includes(ui.state.route?.group) ||
        Object.hasOwn(STORE_VIEWS, ui.state.route?.group))) {
      return guarded(() => ui.refresh());
    }
    if (act === 'choose' || act === 'submit') return submitDecision(act);
    if (WORK_WRITES.includes(act) || act === 'resend-complaint') return submitWork(act, item);
    const lease = currentLease();
    const pendingWorkContinuation = lease?.continuation;
    if (act === 'recheck' && ui.state.route?.group === 'work') {
      if (ui.state.phase === 'SUBMITTING') return;
      return guarded(recheckWork);
    }
    if (act === 'open-decision') {
      const decision = ui.state.data?.items?.find(d => d.id === item);
      if (ui.state.route?.group !== 'decisions' || !decision) return;
      return guarded(() => ui.open(
        { group: 'decision', id: decision.id, query: decision.kind === 'refund' ? { purpose: 'refund' } : {} },
        { entry: 'decision-heading', trigger: `open-decision-${decision.id}`, fallback: 'decisions-heading' }));
    }
    if (act === 'recheck' && ui.state.route?.group === 'decision') {
      return guarded(() => ui.refresh());
    }
    if (act === 'view-citations' || act === 'view-receipts' || act === 'view-audio') {
      const group = { 'view-citations': 'threadCitations', 'view-receipts': 'threadReceipts', 'view-audio': 'threadAudio' }[act];
      const entry = { 'view-citations': 'citations-heading', 'view-receipts': 'receipts-heading', 'view-audio': 'audio-heading' }[act];
      const threadId = ui.state.route.id;
      // trigger 是這次點擊離開 Thread 頁時用的按鈕，回來時優先聚焦回它；Thread 頁的這三個
      // 按鈕只在有資料時才渲染，備援一律回到 thread-heading。
      return guarded(() => ui.open({ group, id: threadId },
        { entry, trigger: `${act}-btn`, fallback: 'thread-heading' }));
    }
    if (act === 'back') return guarded(() => ui.back(id => { returnTrigger = id; return !!field(id); }));
    // 續辦送出中不重整。查核綁定原鍵，且只能由仍在原頁的那一次請求解除。
    if (act === 'recheck') return guarded(async () => {
      const { token, route, context } = ui.state;
      if (route?.group === 'thread' && !context.capabilities.includes('workbench:write')) return ui.refresh();
      const generation = sessionGeneration;
      const attempt = lease?.pendingLeaseAttempt;
      if (route?.group === 'thread' && attempt?.attempt) {
        const result = await leaseEvidenceOutcome(route.id, context, attempt);
        if (ui.state.token !== token || currentLease() !== lease || lease.pendingLeaseAttempt !== attempt) return;
        if (result.outcome === 'FAILED' && ui.invalidateOn(result.error)) return;
        if (result.outcome === 'VERIFIED') ui.forget(route, attempt.key);
        // verified:false 和暫時故障都保留原鍵。NO_CHANNEL 僅指原始參數不足。
        if (['VERIFIED', 'NO_CHANNEL'].includes(result.outcome)) {
          lease.pendingLeaseAttempt = undefined;
          if (!lease.continuation) leases.delete(ui.resourceKey());
        }
      }
      const reading = ui.refresh();
      const current = ui.state.token;
      await reading;
      if (current !== ui.state.token) return;
      await checkTransfer();
      if (generation === sessionGeneration) await maybeContinueWork();
    });
    // 尚未查到原轉接時，真人決定以原鍵再送一次。被拒或回應又中斷時先重讀並以原鍵查核，不直接
    // 顯示成衝突：最可能的原因就是原請求已經成立。
    if (act === 'resend-transfer') {
      const { token, data, pending } = ui.state;
      const generation = sessionGeneration;
      const identity = ui.resourceKey();
      if (!pending?.unknown || transferCheck?.key !== pending.key || transferCheck.outcome !== 'NOT_FOUND') return;
      const sessionId = pending.body.session_id, caseId = caseOf(data, sessionId);
      return guarded(async () => {
        await ui.resend(token);
        if (generation !== sessionGeneration || ui.resourceKey() !== identity) return;
        const { phase, receipt } = ui.state;
        if (phase === 'RECEIVED') transferReceipts.set(identity,
          { ...receipt, caseId, sessionId, localAttempt: pending.key });
        else if (phase !== 'CHECK_ORIGINAL') return;
        await ui.refresh();
        await checkTransfer();
      });
    }
    // claim 側弱證據確定生效之後、release 在 lease-evidence 未查到 verified:true 時，都交由
    // 真人明確確認才真的送出 work.take-over／return-to-ai（見 maybeContinueWork() 的說明）——
    // 不是這裡另外猜一個核對條件。CONFIRM_ACTIONS／ABANDON_ACTIONS 把這組資料集中成單一
    // act → continuation.act 對照，確認與放棄只對自己這個動作的 continuation 生效，不會讓
    // release 的確認誤放行一筆等待確認的 claim（反之亦然）。
    //
    // Codex 十四輪獨審重現（P0 human_workflow）：先前這裡只拿 ui.state.data?.header（render()
    // 當下畫面算出確認按鈕時已經快取的那份投影）核對，完全沒有真的重讀一次原 Thread——即使真人
    // 完全沒有離開確認畫面（不經過十三輪新增的、只在 render() 被重新觸發時才會跑的
    // continuationStillPending 核對），只要伺服器端在這段等待期間被直接改動（例如別的操作把
    // active_work 從 w1 換成 w2），這份快取完全不會反映，確認按鈕原樣呈現、真人點下去送出的
    // 會是一次對著已經不是目前活動 Work 的 w1 送出的真正 work.take-over／return-to-ai 寫入。
    // 這裡改為送出前先呼叫既有 ui.refresh() 真的重讀一次原 Thread，再用這份剛讀回來的投影核對
    // 同一筆待確認、身分、Case／Work、owner／epoch、狀態與權限是否仍然吻合；讀取失敗（網路
    // 錯誤、ERROR 畫面）或撤權（403→DENIED）時 ui.state.data?.header 不是吻合的投影，
    // continuationStillPending 一律回傳 false，同樣不送出。不符合時刻意不在這裡自己清空
    // pendingWorkContinuation 或另外顯示通知——下面 guarded() 收尾呼叫的 render() 會用這次
    // 剛重讀到的同一份投影，走既有的 thread 分支重新核對一次並自動撤銷、顯示
    // continuationRevokedNoticeFor()（撤權則落到既有的 DENIED 分支回登入提示），不是另外
    // 發明第二套判斷。
    const CONFIRM_ACTIONS = { 'confirm-take-over': 'claim', 'confirm-return-to-ai': 'release' };
    const ABANDON_ACTIONS = { 'abandon-take-over': 'claim', 'abandon-return-to-ai': 'release' };
    if (CONFIRM_ACTIONS[act]) {
      if (!pendingWorkContinuation?.awaitingConfirmation || pendingWorkContinuation.act !== CONFIRM_ACTIONS[act] ||
          pendingWorkContinuation.confirming) return;
      const continuation = pendingWorkContinuation;
      // 連點防護：畫面與點擊之間、甚至兩次點擊之間都可能沒有任何重新整理機會，第二次點擊必須
      // 被擋下，不能各自觸發一次重讀＋送出，變成兩次真正的 work.take-over／return-to-ai。這把
      // 旗標只擋「同一筆 continuation 的重讀仍在進行中」的重複點擊，不擋真人之後重新操作
      // claim／release 建立的新 continuation（那會是全新的物件參照）。
      continuation.confirming = true;
      return guarded(async () => {
        const reading = ui.refresh();
        const token = ui.state.token;
        await reading;
        continuation.confirming = false;
        if (token === ui.state.token && continuationStillPending(continuation, ui.state)) {
          await continueWork(continuation);
        }
      });
    }
    // 只有本人剛查到 verified:false，且原文仍在，才能主動用原鍵、同一租約再送。
    if (act === 'resend-take-over') {
      const { pending, token, route, canRetry } = ui.state;
      if (route?.group !== 'work' || pending?.action !== 'take-over' || !canRetry) return;
      return guarded(async () => {
        const request = ui.resend(token);
        const sent = ui.state.token;
        const received = await request;
        if (ui.state.phase === 'RECEIVED' && ui.state.token === received) return finishWork(route);
        if (ui.state.token === sent && ui.state.phase === 'CHECK_ORIGINAL') await recheckWork();
      });
    }
    // 真人核對後認為這筆續辦不該繼續（claim：不是自己接手；release：查無強證據，人工判斷不該
    // 視為已完成），放棄續辦；不是悄悄遺失——是真人明確做出的選擇，之後可以重新操作 claim／
    // release 建立一筆新的 continuation。
    if (ABANDON_ACTIONS[act]) {
      if (!pendingWorkContinuation?.awaitingConfirmation || pendingWorkContinuation.act !== ABANDON_ACTIONS[act]) return;
      return guarded(() => leases.delete(ui.resourceKey()));
    }
    if (act === 'claim' || act === 'release') {
      const { token, route, data } = ui.state;
      const { active_work: work, active_case: activeCase, ownership } = data.header;
      const { owner_epoch: expected_epoch, handoff_attempt: attempt } = ownership;
      const submitted = act === 'claim' ? { 'take-over-reason': field('take-over-reason')?.value } :
        { 'return-summary': field('return-summary')?.value, 'return-unresolved': field('return-unresolved')?.value };
      if (work && act === 'claim' && !text(submitted['take-over-reason'])) {
        field('claim-error').textContent = '請填寫接手原因。';
        return field('take-over-reason').focus();
      }
      const details = act === 'claim' ? { reason: submitted['take-over-reason'] } :
        { priorOwnerId: ownership.owner?.id, proposal: { summary: submitted['return-summary'],
          unresolved: (submitted['return-unresolved'] || '').split('\n').map(s => s.trim()).filter(Boolean) } };
      const identity = ui.resourceKey();
      const generation = sessionGeneration;
      return guarded(async () => {
        const pending = ui.pendingWork();
        if (pending && !await beforeLeaseChange(act, pending)) return;
        if (ui.state.token !== token || ui.resourceKey() !== identity) return;
        const request = ui.submit(token, act, { expected_epoch });
        // submit 在第一個 await 前建立原鍵。即使讀回時已切店，也能回原頁查核這次操作。
        const key = ui.state.pending?.key;
        if (!key) return request;
        const entry = {
          pendingLeaseAttempt: { action: act, key, expected_epoch, attempt },
          continuation: work && { threadId: route.id, act, fromEpoch: expected_epoch, workId: work.id,
            caseId: activeCase.id, attempt, ...details },
        };
        leases.set(identity, entry);
        await request;
        if (generation !== sessionGeneration || currentLease() !== entry) return;
        if (ui.state.phase === 'RECEIVED') {
          accepted(submitted);
          entry.pendingLeaseAttempt = undefined;
          if (!work) { leases.delete(identity); await ui.refresh(); return; }
          await continueWork(entry.continuation);
        } else if (ui.state.phase === 'ERROR') leases.delete(identity);
      });
    }
    if (act === 'reply') {
      const generation = sessionGeneration;
      const expected_epoch = ui.state.data?.header?.ownership?.owner_epoch;
      const causation_id = field('reply-causation').value;
      const text = field('reply-text').value;
      return guarded(async () => {
        await ui.submit(ui.state.token, 'reply', { expected_epoch, causation_id, text });
        // 寫入成功後 Interaction.submit() 只留下一次性的 receipt（phase 'RECEIVED'，沒有 data），
        // 必須接著重整才能拿回可畫面呈現的最新投影——這與既有測試（thread_timeline.test.mjs）
        // 每次 submit 後都接著 refresh 的既定慣例一致，不是另外發明的流程。
        if (generation !== sessionGeneration || ui.state.phase !== 'RECEIVED') return;
        accepted({ 'reply-text': text });
        await ui.refresh();
      });
    }
    if (act === 'transfer') {
      const identity = ui.resourceKey();
      const generation = sessionGeneration;
      const session_id = field('transfer-session').value;
      const case_id = caseOf(ui.state.data, session_id);
      return guarded(async () => {
        const sent = ui.submit(ui.state.token, 'transfer', { session_id });
        const localAttempt = ui.state.pending?.key;
        await sent;
        // ui.state.phase === 'RECEIVED' 已確保這不是一個因為中途身分切換而被 Interaction
        // 自己放棄（序號不符）的晚到回應——見 interaction.mjs submit() 的 serial 比對；此時
        // state.context／route.id 必然仍是送出當下的那個身分與 Thread，用它們算出的鍵不會
        // 把這次收據寫到別的租戶或別的 Thread 格子裡。多記住 case_id／session_id，之後才能
        // 用 transfer-evidence 依這一次嘗試本身（不是 session 目前連線狀態）查核結果。
        if (generation !== sessionGeneration || ui.resourceKey() !== identity) return;
        if (ui.state.phase === 'RECEIVED') {
          transferReceipts.set(identity,
            { ...ui.state.receipt, caseId: case_id, sessionId: session_id, localAttempt });
          await ui.refresh();
        }
      });
    }
    // transfer-evidence 核對的是 attempt_id（送出轉接時的 Idempotency-Key），不是同一個回應裡
    // 顯示給真人看的 transfer_id（provider 端遠端編號，兩者是不同的識別空間）；也不混用 sessions[].connection_status
    // （逐 session、可能是轉接前既有的接通）。查核結果只更新畫面顯示，不影響任何 Interaction
    // 的 #pending／CHECK_ORIGINAL 狀態——有收據就代表那次轉接已經確定送出，結果不明的由
    // checkTransfer() 處理。
    if (act === 'check-transfer') {
      const { context, token, route: { id: threadId } } = ui.state;
      const key = ui.resourceKey();
      const receipt = transferReceipts.get(key);
      if (!receipt?.attempt_id || !receipt.caseId || !receipt.sessionId) return;
      return guarded(async () => {
        let evidence, failure;
        try { evidence = await transferEvidence(context, threadId, receipt); } catch (error) { failure = error; }
        // 查核期間身分或 Thread 已經換過（晚到回應），這次結果不屬於目前畫面，不套用。
        if (ui.state.token !== token || transferReceipts.get(key) !== receipt) return;
        if (failure) {
          // 401/403：清除受限資料並停止續辦（含這筆殘留的轉接收據，見 render() 身分終止時
          // 清空 transferReceipts 的既有處理）。其餘（逾時／5xx／網路）暫時性失敗，標記
          // checkError 供畫面顯示可重試提示，不冒充查核結果。
          if (ui.invalidateOn(failure)) return;
          transferReceipts.set(key, { ...receipt, checkError: true });
          return;
        }
        transferReceipts.set(key, { ...receipt, evidence, checkError: undefined });
      });
    }
  }

  doc.addEventListener('input', e => {
    if (e.target.id === 'take-over-reason' && text(e.target.value)) field('claim-error').textContent = '';
    if (e.target.id === 'work-asset-ref') field('work-rights-confirmed').checked = false;
    if (e.target.id?.startsWith('goal-') && ui.state.actions.includes('plan')) {
      const { token, data } = ui.state;
      const row = data.options.find(item => e.target.id === 'goal-' + item.option_id);
      if (!row || Date.parse(row.expires_at) <= Date.now()) return;
      const goals = ui.draft('plan')?.goals?.filter(item => item.option_id !== row.option_id) ?? [];
      goals.push({ option_id: row.option_id, option_version: row.option_version, objective: e.target.value });
      ui.edit(token, 'plan', { goals });
    }
    if (e.target.id?.startsWith('proposal-') && ui.state.route?.draftId === PROPOSAL_DRAFT && ui.state.actions.includes('propose')) {
      const previous = ui.draft('propose')?.case;
      if (e.target.id === 'proposal-case' && previous && previous !== e.target.value) {
        ui.edit(ui.state.token, 'propose', { case: e.target.value });
        restoreProposal(ui.state);
        return;
      }
      const draft = proposalDraft();
      ui.edit(ui.state.token, 'propose', draft);
      showProposalScope(ui.state, draft);
    }
  });

  doc.addEventListener('click', e => {
    const el = e.target.closest ? e.target.closest('[data-act]') : null;
    const act = el ? el.dataset.act : e.target.dataset?.act;
    if (act) { e.preventDefault?.(); pressed = el?.id; return handle(act, el?.dataset.item); }
  });

  render();
  return { ui, api, render, handle };
}
