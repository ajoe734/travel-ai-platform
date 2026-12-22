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
// lease-evidence／transfer-evidence 兩個唯讀核對動作，分別接線既有的
// services.conversations.lease_operation_evidence.read_lease_operation_evidence 與
// services.conversations.transfer_evidence.read_transfer_attempt_evidence。這裡用
// api.command() 直接呼叫（不經過 Interaction.submit()／#pending——這兩個動作本身是唯讀
// 查核，不是會寫入或觸發操作的命令），在 recheck／轉接收據兩處作為「以其他管道獨立確定
// 結果」後呼叫 Interaction.forget() 的依據（見 interaction.mjs forget() 的既有說明）；
// 失敗或未查核到時完全不影響既有流程，繼續交由 interaction.mjs 既有的弱證據查核與人工
// 確認收尾，不是取代、是補一條更快、更可信的確認管道。
import { application } from './application.mjs';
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
// CLOSED…）或 'UNKNOWN'（見 services/conversations/timeline_projection.py）。用戶端只負責忠實
// 呈現這些既有狀態的中文標籤，不自行合併或重判。
const CONNECTION_LABEL = { CONNECTED: '已接通（有查核證據）', FAILED: '未接通（失敗）',
  REQUESTED: '未接通（請求中）', CLOSED: '已結束', UNKNOWN: '未接通' };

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
  // 事件的 actor 是 services/conversations/text.py 寫入的原始形狀（actor_id，不是 id）；
  // header.ownership.owner 才是用 id——兩者鍵名不同，不能共用同一個讀法。
  return `<li class="event" data-event-id="${esc(e.event_id)}">
    <div>${esc(e.actor?.actor_kind)} ${esc(e.actor?.actor_id)}　<em>${esc(e.event_type)}</em> ${visBadge} ${epochBadge}${confidence}${citations}</div>
    <div class="muted">${content}</div>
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

// 只有 raw_status === 'ACTIVE' 且屬於 VOICE 渠道的 session 才是 services/application/threads.py
// 既有轉接判定真正會接受的目標（其餘一律 PermissionError）；下拉選單只列出這些，避免讓使用者
// 選到一個送出後必然被拒絕的選項。
function transferable(sessions) {
  return (sessions || []).filter(s => s.raw_status === 'ACTIVE' && s.channel_type === 'VOICE');
}

// evidence 由 /v1/threads/{id}/transfer-evidence（services.conversations.transfer_evidence.
// read_transfer_attempt_evidence）逐次核對這一次轉接嘗試（以 attempt_id 本身，不是
// session 目前是否接通）得到；未查核過，或查核後仍是 UNKNOWN，都只能顯示剛送出時的
// REQUESTED／FAILED，不能把 session 當下的連線狀態冒充成這次轉接的結果。transfer_id
// （provider 端遠端編號）只用來給真人對照顯示，不是查核用的鍵。
function renderTransferReceipt(receipt) {
  if (!receipt) return '';
  // checkError：上一次點擊「查核轉接結果」遇到暫時性失敗（逾時／5xx／網路，不是 401/403——
  // 那會直接清空整筆 receipt，見 handle() 的 check-transfer 分支），不是查核後確定的結果，
  // 維持原本顯示的同時明確提示可以重試，不冒充成功或失敗。
  const retryHint = receipt.checkError ? '<p class="notice" role="alert">上次查核暫時失敗，請重試。</p>' : '';
  if (receipt.evidence) {
    const { status, connected } = receipt.evidence;
    if (connected) return `${retryHint}<p class="muted">上次轉接結果：已查核接通（transfer_id ${esc(receipt.transfer_id)}）</p>`;
    if (status === 'FAILED') return `${retryHint}<p class="muted">上次轉接結果：已查核未接通（失敗，transfer_id ${esc(receipt.transfer_id)}）</p>`;
    if (status) return `${retryHint}<p class="muted">上次轉接結果：已查核尚未接通（${esc(status)}，transfer_id ${esc(receipt.transfer_id)}）
      <button data-act="check-transfer" id="check-transfer-btn">重新查核轉接結果</button></p>`;
  }
  const label = receipt.state === 'REQUESTED' ? `已送出轉接請求（transfer_id ${esc(receipt.transfer_id)}），尚未接通` :
    receipt.state === 'FAILED' ? '轉接失敗，渠道未能提出轉接' : esc(receipt.state);
  const action = receipt.state === 'REQUESTED'
    ? '<button data-act="check-transfer" id="check-transfer-btn">查核轉接結果</button>' : '';
  return `${retryHint}<p class="muted">上次轉接結果：${label}</p>${action}`;
}

// lastTransferReceipt 必須按「已驗證登入 × tenant × Thread」隔離，不能是整個 mount 共用的
// 一格——否則 A 店的轉接結果會在登出換 B 店之後還殘留在畫面上（跨租戶洩漏）。鍵不含
// session／attempt 是因為畫面本來就只呈現「這個 Thread 上次一次轉接嘗試」的結果，同一把鍵
// 被下一次嘗試覆寫是預期行為，不是洩漏。
function transferReceiptKey(context, threadId) {
  if (!context || !threadId) return undefined;
  return JSON.stringify([context.tenant_id, context.subject_kind, threadId]);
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
function renderTakeOverConfirmation(continuation) {
  if (!continuation) return '';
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

function renderThread(state, lastTransferReceipt, pendingTakeOver, takeOverRevokedNotice) {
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
  const can = a => actions.includes(a);
  const stuck = pending?.unknown;
  const activeWork = h.active_work;
  const transferTargets = transferable(data.sessions);
  return `
  <h2 id="thread-heading" tabindex="-1">Thread ${esc(h.thread?.id)}</h2>
  ${stuck ? `<div class="notice" role="alert">上一個操作的結果尚未確認，請勿重新送出。<button data-act="recheck" id="recheck-btn">重新查核</button></div>` : ''}
  ${takeOverRevokedNotice ? `<div class="notice" role="alert">${esc(takeOverRevokedNotice)}</div>` : ''}
  ${renderTakeOverConfirmation(pendingTakeOver)}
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
    ${can('claim') ? `
      <div class="row">
        <button data-act="claim" id="claim-btn">接手（claim）</button>
        ${activeWork ? `
          <label for="take-over-reason">接手後併入既有 Work（work.take-over）的原因</label>
          <input id="take-over-reason" value="inbox">` : ''}
      </div>` : ''}
    ${can('release') ? `
      <div class="row">
        <button data-act="release" id="release-btn">交還（release）</button>
        ${activeWork ? `
          <label for="return-summary">交還給 AI 的摘要（work.return-to-ai 的 ai_proposal.summary）</label>
          <textarea id="return-summary" rows="2"></textarea>
          <label for="return-unresolved">尚未完成的事項（每行一項）</label>
          <textarea id="return-unresolved" rows="2"></textarea>` : ''}
      </div>` : ''}
    ${can('reply') ? `
      <div class="row">
        <label for="reply-causation">回覆對象（旅客訊息）</label>
        <select id="reply-causation">${inboundOptions(data.events)}</select>
        <label for="reply-text">回覆內容</label>
        <textarea id="reply-text" rows="2"></textarea>
        <button data-act="reply" id="reply-submit">送出回覆</button>
      </div>` : ''}
    ${can('transfer') ? `
      <div class="row">
        <label for="transfer-session">轉接的 session（僅列可轉接：ACTIVE 的語音渠道）</label>
        ${transferTargets.length
          ? `<select id="transfer-session">${transferTargets.map(s => `<option value="${esc(s.session_id)}">${esc(s.session_id)}</option>`).join('')}</select>
             <button data-act="transfer" id="transfer-submit">送出轉接</button>`
          : '<p class="muted">目前沒有可轉接的語音 session。</p>'}
        ${renderTransferReceipt(lastTransferReceipt)}
      </div>` : ''}
    ${!can('claim') && !can('release') && !can('reply') && !can('transfer') ? '<p class="muted">目前身分或狀態沒有可操作的項目。</p>' : ''}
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

