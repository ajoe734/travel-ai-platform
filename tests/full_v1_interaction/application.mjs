import assert from 'node:assert/strict';
import { createInterface } from 'node:readline';
import { application } from '../../clients/full_v1/application.mjs';
import { mount } from '../../clients/full_v1/thread-workbench.mjs';
import { environment, fillProposal } from './workbench_dom.mjs';

const lines = createInterface({ input: process.stdin });
const iterator = lines[Symbol.asyncIterator]();
const receive = async () => JSON.parse((await iterator.next()).value);
const localDue = '2099-01-01T12:00';
const sent = [];
const session = token => async (path, options) => {
  sent.push({ path, ...options });
  console.log(JSON.stringify([token, path, options]));
  const [status, data] = await receive();
  return { status, ok: status < 400, json: async () => data };
};

async function exerciseStoreSwitch({ mode, caseId, proposal }) {
  const x = environment();
  const { ui } = mount(x.doc, session('merchant'));
  const html = () => x.e('threadApp').innerHTML;
  x.input('login-owner', 'staff');
  await x.click('login');
  const before = ui.state.context;
  assert.match(html(), /海行旅行社/);
  assert.doesNotMatch(html(), /switch-tenant-input|他組織門市/);
  await x.click('open-works');
  await x.click('open-proposal');
  x.input('proposal-case', caseId);
  x.input('proposal-merchant', '海行限定的原始需求');
  await x.click('back');
  await x.click('back');
  assert.equal(ui.state.route.group, 'workspace');

  async function choose(label) {
    const { store_choices: [choice], store_snapshot } = ui.state.context;
    assert.equal(choice.label, label);
    assert.ok(html().includes(`value="${choice.selection_id}">${label}</option>`));
    x.input('store-choice', choice.selection_id);
    const offset = sent.length;
    const request = x.click('switch-store');
    assert.match(html(), /切換中/);
    assert.doesNotMatch(html(), /海行旅行社|山海旅宿|switch-store|open-thread/);
    await request;
    const first = sent[offset];
    assert.deepEqual([first.path, first.method, JSON.parse(first.body), first.headers['X-Store-Snapshot']],
      ['/v1/context', 'POST', { selection_id: choice.selection_id }, store_snapshot]);
  }

  await choose('山海旅宿');
  if (mode === 'revoked') {
    assert.equal(ui.state.phase, 'DENIED');
    assert.match(html(), /重新登入/);
    assert.doesNotMatch(html(), /海行|山海|switch-store/);
    return;
  }
  if (mode === 'expired') {
    assert.match(html(), /切店失敗/);
    assert.equal(ui.state.context.store_snapshot, before.store_snapshot);
    assert.notEqual(ui.state.context.store_choices[0].selection_id, before.store_choices[0].selection_id);
    await choose('山海旅宿');
  }
  assert.equal(ui.state.route.group, 'home');
  assert.match(html(), /山海工作/);
  assert.doesNotMatch(html(), /海行工作|海行限定|open-proposal|open-settings|open-onboarding/);
  assert.equal(sent.at(-1).headers['X-Store-Snapshot'], ui.state.context.store_snapshot);
  assert.throws(() => ui.back());
  await choose('海行旅行社');
  assert.match(html(), /海行工作/);
  assert.doesNotMatch(html(), /山海工作/);
  assert.notEqual(ui.state.context.store_snapshot, before.store_snapshot);
  await x.click('open-proposal');
  assert.equal(x.e('proposal-merchant').value, '海行限定的原始需求');
  if (!['logout', '401-propose', '401-draft'].includes(mode)) return;

  const previous = ui.state.context;
  assert.equal(previous.login_ref, before.login_ref);
  fillProposal(x, proposal, localDue);
  x.input('proposal-intent', '未對外的需求');
  const token = ui.state.token;
  const draft = mode === '401-draft';
  let key;
  if (!draft) {
    await x.click('propose');
    assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
    key = sent.at(-1).headers['Idempotency-Key'];
    assert.ok(key && ui.state.pending.key === key);
  }
  await x.click(draft ? 'back' : mode === 'logout' ? 'logout' : 'recheck');
  assert.equal(ui.state.phase, mode === 'logout' ? 'SIGNED_OUT' : 'EXPIRED');
  assert.throws(() => ui.draft('propose'), { code: 'STALE_FORM' });
  assert.doesNotMatch(html() + JSON.stringify(ui.state), /未對外的需求|平日下午|海行/);
  x.input('login-owner', 'staff');
  await x.click('login');
  assert.notEqual(ui.state.context.login_ref, previous.login_ref);
  assert.notEqual(ui.state.context.store_snapshot, previous.store_snapshot);
  await x.click('open-works');
  await x.click('open-proposal');
  assert.equal(sent.at(-1).headers['X-Store-Snapshot'], ui.state.context.store_snapshot);
  await assert.rejects(ui.submit(token, 'propose', proposal), { code: 'STALE_FORM' });
  if (draft) {
    assert.equal(x.e('proposal-intent').value, '未對外的需求');
    assert.equal(x.e('proposal-merchant').value, proposal.merchant_text);
    assert.equal(x.e('proposal-case').value, caseId);
  } else {
    assert.equal(ui.state.pending?.key, key);
    assert.deepEqual(ui.state.pending.body, {});
    assert.deepEqual(ui.state.actions, []);
    assert.doesNotMatch(html() + JSON.stringify(ui.state), /未對外的需求|平日下午|data-act="propose"/);
    await x.click('recheck');
    assert.equal(ui.state.pending?.key, key);
    await assert.rejects(ui.submit(ui.state.token, 'propose', proposal), { code: 'STALE_FORM' });
  }
}

async function exerciseSearch({ work }) {
  const x = environment();
  const { ui } = mount(x.doc, session('reader'));
  const html = () => x.e('threadApp').innerHTML;
  x.e('login-owner').value = 'staff';
  await x.click('login');
  await x.click('open-works');
  assert.ok(html().includes('搜尋工作目標') && !html().includes('private'));
  x.e('work-status').value = 'WAITING_INPUT';
  x.e('work-type').value = 'BOOKING';
  x.e('work-date').value = '2026-12-31';
  x.e('work-channel').value = 'WEB';
  x.e('work-order-ref').value = 'Brief-1';
  await x.click('search-works');
  assert.equal(sent.at(-1).path,
    '/v1/search?status=WAITING_INPUT&work_type=BOOKING&date=2026-12-31&channel=WEB&order_ref=Brief-1');
  assert.deepEqual(ui.state.data.items.map(row => row.work_id), [work]);
  assert.ok(html().includes('更新於') && html().includes('符合工作狀態') && html().includes('下午茶席'));
  x.e('work-order-ref').value = 'Brief';
  await x.click('search-works');
  assert.ok(html().includes('沒有符合的工作') && !html().includes('下午茶席'));
  await x.click('back');
  assert.equal(ui.state.route.query.order_ref, 'Brief-1');
  assert.ok(x.e('search-works-btn').focused && html().includes('value="Brief-1"'));
}

async function exerciseAttention({ work, nid, mode }) {
  const x = environment();
  const { ui } = mount(x.doc, session(mode === 'read-only' ? 'reader' : 'merchant'));
  const html = () => x.e('threadApp').innerHTML;
  x.e('login-owner').value = 'staff';
  await x.click('login');
  await x.click('open-works');
  await x.click('open-work', work);
  await x.click('open-notifications');
  assert.deepEqual(sent.slice(-3).map(c => c.path), ['/v1/works', `/v1/workbench/works/${work}/status`,
    `/v1/works/${work}/notifications`]);
  assert.equal(ui.state.data.work_id, work);
  assert.ok(html().includes('本人未讀 1 則') && html().includes('收件人回執　未讀'));
  await x.click('open-notified-work', nid);
  assert.equal(sent.at(-1).path, `/v1/links/work/${work}?source=notification`);
  assert.equal(ui.state.route.group, 'work');
  assert.equal(ui.state.data.work_id, work);
  assert.equal(ui.state.data.status, 'WAITING_INPUT');
  await x.click('back');
  assert.ok(x.e('open-notified-work-' + nid).focused);
  if (mode === 'read-only') {
    assert.ok(!html().includes('data-act="snooze"') && !html().includes('data-act="mark-read"'));
    await assert.rejects(ui.submit(ui.state.token, 'mark-read', { notification_id: nid,
      if_match_version: ui.state.data.items[0].attention.version }), { code: 'STALE_FORM' });
    return;
  }
  assert.ok(html().includes('data-act="snooze"') && html().includes('data-act="mark-read"'));
  await Promise.all([x.click('snooze', nid), x.click('snooze', nid)]);
  if (mode === 'revoked') {
    assert.equal(ui.state.phase, 'DENIED');
    assert.ok(!html().includes('本人未讀') && !html().includes('data-act="mark-read"'));
    return;
  }
  if (mode === 'stale' || mode === 'updated') {
    if (mode === 'stale') {
      assert.equal(ui.state.phase, 'ERROR');
      await x.click('recheck');
    }
    assert.ok(html().includes('本人未讀 1 則') && html().includes('已受理，尚未確認送達'));
    assert.ok(!html().includes('重試原註記') && !html().includes('data-act="snooze"'));
    return;
  }
  if (mode === 'unaccepted') {
    assert.ok(html().includes('重試原註記') && !html().includes('data-act="mark-read"'));
    await x.click('resend-attention');
  }
  assert.ok(html().includes('本人暫緩至') && html().includes('本人未讀 0 則'));
  assert.ok(!html().includes('重試原註記') && !html().includes('data-act="snooze"'));
  await x.click('mark-read', nid);
  assert.ok(html().includes('本人已讀') && html().includes('收件人回執　未讀'));
  assert.ok(!html().includes('data-act="mark-read"') && html().includes('已排定派送'));
  assert.equal(ui.state.data.items[0].attention.state, 'READ');
}

