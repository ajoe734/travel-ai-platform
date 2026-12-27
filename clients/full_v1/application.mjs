import { check, object, text } from './forms.mjs';

const segment = value => {
  check(text(value) && !['.', '..'].includes(value) && !/[/?#\\]/.test(value), 'id');
  return encodeURIComponent(value);
};

function requireAccess(context, kind, capability) {
  if (context.subject_kind !== kind || !context.capabilities.includes(capability)) {
    throw { status: 403, code: 'SCOPE_DENIED' };
  }
}

// 訂位以工作、退款以試算識別，兩者都是既有的確認入口。
const decisionPath = ({ id, query }) => (query?.purpose === 'refund' ? 'refunds/' : 'bookings/') + segment(id) + '/';

// 只有這種會話能成為轉接目標，與 services/application/threads.py 的 transfer 相同。
export const transferable = sessions => (sessions || []).filter(s => s.raw_status === 'ACTIVE' && s.channel_type === 'VOICE');

// 目前狀態與登入者可以提出的 Thread 操作，對照 services/conversations/ownership.py 的 transition_lease()
// 與 threads.py 的 reply、transfer。畫面與送出都只看這份清單。這裡只避免提出必然被拒的操作，是否成立仍由
// 伺服器判定。租約到期、停用、結束或不存在時 lease_active 為 false。轉接不需要租約，因此只看會話狀態。
export function threadActions(context, data) {
  if (!context.capabilities.includes('workbench:write')) return [];
  const { state, owner, lease_active } = data.header.ownership ?? {};
  const mine = text(context.actor_id) && owner?.id === context.actor_id;
  const actions = [];
  if (lease_active && ['HUMAN_REQUESTED', 'HUMAN_QUEUED'].includes(state) && !mine) actions.push('claim');
  if (lease_active && state === 'HUMAN_ACTIVE' && mine) actions.push('release', 'reply');
  if (transferable(data.sessions).length) actions.push('transfer');
  return actions;
}

// fetchSession 必須固定在一次已驗證登入與店家。未接通的領域只能經由注入的 adapter。
export function application(fetchSession, domains = {}) {
  async function request(path, body, headers = {}) {
    const response = await fetchSession('/v1/' + path, body === undefined ?
      { method: 'GET', cache: 'no-store' } : {
        method: 'POST', headers: { 'Content-Type': 'application/json', ...headers },
        body: JSON.stringify(body),
      });
    if (!response.ok) {
      const problem = await response.json().catch(() => ({}));
      throw { ...problem, status: response.status };
    }
    const result = await response.json();
    check(object(result), 'INVALID_RESPONSE');
    return result;
  }

  return {
    context: () => request('context'),
    async read(context, route) {
      const { group, id, query = {} } = route;
      if (group === 'workspace') return { data: context, actions: [] };
      if (['traveler', 'travelerWork'].includes(group)) {
        requireAccess(context, 'TRAVELER', 'traveler:work:read');
      } else if (group === 'partner') {
        requireAccess(context, 'PARTNER', 'partner:workbench:read');
        requireAccess(context, 'PARTNER', 'workbench:read');
      } else requireAccess(context, 'MERCHANT_USER', 'workbench:read');

      const domain = domains[group];
      if (domain) {
        const result = await domain.read(route);
        if (result.actions?.length) check(text(result.version), 'MISSING_VERSION');
        return result;
      }
      const canWrite = context.capabilities.includes('workbench:write');
      const page = new URLSearchParams(query);
      let data, actions = [];
      switch (group) {
        case 'decisions':
          check(!page.size, 'UNSUPPORTED_FILTER');
          data = await request('decisions');
          break;
        // 商家決定。原因、證據摘要、影響與選項都由伺服器取自批准綁定的內容，這裡不另外組字。
        // 已處理、過期或內容已變更時仍有內容，但沒有可送出的操作。
        case 'decision': {
          requireAccess(context, 'MERCHANT_USER', 'workbench:write');
          const { nonce, ...card } = await request(decisionPath(route) + 'challenge', {});
          check((query.purpose === 'refund' ? card.id : card.work_id) === id && text(card.id) && text(card.status) &&
            text(card.payload_hash) && Number.isSafeInteger(card.revision) && text(card.reason) &&
            text(card.evidence_summary) && text(card.impact) && text(card.amount) && text(card.currency) &&
            (query.purpose !== 'refund' || text(card.discretionary)) &&
            Number.isFinite(Date.parse(card.expires_at)), 'INVALID_DECISION');
          const open = card.status === 'PENDING' && card.can_decide === true;
          check(!open || text(nonce), 'INVALID_DECISION');
          return { data: card, actions: open ? ['choose'] : [], version: card.payload_hash,
            confirmation: open ? { nonce, id: card.id, revision: card.revision, payload_hash: card.payload_hash } : undefined };
        }
        case 'traveler': {
          if (query.purpose === 'refund') {
            requireAccess(context, 'TRAVELER', 'traveler:refund:confirm');
            const { nonce, ...binding } = await request('refunds/' + segment(id) + '/challenge', {});
            check(binding.id === id && text(nonce) && text(binding.payload_hash) && text(binding.order_id) &&
              Number.isSafeInteger(binding.revision) && Number.isSafeInteger(binding.amount) && binding.amount > 0 &&
              text(binding.currency) && Number.isFinite(Date.parse(binding.expires_at)), 'INVALID_PREVIEW');
            return { data: { ...binding, quote: id, purpose: '原付款途徑全額退款' }, actions: ['accept'],
              version: binding.payload_hash, confirmation: { nonce, id, revision: binding.revision,
                payload_hash: binding.payload_hash } };
          }
          requireAccess(context, 'TRAVELER', 'traveler:booking:confirm');
          const challenge = await request('bookings/' + segment(id) + '/challenge', {});
          check(challenge.work_id === id && text(challenge.id) && text(challenge.nonce) &&
            text(challenge.payload_hash) && text(challenge.quote_id) && object(challenge.quote) &&
            Number.isSafeInteger(challenge.revision) && Number.isFinite(Date.parse(challenge.expires_at)),
            'INVALID_DECISION');
          const { nonce, ...binding } = challenge;
          const quote = binding.quote;
          data = { ...binding, quote: binding.quote_id, terms: quote,
            reason: quote.kind + ' · ' + quote.party_size + ' 人',
            evidence_summary: quote.total_amount_minor_units + ' ' + quote.currency + '（最小單位）' };
          return { data, actions: ['accept'], version: binding.payload_hash,
            confirmation: { nonce, id: binding.id, revision: binding.revision, payload_hash: binding.payload_hash } };
        }
        case 'support':
        case 'metrics':
          check(!page.size, 'UNSUPPORTED_FILTER');
          data = await request(group);
          break;
        case 'quote':
        case 'package':
        case 'conversation':
        case 'voice':
        case 'aftercare':
        case 'outcomes':
        case 'plan':
          data = await request('journeys/' + segment(id) + '/trace');
          check(data.work_id === id && text(data.case_id) && text(data.work_status), 'INVALID_RESPONSE');
          if (group === 'voice') {
            data.status_text = data.voice.at(-1)?.status ?? '尚無語音工作階段';
            data.requirement_text = data.objective;
            data.result_text = data.view_state === 'PARTIAL' ? '仍有待確認項目' : data.work_status;
          }
          if (canWrite && data.synthetic_intake && group === 'quote') actions = ['inquire', 'book'];
          if (canWrite && ['voice', 'conversation'].includes(group)) actions = ['take-over', 'return-to-ai'];
          if (canWrite && data.synthetic_intake) {
            if (group === 'conversation') actions.push('text');
            if (group === 'aftercare') actions.push('complain', 'refund');
            if (group === 'voice') actions.push(data.voice.at(-1)?.status === 'ACTIVE' ? 'end' : 'call');
          }
          return { data, actions, version: String(data.revision), view_state: data.view_state };
        case 'thread': {
          // FV1-INTERACTION-TIMELINE：受管入口禁止 query，見 specs/full_v1/application/README.md。
          check(!Object.keys(query).length, 'UNSUPPORTED_FILTER');
          data = await request('threads/' + segment(id) + '/timeline');
          check(data.header?.tenant_id === context.tenant_id, 'INVALID_RESPONSE');
          return { data, actions: threadActions(context, data), version: String(data.header.revision), view_state: data.view_state };
        }
        // 唯讀分支：伺服器既有 _READS（audio／citations／receipts）本卡才接線，用於分層錄音存取、
        // 引用與送達收據呈現；不重算授權，直接轉發同一受管入口的既有唯讀動作。
        case 'threadAudio':
        case 'threadCitations':
        case 'threadReceipts': {
          check(!Object.keys(query).length, 'UNSUPPORTED_FILTER');
          const action = { threadAudio: 'audio', threadCitations: 'citations', threadReceipts: 'receipts' }[group];
          data = await request('threads/' + segment(id) + '/' + action);
          return { data, actions: [], view_state: 'READY' };
        }
        case 'partner': data = await request('partner/workbench/query', query); break;
        case 'travelerWork': data = await request('traveler/works/' + segment(id)); break;
        case 'home':
        case 'works':
        case 'search':
          check(Object.keys(query).every(k => ['limit', 'cursor', 'q'].includes(k)), 'UNSUPPORTED_FILTER');
          if (group === 'search') check(text(query.q), 'q');
          data = await request((group === 'home' ? 'workbench/home' : group) + (page.size ? '?' + page : ''));
          if (group === 'home' && canWrite) actions = ['propose'];
          break;
        case 'link':
          check(Object.keys(query).every(k => ['source', 'expires_at'].includes(k)), 'query');
          data = await request('links/work/' + segment(id) + (page.size ? '?' + page : ''));
          check(data.work?.work_id === id, 'INVALID_RESPONSE');
          break;
        case 'notifications':
          data = await request('works/' + segment(id) + '/notifications');
          check(data.work_id === id, 'INVALID_RESPONSE');
          break;
        case 'work':
          data = await request('workbench/works/' + segment(id) + '/status');
          check(data.work_id === id && text(data.status), 'INVALID_RESPONSE');
          if (canWrite) actions = data.work_type === 'BOOKING' ? ['take-over', 'return-to-ai'] :
            ['input', 'request-decision', 'stop', 'take-over', 'return-to-ai'];
          break;
        case 'onboarding':
          if (context.capabilities.includes('journeys:offline')) {
            data = await request('onboarding?channel=' + segment(query.channel ?? 'DIRECT'));
            check(Number.isSafeInteger(data.revision), 'INVALID_RESPONSE');
            return { data, version: String(data.revision), actions: canWrite ? ['onboard'] : [] };
          }
          return { data: null, view_state: 'UNAVAILABLE', actions: canWrite ? ['onboard'] : [] };
        default: throw { code: 'CAPABILITY_UNAVAILABLE' };
      }
      const list = ['decisions', 'partner', 'home', 'works', 'search', 'notifications'].includes(group);
      if (list) check(Array.isArray(data.items), 'INVALID_RESPONSE');
      return { data, actions, view_state: data.view_state ?? (list && !data.items.length ? 'EMPTY' : 'READY') };
    },
    async command(context, route, command, approval) {
      const { action, body, key } = command;
      const domain = domains[route.group];
      if (route.group !== 'traveler') requireAccess(context, 'MERCHANT_USER', 'workbench:write');
      if (domain) return domain.command(route, command);
      // 唯讀核對動作（lease-evidence／transfer-evidence／takeover-evidence）不經過 Interaction.submit()，沒有
      // Idempotency-Key 可帶（本身不是會寫入或觸發操作的命令，不需要去重）；key 為 falsy 時
      // 不送出這個標頭，不送出字面 "undefined"。
      const headers = key ? { 'Idempotency-Key': key } : {};
      // claim／release／reply／transfer 都打同一個受管入口，session_id／expected_epoch 等欄位已由 forms.validate 核對。
      if (route.group === 'thread') return request('threads/' + segment(route.id) + '/' + action, body, headers);
      if (route.group === 'decision' && action === 'choose') {
        check(text(approval?.nonce) && approval.payload_hash === command.version, 'STALE_DECISION');
        const { nonce, ...binding } = approval;
        return request(decisionPath(route) + (route.query?.purpose === 'refund' ? 'decide' : 'approve'),
          { ...binding, option: body.option_id }, { ...headers, 'X-Approval-Nonce': nonce });
      }
      if (route.group === 'traveler' && action === 'accept') {
        if (route.query?.purpose === 'refund') {
          requireAccess(context, 'TRAVELER', 'traveler:refund:confirm');
          check(text(approval?.nonce) && approval.payload_hash === command.version && approval.id === route.id,
            'STALE_PREVIEW');
          const { nonce, ...binding } = approval;
          return request('refunds/' + segment(route.id) + '/confirm',
            { ...binding, option: 'accept' }, { ...headers, 'X-Approval-Nonce': nonce });
        }
        requireAccess(context, 'TRAVELER', 'traveler:booking:confirm');
        check(text(approval?.nonce) && approval.payload_hash === command.version, 'STALE_QUOTE');
        const { nonce, ...binding } = approval;
        return request('bookings/' + segment(route.id) + '/confirm',
          { ...binding, option: 'accept' }, { ...headers, 'X-Approval-Nonce': nonce });
      }
      if (['quote', 'voice', 'conversation', 'aftercare'].includes(route.group) &&
          ['inquire', 'book', 'text', 'call', 'end', 'complain', 'refund'].includes(action)) {
        return request('journeys/' + segment(route.id) + '/' + action, body, headers);
      }
      if (action === 'onboard') return request('onboarding/commands', body, headers);
      if (action === 'propose') return request('workbench/works', body, headers);
      if (action === 'submit') {
        const { decision, nonce } = approval;
        return request('workbench/decisions/' + segment(decision.id) + '/submit', {
          selected_option_id: body.selected_option_id,
          if_match_revision: decision.revision,
          if_match_payload_hash: decision.payload_hash,
        }, { ...headers, 'X-Approval-Nonce': nonce });
      }
      return request('workbench/works/' + segment(route.id) + '/' + action, body, headers);
    },
  };
}
