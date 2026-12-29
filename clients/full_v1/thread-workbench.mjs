// FV1-INTERACTION-TIMELINE：工作台 Thread 時間線的實際可操作畫面。
// 這個模組直接消費既有 `application.mjs`／`interaction.mjs`（不另建第二份 conversation
// state），把 `Interaction.state` 投影成 DOM，並把真人點擊轉回 `Interaction.submit()`／
// `open()`／`back()`／`switchStore()`／`logout()` 既有呼叫——不是另一套手寫的 fetch 重試
// 或假完成計時器。沒有正式視覺稿，這裡只保證「可操作」與「資料忠實呈現」，排版与配色
// 待設計（specs/full_v1/application/timeline.md）。
//
// 已知未接通的服務（不在本卡 write_scopes，已於 timeline.md 列為缺口，交 Supervisor 協調）：
// - events[].content_ref 沒有可讀端點，畫面只能顯示「有/無正文」，無法顯示正文本身；
//   TRANSCRIPT 事件的 segment（services/conversations/timeline_projection.py:1122 原樣透傳）
//   本身也只有 turn／sequence／start_ms／end_ms／confidence／language 等時間與可信度中繼資料，
//   沒有任何文字欄位——逐字稿文字一樣要靠同一個尚未接通的 content_ref 端點，不是漏讀、是
//   伺服器目前真的沒有另一個管道可以給。
// - sessions[].audio.audio_ref／events[].audio.audio_ref 即使 playable=true 也沒有可下載的
//   URL 端點，畫面只顯示「可播放／不可播放＋原因」，不會嘗試渲染 <audio src>；同一個原因，
//   畫面也不能宣稱「有文字轉錄可替代」卻什麼都生不出來。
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
// services.conversations.work_takeover_evidence.read_work_takeover_evidence。這裡用
// api.command() 直接呼叫（不經過 Interaction.submit()／#pending——這些動作本身是唯讀
// 查核，不是會寫入或觸發操作的命令），在 recheck 作為「以其他管道獨立確定
// 結果」後呼叫 Interaction.forget() 的依據（見 interaction.mjs forget() 的既有說明）；
// 失敗或未查核到時完全不影響既有流程，繼續交由 interaction.mjs 既有的弱證據查核與人工
// 確認收尾，不是取代、是補一條更快、更可信的確認管道。
import { application, revisionCard, transferable, WORK_SEARCH } from './application.mjs';
import { canMarkNotification, identifier, reportReference, scheduleCommands, validate } from './forms.mjs';
import { Interaction } from './interaction.mjs';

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
  if (audio.playable) return '可播放錄音（目前沒有可下載的錄音服務端點，已知缺口，見 timeline.md）';
  const reason = AUDIO_FALLBACK[audio.access_status] || AUDIO_FALLBACK.UNKNOWN;
  // 不能宣稱「有文字轉錄可替代」卻什麼都顯示不出來：逐字稿文字本身也還沒有可讀端點
  // （見本檔開頭的已知缺口說明），這裡誠實標註，不是漏做文字替代、是目前真的拿不到。
  return `${reason}目前也沒有可呈現的文字替代內容（已知缺口，見 timeline.md）。`;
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
  const content = e.content_available
    ? '（正文服務尚未接通，僅知有內容可讀，已知缺口，見 timeline.md）'
    : '（無內容）';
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
    <div class="muted">${content}</div>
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