async function exerciseWorkbench({ proposal, readbacks }) {
  proposal.due_at = new Date(localDue).toISOString();
  const x = environment();
  const { ui, render } = mount(x.doc, session('merchant'));
  const html = () => x.e('threadApp').innerHTML;
  x.e('login-owner').value = 'staff';
  await x.click('login');
  await x.click('open-works');
  await assert.rejects(ui.submit(ui.state.token, 'schedule', { rule: '每週' }), { code: 'STALE_FORM' });
  await x.click('open-proposal');
  assert.equal(ui.state.phase, 'EMPTY');
  const [available] = ui.state.data.available_cases;
  assert.equal(available.case_id, proposal.case_id);
  assert.ok(html().includes(available.label) && html().includes(available.case_id));
  for (const fields of [{ capacity: 9 }, { content: '改寫' }, { channels: ['WEB', 'WEB'] },
    { price: { ...proposal.fields.price, amount_minor_units: 1.5 } }]) {
    await assert.rejects(ui.submit(ui.state.token, 'propose', {
      ...proposal, fields: { ...proposal.fields, ...fields },
    }));
  }
  await assert.rejects(ui.submit(ui.state.token, 'propose', { ...proposal, case_id: 'other' }), { code: 'case_id' });
  await assert.rejects(ui.submit(ui.state.token, 'propose', { ...proposal, due_at: '2000-01-01T00:00:00Z' }), { code: 'due_at' });
  assert.equal(sent.length, 3);
  const privateGoal = '只改官網的集合說明，請保留其他渠道的接送差異。';
  x.input('proposal-intent', privateGoal);
  assert.equal(x.e('proposal-merchant').value, '');
  assert.match(x.e('proposal-next').textContent, /發布內容.*金額/);
  assert.equal(sent.length, 3);
  fillProposal(x, { ...proposal, case_id: available.case_id }, localDue);
  assert.equal(x.e('proposal-intent').value, privateGoal);
  assert.ok(x.e('proposal-scope').textContent.includes(available.case_id));
  assert.ok(x.e('proposal-scope').textContent.includes(proposal.fields.name));
  await Promise.all([x.click('propose'), x.click('propose')]);
  const created = sent.at(-2);
  assert.equal(sent.filter(r => r.path === '/v1/workbench/works').length, 1);
  assert.deepEqual(JSON.parse(created.body), proposal);
  assert.ok(!JSON.stringify(sent).includes(privateGoal) && !JSON.stringify(ui.state).includes(privateGoal));
  assert.ok(created.headers['Idempotency-Key']);
  const id = ui.state.data.work_id;
  assert.equal(sent.at(-1).path, '/v1/workbench/works/' + id + '/status');
  assert.equal(ui.state.data.status, 'WAITING_INPUT');
  assert.equal(ui.state.data.case_id, available.case_id);
  assert.equal(Date.parse(ui.state.data.waiting_input.due_at), Date.parse(proposal.due_at));
  assert.ok(html().includes('完成條件') && html().includes('WEB 讀回已核准版本並確認生效'));
  assert.ok(html().includes('更新於') && html().includes('工作版本'));
  assert.ok(html().includes('補齊發布素材') && !html().includes('data-act="propose"'));
  await x.click('back');
  assert.equal(ui.state.data.items[0].work_id, id);
  assert.ok(html().includes('補件期限') && html().includes('待補件 1 項'));
  assert.ok(x.e('open-proposal-btn').focused);
  await ui.open({ group: 'workspace' });
  render();
  await x.click('open-works');
  assert.equal(ui.state.data.items[0].work_id, id);
  assert.ok(html().includes(proposal.fields.name));
  x.e('work-query').value = '茶席';
  await x.click('search-works');
  assert.equal(ui.state.data.items[0].work_id, id);
  assert.equal(sent.at(-1).path, '/v1/search?q=' + encodeURIComponent('茶席'));
  await x.click('open-work', id);
  await x.click('open-notifications');
  assert.equal(sent.at(-1).path, '/v1/works/' + id + '/notifications');
  assert.ok(html().includes('已受理，尚未確認送達') && html().includes('未讀'));
  await x.click('open-notified-work', 'n1');
  assert.equal(sent.at(-1).path, '/v1/links/work/' + id + '?source=notification');
  assert.equal(ui.state.route.group, 'work');
  assert.equal(ui.state.data.work_id, id);
  assert.equal(ui.state.data.status, 'WAITING_INPUT');
  assert.ok(html().includes('補齊發布素材'));
  await x.click('recheck');
  assert.equal(sent.at(-1).path, '/v1/workbench/works/' + id + '/status');
  await x.click('back');
  assert.ok(x.e('open-notified-work-n1').focused && html().includes('未讀'));
  await x.click('back');
  assert.ok(x.e('open-notifications-btn').focused);
  assert.equal(ui.state.data.work_id, id);
  await assert.rejects(ui.submit(ui.state.token, 'input', { asset_waived: true, asset_ref: 'a' }));
  assert.ok(!html().includes('data-act="request-decision"'));
  x.e('work-asset-ref').value = 'tea';
  x.e('work-rights-confirmed').checked = true;
  await x.click('input');
  assert.deepEqual(JSON.parse(sent.at(-2).body), { asset_ref: 'tea', rights_confirmed: true });
  assert.deepEqual(ui.state.data.waiting_input.missing_fields, []);
  x.e('work-expires-at').value = '2099-01-01T12:00';
  await x.click('request-decision');
  const { data, token } = ui.state;
  assert.equal(data.evidence_summary, proposal.merchant_text);
  assert.match(data.reason, /午後茶席/);
  assert.deepEqual(data.options.map(o => o.option_id), ['approve', 'defer']);
  for (const value of [data.reason, data.evidence_summary, '68000 TWD', 'tea', data.payload_hash, data.options[1].description]) {
    assert.ok(html().includes(value), value);
  }
  assert.ok(!html().includes(' checked'));
  await assert.rejects(ui.submit(token, 'submit', { selected_option_id: 'fake' }));
  const visible = html() + JSON.stringify(ui.state);
  // 第二個畫面讀取相同工作，只有權威摘要。商家必須主動重新核對原決定才能提交。
  const other = environment();
  const second = mount(other.doc, session('merchant'));
  other.e('login-owner').value = 'staff';
  await other.click('login');
  await other.click('open-works');
  await other.click('open-work', id);
  assert.equal(second.ui.state.data.decision_card.decision_id, data.id);
  const summary = other.e('threadApp').innerHTML;
  assert.ok(summary.includes('唯讀') && summary.includes(proposal.merchant_text));
  assert.ok(!/data-act="(submit|choose|input)"/.test(summary) && summary.includes('重新核對這一版'));
  assert.equal(sent.filter(r => r.path.endsWith('/request-decision')).length, 1);
  await Promise.all([other.click('request-decision'), other.click('request-decision')]);
  assert.equal(sent.filter(r => r.path.endsWith('/request-decision')).length, 2);
  assert.deepEqual(JSON.parse(sent.at(-1).body), { expires_at: data.expires_at, decision_id: data.id,
    if_match_revision: data.revision, if_match_payload_hash: data.payload_hash });
  assert.equal(second.ui.state.data.id, data.id);
  assert.equal(second.ui.state.data.payload_hash, data.payload_hash);
  assert.ok(!other.e('threadApp').innerHTML.includes(' checked'));
  const reviewed = JSON.stringify(second.ui.state);
  other.e('decision-option-0').checked = true;
  await Promise.all([other.click('submit'), other.click('submit')]);
  const submission = sent.at(-2);
  assert.equal(sent.filter(r => r.path.endsWith('/submit')).length, 1);
  assert.equal(submission.path, '/v1/workbench/decisions/' + data.id + '/submit');
  assert.deepEqual(JSON.parse(submission.body), { selected_option_id: 'approve',
    if_match_revision: data.revision, if_match_payload_hash: data.payload_hash });
  assert.ok(submission.headers['X-Approval-Nonce']);
  assert.ok(!(visible + summary + reviewed + JSON.stringify(second.ui.state)).includes(submission.headers['X-Approval-Nonce']));
  assert.ok(submission.headers['Idempotency-Key']);
  assert.equal(sent.at(-1).path, '/v1/workbench/works/' + id + '/status');
  assert.equal(second.ui.state.data.status, 'RUNNING');
  await ui.refresh();
  render();
  assert.equal(ui.state.data.status, 'RUNNING');
  assert.ok(html().includes('執行中') && !html().includes('data-act="submit"'));
  await x.click('back');
  assert.equal(ui.state.route.query.q, '茶席');
  assert.ok(x.e('open-work-' + id).focused);
  await ui.connect(application(session('partner')), 'channel');
  await ui.open({ group: 'partner', query: { q: '茶席' } });
  assert.equal(ui.state.data.items[0].work_id, id);
  await ui.connect(application(session('traveler')), 'guest');
  await ui.open({ group: 'travelerWork', id });
  assert.deepEqual(ui.state.data, { customer_message: '正在向供應商確認', order_ref: 'booking-1', status: 'WAITING_EXTERNAL' });
  await ui.open({ group: 'work', id });
  assert.equal(ui.state.phase, 'DENIED');

  // 保留原本的版本核對案例。提交內容不能改寫權威版本，另一選項不建立發布任務。
  await ui.connect(application(session('merchant')), 'staff');
  await ui.open({ group: 'home' });
  await ui.submit(ui.state.token, 'propose', proposal);
  const next = ui.state.receipt.id;
  await ui.open({ group: 'work', id: next });
  await ui.submit(ui.state.token, 'input', { asset_ref: 'second', rights_confirmed: false });
  await ui.refresh();
  assert.equal(ui.state.data.waiting_input.asset_ref, 'second');
  assert.deepEqual(ui.state.data.waiting_input.missing_fields, ['rights_confirmed']);
  await ui.submit(ui.state.token, 'input', { asset_ref: 'second', rights_confirmed: true });
  await ui.refresh();
  await ui.submit(ui.state.token, 'request-decision', { expires_at: '2099-01-01T00:00:00Z' });
  const deferred = ui.state.data;
  await ui.submit(ui.state.token, 'submit', { selected_option_id: 'defer', if_match_revision: 99 });
  assert.deepEqual(JSON.parse(sent.at(-1).body), { selected_option_id: 'defer',
    if_match_revision: deferred.revision, if_match_payload_hash: deferred.payload_hash });
  assert.equal(ui.state.receipt.status, 'CANCELLED');
  await ui.refresh();
  assert.deepEqual(ui.state.data.channels, {});

  // WSGI 已接受，只有給畫面的回覆中斷。清單能查核原件，不能以相同名稱推測這次結果。
  let lost;
  const fetch = session('merchant');
  const late = environment();
  const recovery = mount(late.doc, async (path, options) => {
    const response = await fetch(path, options);
    if (path !== '/v1/workbench/works') return response;
    if (response.status === 201) lost = (await response.json()).id;
    throw new Error('回覆中斷');
  });
  late.input('login-owner', 'staff');
  await late.click('login');
  await late.click('open-works');
  await late.click('open-proposal');
  fillProposal(late, proposal, localDue);
  await late.click('propose');
  assert.ok(lost && lost !== id && lost !== next);
  assert.equal(recovery.ui.state.phase, 'CHECK_ORIGINAL');
  await late.click('recheck');
  assert.equal(sent.at(-1).path, '/v1/workbench/home');
  assert.ok(recovery.ui.state.pending.unknown && !late.e('threadApp').innerHTML.includes('data-act="propose"'));
  await late.click('open-work', lost);
  assert.equal(recovery.ui.state.data.work_id, lost);
  assert.equal(recovery.ui.state.data.status, 'WAITING_INPUT');
  assert.equal(sent.filter(r => r.path === '/v1/workbench/works').length, 3);
  // 原交代人停止未送出的工作。查回同一筆，未建立發布分項。
  late.input('stop-reason', '暫不提供下午茶服務');
  await late.click('stop');
  assert.equal(sent.at(-2).path, '/v1/workbench/works/' + lost + '/stop');
  assert.deepEqual(JSON.parse(sent.at(-2).body), { reason: '暫不提供下午茶服務' });
  assert.equal(sent.at(-1).path, '/v1/workbench/works/' + lost + '/status');
  assert.equal(recovery.ui.state.data.status, 'CANCELLED');
  assert.equal(recovery.ui.state.data.stop_requested, true);
  assert.deepEqual(recovery.ui.state.data.reconcile, []);
  assert.deepEqual(recovery.ui.state.data.publication_tasks, []);
  assert.doesNotMatch(late.e('threadApp').innerHTML, /data-act="(stop|input)"/);

  // 同一條正式 WSGI 路由在隔離的排程情境依角色重查。第一次回覆遺失，不能多送一筆。
  const manager = environment();
  const management = session('manager');
  let lostPause = false;
  const managed = mount(manager.doc, async (path, options) => {
    const result = await management(path, options);
    if (!lostPause && path.endsWith('/schedule') && result.ok) {
      lostPause = true;
      throw new Error('回覆遺失');
    }
    return result;
  });
  manager.input('login-owner', 'manager');
  await manager.click('login');
  await manager.click('open-works');
  const activeWork = managed.ui.state.data.items[0].work_id;
  await manager.click('open-work', activeWork);
  const activePath = '/v1/workbench/works/' + activeWork;
  const [task] = managed.ui.state.data.publication_tasks;
  assert.ok(task.schedule.reconcile && task.schedule.control === 'ACTIVE');
  for (const command of ['PAUSED', 'ACTIVE', 'STOPPED']) {
    const { control, sequence } = managed.ui.state.data.publication_tasks[0].schedule;
    manager.input('schedule-command-' + task.task_id, command);
    await manager.click('schedule', task.task_id);
    assert.equal(sent.at(-2).path, activePath + '/schedule');
    assert.deepEqual(JSON.parse(sent.at(-2).body), { command, task_id: task.task_id,
      expected_control: control, expected_sequence: sequence });
    assert.equal(sent.at(-1).path, activePath + '/status');
    const readback = managed.ui.state.data.publication_tasks[0].schedule;
    assert.equal(readback.control, command);
    assert.ok(readback.sequence > sequence && !managed.ui.state.pending);
  }
  assert.ok(lostPause && !manager.e('threadApp').innerHTML.includes('data-act="schedule"'));
  manager.input('stop-reason', '停止後續觸發');
  await manager.click('stop');
  assert.equal(managed.ui.state.data.status, 'WAITING_EXTERNAL');
  assert.equal(managed.ui.state.data.stop_requested, true);
  assert.deepEqual(managed.ui.state.data.reconcile, [task.task_id]);
  assert.ok(manager.e('threadApp').innerHTML.includes('已送出，仍須查核'));
  assert.equal(sent.filter(r => r.path === activePath + '/schedule').length, 3);
  assert.equal(sent.filter(r => r.path === activePath + '/stop').length, 1);
  await managed.ui.open({ group: 'link', id: activeWork,
    query: { source: 'notification', expires_at: '2026-01-01T00:00:00Z' } });
  managed.render();
  assert.equal(managed.ui.state.phase, 'EXPIRED');
  assert.equal(managed.ui.state.data, undefined);
  assert.ok(!manager.e('threadApp').innerHTML.includes(activeWork));

  // 重播測試驅動端已取回的三組正式 WSGI 回應。只允許讀取各時點同一工作的資料。
  const audit = environment();
  let step = 0;
  const view = mount(audit.doc, async (path, options) => {
    assert.equal(options.method, 'GET');
    assert.ok(Object.hasOwn(readbacks[step], path));
    return { ok: true, status: 200, json: async () => readbacks[step][path] };
  });
  audit.input('login-owner', 'staff');
  await audit.click('login');
  await audit.click('open-works');
  const inspected = view.ui.state.data.items[0].work_id;
  const detail = () => audit.e('threadApp').innerHTML;
  assert.match(detail(), /渠道 0\/2 已核對生效/);
  await audit.click('open-work', inspected);
  assert.ok(detail().includes('外部結果未知') && detail().includes('已受理，等待外部處理'));
  assert.doesNotMatch(detail(), /查核證據|完成時間/);
  step++;
  await audit.click('recheck');
  assert.match(detail(), /渠道 1\/2 已核對生效/);
  const evidence = view.ui.state.data.completion_evidence[0];
  assert.ok(detail().includes(evidence.id) && detail().includes(evidence.verified_at));
  assert.ok(detail().includes('查回') && detail().includes('外部結果未知'));
  assert.doesNotMatch(detail(), /已列入完成紀錄|完成時間/);
  step++;
  await audit.click('recheck');
  assert.equal(view.ui.state.data.work_id, inspected);
  assert.match(detail(), /渠道 2\/2 已核對生效/);
  assert.equal(detail().match(/已列入完成紀錄/g).length, 2);
  assert.ok(detail().includes(evidence.id) && detail().includes(view.ui.state.data.completion_record.completed_at));
  assert.doesNotMatch(detail(), /外部結果未知|request_hash|ota-pub-|mock-ota-account/);
}

