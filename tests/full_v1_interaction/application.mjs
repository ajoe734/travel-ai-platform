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

try {
  const initial = await receive();
  if (initial.scenario === 'store-switch') await exerciseStoreSwitch(initial);
  else if (initial.scenario === 'search') await exerciseSearch(initial);
  else if (initial.scenario === 'attention') await exerciseAttention(initial);
  else if (initial.scenario === 'complaint-merchant') await exerciseComplaint(initial);
  else if (initial.scenario === 'traveler-verify') await exerciseTravelerVerify(initial);
  else if (initial.scenario === 'traveler-verify-interrupted') await exerciseTravelerVerifyInterrupted(initial);
  else if (['aftercare', 'complaint', 'contact', 'refund', 'package', 'traveler-conversation'].includes(initial.scenario)) await exerciseTraveler(initial);
  else await exerciseWorkbench({ proposal: initial, readbacks: await receive() });
} finally {
  lines.close();
  process.stdin.destroy();
}
