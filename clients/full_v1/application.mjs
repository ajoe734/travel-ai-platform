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
            if (group === 'aftercare') actions.push('complain');
            if (group === 'voice') actions.push(data.voice.at(-1)?.status === 'ACTIVE' ? 'end' : 'call');
          }
          return { data, actions, version: String(data.revision), view_state: data.view_state };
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
      const list = ['partner', 'home', 'works', 'search', 'notifications'].includes(group);
      if (list) check(Array.isArray(data.items), 'INVALID_RESPONSE');
      return { data, actions, view_state: data.view_state ?? (list && !data.items.length ? 'EMPTY' : 'READY') };
    },
    async command(context, route, command, approval) {
      const { action, body, key } = command;
      const domain = domains[route.group];
      if (route.group !== 'traveler') requireAccess(context, 'MERCHANT_USER', 'workbench:write');
      if (domain) return domain.command(route, command);
      const headers = { 'Idempotency-Key': key };
      if (['quote', 'voice', 'conversation', 'aftercare'].includes(route.group) &&
          ['inquire', 'book', 'text', 'call', 'end', 'complain'].includes(action)) {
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