async function exerciseComplaint({ work, now }) {
  Date.now = () => Date.parse(now);
  const x = environment();
  const { ui, render } = mount(x.doc, session('merchant'));
  const html = () => x.e('threadApp').innerHTML;
  x.e('login-owner').value = 'staff';
  await x.click('login');
  await ui.open({ group: 'work', id: work });
  render();
  assert.equal(ui.state.data.work_id, work);
  assert.match(html(), /扣款爭議[\s\S]*核對差額/);
  x.input('follow-items', '核對匯差');
  x.e('wait-for-customer').checked = true;
  await x.click('follow-up');
  assert.match(html(), /等待旅客回覆[\s\S]*核對匯差/);
  assert.equal(ui.state.data.complaints[0].revision, 4);
  x.input('resolution-reason', '已逐筆說明匯差');
  x.e('resolve-confirm').checked = true;
  await x.click('resolve');
  assert.ok(x.e('work-error').focused);
  x.e('cleared-0').checked = true;
  await x.click('resolve');
  assert.match(html(), /已解決[\s\S]*已逐筆說明匯差/);
  assert.doesNotMatch(html(), /private-|resolve-btn|follow-up-btn|reopen-btn/);
}

async function exerciseTraveler({ work, scenario, now }) {
  // 此 Node 行程只跑一個情境，時鐘與同一份 WSGI 模擬交易一致。
  Date.now = () => Date.parse(now);
  const x = environment();
  const { ui } = mount(x.doc, session('guest'));
  const html = () => x.e('threadApp').innerHTML;
  const checkWork = () => {
    assert.equal(ui.state.data.work_id, work);
    assert.doesNotMatch(html() + JSON.stringify(ui.state), /nonce|PRIVATE|policy_ref|source_revision|href=/);
  };
  x.input('login-owner', 'guest');
  await x.click('login');
  x.input('traveler-work-id', work);
  await x.click('open-traveler-work');
  checkWork();
  if (scenario === 'aftercare') {
    assert.match(html(), /改期　已執行[\s\S]*通知未送達/);
    assert.match(html(), /取消　結果未知，請先查核[\s\S]*下次查核/);
    assert.match(html(), /補送憑證　未成功[\s\S]*旅中通知　已執行[\s\S]*通知已送達/);
    assert.doesNotMatch(html() + JSON.stringify(ui.state), /private-|客訴進度|reopen-btn|human-btn/);
    await x.click('recheck');
    checkWork();
    assert.doesNotMatch(html(), /改期　已執行/);
    assert.match(html(), /取消　結果未知/);
    return;
  }
  if (scenario === 'complaint') {
    assert.match(html(), /扣款爭議[\s\S]*核對差額[\s\S]*第一筆已核對/);
    assert.ok(html().includes('id="reopen-btn"') && html().includes('id="human-btn"'));
    x.input('reopen-reason', '仍有其他扣款');
    x.input('reopen-evidence', '對帳單有第二筆記錄');
    x.input('reopen-pending', '核對第二筆');
    await x.click('reopen');
    checkWork();
    assert.equal(ui.state.data.complaint.status, 'REOPENED');
    assert.match(html(), /已重開[\s\S]*第一筆已核對[\s\S]*核對第二筆/);
    assert.doesNotMatch(html() + JSON.stringify(ui.state), /private-|對帳單有第二筆記錄|reopen-btn/);
    return;
  }
  if (scenario === 'contact') {
    assert.match(html(), /溪谷旅行[\s\S]*網站文字[\s\S]*AI 助理/);
    assert.doesNotMatch(html(), /claim-btn|transfer-btn/);
    await x.click('human');
    checkWork();
    assert.equal(ui.state.data.contact.status, 'HUMAN_REQUESTED');
    assert.match(html(), /已要求真人，等待接手/);
    assert.doesNotMatch(html(), /真人已接手|data-act="human"/);
    return;
  }
  if (scenario === 'traveler-conversation') {
    assert.match(html(), /溪谷旅行[\s\S]*網站文字[\s\S]*AI 助理/);
    assert.ok(html().includes('id="traveler-conversation-forms"'));
    // ask 模擬回應中斷，應由自動重讀 events[].event_id 查核解除
    x.input('traveler-ask-message', '請問可加購接送嗎？');
    await x.click('ask');
    checkWork();
    assert.equal(ui.state.phase, 'READY');
    assert.equal(ui.state.pending, undefined);
    const asked = ui.state.data.contact.events.find(e => e.event_id !== ui.state.data.contact.events[0].event_id);
    assert.ok(asked && asked.content_available);
    await x.click('traveler-event-text', asked.event_id);
    assert.equal(x.e(`traveler-event-content-${asked.event_id}`).textContent, '請問可加購接送嗎？');
    x.input('traveler-correct-text', '改成三位大人');
    await x.click('correct');
    checkWork();
    const inquiryAtt = ui.state.data.contact.attachments.find(a => a.purpose === 'INQUIRY_ATTACHMENT');
    assert.ok(inquiryAtt);
    x.input('traveler-attach-id', inquiryAtt.attachment_id);
    x.input('traveler-attach-note', '行程確認單');
    await x.click('attach');
    checkWork();
    x.input('traveler-resume-ref', 'voice-call-9');
    x.input('traveler-resume-message', '接續剛才通話');
    await x.click('resume');
    checkWork();
    assert.equal(ui.state.data.contact.events.length, 5);
    return;
  }
  if (scenario === 'refund') {
    assert.match(html(), /核對原路退款/);
    await x.click('review-refund');
    checkWork();
    assert.match(html(), /原付款途徑全額退款[\s\S]*1800 EUR[\s\S]*手續費/);
    assert.doesNotMatch(html() + JSON.stringify(ui.state), /private-transaction|collector|payment_id/);
    assert.equal(x.e('consent-confirmed').checked, false);
    x.e('consent-confirmed').checked = true;
    await x.click('accept');
    checkWork();
    assert.match(html(), /已同意退款/);
    assert.doesNotMatch(html(), /已確認原路退回|review-refund-btn|accept-btn/);
    return;
  }
  if (scenario === 'package') {
    assert.match(html(), /第 1 版[\s\S]*合計 10102 EUR[\s\S]*合計 3600 TWD[\s\S]*報價有效至/);
    assert.ok(html().includes('id="review-booking-btn"'));
    assert.doesNotMatch(html(), /accept-btn|payment-handoff-btn/);
    await x.click('review-booking');
    checkWork();
    assert.equal(x.e('consent-confirmed').checked, false);
    x.e('consent-confirmed').checked = true;
    await x.click('accept');
    checkWork();
    assert.match(html(), /已記錄本人同意/);
    assert.doesNotMatch(html(), /accept-btn|review-booking-btn/);
    await x.click('recheck');
    checkWork();
    assert.match(html(), /第 2 版[\s\S]*部分確認[\s\S]*前版差額 300 TWD[\s\S]*已改版[\s\S]*3600 TWD/);
    assert.ok(html().includes('id="review-booking-btn"'));
    assert.doesNotMatch(html(), /已完成|已確認收款/);
    await x.click('review-booking');
    checkWork();
    assert.equal(x.e('consent-confirmed').checked, false);
    x.e('consent-confirmed').checked = true;
    await x.click('accept');
    checkWork();
    assert.match(html(), /已記錄本人同意/);
    assert.doesNotMatch(html(), /accept-btn|review-booking-btn/);
    return;
  }
  throw new Error('UNSUPPORTED_TRAVELER_SCENARIO:' + scenario);
}

