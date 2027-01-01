import {
  canHandleComplaint, canMarkNotification, canReopen, check, complaintAction, currentQuote,
  DOCUMENT_ACTIONS, DOCUMENT_NOT_SUBMITTED, groups, object, scheduleCommands, storeChange, storeChangeAllowed,
  supportSession, text, travelerMessageAction, validate,
} from './forms.mjs';
import { improvementDecision, reportPeriod, trackable } from './operations.mjs';

const copy = structuredClone;
const sourceAttempt = pending => pending?.action === 'onboard' && DOCUMENT_ACTIONS.includes(pending.body.action);
const sourceTarget = ({ action, channel, expected_revision, args: { source_id, revision } }) => ({
  action, channel, expected_revision, args: { source_id, revision },
});
function replayBody({ channel, expected_revision, args: { source_id, revision } }, data) {
  const doc = Array.isArray(data?.documents)
    ? data.documents.find(d => d.source_id === source_id && d.revision === revision)
    : undefined;
  if (!doc) return undefined;
  return { action: 'REPLAY_SOURCE', channel, expected_revision,
    args: { source_id, revision, expected_version: doc.version } };
}
export const isWorkLease = action => ['take-over', 'return-to-ai'].includes(action);
const sessionError = error => [401, 403].includes(error.status) ||
  ['SESSION_INVALID', 'SCOPE_DENIED'].includes(error.code);
const scoped = new Set(['conversation', 'voice', 'traveler', 'quote', 'package', 'aftercare',
  'work', 'decision',
  'notifications', 'link', 'travelerWork', 'thread', 'threadAudio', 'threadCitations', 'threadReceipts']);
const list = values => Array.isArray(values) && values.length && values.every(text);
function decisionInfo(value) {
  check(text(value?.reason) && text(value.evidence_summary) && list(value.options?.map(o => o.option_id)) &&
    value.options.every(o => text(o.description)) &&
    new Set(value.options.map(o => o.option_id)).size === value.options.length, 'INCOMPLETE_DECISION');
  return value;
}

// thread 的 claim/release/reply/transfer 沒有伺服器端 verify/reconcile 動作，也沒有 resolved_key；
// 只能用操作本身已經是永久事實的欄位核對。回傳三種形狀之一：
// - 'RESOLVED'：強證據（append-only 的事件 id 命中），單次讀到即可立即解除，因為這類事實一旦
//   出現不會再消失。
// - { weak: 'RESOLVED' | 'CLEARED', owner }：弱證據（claim／release 只能比對 owner_epoch／state
//   的形狀，無法比對是否真的是本人——/v1/context 不含 actor_id，見已知缺口；reply 的「查無事件」
//   也只能證明「目前還沒看到」，不能證明「以後也不會出現」，因為逾時的原請求可能稍後才真正落地）。
//   這類結果只在同一個方向、且 header.ownership.owner.id 也相同，連續被兩次重整各自獨立重新讀取
//   後才生效，避免「剛好重整時原請求還在路上」被誤判為確定結果；任何一次重整改變了方向或 owner
//   ——owner 不同代表這兩次觀察到的不是同一個租約轉移（例如相同 Case/Work 下別人先一步取得或
//   釋放了租約，只是恰好造成一模一樣的 owner_epoch／state 轉移形狀；見 thread-workbench.mjs 的
//   continuationApplied 說明），不能把它們湊成「同一次操作的兩次確認」。同一個方向下 owner
//   真的換過人之後，不是單純重置計數讓它可以在新 owner 底下重新累積——那個新 owner 之後自己
//   再怎麼連續穩定，都只證明「那個新 owner 的轉移」穩定了，不能反過來證明是我們原本那次操作
//   生效，兩者是不相干的兩次租約轉移；見 confirmWeak() 的 ownerConflict，一旦在同一個方向下
//   真的換過人就永久停在查核中，不會再因為新 owner 穩定而誤判歸位（方向本身翻轉時 owner 本來
//   就該換人，例如 claim 從「看起來未套用」翻成「看起來已完成」，不算衝突，見 confirmWeak()
//   的 sameDirection）。owner 仍然只是用來偵測「兩次觀察其實不是同一回事」的一致性檢查，
//   不是身分核對（沒有 actor_id 可核對是不是本人）：若 owner 從第一次觀察開始就已經穩定、從未
//   真的改變過，目前仍無法分辨這是本次操作真的生效、還是別人剛好也取得了同一個轉移形狀且一樣
//   穩定——這個函式本身仍只比對「兩次觀察彼此是否一致」，不是身分核對，不因為 /v1/context
//   現在已經回傳 actor_id 就改變行為（身分核對是額外的服務層契約，見下方）。/v1/context 現在
//   已回傳 actor_id，services/application/threads.py 也新增了 lease-evidence／transfer-evidence
//   兩個可核對原操作與本次連線 session 已授權 actor 的唯讀端點；呼叫端（thread-workbench.mjs）
//   在這個弱證據機制之外另外主動呼叫該端點取得更快、更可信的結果後，呼叫既有 forget() 解除卡住
//   的查核——這個函式本身維持不變，繼續作為該端點不可用或未驗證時的既有備援，不是相容旁路。但無論
//   重整幾次，任何有限次數的輪詢都無法排除「原請求比這些輪詢全部加起來還慢」的可能——這是這個
//   機制本身承認的殘留機率，不能靠加大次數徹底消除。真正讓「之後允許重送」安全的不是這個輪詢
//   機制本身，是 Interaction#lastAttempt：重送同一份內容時沿用同一把 Idempotency-Key，即使原
//   逾時請求其實稍後才真正落地，伺服器既有的鍵去重（claim／release 的 'replayed event'、reply 的
//   'duplicate reply'，均為 409）也只會讓重送拿到一個乾淨的衝突通知，不會造成兩筆真正的事件。
// - undefined：維持既有 verify/reconcile 攔阻——transfer 永遠回傳 undefined，時間線沒有逐次轉接的證據。
//   sessions[].connection_status 只反映「目前是否接通」，不區分這是轉接前就存在的既有接通，
//   還是本次轉接造成的結果（services/conversations/timeline_projection.py 的 connection_evidences
//   是逐 session、不是逐次轉接嘗試），用它來判斷「這次轉接是否成功」會在暖轉接（轉接一個本來就
//   已接通的 session）時把轉接前既有的接通誤判為本次轉接的證據。改由 thread-workbench.mjs 在
//   真人按下重新查核後，以原鍵呼叫 transfer-evidence 核對那一次轉接，查到才呼叫 forget()，
//   查不到時只能由真人以 resend() 再送。
function threadReconciliation(pending, data) {
  const ownership = data?.header?.ownership;
  if (!ownership) return undefined;
  if (pending.action === 'reply') {
    return data.events?.some(e => e.event_id === pending.key) ? 'RESOLVED' : { weak: 'CLEARED' };
  }
  if (pending.action === 'transfer') return undefined;
  const epoch = pending.body?.expected_epoch;
  if (!Number.isSafeInteger(epoch)) return undefined;
  const owner = ownership.owner?.id;
  if (pending.action === 'claim') {
    if (ownership.owner_epoch === epoch + 1 && ownership.state === 'HUMAN_ACTIVE') return { weak: 'RESOLVED', owner };
    if (ownership.owner_epoch === epoch && ownership.state !== 'HUMAN_ACTIVE') return { weak: 'CLEARED', owner };
  }
  if (pending.action === 'release') {
    if (ownership.owner_epoch === epoch + 1 && ownership.state === 'AI_RESUME_PENDING') return { weak: 'RESOLVED', owner };
    if (ownership.owner_epoch === epoch && ownership.state === 'HUMAN_ACTIVE') return { weak: 'CLEARED', owner };
  }
  return undefined;
}

