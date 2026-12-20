// 以逐行 JSON 取代網路傳輸。請求由正式控制器建立，交給測試中的 WSGI。
import { createInterface } from 'node:readline';
import assert from 'node:assert/strict';
import { application } from '../../../clients/full_v1/application.mjs';
import { Interaction } from '../../../clients/full_v1/interaction.mjs';

const lines = createInterface({ input: process.stdin })[Symbol.asyncIterator]();
const ui = new Interaction();
const api = application(async (path, options) => {
  console.log(JSON.stringify({ path, ...options }));
  const { status, result } = JSON.parse((await lines.next()).value);
  return { ok: status === 200, status, json: async () => result };
});
await ui.connect(api, 'offline-merchant');
const id = process.argv[2];
await ui.open({ group: 'package', id });
assert.equal(ui.state.phase, 'PARTIAL');
assert.equal(ui.state.data.completed, false);
assert.equal(ui.state.data.supply_label, '部分確認');
await ui.open({ group: 'quote', id });
for (const party_size of [2, 3]) {
  await ui.submit(ui.state.token, 'inquire', { requirements: 'agency', party_size });
  assert.equal(ui.state.phase, 'RECEIVED');
  assert.equal(ui.state.receipt.status, party_size === 2 ? 'QUOTED' : 'UNAVAILABLE');
  await ui.refresh();
}
process.stdin.destroy();