async function exerciseTravelerVerify({ challengeId, work, now }) {
  Date.now = () => Date.parse(now);
  const x = environment();
  const { ui } = mount(x.doc, session('guest'));
  const html = () => x.e('threadApp').innerHTML;
  x.input('login-owner', 'guest');
  await x.click('login');
  assert.ok(html().includes('id="traveler-verify-card"') && !html().includes('id="traveler-work-id"'));
  x.input('verify-challenge-id', challengeId);
  x.input('verify-code', '987654');
  await x.click('verify-traveler');
  assert.match(html(), /驗證碼不符/);
  assert.ok(!html().includes('id="traveler-work-id"'));
  assert.doesNotMatch(html() + JSON.stringify(ui.state), /987654/);
  x.input('verify-challenge-id', challengeId);
  x.input('verify-code', '654321');
  await x.click('verify-traveler');
  assert.match(html(), /身分驗證完成/);
  assert.ok(html().includes('id="traveler-work-id"') && html().includes(`value="${work}"`));
  assert.doesNotMatch(html() + JSON.stringify(ui.state), /654321/);
  // 同一位旅客直接開啟本人行程，不再更換預授權身分；撤銷連結後重新查核轉 DENIED
  x.input('traveler-work-id', work);
  await x.click('open-traveler-work');
  assert.equal(ui.state.data.work_id, work);
  await x.click('recheck');
  assert.equal(ui.state.phase, 'DENIED');
}

async function exerciseTravelerVerifyInterrupted({ challengeId, work, now }) {
  Date.now = () => Date.parse(now);
  const x = environment();
  const { ui } = mount(x.doc, session('guest'));
  const html = () => x.e('threadApp').innerHTML;
  x.input('login-owner', 'guest');
  await x.click('login');
  assert.ok(html().includes('id="traveler-verify-card"') && !html().includes('id="traveler-work-id"'));
  x.input('verify-challenge-id', challengeId);
  x.input('verify-code', '654321');
  await x.click('verify-traveler');
  // 後端已成立但回應 504 中斷，前端重讀 /v1/context 發現 traveler:work:read 後解除待查並開放查詢行程
  assert.equal(ui.state.pending, undefined);
  assert.ok(html().includes('id="traveler-work-id"'));
  x.input('traveler-work-id', work);
  await x.click('open-traveler-work');
  assert.equal(ui.state.data.work_id, work);
}

async function exerciseMerchant({ role, writable, now }) {
  Date.now = () => Date.parse(now);
  const x = environment();
  const { ui } = mount(x.doc, session('merchant'));
  const html = () => x.e('threadApp').innerHTML;
  x.input('login-owner', 'staff');
  await x.click('login');
  assert.equal(html().includes('open-settings-btn'), role === 'MANAGER');
  assert.equal(html().includes('open-onboarding-btn'), role === 'MANAGER');
  assert.equal(html().includes('open-connection-btn'), role !== 'VIEWER');
  if (role === 'VIEWER') return;
  if (role === 'MANAGER') {
    await x.click('open-store-view', 'settings');
    const member = ui.state.data.members.find(row => row.member !== ui.state.context.actor_id).member;
    assert.doesNotMatch(html() + JSON.stringify(ui.state), /trusted-login/);
    if (writable) {
      const original = ui.state.data.version;
      x.input('member-role-' + member, 'VIEWER');
      await x.click('permissions', member);
      assert.deepEqual(JSON.parse(sent.at(-2).body), { member, change: 'VIEWER', expected_version: original });
      assert.equal(sent.at(-1).path, '/v1/settings');
      assert.match(html(), /成員權限變更/);
      assert.equal(ui.state.data.members.find(row => row.member === member).role, 'VIEWER');
      x.input('member-role-' + member, 'REVOKE');
      await x.click('permissions', member);
      assert.match(html(), /權限已失效/);
      assert.doesNotMatch(html(), /data-act="permissions"/);
      await x.click('recover');
      assert.match(html(), /已交接 0 件工作/);
    } else {
      assert.doesNotMatch(html(), /data-act="permissions"|recover-btn/);
    }
    await x.click('back');
    assert.ok(x.e('open-settings-btn').focused);
  }
  await x.click('open-store-view', 'connection');
  const [account] = ui.state.data.accounts;
  for (const part of ['技術能力', '帳號授權', '商家同意', '營運狀態', 'publication.read', 'publication.update']) {
    assert.ok(html().includes(part), part);
  }
  if (!writable || role !== 'MANAGER') {
    assert.doesNotMatch(html(), /data-act="pause"|data-act="renew"/);
    assert.ok(!sent.some(request => request.method === 'POST'));
    return;
  }
  await x.click('pause', account.account_id);
  assert.deepEqual(JSON.parse(sent.at(-2).body), {
    operation: 'publication.update', account_id: account.account_id, expected_version: account.version,
  });
  assert.equal(sent.at(-1).path, '/v1/connection');
  assert.match(html(), /結果未知 1/);
  assert.doesNotMatch(html(), /data-act="renew"/);
  await x.click('recheck');
  await x.click('renew', account.account_id);
  assert.match(html(), /已允許後續發布/);
  assert.equal(sent.at(-1).path, '/v1/connection');
  assert.deepEqual(sent.filter(r => r.method === 'POST').map(r => r.path), [
    '/v1/settings/permissions', '/v1/settings/permissions', '/v1/settings/recover',
    '/v1/connection/pause', '/v1/connection/renew',
  ]);
}

async function exerciseConnectionRebind({ now }) {
  Date.now = () => Date.parse(now);
  const x = environment();
  const { ui } = mount(x.doc, session('merchant'));
  const html = () => x.e('threadApp').innerHTML;
  x.input('login-owner', 'staff');
  await x.click('login');
  await x.click('open-store-view', 'connection');
  const [account] = ui.state.data.accounts;
  // 第一次 pause 回應中斷，重讀仍是相同版本，人工重試沿用原鍵
  await x.click('pause', account.account_id);
  assert.match(html(), /結果未知/);
  assert.ok(html().includes('id="resend-store-btn"'));
  const firstPause = sent.filter(r => r.path === '/v1/connection/pause')[0];
  await x.click('resend-store');
  const secondPause = sent.filter(r => r.path === '/v1/connection/pause')[1];
  assert.equal(secondPause.headers['Idempotency-Key'], firstPause.headers['Idempotency-Key']);
  assert.match(html(), /後續發布已暫停/);
  // 改綁後嘗試 renew 被伺服器 409 拒絕並維持停寫
  await x.click('renew', account.account_id);
  assert.equal(ui.state.phase, 'ERROR');
  assert.match(html(), /據點資料已變更/);
  await x.click('recheck');
  assert.match(html(), /後續發布已暫停/);
  assert.match(html(), /未核實/);
  assert.doesNotMatch(html(), /data-act="renew"/);
}