// 弱證據需要連續兩次方向一致、且 owner 也一致的重整才算數；任何一次改變方向或 owner 都代表上一次
// 的觀察只是過渡態（或根本是另一次無關的租約轉移），重置計數，不能湊成「同一次操作的兩次確認」。
//
// Codex 十輪獨審重現：owner 曾經真的改變過（同一個方向下，從已經記過的某個值換成另一個不同的
// 值，不是從 undefined 換成第一個候選值，也不是方向本身翻轉——方向翻轉時 owner 本來就該換成
// 另一個人，例如 claim 從「看起來未套用」翻成「看起來已完成」，前者的 owner 是我們接手前的
// AI／原本人，後者才是我們自己，兩者不同是預期中的事，不是衝突）之後，若新 owner 自己之後又
// 連續兩次穩定，單純重置計數、讓它重新累積，仍會被判定成弱 RESOLVED——但這個「穩定」只證明
// 新 owner 自己那次轉移穩定了，不能反過來證明是我們原本送出的那次操作生效（兩者是完全不相干
// 的兩次租約轉移，只是形狀恰好相同）。一旦在同一個方向下觀察到真正的 owner 改變，這筆 pending
// 永久標記 ownerConflict：不論之後任何 owner 再怎麼穩定，都不再視為我們這次操作的確認，持續
// 停在查核中，不自動歸位（也不清除——人工輸入與查核入口仍保留）。這不是身分核對本身（仍然
// 沒有 actor_id 可比對是不是本人，見已知缺口），只是不再把「事後證明我們的確認窗口已被打斷」
// 這件事忘記，寧可永久查核也不能悄悄冒充成功。
const THREAD_WEAK_CONFIRMATIONS = 2;
function confirmWeak(pending, outcome) {
  if (!outcome || typeof outcome !== 'object') return { settled: outcome, pending: { ...pending, weak: undefined, owner: undefined, confirmed: 0, ownerConflict: false } };
  const sameDirection = pending.weak === outcome.weak;
  const ownerConflict = pending.ownerConflict || (sameDirection && pending.owner !== undefined && pending.owner !== outcome.owner);
  const sameObservation = !ownerConflict && sameDirection && pending.owner === outcome.owner;
  const confirmed = sameObservation ? pending.confirmed + 1 : 1;
  if (!ownerConflict && confirmed >= THREAD_WEAK_CONFIRMATIONS) {
    return { settled: outcome.weak, pending: { ...pending, weak: undefined, owner: undefined, confirmed: 0, ownerConflict: false } };
  }
  return { settled: undefined, pending: { ...pending, weak: outcome.weak, owner: outcome.owner, confirmed, ownerConflict } };
}

// 決定只能成立一次，伺服器在同一把鎖內核對狀態，因此重讀到的狀態就是結果：已處理代表不會再有第二筆，
// 仍待決定代表原請求目前沒有成立，可以重新選擇。原請求若稍後才到，也只有先到的一筆會成立。
function decisionReconciliation(data) {
  if (!text(data?.status)) return undefined;
  return data.status === 'PENDING' ? 'CLEARED' : 'RESOLVED';
}

// 停止紀錄與控制事件序號都由伺服器提供。序號前進後，舊畫面已不能再套用，
// 只顯示讀回的狀態，不推論上次變動出自誰。序號沒變時保留原請求，禁止重送。
function workReconciliation(pending, data) {
  // 原決定已離開待決定狀態，僅解除重送攔阻。是否生效仍看回讀的工作與證據。
  if (pending.action === 'submit' && ['SERVICE_REVISION', 'IMPROVEMENT'].includes(data?.work_type) &&
      ['RUNNING', 'WAITING_EXTERNAL', 'VERIFYING', 'PARTIAL', 'COMPLETED', 'FAILED', 'CANCELLED'].includes(data.status)) {
    return 'RESOLVED';
  }
  if (pending.action === 'stop' && data?.stop_requested === true) return 'RESOLVED';
  if (pending.action === 'observe') {
    const row = data.improvements?.find(item => item.id === pending.body.proposal_id);
    if (row && (row.revision > pending.body.expected_revision ||
        (row.revision === pending.body.expected_revision &&
          (row.observation.plan?.sequence > pending.body.sequence || row.observation.state === 'RECORDED')))) {
      return 'RESOLVED';
    }
    return;
  }
  if (pending.action !== 'schedule') return;
  const { task_id, expected_sequence } = pending.body;
  const task = data?.publication_tasks?.find(t => t.task_id === task_id);
  if (pending.body.command === 'REPORT_MANUAL' && task?.schedule) {
    const manual = task.schedule.manual;
    if (pending.body.evidence_ref && manual?.report?.ref === pending.body.evidence_ref) return 'RESOLVED';
    if (manual?.version !== pending.body.if_match_version || !scheduleCommands(task).includes('REPORT_MANUAL')) {
      return 'CLEARED';
    }
  }
  if (data?.stop_requested === true || (Number.isSafeInteger(task?.schedule?.sequence) &&
    task.schedule.sequence > expected_sequence)) return 'RESOLVED';
}

function travelerMessageAllowed(contact, action, body) {
  if (!contact?.available_actions?.includes(action)) return false;
  if (action === 'attach') return Boolean(contact.attachments?.some(a =>
    a.attachment_id === body.attachment_id && a.purpose === body.purpose));
  return true;
}

function mayRecheck(pending, action) {
  return ['verify', 'reconcile'].includes(action) || (action === 'payment-return' &&
    ['payment-handoff', 'payment-return'].includes(pending.action)) ||
    (action === 'human' && travelerMessageAction(pending.action));
}

function projection(group, result, context) {
  const { data, actions, view_state = 'READY', version } = result;
  check(['READY', 'EMPTY', 'PARTIAL', 'UNAVAILABLE'].includes(view_state) &&
    (object(data) || (data === null && view_state === 'UNAVAILABLE')) &&
    Array.isArray(actions) && actions.every(a => text(a) && Object.hasOwn(groups[group], a)) &&
    new Set(actions).size === actions.length, 'INVALID_RESPONSE');
  if (actions.includes('consent') || actions.includes('accept')) check(text(data?.quote), 'MISSING_QUOTE');
  if (group === 'decision' && actions.includes('choose')) {
    decisionInfo(data);
    check(text(version), 'MISSING_VERSION');
  }
  if (group === 'voice' && ['READY', 'PARTIAL'].includes(view_state)) {
    check(list([data.status_text, data.requirement_text, data.result_text]), 'MISSING_TEXT');
  }
  const writable = context.subject_kind === 'TRAVELER' || context.capabilities.includes('workbench:write') ||
    (group === 'support' && supportSession(context));
  return { phase: view_state, data, version, actions: writable ? actions : [] };
}

