import assert from 'node:assert/strict';

// 以畫面實際欄位填入同一份商家資料，供 Node 與 WSGI 案例共用。
export function onboardingFixture() {
  return {
    revision: 3, scope: { tenant_id: 'A', merchant_id: 'A' }, channel: 'DIRECT', milestone: 'SCOPE',
    services: ['agency'], work: ['faq', 'booking'], answers: [], sources: [], questions_to_ask: [],
    operations: {}, verticals: {}, stale_verticals: {}, confirmations: {}, conflicts: {},
    responsibilities: {}, rehearsal_history: [],
    milestones: { SCOPE: { completed: ['faq', 'booking'], missing: [] } },
  };
}

export function fillProposal(x, proposal, localDue) {
  const { case_id, merchant_text, fields: f } = proposal;
  for (const [key, value] of Object.entries({
    case: case_id, due: localDue, merchant: merchant_text, name: f.name, amount: f.price.amount_minor_units,
    currency: f.price.currency, scale: f.price.currency_scale_ref, duration: f.duration_minutes,
    capacity: f.capacity, times: f.available_times, note: f.onsite_note,
  })) x.input('proposal-' + key, String(value));
  for (const channel of f.channels) {
    const el = x.doc.getElementById('proposal-' + channel);
    el.checked = true;
    x.input(el.id, el.value);
  }
}

// 只承認這次畫面真的畫出來的 id、data-act 與 data-item。
export function environment() {
  const elements = new Map();
  const handlers = new Map();
  const windowHandlers = new Map();
  const listen = (map, kind, fn) => {
    if (!map.has(kind)) map.set(kind, []);
    map.get(kind).push(fn);
  };
  let html = '';
  let renders = 0;
  const e = id => {
    if (!elements.has(id)) {
      elements.set(id, {
        id, value: '', textContent: '', innerHTML: '', focused: false,
        focus() { this.focused = true; },
        setAttribute(key, value) { this[key] = value; },
      });
    }
    return elements.get(id);
  };
  Object.defineProperty(e('threadApp'), 'innerHTML', { get: () => html, set(value) { html = value; ++renders; } });
  const doc = {
    hidden: false,
    defaultView: { addEventListener: (kind, fn) => listen(windowHandlers, kind, fn) },
    getElementById: id => id === 'threadApp' || html.includes(` id="${id}"`) ? e(id) : undefined,
    addEventListener: (kind, fn) => listen(handlers, kind, fn),
  };
  return {
    e, doc, renders: () => renders,
    emit(kind, event = {}) { for (const fn of handlers.get(kind) ?? []) fn(event); },
    emitWindow(kind, event = {}) { for (const fn of windowHandlers.get(kind) ?? []) fn(event); },
    input(id, value) {
      const target = doc.getElementById(id);
      assert.ok(target, `畫面上沒有 ${id}`);
      target.value = value;
      for (const fn of handlers.get('input') ?? []) fn({ target });
    },
    click(act, item) {
      assert.ok(html.includes(`data-act="${act}"${item ? ` data-item="${item}"` : ''}`), `畫面上沒有 ${act} ${item ?? ''}`);
      const click = handlers.get('click')?.at(-1);
      return click({ preventDefault() {}, target: { closest: () => ({ dataset: { act, item } }) } });
    },
  };
}