async function exerciseRulesOverlap({ now }) {
  Date.now = () => Date.parse(now);
  const x = environment();
  const { ui } = mount(x.doc, session('merchant'));
  const html = () => x.e('threadApp').innerHTML;
  x.input('login-owner', 'staff');
  await x.click('login');
  await x.click('open-store-view', 'rules');
  const v2 = ui.state.data.rules.find(r => r.conditions.service_or_policy_version === 'availability-v2');
  assert.ok(v2);
  await x.click('preview', v2.rule);
  assert.match(html(), /id="rule-overlapping"/);
  assert.match(html(), /availability-v1/);
  assert.doesNotMatch(html() + JSON.stringify(ui.state), /root_business_key|authorization_id|nonce/);
  x.e('rule-confirmed').checked = true;
  await x.click('save', v2.rule);
  assert.equal(ui.state.phase, 'ERROR');
  assert.match(html(), /據點資料已變更/);
}

async function exerciseRulesConflict({ now, first, second }) {
  Date.now = () => Date.parse(now);
  const x = environment();
  const { ui } = mount(x.doc, session('merchant'));
  const html = () => x.e('threadApp').innerHTML;
  x.input('login-owner', 'staff');
  await x.click('login');
  await x.click('open-store-view', 'rules');
  const byId = id => ui.state.data.rules.find(r => r.rule === id);
  for (const id of [first, second]) {
    assert.equal(byId(id).status, 'CONFLICT');
    assert.deepEqual(byId(id).actions, ['pause', 'withdraw']);
    assert.ok(html().includes(`id="pause-${id}"`) && html().includes(`id="withdraw-${id}"`));
    assert.ok(!html().includes(`id="resume-${id}"`));
  }
  assert.match(html(), /適用規則衝突/);
  await x.click('pause', first);
  assert.equal(sent.at(-2).path, '/v1/rules/pause');
  assert.equal(sent.at(-1).path, '/v1/rules');
  assert.equal(byId(first).status, 'PAUSED');
  assert.equal(byId(first).control_sequence, 1);
  assert.deepEqual(byId(first).actions, ['withdraw']);
  assert.equal(byId(second).status, 'ACTIVE');
  assert.deepEqual(byId(second).actions, ['pause', 'withdraw']);
  assert.match(html(), /已暫停原授權/);
  assert.match(html(), /授權中/);
  await x.click('pause', second);
  assert.equal(sent.at(-2).path, '/v1/rules/pause');
  assert.equal(sent.at(-1).path, '/v1/rules');
  for (const id of [first, second]) {
    assert.equal(byId(id).status, 'PAUSED');
    assert.equal(byId(id).control_sequence, 1);
    assert.deepEqual(byId(id).actions, ['resume', 'withdraw']);
  }
}

async function exerciseMerchantSwitchRevoke({ now }) {
  Date.now = () => Date.parse(now);
  const x = environment();
  const { ui, render } = mount(x.doc, session('merchant'));
  const html = () => x.e('threadApp').innerHTML;
  x.input('login-owner', 'staff');
  await x.click('login');
  const firstCtx = ui.state.context;
  assert.ok(firstCtx.store_snapshot && firstCtx.available_views.includes('connection'));
  await x.click('open-store-view', 'connection');
  assert.equal(sent.at(-1).headers['X-Store-Snapshot'], firstCtx.store_snapshot);
  await x.click('back');
  // 切往 B 店再切回 A 店
  const toB = ui.state.context.store_choices[0].selection_id;
  x.input('store-choice', toB);
  await x.click('switch-store');
  const ctxB = ui.state.context;
  assert.notEqual(ctxB.store_snapshot, firstCtx.store_snapshot);
  assert.ok(!ctxB.available_views.includes('settings'));
  await ui.open({ group: 'settings' });
  assert.equal(ui.state.error.code, 'CAPABILITY_UNAVAILABLE');
  await ui.back();
  render();
  await x.click('open-store-view', 'connection');
  assert.equal(sent.at(-1).headers['X-Store-Snapshot'], ctxB.store_snapshot);
  await x.click('back');
  const toA = ui.state.context.store_choices[0].selection_id;
  x.input('store-choice', toA);
  await x.click('switch-store');
  assert.notEqual(ui.state.context.store_snapshot, firstCtx.store_snapshot);
  await x.click('open-store-view', 'connection');
  assert.equal(sent.at(-1).headers['X-Store-Snapshot'], ui.state.context.store_snapshot);
  // 重查期間遭撤權 (403) 清空畫面
  await x.click('recheck');
  assert.equal(ui.state.phase, 'DENIED');
  assert.doesNotMatch(html(), /ota-|publication\.update/);
}

async function exerciseStoreControls({ scenario, now, preference, scheduled }) {
  Date.now = () => Date.parse(now);
  const x = environment();
  const { ui } = mount(x.doc, session('merchant'));
  const html = () => x.e('threadApp').innerHTML;
  x.input('login-owner', 'staff');
  await x.click('login');
  await x.click('open-store-view', scenario);
  if (preference) {
    assert.match(html(), /完成工作所需 ·\s+服務訊息　1 筆/);
    assert.match(html(), /其他 ·\s+行銷訊息　1 筆/);
    assert.doesNotMatch(html(), /private:subscriber|internal\.channel/);
    if (preference === 'unverified') {
      assert.match(html(), /尚無可核對的本人渠道及用途/);
      assert.doesNotMatch(html(), /data-act="notifications"/);
      return;
    }
    const original = ui.state.data.notification_preferences;
    assert.deepEqual(original.map(row => row.purpose), ['SERVICE', 'MARKETING']);
    for (const change of ['WITHDRAWN', 'GRANTED']) {
      const row = ui.state.data.notification_preferences[1];
      assert.equal(row.change, change);
      x.e('notice-' + row.version).checked = true;
      await x.click('notifications', row.version);
      if (preference === 'stale') {
        assert.match(html(), /據點資料已變更/);
        await x.click('recheck');
        assert.doesNotMatch(html(), /data-act="notifications"|已核對LINE/);
        return;
      }
      assert.equal(sent.at(-1).path, '/v1/settings');
      assert.deepEqual(JSON.parse(sent.at(-2).body), { change, expected_version: row.version });
      assert.deepEqual(ui.state.data.notification_preferences[0], original[0]);
      assert.match(html(), change === 'WITHDRAWN' ? /已核對LINE · 行銷訊息，目前已撤回/ : /已核對LINE · 行銷訊息，目前已同意/);
    }
    assert.equal(ui.state.data.notification_preferences[1].revision, 3);
    return;
  }
  if (scenario === 'settings') {
    const { version, sources: [source] } = ui.state.data;
    for (const part of ['BUSINESS', 'QUOTE', '保存至', '沖回原紀錄 s1', '退款 r1', '-80 TWD', '已排入派送　2 筆',
      '送達結果未知　1 筆']) assert.ok(html().includes(part), part);
    assert.doesNotMatch(html(), /approved:reference/);
    await x.click('export', source.version);
    assert.deepEqual(JSON.parse(sent.at(-2).body), { range: source.source_id, purpose: 'QUOTE', expected_version: source.version });
    assert.notEqual(source.version, version);
    assert.match(html(), /已取得來源參照　approved:reference/);
    await x.click('recheck');
    assert.doesNotMatch(html(), /approved:reference|data-act="export"/);
    assert.ok(html().includes('費用明細待查核') && html().includes('保存至') && html().includes('recover-btn'));
    return;
  }
  const [draft] = ui.state.data.rules;
  assert.match(html(), /次數上限 2/);
  await x.click('preview', draft.rule);
  assert.match(html(), /核准此版本/);
  assert.doesNotMatch(html() + JSON.stringify(ui.state), /nonce|root_business_key/);
  x.e('rule-confirmed').checked = true;
  await x.click('save', draft.rule);
  const submit = sent.at(-2);
  assert.equal(submit.path, '/v1/rules/save');
  assert.ok(submit.headers['X-Approval-Nonce'] && submit.headers['Idempotency-Key']);
  assert.deepEqual(JSON.parse(submit.body), { rule: draft.rule, revision: draft.revision,
    expected_version: draft.version, payload_hash: draft.payload_hash });
  assert.ok(html().includes('已記錄核准') && html().includes('剩餘 1'));
  const [active] = ui.state.data.rules;
  assert.ok(active.approval_id);
  assert.equal(active.status, 'ACTIVE');
  assert.equal(active.control_sequence, 0);
  if (scheduled) {
    assert.deepEqual(active.actions, ['pause']);
    assert.equal(Date.parse(active.scheduled_revocation_at), Date.parse(now) + 3600000);
    assert.match(html(), /撤回生效時間/);
    assert.doesNotMatch(html(), /data-act="withdraw"|定時撤回/);
    await x.click('pause', draft.rule);
    const [paused] = ui.state.data.rules;
    assert.deepEqual(paused.actions, ['resume']);
    assert.equal(sent.at(-2).path, '/v1/rules/pause');
    assert.equal(paused.scheduled_revocation_at, active.scheduled_revocation_at);
    assert.match(html(), /撤回生效時間/);
    assert.doesNotMatch(html(), /data-act="withdraw"/);
    return;
  }
  assert.deepEqual(active.actions, ['pause', 'withdraw']);
  const [linked] = active.referenced_cases;
  assert.deepEqual(linked, { case_id: 'dddddddd-dddd-4ddd-8ddd-dddddddddddd', work_id: 'work',
    issued_at: now, dispatched: false });
  assert.match(html(), /引用案件/);
  assert.ok(html().includes(linked.case_id) && html().includes('尚未派送'));
  assert.doesNotMatch(html() + JSON.stringify(active), /root_business_key|authorization_id/);
  const versions = new Set([draft.version, active.version]);
  for (const [action, status, sequence, actions, label] of [
    ['pause', 'PAUSED', 1, ['resume', 'withdraw'], '已暫停原授權'],
    ['resume', 'ACTIVE', 2, ['pause', 'withdraw'], '已恢復原授權'],
    ['withdraw', 'WITHDRAWN', 2, [], '已撤回規則'],
  ]) {
    const previous = ui.state.data.rules[0];
    await x.click(action, draft.rule);
    const post = sent.at(-2);
    assert.equal(post.path, '/v1/rules/' + action);
    assert.deepEqual(JSON.parse(post.body), { rule: draft.rule, expected_version: previous.version });
    assert.equal(sent.at(-1).path, '/v1/rules');
    assert.equal(ui.state.data.rules.length, 1);
    const [current] = ui.state.data.rules;
    assert.equal(current.rule, draft.rule);
    assert.equal(current.approval_id, active.approval_id);
    assert.deepEqual(current.conditions, active.conditions);
    assert.deepEqual(current.referenced_cases, active.referenced_cases);
    assert.equal(current.remaining, 1);
    assert.equal(current.status, status);
    assert.equal(current.control_sequence, sequence);
    assert.deepEqual(current.actions, actions);
    assert.ok(html().includes(label), label);
    versions.add(current.version);
  }
  assert.equal(versions.size, 5);
  assert.deepEqual(ui.state.actions, []);
  const posts = sent.filter(r => r.method === 'POST');
  assert.deepEqual(posts.map(r => r.path), ['preview', 'save', 'pause', 'resume', 'withdraw'].map(op => '/v1/rules/' + op));
  const keys = posts.map(r => r.headers['Idempotency-Key']);
  assert.ok(keys.every(Boolean));
  assert.equal(new Set(keys).size, posts.length);
}

