// FV1-INTERACTION-TIMELINE：工作台 Thread 時間線的實際可操作畫面。
// 這個模組直接消費既有 `application.mjs`／`interaction.mjs`（不另建第二份 conversation
// state），把 `Interaction.state` 投影成 DOM，並把真人點擊轉回 `Interaction.submit()`／
// `open()`／`back()`／`switchStore()`／`logout()` 既有呼叫——不是另一套手寫的 fetch 重試
// 或假完成計時器。沒有正式視覺稿，這裡只保證「可操作」與「資料忠實呈現」，排版与配色
// 待設計（specs/full_v1/application/timeline.md）。
//
// 已知未接通的服務（不在本卡 write_scopes，已於 timeline.md 列為缺口，交 Supervisor 協調）：
// - events[].content_ref 沒有可讀端點，畫面只能顯示「有/無正文」，無法顯示正文本身。
// - sessions[].audio.audio_ref／events[].audio.audio_ref 即使 playable=true 也沒有可下載的
//   URL 端點，畫面只顯示「可播放／不可播放＋原因」，不會嘗試渲染 <audio src>。
// - /v1/context 不含呼叫者自己的 actor_id，claim／release 的弱證據查核無法比對 owner 是否
//   真的是本人；transfer 沒有逐次嘗試的可查核記錄。兩者見 interaction.mjs 開頭註解。
import { application } from './application.mjs';
import { Interaction } from './interaction.mjs';

const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const AUDIO_FALLBACK = {
  CONSENT_REQUIRED: '需要先取得錄音同意才能播放，目前以文字轉錄替代。',
  NOT_RECORDED: '這段沒有錄音，僅有文字轉錄。',
  REDACTED: '錄音已依保留政策刪除，僅保留文字轉錄。',
  EXPIRED: '錄音保存期限已過，僅保留文字轉錄。',
  METADATA_ONLY: '僅保留錄音中繼資料，無法播放，請改看文字轉錄。',
  UNKNOWN: '目前無法判定錄音存取狀態，暫以文字轉錄替代。',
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
  return AUDIO_FALLBACK[audio.access_status] || AUDIO_FALLBACK.UNKNOWN;
}