function renderHome(state) {
  return `
  <h2 id="home-heading" tabindex="-1">工作台</h2>
  ${state.switchError ? `<div class="notice" role="alert">切店失敗，已保留原店家資料（${esc(state.switchError)}）。</div>` : ''}
  <section class="card">
    <label for="thread-id-input">Thread ID</label>
    <input id="thread-id-input">
    <button data-act="open-thread" id="open-thread-btn">開啟 Thread</button>
  </section>
  <section class="card">
    <label for="switch-tenant-input">切換店家（租戶 id）</label>
    <input id="switch-tenant-input">
    <button data-act="switch-store" id="switch-store-btn">切換</button>
  </section>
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
  return `
  <h2 id="home-heading" tabindex="-1">發生錯誤</h2>
  <p class="notice" role="alert">${esc(state.error?.code)}：${esc(state.error?.detail || '')}</p>
  <button data-act="recheck" id="recheck-btn">重試</button>
  <button data-act="back" id="back-btn">返回</button>
  <button data-act="logout" id="logout-btn">登出</button>
  `;
}

const THREAD_SUBVIEWS = { threadCitations: renderCitations, threadReceipts: renderReceipts, threadAudio: renderAudio };

// Codex 十三輪獨審重現（P0 human_workflow）：claim 弱證據確定生效、呈現確認畫面等待真人明確
// 點擊確認期間，真人切去查看引用／送達收據／錄音子頁，伺服器上的活動 Work／Case／Owner／
// epoch／狀態在這段等待期間被別的操作改變（例如另一位員工把這個 Thread 的 Work 換了別筆），
// 真人再按返回回到 Thread——這不會經過 maybeContinueWork()（只有 recheck／claim／release 的
// 呼叫路徑才會跑到那裡），單純的子頁導覽＋返回只會重新整理資料、重新呼叫 render()。先前
// render() 算出要不要顯示確認畫面時只比對身分與 Thread 本身，完全沒有重新核對 Case／Work／
// Owner／epoch／狀態——確認按鈕會原樣呈現，真人點下去送出的會是一次用舊接手原因、對著一個
// 已經不是目前活動 Work 的 Work 送出的真正 work.take-over 寫入，不是單純顯示過期。
const TAKE_OVER_REVOKED_NOTICE = '上一筆等待確認的接手已經不符合目前的 Thread 狀態'
  + '（Case／Work／Owner／epoch／狀態或權限已變動），已自動撤銷，請重新操作 claim。';

export function mount(doc, fetchSession, domains) {
  const ui = new Interaction();
  const api = application(fetchSession, domains);
  const root = doc.getElementById('threadApp');
  const field = id => doc.getElementById(id);
  // Interaction.back() 的 exists() 檢查在目的頁渲染「之前」就要做決定，當下只能查到正在離開、
  // 即將被整個換掉的那一頁，而觸發元件多半屬於目的頁（例如首頁列表上的按鈕），此時必然查不到。
  // 真正能回答「觸發元件在目的頁是否還在」的時機是目的頁 render() 之後；這裡保留最近一次開啟
  // Thread 時使用的 focus 三元組，在渲染完成後重新核對一次目的地 DOM，而不是只信任 render() 之前
  // 已經決定好、而且必然偏向備援的那個結果。
  let lastFocusTriple;
  // Thread 鍵 → 上次轉接收據；見 transferReceiptKey() 的隔離說明。
  const transferReceipts = new Map();

  function focusAfterRender() {
    let id = ui.state.focus;
    if (lastFocusTriple && id === lastFocusTriple.fallback) {
      const trigger = doc.getElementById(lastFocusTriple.trigger);
      if (trigger) id = lastFocusTriple.trigger;
    }
    const el = id && doc.getElementById(id);
    if (el && typeof el.focus === 'function') el.focus();
  }

  function render() {
    const state = ui.state;
    const threadId = state.route?.id;
    // 身分真正終止時（登出、撤權、逾時重新登入）清掉所有按身分隔離的畫面記憶，不留殘跡給
    // 下一個登入或不同租戶的畫面；見 transferReceiptKey() 的隔離說明。
    if (['SIGNED_OUT', 'DENIED', 'EXPIRED'].includes(state.phase)) {
      transferReceipts.clear(); pendingWorkContinuation = undefined; pendingLeaseAttempt = undefined;
    }
    if (state.phase === 'SIGNED_OUT') root.innerHTML = renderLogin();
    else if (state.phase === 'EXPIRED') root.innerHTML = renderLogin('登入逾時，請重新登入。');
    else if (state.phase === 'DENIED') root.innerHTML = renderLogin('目前身分沒有這個範圍的存取權，或工作階段已被收回，請重新登入。');
    else if (state.phase === 'LOADING') root.innerHTML = '<p id="home-heading">讀取中…</p>';
    else if (state.phase === 'ERROR') root.innerHTML = renderError(state);
    // claim→work.take-over、release→work.return-to-ai 這段串接途中暫時離開 thread 路由、
    // 停在 work 路由；這個最小工作台沒有獨立的 work 畫面，逾時卡住時至少要有查核與登出的出口，
    // 不能悄悄落到下面的首頁分支讓使用者以為剛才的操作已經結束。送出當下是 CHECK_ORIGINAL，
    // 之後每次 recheck 重整這個 work 資源會變成 READY（GET 本身成功）但 pending.unknown 仍在
    // （work 群組沒有可用的查核端點能讓 Interaction 自己解除）——兩種 phase 都要留在這個查核
    // 畫面，不能因為 refresh 把 phase 帶回 READY 就落到首頁分支，讓人工資訊看起來像是消失了。
    else if (state.route?.group === 'work' && (state.phase === 'CHECK_ORIGINAL' || state.pending?.unknown)) root.innerHTML = `
      <h2 id="home-heading" tabindex="-1">Work 操作查核中</h2>
      <div class="notice" role="alert">上一個操作的結果尚未確認，請勿重新送出。<button data-act="recheck" id="recheck-btn">重新查核</button></div>
      <button data-act="logout" id="logout-btn">登出</button>`;
    else if (THREAD_SUBVIEWS[state.route?.group]) root.innerHTML = THREAD_SUBVIEWS[state.route.group](state, threadId);
    else if (state.route?.group === 'thread') {
      // 不論這次 render() 是怎麼被觸發的（recheck、子頁返回、或任何其他重整），只要還有一筆
      // 等待真人確認的接手，就在這裡重新核對一次目前的投影是否仍與確認當下一致；不一致就撤銷
      // 並提示真人，不是只比對身分與 Thread——見本檔 TAKE_OVER_REVOKED_NOTICE 旁的說明。
      let pendingTakeOver, takeOverRevokedNotice;
      if (pendingWorkContinuation?.awaitingConfirmation && pendingWorkContinuation.threadId === threadId) {
        if (continuationStillPending(pendingWorkContinuation, state.data?.header, state.context, state.actions)) {
          pendingTakeOver = pendingWorkContinuation;
        } else {
          pendingWorkContinuation = undefined;
          takeOverRevokedNotice = TAKE_OVER_REVOKED_NOTICE;
        }
      }
      root.innerHTML = renderThread(state, transferReceipts.get(transferReceiptKey(state.context, threadId)), pendingTakeOver, takeOverRevokedNotice);
    }
    else root.innerHTML = renderHome(state);
    focusAfterRender();
  }

  async function guarded(action) {
    try { await action(); } catch { /* 狀態已由 Interaction 更新或維持原樣，下面一律重繪。 */ }
    render();
  }

  function openThread(id, focus) {
    lastFocusTriple = focus;
    return ui.open({ group: 'thread', id }, focus);
  }

  // 寫入成功後 Interaction.submit() 只留下一次性的 receipt（phase 'RECEIVED'，沒有 data），
  // 必須接著重整才能拿回可畫面呈現的最新投影——這與既有測試（thread_timeline.test.mjs）
  // 每次 submit 後都接著 refresh 的既定慣例一致，不是另外發明的流程。
  async function submitThenRefresh(action, body) {
    await ui.submit(ui.state.token, action, body);
    if (ui.state.phase === 'RECEIVED') await ui.refresh();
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
    return !!context && context.tenant_id === continuation.tenantId && context.subject_kind === continuation.subjectKind;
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

  // Codex 二十二輪獨審重現（P0 human_workflow）：先前把任一次 404 都當成「這個部署根本沒有
  // 這個端點」（NO_CHANNEL），不分這是查核這一筆的第一次呼叫、還是在已經拿到過非 404 回應
  // （verified:true／false，或這個端點本身存在但暫時失敗的 5xx）之後才出現的 404。一旦確認過
  // 這個端點確實存在於這個部署（不論回應是 verified 或任何非 404 的錯誤——見
  // services/application/threads.py:dispatch() 只有「完全不認得這個 action」才會在還沒進入
  // lease-evidence 本身的邏輯之前就回 404，其餘情況都已經進了這個動作的處理，不會再回
  // 404），之後同一筆查核再收到 404 就不可能是「這個部署沒有這個端點」，只能是查核管道本身
  // 的暫時狀況（例如中間代理、路由暫時性問題）——退回既有弱證據機制會讓一筆從未真正查核到
  // 明確結果的原鍵被弱證據誤放行續辦。一旦確認過這個端點存在，就記住這件事
  // （leaseEvidenceChannelConfirmed，整個 mount() 生命週期內持續有效，不隨單筆
  // pendingLeaseAttempt 重置——這是部署本身是否具備這個端點的事實，不是某一筆查核的狀態），
  // 之後的 404 一律當作 FAILED（維持這筆記憶、下次 recheck 再試）。
  let leaseEvidenceChannelConfirmed = false;

  // Codex 獨審接續二十二輪重現（P0 human_workflow，候選 feb593554757d2d43743def38536b40c9f1fe68f
  // 退修）：二十二輪的修正仍然把「從未確認過端點存在時收到的第一次 404」直接當成
  // NO_CHANNEL——單次 404（RESOURCE_NOT_FOUND）既可能是這個部署真的不認得 lease-evidence 這個
  // action，也可能是同一個錯誤碼涵蓋的其他暫時狀況（例如 Thread 本身暫時讀不到、中間代理或
  // 路由暫時性問題），用戶端單憑一次樣本無法分辨，不該就此清空 pendingLeaseAttempt、退回弱
  // 證據誤放行 return-to-ai。改為沿用這個檔案裡弱證據機制本身的既有慣例（confirmWeak／
  // threadReconciliation 都要求連續兩次一致觀察才算數，見其宣告處）：只有在從未確認過端點
  // 存在的情況下「連續兩次」查核這一筆都收到 404，才真的視為 NO_CHANNEL、退回弱證據機制；
  // 第一次（尚未達到門檻）仍當作查核管道本身的暫時失敗（FAILED），維持 pendingLeaseAttempt、
  // 下次 recheck 繼續查核，期間繼續攔阻 maybeContinueWork() 的自動續辦。一旦確認過這個端點
  // 存在（leaseEvidenceChannelConfirmed 為 true），後續任何一次 404 都不再計入這個門檻，一律
  // 是 FAILED（見上方宣告處）——「連續兩次」只用來判斷「從未確認過的部署，是否真的沒有這個
  // 端點」，不能也不該用來推翻已經確認過的事實。若未來需要相容確實沒有部署這個端點的環境，
  // 這就是目前能提供的獨立依據（同一條管道、連續兩次一致的「不存在」觀察），不是單憑一次
  // 404 的猜測。
  let leaseEvidenceUnconfirmedFailureStreak = 0;

  async function leaseEvidenceOutcome(threadId, context, attempt) {
    const kind = { claim: 'CLAIM', release: 'RETURN' }[attempt?.action];
    if (!kind || !attempt.attempt || !Number.isSafeInteger(attempt.expected_epoch)) return { outcome: 'NO_CHANNEL' };
    try {
      const result = await api.command(context, { group: 'thread', id: threadId }, { action: 'lease-evidence',
        body: { event_id: attempt.key, kind, attempt: attempt.attempt, expected_epoch: attempt.expected_epoch } });
      leaseEvidenceChannelConfirmed = true;
      return { outcome: result?.verified === true ? 'VERIFIED' : 'UNVERIFIED' };
    } catch (error) {
      if (error.status !== 404) { leaseEvidenceChannelConfirmed = true; return { outcome: 'FAILED', error }; }
      if (leaseEvidenceChannelConfirmed) return { outcome: 'FAILED', error };
      leaseEvidenceUnconfirmedFailureStreak += 1;
      return leaseEvidenceUnconfirmedFailureStreak >= 2 ? { outcome: 'NO_CHANNEL' } : { outcome: 'FAILED', error };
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

  // claim 側確認之後（awaitingConfirmation=true）畫面會持續呈現這筆續辦，直到真人明確點擊
  // 確認或放棄；但確認之前的任何一次 render 或送出之前，都可能讀到一個已經不是當初核對確認
  // 畫面那一刻的新投影——真人在這段等待期間切去查看引用／收據／錄音子頁，伺服器上的 Case／
  // Work／Owner／epoch／狀態被別的操作改變後再按返回，不會經過 maybeContinueWork()（只有
  // recheck／claim／release 的呼叫路徑才會跑到那裡）。這裡重新核對 Thread（由呼叫端比對
  // threadId）、Case、Work（continuationCurrent）、Owner（跟當初呈現確認畫面時記下的
  // confirmedOwnerId 比，不是跟 priorOwnerId 比——claim 本來就該換成新 owner）、epoch 與狀態
  // （必須仍是 HUMAN_ACTIVE 且 epoch 仍是 fromEpoch+1，不能是又被別的操作推進過的新轉移）、
  // 以及權限（actions 仍包含 claim，涵蓋撤權或範圍被收回的情形）。任何一項不符，一律視為這筆
  // 確認已經失效，由呼叫端撤銷並提示真人，不自動送出、也不把舊接手原因套到新的 Work 上。
  function continuationStillPending(continuation, header, context, actions) {
    if (!continuation?.awaitingConfirmation) return false;
    if (!sameIdentity(continuation, context)) return false;
    if (!continuationCurrent(continuation, header)) return false;
    if (!(actions || []).includes('claim')) return false;
    const ownership = header?.ownership;
    return !!ownership && ownership.owner?.id === continuation.confirmedOwnerId &&
      ownership.state === 'HUMAN_ACTIVE' && ownership.owner_epoch === continuation.fromEpoch + 1;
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

  // return-to-ai 成功時會讓原 Thread 的 ownership 再往前推進一個 epoch、回到 AI_ACTIVE——
  // 可以直接重讀 Thread 既有投影間接確認。take-over 完全不碰 Thread 的 ownership（只用來做
  // 權限檢查），服務端也沒有任何欄位能回報「這次 take-over 到底有沒有生效」（work.status 不含
  // owner／last_actor），查無從查，已知缺口見 timeline.md，不能靠猜測或盲目重試處理。
  // 用 api.read() 直接查一次、不經過 Interaction 的路由／#pending：這個 work 資源的這個動作
  // 已經被 Interaction 自己的 CHECK_ORIGINAL 攔阻鎖住（work 群組沒有 verify／reconcile 動作
  // 可用來解除），對它重送任何動作都會被直接擋下（STALE_FORM），不是漏寫重送、是真的不能
  // 這樣做；真正的查核途徑是看這次續辦原本要影響的 Thread，不是再戳一次卡住的 work 資源本身。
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

  async function continueWork(continuation) {
    if (!sameIdentity(continuation, ui.state.context)) { pendingWorkContinuation = undefined; return; }
    await ui.open({ group: 'work', id: continuation.workId });
    if (!sameIdentity(continuation, ui.state.context)) { pendingWorkContinuation = undefined; return; }
    // expected_lease：回報這筆續辦原本查核／送出那次 claim／release 當時使用的 Thread、
    // handoff attempt 與（送出後）結果 epoch，交 services/execution/engine.py 在 Work
    // 寫入鎖內核對目前租約是否仍是同一筆——不是只核對「目前 owner 剛好是誰」。
    const expected_lease = { thread_id: continuation.threadId, attempt: continuation.attempt ?? null,
      owner_epoch: continuation.fromEpoch + 1 };
    if (continuation.act === 'claim') await ui.submit(ui.state.token, 'take-over',
      { case_id: continuation.caseId, reason: continuation.reason, expected_lease });
    else await ui.submit(ui.state.token, 'return-to-ai',
      { case_id: continuation.caseId, ai_proposal: continuation.proposal, expected_lease });
    if (ui.state.phase === 'RECEIVED' && sameIdentity(continuation, ui.state.context)) {
      pendingWorkContinuation = undefined;
      await openThread(continuation.threadId);
    }
    // 未成功（CHECK_ORIGINAL，或下一次 recheck 之後變成 READY＋pending.unknown）時刻意不清
    // pendingWorkContinuation：人工填寫的接手原因／交還摘要／未完事項與「還欠哪個 Work 一次
    // 續辦」本身都還沒有確定結果，提早清掉就是把這些資訊悄悄弄丟，而不是誠實呈現「還在查核」。
  }

  // recheck 確定了卡住的 claim／release 到底有沒有生效之後，若正好有一筆等待續辦的 Work，
  // 依查核結果決定續辦或放棄（放棄不是遺失——是這次 claim／release 確定沒有生效，使用者
  // 本來就可以、也應該重新操作，下一次送出會設定一筆新的 continuation）。
  //
  // 續辦本身（work.take-over／return-to-ai）送出後也可能逾時，卡在 work 路由；這種情況不能
  // 對同一個 work 資源重送（見 returnToAiConfirmed() 的說明），只能在能查核的範圍內（目前只有
  // return-to-ai）靠重讀原 Thread 確認，查不到證據就維持查核中，不假裝已經解決。
  //
  // Codex 十二輪獨審重現：claim 側沒有 release 的 priorOwnerId 錨點（見 continuationApplied()
  // 的說明），`continuationApplied()` 對 claim 回傳 true 只代表「轉移形狀連續兩次一致」，不代表
  // 「真的是我們這次 claim 生效」——用戶端沒有 actor_id 可排除「剛好是別人取得同一個轉移形狀」
  // 這個已知缺口。不能因為缺乏伺服器契約就放任自動送出一次真正的 work.take-over（那是一次真正
  // 的錯誤寫入，不只是顯示誤判）；也不能因為缺乏錨點就乾脆放棄這筆續辦（會悄悄弄丟人工填寫的
  // 接手原因，讓真人以為操作已經結束）。claim 改為交由真人明確點擊確認（見 handle() 的
  // confirm-take-over／abandon-take-over 分支）才真的呼叫 continueWork()，查核畫面與人工資訊
  // 持續保留；release 仍有 priorOwnerId 可驗證，維持自動續辦。這個阻擋純粹在前端完成，不需要
  // 等伺服器新增 actor_id 之類的契約。
  async function maybeContinueWork() {
    if (!pendingWorkContinuation) return;
    const continuation = pendingWorkContinuation;
    if (ui.state.route?.group === 'thread' && ui.state.route.id === continuation.threadId) {
      if (ui.state.phase !== 'READY' || ui.state.pending) return;
      // lease-evidence（leaseEvidenceOutcome()／recheck 分支）按原始 event_id／attempt／
      // expected_epoch 查核持久化歷史，比 continuationApplied() 單純比對「轉移形狀連續兩次
      // 一致」更可信——後者承認無法排除「別次同一個 actor 的操作恰好造成一模一樣的轉移
      // 形狀」（見 interaction.mjs 既有說明）。只要這個 Thread／已驗證登入還有一筆尚未解除的
      // pendingLeaseAttempt（存在本身就代表還沒查到明確的 verified:true，也還沒確定這個部署
      // 根本沒有這個端點——見該記憶宣告處的 Codex 二十一輪獨審重現說明），就不讓
      // continuationApplied() 的弱證據單獨驅動這裡對 Work 送出真正的寫入；不論這筆記憶目前是
      // 從未查到結果、查核管道暫時失敗、還是已經明確查到 verified:false（可能只是「原請求還
      // 沒真的持久化」，不是「確定沒發生」），都一律攔阻，直到 recheck 真正查到 verified:true
      // 或確定這個端點不存在（404）才清空這筆記憶、解除攔阻。attempt.attempt 本身是 null（例如
      // 第一次從 AI_ACTIVE claim，當下還沒有任何 handoff attempt 可核對）時 pendingLeaseAttempt
      // 不會被設定，維持既有純弱證據機制。
      if (pendingLeaseAttempt && pendingLeaseAttempt.attempt &&
          pendingLeaseAttempt.threadId === continuation.threadId &&
          sameIdentity(pendingLeaseAttempt, ui.state.context)) return;
      if (!continuationApplied(continuation, ui.state.data?.header, ui.state.context)) { pendingWorkContinuation = undefined; return; }
      if (continuation.act === 'release') { await continueWork(continuation); return; }
      pendingWorkContinuation = { ...continuation, awaitingConfirmation: true,
        confirmedOwnerId: ui.state.data.header.ownership.owner?.id };
      return;
    }
    if (ui.state.route?.group === 'work' && ui.state.route.id === continuation.workId &&
        sameIdentity(continuation, ui.state.context) &&
        (ui.state.phase === 'CHECK_ORIGINAL' || ui.state.pending?.unknown)) {
      let confirmed = false;
      try { confirmed = await returnToAiConfirmed(continuation); } catch { /* 讀取失敗，維持查核中，下次 recheck 再試。 */ }
      if (confirmed && pendingWorkContinuation === continuation) {
        pendingWorkContinuation = undefined;
        // 已經透過重讀原 Thread 的 ownership 獨立確定這次 return-to-ai 生效，不是用 Interaction
        // 自己的 verify/reconcile 解除——必須明確釋放卡住的 #pending，否則這個 Work 資源會被
        // 永遠鎖住，連之後完全無關的下一次 take-over／return-to-ai 都會被一起擋下（見 Interaction
        // #resource() 的鍵只到 group／id，不分動作）。
        ui.forget({ group: 'work', id: continuation.workId });
        await openThread(continuation.threadId);
      }
    }
  }

  async function handle(act) {
    if (act === 'login') return guarded(() => ui.connect(api, field('login-owner').value));
    if (act === 'logout') return guarded(async () => ui.logout());
    if (act === 'switch-store') return guarded(() => ui.switchStore(api, field('switch-tenant-input').value));
    if (act === 'open-thread') {
      const id = field('thread-id-input').value;
      return guarded(() => openThread(id,
        { entry: 'thread-heading', trigger: 'open-thread-btn', fallback: 'home-heading' }));
    }
    if (act === 'view-citations' || act === 'view-receipts' || act === 'view-audio') {
      const group = { 'view-citations': 'threadCitations', 'view-receipts': 'threadReceipts', 'view-audio': 'threadAudio' }[act];
      const entry = { 'view-citations': 'citations-heading', 'view-receipts': 'receipts-heading', 'view-audio': 'audio-heading' }[act];
      const threadId = ui.state.route.id;
      // trigger 是這次點擊離開 Thread 頁時用的按鈕，回來時優先聚焦回它；Thread 頁的這三個
      // 按鈕只在有資料時才渲染，備援一律回到 thread-heading。
      const focus = { entry, trigger: `${act}-btn`, fallback: 'thread-heading' };
      lastFocusTriple = focus;
      return guarded(() => ui.open({ group, id: threadId }, focus));
    }
    if (act === 'back') return guarded(() => ui.back(id => !!doc.getElementById(id)));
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
    // 影響，一路查核到真正拿到明確結果（verified:true，或連續兩次一致觀察到這個部署從未對
    // 這個端點回應過任何非 404 結果，見 leaseEvidenceOutcome() 的說明——單次 404 不是獨立
    // 依據，不能單憑一次樣本就清空這筆記憶）才清空。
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
          // 其餘（逾時／5xx／網路，或已確認端點存在、或尚未連續兩次的 404，見
          // leaseEvidenceOutcome() 的說明）是這個查核管道本身暫時用不了，不是「查核後確定未
          // 套用」——維持這筆記憶、下次 recheck 可再試，期間繼續攔阻 maybeContinueWork() 的
          // 自動續辦（見該函式的說明：記憶存在本身就攔阻，不分是暫時失敗還是明確
          // verified:false）。
        } else if (result.outcome === 'VERIFIED') {
          ui.forget({ group: 'thread', id: threadId });
          pendingLeaseAttempt = undefined;
        } else if (result.outcome === 'NO_CHANNEL') {
          // 從未確認過這個端點存在、且連續兩次查核這一筆都收到 404（或連發出查核請求所需的
          // 欄位都不足，見 leaseEvidenceOutcome() 的早退分支）——退回既有純弱證據機制，不再
          // 嘗試查核這一筆。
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
      await maybeContinueWork();
    });
    // claim 側弱證據確定生效之後交由真人明確確認是不是本人（見 maybeContinueWork() 的說明），
    // 才真的送出 work.take-over——不是這裡另外猜一個核對條件。
    //
    // Codex 十四輪獨審重現（P0 human_workflow）：先前這裡只拿 ui.state.data?.header（render()
    // 當下畫面算出確認按鈕時已經快取的那份投影）核對，完全沒有真的重讀一次原 Thread——即使真人
    // 完全沒有離開確認畫面（不經過十三輪新增的、只在 render() 被重新觸發時才會跑的
    // continuationStillPending 核對），只要伺服器端在這段等待期間被直接改動（例如別的操作把
    // active_work 從 w1 換成 w2），這份快取完全不會反映，確認按鈕原樣呈現、真人點下去送出的
    // 會是一次對著已經不是目前活動 Work 的 w1 送出的真正 work.take-over 寫入。這裡改為送出前
    // 先呼叫既有 ui.refresh() 真的重讀一次原 Thread，再用這份剛讀回來的投影核對同一筆待確認、
    // 身分、Case／Work、owner／epoch、狀態與權限是否仍然吻合；讀取失敗（網路錯誤、ERROR 畫面）
    // 或撤權（403→DENIED）時 ui.state.data?.header 不是吻合的投影，continuationStillPending
    // 一律回傳 false，同樣不送出。不符合時刻意不在這裡自己清空 pendingWorkContinuation 或另外
    // 顯示通知——下面 guarded() 收尾呼叫的 render() 會用這次剛重讀到的同一份投影，走既有的
    // thread 分支重新核對一次並自動撤銷、顯示 TAKE_OVER_REVOKED_NOTICE（撤權則落到既有的
    // DENIED 分支回登入提示），不是另外發明第二套判斷。
    if (act === 'confirm-take-over') {
      if (!pendingWorkContinuation?.awaitingConfirmation || pendingWorkContinuation.confirming) return;
      const continuation = pendingWorkContinuation;
      // 連點防護：畫面與點擊之間、甚至兩次點擊之間都可能沒有任何重新整理機會，第二次點擊必須
      // 被擋下，不能各自觸發一次重讀＋送出，變成兩次真正的 work.take-over。這把旗標只擋「同一筆
      // continuation 的重讀仍在進行中」的重複點擊，不擋真人之後重新操作 claim 建立的新 continuation
      // （那會是全新的物件參照）。
      continuation.confirming = true;
      return guarded(async () => {
        await ui.refresh();
        // 這段 await 期間若 pendingWorkContinuation 已經被其他路徑（登出、撤權、放棄續辦……）
        // 換掉或清空，交給那些既有路徑自己的收尾邏輯處理，不送出一個可能已經過期的 continuation。
        if (pendingWorkContinuation !== continuation) return;
        continuation.confirming = false;
        if (continuationStillPending(continuation, ui.state.data?.header, ui.state.context, ui.state.actions)) {
          await continueWork(continuation);
        }
      });
    }
    // 真人核對後認為不是自己接手，放棄續辦；不是悄悄遺失——是真人明確做出的選擇，之後可以
    // 重新操作 claim 建立一筆新的 continuation。
    if (act === 'abandon-take-over') {
      if (!pendingWorkContinuation?.awaitingConfirmation) return;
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
          caseId: activeCase.id, reason, attempt, tenantId: context?.tenant_id, subjectKind: context?.subject_kind } : undefined;
        pendingLeaseAttempt = { threadId, attempt, tenantId: context?.tenant_id, subjectKind: context?.subject_kind };
        await ui.submit(ui.state.token, 'claim', { expected_epoch });
        if (ui.state.phase === 'RECEIVED') {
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
      const unresolved = (field('return-unresolved')?.value || '').split('\n').map(s => s.trim()).filter(Boolean);
      return guarded(async () => {
        // priorOwnerId：送出 release 之前讀到的 owner，見 continuationApplied() 的註解——
        // 真正由這次 release 造成的轉移，owner 必然原封不動等於這個值。
        pendingWorkContinuation = activeWork ? { threadId, act: 'release', fromEpoch: expected_epoch, workId: activeWork.id,
          caseId: activeCase.id, proposal: { summary, unresolved }, priorOwnerId: header?.ownership?.owner?.id,
          attempt: header?.ownership?.handoff_attempt,
          tenantId: context?.tenant_id, subjectKind: context?.subject_kind } : undefined;
        pendingLeaseAttempt = { threadId, attempt: header?.ownership?.handoff_attempt,
          tenantId: context?.tenant_id, subjectKind: context?.subject_kind };
        await ui.submit(ui.state.token, 'release', { expected_epoch });
        if (ui.state.phase === 'RECEIVED') {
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
      return guarded(() => submitThenRefresh('reply', { expected_epoch, causation_id, text }));
    }
    if (act === 'transfer') {
      const threadId = ui.state.route.id;
      const session_id = field('transfer-session').value;
      // transfer-evidence 核對的 case_id 範圍是這個 session 自己的 case（services/
      // conversations/timeline_projection.py 的 session.case，services/application/
      // threads.py:201-215 的轉接授權與 read_transfer_attempt_evidence 的查核範圍都是按
      // session 本身核對，不是 Thread 當下的 active_case）；兩者可能是不同的 Case（例如
      // 這個 Thread 同時有多個 Case，或目前沒有任何活動 Case），用 header.active_case 會
      // 在沒有活動 Case 時整個不送查核、或在活動 Case 換成別的 Case 時送出錯的 case_id，
      // 兩種都查不到這次轉接真正的證據。
      const session = (ui.state.data?.sessions || []).find(s => s.session_id === session_id);
      const case_id = session?.case?.id;
      return guarded(async () => {
        await ui.submit(ui.state.token, 'transfer', { session_id });
        // ui.state.phase === 'RECEIVED' 已確保這不是一個因為中途身分切換而被 Interaction
        // 自己放棄（序號不符）的晚到回應——見 interaction.mjs submit() 的 serial 比對；此時
        // state.context／route.id 必然仍是送出當下的那個身分與 Thread，用它們算出的鍵不會
        // 把這次收據寫到別的租戶或別的 Thread 格子裡。多記住 case_id／session_id，之後才能
        // 用 transfer-evidence 依這一次嘗試本身（不是 session 目前連線狀態）查核結果。
        if (ui.state.phase === 'RECEIVED') {
          transferReceipts.set(transferReceiptKey(ui.state.context, threadId),
            { ...ui.state.receipt, caseId: case_id, sessionId: session_id });
          await ui.refresh();
        }
      });
    }
    // transfer-evidence 核對的是 attempt_id（"transfer" 動作回應新增的本地值），不是同一個
    // 回應裡顯示給真人看的 transfer_id（provider 端遠端編號，兩者是不同的識別空間，見
    // services/application/threads.py 的 transfer 分支）；也不混用 sessions[].connection_status
    // （逐 session、可能是轉接前既有的接通）。查核結果只更新畫面顯示，不影響任何 Interaction
    // 的 #pending／CHECK_ORIGINAL 狀態——送出轉接的那次 submit 本身若已經是 RECEIVED，不會卡
    // 在查核中。
    if (act === 'check-transfer') {
      const threadId = ui.state.route.id;
      const context = ui.state.context;
      const key = transferReceiptKey(context, threadId);
      const receipt = transferReceipts.get(key);
      if (!receipt?.attempt_id || !receipt.caseId || !receipt.sessionId) return;
      return guarded(async () => {
        let evidence, failure;
        try {
          evidence = await api.command(context, { group: 'thread', id: threadId }, { action: 'transfer-evidence',
            body: { case_id: receipt.caseId, session_id: receipt.sessionId, attempt_id: receipt.attempt_id } });
        } catch (error) { failure = error; }
        // 查核期間身分或 Thread 已經換過（晚到回應），這次結果不屬於目前畫面，不套用。
        if (transferReceiptKey(ui.state.context, ui.state.route?.id) !== key) return;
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

  doc.addEventListener('click', e => {
    const el = e.target.closest ? e.target.closest('[data-act]') : null;
    const act = el ? el.dataset.act : e.target.dataset?.act;
    if (act) { e.preventDefault?.(); handle(act); }
  });

  render();
  return { ui, api, render, handle };
}