async function exerciseOnboarding({ mode }) {
  const x = environment();
  const { ui } = mount(x.doc, session('merchant'));
  const html = () => x.e('threadApp').innerHTML;
  const check = id => {
    const box = x.doc.getElementById(id);
    assert.ok(box, id);
    box.checked = true;
  };
  const load = async channel => {
    x.input('onboard-channel', channel);
    await x.click('load-channel');
    assert.equal(sent.at(-1).path, '/v1/onboarding?channel=' + channel);
  };
  const change = async (item, channel, revision) => {
    const prior = ui.state.version;
    await x.click('onboard', item);
    const request = sent.at(-2);
    assert.equal(request.path, '/v1/onboarding/commands', JSON.stringify(ui.state));
    assert.ok(request.headers['Idempotency-Key']);
    assert.equal(JSON.parse(request.body).expected_revision, Number(prior));
    assert.equal(sent.at(-1).path, '/v1/onboarding?channel=' + channel);
    assert.equal(ui.state.version, String(revision), JSON.stringify(ui.state));
  };
  x.input('login-owner', 'staff');
  await x.click('login');
  if (mode === 'denied') {
    assert.doesNotMatch(html(), /open-onboarding-btn/);
    return;
  }
  await x.click('open-store-view', 'onboarding');
  assert.equal(ui.state.phase, 'EMPTY');
  if (mode === 'readonly') {
    assert.doesNotMatch(html(), /data-act="onboard"/);
    return;
  }
  if (mode === 'sync') {
    check('service-lodging');
    x.input('custom-service', 'dive');
    x.input('service-description', '潛水安全與裝備、證照');
    check('work-faq');
    check('work-booking');
    await change('START', 'DIRECT', 1);
    assert.match(html(), /業態草稿/);
    await load('LINE');
    x.input('custom-service', 'dive');
    x.input('service-description', '潛水活動');
    check('work-faq');
    await change('START', 'LINE', 1);
    x.input('capacity-0', 'TIMESLOT');
    check('vertical-ok-0');
    await change('CONFIRM_VERTICAL-0', 'LINE', 2);
    assert.match(html(), /已確認業態/);
    await load('DIRECT');
    assert.match(html(), /其他渠道已修改業態/);
    assert.doesNotMatch(html(), /data-item="CONFIRM_VERTICAL-0"/);
    await change('SYNC_VERTICAL-0', 'DIRECT', 2);
    assert.match(html(), /已確認業態/);
    assert.match(html(), /活動場次/);
    return;
  }
  if (mode === 'matrix') {
    // G1: DIRECT starts dive (equipment), confirms v2; WEB starts dive with new keyword (certification).
    assert.ok(html().includes('目前渠道　直營 · 第 0 版'));
    x.input('custom-service', 'dive');
    x.input('service-description', '潛水裝備');
    check('work-faq');
    await change('START', 'DIRECT', 1);
    assert.ok(html().includes('目前渠道　直營 · 第 1 版'));
    assert.deepEqual(JSON.parse(sent.at(-2).body).args.work, ['faq']);
    assert.deepEqual(ui.state.data.work, ['faq', 'equipment']);
    for (const absent of ['policy', 'booking', 'payment', 'refund']) {
      assert.equal(ui.state.data.work.includes(absent), false, absent);
    }
    // G2(a) DRAFT stage: LINE with no keywords inherits equipment into work & questions_to_ask.
    await load('LINE');
    assert.ok(html().includes('目前渠道　LINE · 第 0 版'));
    x.input('custom-service', 'dive');
    x.input('service-description', '潛水活動');
    check('work-faq');
    await change('START', 'LINE', 1);
    assert.ok(html().includes('目前渠道　LINE · 第 1 版'));
    assert.deepEqual(JSON.parse(sent.at(-2).body).args.work, ['faq']);
    assert.deepEqual(ui.state.data.work, ['faq', 'equipment']);
    assert.equal(ui.state.data.questions_to_ask.some(q => q.field === 'equipment' && q.reason === 'MISSING'), true);
    for (const absent of ['policy', 'booking', 'payment', 'refund']) {
      assert.equal(ui.state.data.work.includes(absent), false, absent);
    }
    // Confirm dive v2 on DIRECT (clarification_fields = ['equipment']).
    await load('DIRECT');
    x.input('capacity-0', 'TIMESLOT');
    check('vertical-ok-0');
    await change('CONFIRM_VERTICAL-0', 'DIRECT', 2);
    assert.match(html(), /已確認業態/);
    // G1: WEB starts dive with new keyword certification -> succeeds, does not add certification.
    await load('WEB');
    assert.ok(html().includes('目前渠道　網站 · 第 0 版'));
    assert.equal(html().includes('WEB · 第 0 版'), false);
    x.input('custom-service', 'dive');
    x.input('service-description', '潛水裝備與證照');
    check('work-faq');
    await change('START', 'WEB', 1);
    assert.ok(html().includes('目前渠道　網站 · 第 1 版'));
    assert.equal(html().includes('WEB · 第 1 版'), false);
    assert.deepEqual(JSON.parse(sent.at(-2).body).args.work, ['faq']);
    assert.equal(ui.state.data.verticals.dive.version, 'v2');
    assert.equal(ui.state.data.verticals.dive.status, 'CONFIRMED');
    assert.deepEqual(ui.state.data.verticals.dive.clarification_fields, ['equipment']);
    assert.deepEqual(ui.state.data.work, ['faq', 'equipment']);
    assert.equal(ui.state.data.questions_to_ask.some(q => q.field === 'equipment'), true);
    assert.equal(ui.state.data.questions_to_ask.some(q => q.field === 'certification'), false);
    // G2(a) CONFIRMED stage: EMAIL with no keywords inherits equipment into work & questions_to_ask.
    await load('EMAIL');
    assert.ok(html().includes('目前渠道　電子郵件 · 第 0 版'));
    x.input('custom-service', 'dive');
    x.input('service-description', '潛水活動');
    check('work-faq');
    await change('START', 'EMAIL', 1);
    assert.ok(html().includes('目前渠道　電子郵件 · 第 1 版'));
    assert.deepEqual(JSON.parse(sent.at(-2).body).args.work, ['faq']);
    assert.deepEqual(ui.state.data.work, ['faq', 'equipment']);
    assert.equal(ui.state.data.questions_to_ask.some(q => q.field === 'equipment' && q.reason === 'MISSING'), true);
    for (const absent of ['policy', 'booking', 'payment', 'refund']) {
      assert.equal(ui.state.data.work.includes(absent), false, absent);
    }
    return;
  }
  if (mode === 'source-registered') {
    // G2(b): single-channel DIRECT with registered source supplying instructor and seller.
    x.input('custom-service', 'dive');
    x.input('service-description', '潛水裝備');
    check('work-faq');
    await change('START', 'DIRECT', 1);
    assert.deepEqual(JSON.parse(sent.at(-2).body).args.work, ['faq']);
    assert.deepEqual(ui.state.data.work, ['faq', 'equipment', 'instructor', 'seller']);
    for (const absent of ['policy', 'booking', 'payment', 'refund']) {
      assert.equal(ui.state.data.work.includes(absent), false, absent);
    }
    const qMap = new Map(ui.state.data.questions_to_ask.map(q => [q.field, q.reason]));
    assert.equal(qMap.get('equipment'), 'MISSING');
    assert.equal(html().includes('<summary>銷售 ·'), false);
    return;
  }
  check('service-lodging');
  check('service-agency');
  x.input('custom-service', 'dive');
  x.input('service-description', '潛水安全須知與裝備、證照、桌位');
  check('work-faq');
  check('work-booking');
  check('work-policy');
  check('work-room_availability');
  check('work-quote');
  check('work-collection');
  check('work-fulfillment');
  await change('START', 'DIRECT', 1);
  assert.deepEqual(
    JSON.parse(sent.at(-2).body).args.work,
    ['faq', 'policy', 'booking', 'room_availability', 'quote', 'collection', 'fulfillment'],
  );
  for (const key of ['room_availability', 'quote', 'collection', 'fulfillment',
    'equipment', 'certification', 'safety_briefing', 'table_availability']) {
    assert.ok(ui.state.data.work.includes(key), `work missing ${key}`);
  }
  for (const unselected of ['payment', 'refund']) {
    assert.equal(ui.state.data.work.includes(unselected), false, `unexpected unselected common: ${unselected}`);
  }
  const qByField = new Map(ui.state.data.questions_to_ask.map(q => [q.field, q.reason]));
  assert.equal(qByField.get('room_availability'), 'MISSING_LIVE_SOURCE');
  assert.equal(qByField.get('quote'), 'MISSING_LIVE_SOURCE');
  assert.equal(qByField.get('equipment'), 'MISSING');
  assert.equal(qByField.get('certification'), 'MISSING');
  assert.equal(qByField.get('table_availability'), 'MISSING_LIVE_SOURCE');
  assert.ok(html().includes('業態草稿') && html().includes('可售房晚') && html().includes('報價') &&
    html().includes('裝備') && html().includes('證照') && html().includes('桌位'));
  assert.match(html(), /此渠道不支援受管文件操作/);
  assert.match(html(), /<summary>服務規範 ·/);
  for (const label of ['可售房晚 ·', '報價 ·', '收款 ·', '履約 ·', '桌位 ·', '訂位 ·']) {
    assert.ok(!html().includes(`<summary>${label}`), `unexpected text setting: ${label}`);
  }
  x.input('capacity-0', 'TIMESLOT');
  check('vertical-ok-0');
  await change('CONFIRM_VERTICAL-0', 'DIRECT', 2);
  assert.match(html(), /已確認業態/);
  assert.match(html(), /活動場次/);
  x.input('understand-service', '外海潛水');
  x.input('understand-subject', 'seller');
  await change('UNDERSTAND', 'DIRECT', 3);
  assert.match(html(), /外海潛水/);
  assert.match(html(), /銷售　待確認/);
  x.input('setting-0', '店內規範第六版');
  await change('CONFIRM-0', 'DIRECT', 4);
  assert.match(html(), /店內規範第六版/);
  await x.click('back');
  await x.click('open-store-view', 'onboarding');
  assert.equal(ui.state.version, '4');
  for (let revision = 5; revision <= 8; revision++) await change('ADVANCE', 'DIRECT', revision);
  x.input('scenario', '0');
  x.input('scenario-ref', '演練缺少主系統');
  await change('REHEARSE', 'DIRECT', 9);
  assert.match(html(), /演練缺少主系統/);
  assert.match(html(), /NO_SOURCE/);
  assert.doesNotMatch(html(), /data-item="ENABLE-|data-item="POLICY-|data-item="ADVANCE"/);
}