function renderSession(s) {
  return `<li class="session" data-session-id="${esc(s.session_id)}">
    <strong>${esc(s.channel_type)}</strong>　${esc(s.session_id)}
    <span class="badge ${s.connection_status === 'CONNECTED' ? 'ok' : 'wait'}">${connectionLabel(s)}</span>
    <div class="muted">${esc(audioLine(s.audio))}</div>
  </li>`;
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

function renderTransferReceipt(receipt) {
  if (!receipt) return '';
  const label = receipt.state === 'REQUESTED' ? `已送出轉接請求（transfer_id ${esc(receipt.transfer_id)}），尚未接通` :
    receipt.state === 'FAILED' ? '轉接失敗，渠道未能提出轉接' : esc(receipt.state);
  return `<p class="muted">上次轉接結果：${label}</p>`;
}

function renderThread(state, lastTransferReceipt) {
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

function renderCitations(state, threadId) {
  const citations = state.data?.citations || [];
  return `
  <h2 id="citations-heading" tabindex="-1">Thread ${esc(threadId)} · 引用</h2>
  <section class="card">
    <ul>${citations.length ? citations.map(c => `<li>${esc(c.event_id)}　引用：${c.links.map(l => esc(l.id)).join('、') || '（無）'}</li>`).join('') : '<li class="muted">沒有引用</li>'}</ul>
  </section>
  <button data-act="back" id="back-btn">返回 Thread</button>`;
}

function renderReceipts(state, threadId) {
  const receipts = state.data?.receipts || [];
  return `
  <h2 id="receipts-heading" tabindex="-1">Thread ${esc(threadId)} · 送達收據</h2>
  <section class="card">
    <ul>${receipts.length ? receipts.map(r => `<li>${esc(r.reply_event_id)}　${esc(r.event_type)}　attempt ${esc(r.attempt_id)}　${esc(r.status)}　${esc(r.received_at || '')}</li>`).join('') : '<li class="muted">沒有送達收據</li>'}</ul>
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
  let lastTransferReceipt;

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
    if (state.phase === 'SIGNED_OUT') root.innerHTML = renderLogin();
    else if (state.phase === 'EXPIRED') root.innerHTML = renderLogin('登入逾時，請重新登入。');
    else if (state.phase === 'DENIED') root.innerHTML = renderLogin('目前身分沒有這個範圍的存取權，或工作階段已被收回，請重新登入。');
    else if (state.phase === 'LOADING') root.innerHTML = '<p id="home-heading">讀取中…</p>';
    else if (state.phase === 'ERROR') root.innerHTML = renderError(state);
    // claim→work.take-over、release→work.return-to-ai 這段串接途中暫時離開 thread 路由、
    // 停在 work 路由；這個最小工作台沒有獨立的 work 畫面，逾時卡住時至少要有查核與登出的出口，
    // 不能悄悄落到下面的首頁分支讓使用者以為剛才的操作已經結束。
    else if (state.phase === 'CHECK_ORIGINAL' && state.route?.group === 'work') root.innerHTML = `
      <h2 id="home-heading" tabindex="-1">Work 操作查核中</h2>
      <div class="notice" role="alert">上一個操作的結果尚未確認，請勿重新送出。<button data-act="recheck" id="recheck-btn">重新查核</button></div>
      <button data-act="logout" id="logout-btn">登出</button>`;
    else if (THREAD_SUBVIEWS[state.route?.group]) root.innerHTML = THREAD_SUBVIEWS[state.route.group](state, threadId);
    else if (state.route?.group === 'thread') root.innerHTML = renderThread(state, lastTransferReceipt);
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
    if (act === 'recheck') return guarded(() => ui.refresh());
    if (act === 'claim') {
      const threadId = ui.state.route.id;
      const header = ui.state.data?.header;
      const expected_epoch = header?.ownership?.owner_epoch;
      const activeWork = header?.active_work;
      const activeCase = header?.active_case;
      const reason = field('take-over-reason')?.value;
      return guarded(async () => {
        await ui.submit(ui.state.token, 'claim', { expected_epoch });
        if (ui.state.phase !== 'RECEIVED') return;
        if (!activeWork) { await ui.refresh(); return; }
        await ui.open({ group: 'work', id: activeWork.id });
        await ui.submit(ui.state.token, 'take-over', { case_id: activeCase.id, reason });
        if (ui.state.phase === 'RECEIVED') await openThread(threadId);
      });
    }
    if (act === 'release') {
      const threadId = ui.state.route.id;
      const header = ui.state.data?.header;
      const expected_epoch = header?.ownership?.owner_epoch;
      const activeWork = header?.active_work;
      const activeCase = header?.active_case;
      const summary = field('return-summary')?.value;
      const unresolved = (field('return-unresolved')?.value || '').split('\n').map(s => s.trim()).filter(Boolean);
      return guarded(async () => {
        await ui.submit(ui.state.token, 'release', { expected_epoch });
        if (ui.state.phase !== 'RECEIVED') return;
        if (!activeWork) { await ui.refresh(); return; }
        await ui.open({ group: 'work', id: activeWork.id });
        await ui.submit(ui.state.token, 'return-to-ai', { case_id: activeCase.id, ai_proposal: { summary, unresolved } });
        if (ui.state.phase === 'RECEIVED') await openThread(threadId);
      });
    }
    if (act === 'reply') {
      const expected_epoch = ui.state.data?.header?.ownership?.owner_epoch;
      const causation_id = field('reply-causation').value;
      const text = field('reply-text').value;
      return guarded(() => submitThenRefresh('reply', { expected_epoch, causation_id, text }));
    }
    if (act === 'transfer') {
      const session_id = field('transfer-session').value;
      return guarded(async () => {
        await ui.submit(ui.state.token, 'transfer', { session_id });
        if (ui.state.phase === 'RECEIVED') {
          lastTransferReceipt = ui.state.receipt;
          await ui.refresh();
        }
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