// 每個瀏覽上下文一份。登入介面提供不含憑證、可跨店識別同一使用者的 owner。
export class Interaction {
  #session;
  #history = [];
  #drafts = new Map();
  #pending = new Map();
  // thread 的 claim／release／reply 送出逾時後，若畫面判定（無論對或錯）原請求
  // 「看起來還沒套用」而允許重送，重送仍可能剛好追上原逾時請求稍後才真正落地——這是
  // threadReconciliation／confirmWeak 本身承認無法排除的殘留機率（見該函式註解），不能靠
  // 加大確認次數徹底消除（任何有限次數的重整都無法排除「原請求比這些重整全部加起來還慢」）。
  // 真正能讓「重送」本身安全的辦法，是重送時沿用同一個 Idempotency-Key，而不是每次都換一把新
  // 的：伺服器對 claim／release（services/conversations/ownership.py:apply_thread_event 的
  // `payload->>'event_id'=key` 比對，命中即拋 ValueError('replayed event')→409）與 reply
  // （services/application/threads.py:reply() 的 `any(e["event_id"]==key for e in history)`，
  // 命中即拋 ValueError('duplicate reply')→409）都已經用這把鍵做去重；只要重送沿用同一把鍵，
  // 「原請求其實稍後才真正落地」最壞只會讓重送拿到一個乾淨的 409（提示重新查核），不會造成
  // 兩筆真正的租約事件或回覆事件。只有送出內容（action／body）與上一次完全相同才重用；
  // 使用者換了動作或欄位內容視為新的意圖，重新產生一把鍵。
  //
  // 這把記憶必須撐過「同一個已驗證登入底下」的任何中途事件，否則安全網本身會被戳破：
  // - 鍵依 (resource, action, body) 存放，不是單一 resource 一格、也不是只記「最近一次」——
  //   同一個 thread 上插入另一種動作（例如 reply 卡住查核時又送 transfer），或插入同一動作
  //   但不同內容的另一次送出（例如 reply 卡住查核解除後先送了別的內容），都不會蓋掉前一份
  //   內容自己的鍵；之後只要再送出完全相同的內容，無論中間插入過什麼，都能找回原本那把鍵，
  //   不會因為查表只比對「最近一次」而把「原逾時請求其實還在路上、現在重送同一份內容」誤判成
  //   全新意圖，讓原請求與重送變成兩筆真正的事件。
  // - 登出、撤權、登入逾時才清空。選店重驗只剩讀權時清理該店。#reset() 本身（連線中、切店開始時）不清，
  //   否則切店失敗、回退原身分後，原本卡住的動作會因為記憶被清空而在重送時換成新鍵，讓「原請求
  //   稍後才真正落地」與「重送」變成兩筆真正的事件——這正是安全網要防的事。resource 鍵名本身
  //   已經內含登入身分（owner／tenant_id／subject_kind／actor_id），不同身分不會撞到同一把鍵，故不需要
  //   另外在識別別人身分時清空。
  // - 一旦這把鍵對應的結果被確定（直接送出就成功拿到 receipt，或 CHECK_ORIGINAL 期間查核出
  //   RESOLVED——不論強證據單次命中、還是弱證據連續兩次確認），立刻淘汰這把鍵（見 submit()
  //   與 #load() 對應的刪除呼叫）：這個結果已經確定發生過，往後再送出一模一樣的內容是真人
  //   主動選擇要再說一次同樣的話／再做一次同樣的操作，是全新的意圖，必須換一把新鍵讓伺服器
  //   當成新事件，不能被誤判成「原請求的重送」而沿用舊鍵、被伺服器的鍵去重擋成 409 或合併成
  //   同一筆事件。只有確定為 CLEARED（弱證據、不能排除原請求晚到）才繼續保留這把鍵不淘汰。
  //
  // transfer 不放在這裡。它的 body 只有 session_id，前一次查明為 FAILED 後，對同一通話再次轉接
  // 是新的意圖，沿用舊鍵會一直得到 409。結果不明時原鍵留在 #pending，直到查明才移除。
  #lastAttempt = new Map();
  #approval;
  #serial = 0;
  #state = { phase: 'SIGNED_OUT', actions: [] };