async function exerciseOnboardingSwitchRevoke({ now }) {
  Date.now = () => Date.parse(now);
  const x = environment();
  const { ui, render } = mount(x.doc, session('merchant'));
  const html = () => x.e('threadApp').innerHTML;
  x.input('login-owner', 'staff');
  await x.click('login');
  const firstCtx = ui.state.context;
  assert.ok(firstCtx.store_snapshot && firstCtx.available_views.includes('onboarding'));
  await x.click('open-store-view', 'onboarding');
  assert.equal(sent.at(-1).headers['X-Store-Snapshot'], firstCtx.store_snapshot);
  assert.equal(ui.state.phase, 'EMPTY');
  x.e('service-lodging').checked = true;
  x.e('work-faq').checked = true;
  // 首次送出遺失回應，切到 WEB 不混用 DIRECT 待查，切回 DIRECT 以原鍵重試。
  await x.click('onboard', 'START');
  assert.match(html(), /上次操作結果未知/);
  assert.match(html(), /resend-store-btn/);
  const firstKey = sent.find(r => r.path === '/v1/onboarding/commands').headers['Idempotency-Key'];
  x.input('onboard-channel', 'WEB');
  await x.click('load-channel');
  assert.doesNotMatch(html(), /resend-store-btn/);
  x.input('onboard-channel', 'DIRECT');
  await x.click('load-channel');
  assert.match(html(), /resend-store-btn/);
  await x.click('resend-store');
  const retryReq = sent.filter(r => r.path === '/v1/onboarding/commands').at(-1);
  assert.equal(retryReq.headers['Idempotency-Key'], firstKey);
  assert.equal(ui.state.version, '1');
  await x.click('back');
  // 切至 B 店無 onboarding 權限，直接開啟應零請求拒收。
  const toB = ui.state.context.store_choices[0].selection_id;
  x.input('store-choice', toB);
  await x.click('switch-store');
  const ctxB = ui.state.context;
  assert.ok(!ctxB.available_views.includes('onboarding'));
  const beforeCount = sent.length;
  await ui.open({ group: 'onboarding' });
  assert.equal(ui.state.error.code, 'CAPABILITY_UNAVAILABLE');
  assert.equal(sent.length, beforeCount);
  await ui.back();
  render();
  // 切回 A 店並遭遇撤權 (403) 清空畫面。
  const toA = ui.state.context.store_choices[0].selection_id;
  x.input('store-choice', toA);
  await x.click('switch-store');
  assert.notEqual(ui.state.context.store_snapshot, firstCtx.store_snapshot);
  await x.click('open-store-view', 'onboarding');
  assert.equal(sent.at(-1).headers['X-Store-Snapshot'], ui.state.context.store_snapshot);
  await x.click('recheck');
  assert.equal(ui.state.phase, 'DENIED');
  assert.doesNotMatch(html(), /lodging|住宿|DIRECT/);
}

async function exerciseUnindexedWithdrawLost({ index_state }) {
  const x = environment();
  const { ui } = mount(x.doc, session('merchant'));
  const html = () => x.e('threadApp').innerHTML;
  x.input('login-owner', 'staff');
  await x.click('login');
  await x.click('open-store-view', 'onboarding');
  x.input('onboard-channel', 'LINE');
  await x.click('load-channel');
  const d = ui.state.data.documents[0];
  assert.equal(d.index_state, index_state);
  x.input('withdraw-reason-0', '停止適用');
  await x.click('onboard', 'WITHDRAW_SOURCE-0');
  assert.equal(ui.state.canCheckSource, true);
  assert.equal(ui.state.previousChange, undefined);
  assert.equal(ui.state.pending.body.action, 'WITHDRAW_SOURCE');
  assert.equal(ui.state.pending.body.args.reason, undefined);
  assert.match(html(), /check-source-btn/);
  assert.doesNotMatch(html(), /設定或權限已變更|onboard-WITHDRAW_SOURCE-0|停止適用/);
  await x.click('check-source');
  assert.equal(ui.state.canCheckSource, true);
  assert.equal(ui.state.pending.body.action, 'WITHDRAW_SOURCE');
  assert.match(html(), /check-source-btn/);
  assert.doesNotMatch(html(), /設定或權限已變更|onboard-WITHDRAW_SOURCE-0/);
  await x.click('check-source');
  assert.equal(ui.state.pending, undefined);
  assert.match(html(), /已撤回/);
  assert.doesNotMatch(html(), /check-source-btn|onboard-WITHDRAW_SOURCE-0/);
  const posts = sent.filter(r => r.path === '/v1/onboarding/commands').map(r => JSON.parse(r.body));
  assert.equal(posts.length, 3);
  assert.equal(posts[0].action, 'WITHDRAW_SOURCE');
  assert.equal(posts[1].action, 'REPLAY_SOURCE');
  assert.equal(posts[2].action, 'REPLAY_SOURCE');
  assert.equal(posts[1].args.expected_version, d.version);
  assert.notEqual(posts[2].args.expected_version, d.version);
  assert.ok(posts[2].args.expected_version);
}

async function exerciseImprovement({ mode, now }) {
  Date.now = () => Date.parse(now);
  const x = environment();
  const fetch = session('merchant');
  const { ui } = mount(x.doc, async (path, options) => {
    const response = await fetch(path, options);
    if (mode === 'timeout' && path === '/v1/metrics/plan' && sent.filter(row => row.path === path).length === 1) {
      throw new Error('已受理，回覆中斷');
    }
    return response;
  });
  const html = () => x.e('threadApp').innerHTML;
  x.input('login-owner', 'staff');
  await x.click('login');
  await x.click('open-store-view', 'metrics');
  for (const part of ['標示既有集合處', '增加一處接送', '已知成本貢獻可能下降', '工作量也可能增加',
    '需共用導遊工時', '人工成本待核', '旅客會看到新的接送資訊', '最低樣本 12']) assert.ok(html().includes(part), part);
  const option = ui.state.data.options[1];
  const objective = '減少旅客接送疑問';
  const body = { option_id: option.option_id, option_version: option.option_version, objective };
  if (mode === 'readonly') {
    assert.doesNotMatch(html(), /data-act="plan"/);
    await assert.rejects(ui.submit(ui.state.token, 'plan', body));
    assert.equal(sent.length, 2);
    return;
  }
  x.input('goal-' + option.option_id, objective);
  await x.click('back');
  await x.click('open-store-view', 'metrics');
  assert.equal(x.e('goal-' + option.option_id).value, objective);
  await Promise.all([x.click('plan', option.option_id), x.click('plan', option.option_id)]);
  const submitted = () => sent.filter(call => call.path === '/v1/metrics/plan');
  assert.equal(submitted().length, 1);
  assert.deepEqual(JSON.parse(submitted()[0].body), body);
  assert.ok(submitted()[0].headers['Idempotency-Key']);
  if (mode === 'expired') {
    assert.equal(ui.state.phase, 'ERROR');
    assert.doesNotMatch(html(), /已交辦改善工作/);
    return;
  }
  if (mode === 'lagged') {
    assert.match(html(), /清單尚未查到這筆工作/);
    assert.doesNotMatch(html(), /data-act="plan"|resend-store/);
    await assert.rejects(ui.submit(ui.state.token, 'plan', body));
    await x.click('recheck');
    assert.equal(submitted().length, 1);
    assert.match(html(), /data-act="plan"/);
  }
  if (mode === 'timeout') {
    assert.match(html(), /結果未知/);
    assert.doesNotMatch(html(), /已交辦改善工作/);
    await x.click('resend-store');
    assert.deepEqual(submitted()[0], submitted()[1]);
  }
  assert.equal(sent.at(-1).path, '/v1/metrics');
  assert.match(html(), ['timeout', 'replay'].includes(mode) ? /已查回原工作/ : /已交辦改善工作/);
  if (mode === 'advanced' || mode === 'replay') {
    assert.match(html(), /已取消/);
    assert.doesNotMatch(html(), /仍待決定/);
  } else assert.match(html(), /仍待決定，改變商業承諾/);
  assert.equal(ui.state.data.improvements.length, 1);
  assert.equal(ui.state.data.improvements[0].objective, objective);
  assert.equal(x.e('goal-' + option.option_id).value, option.title);
  assert.ok(html().includes('open-work-' + ui.state.data.improvements[0].work_id));
  assert.doesNotMatch(html() + JSON.stringify(ui.state), /unpublished|approval_nonce/);
}