// lastTransferReceipt 必須按「已驗證登入 × tenant × Thread」隔離，不能是整個 mount 共用的
// 一格——否則 A 店的轉接結果會在登出換 B 店之後還殘留在畫面上（跨租戶洩漏）。鍵不含
// session／attempt 是因為畫面本來就只呈現「這個 Thread 上次一次轉接嘗試」的結果，同一把鍵
// 被下一次嘗試覆寫是預期行為，不是洩漏。
function resourceIdentity(context, id) {
  if (!context || !id) return undefined;
  return JSON.stringify([context.tenant_id, context.subject_kind, context.actor_id, context.login_ref, context.store_snapshot, id]);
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

// 續辦（work.take-over／return-to-ai）的結果不明時停在這裡。continuation.check 是最近一次
// take-over 查核的結果，只有明確「尚未查到」才提供再次送出，而且一定由真人按下。
function renderWorkCheck(continuation) {
  const check = continuation?.act === 'claim' ? continuation.check : undefined;
  const notice = {
    NOT_FOUND: '尚未查到這次併入 Work 的紀錄。請求可能沒有送達，也可能還在處理中。',
    FAILED: '查核暫時失敗，請稍後重新查核。',
  }[check] || '上一個操作的結果尚未確認，請勿重新送出。';
  return `
  <h2 id="home-heading" tabindex="-1">Work 操作查核中</h2>
  <div class="notice" role="alert">${notice}<button data-act="recheck" id="recheck-btn">重新查核</button></div>
  ${continuation?.act === 'claim' ? `<p>接手原因：${esc(continuation.reason || '（未填寫）')}</p>` : ''}
  ${check === 'NOT_FOUND' ? `
  <p class="muted">再次送出會使用同一份租約與原因，已經生效時伺服器會拒絕，不會併入兩次。</p>
  <button data-act="resend-take-over" id="resend-take-over-btn">再次送出併入 Work</button>` : ''}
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
          <input id="take-over-reason" value="inbox">` : ''}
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
  const expired = d.status === 'PENDING' && Date.parse(d.expires_at) <= Date.now();
  return `
  <section class="card">
    <h3>服務變更決定</h3>
    <p>${esc(DECISION_STATUS[expired ? 'EXPIRED' : d.status] ?? d.status)}</p>
    <dl>
      <dt>發布內容</dt><dd>${esc(p.content)}</dd>
      <dt>影響</dt><dd>${esc(p.customer_impact)}</dd>
      ${p.price ? `<dt>價格</dt><dd>${amountOf(p.price, p.price.amount_minor_units)}　${esc(p.price.currency_scale_ref)}</dd>` : ''}
      ${p.available_times ? `<dt>時段、長度及人數</dt><dd>${esc(p.available_times)}，${esc(p.duration_minutes)} 分鐘，最多 ${esc(p.capacity)} 人</dd>` : ''}
      ${p.onsite_note ? `<dt>現場說明</dt><dd>${esc(p.onsite_note)}</dd>` : ''}
      <dt>素材</dt><dd>${p.asset_waived ? '本次不使用素材' : esc(p.asset_ref)}</dd>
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

function renderWork({ actions, context, data, pending, route }) {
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
  ${pending ? '<p class="notice" role="alert">上次操作的結果尚未確認。請查核原工作，請勿重新送出。</p>' : ''}
  <p role="alert" id="work-error" tabindex="-1"></p>
  ${data && !preview ? `<section class="card">
    <h3>${esc(data.objective)}</h3>
    <p><span class="badge">${esc(workStatus(data))}</span></p>
    ${data.revision ? `<p>工作版本 ${esc(data.revision)}${data.updated_at ? `　更新於 ${deadline(data.updated_at)}` : ''}</p>` : ''}
    ${data.case_id ? `<p class="muted">案件 ${esc(data.case_id)}</p>` : ''}
    ${channelProgress(data)}
    ${data.waiting_input?.due_at ? `<p>補件期限 ${deadline(data.waiting_input.due_at)}</p>` : ''}
    ${(data.threads ?? []).map(id => `<button data-act="open-thread" data-item="${esc(id)}"
      id="open-thread-${esc(id)}">查看相關對話 ${esc(id)}</button>`).join('')}
    ${route.source === 'notification' ? '' : '<button data-act="open-notifications" id="open-notifications-btn">查看工作通知</button>'}
  </section>${followup ?? ''}${renderProgress(data, actions)}` : ''}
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
    route.source === 'thread' ? '返回原對話' : '返回工作清單'}</button>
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
  const work = state.route?.group === 'work';
  const detail = state.error?.detail || (work && state.error?.code === 'VERSION_CONFLICT' ?
    '工作或排程已更新，請重新查核目前狀態。' : '');
  return `
  <h2 id="home-heading" tabindex="-1">發生錯誤</h2>
  <p class="notice" role="alert">${state.route?.group === 'link' ? '此工作連結無法使用，請返回原畫面重新查核。' :
    state.route?.group === 'notifications' ? (state.error?.code === 'VERSION_CONFLICT' ?
      '通知內容已變更，請重新查核再註記。' : '通知讀取失敗，請重新查核。') :
    ['NETWORK', 'TIMEOUT'].includes(state.error?.code) ? '目前無法連線，請檢查網路後重試。' :
    esc(state.error?.code) + '：' + esc(detail)}</p>
  <button data-act="recheck" id="recheck-btn">${work ? '重新查核' : '重試'}</button>
  <button data-act="back" id="back-btn">返回</button>
  <button data-act="logout" id="logout-btn">登出</button>
  `;
}

const WORK_WRITES = ['propose', 'input', 'request-decision', 'submit', 'stop', 'schedule'];
const WRITES = ['claim', 'release', 'reply', 'transfer', 'choose', ...WORK_WRITES, ...Object.keys(NOTICE_WRITES)];
const HEADINGS = ['home-heading', 'decisions-heading', 'decision-heading', 'proposal-heading', 'works-heading', 'work-heading',
  'notifications-heading', 'thread-heading', 'citations-heading', 'receipts-heading', 'audio-heading'];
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
  // Thread 鍵 → 上次轉接收據；見 resourceIdentity() 的隔離說明。
  const transferReceipts = new Map();
  // 結果不明的轉接最近一次查核：{ key, outcome }。鍵與內容仍以 Interaction 的 #pending 為準。
  let transferCheck;
  // 決定畫面的說明與查核只屬於原登入、店家和決定。
  let decisionNotice;
  // 送出後結果不明的那一筆決定。讀取失敗或離開再回來時，仍要說明原請求有沒有成立。
  let unknownDecision;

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

  function render() {
    const state = ui.state;
    const threadId = state.route?.id;
    // 身分真正終止時（登出、撤權、逾時重新登入）清掉所有按身分隔離的畫面記憶，不留殘跡給
    // 下一個登入或不同租戶的畫面；見 resourceIdentity() 的隔離說明。
    if (['SIGNED_OUT', 'DENIED', 'EXPIRED'].includes(state.phase)) {
      returnTrigger = undefined;
      transferReceipts.clear(); transferCheck = undefined; decisionNotice = unknownDecision = undefined;
      pendingWorkContinuation = undefined; pendingLeaseAttempt = undefined;
    }
    const focused = doc.activeElement?.id;
    const continuation = pendingWorkContinuation && onWork(pendingWorkContinuation) ? pendingWorkContinuation : undefined;
    const before = pressed && field(pressed)?.getBoundingClientRect();
    const thread = state.route?.group === 'thread' && state.data
      ? resourceIdentity(state.context, threadId) : undefined;
    const inputs = thread && thread === shownThread ? THREAD_INPUTS.map(id => [id, field(id)?.value]) : [];
    shownThread = thread;
    if (state.phase === 'SIGNED_OUT') root.innerHTML = renderLogin();
    else if (state.phase === 'EXPIRED') root.innerHTML = renderLogin('登入逾時，請重新登入。');
    else if (state.phase === 'ERROR' && !state.context) root.innerHTML = renderLogin('無法確認登入狀態，請重新登入。');
    else if (state.phase === 'DENIED') root.innerHTML = renderLogin('目前身分沒有這個範圍的存取權，或工作階段已被收回，請重新登入。');
    else if (state.phase === 'LOADING') root.innerHTML = state.switching ?
      '<p id="home-heading" tabindex="-1" role="status">店家切換中…</p><button data-act="logout" id="logout-btn">登出</button>' :
      '<p id="home-heading" tabindex="-1" role="status">讀取中…</p><button data-act="logout" id="logout-btn">登出</button>';
    // claim→work.take-over、release→work.return-to-ai 這段串接途中暫時離開 thread 路由、
    // 停在 work 路由。接手與交還的結果不明時繼續保留原查核畫面，服務改版則查核原工作。
    // 送出當下是 CHECK_ORIGINAL，
    // 重整後是 READY 加 pending.unknown，重整失敗則是 ERROR，三種都要留在這個查核畫面。
    else if (state.route?.group === 'work' && !WORK_WRITES.includes(state.pending?.action) &&
        (state.phase === 'CHECK_ORIGINAL' || state.pending?.unknown || continuation?.unknown)) {
      root.innerHTML = renderWorkCheck(continuation);
    }
    else if (state.phase === 'ERROR') root.innerHTML = renderError(state);
    else if (state.route?.group === 'home' && state.route.draftId === PROPOSAL_DRAFT) {
      root.innerHTML = renderProposal(state);
      if (state.actions.includes('propose')) restoreProposal(state);
    }
    else if (['works', 'search'].includes(state.route?.group)) root.innerHTML = renderWorks(state);
    else if (state.route?.group === 'notifications') root.innerHTML = renderNotifications(state);
    else if (state.route?.group === 'work') root.innerHTML = renderWork(state);
    else if (state.route?.group === 'decisions') root.innerHTML = renderDecisions(state);
    else if (state.route?.group === 'decision') {
      const notice = decisionNotice?.identity === resourceIdentity(state.context, threadId) ? decisionNotice?.text : undefined;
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
          pendingWorkContinuation = undefined;
        }
      }
      root.innerHTML = renderThread(state, transferReceipts.get(resourceIdentity(state.context, threadId)), pendingConfirmation, continuationRevokedNotice, transferCheck);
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
      if (phase === 'LOADING' && !switching && ['works', 'search', 'home'].includes(route?.group)) render();
      await result;
    } catch { /* 狀態已由 Interaction 更新或維持原樣，下面重繪。 */ }
    // 還在讀取代表另一個較晚的操作接手了畫面，由它完成時重繪，不先換成沒有任何操作的畫面。
    if (generation === sessionGeneration && ui.state.phase !== 'LOADING') render();
  }

  // timeline.md「用戶端寫入面」：有活動 Work 時，thread.claim 與 thread.release 之間必須插入
  // 既有的 work.take-over；release 之後走既有的 work.return-to-ai 真正完成 AI 恢復（thread.release
  // 本身只把租約轉到 AI_RESUME_PENDING）。這裡不是另造一條會同時完成兩段轉移的捷徑動作，是
  // 依序呼叫既有 thread／work 兩個 route group 自己的讀寫動作。
  //
  // thread.claim／release 送出後逾時（CHECK_ORIGINAL），不能因為「這一次 handle() 呼叫裡沒有
  // 立刻拿到 RECEIVED」就放棄第二段：伺服器可能已經生效，之後 recheck 用既有的 threadReconciliation
  // 弱證據查核確定生效時，若不續辦 work.take-over／work.return-to-ai，租約會永遠停在
  // HUMAN_ACTIVE／AI_RESUME_PENDING，使用者當下填的接手原因／交還摘要／未完事項也會整個遺失
  // ——而且不能重送 thread.claim／release 本身（伺服器已生效，重送只換來 409 或狀態不符）。
  // pendingWorkContinuation 記住「這個 Thread 的這個動作一旦查核確定生效，要續辦哪個 Work、
  // 帶什麼人工資訊」，在送出當下與每次 recheck 之後都檢查是否到了可以續辦的時機。這筆記憶
  // 綁的不只是 threadId／state／owner_epoch——0015_conversation_thread.up.sql 的主鍵是
  // (tenant_id, id)，不同租戶、甚至同一租戶換了別的已驗證登入，都可能剛好有一個 id 相同、
  // owner_epoch 轉移形狀也剛好符合的 Thread；若只比這三樣，切店、換帳號後開到另一個租戶同 id
  // 的 Thread，會被誤判成「原本卡住的續辦現在查核確定生效了」，對那個完全無關的租戶／身分
  // 送出 work.take-over／return-to-ai——這是一次真正的跨租戶寫入，不是誤判顯示而已。因此
  // continuation 建立當下就連同已驗證登入（tenant_id／subject_kind）一起記住，之後每次要
  // 續辦之前（包含每個 await 之後）都重新核對目前的登入身分是否仍是當初那一個；任何一步
  // 的身分或路由對不上，一律放棄續辦，不得憑別人造成的 epoch 轉移接著動作。
  let pendingWorkContinuation;

  function sameIdentity(continuation, context) {
    return !!context && continuation.identity === resourceIdentity(context, continuation.threadId);
  }

  // claim／release 送出後逾時（CHECK_ORIGINAL）記住原本那次送出使用的 event_id（Idempotency-
  // Key）、handoff_attempt（header.ownership.handoff_attempt，與 services/application/
  // threads.py:workbench() 實際建構 LeaseEvent 時使用的 attempt 同一個值）與 expected_epoch，
  // 逾時後才能呼叫 lease-evidence 核對「這個 event_id／kind／attempt／expected_epoch 組合是否
  // 真的由本次連線 session 已授權的 actor 完成」。這三樣不是 claim／release 本身送出的 body
  // 欄位（body 只有 expected_epoch），也不能從 Interaction 自己的 #pending 反推——見下方的說明。
  //
  // Codex 二十一輪獨審重現（P0 human_workflow）：先前這筆記憶只存 threadId／attempt／
  // tenantId／subjectKind，查核當下的 event_id／expected_epoch 另外現讀 ui.state.pending（即
  // Interaction 自己的 #pending），而且 recheck 要不要呼叫 lease-evidence 也是看
  // ui.state.pending 還在不在。lease-evidence 查核管道本身暫時失敗（逾時／5xx／網路，例如
  // CHANNEL_UNAVAILABLE 503——不是明確的 verified:false，也不是真的沒有部署這個端點的 404）
  // 時，原本不會更動 pendingLeaseAttempt，但 ui.refresh() 內部既有的弱證據機制（threadReconciliation／
  // confirmWeak）完全是另一條獨立路徑，不受這次查核失敗影響，連續兩次一致觀察就會自己把
  // ui.state.pending 解除——這一解除就讓 maybeContinueWork() 判定「沒有明確查核為 verified:false
  // 的旗標」而誤放行，對 Work 送出一次真正的 return-to-ai，即使原鍵從頭到尾都沒有被 lease-evidence
  // 真正核對過。更糟的是：一旦 ui.state.pending 被弱證據解除，下一次 recheck 的
  // `pending &&` 判斷就直接為假，查核管道本身從此再也不會被呼叫，原鍵永遠停在「沒有查到任何
  // 結果」卻又完全沒有畫面提示——這正是「原鍵未核實仍可續辦，或無法再查」。
  //
  // 修正：這筆記憶獨立保存查核所需的全部欄位（event_id／expected_epoch／action，不再現讀
  // ui.state.pending），其存在本身（而不是 ui.state.pending 是否還在）才是「這一筆 claim／
  // release 的原鍵是否已經查核到明確結果」的唯一依據——只有查到 verified:true，或查到這個
  // 部署根本沒有這個端點（404，見下方 recheck 分支），才清空這筆記憶；verified:false（可能只是
  // 「原請求比查核還慢，還沒真的持久化」，不是「確定沒發生」，見 services/conversations/
  // lease_operation_evidence.py 的 docstring）與查核管道本身的暫時性失敗（逾時／5xx／網路）一樣，
  // 都維持這筆記憶、繼續在下一次 recheck 重新查核，直到真正查到明確結果——不會因為 Interaction
  // 自己的弱證據機制提早解除了 #pending 就停止查核或放行續辦。maybeContinueWork() 改為只要這筆
  // 記憶對目前 Thread／已驗證登入仍存在就一律攔阻，不是只攔阻其中標成 unverified 的那個子集。
  // 同樣綁已驗證登入，身分不符一律放棄查核，不得代查別人的操作；每次真人重新操作 claim／release
  // 都會先整個換成一筆全新的記憶（見 handle() 的 claim／release 分支），不會被上一筆尚未解除的
  // 記憶影響到這次全新、合法的操作。
  let pendingLeaseAttempt;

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
    if (!sameIdentity(continuation, context)) return false;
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
  function continuationApplied(continuation, header, context) {
    if (!continuation || !header?.ownership || !sameIdentity(continuation, context) ||
        !continuationCurrent(continuation, header)) return false;
    if (continuation.act === 'release' && header.ownership.owner?.id !== continuation.priorOwnerId) return false;
    const target = continuation.act === 'claim' ? 'HUMAN_ACTIVE' : 'AI_RESUME_PENDING';
    return header.ownership.state === target && header.ownership.owner_epoch === continuation.fromEpoch + 1;
  }

  // 續辦的查核都看它原本要影響的 Thread，不對卡住的 work 資源重送：work 群組沒有
  // verify／reconcile 動作，Interaction 會直接擋下。return-to-ai 成功時原 Thread 的 ownership
  // 會再推進一個 epoch、回到 AI_ACTIVE，用 api.read() 重讀既有投影即可確認。take-over 不改
  // ownership，改由 takeOverOutcome() 查核原事件。
  async function returnToAiConfirmed(continuation) {
    if (continuation.act !== 'release' || !sameIdentity(continuation, ui.state.context)) return false;
    const result = await api.read(ui.state.context, { group: 'thread', id: continuation.threadId });
    if (!sameIdentity(continuation, ui.state.context)) return false;
    const header = result.data?.header;
    const ownership = header?.ownership;
    // 光是 ownership 轉移形狀吻合不能證明「是這次 w1 的 return-to-ai 真的生效」——同一個
    // Thread 上，別的操作（例如別人把這個 Thread 的 active_case 或 active_work 換成了別的
    // Case／Work）剛好造成一模一樣的轉移形狀也完全可能（與 continuationCurrent() 要排除的
    // 誤判同一道理，這裡同樣要核對 Case 與 Work 兩個關聯，缺一不可）。return-to-ai 生效後這個
    // Case／Work 仍是目前的 active_case／active_work（只是 owner 換回 AI），任一個已經換成
    // 別的、或關聯變成 UNKNOWN／null，就不是這次續辦的證據，寧可維持查核也不能悄悄解除。
    return ownership?.state === 'AI_ACTIVE' && ownership.owner_epoch === continuation.fromEpoch + 2 &&
      header?.active_case?.id === continuation.caseId && header?.active_work?.id === continuation.workId;
  }

  // take-over 送出時的 expected_lease 就是查核鍵，操作人由伺服器取自登入。verified:false 可能
  // 只是原請求還沒到，不是確定沒發生，因此只回報 NOT_FOUND，由真人決定要不要再送。
  async function takeOverOutcome(continuation) {
    if (!continuation.attempt) return 'FAILED'; // 沒有 attempt 就沒有查核鍵，不能宣稱查過。
    try {
      const result = await api.command(ui.state.context, { group: 'thread', id: continuation.threadId },
        { action: 'takeover-evidence', body: { case_id: continuation.caseId, work_id: continuation.workId,
          attempt_id: continuation.attempt.id, owner_epoch: continuation.fromEpoch + 1 } });
      return result.verified === true ? 'VERIFIED' : 'NOT_FOUND';
    } catch (error) {
      return ui.invalidateOn(error) ? 'DENIED' : 'FAILED';
    }
  }

  // 查核期間登出、撤權或換過續辦時，結果不屬於目前畫面。
  function onWork(continuation) {
    return pendingWorkContinuation === continuation && sameIdentity(continuation, ui.state.context) &&
      ui.state.route?.group === 'work' && ui.state.route.id === continuation.workId;
  }

  async function checkTakeOver(continuation) {
    const outcome = await takeOverOutcome(continuation);
    if (!onWork(continuation)) return;
    if (outcome === 'VERIFIED') await settleWork(continuation);
    else continuation.check = outcome;
  }

  // 已由 Interaction 以外的管道確定續辦生效。必須明確釋放卡住的 #pending，否則這個 Work 之後
  // 完全無關的操作也會被一起擋下（#resource() 的鍵只到 group／id，不分動作）。work 是從原
  // Thread 開啟的，用返回離開，瀏覽歷史才不會多出 work 與重複的 Thread。
  async function settleWork(continuation) {
    pendingWorkContinuation = undefined;
    ui.forget({ group: 'work', id: continuation.workId });
    await ui.back();
  }

  function continueWork(continuation) {
    return sendWork(continuation, () => ui.open({ group: 'work', id: continuation.workId }));
  }

  async function sendWork(continuation, load) {
    const mine = () => sameIdentity(continuation, ui.state.context);
    if (!mine()) { pendingWorkContinuation = undefined; return; }
    continuation.sending = true;
    try {
      await load();
      if (!mine()) { pendingWorkContinuation = undefined; return; }
      // expected_lease：回報這筆續辦原本查核／送出那次 claim／release 當時使用的 Thread、
      // handoff attempt 與（送出後）結果 epoch，交 services/execution/engine.py 在 Work
      // 寫入鎖內核對目前租約是否仍是同一筆——不是只核對「目前 owner 剛好是誰」。
      const expected_lease = { thread_id: continuation.threadId, attempt_id: continuation.attempt?.id ?? null,
        owner_epoch: continuation.fromEpoch + 1 };
      const [action, body] = continuation.act === 'claim' ?
        ['take-over', { case_id: continuation.caseId, reason: continuation.reason, expected_lease }] :
        ['return-to-ai', { case_id: continuation.caseId, ai_proposal: continuation.proposal, expected_lease }];
      // 送出前先當成結果不明，途中離開這個畫面也不會忘記要查核。讀取失敗而沒有送出時不算。
      if (ui.state.actions.includes(action)) continuation.unknown = true;
      await ui.submit(ui.state.token, action, body);
      if (!onWork(continuation)) return;
      if (ui.state.phase === 'RECEIVED') { await settleWork(continuation); return; }
      // 未成功時刻意不清 pendingWorkContinuation：人工填寫的接手原因／交還摘要／未完事項與「還欠
      // 哪個 Work 一次續辦」都還沒有確定結果。伺服器明確拒絕（ERROR）時才不再是結果不明。
      continuation.check = undefined;
      if (ui.state.phase !== 'ERROR') return;
      continuation.unknown = false;
      // 被拒也可能是先前那次請求已經生效，查到就直接回 Thread，不把成功顯示成衝突。
      if (continuation.act === 'claim') await checkTakeOver(continuation);
    } finally { continuation.sending = false; }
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
    transferReceipts.set(resourceIdentity(context, route.id), { ...receipt, evidence });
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
    if (!pendingWorkContinuation) return;
    const continuation = pendingWorkContinuation;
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
      const unresolved = pendingLeaseAttempt && pendingLeaseAttempt.attempt &&
          pendingLeaseAttempt.threadId === continuation.threadId &&
          sameIdentity(pendingLeaseAttempt, ui.state.context);
      if (!continuationApplied(continuation, ui.state.data?.header, ui.state.context)) {
        // 轉移形狀還不吻合：若這筆查核仍可能查到強證據，保留這筆續辦與人工資訊繼續等待，
        // 不是確定失敗；否則（純弱證據，從一開始就沒有可查核的 attempt）才真的放棄。
        if (!unresolved) pendingWorkContinuation = undefined;
        return;
      }
      if (!unresolved && continuation.act === 'release') { await continueWork(continuation); return; }
      pendingWorkContinuation = { ...continuation, awaitingConfirmation: true,
        confirmedOwnerId: ui.state.data.header.ownership.owner?.id };
      return;
    }
    if (!onWork(continuation)) return;
    if (continuation.act === 'claim') {
      await checkTakeOver(continuation);
    } else if (continuation.unknown) {
      let confirmed = false;
      try { confirmed = await returnToAiConfirmed(continuation); } catch { /* 讀取失敗，維持查核中，下次 recheck 再試。 */ }
      if (confirmed && onWork(continuation)) await settleWork(continuation);
    }
    // 沒有結果不明的請求：伺服器已明確拒絕，或還沒送出就讀取失敗。回到原 Thread，依最新租約決定
    // 還能不能續辦，不停在沒有畫面可顯示的 work 路由。
    if (onWork(continuation) && !continuation.unknown && ui.state.phase === 'READY' && !ui.state.pending) {
      await ui.back();
      await maybeContinueWork();
    }
  }

  // 讀取決定。先前送出的結果不明而這筆仍待決定時，說明原請求沒有成立，由真人重新選擇。
  async function readDecision(id, load) {
    decisionNotice = undefined;
    const identity = resourceIdentity(ui.state.context, id);
    await load();
    const { route, phase, data, context } = ui.state;
    if (unknownDecision !== identity || route?.group !== 'decision' || phase !== 'READY' ||
        resourceIdentity(context, route.id) !== identity) return;
    unknownDecision = undefined;
    if (data.status === 'PENDING') {
      decisionNotice = { identity, text: '沒有查到上次送出的決定，這筆仍在等待決定。請重新選擇，只有先到的一筆會成立。' };
    }
  }

  function warnWork(message) {
    const notice = field('work-error');
    notice.textContent = message;
    notice.focus();
  }

  // 三種決定共用 DEV-71 選項、單次送出及原頁查核。HTTP 契約分別綁定選項欄位與批准。
  async function submitDecision(action) {
    const { token, data, route, context } = ui.state;
    const work = route.group === 'work';
    const identity = resourceIdentity(context, route.id);
    const option = data.options.find((_, i) => field(`decision-option-${i}`)?.checked);
    if (!option) {
      const text = '請先選擇一項決定，再送出。';
      if (work) return warnWork(text);
      decisionNotice = { identity, text };
      return render();
    }
    return guarded(async () => {
      decisionNotice = undefined;
      let refusal;
      try {
        await ui.submit(token, action, { [work ? 'selected_option_id' : 'option_id']: option.option_id });
      } catch (error) { refusal = error; }
      const next = ui.state;
      if (next.route?.group !== route.group || resourceIdentity(next.context, next.route.id) !== identity) return;
      if (next.phase === 'CHECK_ORIGINAL') {
        if (!work) unknownDecision = identity;
        return;
      }
      if (next.phase === 'ERROR') {
        if (work) return; // 工作版本衝突由原工作頁提示，保留人工查核入口。
        refusal = next.error;
      }
      if (!refusal && next.phase !== 'RECEIVED') return;
      await ui.refresh();
      if (!work && refusal && ui.state.phase === 'READY') {
        decisionNotice = { identity, text: `這次決定沒有成立：${refusal.detail || '這份內容已不能送出'}。以下是目前狀態。` };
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
    const { data, route, token } = ui.state;
    const generation = sessionGeneration;
    if (action === 'propose' ? route.draftId !== PROPOSAL_DRAFT : route.group !== 'work') return;
    let body;
    if (action === 'propose') {
      body = proposalBody(proposalDraft());
    } else if (action === 'stop') {
      const reason = field('stop-reason').value.trim();
      if (!reason) return warnWork('請提供停止工作的原因。');
      body = { reason };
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
      await ui.submit(token, action, body);
    } catch (error) {
      // Forms 在送出前拒絕欄位時保留輸入與原畫面。HTTP 失敗由 Interaction 的狀態顯示。
      if (token === ui.state.token) warnWork(proposalError(error.code));
      return;
    }
    if (generation !== sessionGeneration) return;
    return guarded(async () => {
      const state = ui.state;
      if (['stop', 'schedule'].includes(action) && state.phase === 'CHECK_ORIGINAL' &&
          state.route?.group === 'work' && state.route.id === route.id) return ui.refresh();
      if (state.phase !== 'RECEIVED') return;
      // 建立後直接以原編號重讀，返回時回到來源清單，不能回到已交代的表單。
      if (action === 'propose' && state.route.draftId === PROPOSAL_DRAFT) {
        await ui.open({ group: 'work', id: state.receipt.id, caseId: body.case_id },
          { entry: 'work-heading', trigger: 'open-proposal-btn', fallback: 'works-heading' }, { replace: true });
      } else if (state.route.group === 'work' && state.route.id === route.id) await ui.refresh();
    });
  }

  async function handle(act, item) {
    // 送出或讀取期間畫面仍是舊的，按鈕還按得到。此時的寫入不成立，直接忽略：若照常往下走，
    // claim／release 會先覆寫還在進行的續辦記憶，續辦結果不明時就再也查核不回來。
    if (WRITES.includes(act) && !ui.state.actions.includes(act)) return;
    if (ui.state.phase === 'SUBMITTING' && (WORK_WRITES.includes(ui.state.pending?.action) ||
        Object.hasOwn(NOTICE_WRITES, ui.state.pending?.action)) && act !== 'logout') return;
    if (act === 'login' || act === 'logout') {
      ++sessionGeneration;
      return guarded(() => act === 'login' ? ui.connect(api, field('login-owner').value) : ui.logout());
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
        const receipt = transferReceipts.get(resourceIdentity(ui.state.context, route.id));
        if (!item || failedTransferWork(ui.state, receipt) !== item) return;
        return guarded(() => ui.open({ group: 'work', id: item, source: 'thread',
          transferCase: receipt.caseId, transferSession: receipt.sessionId },
        { entry: 'work-heading', trigger: `open-work-${item}`, fallback: 'thread-heading' }));
      }
      if (!['home', 'works', 'search'].includes(route?.group) || !data?.items?.some(w => w.work_id === item)) return;
      return guarded(() => ui.open({ group: 'work', id: item },
        { entry: 'work-heading', trigger: `open-work-${item}`, fallback: 'works-heading' }));
    }
    if (Object.hasOwn(NOTICE_WRITES, act) || act === 'resend-attention') {
      const { route, token, canRetry, data, context } = ui.state;
      if (route?.group !== 'notifications' || data?.work_id !== route.id) return;
      const note = data.items?.find(n => n.notification_id === item);
      const retry = act === 'resend-attention';
      if (retry ? !canRetry : !note?.attention?.available_actions.includes(act)) return;
      return guarded(async () => {
        if (retry) await ui.resend(token);
        else await ui.submit(token, act, { notification_id: item, if_match_version: note.attention.version });
        const next = ui.state;
        if (next.route?.group === route.group && next.route.id === route.id &&
            next.context?.tenant_id === context.tenant_id && next.context?.actor_id === context.actor_id &&
            next.context?.login_ref === context.login_ref &&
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
    if (act === 'recheck' && ['notifications', 'link', 'home', 'works', 'search'].includes(ui.state.route?.group)) {
      return guarded(() => ui.refresh());
    }
    if (act === 'choose' || act === 'submit') return submitDecision(act);
    if (WORK_WRITES.includes(act)) return submitWork(act, item);
    if (act === 'recheck' && ui.state.route?.group === 'work' &&
        (!pendingWorkContinuation || !onWork(pendingWorkContinuation))) {
      return guarded(() => ui.refresh());
    }
    if (act === 'open-decision') {
      const decision = ui.state.data?.items?.find(d => d.id === item);
      if (ui.state.route?.group !== 'decisions' || !decision) return;
      return guarded(() => readDecision(decision.id, () => ui.open(
        { group: 'decision', id: decision.id, query: decision.kind === 'refund' ? { purpose: 'refund' } : {} },
        { entry: 'decision-heading', trigger: `open-decision-${decision.id}`, fallback: 'decisions-heading' })));
    }
    if (act === 'recheck' && ui.state.route?.group === 'decision') {
      return guarded(() => readDecision(ui.state.route.id, () => ui.refresh()));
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
    // Codex 二十一輪獨審重現（P0 human_workflow）：先前這裡要不要呼叫 lease-evidence，看的是
    // 「這一刻 ui.state.pending 還在不在」；ui.refresh() 內部既有的弱證據查核
    // （interaction.mjs 的 threadReconciliation／confirmWeak）卻是完全獨立的另一條路徑，連續
    // 兩次一致觀察就會自己把 ui.state.pending 解除，而且這個解除可能發生在 lease-evidence 連
    // 續第二次查核都還沒拿到任何明確結果（查核管道本身暫時失敗、或明確查到 verified:false，
    // 都不是確定結果，見 pendingLeaseAttempt 宣告處的說明）的時候——一旦 ui.state.pending
    // 被這樣提早解除，不只讓 maybeContinueWork() 在原鍵從未真正查核到 verified:true 的情況下
    // 誤放行續辦，連下一次 recheck 的「要不要查核」判斷也會跟著失效：pendingLeaseAttempt 明明
    // 還在、原鍵明明還沒有明確結果，卻因為 ui.state.pending 已經不在而從此不再查核，真人即使
    // 一直點「重新整理」也查不到任何結果。改為「這個 Thread／已驗證登入是否還有一筆尚未解除
    // 的 pendingLeaseAttempt」本身（而不是 ui.state.pending）才是要不要查核的唯一依據——這筆
    // 記憶獨立保存查核所需的全部欄位（見其宣告處），不受 ui.state.pending 何時被弱證據解除
    // 影響，一路查核到真正拿到明確結果（verified:true，見 leaseEvidenceOutcome() 的說明——
    // 404 不論次數都不是獨立依據，不會清空這筆記憶，maybeContinueWork() 改走人工確認而不是
    // 單憑這筆記憶解除就自動續辦）才清空。
    // 續辦還在送出時沒有可查核的結果。此時重整會讓 Interaction 丟掉這次送出的回應。
    if (act === 'recheck' && pendingWorkContinuation?.sending) return;
    if (act === 'recheck') return guarded(async () => {
      const attempt = pendingLeaseAttempt;
      const threadId = ui.state.route?.id;
      // attempt.attempt（送出 claim／release 當下的 handoff_attempt）可能是 null——例如從
      // AI_ACTIVE 第一次 claim，當下還沒有任何 handoff attempt 可核對；這種情況
      // pendingLeaseAttempt 根本不會被設定（見 claim／release 分支），`checking` 直接為假，
      // 完全不會真的發出請求，跟「發出請求、伺服器明確回報 verified:false」是兩回事，不能
      // 當成後者去攔阻 maybeContinueWork()。
      const checking = ui.state.route?.group === 'thread' && attempt &&
        attempt.attempt && attempt.threadId === threadId && sameIdentity(attempt, ui.state.context);
      let result;
      if (checking) result = await leaseEvidenceOutcome(threadId, ui.state.context, attempt);
      // 查核期間身分、Thread 或這筆記憶本身已經換過（登出、撤權、換帳號、切換頁面、真人
      // 又重新操作了一次全新的 claim／release……），這次結果不屬於目前這一筆記憶，不套用、
      // 也不當作查核後確定的結果（晚到回應）——pendingLeaseAttempt === attempt 的身分比對
      // 確保不會把「原鍵」這次查到的結果誤套到真人之後重新操作建立的全新一筆記憶上。
      const stillCurrent = checking && pendingLeaseAttempt === attempt &&
        sameIdentity(attempt, ui.state.context) &&
        ui.state.route?.group === 'thread' && ui.state.route.id === threadId;
      if (stillCurrent) {
        if (result.outcome === 'FAILED') {
          if (ui.invalidateOn(result.error)) return; // 401/403：清除受限資料並停止續辦。
          // 其餘（逾時／5xx／網路，或任意次數的 404，見 leaseEvidenceOutcome() 的說明）是這個
          // 查核管道本身暫時用不了或查不到結果，不是「查核後確定未套用」——維持這筆記憶、下次
          // recheck 可再試，期間 maybeContinueWork() 改走人工確認而不是自動續辦（見該函式的
          // 說明）。
        } else if (result.outcome === 'VERIFIED') {
          ui.forget({ group: 'thread', id: threadId }, attempt.key);
          pendingLeaseAttempt = undefined;
        } else if (result.outcome === 'NO_CHANNEL') {
          // 只有呼叫端自己缺少查核所需欄位（event_id／kind／attempt／expected_epoch 不足，見
          // leaseEvidenceOutcome() 的早退分支）才會是這個結果——這是呼叫端資料本身的問題，不是
          // 伺服器回報的 404，退回既有純弱證據機制。
          pendingLeaseAttempt = undefined;
        } else {
          // UNVERIFIED：伺服器明確回報 verified:false，但這可能只是「原請求比查核還慢，還沒
          // 真的持久化」，不是「確定沒發生」（見 pendingLeaseAttempt 宣告處引用的
          // lease_operation_evidence.py docstring）——維持這筆記憶，下次 recheck 繼續查核，
          // 直到真正查到 verified:true 或確定端點不存在；期間同樣繼續攔阻自動續辦。
          pendingLeaseAttempt = { ...attempt };
        }
      }
      await ui.refresh();
      await checkTransfer();
      await maybeContinueWork();
    });
    // 尚未查到原轉接時，真人決定以原鍵再送一次。被拒或回應又中斷時先重讀並以原鍵查核，不直接
    // 顯示成衝突：最可能的原因就是原請求已經成立。
    if (act === 'resend-transfer') {
      const { token, route, data, pending } = ui.state;
      if (!pending?.unknown || transferCheck?.key !== pending.key || transferCheck.outcome !== 'NOT_FOUND') return;
      const sessionId = pending.body.session_id, caseId = caseOf(data, sessionId);
      return guarded(async () => {
        await ui.resend(token);
        const { phase, context, receipt } = ui.state;
        if (phase === 'RECEIVED') transferReceipts.set(resourceIdentity(context, route.id),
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
        await ui.refresh();
        // 這段 await 期間若 pendingWorkContinuation 已經被其他路徑（登出、撤權、放棄續辦……）
        // 換掉或清空，交給那些既有路徑自己的收尾邏輯處理，不送出一個可能已經過期的 continuation。
        if (pendingWorkContinuation !== continuation) return;
        continuation.confirming = false;
        if (continuationStillPending(continuation, ui.state)) {
          await continueWork(continuation);
        }
      });
    }
    // 尚未查到原請求時，真人決定再送一次。內容與租約都和原請求相同，原請求若其實稍後才到，
    // 資料庫也只會成立一次（tests/db/full_v1_application/test_work_takeover_evidence.py），
    // 後到的一方得到 409。因此可以先釋放卡住的 #pending 再送。
    if (act === 'resend-take-over') {
      const continuation = pendingWorkContinuation;
      if (!continuation?.unknown || continuation.check !== 'NOT_FOUND' || continuation.sending || !onWork(continuation)) return;
      return guarded(() => sendWork(continuation, () => {
        ui.forget(ui.state.route);
        return ui.refresh();
      }));
    }
    // 真人核對後認為這筆續辦不該繼續（claim：不是自己接手；release：查無強證據，人工判斷不該
    // 視為已完成），放棄續辦；不是悄悄遺失——是真人明確做出的選擇，之後可以重新操作 claim／
    // release 建立一筆新的 continuation。
    if (ABANDON_ACTIONS[act]) {
      if (!pendingWorkContinuation?.awaitingConfirmation || pendingWorkContinuation.act !== ABANDON_ACTIONS[act]) return;
      return guarded(async () => { pendingWorkContinuation = undefined; });
    }
    if (act === 'claim') {
      const threadId = ui.state.route.id;
      const header = ui.state.data?.header;
      const context = ui.state.context;
      const expected_epoch = header?.ownership?.owner_epoch;
      const activeWork = header?.active_work;
      const activeCase = header?.active_case;
      const reason = field('take-over-reason')?.value;
      const attempt = header?.ownership?.handoff_attempt;
      return guarded(async () => {
        pendingWorkContinuation = activeWork ? { threadId, act: 'claim', fromEpoch: expected_epoch, workId: activeWork.id,
          caseId: activeCase.id, reason, attempt, identity: resourceIdentity(context, threadId) } : undefined;
        pendingLeaseAttempt = { threadId, attempt, identity: resourceIdentity(context, threadId) };
        await ui.submit(ui.state.token, 'claim', { expected_epoch });
        if (ui.state.phase === 'RECEIVED') {
          accepted({ 'take-over-reason': reason });
          pendingLeaseAttempt = undefined;
          if (!activeWork) { pendingWorkContinuation = undefined; await ui.refresh(); return; }
          await continueWork(pendingWorkContinuation);
          return;
        }
        // CHECK_ORIGINAL：補上 leaseEvidenceOutcome() 查核需要的 action／event_id／
        // expected_epoch——這把鍵（ui.state.pending.key）是 Interaction#submit() 內部才決定
        // 的（新產生或沿用 #lastAttempt 記住的值），送出前無法預先得知，只能在 submit() 回來、
        // 確定卡在 CHECK_ORIGINAL 之後，從 ui.state.pending（這次 submit() 真正送出的那個
        // pending，不是之後可能被弱證據覆寫的版本）讀出，跟 attempt／tenantId／subjectKind
        // 併成同一筆完整記憶。
        if (ui.state.phase === 'CHECK_ORIGINAL') {
          pendingLeaseAttempt = { ...pendingLeaseAttempt, action: 'claim',
            key: ui.state.pending?.key, expected_epoch: ui.state.pending?.body?.expected_epoch };
        } else {
          pendingWorkContinuation = undefined; pendingLeaseAttempt = undefined;
        }
      });
    }
    if (act === 'release') {
      const threadId = ui.state.route.id;
      const header = ui.state.data?.header;
      const context = ui.state.context;
      const expected_epoch = header?.ownership?.owner_epoch;
      const activeWork = header?.active_work;
      const activeCase = header?.active_case;
      const summary = field('return-summary')?.value;
      const unresolvedText = field('return-unresolved')?.value;
      const unresolved = (unresolvedText || '').split('\n').map(s => s.trim()).filter(Boolean);
      return guarded(async () => {
        // priorOwnerId：送出 release 之前讀到的 owner，見 continuationApplied() 的註解——
        // 真正由這次 release 造成的轉移，owner 必然原封不動等於這個值。
        pendingWorkContinuation = activeWork ? { threadId, act: 'release', fromEpoch: expected_epoch, workId: activeWork.id,
          caseId: activeCase.id, proposal: { summary, unresolved }, priorOwnerId: header?.ownership?.owner?.id,
          attempt: header?.ownership?.handoff_attempt,
          identity: resourceIdentity(context, threadId) } : undefined;
        pendingLeaseAttempt = { threadId, attempt: header?.ownership?.handoff_attempt,
          identity: resourceIdentity(context, threadId) };
        await ui.submit(ui.state.token, 'release', { expected_epoch });
        if (ui.state.phase === 'RECEIVED') {
          accepted({ 'return-summary': summary, 'return-unresolved': unresolvedText });
          pendingLeaseAttempt = undefined;
          if (!activeWork) { pendingWorkContinuation = undefined; await ui.refresh(); return; }
          await continueWork(pendingWorkContinuation);
          return;
        }
        // 見 claim 分支同一段說明：這把鍵只能在 submit() 回來、確定卡在 CHECK_ORIGINAL 之後，
        // 從這次 submit() 真正送出的 ui.state.pending 讀出。
        if (ui.state.phase === 'CHECK_ORIGINAL') {
          pendingLeaseAttempt = { ...pendingLeaseAttempt, action: 'release',
            key: ui.state.pending?.key, expected_epoch: ui.state.pending?.body?.expected_epoch };
        } else {
          pendingWorkContinuation = undefined; pendingLeaseAttempt = undefined;
        }
      });
    }
    if (act === 'reply') {
      const expected_epoch = ui.state.data?.header?.ownership?.owner_epoch;
      const causation_id = field('reply-causation').value;
      const text = field('reply-text').value;
      return guarded(async () => {
        await ui.submit(ui.state.token, 'reply', { expected_epoch, causation_id, text });
        // 寫入成功後 Interaction.submit() 只留下一次性的 receipt（phase 'RECEIVED'，沒有 data），
        // 必須接著重整才能拿回可畫面呈現的最新投影——這與既有測試（thread_timeline.test.mjs）
        // 每次 submit 後都接著 refresh 的既定慣例一致，不是另外發明的流程。
        if (ui.state.phase !== 'RECEIVED') return;
        accepted({ 'reply-text': text });
        await ui.refresh();
      });
    }
    if (act === 'transfer') {
      const threadId = ui.state.route.id;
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
        if (ui.state.phase === 'RECEIVED') {
          transferReceipts.set(resourceIdentity(ui.state.context, threadId),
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
      const threadId = ui.state.route.id;
      const context = ui.state.context;
      const key = resourceIdentity(context, threadId);
      const receipt = transferReceipts.get(key);
      if (!receipt?.attempt_id || !receipt.caseId || !receipt.sessionId) return;
      return guarded(async () => {
        let evidence, failure;
        try { evidence = await transferEvidence(context, threadId, receipt); } catch (error) { failure = error; }
        // 查核期間身分或 Thread 已經換過（晚到回應），這次結果不屬於目前畫面，不套用。
        if (resourceIdentity(ui.state.context, ui.state.route?.id) !== key) return;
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
    if (e.target.id === 'work-asset-ref') field('work-rights-confirmed').checked = false;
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
