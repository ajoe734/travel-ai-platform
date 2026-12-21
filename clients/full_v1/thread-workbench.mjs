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

function connectionLabel(session) {
  return session.connection_status === 'CONNECTED' && session.connected_confirmed ? '已接通（有查核證據）' : '未接通';
}

function audioLine(audio) {
  if (!audio) return '無錄音資訊';
  if (audio.playable) return '可播放錄音（目前沒有可下載的錄音服務端點，已知缺口，見 timeline.md）';
  return AUDIO_FALLBACK[audio.access_status] || AUDIO_FALLBACK.UNKNOWN;
}

function renderSession(s) {
  return `<li class="session" data-session-id="${esc(s.session_id)}">
    <strong>${esc(s.channel_type)}</strong>　${esc(s.session_id)}
    <span class="badge ${s.connection_status === 'CONNECTED' && s.connected_confirmed ? 'ok' : 'wait'}">${connectionLabel(s)}</span>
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
  return `<li class="event" data-event-id="${esc(e.event_id)}">
    <div>${esc(e.actor?.actor_kind)} ${esc(e.actor?.id)}　<em>${esc(e.event_type)}</em> ${visBadge} ${epochBadge}${confidence}${citations}</div>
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

function renderThread(state) {
  const { data, actions, pending, error } = state;
  // 送出失敗的當下（#fail()）Interaction 還沒有機會重新讀取投影，此時 state.data 還不存在——
  // 這不是「資料遺失」，是「原本就還沒查到最新結果」，必須先讓真人查核，不能假裝畫面仍完整。
  if (!data) {
    return `
    <h2 id="thread-heading">Thread</h2>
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
  return `
  <h2 id="thread-heading">Thread ${esc(h.thread?.id)}</h2>
  ${stuck ? `<div class="notice" role="alert">上一個操作的結果尚未確認，請勿重新送出。<button data-act="recheck" id="recheck-btn">重新查核</button></div>` : ''}
  <section class="card">
    <p>租戶 ${esc(h.tenant_id)}　環境 ${esc(h.environment)}</p>
    <p>身分查核：${esc(h.identity?.status)}（${esc(h.identity?.method)}）</p>
    <p>Owner：${esc(h.ownership?.state)}　epoch ${esc(String(h.ownership?.owner_epoch))}　接通：${h.ownership?.human_connected ? '是' : '否'}</p>
    <p>活動 Case：${esc(h.active_case?.id ?? '無')}（${esc(h.active_case_status)}）　活動 Work：${esc(h.active_work?.id ?? '無')}（${esc(h.active_work_status)}）</p>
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
  <section class="card" id="actions-panel">
    <h3>操作</h3>
    ${can('claim') ? `<button data-act="claim" id="claim-btn">接手（claim）</button>` : ''}
    ${can('release') ? `<button data-act="release" id="release-btn">交還（release）</button>` : ''}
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
        <label for="transfer-session">轉接的 session</label>
        <select id="transfer-session">${(data.sessions || []).map(s => `<option value="${esc(s.session_id)}">${esc(s.session_id)}</option>`).join('')}</select>
        <button data-act="transfer" id="transfer-submit">送出轉接</button>
      </div>` : ''}
    ${!can('claim') && !can('release') && !can('reply') && !can('transfer') ? '<p class="muted">目前身分或狀態沒有可操作的項目。</p>' : ''}
  </section>
  <button data-act="back" id="back-btn">返回</button>
  <button data-act="logout" id="logout-btn">登出</button>
  `;
}

function renderHome() {
  return `
  <h2 id="home-heading">工作台</h2>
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
  <h2 id="home-heading">登入</h2>
  ${message ? `<p class="notice">${esc(message)}</p>` : ''}
  <label for="login-owner">使用者</label>
  <input id="login-owner">
  <button data-act="login" id="login-btn">登入</button>
  `;
}

function renderError(state) {
  return `
  <h2 id="home-heading">發生錯誤</h2>
  <p class="notice" role="alert">${esc(state.error?.code)}：${esc(state.error?.detail || '')}</p>
  <button data-act="recheck" id="recheck-btn">重試</button>
  <button data-act="back" id="back-btn">返回</button>
  <button data-act="logout" id="logout-btn">登出</button>
  `;
}

export function mount(doc, fetchSession, domains) {
  const ui = new Interaction();
  const api = application(fetchSession, domains);
  const root = doc.getElementById('threadApp');
  const field = id => doc.getElementById(id);

  function focusAfterRender() {
    const id = ui.state.focus;
    const el = id && doc.getElementById(id);
    if (el && typeof el.focus === 'function') el.focus();
  }

  function render() {
    const state = ui.state;
    if (state.phase === 'SIGNED_OUT') root.innerHTML = renderLogin();
    else if (state.phase === 'EXPIRED') root.innerHTML = renderLogin('登入逾時，請重新登入。');
    else if (state.phase === 'DENIED') root.innerHTML = renderLogin('目前身分沒有這個範圍的存取權，或工作階段已被收回，請重新登入。');
    else if (state.phase === 'LOADING') root.innerHTML = '<p id="home-heading">讀取中…</p>';
    else if (state.phase === 'ERROR') root.innerHTML = renderError(state);
    else if (state.route?.group === 'thread') root.innerHTML = renderThread(state);
    else root.innerHTML = renderHome();
    focusAfterRender();
  }

  async function guarded(action) {
    try { await action(); } catch { /* 狀態已由 Interaction 更新或維持原樣，下面一律重繪。 */ }
    render();
  }

  async function handle(act) {
    if (act === 'login') return guarded(() => ui.connect(api, field('login-owner').value));
    if (act === 'logout') return guarded(async () => ui.logout());
    if (act === 'switch-store') return guarded(() => ui.switchStore(api, field('switch-tenant-input').value));
    if (act === 'open-thread') {
      const id = field('thread-id-input').value;
      return guarded(() => ui.open({ group: 'thread', id },
        { entry: 'thread-heading', trigger: 'open-thread-btn', fallback: 'home-heading' }));
    }
    if (act === 'back') return guarded(() => ui.back(id => !!doc.getElementById(id)));
    if (act === 'recheck') return guarded(() => ui.refresh());
    // 寫入成功後 Interaction.submit() 只留下一次性的 receipt（phase 'RECEIVED'，沒有 data），
    // 必須接著重整才能拿回可畫面呈現的最新投影——這與既有測試（thread_timeline.test.mjs）
    // 每次 submit 後都接著 refresh 的既定慣例一致，不是另外發明的流程。送出失敗（拋出例外）
    // 時不會走到這裡，交由 guarded() 的 catch 維持 Interaction 既有的 CHECK_ORIGINAL／ERROR／
    // DENIED 狀態，不自動重整掩蓋尚未確認的結果。
    async function submitThenRefresh(action, body) {
      await ui.submit(ui.state.token, action, body);
      if (ui.state.phase === 'RECEIVED') await ui.refresh();
    }
    if (act === 'claim' || act === 'release') {
      const epoch = ui.state.data?.header?.ownership?.owner_epoch;
      return guarded(() => submitThenRefresh(act, { expected_epoch: epoch }));
    }
    if (act === 'reply') {
      const expected_epoch = ui.state.data?.header?.ownership?.owner_epoch;
      const causation_id = field('reply-causation').value;
      const text = field('reply-text').value;
      return guarded(() => submitThenRefresh('reply', { expected_epoch, causation_id, text }));
    }
    if (act === 'transfer') {
      const session_id = field('transfer-session').value;
      return guarded(() => submitThenRefresh('transfer', { session_id }));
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
