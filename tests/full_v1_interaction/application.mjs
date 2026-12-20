import assert from 'node:assert/strict';
import { createInterface } from 'node:readline';
import { application } from '../../clients/full_v1/application.mjs';
import { Interaction } from '../../clients/full_v1/interaction.mjs';

const lines = createInterface({ input: process.stdin });
const iterator = lines[Symbol.asyncIterator]();
const receive = async () => JSON.parse((await iterator.next()).value);
const proposal = await receive();
const sent = [];
const api = token => application(async (path, options) => {
  sent.push({ path, ...options });
  console.log(JSON.stringify([token, path, options]));
  const [status, data] = await receive();
  return { status, ok: status < 400, json: async () => data };
});

try {
  const ui = new Interaction();
  await ui.connect(api('merchant'), 'staff');
  await ui.open({ group: 'home' });
  assert.equal(ui.state.phase, 'EMPTY');
  for (const fields of [{ capacity: 9 }, { content: '改寫' }, { channels: ['WEB', 'WEB'] },
    { price: { ...proposal.fields.price, amount_minor_units: 1.5 } }]) {
    await assert.rejects(ui.submit(ui.state.token, 'propose', {
      ...proposal, fields: { ...proposal.fields, ...fields },
    }));
  }
  assert.equal(sent.length, 2);
  await ui.submit(ui.state.token, 'propose', proposal);
  assert.equal(ui.state.receipt.status, 'WAITING_INPUT');
  const id = ui.state.receipt.id;
  for (const route of [{ group: 'works' }, { group: 'search', query: { q: '茶席' } }]) {
    await ui.open(route);
    assert.equal(ui.state.data.items[0].work_id, id);
  }
  await ui.open({ group: 'link', id, query: { source: 'notification' } });
  assert.equal(ui.state.data.work.status, 'WAITING_INPUT');
  await ui.open({ group: 'work', id });
  await assert.rejects(ui.submit(ui.state.token, 'input', { asset_waived: true, asset_ref: 'a' }));
  await ui.submit(ui.state.token, 'input', { asset_ref: 'tea', rights_confirmed: true });
  await ui.refresh();
  assert.deepEqual(ui.state.data.waiting_input.missing_fields, []);
  await ui.submit(ui.state.token, 'request-decision', { expires_at: '2099-01-01T00:00:00Z' });
  const { data, token } = ui.state;
  assert.equal(data.evidence_summary, proposal.merchant_text);
  assert.match(data.reason, /午後茶席/);
  assert.deepEqual(data.options.map(o => o.option_id), ['approve', 'defer']);
  await assert.rejects(ui.submit(token, 'submit', { selected_option_id: 'fake' }));
  await ui.submit(token, 'submit', { selected_option_id: 'approve', if_match_revision: 99 });
  assert.deepEqual(JSON.parse(sent.at(-1).body), { selected_option_id: 'approve',
    if_match_revision: data.revision, if_match_payload_hash: data.payload_hash });
  assert.ok(sent.at(-1).headers['X-Approval-Nonce']);
  assert.ok(sent.at(-1).headers['Idempotency-Key']);
  assert.equal(ui.state.receipt.status, 'RUNNING');
  await ui.refresh();
  assert.equal(ui.state.data.status, 'RUNNING');
  await ui.connect(api('partner'), 'channel');
  await ui.open({ group: 'partner', query: { q: '茶席' } });
  assert.equal(ui.state.data.items[0].work_id, id);
  await ui.connect(api('traveler'), 'guest');
  await ui.open({ group: 'travelerWork', id });
  assert.deepEqual(ui.state.data, { customer_message: '正在向供應商確認', order_ref: 'booking-1', status: 'WAITING_EXTERNAL' });
  await ui.open({ group: 'work', id });
  assert.equal(ui.state.phase, 'DENIED');
} finally {
  lines.close();
  process.stdin.destroy();
}