  get state() {
    const view = copy({ ...this.#state, context: this.#session?.context, token: this.#serial });
    if (view.pending?.action === 'reopen' || view.pending?.action === 'verify' ||
        complaintAction(view.pending?.action)) delete view.pending.body;
    return view;
  }

  #reset(phase) {
    ++this.#serial;
    // 切換身分或店家時，須在離開前把在途命令改為原鍵待查。
    // 換掉物件參照，讓舊請求無法在返回同一資源時刪除或改寫這筆待查。
    for (const [resource, pending] of this.#pending) {
      if (!pending.unknown) this.#pending.set(resource, { ...pending, unknown: true });
    }
    this.#history = [];
    this.#session = this.#approval = undefined;
    this.#state = { phase, actions: [] };
  }

  // 登入終止時清理全部店家。選店後只有讀權時，只清理該店本人的內容。
  #clearPrivate(phase, applies = () => true) {
    for (const [key, draft] of this.#drafts) {
      if (!applies(draft.resource)) continue;
      if (phase !== 'EXPIRED' || draft.submitted ||
          ['input', 'attach', 'consent', 'accept', 'choose', 'submit', 'verify'].includes(draft.action)) this.#drafts.delete(key);
    }
    for (const [key, attempt] of this.#lastAttempt) {
      if (applies(attempt.resource)) this.#lastAttempt.delete(key);
    }
    // 已送出的操作可能在登出後才成立。只留同一身分原鍵查核需要的欄位，
    // 不跨登入保留交代原文、訊息、素材、停止原因或一次性批准。
    for (const [resource, { action, key, body, version, acceptedRevision }] of this.#pending) {
      if (!applies(resource)) continue;
      const fields = { transfer: ['session_id'], claim: ['expected_epoch'], release: ['expected_epoch'],
        schedule: ['task_id', 'command', 'expected_sequence', 'if_match_version'],
        'mark-read': ['notification_id', 'if_match_version'], snooze: ['notification_id', 'if_match_version'],
        human: ['expected_epoch'], verify: ['challenge_id'], reopen: ['complaint_id', 'expected_revision'],
        observe: ['proposal_id', 'expected_revision', 'sequence'],
        'follow-up': ['complaint_id', 'expected_revision'], resolve: ['complaint_id', 'expected_revision'],
        accept: ['quote'] };
      const retained = Object.fromEntries((fields[action] ?? []).filter(k => Object.hasOwn(body, k)).map(k => [k, body[k]]));
      if (sourceAttempt({ action, body })) Object.assign(retained, sourceTarget(body));
      // Work ID 已在 resource。租約也逐欄取值，不能保留 reason、ai_proposal 或額外的巢狀內容。
      if (isWorkLease(action) && object(body.expected_lease)) {
        const { thread_id, attempt_id, owner_epoch } = body.expected_lease;
        retained.case_id = body.case_id;
        retained.expected_lease = { thread_id, attempt_id, owner_epoch };
      }
      this.#pending.set(resource, { action, key, body: retained, unknown: true,
        ...(acceptedRevision !== undefined && { acceptedRevision }),
        ...(version !== undefined && { version }) });
    }
  }

  #endSession(phase) {
    this.#clearPrivate(phase);
    this.#reset(phase);
  }

  logout() {
    this.#endSession('SIGNED_OUT');
  }

  revoke() {
    this.#endSession('DENIED');
  }

  #activate(api, owner, context) {
    check(text(context.tenant_id) && (['MERCHANT_USER', 'TRAVELER', 'PARTNER'].includes(context.subject_kind) || supportSession(context)) &&
      Array.isArray(context.capabilities), 'INVALID_CONTEXT');
    const identity = JSON.stringify([owner, context.tenant_id, context.subject_kind, context.actor_id]);
    this.#session = { api, owner, context, identity };
    if (context.subject_kind === 'MERCHANT_USER' &&
        !['workbench:read', 'workbench:write'].every(cap => context.capabilities.includes(cap))) {
      this.#clearPrivate('DENIED', resource => this.ownsResource(resource));
    }
  }

  async connect(api, owner) {
    this.#reset('LOADING');
    const token = this.#serial;
    try {
      check(text(owner), 'owner');
      const context = copy(await api.context());
      if (token !== this.#serial) return;
      this.#activate(api, owner, context);
      await this.open({ group: supportSession(context) ? 'support' : 'workspace' });
    } catch (error) {
      if (token === this.#serial) this.#fail(error);
    }
  }

  // 同一使用者切店。原連線仍須通過驗證才可回復，不回填先前的畫面快照。
  async switchStore(api, destination) {
    const original = this.#session;
    check(original?.context.subject_kind === 'MERCHANT_USER' && text(destination), 'INVALID_STORE');
    const { owner, context } = original;
    const { tenant_id: previous, subject_kind: subject, actor_id: actor, login_ref: login } = context;
    const managed = context.store_choices !== undefined;
    const choice = context.store_choices?.find(row => row.selection_id === destination);
    if (managed) check(choice && api === original.api, 'INVALID_STORE');
    const tenant = managed ? choice.tenant_id : destination;
    const sameActor = user => text(actor) && user?.subject_kind === subject && user.actor_id === actor &&
      user.login_ref === login;
    const readable = user => Array.isArray(user.capabilities) && user.capabilities.includes('workbench:read');
    const selected = user => sameActor(user) && user.tenant_id === tenant && readable(user) &&
      (!managed || (text(user.store_snapshot) && user.store_snapshot !== context.store_snapshot));
    const showHome = user => {
      this.#activate(api, owner, user);
      return this.open({ group: 'home' });
    };
    const route = this.#state.route;
    this.#reset('LOADING');
    this.#state.switching = true;
    const token = this.#serial;
    try {
      // 外部已選店的代碼只用於比對，不傳給伺服器。
      const next = copy(await (managed ? api.context(context, destination) : api.context()));
      if (token !== this.#serial) return;
      if (selected(next)) return showHome(next);
      if (managed || !sameActor(next)) return this.revoke();
      // 外部登入仍是同一人，目的店未開通讀取權時只能重新查核原店。
      throw { code: next.tenant_id === tenant ? 'STORE_UNAVAILABLE' : 'STORE_MISMATCH' };
    } catch (error) {
      if (token !== this.#serial) return;
      if (sessionError(error)) return this.#fail(error);
      try {
        const current = copy(await original.api.context());
        if (token !== this.#serial) return;
        // POST 回應遺失只查一次。登入端已確認目標店與新快照才可進入，禁止重送及恢復舊頁。
        if (managed && (!error.status || error.status >= 500 || error.status === 408)) {
          return selected(current) ? showHome(current) : this.revoke();
        }
        check(sameActor(current) && current.tenant_id === previous && readable(current) &&
          current.store_snapshot === context.store_snapshot, 'SCOPE_DENIED');
        this.#activate(original.api, owner, current);
        const reload = this.open(route);
        const loading = this.#serial;
        await reload;
        if (loading === this.#serial) this.#state.switchError = error.code ?? 'STORE_UNAVAILABLE';
      } catch (failure) {
        if (token !== this.#serial) return;
        if (sessionError(failure)) return this.#fail(failure);
        this.revoke();
      }
    }
  }

  #fail(error) {
    if (error.status === 401 || error.code === 'SESSION_INVALID') return this.#endSession('EXPIRED');
    if (error.status === 403 || error.code === 'SCOPE_DENIED') return this.revoke();
    this.#approval = undefined;
    this.#state = { route: this.#state.route, phase: 'ERROR', actions: [], canGoBack: this.#history.length > 0,
      error: { code: error.name === 'TimeoutError' ? 'TIMEOUT' : error.code ?? 'NETWORK',
        detail: error.detail, trace_id: error.trace_id, retryable: error.retryable } };
  }

  open(route, focus, { replace = false } = {}) {
    check(this.#session && text(route.group) && Object.hasOwn(groups, route.group), 'INVALID_ROUTE');
    if (scoped.has(route.group) || route.id !== undefined) check(text(route.id), 'id');
    if (route.draftId !== undefined) check(text(route.draftId), 'draftId');
    if (focus) check(list([focus.entry, focus.trigger, focus.fallback]) &&
      new Set([focus.entry, focus.trigger, focus.fallback]).size === 3, 'focus');
    if (this.#state.route && !replace) this.#history.push(copy({ route: this.#state.route, focus }));
    return this.#load(copy(route), focus?.entry);
  }

  back(exists = () => true) {
    const previous = this.#history.pop();
    check(previous, 'NO_HISTORY');
    const { route, focus } = previous;
    return this.#load(route, focus && (exists(focus.trigger) ? focus.trigger : focus.fallback));
  }

  refresh() {
    check(this.#state.route, 'INVALID_ROUTE');
    return this.#load(this.#state.route);
  }

  async recheckContext() {
    check(this.#session, 'INVALID_ROUTE');
    const { api, owner } = this.#session;
    const route = this.#state.route ?? { group: 'workspace' };
    const token = ++this.#serial;
    this.#state = { phase: 'LOADING', route, actions: [] };
    try {
      const context = copy(await api.context());
      if (token !== this.#serial) return;
      this.#activate(api, owner, context);
      await this.open({ group: 'workspace' }, undefined, { replace: true });
    } catch (error) {
      if (token === this.#serial) this.#fail(error);
    }
  }

  // Work 詳情及目前 Thread 的活動 Work 共用原請求。只在已驗證的資源範圍內查找。
  #workId() {
    const { route, data } = this.#state;
    if (route?.group === 'work') return route.id;
    if (route?.group === 'thread') return data?.header?.active_work?.id;
  }

  pendingWork() {
    const id = this.#workId();
    if (id) return copy(this.#pending.get(this.resourceKey({ group: 'work', id })));
  }

  // VERIFIED 才證明原操作生效。CLEARED 只表示原租約已不能再套用，不能據此續送交還。
  async checkWorkLease(token, rejected) {
    const id = this.#workId();
    if (!id || token !== this.#serial) return;
    const { api, context } = this.#session;
    const resource = this.resourceKey({ group: 'work', id });
    const pending = this.#pending.get(resource);
    const { route, phase, data } = this.#state;
    const conflict = !pending && route.group === 'work' && phase === 'ERROR' && rejected?.action === 'take-over';
    if ((!pending?.unknown && !conflict) || !context.capabilities.includes('workbench:write')) return;
    const { action, body } = pending ?? rejected;
    const { case_id, expected_lease } = body;
    const { thread_id, attempt_id, owner_epoch } = expected_lease ?? {};
    if (!isWorkLease(action) || !text(thread_id) || !text(case_id) || !Number.isSafeInteger(owner_epoch) ||
        (action === 'take-over' && !text(attempt_id))) return;
    if (pending && route.group === 'work' &&
        (data?.work_id !== id || (data.case_id && data.case_id !== case_id))) return;
    const thread = { group: 'thread', id: thread_id };
    const current = () => token === this.#serial && this.#pending.get(resource) === pending;
    let outcome = 'FAILED';
    let sameLease = false;
    try {
      // 順序不能對調。先看見租約失效，再查當時的事件，才能排除原請求在兩次讀取之間成立。
      const { data: timeline, view_state } = await api.read(context, thread);
      if (!current()) return;
      const { ownership, active_case, active_work } = timeline.header;
      const { state, owner, owner_epoch: epoch, handoff_attempt: attempt, lease_active } = ownership;
      const scopedRef = ref => text(ref?.id) && (ref.tenant_id === undefined || ref.tenant_id === context.tenant_id);
      // null 是正式的無活動關聯。缺欄或跨店的投影不能用來解除待查。
      const activeRef = ref => ref === null || (text(ref?.id) && ref.tenant_id === context.tenant_id);
      check(view_state !== 'UNAVAILABLE' && text(context.actor_id) && text(state) && typeof lease_active === 'boolean' &&
        Number.isSafeInteger(epoch) && epoch > 0 && scopedRef(owner) && (attempt === null || scopedRef(attempt)) &&
        activeRef(active_case) && activeRef(active_work), 'INVALID_RESPONSE');
      const sameWork = active_case?.id === case_id && active_work?.id === id;
      // 直接從 Thread 按下接手或交還，仍須核對這次點擊所見的租約，不能拿舊表單套到新租約。
      const shown = data?.header?.ownership;
      sameLease = route.group === 'thread' && route.id === thread_id && sameWork && lease_active &&
        shown?.state === state && shown.owner_epoch === epoch && shown.owner?.id === owner.id &&
        shown.handoff_attempt?.id === attempt?.id;
      if (action === 'take-over') {
        const changed = !lease_active || state !== 'HUMAN_ACTIVE' || epoch !== owner_epoch ||
          attempt?.id !== attempt_id || owner.id !== context.actor_id;
        const result = await api.command(context, thread, { action: 'takeover-evidence',
          body: { case_id, work_id: id, attempt_id, owner_epoch } });
        check(typeof result.verified === 'boolean', 'INVALID_RESPONSE');
        if (result.verified) outcome = 'VERIFIED';
        else if (changed) outcome = 'CLEARED';
        else outcome = sameWork ? 'NOT_FOUND' : 'UNKNOWN';
      } else if (sameWork && state === 'AI_ACTIVE' && epoch === owner_epoch + 1 &&
          (!attempt || attempt.id === attempt_id)) {
        // RESUME 可清空 handoff_attempt，仍須同一案件與工作才能核實交還。
        outcome = 'VERIFIED';
      } else {
        // 活動關聯可以切換，已推進的租約仍會拒絕原請求。
        outcome = epoch > owner_epoch ? 'CLEARED' : 'UNKNOWN';
      }
    } catch (error) {
      if (token === this.#serial && this.invalidateOn(error)) return;
    }
    if (!current()) return;
    const settled = outcome === 'VERIFIED' || outcome === 'CLEARED';
    if (settled) {
      if (pending) this.forget({ group: 'work', id }, pending.key);
    } else if (route.group === 'work' && pending) {
      this.#state.workCheck = outcome;
      this.#state.canRetry = outcome === 'NOT_FOUND' && text(body.reason);
    }
    return { outcome, settled, sameLease };
  }

  // 只釋放已查核的那一筆，不得清掉同資源較晚送出的操作。
  forget(route, key) {
    check(this.#session && text(route.group) && Object.hasOwn(groups, route.group), 'INVALID_ROUTE');
    const resource = this.resourceKey(route);
    if (key && this.#pending.get(resource)?.key === key) this.#pending.delete(resource);
  }

  // 文件操作不會推進導入版本。重讀後只允許查核同一來源事件，不重送撤回或索引請求。
  async checkSource(token) {
    const { route, version, data, pending, canCheckSource } = this.#state;
    const resource = this.resourceKey();
    check(token === this.#serial && canCheckSource && sourceAttempt(pending) && pending.unknown &&
      this.#pending.get(resource) === pending && route.group === 'onboarding', 'STALE_FORM');
    const { api, context } = this.#session;
    const body = replayBody(pending.body, data);
    check(body && storeChangeAllowed(route.group, data, 'onboard', body), 'STALE_FORM');
    const current = ++this.#serial;
    this.#state = { route, data, version, phase: 'SUBMITTING', actions: [], pending };
    try {
      const receipt = await api.command(context, copy(route), { action: 'onboard', body, version, key: crypto.randomUUID() },
        undefined, () => current === this.#serial && this.#pending.get(resource) === pending);
      if (current !== this.#serial || this.#pending.get(resource) !== pending) return;
      const { index_state: state, status } = receipt.source;
      const withdrawn = ['WITHDRAW_PENDING', 'DELETED'].includes(state);
      // 沒有可重播事件時可再對帳，但無法據此判定先前的撤回已生效。
      if (withdrawn || (pending.body.action !== 'WITHDRAW_SOURCE' && (state === 'INDEXED' || status === 'NOT_ELIGIBLE'))) {
        this.#pending.delete(resource);
      }
      ++this.#serial;
      this.#state = { route, phase: 'RECEIVED', receipt, actions: [] };
      return this.#serial;
    } catch (error) {
      if (current !== this.#serial && !(context === this.#session?.context && sessionError(error))) return;
      this.#fail(error);
    }
  }

  // 補送及查核回覆已帶有原操作版本。後續 GET 追上這一版前，不能再用舊失敗紀錄補送。
  #acceptReceipt(resource, pending, receipt) {
    if (['reconcile', 'resend'].includes(pending.action)) {
      this.#pending.set(resource, { ...pending, unknown: true, acceptedRevision: receipt.revision });
    } else this.#pending.delete(resource);
  }

  // 真人決定再送結果不明的轉接、個人註記或併入 Work。鍵與內容都取自原請求。只有成功才解除：
  // 被拒可能正是因為原請求已經成立，因此任何失敗都維持結果不明，由呼叫端以原鍵查核。
  async resend(token) {
    const { route, data, version, pending, canRetry } = this.#state;
    const notification = route?.group === 'notifications' && pending &&
      canMarkNotification(data, pending.action, pending.body);
    const traveler = route?.group === 'travelerWork' && ((pending?.action === 'human' &&
      version === pending.body.expected_epoch) || (pending?.action === 'reopen' && canReopen(data?.complaint, pending.body)) ||
      (travelerMessageAction(pending?.action) && object(pending.body) && Object.keys(pending.body).length > 0 &&
        travelerMessageAllowed(data?.contact, pending.action, pending.body)));
    const complaint = route?.group === 'work' && canHandleComplaint(data, pending?.action, pending.body);
    const takeover = route?.group === 'work' && pending?.action === 'take-over' &&
      text(pending.body.reason) && pending.body.expected_lease?.thread_id && data?.work_id === route.id &&
      this.#session.context.capabilities.includes('workbench:write');
    check(token === this.#serial && data && pending?.unknown && !sourceAttempt(pending) &&
      this.#pending.get(this.resourceKey()) === pending &&
      (pending.action === 'transfer' || (canRetry && (takeover || notification || traveler || complaint ||
        ((storeChange(route.group, pending.action) || (route.group === 'onboarding' && pending.action === 'onboard')) &&
          storeChangeAllowed(route.group, data, pending.action, pending.body))))), 'STALE_FORM');
    const { api, context } = this.#session;
    const { action, key, body } = pending;
    const resource = this.resourceKey();
    const current = ++this.#serial;
    this.#state = { route, data, version, phase: 'SUBMITTING', actions: [], pending: { action, key, body } };
    try {
      const receipt = copy(await api.command(context, copy(route), { action, body, version, key }));
      check(object(receipt), 'INVALID_RESPONSE');
      if (context === this.#session?.context && this.#pending.get(resource) === pending) {
        this.#acceptReceipt(resource, pending, receipt);
      }
      if (current !== this.#serial) return;
      if (action === 'plan') this.#retainPlanDrafts(data, body.option_id);
      ++this.#serial;
      this.#state = { route, phase: 'RECEIVED', receipt, actions: [] };
      return this.#serial;
    } catch (error) {
      if (current !== this.#serial && !(context === this.#session?.context && sessionError(error))) return;
      this.#fail(error);
      if (this.#session) Object.assign(this.#state, { phase: 'CHECK_ORIGINAL', pending });
    }
  }

  // 讓沒有經過 Interaction 自己路由的外部唯讀查核呼叫（lease-evidence／transfer-evidence，
  // 見 thread-workbench.mjs）在拿到 401／403（SESSION_INVALID／SCOPE_DENIED）時，能走同一套
  // 既有的身分終止轉換，清空工作階段與受限內容，僅留原操作的查核識別。
  // 回傳是否已經處理；其餘錯誤（逾時、5xx、網路）不屬於身分終止，回傳 false，由呼叫端自行
  // 決定要不要維持查核中並允許重試——不是每個外部查核失敗都要終止整個登入。
  invalidateOn(error) {
    if (!this.#session || !sessionError(error)) return false;
    this.#fail(error);
    return true;
  }

  async #load(route, focus) {
    // 離開送出中的續辦頁，即使沒有切店也要以原鍵查核。晚到回應不能清除新頁的待查操作。
    if (this.#state.phase === 'SUBMITTING' && this.#state.route.group === 'work' && isWorkLease(this.#state.pending?.action)) {
      const resource = this.resourceKey();
      const pending = this.#pending.get(resource);
      if (pending) this.#pending.set(resource, { ...pending, unknown: true });
    }
    const token = ++this.#serial;
    const { api, context } = this.#session;
    this.#approval = undefined;
    // 交辦已受理後，清單可能還沒跟上。只在同店報表頁保留收據，查到原工作後下次讀取即清除。
    const priorState = this.#state;
    const refreshReport = priorState.route?.group === 'metrics' && route.group === 'metrics';
    const receipt = refreshReport &&
      priorState.receipt && !priorState.data?.improvements.some(row => row.work_id === priorState.receipt.work_id)
      ? priorState.receipt : undefined;
    this.#state = { phase: 'LOADING', route, actions: [] };
    if (receipt) this.#state.receipt = receipt;
    try {
      const result = copy(await api.read(context, copy(route)));
      if (token !== this.#serial) return;
      // 深連結只解析一次。後續重查、補件及逾時保護都沿用同一工作的狀態與鍵。
      if (route.group === 'link') {
        check(result.data?.work_id === route.id, 'INVALID_RESPONSE');
        route = { group: 'work', id: route.id, source: route.query?.source };
      }
      const view = projection(route.group, result, context);
      if (result.confirmation) this.#approval = result.confirmation;
      this.#state = { route, focus, ...view };
      if (route.group === 'metrics') {
        this.#retainPlanDrafts(view.actions.includes('plan') && view.data);
        if (receipt) {
          this.#state.receipt = receipt;
          // 保留同版方案的草稿，待清單查到原工作才能再交辦。
          if (!view.data.improvements.some(row => row.work_id === receipt.work_id)) view.data.can_plan = false;
        }
      }
      if (route.group === 'travelerWork' && view.data?.refund_preview) {
        // 同意途中失聯只讀回原行程。尚未查明前，禁止再取得同一試算的確認憑證。
        const preview = view.data.refund_preview;
        const key = this.resourceKey({ group: 'traveler', id: preview.id, query: { purpose: 'refund' } });
        if (this.#pending.has(key)) {
          if (preview.consent_status === 'ACCEPTED') this.#pending.delete(key);
          else this.#state.awaitingRefund = true;
        }
      }
      const resource = this.resourceKey();
      // 總覽和交代表單都會讀回本店完整的可交代案件。案件失效時一併清除綁定該案的各份草稿。
      if (route.group === 'home' && (route.draftId || Array.isArray(view.data?.available_cases))) {
        const cases = new Set(view.data?.available_cases?.map(c => c.case_id));
        for (const [key, draft] of this.#drafts) {
          if (draft.resource !== resource || draft.action !== 'propose') continue;
          const id = draft.fields.case ?? draft.fields.case_id;
          if (!view.actions.includes('propose') || (id && !cases.has(id))) this.#drafts.delete(key);
        }
      }
      let pending = this.#pending.get(resource);
      if (pending?.unknown) {
        if (route.group === 'support' && pending.acceptedRevision !== undefined) {
          check(view.data?.revision >= pending.acceptedRevision, 'STALE_TASK');
          this.#pending.delete(resource);
          return;
        }
        if (route.group === 'workspace' && pending.action === 'verify' &&
            context.subject_kind === 'TRAVELER' && context.capabilities.includes('traveler:work:read')) {
          this.#pending.delete(resource);
          return;
        }
        if (route.group === 'traveler' && pending.action === 'accept' && view.data?.booking &&
            (view.data.booking.consent_status !== 'PENDING' || view.data.quote !== pending.body.quote ||
              view.version !== pending.version)) {
          this.#pending.delete(resource);
          return;
        }
        if (route.group === 'travelerWork' && pending.action === 'human') {
          // 版本推進後舊請求已不能再改變租約。頁面只陳述目前狀態，不推論由哪次要求造成。
          if (view.version > pending.body.expected_epoch) {
            this.#pending.delete(resource);
            return;
          }
          this.#state.canRetry = view.version === pending.body.expected_epoch && view.actions.includes('human');
        }
        if (route.group === 'travelerWork' && travelerMessageAction(pending.action)) {
          if (view.data?.contact?.events?.some(e => e.event_id === pending.key) ||
              view.data?.contact?.receipts?.some(r => r.event_id === pending.key)) {
            this.#pending.delete(resource);
            return;
          }
          const hasBody = object(pending.body) && Object.keys(pending.body).length > 0;
          this.#state.canRetry = Boolean(hasBody && view.actions.includes(pending.action) &&
            travelerMessageAllowed(view.data?.contact, pending.action, pending.body));
          this.#state.canDismissPending = !hasBody && Array.isArray(view.data?.contact?.events);
        }
        if ((route.group === 'travelerWork' && pending.action === 'reopen') ||
            (route.group === 'work' && complaintAction(pending.action))) {
          const traveler = route.group === 'travelerWork';
          const complaint = traveler ? view.data?.complaint : view.data?.complaints?.[0];
          if (complaint?.id === pending.body.complaint_id && complaint.revision > pending.body.expected_revision) {
            this.#pending.delete(resource);
            return;
          }
          this.#state.canRetry = Boolean(view.actions.includes(pending.action) && (traveler ?
            canReopen(complaint, pending.body) : canHandleComplaint(view.data, pending.action, pending.body)));
        }
        // 工作狀態本身不證明租約續辦成立。只由工作台按原識別查核，再解除該鍵。
        if (route.group === 'work' && isWorkLease(pending.action)) {
          this.#state.actions = [];
          this.#state.pending = pending;
          return;
        }
        if (route.group === 'notifications') {
          // 無寫權或暫時查不到通知，不能據此判定原註記已成立。只有版本、狀態或期限已改變才解除。
          const note = view.data?.items?.find(n => n.notification_id === pending.body.notification_id);
          const attention = note?.attention;
          if (attention && (attention.version !== pending.body.if_match_version || attention.state === 'READ' ||
              (pending.action === 'snooze' && (attention.state === 'SNOOZED' || Date.parse(note.due_at) <= Date.now())))) {
            this.#pending.delete(resource);
            return;
          }
          this.#state.canRetry = view.actions.includes(pending.action) && canMarkNotification(view.data, pending.action, pending.body);
        }
        if (storeChange(route.group, pending.action) || (route.group === 'onboarding' && pending.action === 'onboard')) {
          if (route.group === 'onboarding') {
            if (sourceAttempt(pending)) {
              // 唯讀或暫時不可用時保留待查。能寫入時，依原導入版次與原文件修訂判定能否重播。
              if (view.phase === 'UNAVAILABLE' || !view.actions.includes('onboard')) return;
              const replay = replayBody(pending.body, view.data);
              if (!replay || !storeChangeAllowed(route.group, view.data, 'onboard', replay)) {
                this.#pending.delete(resource);
                this.#state.previousChange = true;
                return;
              }
              this.#state.canCheckSource = true;
              this.#state.pending = pending;
              this.#state.actions = [];
              return;
            }
            if (view.phase !== 'UNAVAILABLE' && Number.isSafeInteger(view.data?.revision) &&
                !storeChangeAllowed(route.group, view.data, pending.action, pending.body)) {
              this.#pending.delete(resource);
              this.#state.previousChange = true;
              return;
            }
            this.#state.canRetry = view.phase !== 'UNAVAILABLE' && view.actions.includes(pending.action) &&
              storeChangeAllowed(route.group, view.data, pending.action, pending.body);
          } else {
            if ((route.group === 'rules' && ['preview', 'save'].includes(pending.action)) ||
                !storeChangeAllowed(route.group, view.data, pending.action, pending.body)) {
              this.#pending.delete(resource);
              this.#state.previousChange = true;
              return;
            }
            this.#state.canRetry = view.actions.includes(pending.action);
          }
        }
        // 補件已齊或同一工作已有決定時，下一步是由商家主動核對，不能重送原補件或建立第二份決定。
        if (route.group === 'work' && ['SERVICE_REVISION', 'IMPROVEMENT'].includes(view.data?.work_type) &&
            view.actions.includes('request-decision') && (pending.action === 'input' ||
              (pending.action === 'request-decision' && view.data.status === 'WAITING_DECISION'))) {
          this.#pending.delete(resource);
          return;
        }
        const outcome = result.resolved_key === pending.key ? 'RESOLVED' :
          route.group === 'thread' ? threadReconciliation(pending, result.data) :
          route.group === 'work' ? workReconciliation(pending, result.data) :
          route.group === 'decision' ? decisionReconciliation(result.data) : undefined;
        if (outcome === 'RESOLVED') {
          this.#pending.delete(resource);
          // 確定生效（強證據）：未來重送同一份內容是全新的意圖，不能沿用這把已經解決的鍵——
          // 見 #lastAttempt 宣告處的說明，CLEARED（弱證據、可能晚到）才需要保留。
          this.#lastAttempt.delete(JSON.stringify([resource, pending.action, pending.body]));
          return;
        }
        const { settled, pending: next } = confirmWeak(pending, outcome);
        if (settled === 'RESOLVED' || settled === 'CLEARED') {
          this.#pending.delete(resource);
          if (route.group === 'decision' && settled === 'CLEARED') this.#state.decisionNotFound = true;
          // 弱證據（claim／release）的 RESOLVED 刻意不淘汰鍵：body 帶的 expected_epoch 一旦真的
          // 生效就會往前推進，同一個 expected_epoch 之後只可能是同一次嘗試的字面重送，不是真人
          // 有意識選擇再做一次同樣的操作——繼續沿用鍵，讓伺服器既有的鍵去重擋下，不產生第二筆
          // 租約事件。只有 reply 的強證據 RESOLVED（見上面的分支）才代表真人確認後選擇再送一次
          // 一模一樣的文字也是全新意圖，才需要淘汰。
          return;
        }
        pending = next;
        this.#pending.set(resource, pending);
      }
      if (pending) {
        if (route.group === 'traveler') this.#approval = undefined;
        this.#state.actions = pending.unknown ? view.actions.filter(a => mayRecheck(pending, a)) : [];
        this.#state.pending = pending;
      }
    } catch (error) {
      if (token === this.#serial || (context === this.#session?.context && sessionError(error))) {
        this.#fail(error);
        if (receipt && this.#state.phase === 'ERROR') this.#state.receipt = receipt;
        if (refreshReport && this.#state.phase === 'ERROR') {
          const previous = priorState.data ?? priorState.lastReport;
          if (previous) {
            const { start, end, timezone, as_of } = previous;
            this.#state.lastReport = { start, end, timezone, as_of };
          }
        }
      }
    }
  }

  // 原操作與草稿歸屬由登入者和資源決定。每次登入或切店換發的快照只用於請求與切店核對。
  resourceKey(route = this.#state.route) {
    if (!this.#session || !route) return undefined;
    const scope = [this.#session.identity, route.group, route.id];
    if (route.group === 'traveler') scope.push(route.query?.purpose ?? 'booking');
    if (route.group === 'onboarding') scope.push(route.query?.channel ?? 'DIRECT');
    if (route.group === 'support') scope.push(route.query?.task_id, route.workId, route.operation);
    return JSON.stringify(scope);
  }

  // 只比對本分頁產生的資源鍵，供控制器與工作台清理同一身分的記憶。
  ownsResource(key) {
    return !!this.#session && JSON.parse(key)[0] === this.#session.identity;
  }

  #draftKey(action) {
    check(this.#session && this.#state.route && Object.hasOwn(groups[this.#state.route.group], action), 'INVALID_DRAFT');
    const { route, version, data } = this.#state;
    const binding = action === 'submit' ? [data.id, data.revision, data.payload_hash] : version;
    return JSON.stringify([this.resourceKey(), action, route.draftId, binding]);
  }

  // 同一頁可比較多個方案，只清除已交辦、換版或不再有權交辦的目標。
  #retainPlanDrafts(data, submitted) {
    const key = this.#draftKey('plan');
    const draft = this.#drafts.get(key);
    if (!draft) return;
    const goals = data && draft.fields.goals?.filter(goal => goal.option_id !== submitted &&
      storeChangeAllowed('metrics', data, 'plan', goal));
    if (goals?.length) this.#drafts.set(key, { ...draft, submitted: false, fields: { goals } });
    else this.#drafts.delete(key);
  }

  edit(token, action, fields) {
    check(token === this.#serial && this.#state.actions.includes(action) && action !== 'inspect' && object(fields), 'STALE_FORM');
    this.#drafts.set(this.#draftKey(action), { resource: this.resourceKey(), action, fields: copy(fields) });
  }

  draft(action) {
    check(this.#state.actions.includes(action), 'STALE_FORM');
    return copy(this.#drafts.get(this.#draftKey(action))?.fields);
  }

  // submit 和 resend 成功時回傳結果畫面的 token，讓後續導覽只接續自己的回應。
  async submit(token, action, fields = this.draft(action)) {
    const { route, actions, version, data } = this.#state;
    check(token === this.#serial && actions.includes(action), 'STALE_FORM');
    const body = copy(fields);
    validate(route.group, action, body);
    if (complaintAction(action)) check(canHandleComplaint(data, action, body), 'STALE_FORM');
    if (route.group === 'travelerWork') check(action === 'reopen' ? canReopen(data.complaint, body) :
      travelerMessageAction(action) ? travelerMessageAllowed(data?.contact, action, body) :
        version === body.expected_epoch, 'STALE_FORM');
    if (route.group === 'notifications') check(canMarkNotification(data, action, body), 'STALE_FORM');
    if (storeChange(route.group, action)) {
      check(storeChangeAllowed(route.group, data, action, body), 'STALE_FORM');
    }
    if (action === 'observe') {
      const row = data.improvements.find(item => item.id === body.proposal_id);
      check(data.can_track && body.work_id === route.id && trackable(row) && row.revision === body.expected_revision &&
        (row.observation.plan.sequence ?? 0) === body.sequence &&
        (body.control === 'STOP' || reportPeriod({ start: row.observation.plan.end, end: body.end })),
      'STALE_OBSERVATION');
    }
    if (action === 'schedule') {
      const task = data.publication_tasks?.find(t => t.task_id === body.task_id);
      check(scheduleCommands(task).includes(body.command) && task.schedule.control === body.expected_control &&
        task.schedule.sequence === body.expected_sequence && (body.command !== 'REPORT_MANUAL' ||
          task.schedule.manual.version === body.if_match_version), 'STALE_SCHEDULE');
    }
    if (action === 'onboard') {
      check(String(body.expected_revision) === version && body.channel === (route.query?.channel ?? 'DIRECT') &&
        storeChangeAllowed(route.group, data, action, body), 'STALE_FORM');
    }
    if (action === 'propose') {
      check(data.available_cases?.some(c => c.case_id === body.case_id), 'case_id');
      check(Date.parse(body.due_at) > Date.now(), 'due_at');
    }
    if (action === 'request-decision') {
      check(Date.parse(body.expires_at) > Date.now(), 'EXPIRED_DECISION');
      if (data.status === 'WAITING_DECISION') {
        const card = data.decision_card;
        check(card && body.expires_at === card.expires_at, 'STALE_DECISION');
        Object.assign(body, { decision_id: card.decision_id, if_match_revision: card.revision,
          if_match_payload_hash: card.payload_hash });
      }
    }
    if (action === 'consent' || action === 'accept') {
      check(body.quote === data.quote, 'STALE_QUOTE');
      if (data.booking) check(currentQuote(data.booking), 'EXPIRED_QUOTE');
      if (data.expires_at) check(Date.parse(data.expires_at) > Date.now(), 'EXPIRED_QUOTE');
    }
    if (action === 'choose' || action === 'submit') {
      const decision = action === 'submit' ? this.#approval?.decision : data;
      check(decision?.options.some(o => o.option_id === (action === 'choose' ? body.option_id : body.selected_option_id)), 'INVALID_OPTION');
      if (decision.expires_at) check(Date.parse(decision.expires_at) > Date.now(), 'EXPIRED_DECISION');
    }
    const { api, context } = this.#session;
    const resource = this.resourceKey();
    const previous = this.#pending.get(resource);
    check(!previous || (previous.unknown && mayRecheck(previous, action)), 'CHECK_ORIGINAL');
    const draft = this.#draftKey(action);
    // 重送同一個 thread 動作、同一份內容時沿用上一次用過的 Idempotency-Key（見 #lastAttempt
    // 宣告處的說明），讓伺服器既有的鍵去重擋下任何可能的重複效果；動作或內容一變就是新的
    // 意圖，換發新鍵。鍵依 (resource, action, body) 存放，不是只記「最近一次」——插入另一種
    // 動作、或插入同一動作但不同內容的另一次送出，都不會蓋掉這份內容自己的記憶。transfer 除外。
    const attemptKey = JSON.stringify([resource, action, body]);
    const reusable = route.group === 'thread' && action !== 'transfer';
    const remembered = reusable ? this.#lastAttempt.get(attemptKey) : undefined;
    const key = remembered ? remembered.key : crypto.randomUUID();
    const command = { action, body, version, key };
    if (reusable) this.#lastAttempt.set(attemptKey, { key, resource });
    // 一次性支援票只隨這次請求送出，不進入畫面狀態或可重送內容。
    const pending = { action, key: command.key, body: action === 'inspect' ? {} : body };
    if (sourceAttempt(pending)) pending.body = sourceTarget(body);
    if (route.group === 'traveler' && action === 'accept') pending.version = version;
    const edited = this.#drafts.get(draft);
    if (edited) edited.submitted = true;
    this.#pending.set(resource, pending);
    const current = ++this.#serial;
    this.#state = { route, data, version, phase: 'SUBMITTING', actions: [], pending };
    try {
      const receipt = copy(await api.command(context, copy(route), command, this.#approval,
        () => current === this.#serial && this.#pending.get(resource) === pending));
      check(object(receipt), 'INVALID_RESPONSE');
      if (this.#pending.get(resource) !== pending) return;
      if (previous && !(action === 'verify' && previous.action === 'verify')) this.#pending.set(resource, previous);
      else if (route.group === 'work' && data.work_id === route.id && ['schedule', 'stop', 'observe'].includes(action)) {
        // 一律查回原工作。若緊接的讀取仍是舊版，不能再用它發起同一項異動。
        this.#pending.set(resource, { ...pending, unknown: true });
      } else this.#acceptReceipt(resource, pending, receipt);
      // 這次送出直接成功、完全沒有經過 CHECK_ORIGINAL——確定發生過，淘汰這把鍵（見 #lastAttempt
      // 宣告處的說明），下一次送出同樣內容是全新的意圖。
      this.#lastAttempt.delete(attemptKey);
      if (current !== this.#serial) return;
      if (route.group === 'rules' && action === 'preview') {
        const row = receipt.row;
        const shown = data.rules.find(item => item.rule === body.rule);
        check(row?.status === 'PENDING' && row.actions.includes('preview') &&
          JSON.stringify(row) === JSON.stringify(shown) && Date.parse(row.conditions.expires_at) > Date.now(),
        'STALE_RULE');
        this.#approval = { nonce: receipt.nonce, rule: row.rule, version: row.version,
          revision: row.revision, payload_hash: row.payload_hash };
        this.#state = { route, data: { ...data, preview: row.rule,
          overlapping_rules: receipt.overlapping_rules ?? [] }, phase: 'READY', actions: ['save'] };
      } else if (action === 'request-decision') {
        const { decision: d, work, approval_nonce_id: nonce } = receipt;
        const sameWork = ref => ref?.id === route.id && ref.tenant_id === context.tenant_id;
        const ref = work?.waiting_decision?.decision_ref;
        const payload = d?.display_payload;
        const improvement = data.work_type === 'IMPROVEMENT';
        check(text(nonce) && text(d?.id) && d.tenant_id === context.tenant_id &&
          (!body.decision_id || (d.id === body.decision_id && d.revision === body.if_match_revision &&
            d.payload_hash === body.if_match_payload_hash)) &&
          sameWork(work) && work.status === 'WAITING_DECISION' && ref?.tenant_id === context.tenant_id && ref.id === d.id &&
          sameWork(d.work_id) && sameWork(payload?.work_id) && d.status === 'PENDING' &&
          Number.isSafeInteger(d.revision) && d.revision > 0 && text(d.payload_hash) &&
          Date.parse(d.expires_at) === Date.parse(body.expires_at),
          'INVALID_DECISION');
        if (improvement) {
          check(data.can_review_improvement && body.decision_id && improvementDecision(context, data, d) &&
            JSON.stringify(payload) === JSON.stringify(data.decision_card.display_payload) &&
            JSON.stringify(d.options) === JSON.stringify(data.decision_card.options), 'INVALID_DECISION');
        } else {
          check(d.decision_type === 'SERVICE_REVISION_APPROVAL' && list(payload.channels) &&
            text(payload.price?.currency) && text(payload.price.currency_scale_ref) && text(payload.price.amount_minor_units) &&
            (payload.asset_waived === true ? !payload.asset_ref : text(payload.asset_ref) && payload.rights_confirmed === true),
          'INVALID_DECISION');
        }
        const info = decisionInfo({ ...d, reason: payload.customer_impact,
          evidence_summary: improvement ? payload.content_diff.description : payload.content });
        this.#approval = { decision: d, nonce };
        this.#state = { route, data: info, version: d.revision, phase: 'READY', actions: ['submit'] };
      } else {
        this.#approval = undefined;
        this.#state = { route, phase: 'RECEIVED', receipt, actions: [] };
      }
      ++this.#serial;
      if (action === 'plan') this.#retainPlanDrafts(data, body.option_id);
      else this.#drafts.delete(draft);
      return this.#serial;
    } catch (error) {
      if (current !== this.#serial && this.#pending.get(resource) !== pending) {
        if (error[DOCUMENT_NOT_SUBMITTED] && this.#pending.get(resource)?.key === key) {
          this.#pending.delete(resource);
        }
        if (context === this.#session?.context && sessionError(error)) this.#fail(error);
        return;
      }
      const unknown = !error[DOCUMENT_NOT_SUBMITTED] &&
        (!error.status || error.status >= 500 || error.status === 408);
      if (edited && !unknown) edited.submitted = false;
      if (previous && !(action === 'verify' && previous.action === 'verify')) this.#pending.set(resource, previous);
      else if (unknown) this.#pending.set(resource, { ...pending, unknown: true });
      else this.#pending.delete(resource);
      if (current !== this.#serial && !(context === this.#session?.context && sessionError(error))) return;
      this.#fail(error);
      if (unknown && this.#session) Object.assign(this.#state, { phase: 'CHECK_ORIGINAL', pending });
    }
  }
}
