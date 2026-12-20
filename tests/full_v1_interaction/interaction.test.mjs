import test from 'node:test';
import assert from 'node:assert/strict';
import { application } from '../../clients/full_v1/application.mjs';
import { Interaction } from '../../clients/full_v1/interaction.mjs';

const merchant = { tenant_id: 'A', subject_kind: 'MERCHANT_USER', capabilities: ['workbench:read', 'workbench:write'] };
const traveler = { tenant_id: 'A', subject_kind: 'TRAVELER', capabilities: ['traveler:work:read'] };
const response = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
const api = (domains, context = merchant) => application(async path => {
  assert.equal(path, '/v1/context');
  return response(context);
}, domains);
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};
const card = {
  reason: '交通新價超出本案授權，需旅客重新同意',
  evidence_summary: '車行報價 v3，TWD 18,600 → 18,900（增加 300）',
  options: [{ option_id: 'new', description: '依新價詢問旅客' }, { option_id: 'hold', description: '暫緩' }],
};
const voice = { status_text: '查詢中', requirement_text: '週日', result_text: '週六保留待查核' };

// 外部回覆分開提供，控制器不得從送出操作自行推定任何一個分支。
const journeys = [
  ['J-01', 'onboarding', 'importSource', { source: '官網' }, { source: '待讀取' },
    { faq: '可用', live: '未驗證' }, { source: '讀取失敗', retained: '官網' }, 'retry'],
  ['J-02', 'conversation', 'unlink', { reason: '同名不同人' }, { channel: 'OTA A', pickup: false },
    { linked: false, order: '需重新核身' }, { linked: true, conflict: '已被接手' }, 'note'],
  ['J-03', 'voice', 'interrupt', { correction: '改週日' }, { ...voice, requirement_text: '週六' },
    { ...voice, result_text: '舊保留未成立，查詢週日' }, { ...voice, status_text: '通話結束' }, 'verify'],
  ['J-04', 'voice', 'resume', { reference: '原案' }, { ...voice, status_text: '斷線' },
    { ...voice, status_text: '人員已接通' }, { ...voice, status_text: '無人接聽', owner: '值班人員' }, 'callback'],
  ['J-05', 'quote', 'consent', { quote: '住宿 v1' }, { nights: 2, supplier: '旅館' },
    { room: '已確認', reminder: '已送達' }, { payment: '已付款', room: '結果未知' }, 'verify'],
  ['J-06', 'decision', 'choose', { option_id: 'new' }, card,
    { transfer: '已調整', connection: '已核對' }, { transfer: '保留過期', hotel: '維持' }, 'alternative'],
  ['J-07', 'aftercare', 'change', { request: '雨備場次' }, { session: '天候取消' },
    { session: '改期成立', pickup: '已同步' }, { session: '額滿', ticket: '待核對' }, 'verify'],
  ['J-08', 'aftercare', 'redeliver', { delivery: '原票' }, { issued: true, delivered: false },
    { issued: true, delivered: true }, { issued: true, delivered: false, contact: '未驗證' }, 'verify'],
  ['J-09', 'package', 'consent', { quote: 'v3' }, { total: 18900, previous: 18600, currency: 'TWD' },
    { confirmed: 4, paid: true }, { confirmed: 3, waiting: '交通', remaining: '限時保留' }, 'followUp'],
  ['J-10', 'aftercare', 'cancel', { reason: '原條件可退' }, { refund: '待處理', complaint: '追蹤' },
    { refund: '原路退回', complaint: '追蹤' }, { refund: '受理', complaint: '追蹤' }, 'verify'],
  ['J-11', 'work', 'stop', { reason: '停止未發布部分' }, { live: 1, review: 'A', unknown: 'B', manual: 'C' },
    { live: 2, stopped: 'C' }, { live: 1, unknown: 'B', stopped: 'C' }, 'verify'],
  ['J-12', 'metrics', 'improve', { metric: 'Profit', goal: '核對成本' }, { revenue: 100, cost: null },
    { cost: 30, period: '本月' }, { cost: null, missing: '佣金' }, 'explain'],
  ['J-13', 'plan', 'delegate', { option: '補齊接送說明' }, { pickup: { web: true, OTA: false } },
    { updated: ['web', 'OTA'], causal: false }, { updated: ['web'], blocked: 'OTA' }, 'adjust'],
  ['J-14', 'source', 'withdraw', { reason: '已換版' }, { current: 'v2', order: 'v1' },
    { newUse: false, history: '成交證據' }, { newUse: false, pending: '舊操作待查' }, 'reread'],
  ['J-15', 'work', 'take-over', { case_id: 'case', reason: '人工核對' }, { owner: 'AI' },
    { owner: '我', aiReply: false }, { owner: '其他人', aiReply: false }, 'verify'],
  ['J-16', 'connection', 'renew', { channel: 'OTA' }, { authorization: '失效' },
    { checked: '已生效', charges: 1 }, { checked: '未知', charges: 1 }, 'reconcile'],
];

for (const [journey, group, action, body, before, normal, exception, follow] of journeys) {
  for (const partial of [false, true]) test(journey + (partial ? ' 例外' : ' 正常'), async () => {
    const ui = new Interaction();
    const sent = [];
    const receipt = deferred();
    const route = { group, id: journey };
    let view = { data: before, version: 'v1', actions: [action] };
    await ui.connect(api({ [group]: {
      read: async target => { assert.deepEqual(target, route); return view; },
      command: async (target, command) => { sent.push({ target, command }); return receipt.promise; },
    } }), 'staff');
    await ui.open(route);
    assert.deepEqual(ui.state.data, before);
    const { token } = ui.state;
    const post = ui.submit(token, action, body);
    assert.equal(ui.state.phase, 'SUBMITTING');
    await assert.rejects(ui.submit(token, action, body));
    assert.equal(sent.length, 1);
    assert.deepEqual(sent[0].target, route);
    assert.deepEqual(sent[0].command.body, body);
    assert.equal(sent[0].command.version, 'v1');
    assert.ok(sent[0].command.key);
    receipt.resolve({ accepted: true });
    await post;
    assert.equal(ui.state.phase, 'RECEIVED');
    assert.equal(ui.state.data, undefined);
    view = { version: 'v2', data: partial ? exception : normal, actions: partial ? [follow] : [],
      view_state: partial ? 'PARTIAL' : 'READY' };
    await ui.refresh();
    assert.equal(ui.state.phase, view.view_state);
    assert.deepEqual(ui.state.data, view.data);
    assert.deepEqual(ui.state.actions, view.actions);
    await assert.rejects(ui.submit(token, action, body));
    assert.equal(sent.length, 1);
  });
}