async function exerciseRecovery({ mode, action, final }) {
  const x = environment();
  const fetch = session('merchant');
  const { ui } = mount(x.doc, async (path, options) => {
    const response = await fetch(path, options);
    if (mode === 'timeout' && options.method === 'POST') throw new Error('回覆中斷');
    return response;
  });
  const html = () => x.e('threadApp').innerHTML;
  x.input('login-owner', 'staff');
  await x.click('login');
  await x.click('open-store-view', 'support');
  const [row] = ui.state.data.items;
  await x.click('trace-operation', row.task_id);
  assert.equal(ui.state.data.revision, 4);
  assert.deepEqual(ui.state.actions, action ? [action] : []);
  assert.ok(ui.state.data.source?.account_id && ui.state.data.source?.environment);
  const beforeSource = structuredClone(ui.state.data.source);
  const envLabel = { SANDBOX: '測試環境', MOCK: '模擬環境', PRODUCTION: '正式環境' }[beforeSource.environment];
  assert.ok(html().includes(`原來源帳號　${beforeSource.account_id}　環境　${envLabel}`), html());
  const beforeFees = structuredClone(ui.state.data.fees);
  assert.equal(beforeFees.length, 1);
  assert.match(html(), /本工作計費紀錄[\s\S]*WORK_COMPLETED　9007199254740993 JPY（最小單位）　iso4217-JPY/);
  assert.doesNotMatch(html() + JSON.stringify(ui.state), /business_key|private|notification.send:|booking.create:/);
  if (action) {
    await Promise.all([x.click(action, row.task_id), x.click(action, row.task_id)]);
    const post = sent.filter(call => call.method === 'POST');
    assert.equal(post.length, 1);
    assert.equal(post[0].path, '/v1/support/' + action);
    assert.ok(post[0].headers['Idempotency-Key']);
    assert.deepEqual(JSON.parse(post[0].body), { task_id: row.task_id, expected_revision: 4 });
  }
  if (mode === 'lagged') {
    assert.equal(ui.state.phase, 'ERROR');
    assert.match(html(), /最新紀錄尚未讀回/);
    assert.doesNotMatch(html(), /已查回原操作|data-act="resend"|resend-store/);
    await x.click('recheck');
    assert.equal(sent.filter(call => call.method === 'POST').length, 1);
  }
  assert.equal(sent.at(-1).path, '/v1/support?task_id=' + row.task_id);
  assert.equal(ui.state.data.status, final);
  assert.deepEqual(ui.state.data.fees, beforeFees);
  assert.deepEqual(ui.state.data.source, beforeSource);
  assert.ok(html().includes(`原來源帳號　${beforeSource.account_id}　環境　${envLabel}`));
  assert.match(html(), /WORK_COMPLETED　9007199254740993 JPY（最小單位）　iso4217-JPY/);
  assert.doesNotMatch(html(), /data-act="resend"|data-act="resend-store"/);
  if (mode === 'timeout') assert.match(html(), /無法從最新狀態判定/);
  if (mode === 'unknown') assert.match(html(), /結果未知/);
  if (mode === 'revoked') assert.equal(sent.filter(call => call.method === 'POST').length, 0);
}

async function exerciseOperations({ scenario, ticket, account }) {
  const x = environment();
  const { ui } = mount(x.doc, session(ticket ? 'service' : 'merchant'));
  const html = () => x.e('threadApp').innerHTML;
  x.input('login-owner', ticket ? 'support' : 'staff');
  await x.click('login');
  if (ticket) {
    assert.doesNotMatch(html(), /open-store-view|open-thread|switch-store|open-works/);
    x.input('approval-id', ticket);
    await Promise.all([x.click('inspect'), x.click('inspect')]);
    assert.match(html(), /查閱已結束。渠道 OTA/);
    if (scenario === 'ticket-unchecked') assert.match(html(), /尚無查核紀錄/);
    assert.ok(!(html() + JSON.stringify(ui.state)).includes(ticket));
    assert.doesNotMatch(html(), /hidden|inspect-btn|approval-id|Invalid Date/);
    assert.deepEqual(sent.map(r => r.path), ['/v1/context', '/v1/support/inspect']);
  } else if (scenario === 'trace' || scenario === 'trace-no-source') {
    await x.click('open-store-view', 'support');
    const [row] = ui.state.data.items;
    assert.match(html(), /建立訂位　結果未知，先查核原操作/);
    await x.click('trace-operation', row.task_id);
    assert.equal(sent.at(-1).path, '/v1/support?task_id=' + row.task_id);
    assert.equal(ui.state.data.work_id, row.work_id);
    assert.match(html(), /第 1 次　送出　結果未知/);
    if (scenario === 'trace') {
      assert.equal(ui.state.data.source.account_id, account);
      assert.match(html(), new RegExp(`原來源帳號　${account}　環境　`));
    } else {
      assert.equal(ui.state.data.source, null);
      assert.match(html(), /原來源帳號　待查/);
    }
    assert.match(html(), /本工作計費紀錄[\s\S]*WORK_COMPLETED　9007199254740993 TWD（最小單位）　iso4217-TWD/);
    assert.doesNotMatch(html() + JSON.stringify(ui.state), /private|business_key/);
    await x.click('back');
    assert.ok(x.e('trace-' + row.task_id).focused);
  } else {
    await x.click('open-store-view', 'metrics');
    x.input('report-start', '2026-12-29');
    x.input('report-end', '2027-01-01');
    await x.click('report-period');
    assert.equal(sent.at(-1).path, '/v1/metrics?start=2026-12-29&end=2027-01-01');
    assert.equal(ui.state.phase, 'PARTIAL');
    if (scenario === 'source-failed') {
      assert.match(html(), /營收　來源讀取失敗/);
      assert.match(html(), /來源　platform:billing　db-v1　failed/);
      assert.doesNotMatch(html(), /分母為訂單 0|換算合計/);
      assert.match(html(), /人工處理 3 分鐘/);
      return;
    }
    const currency = scenario === 'scale' ? 'TWD' : 'EUR';
    const scale = scenario === 'scale' ? 'partner-TWD' : 'iso-EUR';
    for (const text of ['Asia/Taipei', '31 ' + currency, '20 TWD', '缺少成本紀錄 1 筆', '人工補救 1',
      '人工處理 3 分鐘', '等待外部回覆 30 分鐘', '釋出時間（分鐘）　缺資料']) assert.ok(html().includes(text), text);
    assert.doesNotMatch(html() + JSON.stringify(ui.state), /private|thread_id/);
    assert.ok(html().includes(scale + '　訂單 1 筆'));
    assert.ok(html().includes('iso-TWD　訂單 1 筆'));
    // 兩組訂單都缺履約成本，但帳本只有其中一組有未計價紀錄。
    assert.equal(html().split('履約成本缺漏 1 筆').length - 1, 2);
    assert.match(html(), /依訂單日/);
    assert.match(html(), /人工回覆 1/);
    assert.match(html(), /人工處理 3 分鐘（涵蓋 1 \/ 1 件）/);
    if (scenario === 'metrics') {
      assert.match(html(), /來源　platform:case　db-v1　ok/);
      assert.match(html(), /分母為結果已知的案件 1/);
      assert.match(html(), /全部案件 2 件　結果未知 1 件/);
      assert.match(html(), /主題　接送 2 \/ 2/);
      assert.match(html(), /渠道　OTA 2 \/ 2/);
      assert.doesNotMatch(html(), /區間外/);
      assert.match(html(), /查詢版本 improvement-v1　去重版本 store-verified-order-work-case-v1/);
      assert.match(html(), /查詢版本 improvement-v2　去重版本 store-verified-order-work-case-v2/);
    }
    if (scenario === 'metrics' || scenario === 'scale') {
      assert.match(html(), /換算合計　98 TWD/);
      assert.ok(html().includes('匯率　' + currency + '（' + scale + '） → TWD（iso-TWD）　2.5'));
      assert.match(html(), /生效於 <time datetime="2026-12-01T00:00:00Z"/);
      assert.match(html(), /有效至 <time datetime="2027-01-10T00:00:00Z"/);
      assert.match(html(), /quoted:1/);
    } else {
      assert.match(html(), /依幣別與量尺分列/);
      assert.match(html(), /缺少有效匯率　EUR（iso-EUR） → TWD（iso-TWD）/);
      assert.doesNotMatch(html(), /換算合計/);
    }
    await x.click('back');
    assert.ok(x.e('open-metrics-btn').focused);
  }
}

async function exerciseBookingFees({ work }) {
  const x = environment();
  const { ui } = mount(x.doc, session('merchant'));
  const html = () => x.e('threadApp').innerHTML;
  x.input('login-owner', 'staff');
  await x.click('login');
  await x.click('open-works');
  await x.click('open-work', work);
  assert.equal(sent.at(-1).path, `/v1/workbench/works/${work}/status`);
  assert.match(html(), /本工作計費紀錄[\s\S]*WORK_COMPLETED　9007199254740993 TWD（最小單位）　iso4217-TWD/);
}

try {
  const initial = await receive();
  if (initial.scenario === 'store-switch') await exerciseStoreSwitch(initial);
  else if (initial.scenario === 'onboarding') await exerciseOnboarding(initial);
  else if (initial.scenario === 'onboarding-switch-revoke') await exerciseOnboardingSwitchRevoke(initial);
  else if (initial.scenario === 'unindexed-withdraw-lost') await exerciseUnindexedWithdrawLost(initial);
  else if (initial.scenario === 'search') await exerciseSearch(initial);
  else if (initial.scenario === 'attention') await exerciseAttention(initial);
  else if (initial.scenario === 'complaint-merchant') await exerciseComplaint(initial);
  else if (initial.scenario === 'merchant') await exerciseMerchant(initial);
  else if (initial.scenario === 'connection-rebind') await exerciseConnectionRebind(initial);
  else if (initial.scenario === 'rules-overlap') await exerciseRulesOverlap(initial);
  else if (initial.scenario === 'rules-conflict') await exerciseRulesConflict(initial);
  else if (initial.scenario === 'merchant-switch-revoke') await exerciseMerchantSwitchRevoke(initial);
  else if (initial.scenario === 'improvement') await exerciseImprovement(initial);
  else if (initial.scenario === 'recovery') await exerciseRecovery(initial);
  else if (initial.scenario === 'booking-fees') await exerciseBookingFees(initial);
  else if (['metrics', 'separate', 'scale', 'source-failed', 'trace', 'trace-no-source', 'ticket', 'ticket-unchecked'].includes(initial.scenario)) await exerciseOperations(initial);
  else if (['settings', 'rules'].includes(initial.scenario)) await exerciseStoreControls(initial);
  else if (initial.scenario === 'traveler-verify') await exerciseTravelerVerify(initial);
  else if (initial.scenario === 'traveler-verify-interrupted') await exerciseTravelerVerifyInterrupted(initial);
  else if (['aftercare', 'complaint', 'contact', 'refund', 'package', 'traveler-conversation'].includes(initial.scenario)) await exerciseTraveler(initial);
  else await exerciseWorkbench({ proposal: initial, readbacks: await receive() });
} finally {
  lines.close();
  process.stdin.destroy();
}
