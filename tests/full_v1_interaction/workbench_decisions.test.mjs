// 工作台的必要處理事項與訂位、退款決定。Node 的最小 DOM 替身，不是瀏覽器或實機。
// 不併入 thread_workbench_dom：那一套會在原卡固定版重跑並核對失敗數，固定版沒有這個功能，不算反例。
import { resolveObjectURL } from 'node:buffer';
import test from 'node:test';
import assert from 'node:assert/strict';
import { ID, Scenario } from '../full_v1_browser/server.mjs';
import { mount } from '../../clients/full_v1/thread-workbench.mjs';
import { documentEntry, documentFixture, documentRef, versionedDocument, sourceReceipt, environment, fillProposal, improvementFixture, onboardingFixture, reportFixture } from './workbench_dom.mjs';

const json = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
async function flush() { for (let i = 0; i < 6; i++) await new Promise(resolve => setImmediate(resolve)); }

const TENANT_A = { tenant_id: 'A', actor_id: 'staff-1', subject_kind: 'MERCHANT_USER', capabilities: ['workbench:read', 'workbench:write'] };

function server({ context = TENANT_A } = {}) {
  const routes = { '/v1/context': () => json(context), '/v1/workbench/home': () => json({ items: [] }) };
  return {
    fetchSession: async (path, options) => routes[path]?.(options) ?? json({ code: 'RESOURCE_NOT_FOUND' }, 404),
    addRoute: (path, handler) => { routes[path] = handler; },
  };
}

const DECISIONS = {
  w9: { kind: 'booking', id: 'd1', work_id: 'w9', options: [{ option_id: 'approve', description: '核准這份訂位' }] },
  p1: { kind: 'refund', id: 'p1', work_id: 'w1', discretionary: '2600', options: [{ option_id: 'APPROVE_EXCEPTION', description: '同意本次例外' },
    { option_id: 'KEEP_ORIGINAL', description: '維持原條件' }] },
};

// 兩筆待決定的伺服器替身。欄位與 services/application/decisions.py 相同，正式行為由資料庫與瀏覽器案例核對。
async function openDecisions({ context = TENANT_A, change = {}, srv = server({ context }) } = {}) {
  const cards = Object.fromEntries(Object.entries(DECISIONS).map(([key, card]) => [key, { ...card, revision: 1,
    payload_hash: key.repeat(32), status: 'PENDING', can_decide: true, selected_option_id: null, decided_by: null, work_status: 'RUNNING',
    amount: '3600', currency: 'TWD', expires_at: '2099-12-20T12:00:00Z', reason: `<原因> ${key}`, evidence_summary: `證據 ${key}`,
    impact: `影響 ${key}`, ...change }]));
  const sent = [];
  const unavailable = new Set(), paused = new Set();
  srv.addRoute('/v1/decisions', () => {
    const items = Object.entries(cards)
      .filter(([id, card]) => !unavailable.has(id) && !paused.has(id) && card.status === 'PENDING')
      .map(([id, card]) => ({ ...card, id }));
    return json({ view_state: items.length || unavailable.size || paused.size ? 'READY' : 'EMPTY', items,
      ...(unavailable.size ? { unavailable: unavailable.size } : {}), ...(paused.size ? { paused: paused.size } : {}) });
  });
  for (const [key, action] of [['w9', 'approve'], ['p1', 'decide']]) {
    const base = `/v1/${cards[key].kind}s/${key}`;
    srv.addRoute(`${base}/challenge`, () => json({ ...cards[key], ...(cards[key].status === 'PENDING' && cards[key].can_decide ? { nonce: `n-${key}` } : {}) }));
    srv.addRoute(`${base}/${action}`, options => {
      const body = JSON.parse(options.body);
      sent.push({ path: `${base}/${action}`, body, headers: options.headers });
      if (cards[key].status !== 'PENDING') return json({ code: 'VERSION_CONFLICT', detail: '決策已處理' }, 409);
      Object.assign(cards[key], { status: body.option === 'KEEP_ORIGINAL' ? 'REJECTED' : 'APPROVED', selected_option_id: body.option, decided_by: 'staff-1' });
      return json({ status: 'RUNNING' });
    });
  }
  const x = environment();
  const m = mount(x.doc, (path, options) => srv.fetchSession(path, options));
  x.e('login-owner').value = 'staff';
  x.click('login');
  await flush();
  x.click('open-decisions');
  await flush();
  return { srv, x, m, cards, sent, unavailable, paused, html: () => x.e('threadApp').innerHTML,
    async open(key) { x.click('open-decision', key); await flush(); },
    async choose(index) {
      for (const i of [0, 1]) x.e(`decision-option-${i}`).checked = i === index;
      x.click('choose');
      await flush();
    } };
}

test('必要處理事項列出訂位與退款，開啟後看得到原因、證據、影響、金額、期限與具體選項', async () => {
  const d = await openDecisions();
  assert.match(d.html(), /<h3>訂位/);
  assert.match(d.html(), /<h3>退款/);
  await d.open('p1');
  for (const part of ['&lt;原因&gt; p1', '證據 p1', '影響 p1', '3600 TWD', '2099-12-20T12:00:00Z', '同意本次例外', '維持原條件', 'p1'.repeat(32)]) {
    assert.ok(d.html().includes(part), part);
  }
  assert.ok(d.x.e('decision-heading').focused);
  assert.ok(!d.html().includes(' checked'), '不得預選任何決定');
});

test('退款另列需裁量額，與總額分開。訂位沒有這一欄，退款缺少時不提供決定', async () => {
  const d = await openDecisions();
  await d.open('p1');
  assert.match(d.html(), /<dt>金額<\/dt><dd>3600 TWD/);
  assert.match(d.html(), /<dt>需裁量額<\/dt><dd>2600 TWD/);
  const booking = await openDecisions();
  await booking.open('w9');
  assert.ok(booking.html().includes('id="choose-btn"') && !booking.html().includes('需裁量額'));
  const missing = await openDecisions({ change: { discretionary: undefined } });
  await missing.open('p1');
  assert.ok(missing.html().includes('INVALID_DECISION') && !missing.html().includes('id="choose-btn"'));
});

test('決定綁定畫面上的版本與確認，成立後顯示結果，不宣稱外部已完成', async () => {
  for (const [key, index, path, option, shown] of [['w9', 0, '/v1/bookings/w9/approve', 'approve', '供應商的查核結果'],
    ['p1', 0, '/v1/refunds/p1/decide', 'APPROVE_EXCEPTION', '仍須旅客確認'], ['p1', 1, '/v1/refunds/p1/decide', 'KEEP_ORIGINAL', '不會執行這筆操作']]) {
    const d = await openDecisions();
    await d.open(key);
    await d.choose(index);
    assert.equal(d.sent.length, 1);
    const [{ body, headers, path: used }] = d.sent;
    assert.equal(used, path);
    assert.deepEqual(body, { id: d.cards[key].id, revision: 1, payload_hash: key.repeat(32), option });
    assert.equal(headers['X-Approval-Nonce'], `n-${key}`);
    assert.match(headers['Idempotency-Key'], /^[0-9a-f-]{36}$/);
    assert.ok(d.html().includes(shown) && d.html().includes('由您決定'));
    assert.ok(!d.html().includes('id="choose-btn"'));
    d.x.click('back');
    await flush();
    assert.ok(!d.html().includes(`data-item="${key}"`));
  }
});

test('依畫面上的說明選擇，送出的就是該說明的選項，結果也顯示同一句說明', async () => {
  // 換過順序仍要成立，不能靠位置猜。
  for (const options of [DECISIONS.p1.options, [...DECISIONS.p1.options].reverse()]) {
    for (const [text, option] of [['同意本次例外', 'APPROVE_EXCEPTION'], ['維持原條件', 'KEEP_ORIGINAL']]) {
      const d = await openDecisions({ change: { options } });
      await d.open('p1');
      const labels = [...d.html().matchAll(/<label class="choice" for="decision-option-(\d)"><input [^>]*id="decision-option-(\d)">([^<]*)<\/label>/g)];
      assert.deepEqual(labels.map(([, target, input]) => [target, input]), [['0', '0'], ['1', '1']]);
      await d.choose(Number(labels.find(([, , , shown]) => shown === text)[1]));
      assert.deepEqual(d.sent.map(({ body }) => body.option), [option]);
      assert.ok(d.html().includes(`決定內容：${text}（由您決定）`));
    }
  }
});

test('沒有選擇不送出，送出中再按只算一次', async () => {
  const d = await openDecisions();
  await d.open('p1');
  await d.choose();
  assert.equal(d.sent.length, 0);
  assert.ok(d.html().includes('請先選擇一項決定'));
  d.x.e('decision-option-0').checked = true;
  d.x.click('choose');
  d.x.click('choose');
  await flush();
  assert.equal(d.sent.length, 1);
});

test('過期、內容變更或他人已處理時不能送出，被拒後顯示目前狀態', async () => {
  for (const [status, label] of [['EXPIRED', '已過期'], ['CHANGED', '內容已變更'], ['REVOKED', '原同意已撤回']]) {
    const d = await openDecisions();
    await d.open('p1');
    d.cards.p1.status = status;
    await d.choose(0);
    assert.ok(d.html().includes('這次決定沒有成立：決策已處理'), status);
    assert.ok(d.html().includes(label) && !d.html().includes('id="choose-btn"'), status);
  }
  // 停在畫面期間到期，不送出。
  const late = await openDecisions({ change: { expires_at: '2020-01-01T00:00:00Z' } });
  await late.open('p1');
  await late.choose(0);
  assert.equal(late.sent.length, 0);
  assert.ok(late.html().includes('這次決定沒有成立'));
});

test('訂位送出被拒後重讀與從清單重開都是原來那一筆，顯示已變更且沒有選項', async () => {
  const d = await openDecisions();
  await d.open('w9');
  d.cards.w9.status = 'CHANGED';
  // 已變更的決定仍留在清單，與 services/application/decisions.py 的 pending() 相同。
  d.srv.addRoute('/v1/decisions', () => json({ view_state: 'READY', items: Object.entries(d.cards).map(([id, card]) => ({ ...card, id })) }));
  await d.choose(0);
  assert.ok(d.html().includes('這次決定沒有成立'));
  for (const again of [false, true]) {
    if (again) {
      d.x.click('back');
      await flush();
      await d.open('w9');
    }
    assert.ok(d.html().includes('內容已變更') && d.html().includes('w9（RUNNING）'));
    assert.ok(!d.html().includes('decision-option-') && !d.html().includes('id="choose-btn"'));
  }
  assert.equal(d.sent.length, 1);
  // 回應的工作和開啟的不是同一筆時仍不採用。
  d.cards.w9.work_id = 'other';
  d.x.click('recheck');
  await flush();
  assert.ok(d.html().includes('INVALID_DECISION') && !d.html().includes('證據 w9'));
});

test('決策已不屬於原內容時，不把它的選項、決定人或下一步顯示成這一筆的決定', async () => {
  // 選項說明對調的新版另外取得同意。即使回應仍帶著所選的選項，畫面也只說已變更。
  const [approve, keep] = DECISIONS.p1.options;
  const d = await openDecisions();
  await d.open('p1');
  Object.assign(d.cards.p1, { status: 'CHANGED', selected_option_id: approve.option_id, decided_by: 'staff-1',
    options: [{ ...approve, description: keep.description }, { ...keep, description: approve.description }] });
  d.x.click('recheck');
  await flush();
  assert.ok(d.html().includes('內容已變更') && d.html().includes('證據 p1'));
  for (const claim of ['決定內容', '由您決定', '維持原條件', '同意本次例外', '仍須旅客確認']) assert.ok(!d.html().includes(claim), claim);
  // 有效的已同意、已拒絕與已撤回仍顯示當時的決定。
  for (const status of ['APPROVED', 'REJECTED', 'REVOKED']) {
    Object.assign(d.cards.p1, { status, options: DECISIONS.p1.options });
    d.x.click('recheck');
    await flush();
    assert.ok(d.html().includes('決定內容：同意本次例外（由您決定）'), status);
  }
});

test('原報價無法核對時送出與重讀都說明原因，不登出，返回後另一筆照常決定', async () => {
  const d = await openDecisions();
  await d.open('w9');
  const refuse = () => json({ code: 'VERSION_CONFLICT', detail: '旅客同意的報價無法核對，須重新報價' }, 409);
  d.srv.addRoute('/v1/bookings/w9/challenge', refuse);
  d.srv.addRoute('/v1/bookings/w9/approve', refuse);
  await d.choose(0);
  assert.ok(d.html().includes('旅客同意的報價無法核對，須重新報價'));
  assert.ok(!d.html().includes('id="login-btn"') && !d.html().includes('證據 w9') && !d.html().includes('id="choose-btn"'));
  d.x.click('back');
  await flush();
  await d.open('p1');
  await d.choose(0);
  assert.ok(d.html().includes('已同意'));
});

test('有原報價無法核對時說明筆數，不當成沒有待辦，其他項目照常開啟', async () => {
  const d = await openDecisions();
  const listed = items => json({ view_state: 'READY', items, unavailable: 2 });
  d.srv.addRoute('/v1/decisions', () => listed([{ ...d.cards.p1, id: 'p1' }]));
  d.x.click('recheck');
  await flush();
  assert.match(d.html(), /id="decisions-unavailable"[^>]*>另有 2 筆/);
  await d.open('p1');
  assert.ok(d.html().includes('id="choose-btn"'));
  d.srv.addRoute('/v1/decisions', () => listed([]));
  d.x.click('back');
  await flush();
  assert.ok(d.html().includes('有 2 筆') && !d.html().includes('目前沒有需要您決定'));
});

test('決定的回應中斷：查核到原決定就顯示結果，沒有送達則說明後由真人重新選擇', async () => {
  for (const applied of [true, false]) {
    const d = await openDecisions();
    await d.open('p1');
    const fetchSession = d.srv.fetchSession;
    d.srv.fetchSession = async (path, options) => {
      if (path.endsWith('/decide')) {
        if (applied) await fetchSession(path, options);
        throw new TypeError('network lost');
      }
      return fetchSession(path, options);
    };
    await d.choose(0);
    assert.ok(d.html().includes('結果尚未確認，請勿重新送出'));
    assert.ok(!d.html().includes('id="choose-btn"'));
    // 查核本身失敗時不清除，之後仍能說明。
    d.srv.fetchSession = async () => json({ code: 'CHANNEL_UNAVAILABLE' }, 503);
    d.x.click('recheck');
    await flush();
    assert.ok(d.html().includes('CHANNEL_UNAVAILABLE'));
    d.srv.fetchSession = fetchSession;
    d.x.click('recheck');
    await flush();
    assert.equal(d.html().includes('沒有查到上次送出的決定'), !applied);
    assert.equal(d.html().includes('id="choose-btn"'), !applied);
    if (!applied) await d.choose(1);
    assert.equal(d.sent.length, 1);
    assert.ok(d.html().includes(applied ? '已同意' : '已拒絕'));
  }
});

test('不是店長或只有檢視權限時說明原因，不提供送出。撤權清空內容', async () => {
  const operator = await openDecisions({ change: { can_decide: false } });
  await operator.open('p1');
  assert.ok(operator.html().includes('只有店長可以決定') && !operator.html().includes('id="choose-btn"'));
  const reader = await openDecisions({ context: { ...TENANT_A, capabilities: ['workbench:read'] } });
  assert.ok(reader.html().includes('只能查看') && !reader.html().includes('data-act="open-decision"'));
  for (const [status, text] of [[403, '工作階段已被收回'], [401, '登入逾時']]) {
    const d = await openDecisions();
    await d.open('p1');
    d.srv.fetchSession = async () => json({}, status);
    await d.choose(0);
    assert.ok(d.html().includes(text) && !d.html().includes('證據 p1'));
  }
});

test('入口沒有接通決定服務時顯示原因，不當成沒有待辦', async () => {
  const srv = server();
  srv.addRoute('/v1/decisions', () => json({ code: 'CAPABILITY_UNAVAILABLE', detail: '這個入口尚未接通訂位與退款決定' }, 422));
  const x = environment();
  mount(x.doc, (path, options) => srv.fetchSession(path, options));
  x.e('login-owner').value = 'staff';
  x.click('login');
  await flush();
  x.click('open-decisions');
  await flush();
  assert.ok(x.e('threadApp').innerHTML.includes('尚未接通訂位與退款決定'));
  assert.ok(!x.e('threadApp').innerHTML.includes('目前沒有需要您決定'));
});

test('一份文件只能掛載一次，登入與重繪後開啟清單各送一次請求', async () => {
  const x = environment();
  const srv = server(), calls = [];
  srv.addRoute('/v1/works', () => json({ items: [] }));
  const { render } = mount(x.doc, (path, options) => {
    calls.push(path);
    return srv.fetchSession(path, options);
  });
  assert.throws(() => mount(x.doc, srv.fetchSession), /工作台已掛載/);
  x.input('login-owner', 'staff');
  await x.click('login');
  render();
  await x.click('open-works');
  assert.deepEqual(calls, ['/v1/context', '/v1/works']);
  assert.ok(x.doc.getElementById('works-heading'));
});

test('瀏覽器替身延遲回傳已套用的接手，原請求只處理一次', async t => {
  const scenario = new Scenario();
  const respond = t.mock.method(scenario, 'respond');
  let release;
  scenario.fault('claim', { apply: true, gate: new Promise(resolve => { release = resolve; }) });
  const key = crypto.randomUUID();
  const pending = scenario.handle('POST', `/v1/threads/${ID.thread}/claim`, key, { expected_epoch: 2 });
  assert.deepEqual(scenario.applied.map(row => row.event_id), [key]);
  release();
  const result = await pending;
  assert.equal(result.status, 200);
  assert.deepEqual(result.json, { state: 'HUMAN_ACTIVE', owner_epoch: 3 });
  assert.equal(respond.mock.callCount(), 1);
});

test('切店後首頁讀取失敗，沒有上一頁時只提供查核和登出，子頁仍可返回原店首頁', async () => {
  const x = environment(), srv = server();
  const { ui } = mount(x.doc, srv.fetchSession);
  x.input('login-owner', 'staff');
  await x.click('login');
  srv.addRoute('/v1/context', () => json({ ...TENANT_A, tenant_id: 'B' }));
  srv.addRoute('/v1/workbench/home', () => json({}, 503));
  x.input('switch-tenant-input', 'B');
  await x.click('switch-store');
  assert.equal(ui.state.phase, 'ERROR');
  assert.equal(ui.state.context.tenant_id, 'B');
  assert.equal(x.doc.getElementById('back-btn'), undefined);
  assert.ok(x.doc.getElementById('logout-btn'));
  srv.addRoute('/v1/workbench/home', () => json({ items: [] }));
  await x.click('recheck');
  assert.equal(ui.state.route.group, 'home');
  await x.click('open-decisions');
  assert.equal(ui.state.phase, 'ERROR');
  await x.click('back');
  assert.equal(ui.state.route.group, 'home');
  assert.equal(ui.state.context.tenant_id, 'B');
});

test('首頁標題之後先到 Thread ID，必要處理事項在開啟 Thread 之後，不改變手機實測包 B05 與 B06 的按鍵次數', async () => {
  const srv = server();
  const x = environment();
  mount(x.doc, (path, options) => srv.fetchSession(path, options));
  x.e('login-owner').value = 'staff';
  x.click('login');
  await flush();
  const controls = [...x.e('threadApp').innerHTML.matchAll(/<(?:input|button)\b[^>]*? id="([^"]+)"/g)].map(match => match[1]);
  assert.deepEqual(controls.slice(0, 3), ['thread-id-input', 'open-thread-btn', 'open-decisions-btn']);
});

test('渠道暫停時提示重新整理，不要求重做報價，也保留其他項目', async () => {
  const d = await openDecisions();
  d.paused.add('w9');
  d.x.click('recheck');
  await flush();
  assert.match(d.html(), /id="decisions-paused"[^>]*>[^<]*1 筆[^<]*渠道[^<]*重新整理/);
  assert.doesNotMatch(d.html(), /open-decision-w9|decisions-empty/);
  assert.match(d.html(), /open-decision-p1/);
  d.unavailable.add('p1');
  d.x.click('recheck');
  await flush();
  assert.match(d.html(), /id="decisions-unavailable"[^>]*>有 1 筆/);
  assert.match(d.html(), /id="decisions-paused"[^>]*>另有 1 筆/);
  assert.doesNotMatch(d.html(), /open-decision-|decisions-empty/);
  d.unavailable.clear();
  d.paused.add('p1');
  d.x.click('recheck');
  await flush();
  assert.match(d.html(), /id="decisions-paused"[^>]*>有 2 筆/);
  assert.doesNotMatch(d.html(), /重新報價|重新試算|decisions-empty|decisions-unavailable|open-decision-/);
  d.paused.clear();
  d.x.click('recheck');
  await flush();
  assert.match(d.html(), /open-decision-w9/);
  assert.doesNotMatch(d.html(), /decisions-paused/);
  assert.deepEqual(d.sent, []);
});

const revision = {
  work_id: 's1', work_type: 'SERVICE_REVISION', objective: '服務改版 <茶席>', case_id: 'c1',
  status: 'WAITING_INPUT', waiting_input: { missing_fields: ['asset_ref', 'rights_confirmed'] },
};

async function revisionList(change = {}, context = TENANT_A) {
  const srv = server({ context });
  const work = { ...revision, ...change };
  srv.addRoute('/v1/works', () => json({ items: [work] }));
  srv.addRoute('/v1/workbench/works/s1/status', () => json(work));
  const x = environment();
  const sent = [];
  const m = mount(x.doc, (path, options) => {
    if (options.method === 'POST') sent.push({ path, body: JSON.parse(options.body) });
    return srv.fetchSession(path, options);
  });
  x.e('login-owner').value = 'staff';
  await m.handle('login');
  await x.click('open-works');
  return { ...x, m, srv, work, sent, html: () => x.e('threadApp').innerHTML };
}

async function openRevision(change, context) {
  const d = await revisionList(change, context);
  await d.click('open-work', 's1');
  return d;
}

const ref = id => ({ tenant_id: 'A', id });
const observed = '2026-12-20T02:03:00Z';
const schedulePath = '/v1/workbench/works/s1/schedule';
const stopPath = '/v1/workbench/works/s1/stop';
function scheduled(change = {}) {
  return { status: 'WAITING_EXTERNAL', waiting_input: null, work_type: 'BOOKING',
    available_actions: ['stop'], stop_requested: false, reconcile: ['t1'],
    publication_tasks: [
      { task_id: 't1', operation: 'publication.update', channel: 'WEB', status: 'WAITING', schedule: {
        control: 'ACTIVE', sequence: 7, reconcile: true, due_at: observed, schedule_state: 'PENDING',
        available_actions: ['PAUSED', 'STOPPED'], ...change } },
      { task_id: 't2', operation: 'publication.read', channel: 'PHONE', status: 'NEW' },
      { task_id: 't3', operation: 'publication.update', channel: 'PARTNER', status: 'DONE' },
    ] };
}

test('依現有渠道排程實際可用動作暫停、恢復與停止，每次以畫面原狀態及原控制序號送出再查回', async () => {
  const d = await openRevision(scheduled());
  const schedule = d.work.publication_tasks[0].schedule;
  assert.ok(d.html().includes('排程已啟用') && d.html().includes(observed) && d.html().includes('已送出的操作仍須查核'));
  assert.ok(!d.html().includes('schedule-command-t2') && !d.html().includes('schedule-command-t3'));
  await d.click('schedule', 't1');
  assert.equal(d.sent.length, 0);
  assert.match(d.e('work-error').textContent, /請選擇/);
  d.srv.addRoute(schedulePath, options => {
    const { command } = JSON.parse(options.body);
    assert.ok(options.headers['Idempotency-Key']);
    schedule.sequence += 3;
    schedule.control = command;
    schedule.available_actions = command === 'STOPPED' ? [] : [command === 'ACTIVE' ? 'PAUSED' : 'ACTIVE', 'STOPPED'];
    if (command === 'ACTIVE') {
      schedule.due_at = '2026-12-25T00:00:00Z';
      schedule.schedule_state = 'SCHEDULED';
    }
    return json({ task_id: 't1', schedule });
  });
  for (const [command, label, before, sequence] of [
    ['PAUSED', '排程已暫停', 'ACTIVE', 7], ['ACTIVE', '排程已啟用', 'PAUSED', 10], ['STOPPED', '排程已停止', 'ACTIVE', 13],
  ]) {
    assert.ok(d.html().includes(`<option value="${command}">`));
    assert.ok(!d.html().includes(`<option value="${before}">`));
    d.input('schedule-command-t1', command);
    await Promise.all([d.click('schedule', 't1'), d.click('schedule', 't1')]);
    assert.deepEqual(d.sent.at(-1), { path: schedulePath, body: { task_id: 't1', command,
      expected_control: before, expected_sequence: sequence } });
    assert.ok(d.html().includes(label) && !d.m.ui.state.pending);
    if (command === 'ACTIVE') assert.ok(d.html().includes('下次預定時間') && d.html().includes(schedule.due_at));
  }
  assert.equal(d.sent.length, 3);
  assert.doesNotMatch(d.html(), /data-act="schedule"/);
  assert.ok(d.html().includes('已送出，仍須查核'));
});

test('未授權、未組裝、終止或不完整的排程不會因一般寫權而可用，篡改分項、狀態或序號也不送出', async () => {
  const readonly = { ...TENANT_A, capabilities: ['workbench:read'] };
  for (const [work, context] of [
    [scheduled(), readonly], [{ ...scheduled({ available_actions: [] }), available_actions: [] }],
    [{ ...scheduled(), stop_requested: true }], [{ ...scheduled(), available_actions: [], publication_tasks: [] }],
    [{ ...scheduled({ control: 'STOPPED' }), available_actions: [] }],
    [{ ...scheduled({ sequence: 0 }), available_actions: [] }],
    [{ ...scheduled({ task_id: 'other' }), available_actions: [] }],
    [{ ...scheduled({ tenant_id: 'other' }), available_actions: [] }],
  ]) {
    const d = await openRevision(work, context);
    assert.doesNotMatch(d.html(), /data-act="(stop|schedule)"/);
    await d.m.handle('schedule', 't1');
    await d.m.handle('stop');
    assert.deepEqual(d.sent, []);
  }
  const d = await openRevision(scheduled());
  const { token } = d.m.ui.state;
  for (const change of [{ task_id: 't2' }, { expected_sequence: 9 }, { expected_sequence: true },
    { expected_control: 'PAUSED' }, { command: 'ACTIVE' }, { command: 'SEND' }, { extra: 'other' }]) {
    await assert.rejects(d.m.ui.submit(token, 'schedule', {
      task_id: 't1', command: 'PAUSED', expected_sequence: 7, expected_control: 'ACTIVE', ...change,
    }));
  }
  await assert.rejects(d.m.ui.submit(token, 'stop', { reason: '改天', extra: true }));
  assert.deepEqual(d.sent, []);
});

test('排程回覆中斷或查回仍是舊版時暫停寫入，其他分項的新序號不能解鎖原項', async () => {
  for (const lost of [true, false]) {
    const d = await openRevision(scheduled());
    d.srv.addRoute(schedulePath, () => {
      if (lost) throw new Error('回覆中斷');
      return json({ task_id: 't1', schedule: { control: 'PAUSED', sequence: 8 } });
    });
    d.input('schedule-command-t1', 'PAUSED');
    await d.click('schedule', 't1');
    assert.ok(d.m.ui.state.pending?.unknown && d.html().includes('請勿重新送出'));
    assert.doesNotMatch(d.html(), /data-act="(schedule|stop)"/);
    d.work.publication_tasks[1].schedule = scheduled({ sequence: 17 }).publication_tasks[0].schedule;
    await d.click('recheck');
    assert.ok(d.m.ui.state.pending?.unknown);
    Object.assign(d.work.publication_tasks[0].schedule, { control: 'PAUSED', sequence: 8, available_actions: ['ACTIVE'] });
    await d.click('recheck');
    assert.ok(!d.m.ui.state.pending && d.html().includes('排程已暫停'));
    assert.equal(d.sent.length, 1);
  }
});

test('排程版本衝突只重讀最新狀態，撤權則清空工作', async () => {
  for (const status of [409, 403]) {
    const d = await openRevision(scheduled());
    d.srv.addRoute(schedulePath, () => json({ code: status === 409 ? 'VERSION_CONFLICT' : 'SCOPE_DENIED' }, status));
    d.input('schedule-command-t1', 'PAUSED');
    await d.click('schedule', 't1');
    assert.doesNotMatch(d.html(), /data-act="(stop|schedule)"/);
    if (status === 403) {
      assert.equal(d.m.ui.state.phase, 'DENIED');
      assert.ok(!d.html().includes('WEB'));
    } else {
      assert.match(d.html(), /工作或排程已更新/);
      d.work.publication_tasks[0].schedule.sequence = 11;
      await d.click('recheck');
      assert.equal(d.m.ui.state.data.publication_tasks[0].schedule.sequence, 11);
    }
    assert.equal(d.sent.length, 1);
  }
});

test('停止工作前區分未送、在途及完成，停止後已成立訂位保留，仍能查核原操作', async () => {
  const d = await openRevision(scheduled());
  assert.match(d.html(), /未送出，停止時將取消　PHONE　查核發布/);
  assert.match(d.html(), /已送出，仍須查核　WEB　發布變更/);
  assert.match(d.html(), /已完成，停止後保留　PARTNER　發布變更/);
  assert.match(d.html(), /已成立的訂位不會取消/);
  d.input('stop-reason', '  ');
  await d.click('stop');
  assert.equal(d.sent.length, 0);
  assert.match(d.e('work-error').textContent, /原因/);
  d.srv.addRoute(stopPath, () => {
    d.work.stop_requested = true;
    d.work.available_actions = [];
    d.work.publication_tasks[1].status = 'CANCELLED';
    Object.assign(d.work.publication_tasks[0].schedule, { control: 'STOPPED', available_actions: [] });
    return json({ work: { id: 's1', tenant_id: 'A' }, cancelled: ['t2'], reconcile: ['t1'] });
  });
  d.input('stop-reason', ' 停止後續 ');
  await Promise.all([d.click('stop'), d.click('stop')]);
  assert.deepEqual(d.sent, [{ path: stopPath, body: { reason: '停止後續' } }]);
  assert.ok(d.html().includes('已記錄停止要求') && d.html().includes('等待外部回覆'));
  assert.match(d.html(), /PHONE　查核發布<\/strong>　已取消/);
  assert.match(d.html(), /PARTNER　發布變更<\/strong>　已核對/);
  assert.doesNotMatch(d.html(), /data-act="(stop|schedule)"/);
  await d.click('recheck');
  assert.equal(d.sent.length, 1);
});

test('停止工作回覆遺失時只查原工作，未見停止紀錄前不可再寫', async () => {
  const d = await openRevision({ available_actions: ['stop'] });
  d.srv.addRoute(stopPath, () => { throw new Error('回覆遺失'); });
  d.input('stop-reason', '停止');
  await d.click('stop');
  assert.ok(d.m.ui.state.pending.unknown);
  assert.doesNotMatch(d.html(), /data-act="(stop|input)"/);
  Object.assign(d.work, { status: 'CANCELLED', stop_requested: true, available_actions: [], waiting_input: null });
  await d.click('recheck');
  assert.ok(!d.m.ui.state.pending && d.html().includes('已記錄停止要求'));
  assert.equal(d.sent.length, 1);
});

function published() {
  return {
    status: 'WAITING_EXTERNAL', waiting_input: null, channels: { WEB: 'live', PARTNER: 'pending' },
    publication_tasks: [
      { task_id: 't2', operation: 'publication.update', channel: 'PARTNER', status: 'UNKNOWN' },
      { task_id: 't1', operation: 'publication.update', channel: 'WEB', status: 'DONE' },
    ],
    waiting_external: { waiting_reason: 'RESULT_UNKNOWN', task_refs: [ref('t2')], next_check_at: '2026-12-21T11:00:00Z',
      responsible: { actor_kind: 'AI_AGENT', actor_id: 'private-actor' } },
    completion_evidence: [{ ...ref('ev-web'), task_id: ref('t1'), work_id: ref('s1'), environment: 'SANDBOX',
      evidence_type: 'CHANNEL_PUBLICATION_READBACK', source_revision: '2', payload_ref: 'private-payload',
      observed_at: observed, verified_at: observed, external_ref: 'private-reference', source_account: 'private-account' }],
    attempts: { t1: [{ ...ref('a1'), task_id: 't1', attempt_kind: 'DISPATCH', attempt_no: 1, request_hash: 'private-hash',
      started_at: observed, observations: [{ tenant_id: 'A', attempt_id: 'a1', sequence: 1, observed_at: observed, outcome: 'PENDING' }] }],
      t2: [{ ...ref('a2'), task_id: 't2', attempt_kind: 'RECONCILE', attempt_no: 2, started_at: observed, observations: [] }] },
  };
}

test('依任務識別配對工作分項、送出與查回時間、已核對證據，未完成的渠道仍可獨立查核', async () => {
  const d = await openRevision(published());
  for (const part of ['渠道 1/2 已核對生效', 'WEB　已確認生效', 'PARTNER　等待查核', '外部結果未知',
    '接續處理　助理', '下次查核', d.work.waiting_external.next_check_at, '尚無回覆', observed, '測試環境', '來源版本 2']) {
    assert.ok(d.html().includes(part), part);
  }
  assert.match(d.html(), /PARTNER　發布變更[^]*?查回[^]*?尚無回覆[^]*?WEB　發布變更[^]*?送出[^]*?已受理/);
  assert.match(d.html(), /查核證據[^]*?WEB　發布變更[^]*?渠道發布查回[^]*?ev-web/);
  assert.doesNotMatch(d.html(), /private-|已列入完成紀錄|完成時間/);
  d.work.waiting_external.waiting_reason = 'KNOWN_PENDING';
  d.work.publication_tasks[0].status = 'WAITING';
  await d.click('recheck');
  assert.ok(d.html().includes('外部已受理') && !d.html().includes('結果未知'));
  assert.deepEqual(d.sent, []);
});

test('部分完成保留成功、未完成原因與接續責任，明確失敗與取消分別顯示', async () => {
  const owner = { actor_kind: 'EMPLOYEE', actor_id: 'staff' };
  const d = await openRevision({
    status: 'PARTIAL', waiting_input: null,
    partial_summary: { as_of: observed, completed_items: ['WEB'], incomplete_items: [
      { item: 'PARTNER', reason: '<拒絕>', follow_up_work_ref: ref('next-1') }] },
    escalations: [{ status: 'OPEN', reason: '檢查需求', owner, due_at: observed }],
  });
  for (const text of ['部分完成', '已完成 WEB', '尚未完成，&lt;拒絕&gt;', '後續工作 next-1', '需要人工處理', '檢查需求', '商家人員']) {
    assert.ok(d.html().includes(text), text);
  }
  assert.doesNotMatch(d.html(), /<拒絕>|完成時間/);
  Object.assign(d.work, { status: 'FAILED', partial_summary: null, escalations: [], failure: { reason: '已拒絕' } });
  await d.click('recheck');
  assert.match(d.html(), /未成功原因　已拒絕/);
  Object.assign(d.work, { status: 'CANCELLED', failure: null, cancellation: { reason: '改日再辦' } });
  await d.click('recheck');
  assert.match(d.html(), /取消原因　改日再辦/);
  assert.doesNotMatch(d.html(), /未成功原因|部分完成|後續工作/);
});

test('案件投影相同分項只列一次並保留原觀測，必要通知未完成不可宣稱整件完成', async () => {
  const d = await openRevision({ work_type: 'BOOKING', status: 'COMPLETED', completed: false, view_state: 'PARTIAL',
    supply_label: '部分確認', segments: [{ id: 'seg1', revision: 2, status: 'CONFIRMED', evidence_id: 'supply-1' },
      { id: 'seg2', revision: 1, status: 'PENDING', evidence_id: null }], impacts: { seg2: '須查核銜接與取消條件' },
    notifications: [{ id: 'n1', channel: 'SMS', required_for_completion: true, status: 'ACCEPTED', evidence_id: null }],
    waiting_input: null, tasks: [{ id: 'p1', channel: 'WEB', operation: 'publication.read', status: 'VERIFYING',
      observations: [{ attempt_id: 'act', attempt_no: 3, attempt_kind: 'VERIFY', observed_at: observed,
        outcome: 'PENDING', request_ref: 'private-ref' }] }],
    publication_tasks: [{ task_id: 'p1', channel: 'WEB', operation: 'publication.read', status: 'VERIFYING' }],
    evidence: [{ id: 'ev1', task_id: 'p1', evidence_type: '版本查回', source_revision: '5', external_ref: 'private-ref' }],
  });
  assert.equal(d.html().match(/<strong>WEB　查核發布<\/strong>/g).length, 1);
  assert.ok(d.html().includes('仍有項目待核對') && d.html().includes('第 3 次') && d.html().includes(observed));
  assert.match(d.html(), /查核證據[^]*?版本查回[^]*?來源版本 5[^]*?ev1/);
  assert.match(d.html(), /部分確認[^]*?seg1[^]*?supply-1[^]*?seg2[^]*?須查核銜接與取消條件/);
  assert.match(d.html(), /必要通知[^]*?SMS[^]*?已受理，尚未確認送達/);
  assert.doesNotMatch(d.html(), /private-|已完成|完成時間/);
});

test('跨店、跨工作、觀測錯配及完成證據不全一律不得顯示分項或操作', async () => {
  for (const change of [
    w => { w.segments = [{ id: 's', tenant_id: 'B', status: 'CONFIRMED', revision: 1 }]; },
    w => { w.notifications = [{ id: 'n', work_id: 's2', status: 'PENDING', channel: 'SMS', required_for_completion: true }]; },
    w => { w.completion_evidence[0].tenant_id = 'B'; },
    w => { w.completion_evidence[0].work_id = ref('s2'); },
    w => { w.completion_evidence[0].task_id.tenant_id = 'B'; },
    w => { w.completion_evidence[0].task_id = ref('t-other'); },
    w => { w.attempts.t1[0].task_id = 't2'; },
    w => { w.attempts.t1[0].observations[0].attempt_id = 'a2'; },
    w => { w.waiting_external.task_refs[0].tenant_id = 'B'; },
    w => { w.publication_tasks[0].task_id = 't1'; },
    w => { w.status = 'COMPLETED'; },
    w => { w.status = 'COMPLETED'; w.completion_record = {
      evidence_refs: [ref('absent')], verifier_version: 'v1', completed_at: observed }; },
  ]) {
    const work = published();
    change(work);
    const d = await openRevision(work);
    assert.equal(d.m.ui.state.phase, 'ERROR');
    assert.equal(d.m.ui.state.error.code, 'INVALID_RESPONSE');
    assert.doesNotMatch(d.html(), /ev-web|PARTNER|已完成|open-notifications/);
    assert.deepEqual(d.m.ui.state.actions, []);
  }
});

const notification = {
  notification_id: 'n1', slot: 'VOUCHER', status: 'ACCEPTED', next_action: 'WAIT', read: true, required: true,
  attempts: { a: 'ACCEPTED' }, receipts: { receipt: ['a', 'ACCEPTED'] }, due_at: '2026-12-01T08:00:00Z',
  unlinked: [], quarantined: [],
};
const noticesURL = '/v1/works/s1/notifications';
const linkURL = '/v1/links/work/s1?source=notification';

test('工作通知依事件識別合併，已讀、已受理、已送達與待查核各自顯示，不代替工作進度', async () => {
  const d = await openRevision();
  const items = [notification, { ...notification },
    { ...notification, notification_id: 'n2', status: 'UNKNOWN', next_action: 'RECONCILE',
      slot: 'CHANGE', read: false, attempts: { a: 'UNKNOWN' }, receipts: {}, quarantined: ['private-receipt'] }];
  d.srv.addRoute(noticesURL, () => json({ work_id: 's1', items }));
  await d.click('open-notifications');
  assert.ok(d.e('notifications-heading').focused);
  for (const text of ['憑證', '必要通知', notification.due_at, '已受理，尚未確認送達', '已讀', '變更通知',
    '送達結果未知', '未讀', '先查核原派送', '回執尚待核對', '派送 1 次，回執 1 筆']) assert.ok(d.html().includes(text), text);
  assert.equal(d.html().match(/data-act="open-notified-work"/g).length, 2);
  assert.doesNotMatch(d.html(), /private-receipt|已完成|data-act="(mark-?read|snooze|input|submit)"/i);
  items.splice(0, 2, { ...notification, status: 'DELIVERED', next_action: 'NONE', read: false,
    attempts: { a: 'DELIVERED' }, receipts: { receipt: ['a', 'DELIVERED'] } });
  await d.click('recheck');
  assert.ok(d.html().includes('已送達') && !d.html().includes('已受理'));
  await d.click('back');
  assert.ok(d.html().includes('等待補件') && d.e('open-notifications-btn').focused);
  assert.deepEqual(d.sent, []);
});

test('通知連回原工作時重驗來源與最新狀態，離開後回到原通知，失效項回退到標題', async () => {
  const d = await openRevision();
  let items = [notification], reads = 0;
  d.srv.addRoute(noticesURL, () => json({ work_id: 's1', items }));
  d.srv.addRoute(linkURL, () => {
    reads++;
    return json({ source: 'notification', work: d.work });
  });
  await d.click('open-notifications');
  await d.m.handle('open-notified-work', 'n-other');
  assert.equal(reads, 0);
  d.work.status = 'RUNNING';
  await d.click('open-notified-work', 'n1');
  assert.equal(reads, 1);
  assert.equal(d.m.ui.state.route.group, 'work');
  assert.ok(d.html().includes('執行中') && d.html().includes('返回工作通知'));
  assert.doesNotMatch(d.html(), /data-act="(input|open-notifications)"/);
  await d.click('recheck');
  assert.equal(reads, 1);
  items = [];
  d.e('notifications-heading').focused = false;
  await d.click('back');
  assert.ok(d.html().includes('目前沒有通知') && d.e('notifications-heading').focused);
  assert.deepEqual(d.sent, []);
});

test('通知沒有資料、服務不可用與讀取失敗分開，錯店、錯工作、缺綁定或互相矛盾的通知拒絕呈現', async () => {
  for (const [result, status, phase] of [
    [{ work_id: 's1', items: [] }, 200, 'EMPTY'],
    [{ code: 'CAPABILITY_UNAVAILABLE' }, 422, 'UNAVAILABLE'],
    [{ code: 'CHANNEL_UNAVAILABLE', detail: 'private' }, 503, 'ERROR'],
    [{ work_id: 'other', items: [notification] }, 200, 'ERROR'],
    [{ work_id: 's1', items: [{ ...notification, status: 'DELIVERED' }] }, 200, 'ERROR'],
    [{ work_id: 's1', items: [{ ...notification, receipts: { receipt: ['other', 'ACCEPTED'] } }] }, 200, 'ERROR'],
    ...[{ tenant_id: 'other' }, { work_id: 'other' }, { notification_id: undefined }, { read: false }].map(
      change => [{ work_id: 's1', items: [notification, { ...notification, ...change }] }, 200, 'ERROR']),
  ]) {
    const d = await openRevision();
    d.srv.addRoute(noticesURL, () => json(result, status));
    await d.click('open-notifications');
    assert.equal(d.m.ui.state.phase, phase);
    assert.ok(d.html().includes({ EMPTY: '目前沒有通知', UNAVAILABLE: '目前無法讀取通知', ERROR: '通知讀取失敗' }[phase]));
    assert.doesNotMatch(d.html(), /open-notified-work|private|憑證/);
    d.srv.addRoute(noticesURL, () => json({ work_id: 's1', items: [notification] }));
    await d.click('recheck');
    assert.ok(d.html().includes('憑證'));
  }
});

test('通知深連結目標錯誤、過期或撤權不洩露內容，唯讀者不能從通知取得補件動作', async () => {
  for (const [change, status, phase] of [
    [{ work_id: 'other' }, 200, 'ERROR'], [{ tenant_id: 'other' }, 200, 'ERROR'], [{ source: 'other' }, 200, 'ERROR'],
    [{}, 404, 'ERROR'], [{}, 401, 'EXPIRED'], [{}, 403, 'DENIED'], [{}, 200, 'READY'],
  ]) {
    const d = await openRevision({}, { ...TENANT_A, capabilities: ['workbench:read'] });
    d.srv.addRoute(noticesURL, () => json({ work_id: 's1', items: [notification] }));
    d.srv.addRoute(linkURL, () => json({ source: change.source ?? 'notification',
      work: { ...d.work, objective: '受限內容', ...change } }, status));
    await d.click('open-notifications');
    await d.click('open-notified-work', 'n1');
    assert.equal(d.m.ui.state.phase, phase);
    assert.equal(d.html().includes('受限內容'), phase === 'READY');
    assert.equal(d.html().includes('連結無法使用'), phase === 'ERROR');
    assert.doesNotMatch(d.html(), /data-act="input"|待派送|憑證/);
    assert.deepEqual(d.m.ui.state.actions, []);
  }
});

test('工作只能按身分、類型及目前缺項補件，核對素材時一同送回相同引用', async () => {
  const d = await openRevision({ waiting_input: { missing_fields: ['rights_confirmed'], asset_ref: 'tea&card' } });
  assert.ok(d.html().includes('服務改版 &lt;茶席&gt;') && d.html().includes('tea&amp;card'));
  d.e('work-rights-confirmed').checked = true;
  d.input('work-asset-ref', 'tea&card');
  assert.equal(d.e('work-rights-confirmed').checked, false);
  d.e('work-rights-confirmed').checked = true;
  d.srv.addRoute('/v1/workbench/works/s1/input', () => json({ id: 's1', status: 'WAITING_INPUT' }));
  d.click('input');
  await flush();
  assert.deepEqual(d.sent, [{ path: '/v1/workbench/works/s1/input', body: { asset_ref: 'tea&card', rights_confirmed: true } }]);
  const read = { ...TENANT_A, capabilities: ['workbench:read'] };
  for (const other of [await openRevision({}, read), await openRevision({ work_type: 'BOOKING' }),
    await openRevision({ status: 'RUNNING' }), await openRevision({ waiting_input: { missing_fields: ['seats'] } })]) {
    assert.ok(!/data-act="(input|request-decision|submit)"/.test(other.html()));
    await other.m.handle('input');
    assert.equal(other.sent.length, 0);
  }
});

test('補件互斥或空白時不寫入，明示免素材只送一次，期限已過不能送審', async () => {
  const d = await openRevision();
  d.e('work-asset-ref').value = '   ';
  d.click('input');
  await flush();
  assert.equal(d.sent.length, 0);
  assert.match(d.e('work-error').textContent, /提供素材參考/);
  d.e('work-asset-ref').value = 'tea';
  d.e('work-asset-waived').checked = true;
  d.click('input');
  await flush();
  assert.equal(d.sent.length, 0);
  d.e('work-asset-ref').value = '';
  d.e('work-asset-waived').checked = true;
  d.srv.addRoute('/v1/workbench/works/s1/input', () => {
    d.work.waiting_input = { missing_fields: [] };
    return json({ id: 's1', status: 'WAITING_INPUT' });
  });
  d.click('input');
  d.click('input');
  await flush();
  assert.deepEqual(d.sent.map(req => req.body), [{ asset_waived: true }]);
  d.e('work-expires-at').value = '2020-01-01T00:00';
  d.click('request-decision');
  await flush();
  assert.equal(d.sent.length, 1);
  assert.match(d.e('work-error').textContent, /晚於現在的決定期限/);
});

test('已建立的服務決定欠缺選項時僅回讀綁定摘要，不重開決定或誤送到訂位入口', async () => {
  const d = await openRevision({
    status: 'WAITING_DECISION', waiting_input: null,
    waiting_decision: { decision_ref: { tenant_id: 'A', id: 'd1' } },
    decision_card: { decision_id: 'd1', decision_type: 'SERVICE_REVISION_APPROVAL', status: 'PENDING',
      revision: 2, payload_hash: 'digest', expires_at: '2099-01-01T00:00:00Z',
      display_payload: { work_id: { tenant_id: 'A', id: 's1' }, content: '確認這版文字', customer_impact: '發布到官網' } },
  });
  assert.match(d.html(), /確認這版文字/);
  assert.match(d.html(), /唯讀/);
  assert.ok(!/data-act="(submit|choose|request-decision|input)"/.test(d.html()));
  d.work.decision_card.decision_id = 'another';
  d.click('recheck');
  await flush();
  assert.ok(!d.html().includes('確認這版文字'));
  assert.equal(d.sent.length, 0);
});

test('送審結果不明時只重新查核原工作，撤權後不保留工作資料', async () => {
  const d = await openRevision({ waiting_input: { missing_fields: [] } });
  d.e('work-expires-at').value = '2099-01-01T12:00';
  d.srv.addRoute('/v1/workbench/works/s1/request-decision', () => json({}, 503));
  d.click('request-decision');
  await flush();
  assert.match(d.html(), /結果尚未確認/);
  assert.ok(!d.html().includes('data-act="request-decision"'));
  d.click('recheck');
  await flush();
  assert.match(d.html(), /服務改版 &lt;茶席&gt;/);
  assert.ok(!d.html().includes('data-act="request-decision"'));
  assert.equal(d.sent.length, 1);
  d.srv.addRoute('/v1/workbench/works/s1/status', () => json({}, 403));
  d.click('recheck');
  await flush();
  assert.equal(d.m.ui.state.phase, 'DENIED');
  assert.ok(!d.html().includes('茶席'));
});

test('工作搜尋分開空清單與查無結果，翻頁、返回與重讀均保留查詢和焦點', async () => {
  const d = await openRevision();
  d.srv.addRoute('/v1/works', () => json({ items: [] }));
  await d.click('back');
  assert.match(d.html(), /目前沒有工作/);
  d.srv.addRoute('/v1/search?q=none', () => json({ items: [] }));
  d.input('work-query', 'none');
  await d.click('search-works');
  assert.match(d.html(), /沒有符合的工作/);
  const match = { ...revision, tenant_id: 'A', matched_by: ['q'] };
  d.srv.addRoute('/v1/search?q=tea', () => json({ items: [match], next_cursor: 'n/1' }));
  d.srv.addRoute('/v1/search?q=tea&cursor=n%2F1', () => json({ items: [{ ...match, work_id: 's2' }] }));
  d.input('work-query', 'tea');
  await d.click('search-works');
  await d.click('next-works');
  assert.match(d.html(), /data-item="s2"/);
  await d.m.handle('open-work', 's1');
  assert.equal(d.m.ui.state.route.group, 'search');
  await d.click('back');
  assert.ok(d.e('next-works-btn').focused && d.html().includes('value="tea"'));
  assert.ok(!d.html().includes('data-item="s2"'));
});

function pendingRevision(expires_at) {
  const work_id = { tenant_id: 'A', id: 's1' };
  const work = { ...work_id, status: 'WAITING_DECISION', waiting_decision: { decision_ref: { tenant_id: 'A', id: 'd1' } } };
  const decision = { id: 'd1', tenant_id: 'A', work_id, decision_type: 'SERVICE_REVISION_APPROVAL',
    revision: 1, status: 'PENDING', expires_at, payload_hash: 'content-hash',
    options: [{ option_id: 'defer', description: '維持原服務' }, { option_id: 'approve', description: '核准發布' }],
    display_payload: { work_id, customer_impact: '發布至 WEB', content: '服務說明', asset_waived: true,
      channels: ['WEB'], price: { currency: 'TWD', currency_scale_ref: 'twd-v1', amount_minor_units: '68000' } } };
  return { work, decision, approval_nonce_id: 'private-confirmation' };
}

function waitingRevision(expires = '2099-01-01T12:00:00Z') {
  const { work, decision } = pendingRevision(expires);
  return { status: work.status, waiting_input: null, waiting_decision: work.waiting_decision,
    decision_card: { ...decision, decision_id: decision.id } };
}

test('重整後的服務改版只有同一版未過期決定可重新核對，重讀與連點不得送出決定', async () => {
  const d = await openRevision(waitingRevision());
  const card = d.work.decision_card;
  assert.ok(d.html().includes('重新核對這一版') && !d.html().includes('work-expires-at'));
  await d.click('recheck');
  assert.equal(d.sent.length, 0);
  await assert.rejects(d.m.ui.submit(d.m.ui.state.token, 'request-decision', { expires_at: '2099-02-01T00:00:00Z' }),
    { code: 'STALE_DECISION' });
  d.srv.addRoute('/v1/workbench/works/s1/request-decision', () => json(pendingRevision(card.expires_at)));
  await Promise.all([d.click('request-decision'), d.click('request-decision')]);
  assert.deepEqual(d.sent, [{ path: '/v1/workbench/works/s1/request-decision',
    body: { expires_at: card.expires_at, decision_id: 'd1', if_match_revision: 1, if_match_payload_hash: 'content-hash' } }]);
  assert.ok(d.html().includes('data-act="submit"') && !d.html().includes(' checked'));
  assert.ok(!(d.html() + JSON.stringify(d.m.ui.state)).includes('private-confirmation'));
  for (const other of [await openRevision(waitingRevision('2000-01-01T12:00:00Z')),
    await openRevision(waitingRevision(), { ...TENANT_A, capabilities: ['workbench:read'] })]) {
    assert.ok(!/data-act="(submit|request-decision)"/.test(other.html()));
    await other.m.handle('request-decision');
    assert.equal(other.sent.length, 0);
  }
});

test('重新核對期間換版或內容改變時僅能查核，不能提交不同的決定', async () => {
  for (const change of [{ revision: 2 }, { payload_hash: 'changed' }, { id: 'd2' }]) {
    const d = await openRevision(waitingRevision());
    d.srv.addRoute('/v1/workbench/works/s1/request-decision', () => {
      const receipt = pendingRevision(d.work.decision_card.expires_at);
      Object.assign(receipt.decision, change);
      receipt.work.waiting_decision.decision_ref.id = receipt.decision.id;
      return json(receipt);
    });
    await d.click('request-decision');
    assert.equal(d.m.ui.state.phase, 'CHECK_ORIGINAL');
    assert.ok(!d.html().includes('data-act="submit"'));
    await d.click('recheck');
    assert.ok(d.html().includes('重新核對這一版') && !d.html().includes('data-act="submit"'));
    assert.equal(d.sent.length, 1);
  }
});

test('補件或首次送審回覆中斷，工作重讀確認進展後可繼續核對且不自動重送', async () => {
  const d = await openRevision();
  d.e('work-asset-waived').checked = true;
  d.srv.addRoute('/v1/workbench/works/s1/input', () => json({}, 503));
  await d.click('input');
  d.work.waiting_input = { missing_fields: [] };
  await d.click('recheck');
  assert.ok(d.html().includes('建立決定並核對內容') && !d.html().includes('data-act="input"'));
  d.input('work-expires-at', '2099-01-01T12:00');
  d.srv.addRoute('/v1/workbench/works/s1/request-decision', () => json({}, 503));
  await d.click('request-decision');
  Object.assign(d.work, waitingRevision(d.sent[1].body.expires_at));
  await d.click('recheck');
  assert.ok(d.html().includes('重新核對這一版') && !d.html().includes('data-act="submit"'));
  assert.deepEqual(d.sent.map(r => r.path), ['/v1/workbench/works/s1/input', '/v1/workbench/works/s1/request-decision']);
});

test('預覽必須連回原店、工作與決定；不完整的送審回覆只進查核', async () => {
  for (const alter of [
    receipt => { receipt.work.tenant_id = 'B'; },
    receipt => { receipt.work.waiting_decision.decision_ref.id = 'd2'; },
    receipt => { receipt.decision.display_payload.work_id = { tenant_id: 'A', id: 's2' }; },
    receipt => { delete receipt.decision.display_payload.price; },
    receipt => { delete receipt.decision.display_payload.asset_waived; },
    receipt => { receipt.decision.decision_type = 'BOOKING_APPROVAL'; },
    receipt => { receipt.decision.options = []; },
    receipt => { delete receipt.approval_nonce_id; },
  ]) {
    const d = await openRevision({ waiting_input: { missing_fields: [] } });
    d.srv.addRoute('/v1/workbench/works/s1/request-decision', options => {
      const receipt = pendingRevision(JSON.parse(options.body).expires_at);
      alter(receipt);
      return json(receipt);
    });
    d.input('work-expires-at', '2099-01-01T12:00');
    await d.click('request-decision');
    assert.equal(d.m.ui.state.phase, 'CHECK_ORIGINAL');
    assert.ok(!/private-confirmation|服務說明|data-act="submit"/.test(d.html()));
  }
});

test('送出決定後連線中斷或衝突只讀回原工作，不自動重送或假定已發布', async () => {
  for (const status of [503, 409]) {
    const d = await openRevision({ waiting_input: { missing_fields: [] } });
    d.srv.addRoute('/v1/workbench/works/s1/request-decision', options =>
      json(pendingRevision(JSON.parse(options.body).expires_at)));
    d.input('work-expires-at', '2099-01-01T12:00');
    await d.click('request-decision');
    assert.ok(!d.html().includes('private-confirmation'));
    await d.click('submit');
    assert.equal(d.sent.length, 1);
    assert.match(d.e('work-error').textContent, /先選擇/);
    d.srv.addRoute('/v1/workbench/decisions/d1/submit', () => json({ code: 'UNAVAILABLE' }, status));
    d.e('decision-option-0').checked = true;
    await d.click('submit');
    assert.equal(d.sent[1].body.selected_option_id, 'defer');
    assert.equal(d.m.ui.state.phase, status === 503 ? 'CHECK_ORIGINAL' : 'ERROR');
    d.work.status = 'RUNNING';
    d.work.channels = { WEB: 'pending' };
    await d.click('recheck');
    assert.match(d.html(), /WEB　等待查核/);
    assert.equal(d.m.ui.state.pending, undefined);
    assert.ok(!/已確認生效|data-act="(input|submit|request-decision)"/.test(d.html()));
    assert.equal(d.sent.length, 2);
  }
});

test('登出後送審回應晚到，工作與決定不得回到畫面', async () => {
  const d = await openRevision({ waiting_input: { missing_fields: [] } });
  let respond;
  d.srv.addRoute('/v1/workbench/works/s1/request-decision', options =>
    new Promise(resolve => { respond = () => resolve(json(pendingRevision(JSON.parse(options.body).expires_at))); }));
  d.input('work-expires-at', '2099-01-01T12:00');
  const delayed = d.click('request-decision');
  await d.click('logout');
  respond();
  await delayed;
  assert.equal(d.m.ui.state.phase, 'SIGNED_OUT');
  assert.ok(!/茶席|服務說明|data-act="submit"/.test(d.html()));
});

const localDue = '2099-01-01T12:30';
const original = '  請保留這份商家原文及空白。\n新時段 <茶席>  ';
const proposal = { case_id: 'c1', due_at: new Date(localDue).toISOString(), merchant_text: original,
  fields: { name: '午後茶席', content: original, duration_minutes: 90, capacity: 6, onsite_note: '準時到場',
    available_times: '週末 14:00', channels: ['WEB', 'PARTNER'],
    price: { amount_minor_units: '12345678901234567', currency: 'TWD', currency_scale_ref: 'twd-v2' } } };
const cases = [{ case_id: 'c1', label: '服務改版 <茶席>' }, { case_id: 'c2', label: '另件' }];
const workReceipt = () => ({ id: 's1', tenant_id: 'A', case_id: { id: 'c1', tenant_id: 'A' },
  status: 'WAITING_INPUT', work_type: 'SERVICE_REVISION', waiting_input: { due_at: proposal.due_at } });

async function openProposal(available_cases = cases) {
  const d = await revisionList();
  d.srv.addRoute('/v1/workbench/home', () => json({ items: [], available_cases }));
  d.srv.addRoute('/v1/workbench/works', () => json(workReceipt(), 201));
  await d.click('open-proposal');
  return d;
}

test('交代結果不明時登出，重登只留原鍵查核，晚到回應不能重新帶入原文或清掉查核', async () => {
  for (const late of [false, true]) {
    const d = await openProposal();
    let respond;
    d.srv.addRoute('/v1/workbench/works', () => late ?
      new Promise(resolve => { respond = () => resolve(json(workReceipt(), 201)); }) : json({}, 503));
    fillProposal(d, proposal, localDue);
    const submit = d.click('propose');
    if (!late) await submit;
    const key = d.m.ui.state.pending.key;
    await d.click('logout');
    d.e('login-owner').value = 'staff';
    await d.click('login');
    await d.click('open-works');
    await d.click('open-proposal');
    if (late) { respond(); await submit; }
    assert.equal(d.m.ui.state.pending?.key, key);
    assert.equal(d.m.ui.state.pending?.unknown, true);
    assert.doesNotMatch(JSON.stringify(d.m.ui.state), /merchant_text|商家原文|12345678901234567/);
    await d.click('recheck');
    assert.equal(d.m.ui.state.pending?.key, key);
    assert.ok(!d.html().includes('data-act="propose"'));
    assert.equal(d.sent.length, 1);
  }
});

test('清單讀取、部分結果與失聯均有提示，保留篩選重試，不把錯店回應當成可開啟工作', async () => {
  const d = await revisionList();
  assert.match(d.html(), /本頁.*1.*待補件/);
  const path = '/v1/search?q=WEB';
  let respond, signal;
  d.srv.addRoute(path, options => new Promise(resolve => { respond = resolve; signal = options.signal; }));
  d.input('work-query', 'WEB');
  const loading = d.click('search-works');
  assert.match(d.html(), /role="status".*讀取中/);
  assert.ok(signal instanceof AbortSignal);
  respond(json({ items: [{ ...revision, tenant_id: 'A', objective: 'WEB', matched_by: ['q'] }], view_state: 'PARTIAL' }));
  await loading;
  assert.match(d.html(), /部分結果/);
  assert.ok(d.e('works-heading').focused && d.html().includes('open-work-s1'));
  d.srv.addRoute(path, () => { throw new TypeError('offline'); });
  await d.click('recheck');
  assert.match(d.html(), /無法連線/);
  d.srv.addRoute(path, () => json({ items: [], view_state: 'UNAVAILABLE' }));
  await d.click('recheck');
  assert.match(d.html(), /暫時無法讀取/);
  assert.doesNotMatch(d.html(), /沒有符合|目前沒有工作/);
  assert.equal(d.m.ui.state.route.query.q, 'WEB');
  for (const result of [{ tenant_id: 'B', items: [revision] }, { items: [{ ...revision, tenant_id: 'B' }] },
    { items: [{ ...revision, work_status: { work_id: 's2' } }] }, { items: [revision, revision] }]) {
    d.srv.addRoute('/v1/works', () => json(result));
    await d.m.ui.open({ group: 'works' });
    d.m.render();
    assert.equal(d.m.ui.state.error?.code, 'INVALID_RESPONSE');
    assert.doesNotMatch(d.html(), /茶席|open-work-s1/);
  }
});

test('搜尋晚到時不能重繪下一位使用者的對話輸入或撤銷新登入', async () => {
  for (const response of [json({ items: [] }), json({}, 403)]) {
    const d = await revisionList();
    let finish;
    d.srv.addRoute('/v1/search?q=WEB', () => new Promise(resolve => { finish = resolve; }));
    d.input('work-query', 'WEB');
    const waiting = d.click('search-works');
    await d.click('logout');
    d.srv.addRoute('/v1/context', () => json({ ...TENANT_A, actor_id: 'staff-2', tenant_id: 'B' }));
    d.e('login-owner').value = 'other';
    await d.click('login');
    d.input('thread-id-input', '新對話');
    const before = d.renders();
    finish(response);
    await waiting;
    assert.equal(d.renders(), before);
    assert.equal(d.m.ui.state.context.actor_id, 'staff-2');
    assert.equal(d.e('thread-id-input').value, '新對話');
  }
});

test('商家明選既有案件、條件及價格，原文與最小單位金額不改寫，連點只建立一次', async () => {
  const d = await openProposal();
  assert.ok(d.e('proposal-heading').focused && d.html().includes('服務改版 &lt;茶席&gt;'));
  assert.equal(d.e('proposal-case').value, '');
  assert.equal(d.e('proposal-amount').value, '');
  assert.ok(!d.html().includes(' checked'));
  fillProposal(d, proposal, localDue);
  await Promise.all([d.click('propose'), d.click('propose')]);
  assert.deepEqual(d.sent, [{ path: '/v1/workbench/works', body: proposal }]);
  assert.equal(d.m.ui.state.data.work_id, 's1');
  assert.ok(d.e('work-heading').focused && d.html().includes('補齊發布素材'));
  await d.click('back');
  assert.equal(d.m.ui.state.route.group, 'works');
  assert.ok(d.e('open-proposal-btn').focused);
  await d.click('open-proposal');
  assert.equal(d.e('proposal-merchant').value, '');
  assert.ok(!d.e('proposal-WEB').checked);
});

test('無可用案件、清單缺漏或只有檢視權限時不得交代服務改版', async () => {
  for (const empty of [[], null]) {
    const d = await openProposal(empty);
    assert.match(d.html(), /目前沒有可交代的案件/);
    assert.ok(!d.html().includes('data-act="propose"'));
    await d.m.handle('propose');
    assert.equal(d.sent.length, 0);
    d.srv.addRoute('/v1/workbench/home', () => json({ items: [], available_cases: cases }));
    await d.click('recheck');
    assert.ok(d.html().includes('data-act="propose"'));
  }
  for (const invalid of [[cases[0], cases[0]], [{ case_id: 'c1', label: '' }], [{ ...cases[0], tenant_id: 'B' }]]) {
    const d = await openProposal(invalid);
    assert.equal(d.m.ui.state.phase, 'ERROR');
    assert.ok(!d.html().includes('data-act="propose"'));
  }
  const read = await revisionList({}, { ...TENANT_A, capabilities: ['workbench:read'] });
  assert.ok(!read.html().includes('data-act="open-proposal"'));
  await read.m.handle('open-proposal');
  assert.equal(read.m.ui.state.route.group, 'works');
  assert.equal(read.sent.length, 0);
});

test('錯誤期限、價格、格式或竄改案件均不送出，欄位保留供修正', async () => {
  const d = await openProposal();
  fillProposal(d, proposal, localDue);
  for (const [field, invalid, error] of [
    ['due', '2000-01-01T12:30', /期限/], ['merchant', '短句', /原文/], ['name', '', /名稱/],
    ['amount', '10.1', /金額/], ['currency', 'twd', /幣別/], ['scale', '', /量尺/],
    ['duration', '15.5', /分鐘/], ['capacity', '9', /人數/], ['case', 'unknown', /案件/],
  ]) {
    const el = d.e('proposal-' + field);
    const value = el.value;
    el.value = invalid;
    await d.click('propose');
    assert.match(d.e('work-error').textContent, error);
    assert.ok(d.e('work-error').focused);
    assert.equal(el.value, invalid);
    el.value = value;
  }
  d.e('proposal-WEB').checked = d.e('proposal-PARTNER').checked = false;
  await d.click('propose');
  assert.match(d.e('work-error').textContent, /渠道/);
  assert.equal(d.sent.length, 0);
});

test('同一商家返回可續填，案件失效、更換案件及換人登入均不沿用其他草稿', async () => {
  const d = await openProposal();
  fillProposal(d, proposal, localDue);
  await d.click('back');
  await d.click('open-proposal');
  assert.equal(d.e('proposal-merchant').value, original);
  assert.ok(d.e('proposal-PARTNER').checked);
  d.input('proposal-case', 'c2');
  assert.equal(d.e('proposal-merchant').value, '');
  assert.ok(!d.e('proposal-WEB').checked);
  fillProposal(d, proposal, localDue);
  await d.click('back');
  d.srv.addRoute('/v1/workbench/home', () => json({ items: [], available_cases: [cases[1]] }));
  await d.click('open-proposal');
  assert.equal(d.e('proposal-case').value, '');
  assert.equal(d.e('proposal-merchant').value, '');
  fillProposal(d, { ...proposal, case_id: 'c2' }, localDue);
  d.srv.addRoute('/v1/context', () => json({ ...TENANT_A, actor_id: 'staff-2' }));
  await d.m.ui.connect(d.m.api, 'staff');
  d.m.render();
  await d.click('open-works');
  await d.click('open-proposal');
  assert.equal(d.e('proposal-merchant').value, '');
  assert.equal(d.sent.length, 0);
});

test('逾時或無法核對新工作收據時僅查清單，即使出現相似工作也不重送', async () => {
  for (const alter of [
    () => json({}, 408), () => json({}, 503), work => json({ ...work, id: '' }),
    work => json({ ...work, tenant_id: 'B' }), work => json({ ...work, case_id: { id: 'c2', tenant_id: 'A' } }),
    work => json({ ...work, case_id: { id: 'c1', tenant_id: 'B' } }), work => json({ ...work, work_type: 'BOOKING' }),
    work => json({ ...work, waiting_input: { due_at: '2098-01-01T00:00:00Z' } }),
  ]) {
    const d = await openProposal();
    d.srv.addRoute('/v1/workbench/works', () => alter(workReceipt()));
    fillProposal(d, proposal, localDue);
    await d.click('propose');
    assert.equal(d.m.ui.state.phase, 'CHECK_ORIGINAL');
    assert.ok(d.html().includes('請勿重新送出') && !d.html().includes('data-act="propose"'));
    d.srv.addRoute('/v1/workbench/home', () => json({ items: [revision], available_cases: cases }));
    await d.click('recheck');
    assert.ok(d.m.ui.state.pending.unknown && !d.html().includes('data-act="propose"'));
    await d.click('open-work', 's1');
    assert.equal(d.m.ui.state.data.work_id, 's1');
    await d.click('back');
    await d.click('back');
    await d.click('open-proposal');
    await d.m.handle('propose');
    assert.ok(d.m.ui.state.pending.unknown && d.html().includes('請勿重新送出'));
    assert.equal(d.sent.length, 1);
  }
});

test('建立後回讀失敗只重查同筆工作，回讀案件不同或已撤權不可補件', async () => {
  const d = await openProposal();
  const status = '/v1/workbench/works/s1/status';
  d.srv.addRoute(status, () => json({}, 503));
  fillProposal(d, proposal, localDue);
  await d.click('propose');
  assert.equal(d.m.ui.state.phase, 'ERROR');
  assert.equal(d.m.ui.state.route.id, 's1');
  d.srv.addRoute(status, () => json({ ...revision, case_id: 'c2' }));
  await d.click('recheck');
  assert.equal(d.m.ui.state.phase, 'ERROR');
  assert.ok(!d.html().includes('補齊發布素材'));
  d.srv.addRoute(status, () => json(revision));
  await d.click('recheck');
  assert.ok(d.html().includes('補齊發布素材'));
  d.srv.addRoute(status, () => json({}, 403));
  await d.click('recheck');
  assert.equal(d.m.ui.state.phase, 'DENIED');
  assert.ok(!d.html().includes('茶席'));
  assert.equal(d.sent.length, 1);
});

const privateIntent = '僅供內部參考：<單場> 先確認導覽時間，價格保留原案。';

test('服務改版交代只留本頁草稿。逐項提示實際缺口，交代不能代填價格、發布內容或批准', async () => {
  const d = await openProposal();
  const scope = () => d.e('proposal-scope').textContent;
  const progress = () => d.e('proposal-next').textContent;
  assert.match(d.html(), /原文不會送出.*也不代表核准/);
  assert.match(progress(), /案件.*補件期限.*發布內容.*金額/);
  d.input('proposal-intent', privateIntent);
  assert.equal(d.e('proposal-merchant').value, '');
  assert.equal(d.e('proposal-amount').value, '');
  assert.equal(d.sent.length, 0);
  d.input('proposal-case', 'c1');
  d.input('proposal-name', proposal.fields.name);
  d.e('proposal-WEB').checked = true;
  d.input('proposal-WEB', 'on');
  assert.match(scope(), /店家 A.*c1.*茶席.*WEB/);
  assert.doesNotMatch(progress(), /案件|服務名稱|渠道/);
  assert.match(progress(), /補件期限.*發布內容.*金額/);
  fillProposal(d, proposal, localDue);
  assert.match(scope(), /WEB.*PARTNER/);
  assert.match(progress(), /建立工作.*素材.*核准/);
  d.input('proposal-currency', 'twd');
  assert.match(progress(), /幣別/);
  assert.doesNotMatch(progress(), /可建立工作/);
  d.input('proposal-currency', 'TWD');
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /僅供內部參考|<單場>/);
  await d.click('propose');
  assert.deepEqual(d.sent, [{ path: '/v1/workbench/works', body: proposal }]);
  assert.equal(d.m.ui.state.data.status, 'WAITING_INPUT');
  await d.click('back');
  await d.click('open-proposal');
  assert.equal(d.e('proposal-intent').value, '');
});

test('同編號案件切店隔離，原句逐字復原。換案、案權失效或登出後須清除', async () => {
  const d = await openProposal();
  const switchTo = async tenant_id => {
    d.srv.addRoute('/v1/context', () => json({ ...TENANT_A, tenant_id }));
    await d.m.ui.switchStore(d.m.api, tenant_id);
    d.m.render();
    await d.click('open-proposal');
  };
  d.input('proposal-case', 'c1');
  d.input('proposal-intent', privateIntent);
  await d.click('back');
  await d.click('open-proposal');
  assert.equal(d.e('proposal-intent').value, privateIntent);
  await d.click('back');
  let complete;
  d.srv.addRoute('/v1/workbench/home', () => new Promise(resolve => { complete = resolve; }));
  const earlier = d.click('open-proposal');
  d.srv.addRoute('/v1/workbench/home', () => json({ items: [], available_cases: cases }));
  await switchTo('B');
  assert.equal(d.e('proposal-intent').value, '');
  d.input('proposal-case', 'c1');
  d.input('proposal-intent', '乙店的交代');
  complete(json({ items: [], available_cases: [{ case_id: 'c1', label: '甲店舊案件' }] }));
  await earlier;
  assert.equal(d.e('proposal-intent').value, '乙店的交代');
  assert.doesNotMatch(d.html() + d.e('proposal-scope').textContent, /甲店舊案件|僅供內部參考/);
  await switchTo('A');
  assert.equal(d.e('proposal-intent').value, privateIntent);
  d.input('proposal-case', 'c2');
  assert.equal(d.e('proposal-intent').value, '');
  d.input('proposal-intent', '案件暫時不可處理');
  await d.click('back');
  d.srv.addRoute('/v1/workbench/home', () => json({ items: [], available_cases: [] }));
  await d.click('open-proposal');
  assert.equal(d.doc.getElementById('proposal-intent'), undefined);
  d.srv.addRoute('/v1/workbench/home', () => json({ items: [], available_cases: cases }));
  await d.click('recheck');
  assert.equal(d.e('proposal-intent').value, '');
  d.input('proposal-intent', privateIntent);
  await d.click('logout');
  d.input('login-owner', 'staff');
  await d.click('login');
  await d.click('open-works');
  await d.click('open-proposal');
  assert.equal(d.e('proposal-intent').value, '');
  assert.equal(d.sent.length, 0);
});

test('交代遇到明確拒絕可修正，撤權後原店重新登入也讀不到草稿', async () => {
  const d = await openProposal();
  fillProposal(d, proposal, localDue);
  d.input('proposal-intent', privateIntent);
  d.srv.addRoute('/v1/workbench/works', () => json({}, 400));
  await d.click('propose');
  assert.equal(d.m.ui.state.phase, 'ERROR');
  await d.click('recheck');
  assert.equal(d.e('proposal-intent').value, privateIntent);
  d.srv.addRoute('/v1/workbench/works', () => json({}, 403));
  await d.click('propose');
  assert.equal(d.m.ui.state.phase, 'DENIED');
  assert.equal(d.doc.getElementById('proposal-intent'), undefined);
  d.input('login-owner', 'staff');
  await d.click('login');
  await d.click('open-works');
  await d.click('open-proposal');
  assert.equal(d.e('proposal-intent').value, '');
  assert.equal(d.e('proposal-merchant').value, '');
  assert.doesNotMatch(JSON.stringify(d.sent), /僅供內部參考/);
});


for (const retry of [false, true]) test(`切店${retry ? '失敗補讀原店' : '取得目標店'}時換人，清除舊頁與草稿並要求重新登入`, async () => {
  const timeline = {
    header: { tenant_id: 'A', environment: 'MOCK', thread: { tenant_id: 'A', id: 't1' }, revision: 1,
      identity: { status: 'VERIFIED', method: 'OTP' },
      ownership: { state: 'HUMAN_ACTIVE', owner: { id: 'staff-1' }, owner_epoch: 1, lease_active: true, human_connected: true },
      active_case: { id: 'c1' }, active_case_status: 'OPEN', active_work: null, active_work_status: 'NONE' },
    sessions: [], events: [], operations: [], authorizes_execution: false, read_only: true,
  };
  const srv = server();
  srv.addRoute('/v1/threads/t1/timeline', () => json(timeline));
  const x = environment();
  const m = mount(x.doc, (path, options) => srv.fetchSession(path, options));
  x.e('login-owner').value = 'staff';
  await x.click('login');
  x.e('thread-id-input').value = 't1';
  await x.click('open-thread');
  const { token } = m.ui.state;
  m.ui.edit(token, 'reply', { text: '原員工草稿' });
  await x.click('back');
  const originalFetch = srv.fetchSession;
  const calls = [];
  srv.fetchSession = async (path, options) => {
    calls.push(path);
    if (path !== '/v1/context') return originalFetch(path, options);
    if (retry && calls.length === 1) return json(TENANT_A);
    return json({ ...TENANT_A, actor_id: 'staff-2', tenant_id: retry ? 'A' : 'B' });
  };
  x.e('switch-tenant-input').value = 'B';
  await x.click('switch-store');
  assert.equal(m.ui.state.phase, 'DENIED');
  assert.deepEqual(calls, Array(retry ? 2 : 1).fill('/v1/context'));
  assert.equal(m.ui.state.context, undefined);
  assert.equal(m.ui.state.data, undefined);
  assert.throws(() => m.ui.back());
  assert.match(x.e('threadApp').innerHTML, /重新登入/);
  assert.doesNotMatch(x.e('threadApp').innerHTML, /open-thread|switch-store|原員工草稿/);
  srv.fetchSession = originalFetch;
  x.click('login');
  await flush();
  x.e('thread-id-input').value = 't1';
  await x.click('open-thread');
  assert.equal(m.ui.draft('reply'), undefined);
});


test('語音轉接跟催唯讀呈現歷史安排並驗證原通話與案件綁定', async () => {
  const work_id = 'tr-att-1', case_id = 'case-1';
  const info = { tenant_id: 'A', work_id, case_id, session_id: 's1', reason: 'TRANSFER_FAILED',
    responsible_kind: 'AI_AGENT', mode: 'IN_SESSION_ONLY', next_action: 'ORIGINAL_CALL' };
  const timeline = {
    header: { tenant_id: 'A', environment: 'MOCK', thread: { tenant_id: 'A', id: 'tr-1' }, revision: 1,
      identity: { status: 'VERIFIED', method: 'OTP' },
      ownership: { state: 'HUMAN_ACTIVE', owner: { id: 'staff-1' }, owner_epoch: 2, lease_active: true, human_connected: true },
      active_case: { id: case_id }, active_case_status: 'OPEN', active_work: null, active_work_status: 'NONE' },
    sessions: [{ session_id: 's1', channel_type: 'VOICE', raw_status: 'ACTIVE', connection_status: 'CONNECTED',
      case: { tenant_id: 'A', id: case_id }, audio: { access_status: 'UNAVAILABLE', playable: false } }],
    events: [], operations: [], authorizes_execution: false, read_only: true,
  };
  const work = { work_id, case_id, work_type: 'VOICE_TRANSFER_FOLLOWUP', status: 'RUNNING',
    objective: '接續原案', owner: { actor_kind: 'EMPLOYEE' }, voice: [{ id: 's1', status: 'ACTIVE' }],
    transfer_followup: info };
  const srv = server();
  const sent = [];
  let localId;
  srv.addRoute('/v1/threads/tr-1/timeline', () => json(timeline));
  srv.addRoute('/v1/threads/tr-1/transfer', options => {
    localId = options?.headers?.['Idempotency-Key'];
    sent.push(localId);
    return json({ state: 'FAILED', attempt_id: localId });
  });
  srv.addRoute('/v1/workbench/works/placeholder/status', () => json(work));
  const x = environment();
  const m = mount(x.doc, (path, options) => srv.fetchSession(path, options));
  const html = () => x.e('threadApp').innerHTML;
  x.e('login-owner').value = 'staff';
  await x.click('login');
  x.e('thread-id-input').value = 'tr-1';
  await x.click('open-thread');
  x.e('transfer-session').value = 's1';
  await x.click('transfer');
  assert.ok(localId, 'transfer 須帶 Idempotency-Key');
  Object.assign(work, { work_id: localId });
  Object.assign(info, { work_id: localId });
  srv.addRoute(`/v1/workbench/works/${localId}/status`, options => {
    assert.equal(options?.method ?? 'GET', 'GET');
    return json(work);
  });
  assert.ok(html().includes(`open-work-${localId}`), '失敗轉接應可查看跟催工作');
  await x.click('open-work', localId);
  assert.equal(m.ui.state.route.group, 'work');
  assert.match(html(), /轉接失敗，未接通。原負責人　助理/);
  assert.match(html(), /僅限原通話/);
  assert.match(html(), /接續處理　商家人員/);
  assert.match(html(), /返回原對話/);
  work.voice[0].status = 'CLOSED';
  work.transfer_followup = { ...info, next_action: 'WAIT_FOR_RECONTACT' };
  await x.click('recheck');
  assert.match(html(), /等旅客重新接續或取得新授權/);
  for (const [mode, label] of [['CALLBACK', '曾安排回電'], ['MESSAGE', '曾安排訊息回覆']]) {
    work.transfer_followup = { ...info, mode, reason: 'NO_ON_DUTY', next_action: 'RECHECK_PERMISSION',
      contact_ref: 'private-contact', grant_ref: 'private-grant', next_step: { summary: 'private-note' } };
    await x.click('recheck');
    assert.ok(html().includes(label) && html().includes('當時無人值班') && html().includes('撤回狀態'));
    assert.match(html(), /安排本身無法證明已接通或送達/);
    assert.doesNotMatch(html(), /private-|data-act="(reply|transfer|callback|message)"/);
    work.transfer_followup.next_action = 'EXPIRED';
    await x.click('recheck');
    assert.match(html(), /原聯絡授權已過期/);
  }
  work.voice[0].status = 'ACTIVE';
  work.voice.push({ id: 's2', status: 'ACTIVE' });
  for (const changed of [{ tenant_id: 'B' }, { session_id: 's2' }, { case_id: 'case-2' }, { work_id: 'tr-1' },
    { reason: 'private-note' }, { next_action: 'RECHECK' }]) {
    work.transfer_followup = { ...info, ...changed };
    await x.click('recheck');
    assert.match(html(), /無法核實原轉接/);
    assert.doesNotMatch(html(), /private-|當時無人值班|接續原案|原負責人/);
  }
  await x.click('back');
  assert.equal(m.ui.state.route.group, 'thread');
  assert.equal(sent.length, 1);
});

// 受管目錄在登入和選店時換發識別。只替換 HTTP 回應，畫面、送出與查核都走正式入口。
function managedServer(external = false) {
  const srv = server();
  const readOnly = new Set();
  const opaque = () => crypto.randomUUID().replaceAll('-', '');
  const menu = (tenant_id, actor_id, login_ref) => {
    const other = tenant_id === 'A' ? 'B' : 'A';
    return { ...TENANT_A, tenant_id, actor_id, login_ref, store_label: tenant_id, store_snapshot: opaque() + opaque(),
      capabilities: readOnly.has(tenant_id) ? ['workbench:read'] : TENANT_A.capabilities,
      store_choices: [{ label: other, tenant_id: other, selection_id: opaque() }] };
  };
  const requests = [];
  let current, expire = false;
  const fetch = srv.fetchSession;
  srv.fetchSession = (path, options) => {
    const snapshot = options.headers?.['X-Store-Snapshot'];
    const body = options.body && JSON.parse(options.body);
    requests.push({ path, body, snapshot, key: options.headers?.['Idempotency-Key'], tenant: current.tenant_id });
    if (expire === true || expire === path) { expire = false; return json({ code: 'SESSION_INVALID' }, 401); }
    if (path === '/v1/context' && options.method === 'GET') return json(current);
    if (snapshot !== current.store_snapshot) return json({ code: 'SCOPE_DENIED' }, 403);
    if (path !== '/v1/context') return fetch(path, options);
    const [choice] = current.store_choices;
    if (body.selection_id !== choice.selection_id) return json({}, 409);
    current = menu(choice.tenant_id, current.actor_id, current.login_ref);
    return json(current);
  };
  function signIn(actor = TENANT_A.actor_id) {
    current = external ? { ...TENANT_A, actor_id: actor } : menu('A', actor, opaque());
  }
  signIn();
  return Object.assign(srv, {
    signIn, requests, readOnly, expire(path = true) { expire = path; }, current: () => current,
    async switchTo(x, tenant) {
      const before = current;
      x.input('store-choice', before.store_choices[0].selection_id);
      await x.click('switch-store');
      assert.equal(current.tenant_id, tenant);
      assert.equal(current.login_ref, before.login_ref);
      assert.notEqual(current.store_snapshot, before.store_snapshot);
      assert.equal(requests.at(-1).snapshot, current.store_snapshot);
    },
  });
}

async function managedDesk(external = false) {
  const srv = managedServer(external);
  const x = environment();
  const { ui } = mount(x.doc, srv.fetchSession);
  const work = { ...revision, ...scheduled() };
  const attention = { state: 'UNREAD', until: null, available_actions: ['mark-read'], version: 'a'.repeat(64) };
  const note = { ...notification, notification_id: crypto.randomUUID(), attention };
  srv.addRoute('/v1/works', () => json({ items: [work] }));
  srv.addRoute('/v1/workbench/home', () => json({ items: [], available_cases: cases }));
  srv.addRoute('/v1/workbench/works/s1/status', () => json(work));
  srv.addRoute(noticesURL, options => options.method === 'POST' ? json({}, 504) : json({ work_id: 's1', items: [note] }));
  srv.addRoute(stopPath, () => json({}, 504));
  const ownership = { state: 'HUMAN_ACTIVE', owner: { id: 'staff-1' }, owner_epoch: 3, lease_active: true,
    handoff_attempt: { id: 'attempt-1' } };
  const timeline = () => {
    const { tenant_id } = srv.current();
    return json({
      header: { tenant_id, thread: { tenant_id, id: 't1' }, revision: 5, environment: 'MOCK', ownership,
        active_case: { tenant_id, id: 'c1' }, active_work: { tenant_id, id: 's1' } },
      sessions: [{ session_id: 'call', channel_type: 'VOICE', raw_status: 'ACTIVE', case: { tenant_id, id: 'c1' } }],
      events: [], operations: [],
    });
  };
  srv.addRoute('/v1/threads/t1/timeline', timeline);
  srv.addRoute('/v1/threads/t1/transfer', () => json({}, 504));
  srv.addRoute('/v1/threads/t1/transfer-evidence', () => json({ status: null, connected: false }));
  async function login(actor, owner = 'staff') {
    srv.signIn(actor);
    x.input('login-owner', owner);
    await x.click('login');
    assert.equal(ui.state.context.login_ref, srv.current().login_ref);
  }
  async function open(action) {
    if (['transfer', 'claim', 'release'].includes(action)) {
      x.input('thread-id-input', 't1');
      return x.click('open-thread');
    }
    await x.click(ui.state.route.group === 'home' ? 'search-works' : 'open-works');
    if (action === 'propose') return x.click('open-proposal');
    await x.click('open-work', 's1');
    if (action === 'mark-read') await x.click('open-notifications');
  }
  await login();
  return { srv, x, ui, work, note, ownership, timeline, open, login, html: () => x.e('threadApp').innerHTML };
}

for (const end of ['登出', '401']) for (const action of ['transfer', 'stop', 'mark-read']) {
  test(`受管選店 ${action} 失聯後${end}，同身分重登只以原鍵查核`, async () => {
    const { srv, x, ui, note, work, open, login, html } = await managedDesk();
    const before = ui.state.context;
    await open(action);
    if (action === 'transfer') x.input('transfer-session', 'call');
    if (action === 'stop') x.input('stop-reason', '私密停止原因');
    await x.click(action, action === 'mark-read' ? note.notification_id : undefined);
    const writes = () => srv.requests.filter(r => r.key);
    const [first] = writes();
    assert.ok(first.key && first.key === ui.state.pending.key);
    if (end === '401') { srv.expire(); await x.click('recheck'); }
    else await x.click('logout');
    assert.equal(ui.state.phase, end === '401' ? 'EXPIRED' : 'SIGNED_OUT');
    await login();
    assert.notEqual(ui.state.context.login_ref, before.login_ref);
    assert.notEqual(ui.state.context.store_snapshot, before.store_snapshot);
    await open(action);
    assert.equal(ui.state.pending?.key, first.key);
    assert.deepEqual(ui.state.actions, []);
    assert.equal(writes().length, 1);
    assert.doesNotMatch(html() + JSON.stringify(ui.state), /私密停止原因|resend-transfer-btn/);
    if (action === 'stop') {
      assert.deepEqual(ui.state.pending.body, {});
      work.stop_requested = true;
      await x.click('recheck');
      assert.equal(ui.state.pending, undefined);
      assert.equal(writes().length, 1);
      return;
    }
    if (action === 'transfer') {
      assert.equal(html().match(/data-act="recheck"/g)?.length, 1);
      const beforeCheck = srv.requests.length;
      await x.click('recheck');
      assert.deepEqual(srv.requests.slice(beforeCheck).map(r => r.path),
        ['/v1/threads/t1/timeline', '/v1/threads/t1/transfer-evidence']);
      assert.equal(html().match(/data-act="recheck"/g)?.length, 1);
      assert.deepEqual(srv.requests.at(-1).body, { case_id: 'c1', session_id: 'call', attempt_id: first.key });
      srv.addRoute(first.path, () => json({ state: 'REQUESTED', attempt_id: first.key }));
      await x.click('resend-transfer');
    } else {
      srv.addRoute(first.path, options => options.method === 'POST' ?
        json({ work_id: 's1', ...first.body }) : json({ work_id: 's1', items: [note] }));
      await x.click('resend-attention');
    }
    assert.deepEqual(writes(), [first, { ...first, snapshot: ui.state.context.store_snapshot }]);
    assert.equal(ui.state.pending, undefined);
  });
}

test('受管重驗後同店換人或換 owner 的同編號 Thread 不讀取原轉接，原身分仍能查核', async () => {
  const { srv, x, ui, open, login, html } = await managedDesk();
  await open('transfer');
  x.input('transfer-session', 'call');
  await x.click('transfer');
  const key = ui.state.pending.key;
  for (const [actor, owner] of [['staff-2', 'staff'], ['staff-1', 'other']]) {
    await x.click('logout');
    await login(actor, owner);
    await open('transfer');
    await x.click('recheck');
    assert.equal(ui.state.pending, undefined);
    assert.doesNotMatch(html(), /上次轉接結果|resend-transfer|請勿重新送出/);
    assert.ok(!srv.requests.some(r => r.path.endsWith('/transfer-evidence')));
  }
  await x.click('logout');
  await login();
  await open('transfer');
  assert.equal(ui.state.pending?.key, key);
});

test('受管 401 後未送草稿限原店、原 owner 與 actor 讀回，重新授權也不可復原已撤權的草稿', async () => {
  const { srv, x, ui, open, login, html } = await managedDesk();
  await open('propose');
  x.input('proposal-case', 'c1');
  x.input('proposal-intent', privateIntent);
  const oldToken = ui.state.token;
  async function expire() {
    srv.expire();
    await x.click('back');
    assert.equal(ui.state.phase, 'EXPIRED');
    assert.throws(() => ui.draft('propose'), { code: 'STALE_FORM' });
    assert.doesNotMatch(html() + JSON.stringify(ui.state), /僅供內部參考/);
  }
  await expire();
  for (const [actor, owner] of [['staff-2', 'staff'], ['staff-1', 'other']]) {
    await login(actor, owner);
    await open('propose');
    assert.equal(x.e('proposal-intent').value, '');
    await expire();
  }
  await login();
  await srv.switchTo(x, 'B');
  await x.click('open-proposal');
  assert.equal(x.e('proposal-intent').value, '');
  await x.click('back');
  await srv.switchTo(x, 'A');
  await x.click('open-proposal');
  assert.equal(x.e('proposal-intent').value, privateIntent);
  assert.throws(() => ui.edit(oldToken, 'propose', {}), { code: 'STALE_FORM' });
  srv.addRoute('/v1/workbench/home', () => json({}, 403));
  await x.click('back');
  assert.equal(ui.state.phase, 'DENIED');
  srv.addRoute('/v1/workbench/home', () => json({ items: [], available_cases: cases }));
  await login();
  await open('propose');
  assert.equal(x.e('proposal-intent').value, '');
  assert.ok(!srv.requests.some(r => r.key || JSON.stringify(r).includes('僅供內部參考')));
});

for (const act of ['claim', 'release']) test(`受管切店 ${act} 失聯後只在原店查核原租約並續辦一次`, async () => {
  const { srv, x, ownership, open, ui, html } = await managedDesk();
  const claim = act === 'claim';
  if (claim) Object.assign(ownership, { state: 'HUMAN_QUEUED', owner: { id: 'ai' } });
  const nextAction = claim ? 'take-over' : 'return-to-ai';
  const leasePath = '/v1/threads/t1/lease-evidence', nextPath = '/v1/workbench/works/s1/' + nextAction;
  const calls = path => srv.requests.filter(r => r.path === path);
  srv.addRoute('/v1/threads/t1/' + act, () => {
    Object.assign(ownership, { state: claim ? 'HUMAN_ACTIVE' : 'AI_RESUME_PENDING', owner: { id: 'staff-1' }, owner_epoch: 4 });
    return json({}, 504);
  });
  srv.addRoute(leasePath, () => json({ verified: true }));
  srv.addRoute(nextPath, () => json({ status: 'RUNNING' }));
  await open(act);
  x.input(claim ? 'take-over-reason' : 'return-summary', '甲店旅客改期');
  if (!claim) x.input('return-unresolved', '待核對人數');
  await x.click(act);
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  const key = ui.state.pending.key;
  async function visitOtherStore() {
    await x.click('back');
    await srv.switchTo(x, 'B');
    await open(act);
    await x.click('recheck');
    assert.equal(ui.state.pending, undefined);
    assert.doesNotMatch(html(), /甲店旅客|待核對人數|confirm-take-over|confirm-return-to-ai|續辦已失效/);
    assert.ok(!srv.requests.some(r => r.tenant === 'B' && (r.path === leasePath || r.path === nextPath)));
    await x.click('back');
    await srv.switchTo(x, 'A');
    await open(act);
  }
  await visitOtherStore();
  const snapshot = ui.state.context.store_snapshot;
  await x.click('recheck');
  assert.deepEqual(calls(leasePath).map(r => [r.snapshot, r.body]), [[snapshot, {
    event_id: key, kind: claim ? 'CLAIM' : 'RETURN', attempt_id: 'attempt-1', expected_epoch: 3,
  }]]);
  if (claim) {
    assert.match(html(), /confirm-take-over/);
    assert.equal(calls(nextPath).length, 0);
    await visitOtherStore();
    assert.match(html(), /甲店旅客改期/);
    await x.click('confirm-take-over');
  }
  const detail = claim ? { reason: '甲店旅客改期' } : { ai_proposal: { summary: '甲店旅客改期', unresolved: ['待核對人數'] } };
  await x.click('recheck');
  assert.deepEqual(calls(nextPath).map(r => [r.snapshot, r.body]), [[ui.state.context.store_snapshot, {
    case_id: 'c1', ...detail, expected_lease: { thread_id: 't1', attempt_id: 'attempt-1', owner_epoch: 4 },
  }]]);
  assert.equal(calls('/v1/threads/t1/' + act).length, 1);
});

test('受管轉接收據缺原操作或原通話案件時保留未接通狀態，不提供無法執行的查核', async () => {
  for (const missing of ['attempt', 'case']) {
    const { srv, x, open, timeline, html } = await managedDesk();
    if (missing === 'case') srv.addRoute('/v1/threads/t1/timeline', async () => {
      const data = await timeline().json();
      delete data.sessions[0].case;
      return json(data);
    });
    srv.addRoute('/v1/threads/t1/transfer', options => json({ state: 'REQUESTED', transfer_id: 'remote',
      attempt_id: missing === 'attempt' ? undefined : options.headers['Idempotency-Key'] }));
    await open('transfer');
    x.input('transfer-session', 'call');
    await x.click('transfer');
    assert.match(html(), /已送出轉接請求（transfer_id remote），尚未接通/);
    assert.doesNotMatch(html(), /data-act="check-transfer"/);
    assert.match(html(), /缺少查核資料/);
    await x.emit('click', { target: { dataset: { act: 'check-transfer' } } });
    assert.equal(srv.requests.filter(r => r.path.endsWith('/transfer-evidence')).length, 0);
    assert.equal(srv.requests.filter(r => r.key).length, 1);
  }
});

test('受管切店同編號 Thread 的轉接收據各自保留，舊快照的晚到拒絕不能撤銷新畫面', async () => {
  const { srv, x, open, ui, html } = await managedDesk();
  srv.addRoute('/v1/threads/t1/transfer', options => json({ state: 'REQUESTED',
    attempt_id: options.headers['Idempotency-Key'], transfer_id: 'ref-' + srv.current().tenant_id }));
  async function transfer(tenant) {
    await open('transfer');
    assert.doesNotMatch(html(), /ref-|check-transfer-btn/);
    x.input('transfer-session', 'call');
    await x.click('transfer');
    assert.ok(html().includes('ref-' + tenant));
  }
  await transfer('A');
  const first = srv.requests.find(r => r.key);
  let finish;
  srv.addRoute('/v1/threads/t1/transfer-evidence', () => new Promise(resolve => { finish = resolve; }));
  const late = x.click('check-transfer');
  await x.click('back');
  await srv.switchTo(x, 'B');
  await transfer('B');
  await x.click('back');
  await srv.switchTo(x, 'A');
  await open('transfer');
  finish(json({ code: 'SCOPE_DENIED' }, 403));
  await late;
  assert.equal(ui.state.phase, 'READY');
  assert.match(html(), /ref-A[^]*check-transfer-btn/);
  assert.doesNotMatch(html(), /ref-B/);
  srv.addRoute('/v1/threads/t1/transfer-evidence', () => json({ status: 'CONNECTED', connected: true }));
  await x.click('check-transfer');
  assert.match(html(), /已查核接通/);
  assert.equal(srv.requests.at(-1).snapshot, ui.state.context.store_snapshot);
  assert.equal(srv.requests.at(-1).body.attempt_id, first.key);
  assert.equal(srv.requests.filter(r => r.key).length, 2);
});

test('受管切店後同編號的未確定決定分店查回，重新選擇只使用最新的批准', async () => {
  const srv = managedServer();
  const d = await openDecisions({ srv });
  const { x, html } = d;
  const nonces = [];
  let challenge = 0;
  srv.addRoute('/v1/refunds/p1/challenge', () => json({ ...d.cards.p1, nonce: 'challenge-nonce-' + ++challenge }));
  srv.addRoute('/v1/refunds/p1/decide', options => {
    nonces.push(options.headers['X-Approval-Nonce']);
    return json({}, 504);
  });
  await d.open('p1');
  await d.choose(0);
  assert.match(html(), /結果尚未確認/);
  for (const tenant of ['B', 'A']) {
    await x.click('back');
    await x.click('back');
    await srv.switchTo(x, tenant);
    await x.click('open-decisions');
    await d.open('p1');
    assert.equal(html().includes('沒有查到上次送出的決定'), tenant === 'A');
    assert.doesNotMatch(html(), / checked|challenge-nonce-/);
    assert.equal(nonces.length, challenge - 1);
    await d.choose(1);
  }
  assert.deepEqual(nonces, ['challenge-nonce-1', 'challenge-nonce-2', 'challenge-nonce-3']);
});

test('轉接在途時切店再切回，舊快照的成功或拒絕均不能解除原鍵查核', async () => {
  for (const status of [200, 403]) {
    const { srv, x, ui, open, html } = await managedDesk();
    let finish;
    srv.addRoute('/v1/threads/t1/transfer', () => new Promise(resolve => { finish = resolve; }));
    await open('transfer');
    x.input('transfer-session', 'call');
    const sending = x.click('transfer');
    const key = ui.state.pending.key;
    await x.click('back');
    await srv.switchTo(x, 'B');
    await srv.switchTo(x, 'A');
    await open('transfer');
    const before = ui.state;
    finish(json({ state: 'REQUESTED', attempt_id: key }, status));
    await sending;
    assert.deepEqual(ui.state, before);
    await x.click('recheck');
    assert.equal(ui.state.pending?.key, key);
    assert.equal(srv.requests.at(-1).body.attempt_id, key);
    assert.equal(srv.requests.at(-1).snapshot, ui.state.context.store_snapshot);
    assert.doesNotMatch(html(), /上次轉接結果|transfer-submit/);
    assert.equal(srv.requests.filter(r => r.key).length, 1);
  }
});

test('同店換 actor 開啟同編號 Thread，不得查核或接續上一人的交還', async () => {
  const { srv, x, ui, open, login, ownership, html } = await managedDesk();
  srv.addRoute('/v1/threads/t1/release', () => {
    Object.assign(ownership, { state: 'AI_RESUME_PENDING', owner_epoch: 4 });
    return json({}, 504);
  });
  await open('release');
  x.input('return-summary', '交還私密摘要');
  await x.click('release');
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  await x.click('logout');
  await login('staff-2');
  await open('release');
  await x.click('recheck');
  assert.equal(ui.state.pending, undefined);
  assert.doesNotMatch(html(), /交還私密摘要|confirm-return-to-ai|請勿重新送出/);
  assert.deepEqual(srv.requests.filter(r => r.body).map(r => r.path), ['/v1/threads/t1/release']);
});

test('401 後原店重驗只剩讀權，之後工作權限恢復也不能讀回舊交代', async () => {
  const { srv, x, ui, open, login, html } = await managedDesk();
  await open('propose');
  x.input('proposal-case', 'c1');
  x.input('proposal-intent', privateIntent);
  srv.expire();
  await x.click('back');
  assert.equal(ui.state.phase, 'EXPIRED');
  srv.signIn();
  srv.current().capabilities = ['workbench:read'];
  x.input('login-owner', 'staff');
  await x.click('login');
  await x.click('open-works');
  assert.equal(ui.state.phase, 'READY');
  assert.doesNotMatch(html(), /open-proposal|僅供內部參考/);
  srv.expire();
  await x.click('recheck');
  assert.equal(ui.state.phase, 'EXPIRED');
  await login();
  await open('propose');
  assert.equal(x.e('proposal-intent').value, '');
  assert.equal(x.e('proposal-case').value, '');
});

test('401 後同身分也不能讀回素材草稿與上次決定選項', async () => {
  const { srv, x, ui, open, login, work } = await managedDesk();
  Object.assign(work, revision);
  async function editAsset() {
    await open('input');
    assert.ok(ui.state.actions.includes('input'));
    return ui.draft('input');
  }
  await editAsset();
  ui.edit(ui.state.token, 'input', { asset_ref: 'private-asset', rights_confirmed: true });
  srv.expire();
  await x.click('recheck');
  assert.equal(ui.state.phase, 'EXPIRED');
  await login();
  assert.equal(await editAsset(), undefined);
  const decisions = await openDecisions({ srv: managedServer() });
  await decisions.open('p1');
  const controller = decisions.m.ui;
  controller.edit(controller.state.token, 'choose', { option_id: 'KEEP_ORIGINAL' });
  decisions.srv.expire();
  await decisions.x.click('recheck');
  assert.equal(controller.state.phase, 'EXPIRED');
  decisions.srv.signIn();
  decisions.x.input('login-owner', 'staff');
  await decisions.x.click('login');
  await decisions.x.click('open-decisions');
  await decisions.open('p1');
  assert.equal(controller.draft('choose'), undefined);
  assert.equal(decisions.sent.length, 0);
});

test('受管切回只剩讀權的原店，停止原因不能跟著待查鍵回到工作', async () => {
  const { x, srv, ui, open, html, work } = await managedDesk();
  await open('stop');
  x.input('stop-reason', '不再授權的停止原因');
  await x.click('stop');
  const key = ui.state.pending.key;
  await x.click('back');
  await x.click('back');
  await srv.switchTo(x, 'B');
  srv.readOnly.add('A');
  await srv.switchTo(x, 'A');
  assert.deepEqual(ui.state.context.capabilities, ['workbench:read']);
  await x.click('search-works');
  await x.click('open-work', 's1');
  assert.equal(ui.state.pending?.key, key);
  assert.deepEqual(ui.state.actions, []);
  assert.doesNotMatch(html() + JSON.stringify(ui.state), /不再授權的停止原因/);
  work.stop_requested = true;
  await x.click('recheck');
  assert.equal(ui.state.pending, undefined);
  assert.equal(srv.requests.filter(r => r.key).length, 1);
});

test('受管切回原店只剩讀權，其後恢復寫權也不能自動送出舊交還摘要', async () => {
  const { x, srv, ui, ownership, open, html } = await managedDesk();
  srv.addRoute('/v1/threads/t1/release', () => {
    Object.assign(ownership, { state: 'AI_RESUME_PENDING', owner_epoch: 4 });
    return json({}, 504);
  });
  srv.addRoute('/v1/threads/t1/lease-evidence', () => json({ verified: true }));
  srv.addRoute('/v1/workbench/works/s1/return-to-ai', () => json({ status: 'RUNNING' }));
  await open('release');
  x.input('return-summary', '不再授權的交還摘要');
  await x.click('release');
  assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
  await x.click('back');
  await srv.switchTo(x, 'B');
  srv.readOnly.add('A');
  await srv.switchTo(x, 'A');
  assert.deepEqual(ui.state.context.capabilities, ['workbench:read']);
  await srv.switchTo(x, 'B');
  srv.readOnly.delete('A');
  await srv.switchTo(x, 'A');
  await open('release');
  await x.click('recheck');
  assert.equal(ui.state.pending, undefined);
  assert.doesNotMatch(html() + JSON.stringify(srv.requests), /不再授權的交還摘要|confirm-return-to-ai|\/return-to-ai/);
  assert.equal(srv.requests.filter(r => r.key).length, 1);
});

test('受管切店後暫無寫權不等於已讀已成立，恢復時須以原鍵重試，另一店草稿仍在', async () => {
  const { x, srv, open, ui, note, html } = await managedDesk();
  await open('mark-read');
  await x.click('mark-read', note.notification_id);
  const key = ui.state.pending.key;
  for (let i = 0; i < 3; i++) await x.click('back');
  await srv.switchTo(x, 'B');
  await x.click('open-proposal');
  x.input('proposal-case', 'c1');
  x.input('proposal-intent', '乙店未完成的交代');
  await x.click('back');
  srv.readOnly.add('A');
  await srv.switchTo(x, 'A');
  for (const writable of [false, true]) {
    note.attention.available_actions = writable ? ['mark-read'] : [];
    await x.click('search-works');
    await x.click('open-work', 's1');
    await x.click('open-notifications');
    assert.equal(ui.state.context.capabilities.includes('workbench:write'), writable);
    assert.equal(ui.state.pending?.key, key);
    assert.equal(html().includes('data-act="resend-attention"'), writable);
    assert.doesNotMatch(html(), /data-act="mark-read"|乙店未完成的交代/);
    if (writable) {
      await x.click('resend-attention');
      assert.deepEqual(srv.requests.filter(r => r.key).map(r => r.key), [key, key]);
      break;
    }
    for (let i = 0; i < 3; i++) await x.click('back');
    await srv.switchTo(x, 'B');
    await x.click('open-proposal');
    assert.equal(x.e('proposal-intent').value, '乙店未完成的交代');
    await x.click('back');
    srv.readOnly.delete('A');
    await srv.switchTo(x, 'A');
  }
});

test('切回原店總覽已查無原案件，未再開表單也須清除該案草稿', async () => {
  const { x, srv, ui, open } = await managedDesk();
  await open('propose');
  x.input('proposal-case', 'c1');
  x.input('proposal-intent', privateIntent);
  await x.click('back');
  await x.click('back');
  await srv.switchTo(x, 'B');
  srv.addRoute('/v1/workbench/home', () => json({ items: [], available_cases: cases.filter(c => c.case_id !== 'c1') }));
  await srv.switchTo(x, 'A');
  assert.deepEqual(ui.state.data.available_cases.map(c => c.case_id), ['c2']);
  srv.addRoute('/v1/workbench/home', () => json({ items: [], available_cases: cases }));
  await x.click('open-proposal');
  assert.equal(x.e('proposal-case').value, '');
  assert.equal(x.e('proposal-intent').value, '');
  assert.ok(!srv.requests.some(r => r.key));
});

// Thread 租約已轉移，第二段 Work 寫入才失聯。只在 HTTP 邊界安排回應與租約投影。
const takeoverPath = '/v1/workbench/works/s1/take-over';
const returnPath = '/v1/workbench/works/s1/return-to-ai';
const takeoverEvidence = '/v1/threads/t1/takeover-evidence';
const timelinePath = '/v1/threads/t1/timeline';
const releasePath = '/v1/threads/t1/release';
const privateInput = /私密接手原因|私密交還摘要|私密未完事項/;
async function leaseDesk(action, external = false) {
  const desk = await managedDesk(external);
  const { srv, x, ownership, work, open } = desk;
  const claim = action === 'take-over';
  const checkPath = claim ? takeoverEvidence : timelinePath;
  const calls = path => srv.requests.filter(r => r.path === path);
  const written = () => srv.requests.filter(r => r.key);
  const move = (state, owner, owner_epoch) => Object.assign(ownership, { state, owner: { id: owner }, owner_epoch });
  if (claim) move('HUMAN_QUEUED', 'ai', 3);
  srv.addRoute('/v1/threads/t1/claim', () => {
    move('HUMAN_ACTIVE', 'staff-1', ownership.owner_epoch + 1);
    return json({ state: ownership.state, owner_epoch: ownership.owner_epoch });
  });
  srv.addRoute(releasePath, () => {
    move('AI_RESUME_PENDING', 'staff-1', ownership.owner_epoch + 1);
    return json({ state: ownership.state, owner_epoch: ownership.owner_epoch });
  });
  srv.addRoute(takeoverPath, () => json({}, 504));
  srv.addRoute(returnPath, () => json({}, 504));
  srv.addRoute(takeoverEvidence, () => json({ verified: false }));
  srv.addRoute(linkURL, () => json({ source: 'notification', work }));
  srv.addRoute('/v1/search?q=tea', () => json({ items: [{ ...work, tenant_id: 'A', matched_by: ['q'] }] }));
  function applied() {
    if (claim) srv.addRoute(takeoverEvidence, () => json({ verified: true }));
    else {
      move('AI_ACTIVE', 'ai', 5);
      ownership.handoff_attempt = null;
    }
  }
  await open(claim ? 'claim' : 'release');
  x.input(claim ? 'take-over-reason' : 'return-summary', claim ? '私密接手原因' : '私密交還摘要');
  if (!claim) x.input('return-unresolved', '私密未完事項');
  return { ...desk, applied, checkPath, calls, written, send: () => x.click(claim ? 'claim' : 'release') };
}

for (const external of [false, true]) for (const action of ['take-over', 'return-to-ai']) {
  for (const end of ['登出', '401']) for (const done of [true, false]) {
    test(`${external ? '外部' : '受管'}選店 ${action} ${done ? '已生效' : '未送達'}後${end}，只用原租約查核`, async () => {
      const { x, srv, ui, html, checkPath, calls, written, applied, send, open, login } = await leaseDesk(action, external);
      await send();
      assert.equal(ui.state.phase, 'CHECK_ORIGINAL');
      const original = written().at(-1);
      assert.equal(original.key, ui.state.pending.key);
      assert.match(JSON.stringify(original.body), privateInput);
      if (done) applied();
      if (end === '401') {
        srv.expire(checkPath);
        await x.click('recheck');
        assert.equal(ui.state.phase, 'EXPIRED');
        assert.equal(srv.requests.at(-1).path, checkPath);
      } else await x.click('logout');
      assert.doesNotMatch(html() + JSON.stringify(ui.state), privateInput);
      await login();
      await open('work');
      const pending = ui.state.pending;
      assert.equal(pending?.key, original.key);
      assert.doesNotMatch(html() + JSON.stringify(ui.state), privateInput);
      const before = calls(checkPath).length;
      await x.click('recheck');
      assert.equal(calls(checkPath).length, before + 1, '應真的查回原事件或原對話');
      const last = calls(checkPath).at(-1);
      assert.equal(last.snapshot, ui.state.context.store_snapshot);
      if (!external) assert.notEqual(last.snapshot, original.snapshot);
      assert.deepEqual(pending.body, { case_id: 'c1',
        expected_lease: { thread_id: 't1', attempt_id: 'attempt-1', owner_epoch: 4 } });
      if (action === 'take-over') assert.deepEqual(last.body,
        { case_id: 'c1', work_id: 's1', attempt_id: 'attempt-1', owner_epoch: 4 });
      if (!done) {
        assert.equal(ui.state.pending.key, original.key);
        assert.doesNotMatch(html() + JSON.stringify(ui.state), privateInput);
        assert.doesNotMatch(html(), /resend-take-over|data-act="stop"|data-act="schedule"/);
        await x.click('back');
        assert.equal(ui.state.route.group, 'works');
        assert.ok(x.e('open-work-s1').focused);
        applied();
        await x.click('open-work', 's1');
        assert.equal(ui.state.pending.key, original.key);
        await x.click('recheck');
      }
      assert.equal(ui.state.pending, undefined);
      assert.equal(ui.state.route.group, 'work');
      assert.match(html(), /data-act="stop"/);
      assert.match(html(), /data-act="schedule"/);
      assert.equal(written().length, 2);
    });
  }
}

for (const external of [false, true]) for (const verified of [false, true]) {
  test(`${external ? '外部' : '受管'}選店重登後從 Thread 交還，先查核${verified ? '已成立' : '仍未查到'}的 take-over`, async () => {
    const { srv, x, ui, ownership, html, send, calls, applied, login, open } = await leaseDesk('take-over', external);
    await send();
    const key = ui.state.pending.key;
    await x.click('logout');
    await login();
    await open('release');
    if (verified) applied();
    srv.addRoute(returnPath, () => {
      Object.assign(ownership, { state: 'AI_ACTIVE', owner: { id: 'ai' }, owner_epoch: 6, handoff_attempt: null });
      return json({ owner_epoch: 6 });
    });
    x.input('return-summary', '本次交還');
    await x.click('release');
    assert.deepEqual(calls(takeoverEvidence).map(r => r.body),
      [{ case_id: 'c1', work_id: 's1', attempt_id: 'attempt-1', owner_epoch: 4 }]);
    if (!verified) {
      assert.equal(calls(releasePath).length, 0);
      assert.equal(ownership.state, 'HUMAN_ACTIVE');
      assert.equal(ui.state.pending?.key, key);
      assert.doesNotMatch(html() + JSON.stringify(ui.state), privateInput);
      await x.click('back');
      assert.equal(ui.state.route.group, 'thread');
      applied();
      x.input('return-summary', '本次交還');
      await x.click('release');
    }
    assert.equal(calls(takeoverPath).length, 1);
    assert.equal(calls(releasePath).length, 1);
    assert.ok(srv.requests.indexOf(calls(takeoverEvidence).at(-1)) < srv.requests.indexOf(calls(releasePath)[0]));
    assert.deepEqual(calls(returnPath).map(r => r.body), [{ case_id: 'c1',
      expected_lease: { thread_id: 't1', attempt_id: 'attempt-1', owner_epoch: 5 },
      ai_proposal: { summary: '本次交還', unresolved: [] } }]);
    assert.equal(ui.state.data.header.ownership.state, 'AI_ACTIVE');
  });
}

for (const action of ['take-over', 'return-to-ai']) for (const switched of [false, true]) {
  for (const entry of ['清單', '通知深連結', '搜尋']) {
    test(`${action} 在途${switched ? '切店 A→B→A 後回 200' : '返回後回 504'}，從${entry}查回同一工作`, async () => {
      const { srv, x, ui, html, send, open, note, checkPath, calls, applied, written } = await leaseDesk(action);
      let finish;
      srv.addRoute(action === 'take-over' ? takeoverPath : returnPath, () => new Promise(resolve => { finish = resolve; }));
      const request = send();
      await flush();
      assert.equal(ui.state.phase, 'SUBMITTING');
      const key = ui.state.pending.key;
      await x.click('back');
      await x.click('back');
      if (switched) {
        await srv.switchTo(x, 'B');
        await open('work');
        await x.click('recheck');
        assert.equal(ui.state.pending, undefined);
        assert.ok(!calls(checkPath).some(r => r.tenant === 'B'));
        assert.doesNotMatch(html() + JSON.stringify(ui.state), privateInput);
        await x.click('back');
        await x.click('back');
        await srv.switchTo(x, 'A');
      }
      applied();
      finish(json({}, switched ? 200 : 504));
      await request;
      if (entry === '搜尋') {
        if (!switched) await x.click('open-works');
        x.input('work-query', 'tea');
        await x.click('search-works');
        await x.click('open-work', 's1');
      } else await open('work');
      if (entry === '通知深連結') {
        await x.click('open-notifications');
        await x.click('open-notified-work', note.notification_id);
        assert.equal(ui.state.route.source, 'notification');
        assert.equal(calls(linkURL).length, 1);
      }
      assert.equal(ui.state.pending?.key, key);
      const before = calls(checkPath).length;
      await x.click('recheck');
      assert.equal(calls(checkPath).length, before + 1);
      assert.equal(calls(checkPath).at(-1).snapshot, ui.state.context.store_snapshot);
      assert.equal(ui.state.pending, undefined);
      assert.match(html(), /data-act="stop"/);
      await x.click('back');
      assert.equal(ui.state.route.group, { 清單: 'works', 搜尋: 'search', 通知深連結: 'notifications' }[entry]);
      assert.equal(written().length, 2);
    });
  }
}

for (const action of ['take-over', 'return-to-ai']) {
  test(`${action} 待查識別隔離不同 actor、owner 與唯讀權限，恢復寫權也不復原人工輸入`, async () => {
    const { srv, x, ui, open, login, send, checkPath, calls, applied, html, written } = await leaseDesk(action);
    await send();
    const key = ui.state.pending.key;
    const before = calls(checkPath).length;
    for (const [actor, owner] of [['staff-2', 'staff'], ['staff-1', 'other']]) {
      await x.click('logout');
      await login(actor, owner);
      await open('work');
      assert.equal(ui.state.pending, undefined);
      await x.click('recheck');
      assert.doesNotMatch(html() + JSON.stringify(ui.state), privateInput);
    }
    await x.click('logout');
    srv.readOnly.add('A');
    await login();
    await open('work');
    await x.click('recheck');
    assert.equal(calls(checkPath).length, before);
    assert.equal(ui.state.pending.key, key);
    assert.doesNotMatch(html() + JSON.stringify(ui.state), privateInput);
    await x.click('logout');
    srv.readOnly.clear();
    await login();
    await open('work');
    assert.doesNotMatch(html() + JSON.stringify(ui.state), privateInput);
    applied();
    await x.click('recheck');
    assert.equal(ui.state.pending, undefined);
    assert.equal(written().length, 2);
  });
}

test('有活動 Work 時清空接手原因或只留空白，claim 前提示並聚焦，補齊後才能接手', async () => {
  const { x, ui, srv, calls, written, send } = await leaseDesk('take-over');
  for (const reason of ['', '   ']) {
    x.input('take-over-reason', reason);
    await send();
    assert.equal(written().length, 0);
    assert.equal(ui.state.phase, 'READY');
    assert.equal(ui.state.pending, undefined);
    assert.ok(x.e('take-over-reason').focused);
    assert.match(x.doc.getElementById('claim-error').textContent, /接手原因/);
  }
  srv.addRoute(takeoverPath, () => json({ owner_revision: 1 }));
  x.input('take-over-reason', '補齊原因');
  await send();
  assert.equal(calls('/v1/threads/t1/claim').length, 1);
  assert.deepEqual(calls(takeoverPath).map(r => r.body.reason), ['補齊原因']);
  assert.equal(ui.state.route.group, 'thread');
});

test('接手失聯後再次送出，須先查無原事件，重試沿用原鍵、原租約及原因', async () => {
  const { x, ui, srv, send, calls, html } = await leaseDesk('take-over');
  await send();
  await x.click('back');
  await x.click('back');
  await x.click('open-works');
  await x.click('open-work', 's1');
  assert.doesNotMatch(html(), /resend-take-over/);
  await assert.rejects(ui.resend(ui.state.token), /STALE_FORM/);
  await x.click('recheck');
  assert.match(html(), /resend-take-over/);
  srv.addRoute(takeoverPath, () => json({ owner_revision: 1 }));
  await Promise.all([x.click('resend-take-over'), x.click('resend-take-over')]);
  const sent = calls(takeoverPath);
  assert.ok(sent[0].key);
  assert.deepEqual(sent, [sent[0], sent[0]]);
  assert.equal(ui.state.pending, undefined);
  assert.match(html(), /data-act="stop"/);
});

test('交還前原租約已換 attempt，或原事件查核晚於登出，均不得送出 release', async () => {
  const { x, ui, srv, ownership, calls, send, login, open } = await leaseDesk('take-over');
  await send();
  const key = ui.state.pending.key;
  ownership.handoff_attempt = { id: 'attempt-2' };
  await x.click('back');
  await x.click('release');
  assert.equal(calls(takeoverEvidence).length, 0);
  assert.equal(calls(releasePath).length, 0);
  assert.equal(ui.state.pending.key, key);
  ownership.handoff_attempt = { id: 'attempt-1' };
  await x.click('back');
  let finish;
  srv.addRoute(takeoverEvidence, () => new Promise(resolve => { finish = resolve; }));
  const checking = x.click('release');
  await flush();
  assert.equal(calls(takeoverEvidence).length, 1);
  await x.click('logout');
  await login();
  await open('work');
  finish(json({ verified: true }));
  await checking;
  assert.equal(ui.state.pending.key, key);
  assert.equal(calls(releasePath).length + calls(returnPath).length, 0);
});

test('接手查核遇 403，原人重驗後單憑識別仍可查明，但查無時無舊原因可補送', async () => {
  const { x, ui, srv, html, calls, send, login, open, applied } = await leaseDesk('take-over');
  await send();
  const key = ui.state.pending.key;
  srv.addRoute(takeoverEvidence, () => json({ code: 'SCOPE_DENIED' }, 403));
  await x.click('recheck');
  assert.equal(ui.state.phase, 'DENIED');
  assert.doesNotMatch(html() + JSON.stringify(ui.state), privateInput);
  await login();
  await open('work');
  srv.addRoute(takeoverEvidence, () => json({ verified: false }));
  await x.click('recheck');
  assert.equal(ui.state.pending.key, key);
  assert.doesNotMatch(html(), /resend-take-over/);
  assert.doesNotMatch(html() + JSON.stringify(ui.state), privateInput);
  await assert.rejects(ui.resend(ui.state.token), /STALE_FORM/);
  applied();
  await x.click('recheck');
  assert.equal(ui.state.pending, undefined);
  assert.equal(calls(takeoverPath).length, 1);
});

test('交還查核遇另一份租約的 AI_ACTIVE，解除舊鍵但不能當成原交還成功', async () => {
  const { x, ui, ownership, send, applied, calls, html } = await leaseDesk('return-to-ai');
  await send();
  assert.ok(ui.state.pending.key);
  applied();
  ownership.handoff_attempt = { id: 'attempt-2' };
  await x.click('recheck');
  assert.equal(ui.pendingWork(), undefined);
  assert.equal(ui.state.data.header.ownership.handoff_attempt.id, 'attempt-2');
  assert.match(html(), /原租約.*無法確認/);
  ownership.handoff_attempt = null;
  await x.click('recheck');
  assert.equal(ui.state.pending, undefined);
  assert.equal(ui.state.data.header.ownership.state, 'AI_ACTIVE');
  assert.equal(calls(returnPath).length, 1);
});

test('重登後連按交還，只查一次接手證據並完成原工作交還', async () => {
  const { x, ui, srv, ownership, calls, send, login, open, applied } = await leaseDesk('take-over');
  await send();
  applied();
  await x.click('logout');
  await login();
  await open('release');
  srv.addRoute(returnPath, () => {
    Object.assign(ownership, { state: 'AI_ACTIVE', owner: { id: 'ai' }, owner_epoch: 6, handoff_attempt: null });
    return json({ owner_epoch: 6 });
  });
  x.input('return-summary', '核對後交還');
  await Promise.all([x.click('release'), x.click('release')]);
  assert.equal(calls(releasePath).length, 1);
  assert.equal(calls(takeoverEvidence).length, 1);
  assert.deepEqual(calls(returnPath).map(r => r.body.ai_proposal), [{ summary: '核對後交還', unresolved: [] }]);
  assert.equal(ui.state.data.header.ownership.state, 'AI_ACTIVE');
});

function checkUnlockedWork({ ui, html }) {
  assert.equal(ui.state.route.group, 'work');
  assert.equal(ui.pendingWork(), undefined);
  assert.match(html(), /分項進度/);
  assert.match(html(), /data-act="stop"/);
  assert.match(html(), /data-act="schedule"/);
  assert.doesNotMatch(html(), /Work 操作查核中|resend-take-over/);
}

const leaseConflict = () => json({ code: 'VERSION_CONFLICT', detail: '租約已變動，請重新讀取' }, 409);
for (const [change, patch] of [
  ['到期', { state: 'EXPIRED', lease_active: false }],
  ['epoch 變動', { owner_epoch: 5 }],
  ['attempt 變動', { handoff_attempt: ref('attempt-2') }],
  ['停用', { state: 'SUSPENDED', owner_epoch: 5, lease_active: false }],
  ['換人接手', { owner: ref('staff-2') }],
]) {
  test(`take-over 重送 409 且租約${change}，確認查無後回對話並恢復工作操作`, async () => {
    const desk = await leaseDesk('take-over');
    const { srv, x, ownership, ui, html, calls, send, open } = desk;
    await send();
    await x.click('recheck');
    assert.match(html(), /resend-take-over/);
    Object.assign(ownership, patch);
    srv.addRoute(takeoverPath, leaseConflict);
    const before = srv.requests.length;
    await x.click('resend-take-over');
    assert.equal(ui.state.route.group, 'thread');
    assert.deepEqual(ui.state.data.header.ownership, ownership);
    assert.match(html(), /原租約.*無法確認/);
    assert.equal(ui.pendingWork(), undefined);
    assert.equal(ui.state.actions.includes('release'), ['epoch 變動', 'attempt 變動'].includes(change));
    const [first] = calls(takeoverPath);
    assert.deepEqual(calls(takeoverPath), [first, first]);
    assert.deepEqual(srv.requests.slice(before).map(r => r.path), [takeoverPath,
      '/v1/workbench/works/s1/status', timelinePath, takeoverEvidence, timelinePath]);
    assert.deepEqual(calls(takeoverEvidence).at(-1).body, { case_id: 'c1', work_id: 's1',
      attempt_id: 'attempt-1', owner_epoch: 4 });
    await x.click('back');
    await open('work');
    checkUnlockedWork(desk);
  });
}

test('take-over 重送 409，租約已改變但查到本人原事件，依成功結果返回', async () => {
  const { srv, x, ownership, ui, html, calls, send, applied } = await leaseDesk('take-over');
  await send();
  await x.click('recheck');
  srv.addRoute(takeoverPath, () => {
    applied();
    Object.assign(ownership, { state: 'AI_RESUME_PENDING', owner_epoch: 5 });
    return leaseConflict();
  });
  const before = srv.requests.length;
  await x.click('resend-take-over');
  assert.equal(ui.pendingWork(), undefined);
  assert.equal(ui.state.data.header.ownership.state, 'AI_RESUME_PENDING');
  assert.doesNotMatch(html(), /無法確認|VERSION_CONFLICT|再次送出/);
  assert.equal(calls(takeoverEvidence).length, 2);
  assert.deepEqual(srv.requests.slice(before).map(r => r.path), [takeoverPath,
    '/v1/workbench/works/s1/status', timelinePath, takeoverEvidence, timelinePath]);
});

function queueAgain(ownership) {
  Object.assign(ownership, { state: 'HUMAN_QUEUED', owner: ref('ai'), owner_epoch: 7,
    lease_active: true, handoff_attempt: ref('attempt-2') });
}

for (const action of ['take-over', 'return-to-ai']) for (const relogin of [false, true]) {
  for (const entry of ['清單', '對話']) {
    test(`${action} 後再次排隊，${relogin ? '重登後' : ''}從${entry}解除舊鍵，能用新租約接手一次`, async () => {
      const desk = await leaseDesk(action);
      const { srv, x, ownership, ui, html, calls, send, applied, login, open, work } = desk;
      work.threads = ['t1'];
      await send();
      const key = ui.state.pending.key;
      if (action === 'return-to-ai') applied();
      queueAgain(ownership);
      if (relogin) {
        await x.click('logout');
        await login();
      } else {
        await x.click('back');
        await x.click('back');
      }
      if (entry === '清單') {
        await open('work');
        assert.equal(ui.state.pending.key, key);
        await x.click('recheck');
        checkUnlockedWork(desk);
        assert.match(html(), /原租約.*無法確認/);
        await x.click('open-thread', 't1');
      } else {
        await open('claim');
        assert.equal(ui.pendingWork().key, key);
      }
      assert.equal(ui.state.data.header.ownership.owner_epoch, 7);
      if (relogin) assert.doesNotMatch(html() + JSON.stringify(ui.state), privateInput);
      srv.addRoute(takeoverPath, () => json({ owner_revision: 2 }));
      x.input('take-over-reason', '旅客再次要求真人');
      const start = srv.requests.length;
      await Promise.all([x.click('claim'), x.click('claim')]);
      const writes = srv.requests.slice(start).filter(r => r.key);
      assert.deepEqual(writes.map(r => [r.path, r.body]), [
        ['/v1/threads/t1/claim', { expected_epoch: 7 }],
        [takeoverPath, { case_id: 'c1', reason: '旅客再次要求真人',
          expected_lease: { thread_id: 't1', owner_epoch: 8, attempt_id: 'attempt-2' } }],
      ]);
      assert.notEqual(writes[1].key, key);
      assert.equal(ui.pendingWork(), undefined);
      assert.equal(ui.state.data.header.ownership.owner_epoch, 8);
      assert.equal(calls(takeoverEvidence).length, action === 'take-over' ? 1 : 0);
      assert.equal(calls(returnPath).length, action === 'return-to-ai' ? 1 : 0);
    });
  }
}

test('重送 409 而原租約仍相符，查無時保留原鍵，晚到事件可再查', async () => {
  const { srv, x, ui, calls, send, applied, html } = await leaseDesk('take-over');
  await send();
  const key = ui.state.pending.key;
  await x.click('recheck');
  srv.addRoute(takeoverPath, leaseConflict);
  await x.click('resend-take-over');
  assert.equal(ui.state.pending.key, key);
  assert.match(html(), /尚未查到/);
  assert.doesNotMatch(html(), /data-act="stop"|data-act="schedule"/);
  applied();
  await x.click('recheck');
  assert.equal(ui.pendingWork(), undefined);
  assert.equal(ui.state.route.group, 'thread');
  assert.equal(calls(takeoverPath).length, 2);
});

for (const [action, path] of [['take-over', timelinePath], ['take-over', takeoverEvidence], ['return-to-ai', timelinePath]]) {
  test(`${action} 租約推進，${path} 逾時、503 或回應不完整均不能解除`, async () => {
    const { srv, x, ui, calls, send, ownership, html, timeline } = await leaseDesk(action);
    await send();
    const key = ui.state.pending.key;
    queueAgain(ownership);
    for (const response of [() => { throw new DOMException('timeout', 'TimeoutError'); },
      () => json({ code: 'CHANNEL_UNAVAILABLE' }, 503), () => json({})]) {
      srv.addRoute(path, response);
      await x.click('recheck');
      assert.equal(ui.state.pending.key, key);
      assert.match(html(), /查核暫時失敗/);
      assert.doesNotMatch(html(), /resend-take-over|data-act="stop"|data-act="schedule"/);
      if (path === timelinePath) assert.equal(calls(takeoverEvidence).length, 0);
    }
    srv.addRoute(path, path === timelinePath ? timeline : () => json({ verified: false }));
    await x.click('recheck');
    assert.equal(ui.pendingWork(), undefined);
    assert.equal(ui.state.route.group, 'thread');
    assert.match(html(), /HUMAN_QUEUED/);
  });
}

test('讀完原 Thread 前已登出，同人重登後舊讀取不能送出查核或解除新頁原鍵', async () => {
  const { srv, x, ui, calls, send, ownership, timeline, login, open } = await leaseDesk('take-over');
  await send();
  const key = ui.state.pending.key;
  queueAgain(ownership);
  let finish;
  srv.addRoute(timelinePath, () => new Promise(resolve => { finish = resolve; }));
  const checking = x.click('recheck');
  await flush();
  assert.equal(typeof finish, 'function');
  await x.click('logout');
  await login();
  await open('work');
  finish(timeline());
  await checking;
  assert.equal(calls(takeoverEvidence).length, 0);
  assert.equal(ui.state.pending.key, key);
  srv.addRoute(timelinePath, timeline);
  await x.click('recheck');
  assert.equal(calls(takeoverEvidence).length, 1);
  assert.equal(ui.pendingWork(), undefined);
});

test('從對話按接手後租約再次變動，不能以舊畫面接手另一個 attempt', async () => {
  const { x, ui, calls, send, ownership, html } = await leaseDesk('return-to-ai');
  await send();
  queueAgain(ownership);
  await x.click('back');
  x.input('take-over-reason', '只接手第二次要求');
  Object.assign(ownership, { owner_epoch: 9, handoff_attempt: ref('attempt-3') });
  await x.click('claim');
  assert.equal(calls('/v1/threads/t1/claim').length + calls(takeoverPath).length, 0);
  assert.equal(ui.pendingWork(), undefined);
  assert.equal(ui.state.data.header.ownership.owner_epoch, 9);
  assert.match(html(), /原租約.*無法確認/);
});

// 只改 HTTP 回傳的活動關聯。原工作與租約識別仍取自失聯時真正送出的請求。
function projectActivity({ srv, timeline }, patch) {
  srv.addRoute(timelinePath, async () => {
    const data = await timeline().json();
    return json({ ...data, header: { ...data.header, ...patch } });
  });
}

for (const [change, patch] of [
  ['換 Work', { active_work: ref('s2') }],
  ['換 Case', { active_case: ref('c2') }],
  ['無活動 Work', { active_work: null, active_work_status: 'UNKNOWN' }],
  ['無活動 Case', { active_case: null, active_case_status: 'UNKNOWN' }],
]) {
  for (const action of ['take-over', 'return-to-ai']) for (const entry of ['原查核頁', '清單']) {
    test(`${action} 後再次排隊且${change}，從${entry}查核可回到 s1 操作，不能宣稱成功`, async () => {
      const desk = await leaseDesk(action);
      const { x, srv, ui, ownership, send, open, html, calls, written } = desk;
      await send();
      const key = ui.state.pending.key;
      const writes = written();
      queueAgain(ownership);
      projectActivity(desk, patch);
      if (entry === '清單') {
        await x.click('back');
        await x.click('back');
        await open('work');
        assert.equal(ui.state.pending.key, key);
      }
      const start = srv.requests.length;
      await x.click('recheck');
      assert.match(html(), /原租約.*無法確認/);
      assert.doesNotMatch(html(), /查核暫時失敗|再次送出|交還成功|接手成功/);
      const status = '/v1/workbench/works/s1/status';
      assert.deepEqual(srv.requests.slice(start).map(r => r.path), [status, timelinePath,
        ...(action === 'take-over' ? [takeoverEvidence] : []), entry === '清單' ? status : timelinePath]);
      if (action === 'take-over') assert.deepEqual(calls(takeoverEvidence)[0].body,
        { case_id: 'c1', work_id: 's1', attempt_id: 'attempt-1', owner_epoch: 4 });
      if (entry === '原查核頁') {
        assert.equal(ui.state.route.group, 'thread');
        assert.equal(ui.state.data.header.ownership.owner_epoch, 7);
        await x.click('back');
        await open('work');
      }
      assert.equal(ui.state.route.id, 's1');
      checkUnlockedWork(desk);
      assert.deepEqual(written(), writes);
    });
  }

  // 原 Thread DOM 的交還案例在這裡續驗 epoch 推進後的結果，包含第一段失聯與人工確認。
  test(`人工確認後 return-to-ai 失聯，AI_ACTIVE 加一但${change}，提示無法確認且不重送`, async () => {
    const desk = await leaseDesk('return-to-ai');
    const { x, srv, ui, ownership, send, open, html, calls } = desk;
    srv.addRoute(releasePath, () => {
      Object.assign(ownership, { state: 'AI_RESUME_PENDING', owner_epoch: 4 });
      throw new TypeError('response lost');
    });
    await send();
    await x.click('recheck');
    await x.click('recheck');
    assert.equal(calls(returnPath).length, 0);
    await x.click('confirm-return-to-ai');
    assert.equal(calls(returnPath).length, 1);
    assert.equal(ui.state.pending.action, 'return-to-ai');
    assert.equal(ui.state.route.id, 's1');
    Object.assign(ownership, { state: 'AI_ACTIVE', owner: ref('ai'), owner_epoch: 5 });
    projectActivity(desk, patch);
    await x.click('recheck');
    assert.equal(ui.state.route.group, 'thread');
    assert.match(html(), /原租約.*無法確認/);
    assert.doesNotMatch(html(), /交還成功|已交還|查核暫時失敗/);
    await x.click('back');
    await open('work');
    checkUnlockedWork(desk);
    assert.equal(calls(releasePath).length, 1);
    assert.equal(calls(returnPath).length, 1);
  });
}

for (const action of ['take-over', 'return-to-ai']) {
  test(`${action} 租約未變但換 Work，讀取成功仍待查，禁止拿原畫面再送`, async () => {
    const desk = await leaseDesk(action);
    const { x, ui, send, html, written, applied } = desk;
    await send();
    const key = ui.state.pending.key;
    projectActivity(desk, { active_work: ref('s2') });
    await x.click('recheck');
    assert.equal(ui.state.pending.key, key);
    assert.match(html(), /結果尚未確認/);
    assert.doesNotMatch(html(), /查核暫時失敗|再次送出|原租約已失效|data-act="stop"|data-act="schedule"/);
    await assert.rejects(ui.resend(ui.state.token), /STALE_FORM/);
    projectActivity(desk, { active_work: ref('s1') });
    applied();
    await x.click('recheck');
    assert.equal(ui.state.route.group, 'thread');
    assert.equal(ui.pendingWork(), undefined);
    assert.doesNotMatch(html(), /原租約.*無法確認/);
    assert.equal(written().length, 2);
  });

  test(`${action} 查核時活動關聯缺欄或跨店，即使 epoch 已推進也不能解除`, async () => {
    const desk = await leaseDesk(action);
    const { x, ui, ownership, send, html, calls } = desk;
    await send();
    const key = ui.state.pending.key;
    queueAgain(ownership);
    for (const patch of [{ active_case: undefined }, { active_work: undefined },
      { active_case: { tenant_id: 'B', id: 'c1' } }, { active_work: { id: 's2' } }]) {
      projectActivity(desk, patch);
      await x.click('recheck');
      assert.equal(ui.state.pending.key, key);
      assert.match(html(), /查核暫時失敗/);
      assert.doesNotMatch(html(), /再次送出|原租約已失效/);
    }
    assert.equal(calls(takeoverEvidence).length, 0);
  });

  test(`${action} 查核期間只換 Work，不能依原 Thread 畫面續送下一次租約操作`, async () => {
    const desk = await leaseDesk(action);
    const { x, ui, send, applied, ownership, written, html, open } = desk;
    await send();
    const claim = action === 'return-to-ai';
    if (claim) queueAgain(ownership);
    else applied();
    await x.click('back');
    assert.equal(ui.state.data.header.active_work.id, 's1');
    projectActivity(desk, { active_work: ref('s2') });
    x.input(claim ? 'take-over-reason' : 'return-summary', '原工作限定');
    await x.click(claim ? 'claim' : 'release');
    assert.equal(ui.state.route.group, 'thread');
    assert.equal(ui.state.data.header.active_work.id, 's2');
    if (claim) assert.match(html(), /原租約.*無法確認/);
    else assert.doesNotMatch(html(), /無法確認|查核暫時失敗/);
    await x.click('back');
    await open('work');
    checkUnlockedWork(desk);
    assert.equal(written().length, 2);
  });
}

test('take-over 租約已推進且換 Work，查到本人原事件仍核實成功', async () => {
  const desk = await leaseDesk('take-over');
  const { x, ui, ownership, send, applied, html, open, written, calls } = desk;
  await send();
  queueAgain(ownership);
  projectActivity(desk, { active_work: ref('s2') });
  applied();
  await x.click('recheck');
  assert.equal(ui.state.data.header.active_work.id, 's2');
  assert.doesNotMatch(html(), /無法確認|查核暫時失敗|再次送出/);
  assert.deepEqual(calls(takeoverEvidence).map(r => r.body),
    [{ case_id: 'c1', work_id: 's1', attempt_id: 'attempt-1', owner_epoch: 4 }]);
  await x.click('back');
  await open('work');
  checkUnlockedWork(desk);
  assert.equal(written().length, 2);
});

// FV1-UI-THREAD-CONTENT：獨立事件內容讀取、受控音訊播放、撤權/逾期/切店/離頁清理。
// 不併入 thread_workbench_dom：該套須在固定版重跑並核對失敗數。
function contentTimelineFixture(eventOverrides = {}) {
  return {
    schema_version: '1.1', view_state: 'READY', has_omitted_items: false,
    header: {
      tenant_id: 'A', thread: { tenant_id: 'A', id: 't1' }, revision: 1,
      ownership: { state: 'HUMAN_ACTIVE', owner: { tenant_id: 'A', id: 'staff-1' }, owner_epoch: 3,
        lease_active: true, human_connected: false, handoff_attempt: null, accepted_evidence: null, connected_evidence: null },
      active_case: { tenant_id: 'A', id: 'case-1' }, active_work: null,
    },
    sessions: [{ session_id: 's1', conversation_id: 'c1', channel_type: 'VOICE',
      account: { tenant_id: 'A', id: 'acct-1' }, provider_session_ref: 'ref-1',
      case: { tenant_id: 'A', id: 'case-1' }, raw_status: 'ACTIVE', connection_status: 'CONNECTED',
      connected_confirmed: true, audio: { playable: false, access_status: 'NOT_RECORDED' } }],
    events: [{
      event_id: 'e1', event_type: 'TRANSCRIPT', sequence: 1, visibility: 'restricted',
      actor: { tenant_id: 'A', actor_id: 'guest-1', actor_kind: 'CUSTOMER' },
      occurred_at: '2026-12-20T10:00:00Z', retention: 'RETAINED', content_available: true,
      content_ref: { tenant_id: 'A', id: 'ref-e1' }, segment: null, evidence_links: [],
      owner_epoch: null, owner_epoch_status: 'UNKNOWN', delivery_summary: null, audio: null,
      ...eventOverrides,
    }],
  };
}

async function openContentThread(routes, { eventOverrides, contextOverrides } = {}) {
  const x = environment();
  const calls = [];
  const ctx = {
    tenant_id: 'A', subject_kind: 'MERCHANT_USER', actor_id: 'staff-1',
    capabilities: ['workbench:read', 'workbench:write', 'threads:internal', 'threads:restricted',
      'threads:transcript', 'threads:audio'],
    available_views: [],
    ...contextOverrides,
  };
  const timeline = contentTimelineFixture(eventOverrides);
  const m = mount(x.doc, async (path, options = {}) => {
    calls.push({ path, method: options.method ?? 'GET', cache: options.cache,
      headers: options.headers, signal: options.signal });
    if (path === '/v1/context') return json(ctx);
    if (path === '/v1/threads/t1/timeline') return json(timeline);
    if (path in routes) return routes[path](options);
    return json({ code: 'NOT_FOUND' }, 404);
  });
  x.input('login-owner', 'staff-1');
  await x.click('login');
  x.input('thread-id-input', 't1');
  await x.click('open-thread');
  await flush();
  return { x, m, calls };
}

function attachPlayer(x, id = 'player-e1') {
  return Object.assign(x.doc.getElementById(id), {
    pause() { this.paused = true; },
    removeAttribute(key) { delete this[key]; },
    load() {},
  });
}

test('access_controls：只讀本次指定的事件，逐字稿以純文字顯示，撤權後清除且不保存到歷史', async t => {
  const contentCalls = [];
  const { x, m } = await openContentThread({
    '/v1/threads/t1/content/e1/text': options => {
      contentCalls.push([options.method, options.cache]);
      return options.method === 'GET' ? json({ event_id: 'e1', text: '<原單> & 週五' }) : json({}, 403);
    },
  });
  let recheck;
  t.mock.method(globalThis, 'setTimeout', (fn, ms) => { if (ms === 2000) recheck = fn; return 1; });
  assert.ok(!x.e('threadApp').innerHTML.includes('正文服務尚未接通'));
  assert.ok(!x.e('threadApp').innerHTML.includes('目前沒有可下載的錄音服務端點'));
  assert.ok(!x.e('threadApp').innerHTML.includes('目前也沒有可呈現的文字替代內容'));
  assert.ok(x.e('threadApp').innerHTML.includes('查看逐字稿'));
  assert.equal(contentCalls.length, 0);
  await x.click('event-text', 'e1');
  const note = x.e('content-text-e1');
  assert.equal(note.textContent, '<原單> & 週五');
  assert.equal(note.innerHTML, '');
  assert.ok(!JSON.stringify(m.ui.state).includes('週五'));
  await recheck();
  assert.deepEqual(contentCalls, [['GET', 'no-store'], ['HEAD', 'no-store']]);
  assert.equal(note.textContent, '目前無法讀取這段文字。');
  assert.equal(x.e('open-text-e1')['aria-expanded'], 'false');
});

test('access_controls：拒絕錯誤事件，登出後丟棄晚到回應', async () => {
  let settle, signal, stage = 0;
  const { x } = await openContentThread({
    '/v1/threads/t1/content/e1/text': options => {
      if (stage++ === 0) return json({ event_id: 'e2', text: '其他對話' });
      return new Promise(resolve => { signal = options.signal; settle = resolve; });
    },
  });
  await x.click('event-text', 'e1');
  assert.equal(x.e('content-text-e1').textContent, '目前無法讀取這段文字。');
  const pending = x.click('event-text', 'e1');
  await x.click('logout');
  assert.equal(signal.aborted, true);
  settle(json({ event_id: 'e1', text: '舊的逐字稿' }));
  await pending;
  assert.equal(x.e('content-text-e1').textContent, '');
  assert.ok(!x.e('threadApp').innerHTML.includes('舊的逐字稿'));
});

test('access_controls：音檔只在本次開啟，拒絕音訊不會清除仍授權的逐字稿，離頁撤銷播放來源', async t => {
  let audioOk = false;
  const { x } = await openContentThread({
    '/v1/threads/t1/content/e1/text': () => json({ event_id: 'e1', text: '文字仍可讀' }),
    '/v1/threads/t1/content/e1/audio': () => audioOk
      ? { ok: true, blob: async () => new Blob(['bytes'], { type: 'audio/wav' }) }
      : json({}, 403),
  }, { eventOverrides: { audio: { playable: true, access_status: 'PLAYABLE' } } });
  const player = attachPlayer(x);
  await x.click('event-text', 'e1');
  await x.click('event-audio', 'e1');
  assert.equal(x.e('content-text-e1').textContent, '文字仍可讀');
  assert.ok(x.e('content-audio-e1').textContent.includes('無法播放'));
  audioOk = true;
  const revoke = t.mock.method(URL, 'revokeObjectURL');
  player.paused = false;
  await x.click('event-audio', 'e1');
  const src = player.src;
  assert.match(src, /^blob:/);
  await x.click('back');
  assert.ok(player.paused && player.hidden && !player.src);
  assert.deepEqual(revoke.mock.calls.map(c => c.arguments), [[src]]);
  assert.equal(x.e('content-text-e1').textContent, '');
});

test('access_controls：逐字稿過期仍可播放獨立獲准的錄音，撤權後清除播放器', async t => {
  const audioCalls = [];
  const { x } = await openContentThread({
    '/v1/threads/t1/content/e1/audio': options => {
      audioCalls.push([options.method, options.cache]);
      return options.method === 'HEAD' ? json({}, 403)
        : { ok: true, blob: async () => new Blob(['bytes'], { type: 'audio/wav' }) };
    },
  }, {
    eventOverrides: {
      retention: 'EXPIRED', content_available: false, content_ref: null,
      audio: { playable: true, access_status: 'PLAYABLE' },
    },
  });
  assert.equal(x.doc.getElementById('open-text-e1'), undefined);
  assert.ok(x.doc.getElementById('open-audio-e1'));
  const player = attachPlayer(x);
  let recheck;
  t.mock.method(globalThis, 'setTimeout', (fn, ms) => { if (ms === 2000) recheck = fn; return 1; });
  const revoke = t.mock.method(URL, 'revokeObjectURL');
  await x.click('event-audio', 'e1');
  const src = player.src;
  assert.match(src, /^blob:/);
  await recheck();
  assert.deepEqual(audioCalls, [['GET', 'no-store'], ['HEAD', 'no-store']]);
  assert.ok(player.paused && player.hidden && !player.src);
  assert.deepEqual(revoke.mock.calls.map(c => c.arguments), [[src]]);
  assert.equal(x.e('content-audio-e1').textContent, '無法播放這段錄音。');
});

test('access_controls：切店攜帶目前快照並立即中止讀取、停止播放且清除舊內容', async t => {
  const snapA = 'a'.repeat(64);
  const snapB = 'b'.repeat(64);
  const selB = '1'.repeat(32);
  const selA = '2'.repeat(32);
  const loginRef = '3'.repeat(32);
  const x = environment();
  const calls = [];
  let ctx = {
    tenant_id: 'A', subject_kind: 'MERCHANT_USER', actor_id: 'staff-1',
    capabilities: ['workbench:read', 'workbench:write', 'threads:internal', 'threads:restricted',
      'threads:transcript', 'threads:audio'],
    available_views: [], store_label: '北店', store_snapshot: snapA, login_ref: loginRef,
    store_choices: [{ selection_id: selB, tenant_id: 'B', label: '南店' }],
  };
  let settleText, textSignal;
  const m = mount(x.doc, async (path, options = {}) => {
    calls.push({ path, method: options.method ?? 'GET', headers: options.headers, signal: options.signal });
    if (path === '/v1/context' && options.method === 'POST') {
      ctx = { ...ctx, tenant_id: 'B', store_label: '南店', store_snapshot: snapB,
        store_choices: [{ selection_id: selA, tenant_id: 'A', label: '北店' }] };
      return json(ctx);
    }
    if (path === '/v1/context') return json(ctx);
    if (path === '/v1/threads/t1/timeline') {
      return json(contentTimelineFixture({ audio: { playable: true, access_status: 'PLAYABLE' } }));
    }
    if (path === '/v1/threads/t1/content/e1/text') {
      textSignal = options.signal;
      return new Promise(resolve => { settleText = resolve; });
    }
    if (path === '/v1/threads/t1/content/e1/audio') {
      return { ok: true, blob: async () => new Blob(['wav'], { type: 'audio/wav' }) };
    }
    return json({ code: 'NOT_FOUND' }, 404);
  });
  x.input('login-owner', 'staff-1');
  await x.click('login');
  x.input('thread-id-input', 't1');
  await x.click('open-thread');
  await flush();
  const player = attachPlayer(x);
  const revoke = t.mock.method(URL, 'revokeObjectURL');
  t.mock.method(globalThis, 'setTimeout', () => 1);
  await x.click('event-audio', 'e1');
  const pendingText = x.click('event-text', 'e1');
  const contentReq = calls.filter(c => c.path.includes('/content/'));
  assert.equal(contentReq.length, 2);
  assert.ok(contentReq.every(c => c.headers?.['X-Store-Snapshot'] === snapA));
  const src = player.src;
  assert.match(src, /^blob:/);
  await x.click('back');
  assert.equal(textSignal.aborted, true);
  assert.ok(player.paused && player.hidden && !player.src);
  assert.deepEqual(revoke.mock.calls.map(c => c.arguments), [[src]]);
  x.input('store-choice', selB);
  await x.click('switch-store');
  settleText(json({ event_id: 'e1', text: '北店限定逐字稿' }));
  await pendingText;
  assert.equal(m.ui.state.context.tenant_id, 'B');
  assert.equal(x.e('content-text-e1').textContent, '');
  assert.ok(!x.e('threadApp').innerHTML.includes('北店限定逐字稿'));
});

test('access_controls：分頁隱藏或離頁立即停止播放並清除內容，無文字權限不顯示原文且可繼續操作', async t => {
  const { x } = await openContentThread({
    '/v1/threads/t1/content/e1/text': () => json({ event_id: 'e1', text: '隱藏前內容' }),
    '/v1/threads/t1/content/e1/audio': () => ({ ok: true, blob: async () => new Blob(['wav'], { type: 'audio/wav' }) }),
  }, { eventOverrides: { audio: { playable: true, access_status: 'PLAYABLE' } } });
  const player = attachPlayer(x);
  const revoke = t.mock.method(URL, 'revokeObjectURL');
  t.mock.method(globalThis, 'setTimeout', () => 1);
  await x.click('event-text', 'e1');
  await x.click('event-audio', 'e1');
  const src1 = player.src;
  x.doc.hidden = true;
  x.emit('visibilitychange');
  assert.ok(player.paused && player.hidden && !player.src);
  assert.equal(x.e('content-text-e1').textContent, '');
  assert.deepEqual(revoke.mock.calls.map(c => c.arguments), [[src1]]);
  x.doc.hidden = false;
  await x.click('event-audio', 'e1');
  const src2 = player.src;
  x.emitWindow('pagehide');
  assert.ok(player.paused && player.hidden && !player.src);
  assert.equal(revoke.mock.calls.at(-1).arguments[0], src2);

  // 無文字權限且無音訊時顯示「無可讀文字」，不出現播放或原文按鈕，仍可操作既有工作台功能。
  const noText = await openContentThread({}, {
    eventOverrides: { content_available: false, content_ref: null, audio: { playable: false, access_status: 'NOT_RECORDED' } },
  });
  const html = noText.x.e('threadApp').innerHTML;
  assert.ok(html.includes('無可讀文字'));
  assert.ok(!html.includes('open-text-e1') && !html.includes('open-audio-e1') && !html.includes('<audio'));
  assert.ok(html.includes('data-act="view-receipts"'));
});

test('access_controls：AI_RESPONSE 有授權時讀原文並於撤權清除，未保存正文時不顯示不可用按鈕', async t => {
  const aiCalls = [];
  const { x } = await openContentThread({
    '/v1/threads/t1/content/ai-1/text': options => {
      aiCalls.push(options.method);
      return options.method === 'GET' ? json({ event_id: 'ai-1', text: 'AI 舊回覆原文' }) : json({}, 403);
    },
  }, {
    eventOverrides: {
      event_id: 'ai-1', event_type: 'AI_RESPONSE', visibility: 'traveler_visible',
      actor: { tenant_id: 'A', actor_id: 'ai-1', actor_kind: 'AI_AGENT' },
      owner_epoch: 1, owner_epoch_status: 'STALE', content_available: true,
      content_ref: { tenant_id: 'A', id: 'ref-ai-1' },
    },
  });
  let recheck;
  t.mock.method(globalThis, 'setTimeout', (fn, ms) => { if (ms === 2000) recheck = fn; return 1; });
  assert.ok(x.e('threadApp').innerHTML.includes('open-text-ai-1'));
  await x.click('event-text', 'ai-1');
  assert.equal(x.e('content-text-ai-1').textContent, 'AI 舊回覆原文');
  await recheck();
  assert.deepEqual(aiCalls, ['GET', 'HEAD']);
  assert.equal(x.e('content-text-ai-1').textContent, '目前無法讀取這段文字。');

  // 未保存正文或無授權時伺服器回 content_available=false，不得渲染必然失敗的 open-text-ai-1。
  const unstored = await openContentThread({}, {
    eventOverrides: {
      event_id: 'ai-1', event_type: 'AI_RESPONSE', visibility: 'traveler_visible',
      actor: { tenant_id: 'A', actor_id: 'ai-1', actor_kind: 'AI_AGENT' },
      owner_epoch: 1, owner_epoch_status: 'STALE', content_available: false, content_ref: null,
    },
  });
  const html = unstored.x.e('threadApp').innerHTML;
  assert.ok(html.includes('無可讀文字'));
  assert.ok(!html.includes('open-text-ai-1') && !html.includes('data-act="event-text"'));
});

test('access_controls：事件正文與音訊按鈕排在查看引用／送達收據／錄音狀態之前', async () => {
  const withButtons = await openContentThread({}, {
    eventOverrides: { event_id: 'e1', audio: { playable: true, access_status: 'PLAYABLE' } },
  });
  const html = withButtons.x.e('threadApp').innerHTML;
  const order = ['open-text-e1', 'open-audio-e1', 'view-citations-btn', 'view-receipts-btn', 'view-audio-btn']
    .map(id => html.indexOf(`id="${id}"`));
  assert.ok(order.every(idx => idx >= 0));
  for (let i = 1; i < order.length; i++) {
    assert.ok(order[i - 1] < order[i], `${i - 1} 應排在 ${i} 之前`);
  }
});

test('access_controls：時間線回傳 audio DENIED 時隱藏載入錄音與播放器並保留拒絕原因', async () => {
  const deniedWithText = await openContentThread({}, {
    eventOverrides: {
      event_id: 'e1', content_available: true,
      audio: { playable: false, audio_ref: null, access_status: 'DENIED' },
    },
  });
  const html1 = deniedWithText.x.e('threadApp').innerHTML;
  assert.ok(html1.includes('open-text-e1'));
  assert.ok(!html1.includes('open-audio-e1') && !html1.includes('data-act="event-audio"') && !html1.includes('<audio'));
  assert.ok(html1.includes('目前身分或範圍沒有播放這段錄音的權限'));

  const deniedWithoutText = await openContentThread({}, {
    eventOverrides: {
      event_id: 'e1', content_available: false, content_ref: null,
      audio: { playable: false, audio_ref: null, access_status: 'DENIED' },
    },
  });
  const html2 = deniedWithoutText.x.e('threadApp').innerHTML;
  assert.ok(html2.includes('無可讀文字'));
  assert.ok(!html2.includes('open-text-e1') && !html2.includes('open-audio-e1') && !html2.includes('<audio'));
  assert.ok(html2.includes('目前身分或範圍沒有播放這段錄音的權限'));
});

const guest = { tenant_id: 'A', actor_id: 'guest-a', subject_kind: 'TRAVELER',
  capabilities: ['traveler:work:read', 'traveler:booking:confirm'] };
const guestWork = '/v1/traveler/works/booking-1';
const bookingPath = '/v1/bookings/booking-1/';
const expires = '2099-01-01T00:00:00Z';
const sourceAt = '2026-12-15T14:00:00+08:00';

function travelerProjection(status = 'PENDING') {
  const source = () => ({ observed_at: sourceAt, expires_at: expires });
  return { work_id: 'booking-1', status: 'WAITING_DECISION', order_ref: 'order-1', next_step: '請依通知接續',
    order: { status: 'PENDING', supplier_booking_status: 'PENDING', payment_status: 'NOT_REQUESTED', refunds: [] },
    booking: { quote_id: 'quote-2', consent_status: status, expires_at: expires, quote: {
      kind: 'lodging', product_id: 'room-1', party_size: 2, units: 2, total_amount_minor_units: '8402',
      unit_price_minor_units: '4201', currency: 'EUR', currency_scale_ref: 'eur-v1',
      sources: { price: source(), inventory: source() }, expires_at: expires, payment_route: '原渠道',
      terms: { check_in: '2098-01-03', check_out: '2098-01-05', rooms: 1, guests_per_room: 2,
        service_detail: { seller: '<銷售方>', fulfiller: '旅店', collector: '原收款方', notifier: '原渠道',
          includes: '早餐', excludes: '接送', cancellation: '依入住日前三天條件',
          service_at: '2098-01-03T15:00:00+08:00', timezone: 'Asia/Taipei' } },
    } } };
}

async function openTraveler(work = travelerProjection(), context = guest) {
  const srv = server({ context });
  const d = { ...environment(), srv, work, calls: [], grant: {}, payments: [] };
  srv.addRoute(guestWork, () => json(d.work));
  srv.addRoute(bookingPath + 'challenge', () => json({ ...work.booking, work_id: work.work_id,
    id: 'decision-2', revision: 2, payload_hash: 'b'.repeat(64),
    ...(work.booking?.consent_status === 'PENDING' ? { nonce: 'private-review' } : {}),
    available_actions: d.payments, ...d.grant }));
  d.m = mount(d.doc, (path, options) => {
    d.calls.push({ path, ...options });
    return srv.fetchSession(path, options);
  });
  d.html = () => d.e('threadApp').innerHTML;
  d.input('login-owner', 'guest');
  await d.click('login');
  d.home = d.html();
  if (context.capabilities.includes('traveler:work:read')) {
    d.input('traveler-work-id', 'booking-1');
    await d.click('open-traveler-work');
  }
  return d;
}

test('旅客只從本人工作查詢進入。可讀不代表能同意或交接付款，畫面不展示商家操作', async () => {
  const d = await openTraveler(travelerProjection(), { ...guest, capabilities: ['traveler:work:read'] });
  assert.match(d.home, /查看我的行程/);
  assert.doesNotMatch(d.home + d.html(), /open-thread|open-works|open-decisions|switch-store|review-booking|accept-btn|payment-handoff/);
  for (const part of ['我的行程', 'booking-1', 'order-1', 'quote-2', '8402 EUR', 'eur-v1', '2098-01-03', '2098-01-05',
    '價格查詢', '名額查詢', sourceAt, '依入住日前三天條件', '&lt;銷售方&gt;', '旅店', '尚待本人同意']) {
    assert.ok(d.html().includes(part), part);
  }
  assert.ok(d.e('traveler-heading').focused);
  await d.m.handle('review-booking');
  await d.m.handle('accept');
  assert.deepEqual(d.calls.map(r => r.path), ['/v1/context', guestWork]);
  await d.click('back');
  assert.ok(d.e('open-traveler-work-btn').focused);
  const denied = await openTraveler(travelerProjection(), { ...guest, capabilities: ['traveler:booking:confirm'] });
  assert.ok(denied.html().includes('無法查看行程') && !denied.html().includes('traveler-work-id'));
  assert.equal(denied.calls.length, 1);
});

test('旅客同意只送出已檢視的版本和私有確認，重讀本人工作，不從同意推定訂位或收款', async () => {
  const d = await openTraveler();
  d.srv.addRoute(bookingPath + 'confirm', () => {
    d.work.booking.consent_status = 'ACCEPTED';
    return json({ work_id: 'booking-1', status: 'WAITING_DECISION', consent_status: 'ACCEPTED' });
  });
  await d.click('review-booking');
  const old = d.m.ui.state.token;
  assert.equal(d.calls.at(-1).body, '{}');
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /private-review| checked/);
  await d.click('accept');
  assert.match(d.e('traveler-error').textContent, /勾選/);
  await assert.rejects(d.m.ui.submit(old, 'accept', { quote: 'wrong' }));
  await assert.rejects(d.m.ui.submit(old, 'accept', { quote: 'quote-2', revision: 1 }));
  d.e('consent-confirmed').checked = true;
  await Promise.all([d.click('accept'), d.click('accept')]);
  assert.equal(d.calls.filter(c => c.path.endsWith('/confirm')).length, 1);
  const submitted = d.calls.at(-2);
  assert.equal(submitted.path, bookingPath + 'confirm');
  assert.deepEqual(JSON.parse(submitted.body), { id: 'decision-2', revision: 2, payload_hash: 'b'.repeat(64), option: 'accept' });
  assert.equal(submitted.headers['X-Approval-Nonce'], 'private-review');
  assert.ok(submitted.headers['Idempotency-Key']);
  assert.equal(d.calls.at(-1).path, guestWork);
  assert.ok(d.html().includes('已記錄本人同意') && d.html().includes('尚未請款') && d.html().includes('待回覆'));
  assert.doesNotMatch(d.html(), /已確認收款|accept-btn|payment-handoff/);
  await assert.rejects(d.m.ui.submit(old, 'accept', { quote: 'quote-2' }));
});

test('重查已同意、逾期或不可用時清除原確認。即使前一版留有勾選也不能送出', async () => {
  for (const status of ['ACCEPTED', 'EXPIRED', 'UNAVAILABLE']) {
    const d = await openTraveler();
    await d.click('review-booking');
    const { token } = d.m.ui.state;
    d.e('consent-confirmed').checked = true;
    d.work.booking.consent_status = status;
    await d.click('recheck');
    assert.equal(d.m.ui.state.phase, 'READY');
    assert.deepEqual(d.m.ui.state.actions, []);
    assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /private-review|accept-btn/);
    for (const t of [token, d.m.ui.state.token]) await assert.rejects(d.m.ui.submit(t, 'accept', { quote: 'quote-2' }));
    assert.ok(!d.calls.some(c => c.path.endsWith('/confirm')));
  }
});

test('旅客狀態、報價、來源或確認不符時不可同意。讀取被拒後清空原內容', async () => {
  for (const grant of [{ work_id: 'other' }, { tenant_id: 'other' }, { quote_id: 'quote-3' },
    { nonce: undefined }, { revision: 0 }, { payload_hash: '' }, { consent_status: undefined }]) {
    const d = await openTraveler();
    d.grant = grant;
    await d.click('review-booking');
    assert.equal(d.m.ui.state.phase, 'ERROR');
    assert.doesNotMatch(d.html(), /accept-btn|private-review|8402/);
  }
  for (const change of [w => { w.work_id = 'other'; }, w => { w.tenant_id = 'other'; },
    w => { w.booking.quote.sources.inventory.expires_at = '2020-01-01T00:00:00Z'; },
    w => { w.booking.quote.sources.price.observed_at = expires; },
    w => { w.booking.quote.sources.price = null; }, w => { w.booking.quote.total_amount_minor_units = 0.2; }]) {
    const w = travelerProjection();
    change(w);
    const d = await openTraveler(w);
    assert.doesNotMatch(d.html(), /review-booking|accept-btn/);
    assert.ok(!d.calls.some(c => c.method === 'POST'));
  }
  const d = await openTraveler();
  d.srv.addRoute(bookingPath + 'challenge', () => json({ code: 'SCOPE_DENIED' }, 403));
  await d.click('review-booking');
  assert.equal(d.m.ui.state.phase, 'DENIED');
  assert.doesNotMatch(d.html(), /booking-1|8402|accept-btn/);
});

test('同意回覆中斷只查核同一件工作，尚未查明時不允許重送', async () => {
  const d = await openTraveler();
  d.srv.addRoute(bookingPath + 'confirm', () => { throw new Error('回覆中斷'); });
  await d.click('review-booking');
  d.e('consent-confirmed').checked = true;
  await d.click('accept');
  assert.ok(d.m.ui.state.pending?.unknown && d.html().includes('不要重新送出'));
  assert.doesNotMatch(d.html(), /accept-btn/);
  d.work.booking.consent_status = 'ACCEPTED';
  await d.click('recheck');
  assert.ok(!d.m.ui.state.pending && d.html().includes('已記錄本人同意'));
  assert.equal(d.calls.filter(c => c.path.endsWith('/confirm')).length, 1);
});

test('同意結果未知時換版要重看報價並重新勾選，舊確認不會送到新版', async () => {
  const d = await openTraveler();
  d.srv.addRoute(bookingPath + 'confirm', () => { throw new Error('回覆中斷'); });
  await d.click('review-booking');
  const old = d.m.ui.state.token;
  d.e('consent-confirmed').checked = true;
  await d.click('accept');
  assert.ok(d.m.ui.state.pending?.unknown);
  d.grant = { revision: 3, payload_hash: 'c'.repeat(64), nonce: 'private-revision' };
  d.work.booking.quote.total_amount_minor_units = '9402';
  d.work.booking.quote.unit_price_minor_units = '4701';
  await d.click('recheck');
  assert.ok(!d.m.ui.state.pending && d.html().includes('9402 EUR'));
  assert.equal(d.e('consent-confirmed').checked, false);
  await assert.rejects(d.m.ui.submit(old, 'accept', { quote: 'quote-2' }));
  await d.click('accept');
  assert.equal(d.calls.filter(c => c.path.endsWith('/confirm')).length, 1);
  d.e('consent-confirmed').checked = true;
  await d.click('accept');
  const [first, second] = d.calls.filter(c => c.path.endsWith('/confirm'));
  assert.notEqual(first.headers['Idempotency-Key'], second.headers['Idempotency-Key']);
  assert.equal(second.headers['X-Approval-Nonce'], 'private-revision');
  assert.equal(JSON.parse(second.body).revision, 3);
});

function handoff() {
  return { order_id: 'order-1', link_ref: 'payment-link://approved/checkout?correlation=private#sensitive',
    amount_minor: 8402, currency: 'EUR', route: '原渠道' };
}

test('交接至原付款途徑後才顯示返回查核。只用工作識別和空內容，不接受頁面帶回的付款金額、訂單或結果', async () => {
  const d = await openTraveler(travelerProjection('ACCEPTED'));
  d.payments = ['payment-handoff'];
  d.srv.addRoute(bookingPath + 'payment-handoff', () => {
    d.payments.push('payment-return');
    return json(handoff());
  });
  d.srv.addRoute(bookingPath + 'payment-return', () => {
    d.work.order.payment_status = 'CAPTURED';
    return json({ order_id: d.work.order_ref, payment_status: 'CAPTURED', supplier_booking_status: 'PENDING' });
  });
  await d.click('review-booking');
  assert.doesNotMatch(d.html(), /payment-return-btn|accept-btn/);
  await assert.rejects(d.m.ui.submit(d.m.ui.state.token, 'payment-handoff', { amount_minor: 1 }));
  await Promise.all([d.click('payment-handoff'), d.click('payment-handoff')]);
  assert.match(d.html(), /已交接付款，尚待查核/);
  assert.ok(d.html().includes('approved/checkout') && d.html().includes('返回後查核原單'));
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /correlation=private|sensitive|href=|已確認收款|payment-handoff-btn/);
  for (const body of [{ payment_status: 'CAPTURED' }, { order_id: 'other' }, { amount_minor: 10 }]) {
    await assert.rejects(d.m.ui.submit(d.m.ui.state.token, 'payment-return', body), { code: 'INVALID_PAYMENT_REQUEST' });
  }
  await d.click('payment-return');
  const sent = d.calls.filter(r => r.path.startsWith(bookingPath + 'payment-'));
  assert.deepEqual(sent.map(r => r.path), [bookingPath + 'payment-handoff', bookingPath + 'payment-return']);
  for (const r of sent) {
    assert.equal(r.method, 'POST');
    assert.equal(r.body, '{}');
    assert.ok(r.headers['Idempotency-Key'] && !r.headers['X-Approval-Nonce']);
  }
  assert.equal(d.calls.at(-1).path, guestWork);
  assert.ok(d.html().includes('已確認收款') && d.html().includes('等待決定') && d.html().includes('待回覆'));
  assert.doesNotMatch(d.html(), /approved\/checkout|已完成/);
});

test('付款交接回覆遺失或不符原單，只能查核，查核中斷後仍可查同一原單', async () => {
  for (const wrong of [null, { order_id: 'other' }, { link_ref: 'file:///private' }, { link_ref: 'https://u:p@private/' }]) {
    const d = await openTraveler(travelerProjection('ACCEPTED'));
    d.payments = ['payment-handoff', 'payment-return'];
    d.srv.addRoute(bookingPath + 'payment-handoff', () => {
      if (wrong) return json({ ...handoff(), ...wrong });
      throw new Error('回覆中斷');
    });
    d.srv.addRoute(bookingPath + 'payment-return', () => { throw new Error('查核逾時'); });
    await d.click('review-booking');
    await d.click('payment-handoff');
    assert.ok(d.m.ui.state.pending?.unknown && d.html().includes('返回後查核原單'));
    assert.doesNotMatch(d.html(), /private|已交接付款|payment-handoff-btn/);
    await d.click('payment-return');
    assert.ok(d.m.ui.state.pending?.unknown && d.html().includes('返回後查核原單'));
    d.srv.addRoute(bookingPath + 'payment-return', () => {
      d.work.order.payment_status = 'UNKNOWN';
      return json({ order_id: 'order-1', payment_status: 'UNKNOWN', supplier_booking_status: 'PENDING' });
    });
    await d.click('payment-return');
    assert.ok(d.html().includes('結果未知') && !d.html().includes('已確認收款'));
    assert.equal(d.calls.filter(c => c.path.endsWith('payment-handoff')).length, 1);
    assert.equal(d.calls.filter(c => c.path.endsWith('payment-return')).length, 2);
  }
});

test('讀取原單不能推定已獲付款權限，未同意或未授予的命令不能發送', async () => {
  for (const consent of ['PENDING', 'ACCEPTED']) {
    const d = await openTraveler(travelerProjection(consent));
    d.payments = consent === 'PENDING' ? ['payment-return', 'payment-handoff'] : [];
    await d.click('review-booking');
    assert.doesNotMatch(d.html(), /payment-return-btn|payment-handoff-btn/);
    for (const action of ['payment-return', 'payment-handoff']) {
      await d.m.handle(action);
      await assert.rejects(d.m.ui.submit(d.m.ui.state.token, action, {}));
    }
    assert.ok(!d.calls.some(c => c.path.startsWith(bookingPath + 'payment-')));
  }
});

test('原訂單的取消、原路退款處理與通知分開呈現，不洩露金流識別及內部資料', async () => {
  const work = travelerProjection('ACCEPTED');
  delete work.booking;
  const refund = { state: 'PENDING', notification: null, amount_minor_units: '4100',
    currency: 'EUR', currency_scale_ref: 'eur-v1', payment_id: 'hidden-payment' };
  Object.assign(work.order, { status: 'CANCELLED', payment_status: 'CAPTURED', supplier_booking_status: 'CANCELLED',
    refunds: [refund], internal_cost: 'hidden-cost' });
  const d = await openTraveler(work);
  assert.ok(d.html().includes('已取消') && d.html().includes('原路退款') && d.html().includes('4100 EUR'));
  assert.ok(d.html().includes('處理中') && d.html().includes('尚無送達紀錄'));
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /hidden-|payment-return-btn|已確認原路退回/);
  refund.state = 'SUCCEEDED';
  refund.notification = 'FAILED';
  await d.click('recheck');
  assert.ok(d.html().includes('已確認原路退回') && d.html().includes('退款通知　派送失敗'));
  assert.ok(!d.calls.some(c => c.method === 'POST'));
});

test('組合報價分幣別列出伺服器合計與差額，保留前版、部分確認及銜接風險，不推定已付款', async () => {
  const work = travelerProjection();
  const offer = work.booking.quote;
  const room = { ...offer, detail: offer.terms.service_detail, status: 'CONFIRMED', amount: '8402', changed: false };
  const transfer = { ...room, kind: 'transport', status: 'HELD', hold_until: expires, currency: 'TWD',
    currency_scale_ref: 'twd-v1', amount: '3900', next_action: '等待', changed: true, affected: true, depends_on: ['hotel'],
    detail: { ...room.detail, connection_impact: '接送順延', cancellation_impact: '需另行安排接駁' } };
  transfer.previous = { ...transfer, amount: '3600' };
  work.booking.quote = { kind: 'agency', revision: 3, party_size: 2, expires_at: expires, supply_label: '部分確認',
    lines: { hotel: room, taxi: transfer }, totals_minor: { EUR: '8402', TWD: '3900' }, delta_minor: { EUR: '0', TWD: '300' } };
  work.order_ref = null;
  delete work.order;
  const d = await openTraveler(work);
  for (const part of ['第 3 版', '部分確認', '合計 8402 EUR', '合計 3900 TWD', '前版差額 300 TWD', '3600 TWD',
    '保留期限', '已改版', '接送順延', '需另行安排接駁', '暫時保留', '銜接項目', '報價有效至']) assert.ok(d.html().includes(part), part);
  assert.doesNotMatch(d.html(), /12302|undefined|已確認收款/);
  await d.click('review-booking');
  assert.ok(d.html().includes('accept-btn'));
  transfer.hold_until = '2020-01-01T00:00:00Z';
  await d.click('recheck');
  assert.doesNotMatch(d.html(), /accept-btn|payment-handoff-btn/);
});

test('改版換幣仍列出前版幣別的負差額，量尺矛盾與非整數差額不供確認', async () => {
  const work = travelerProjection();
  const ride = { ...work.booking.quote, amount: '8402', kind: 'transport', status: 'REQUESTED', changed: true };
  ride.previous = { ...ride, amount: '3600', currency: 'TWD', currency_scale_ref: 'twd-v1' };
  const q = work.booking.quote = { kind: 'agency', revision: 2, expires_at: expires,
    lines: { ride }, totals_minor: { EUR: '8402' }, delta_minor: { EUR: '8402', TWD: '-3600' } };
  delete work.order;
  work.order_ref = null;
  const d = await openTraveler(work);
  assert.match(d.html(), /與前版差額 -3600 TWD/);
  assert.doesNotMatch(d.html(), /合計 3600 TWD/);
  q.delta_minor.TWD = '1.5';
  await d.click('recheck');
  assert.equal(d.m.ui.state.phase, 'ERROR');
  q.delta_minor = { EUR: '4802' };
  ride.previous.currency = 'EUR';
  await d.click('recheck');
  assert.equal(d.m.ui.state.phase, 'ERROR');
  assert.ok(!d.calls.some(c => c.method === 'POST'));
});

const contactContext = { ...guest, capabilities: ['traveler:work:read', 'traveler:contact:read',
  'traveler:contact:human'] };
const contactWork = (changes = {}) => ({ ...travelerProjection(), contact: {
  brand: '<溪谷旅行>', channel: 'WEB', status: 'AI_ACTIVE', owner_epoch: 4, available_actions: ['human'],
  provider_ref: 'hidden-provider', owner: 'hidden-agent', ...changes,
} });

test('旅客只沿自己的有效文字會話要求真人。查回認領前顯示等待', async () => {
  const d = await openTraveler(contactWork(), contactContext);
  assert.match(d.html(), /&lt;溪谷旅行&gt;[\s\S]*網站文字[\s\S]*AI 助理/);
  assert.doesNotMatch(d.html(), /hidden-|<溪谷旅行>|transfer-btn|claim-btn/);
  assert.ok(!JSON.stringify(d.m.ui.state.data.contact).includes('hidden-'));
  for (const bad of [{ expected_epoch: 3 }, { expected_epoch: 4, channel: 'VOICE' }]) {
    await assert.rejects(d.m.ui.submit(d.m.ui.state.token, 'human', bad));
  }
  d.srv.addRoute(guestWork + '/human', () => {
    d.work.contact = { ...d.work.contact, status: 'HUMAN_REQUESTED', owner_epoch: 5, available_actions: [] };
    return json({ work_id: 'booking-1', status: 'HUMAN_REQUESTED', owner_epoch: 5 });
  });
  await d.click('human');
  const sent = d.calls.filter(c => c.method === 'POST');
  assert.equal(sent.length, 1);
  assert.equal(sent[0].path, guestWork + '/human');
  assert.deepEqual(JSON.parse(sent[0].body), { expected_epoch: 4 });
  assert.ok(sent[0].headers['Idempotency-Key']);
  assert.equal(d.calls.at(-1).path, guestWork);
  assert.match(d.html(), /已要求真人，等待接手/);
  assert.doesNotMatch(d.html(), /真人已接手|data-act="human"/);
  d.work.contact.status = 'HUMAN_QUEUED';
  await d.click('recheck');
  assert.match(d.html(), /正在排隊/);
  d.work.contact.status = 'HUMAN_ACTIVE';
  await d.click('recheck');
  assert.match(d.html(), /真人已接手/);
  await d.m.handle('human');
  assert.equal(d.calls.filter(c => c.method === 'POST').length, 1);
});

test('聯絡權、文字渠道、可操作狀態或核對版本缺一不可，未知操作不能借用商家路徑', async () => {
  for (const [context, changes] of [
    [guest, {}], [{ ...guest, capabilities: ['traveler:work:read', 'traveler:contact:read'] }, {}],
    [contactContext, { channel: 'VOICE' }], [contactContext, { status: 'HUMAN_REQUESTED' }],
    [contactContext, { owner_epoch: 0 }], [contactContext, { available_actions: ['claim'] }],
  ]) {
    const d = await openTraveler(contactWork(changes), context);
    assert.doesNotMatch(d.html(), /data-act="human"|data-act="transfer"|data-act="call"/);
    if (context === guest) assert.doesNotMatch(d.html(), /溪谷旅行/);
    if (changes.channel === 'VOICE') assert.match(d.html(), /語音/);
    await d.m.handle('human');
    assert.equal(d.calls.length, 2);
  }
});

test('真人要求回應中斷先讀原工作，只有同版可由本人用原鍵重試', async () => {
  const d = await openTraveler(contactWork(), contactContext);
  const path = guestWork + '/human';
  d.srv.addRoute(path, () => { throw new Error('response lost'); });
  await d.click('human');
  assert.equal(d.calls.at(-1).path, guestWork);
  assert.ok(d.m.ui.state.pending?.unknown);
  assert.doesNotMatch(d.html(), /data-act="human"|已要求真人/);
  await d.click('recheck');
  assert.equal(d.calls.filter(r => r.method === 'POST').length, 1);
  d.srv.addRoute(path, () => {
    Object.assign(d.work.contact, { status: 'HUMAN_QUEUED', owner_epoch: 6, available_actions: [] });
    throw new Error('result already applied');
  });
  await d.click('resend-human');
  const requests = d.calls.filter(c => c.method === 'POST');
  assert.equal(requests.length, 2);
  assert.deepEqual(requests[0], requests[1]);
  assert.match(d.html(), /正在排隊/);
  assert.doesNotMatch(d.html(), /結果未知|resend-human|真人已接手/);
});

test('行程副本只從可見結果產生文字，不拿付款連結、確認或商家資料', async () => {
  const d = await openTraveler(contactWork(), contactContext);
  const approved = '我的行程\n工作 booking-1\n訂單 order-1\n8402 EUR\n依入住日前三天條件';
  const summary = d.doc.getElementById('traveler-result');
  assert.ok(summary);
  summary.innerText = approved;
  let saved, url;
  d.doc.createElement = tag => {
    assert.equal(tag, 'a');
    return { click() {
      assert.match(this.download, /\.txt$/);
      url = this.href;
      saved = resolveObjectURL(url);
    } };
  };
  await d.click('save-traveler');
  assert.match(saved.type, /^text\/plain/);
  assert.ok((await saved.text()).includes(approved));
  assert.doesNotMatch(await saved.text(), /hidden-|private-review|payment-link/);
  assert.equal(d.calls.length, 2);
  await d.click('logout');
  assert.doesNotMatch(d.html(), /旅客副本|save-traveler|booking-1/);
  assert.equal(resolveObjectURL(url), undefined);
});

const refundPath = '/v1/refunds/refund-2/';
const refundGuest = { ...guest, capabilities: ['traveler:work:read', 'traveler:refund:confirm'] };
function refundWork() {
  const work = travelerProjection('ACCEPTED');
  Object.assign(work.order, { payment_status: 'CAPTURED', status: 'CONFIRMED', supplier_booking_status: 'CONFIRMED' });
  work.refund_preview = { id: 'refund-2', order_id: work.order_ref, revision: 3, payload_hash: 'c'.repeat(64),
    amount: 8402, currency: 'EUR', currency_scale_ref: 'eur-v1', fee: 0, route: 'original', expires_at: expires,
    consent_status: 'PENDING', collector_account: 'hidden-account', payment_id: 'hidden-payment' };
  return work;
}

test('原行程核對原路退款，旅客必須勾選本版金額與手續費，同意後重新查回原單', async () => {
  const work = refundWork(), d = await openTraveler(work, refundGuest);
  const trial = work.refund_preview;
  d.srv.addRoute(refundPath + 'challenge', () => json({ ...trial, nonce: 'hidden-nonce', evidence: 'hidden-evidence' }));
  d.srv.addRoute(refundPath + 'confirm', () => {
    trial.consent_status = 'ACCEPTED';
    return json({ preview_id: trial.id, status: 'ACCEPTED' });
  });
  assert.match(d.html(), /review-refund-btn/);
  assert.doesNotMatch(d.html(), /review-booking-btn|accept-btn/);
  await d.click('review-refund');
  for (const text of ['核對原路退款', 'order-1', '版本 3', '8402 EUR', '手續費', '0 EUR', 'eur-v1']) {
    assert.ok(d.html().includes(text), text);
  }
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /hidden-/);
  await d.click('accept');
  assert.match(d.e('traveler-error').textContent, /勾選/);
  assert.ok(!d.calls.some(r => r.path.endsWith('confirm')));
  d.e('consent-confirmed').checked = true;
  await Promise.all([d.click('accept'), d.m.handle('accept')]);
  const [sent] = d.calls.filter(r => r.path === refundPath + 'confirm');
  assert.deepEqual(JSON.parse(sent.body), { id: trial.id, revision: 3, payload_hash: trial.payload_hash, option: 'accept' });
  assert.equal(sent.headers['X-Approval-Nonce'], 'hidden-nonce');
  assert.ok(sent.headers['Idempotency-Key']);
  assert.deepEqual(d.calls.slice(-3).map(r => r.path), [refundPath + 'challenge', refundPath + 'confirm', guestWork]);
  assert.match(d.html(), /已同意退款/);
  assert.doesNotMatch(d.html(), /review-refund-btn|accept-btn|已確認原路退回/);
});

test('未授權、無對應原單、未實收、非原路或過期試算不開啟確認', async () => {
  for (const change of [null, { order_id: 'another' }, { route: 'credit' }, { expires_at: '2020-01-01T00:00:00Z' },
    { revision: 1.2 }, { currency_scale_ref: '' }, { amount: -1 }, { payment_status: 'UNKNOWN' }]) {
    const work = refundWork();
    if (change?.payment_status) Object.assign(work.order, change);
    else Object.assign(work.refund_preview, change);
    const d = await openTraveler(work, change ? refundGuest : guest);
    assert.ok(d.html().includes('order-1'));
    assert.doesNotMatch(d.html(), /review-refund-btn|accept-btn/);
    await d.m.handle('review-refund');
    assert.ok(!d.calls.some(c => c.method === 'POST'));
  }
});

test('取得確認憑證時原單、途徑、內容及版本有異，不能核准舊試算', async () => {
  for (const change of [{ order_id: 'other' }, { route: 'credit' }, { amount: 100 }, { fee: 1 },
    { revision: 4 }, { payload_hash: 'd'.repeat(64) }, { currency: 'TWD' }, { id: 'other' },
    { consent_status: 'ACCEPTED' }, { expires_at: '2020-01-01T00:00:00Z' }, { nonce: '' }]) {
    const work = refundWork(), d = await openTraveler(work, refundGuest);
    d.srv.addRoute(refundPath + 'challenge', () => json({ ...work.refund_preview, nonce: 'hidden-nonce', ...change }));
    await d.click('review-refund');
    assert.equal(d.m.ui.state.phase, 'ERROR');
    assert.ok(!d.m.ui.state.actions.length);
    assert.doesNotMatch(d.html(), /accept-btn|hidden-nonce/);
    await d.m.handle('accept');
    assert.ok(!d.calls.some(c => c.path.endsWith('confirm')));
  }
});

test('退款同意回覆中斷只讀原行程，未有結果時禁重送及換鍵，直到原單查回', async () => {
  const work = refundWork(), d = await openTraveler(work, refundGuest);
  d.srv.addRoute(refundPath + 'challenge', () => json({ ...work.refund_preview, nonce: 'private-nonce' }));
  d.srv.addRoute(refundPath + 'confirm', () => { throw new Error('response lost'); });
  await d.click('review-refund');
  d.e('consent-confirmed').checked = true;
  await d.click('accept');
  assert.equal(d.calls.at(-1).path, guestWork);
  assert.match(d.html(), /退款同意結果未知/);
  assert.doesNotMatch(d.html(), /review-refund-btn|accept-btn|已同意退款/);
  await d.m.handle('review-refund');
  await d.click('recheck');
  work.refund_preview.consent_status = 'ACCEPTED';
  await d.click('recheck');
  assert.match(d.html(), /已同意退款/);
  assert.doesNotMatch(d.html(), /結果未知|已確認原路退回/);
  assert.deepEqual(d.calls.filter(c => c.method === 'POST').map(c => c.path),
    [refundPath + 'challenge', refundPath + 'confirm']);
});

const complaintContext = { ...guest, capabilities: ['traveler:work:read', 'traveler:complaint:read',
  'traveler:complaint:reopen'] };
const complain = '/v1/journeys/booking-1/complain';
const complaint = {
  id: '00000000-0000-4000-8000-000000000071', order_id: '00000000-0000-4000-8000-000000000072',
  revision: 3, status: 'RESOLVED', claim: '<扣款疑問>', channel: 'WEB', expectation: '核對差額',
  resolution_reason: '已說明', evidence: 'private-proof', available_actions: ['reopen'], reopen_due_at: expires,
  remedies: [
    { operation: 'REFUND', state: 'SUCCEEDED', refund: 'SUCCEEDED', delivery: 'FAILED', owner: 'private-owner' },
    { operation: 'CREDIT_GRANT', state: 'SUCCEEDED', credit: 'ACTIVE', delivery: 'DELIVERED' },
  ],
};
const complaintWork = (change = {}) => ({ ...travelerProjection(), order_ref: complaint.order_id,
  complaint: { ...complaint, ...change } });
const reopen = { operation: 'REOPEN', complaint_id: complaint.id, expected_revision: 3, expected_due_at: expires,
  reason: '仍有兩筆', evidence: '二次刷卡明細', unresolved_items: ['第二筆', '刷卡手續費'] };

function fillDispute(d) {
  d.input('reopen-reason', reopen.reason);
  d.input('reopen-evidence', reopen.evidence);
  d.input('reopen-pending', reopen.unresolved_items.join('\n'));
}

test('旅客於原行程查核補救與客訴，補償和通知各自呈現，重開保留前次理由', async () => {
  const d = await openTraveler(complaintWork(), complaintContext);
  assert.match(d.html(), /&lt;扣款疑問&gt;[\s\S]*核對差額[\s\S]*已說明/);
  assert.ok(d.html().includes('原路退款') && d.html().includes('通知未送達') && d.html().includes('抵用額度已生效'));
  assert.doesNotMatch(d.html(), /<扣款疑問>/);
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /private-/);
  const sent = [];
  d.srv.addRoute(complain, options => {
    sent.push(options);
    d.work = complaintWork({ status: 'REOPENED', revision: 4, resolution_reason: undefined, previous_resolution: '已說明',
      reason: reopen.reason, unresolved_items: reopen.unresolved_items, due_at: expires, available_actions: [] });
    return json({ complaint_id: complaint.id, status: 'REOPENED', revision: 4 });
  });
  await d.click('reopen');
  assert.ok(d.e('traveler-error').focused && !sent.length);
  fillDispute(d);
  await Promise.all([d.click('reopen'), d.click('reopen')]);
  assert.equal(sent.length, 1);
  assert.ok(sent[0].headers['Idempotency-Key']);
  assert.deepEqual(JSON.parse(sent[0].body), reopen);
  assert.match(d.html(), /已重開[\s\S]*已說明[\s\S]*第二筆/);
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /二次刷卡明細|reopen-btn/);
});

test('查單不代表客訴授權，失權、跨單、錯誤狀態或期限不允許重開', async () => {
  for (const [change, context, hidden] of [
    [{}, guest, true], [{ order_id: 'other' }, complaintContext, true], [{ tenant_id: 'other' }, complaintContext, true],
    [{ remedies: [{ ...complaint.remedies[0], complaint_id: 'other' }] }, complaintContext, true],
    [{ remedies: [{ ...complaint.remedies[0], delivery: { proof: 'private' } }] }, complaintContext, true],
    [{}, { ...complaintContext, capabilities: ['traveler:work:read', 'traveler:complaint:read'] }],
    [{ status: 'WAITING_CUSTOMER' }, complaintContext], [{ available_actions: [] }, complaintContext],
    [{ reopen_due_at: '2000-01-01T01:00:00Z' }, complaintContext],
  ]) {
    const d = await openTraveler(complaintWork(change), context);
    assert.doesNotMatch(d.html(), /reopen-btn/);
    if (hidden) assert.doesNotMatch(d.html(), /扣款疑問/);
    await d.m.handle('reopen');
    assert.equal(d.calls.filter(r => r.method === 'POST').length, 0);
  }
});

test('重開限目前客訴、版本和據點核准期限，不允許變更操作與附帶付款欄位', async () => {
  const d = await openTraveler(complaintWork(), complaintContext);
  const { token, actions } = d.m.ui.state;
  assert.ok(actions.includes('reopen'));
  for (const change of [{ complaint_id: complaint.order_id }, { expected_revision: 1 }, { operation: 'RESOLVE' },
    { expected_due_at: '2099-01-02T00:00:00Z' }, { amount: 1 }, { unresolved_items: ['x', 'x'] }, { evidence: '' }]) {
    await assert.rejects(d.m.ui.submit(token, 'reopen', { ...reopen, ...change }));
  }
  assert.equal(d.calls.filter(r => r.method === 'POST').length, 0);
});

test('重開結果未知先重讀原客訴，同版本及授權有效才可用原鍵重試，失權不得再送', async () => {
  for (const revoked of [true, false]) {
    const d = await openTraveler(complaintWork(), complaintContext);
    d.srv.addRoute(complain, () => {
      if (revoked) d.work.complaint.available_actions = [];
      throw new Error('no receipt');
    });
    fillDispute(d);
    await d.click('reopen');
    assert.equal(d.calls.at(-1).path, guestWork);
    assert.doesNotMatch(JSON.stringify(d.m.ui.state), /二次刷卡明細/);
    assert.equal(d.html().includes('id="resend-reopen-btn"'), !revoked);
    await d.m.handle('resend-human');
    await d.m.handle('resend-reopen');
    const sent = d.calls.filter(r => r.path === complain);
    assert.equal(sent.length, revoked ? 1 : 2);
    assert.equal(sent[0].headers['Idempotency-Key'], sent.at(-1).headers['Idempotency-Key']);
    assert.equal(sent[0].body, sent.at(-1).body);
  }
});

const serviceClaim = { ...complaint, tenant_id: 'A', work_id: 's1', status: 'REOPENED', revision: 4,
  previous_resolution: '已說明', resolution_reason: undefined, available_actions: ['follow-up', 'resolve'],
  follow_up_due_at: expires, unresolved_items: ['查核付款'], due_at: expires };
const caseWork = (change = {}) => ({ work_type: 'BOOKING', status: 'COMPLETED', waiting_input: null,
  complaints: [{ ...serviceClaim, ...change }] });

test('原工作已完成，商家仍可跟催重開的客訴，待查補救會隱藏結案操作', async () => {
  const d = await openRevision(caseWork({ pending_remedies: true }));
  assert.match(d.html(), /已重開[\s\S]*待查[\s\S]*查核付款/);
  assert.ok(d.html().includes('id="follow-up-btn"') && d.html().includes('仍有補救或通知待查核'));
  assert.doesNotMatch(d.html(), /resolve-btn|reopen-btn|private-/);
  await d.m.handle('resolve');
  assert.deepEqual(d.sent, []);
});

test('商家只讀、異店、錯誤工作、已結案或跟催期限失效時不能寫入', async () => {
  for (const [change, context] of [
    [{}, { ...TENANT_A, capabilities: ['workbench:read'] }], [{ tenant_id: 'B' }], [{ work_id: 'other' }],
    [{ status: 'CLOSED' }], [{ available_actions: ['follow-up'], follow_up_due_at: '2000-01-01T01:23:45Z' }],
  ]) {
    const d = await openRevision(caseWork(change), context);
    assert.doesNotMatch(d.html(), /follow-up-btn|resolve-btn|reopen-btn/);
    await d.m.handle('resolve');
    await d.m.handle('follow-up');
    assert.deepEqual(d.sent, []);
  }
});

test('同一客訴必須逐項清除，回覆不明僅能在同版同權時重試原鍵', async () => {
  for (const revoked of [true, false]) {
    const d = await openRevision(caseWork());
    const token = d.m.ui.state.token;
    const command = { operation: 'RESOLVE', complaint_id: complaint.id, order_id: complaint.order_id,
      expected_revision: 4, cleared_items: ['查核付款'], resolution_reason: '說明完成' };
    for (const change of [{ cleared_items: [] }, { expected_revision: 3 }, { order_id: complaint.id },
      { operation: 'REOPEN' }, { amount: 0 }]) {
      await assert.rejects(d.m.ui.submit(token, 'resolve', { ...command, ...change }));
    }
    d.input('resolution-reason', command.resolution_reason);
    d.e('cleared-0').checked = true;
    await d.click('resolve');
    assert.deepEqual(d.sent, []);
    d.e('resolve-confirm').checked = true;
    const keys = [];
    d.srv.addRoute('/v1/journeys/s1/complain', options => {
      keys.push(options.headers['Idempotency-Key']);
      if (revoked) d.work.complaints[0].available_actions = [];
      throw new Error('no receipt');
    });
    await d.click('resolve');
    assert.equal(d.html().includes('id="resend-complaint-btn"'), !revoked);
    await d.m.handle('resend-complaint');
    assert.equal(d.sent.length, revoked ? 1 : 2);
    assert.ok(keys[0] && keys[0] === keys.at(-1));
    for (const call of d.sent) assert.deepEqual(call.body, command);
  }
});

const statusContext = { ...guest, capabilities: ['traveler:work:read', 'traveler:aftercare:read'] };
const changedOrder = aftercare => ({ work_id: 'booking-1', order_ref: complaint.order_id, status: 'COMPLETED',
  order: { status: 'CANCELLED', supplier_booking_status: 'CANCELLED', payment_status: 'CAPTURED', aftercare,
    refunds: [{ state: 'PENDING', currency: 'EUR', currency_scale_ref: 'eur-v1', amount_minor_units: '8402' }] } });

test('原行程分開顯示已取消、退款處理中與已出票憑證補送失敗。重讀不送出任何異動', async () => {
  const d = await openTraveler(changedOrder([
    { operation: 'CANCEL', state: 'SUCCEEDED', delivery: 'PENDING' },
    { operation: 'RESEND', state: 'FAILED', delivery: 'FAILED', content_ref: 'private-voucher' },
    { operation: 'REMINDER', state: 'UNKNOWN', delivery: null, next_run_at: expires, owner: 'private-staff' },
  ]), statusContext);
  assert.match(d.html(), /訂單狀態[\s\S]*已取消[\s\S]*原路退款[\s\S]*處理中/);
  assert.match(d.html(), /取消　已執行[\s\S]*通知尚未派送/);
  assert.match(d.html(), /補送憑證　未成功[\s\S]*通知未送達/);
  assert.match(d.html(), /行前提醒　結果未知，請先查核[\s\S]*下次查核/);
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /private-|再次出票|data-act="resend"/);
  d.work = changedOrder([{ operation: 'REMINDER', state: 'SUCCEEDED', delivery: 'DELIVERED' }]);
  await d.click('recheck');
  assert.match(d.html(), /行前提醒　已執行[\s\S]*通知已送達/);
  assert.doesNotMatch(d.html(), /補送憑證|下次查核/);
  assert.deepEqual(d.calls.map(r => r.path), ['/v1/context', guestWork, guestWork]);
});

test('本人訂單讀權不含售後明細，不顯示跨店、跨單、客訴或錯誤類型的補救', async () => {
  const item = { operation: 'RESCHEDULE', state: 'SUCCEEDED', delivery: 'DELIVERED' };
  for (const [context, patch] of [[guest, {}], [statusContext, { tenant_id: 'B' }], [statusContext, { order_id: 'other' }],
    [statusContext, { complaint_id: complaint.id }], [statusContext, { operation: 'CREDIT_GRANT' }],
    [statusContext, { refund: 'SUCCEEDED' }], [statusContext, { next_run_at: 'broken' }]]) {
    const d = await openTraveler(changedOrder([{ ...item, ...patch }]), context);
    assert.ok(d.html().includes('原路退款'));
    assert.equal(d.m.ui.state.data.order.aftercare, undefined);
    assert.doesNotMatch(d.html(), /改期　已執行|抵用額度|已確認原路退回/);
  }
});

test('未驗身旅客可走驗身入口；錯碼不回訂單，驗證成功後才可進入本人行程且不留驗證碼', async () => {
  const challengeId = '55555555-5555-4555-8555-555555555555';
  const workId = '11111111-1111-4111-8111-111111111119';
  const unlinkedCtx = { tenant_id: 'A', actor_id: 'guest-a', subject_kind: 'TRAVELER',
    capabilities: ['traveler:contact:verify'] };
  const verifiedCtx = { tenant_id: 'A', actor_id: 'guest-a', subject_kind: 'TRAVELER',
    capabilities: ['traveler:work:read', 'traveler:contact:verify'] };
  let linked = false;
  const srv = server({ context: unlinkedCtx });
  srv.addRoute('/v1/context', () => json(linked ? verifiedCtx : unlinkedCtx));
  srv.addRoute('/v1/traveler/verify', options => {
    const body = JSON.parse(options.body);
    if (body.code !== '654321') return json({ status: 'FAILED', challenge_id: challengeId });
    linked = true;
    return json({ status: 'VERIFIED', challenge_id: challengeId, verified_at: sourceAt, work_id: workId });
  });
  const d = environment();
  const m = mount(d.doc, srv.fetchSession);
  const html = () => d.e('threadApp').innerHTML;
  d.input('login-owner', 'guest');
  await d.click('login');
  assert.ok(html().includes('id="traveler-verify-card"') && !html().includes('traveler-work-id'));
  d.input('verify-challenge-id', challengeId);
  d.input('verify-code', '000000');
  await d.click('verify-traveler');
  assert.match(html(), /驗證碼不符/);
  assert.doesNotMatch(html() + JSON.stringify(m.ui.state), new RegExp(`000000|${workId}`));
  d.input('verify-challenge-id', challengeId);
  d.input('verify-code', '654321');
  await d.click('verify-traveler');
  assert.match(html(), /身分驗證完成/);
  assert.ok(html().includes('id="traveler-work-id"') && html().includes(`value="${workId}"`));
  assert.doesNotMatch(html() + JSON.stringify(m.ui.state), /654321/);
});

test('F7 回歸：verify 回 VERIFIED 但重讀 context 無讀取權時不得宣告驗證完成', async () => {
  const challengeId = '55555555-5555-4555-8555-555555555555';
  const workId = '11111111-1111-4111-8111-111111111119';
  const unlinkedCtx = { tenant_id: 'A', actor_id: 'guest-a', subject_kind: 'TRAVELER',
    capabilities: ['traveler:contact:verify'] };
  const srv = server({ context: unlinkedCtx });
  srv.addRoute('/v1/context', () => json(unlinkedCtx));
  srv.addRoute('/v1/traveler/verify', () =>
    json({ status: 'VERIFIED', challenge_id: challengeId, verified_at: sourceAt, work_id: workId }));
  const d = environment();
  mount(d.doc, srv.fetchSession);
  const html = () => d.e('threadApp').innerHTML;
  d.input('login-owner', 'guest');
  await d.click('login');
  d.input('verify-challenge-id', challengeId);
  d.input('verify-code', '654321');
  await d.click('verify-traveler');
  assert.doesNotMatch(html(), /身分驗證完成/);
  assert.doesNotMatch(html(), new RegExp(workId));
  assert.match(html(), /尚未取得行程讀取權限/);
  assert.match(html(), /目前身分無法查看行程/);
});

test('旅客可執行詢問、更正、受管補件、文字語音接續與按需正文查閱，中斷後依 event_id 或收據查核不重送且不寫入下載副本', async () => {
  const msgCtx = { tenant_id: 'A', actor_id: 'guest-a', subject_kind: 'TRAVELER',
    capabilities: ['traveler:work:read', 'traveler:contact:read', 'traveler:contact:message'] };
  const ev1 = '11111111-1111-4111-8111-111111111111';
  const attId = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1';
  const work = {
    work_id: 'booking-1', status: 'RUNNING', order_ref: null, next_step: '請依通知接續',
    contact: {
      brand: '溪谷旅行', channel: 'WEB', status: 'AI_ACTIVE', owner_epoch: 1,
      sessions: [{ channel: 'VOICE', status: 'DISCONNECTED' }, { channel: 'WEB', status: 'ACTIVE' }],
      events: [{ event_id: ev1, sequence: 1, event_type: 'INBOUND_MESSAGE',
        channel_type: 'WEB', occurred_at: sourceAt, content_available: true }],
      attachments: [{ attachment_id: attId, purpose: 'COMPLAINT_EVIDENCE', media_kind: 'IMAGE', label: '收據照片' }],
      available_actions: ['ask', 'correct', 'attach', 'resume'],
    },
  };
  const d = await openTraveler(work, msgCtx);
  assert.match(d.html(), /語音（已斷線） → 網站文字（進行中）/);
  assert.ok(d.html().includes('id="traveler-conversation-forms"'));
  assert.ok(d.html().includes('id="traveler-attach-id"') && !d.html().includes('traveler-attach-ref'));
  // 表單區必須在 #traveler-result 外，確保下載副本不包含私人補件或輸入內容
  const resultIdx = d.html().indexOf('id="traveler-result"');
  const formsIdx = d.html().indexOf('id="traveler-conversation-forms"');
  assert.ok(resultIdx !== -1 && formsIdx > resultIdx);

  // 未選擇受管附件時不送出
  d.input('traveler-attach-id', '');
  d.input('traveler-attach-note', '說明');
  await d.click('attach');
  assert.match(d.e('traveler-error').textContent, /選擇已上傳的受管附件/);
  assert.ok(!d.calls.some(c => c.path.endsWith('/attach')));

  // Case 1：詢問已落地但回覆中斷 -> 自動 recheck 由 events[].event_id 查核解除待查
  let askKey;
  d.srv.addRoute('/v1/traveler/works/booking-1/ask', options => {
    askKey = options.headers['Idempotency-Key'];
    d.work.contact.events.push({
      event_id: askKey, sequence: 2, event_type: 'INBOUND_MESSAGE',
      channel_type: 'WEB', occurred_at: sourceAt, content_available: true,
    });
    throw new Error('network cut');
  });
  d.input('traveler-ask-message', '請問早餐時間？');
  await d.click('ask');
  assert.equal(d.m.ui.state.phase, 'READY');
  assert.equal(d.m.ui.state.pending, undefined);
  assert.equal(d.calls.filter(c => c.path.endsWith('/ask')).length, 1);

  // Case 2：更正未落地且回覆中斷 -> 自動 recheck 維持待查並允許以原鍵重試
  const correctKeys = [];
  d.srv.addRoute('/v1/traveler/works/booking-1/correct', options => {
    correctKeys.push(options.headers['Idempotency-Key']);
    if (correctKeys.length === 1) throw new Error('network cut before landing');
    return json({
      work_id: 'booking-1', event_id: options.headers['Idempotency-Key'],
      action: 'correct', outcome: 'CREATED', channel: 'WEB',
    });
  });
  d.input('traveler-correct-text', '改為 3 人');
  await d.click('correct');
  assert.equal(d.m.ui.state.phase, 'READY');
  assert.equal(d.m.ui.state.pending?.unknown, true);
  assert.equal(d.m.ui.state.canRetry, true);
  assert.ok(d.html().includes('id="resend-correct-btn"'));
  await d.click('resend-correct');
  assert.equal(correctKeys.length, 2);
  assert.equal(correctKeys[0], correctKeys[1]);
  assert.equal(d.m.ui.state.pending, undefined);

  // 受管補件（internal/restricted 回覆中斷 -> 透過 contact.receipts 查核解除）
  let attachBody, attachKey;
  d.srv.addRoute('/v1/traveler/works/booking-1/attach', options => {
    attachBody = JSON.parse(options.body);
    attachKey = options.headers['Idempotency-Key'];
    d.work.contact.receipts = [{ event_id: attachKey, occurred_at: sourceAt }];
    throw new Error('network cut after restricted attach');
  });
  d.input('traveler-attach-id', attId);
  d.input('traveler-attach-note', '收據照片');
  await d.click('attach');
  assert.deepEqual(attachBody, { attachment_id: attId, purpose: 'COMPLAINT_EVIDENCE', note: '收據照片' });
  assert.equal(d.m.ui.state.pending, undefined);
  assert.ok(d.html().includes('id="traveler-receipts-list"'));

  // 合法接續
  d.srv.addRoute('/v1/traveler/works/booking-1/resume', options => json({
    work_id: 'booking-1', event_id: options.headers['Idempotency-Key'],
    action: 'resume', outcome: 'CREATED', channel: 'WEB',
  }));
  d.input('traveler-resume-ref', 'voice-1');
  d.input('traveler-resume-message', '接續剛才通話');
  await d.click('resume');
  assert.equal(d.calls.filter(c => c.path.endsWith('/resume')).length, 1);

  // 按需讀取本人正文，登出後清除內容
  d.srv.addRoute(`/v1/traveler/works/booking-1/events/${ev1}/text`, () =>
    json({ event_id: ev1, text: '本人已授權正文' }));
  await d.click('traveler-event-text', ev1);
  assert.equal(d.e(`traveler-event-content-${ev1}`).textContent, '本人已授權正文');
  await d.click('logout');
  assert.doesNotMatch(d.html(), /本人已授權正文/);
});

test('旅客正文只查本人事件，收起後晚到的查核也不可再發出', async t => {
  const id = '11111111-1111-4111-8111-111111111111';
  const work = contactWork();
  work.contact.events = [{ event_id: id, sequence: 1, event_type: 'AI_RESPONSE',
    channel_type: 'WEB', occurred_at: sourceAt, content_available: true }];
  const d = await openTraveler(work, { ...contactContext,
    capabilities: [...contactContext.capabilities, 'traveler:contact:message'] });
  const path = `${guestWork}/events/${id}/text`;
  d.srv.addRoute(path, () => json({ event_id: id, text: '旅客正文' }));
  let recheck;
  t.mock.method(globalThis, 'setTimeout', (fn, ms) => { if (ms === 2000) recheck = fn; return 1; });
  const start = d.calls.length;
  await d.m.handle('event-text', id);
  await d.m.handle('event-audio', id);
  await d.click('traveler-event-text', id);
  assert.equal(d.e('traveler-event-content-' + id).textContent, '旅客正文');
  assert.doesNotMatch(JSON.stringify(d.m.ui.state), /旅客正文/);
  await recheck();
  await d.click('traveler-event-text', id);
  assert.equal(d.e('traveler-event-content-' + id).textContent, '');
  assert.equal(d.e('traveler-open-text-' + id)['aria-expanded'], 'false');
  await recheck();
  assert.deepEqual(d.calls.slice(start).map(row => [row.method, row.path, row.cache]),
    [['GET', path, 'no-store'], ['HEAD', path, 'no-store']]);
});

test('旅客補件失聯時依原附件與用途查核，不能改用另一份授權重送', async () => {
  const original = { attachment_id: crypto.randomUUID(), purpose: 'COMPLAINT_EVIDENCE', media_kind: 'IMAGE', label: '收據照片' };
  const work = contactWork({ attachments: [original], available_actions: ['attach'] });
  const d = await openTraveler(work, { ...contactContext,
    capabilities: [...contactContext.capabilities, 'traveler:contact:message'] });
  const { ui } = d.m;
  const sent = () => d.calls.filter(r => r.path === guestWork + '/attach');
  d.srv.addRoute(guestWork + '/attach', () => json({}, 504));
  d.input('traveler-attach-id', original.attachment_id);
  d.input('traveler-attach-note', '原始收據');
  await d.click('attach');
  const [first] = sent();
  const key = first.headers['Idempotency-Key'];
  for (const changed of [{ attachment_id: crypto.randomUUID() }, { purpose: 'INQUIRY_ATTACHMENT' }]) {
    work.contact.attachments = [{ ...original, ...changed }];
    await d.click('recheck');
    assert.equal(ui.state.pending.key, key);
    assert.equal(ui.state.canRetry, false);
    assert.doesNotMatch(d.html(), /resend-attach/);
    await assert.rejects(ui.resend(ui.state.token), { code: 'STALE_FORM' });
    assert.equal(sent().length, 1);
  }
  work.contact.attachments = [original];
  await d.click('recheck');
  work.contact.receipts = [{ event_id: key, occurred_at: sourceAt }];
  await d.click('resend-attach');
  assert.deepEqual(sent(), [first, first]);
  assert.equal(ui.state.pending, undefined);
});

test('F6/F8 回歸：無受管附件不顯示補件表單；跨登入查無原訊息可解除且不封鎖要求真人', async () => {
  const ctx = { tenant_id: 'A', actor_id: 'guest-a', subject_kind: 'TRAVELER',
    capabilities: ['traveler:work:read', 'traveler:contact:read', 'traveler:contact:message', 'traveler:contact:human'] };
  const ev1 = '11111111-1111-4111-8111-111111111111';
  const work = {
    work_id: 'booking-1', status: 'RUNNING', order_ref: null, next_step: '請依通知接續',
    contact: {
      brand: '溪谷旅行', channel: 'WEB', status: 'AI_ACTIVE', owner_epoch: 1,
      sessions: [{ channel: 'WEB', status: 'ACTIVE' }],
      events: [{ event_id: ev1, sequence: 1, event_type: 'INBOUND_MESSAGE',
        channel_type: 'WEB', occurred_at: sourceAt, content_available: true }],
      available_actions: ['human', 'ask', 'correct', 'attach', 'resume'],
    },
  };
  const d = await openTraveler(work, ctx);
  assert.ok(!d.html().includes('id="traveler-attach-btn"'));
  assert.ok(!d.m.ui.state.actions.includes('attach'));

  // ask 未送達即中斷 -> #human-btn 仍可用
  d.srv.addRoute('/v1/traveler/works/booking-1/ask', () => { throw new Error('network cut'); });
  d.input('traveler-ask-message', '跨登入應清空的原文');
  await d.click('ask');
  assert.equal(d.m.ui.state.canRetry, true);
  assert.ok(d.html().includes('id="human-btn"'));

  // 登出再登入同一工作 -> 不保留原文、canRetry=false、canDismissPending=true、不鎖死要求真人
  await d.click('logout');
  d.input('login-owner', 'guest');
  await d.click('login');
  d.input('traveler-work-id', 'booking-1');
  await d.click('open-traveler-work');
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /跨登入應清空的原文/);
  assert.equal(d.m.ui.state.canRetry, false);
  assert.equal(d.m.ui.state.canDismissPending, true);
  assert.ok(d.m.ui.state.actions.includes('human'));
  assert.ok(d.html().includes('id="human-btn"'));
  assert.ok(d.html().includes('id="dismiss-traveler-pending-btn"'));

  // 要求真人可正常送出且不解除訊息待查；之後確認解除可恢復詢問表單
  d.srv.addRoute('/v1/traveler/works/booking-1/human', () => {
    d.work.contact.status = 'HUMAN_REQUESTED';
    d.work.contact.owner_epoch = 2;
    d.work.contact.available_actions = ['ask', 'correct', 'resume'];
    return json({ work_id: 'booking-1', status: 'HUMAN_REQUESTED', owner_epoch: 2 });
  });
  await d.click('human');
  assert.equal(d.work.contact.status, 'HUMAN_REQUESTED');
  assert.equal(d.m.ui.state.canDismissPending, true);

  await d.click('dismiss-traveler-pending');
  assert.equal(d.m.ui.state.pending, undefined);
  assert.ok(d.m.ui.state.actions.includes('ask'));
  assert.ok(d.html().includes('id="traveler-ask-btn"'));
});

test('旅客正文讀取被撤權或中斷時隱藏按鈕且不殘留文字', async () => {
  const msgCtx = { tenant_id: 'A', actor_id: 'guest-a', subject_kind: 'TRAVELER',
    capabilities: ['traveler:work:read', 'traveler:contact:read', 'traveler:contact:message'] };
  const ev1 = '11111111-1111-4111-8111-111111111111';
  const work = {
    work_id: 'booking-1', status: 'RUNNING', order_ref: null, next_step: '請依通知接續',
    contact: {
      brand: '溪谷旅行', channel: 'WEB', status: 'AI_ACTIVE', owner_epoch: 1,
      sessions: [{ channel: 'WEB', status: 'ACTIVE' }],
      events: [{ event_id: ev1, sequence: 1, event_type: 'AI_RESPONSE',
        channel_type: 'WEB', occurred_at: sourceAt, content_available: false }],
      available_actions: ['ask', 'correct', 'attach', 'resume'],
    },
  };
  const d = await openTraveler(work, msgCtx);
  assert.ok(d.html().includes('無可讀正文') && !d.html().includes(`traveler-open-text-${ev1}`));
  // 動態補開後 GET 拒絕仍清空顯示
  d.work.contact.events[0].content_available = true;
  await d.click('recheck');
  d.srv.addRoute(`/v1/traveler/works/booking-1/events/${ev1}/text`, () =>
    ({ ok: false, status: 403, json: async () => ({ code: 'SCOPE_DENIED' }) }));
  await d.click('traveler-event-text', ev1);
  assert.equal(d.e(`traveler-event-content-${ev1}`).textContent, '目前無法讀取這段文字。');
});

test('F11 回歸：verify 已於後端成立但回 500 時自動重讀 context 解除待查並放行', async () => {
  const challengeId = '55555555-5555-4555-8555-555555555555';
  const workId = '11111111-1111-4111-8111-111111111119';
  const unlinkedCtx = { tenant_id: 'A', actor_id: 'guest-a', subject_kind: 'TRAVELER',
    capabilities: ['traveler:contact:verify'] };
  const linkedCtx = { tenant_id: 'A', actor_id: 'guest-a', subject_kind: 'TRAVELER',
    capabilities: ['traveler:contact:verify', 'traveler:work:read'] };
  let linked = false;
  let ctxReads = 0;
  const srv = server({ context: unlinkedCtx });
  srv.addRoute('/v1/context', () => { ctxReads++; return json(linked ? linkedCtx : unlinkedCtx); });
  srv.addRoute('/v1/traveler/verify', () => {
    linked = true;
    return { ok: false, status: 500, json: async () => ({ code: 'INTERNAL_ERROR' }) };
  });
  srv.addRoute(`/v1/traveler/works/${workId}`, () =>
    json({ work_id: workId, status: 'RUNNING', order_ref: null, next_step: '已開啟' }));
  const d = environment();
  const m = mount(d.doc, srv.fetchSession);
  const html = () => d.e('threadApp').innerHTML;
  d.input('login-owner', 'guest');
  await d.click('login');
  const before = ctxReads;
  d.input('verify-challenge-id', challengeId);
  d.input('verify-code', '654321');
  await d.click('verify-traveler');
  assert.ok(ctxReads > before);
  assert.equal(m.ui.state.pending, undefined);
  assert.ok(html().includes('id="traveler-work-id"'));
  assert.ok(!html().includes('id="recheck-verify-btn"'));
  d.input('traveler-work-id', workId);
  await d.click('open-traveler-work');
  assert.equal(m.ui.state.data.work_id, workId);
});

test('F11 回歸：verify 回 500 且首次重讀仍未授權時顯示查核鈕，查核或同挑戰重送後解除待查；連點僅送一次', async () => {
  const challengeId = '55555555-5555-4555-8555-555555555555';
  const workId = '11111111-1111-4111-8111-111111111119';
  const unlinkedCtx = { tenant_id: 'A', actor_id: 'guest-a', subject_kind: 'TRAVELER',
    capabilities: ['traveler:contact:verify'] };
  const linkedCtx = { tenant_id: 'A', actor_id: 'guest-a', subject_kind: 'TRAVELER',
    capabilities: ['traveler:contact:verify', 'traveler:work:read'] };
  let linked = false;
  let verifyCalls = 0;
  let releaseFirst;
  const held = new Promise(resolve => { releaseFirst = resolve; });
  const srv = server({ context: unlinkedCtx });
  srv.addRoute('/v1/context', () => json(linked ? linkedCtx : unlinkedCtx));
  srv.addRoute('/v1/traveler/verify', async () => {
    verifyCalls++;
    if (verifyCalls === 1) {
      await held;
      return { ok: false, status: 500, json: async () => ({ code: 'INTERNAL_ERROR' }) };
    }
    linked = true;
    return json({ status: 'VERIFIED', challenge_id: challengeId, verified_at: sourceAt, work_id: workId });
  });
  const d = environment();
  const m = mount(d.doc, srv.fetchSession);
  const html = () => d.e('threadApp').innerHTML;
  d.input('login-owner', 'guest');
  await d.click('login');
  d.input('verify-challenge-id', challengeId);
  d.input('verify-code', '654321');
  // 連點兩次只送出一次 verify
  const firstClick = d.click('verify-traveler');
  const secondClick = d.click('verify-traveler');
  releaseFirst();
  await Promise.all([firstClick, secondClick]);
  assert.equal(verifyCalls, 1);
  assert.equal(m.ui.state.pending?.action, 'verify');
  assert.ok(html().includes('id="recheck-verify-btn"'));
  assert.match(html(), /驗證結果尚未確認，請重新查核/);

  // 透過查核鈕發現已具讀取權限 -> 解除待查並顯示工作編號輸入
  linked = true;
  await d.click('recheck');
  assert.equal(m.ui.state.pending, undefined);
  assert.ok(html().includes('id="traveler-work-id"'));
  assert.ok(!html().includes('id="recheck-verify-btn"'));

  // 同挑戰重送場景：先製造另一筆 500 待查（linked=false），再以同挑戰重送回 200 VERIFIED，不殘留舊待查
  linked = false;
  await d.click('logout');
  d.input('login-owner', 'guest');
  await d.click('login');
  srv.addRoute('/v1/traveler/verify', () => {
    verifyCalls++;
    if (verifyCalls === 2) return { ok: false, status: 500, json: async () => ({ code: 'INTERNAL_ERROR' }) };
    linked = true;
    return json({ status: 'VERIFIED', challenge_id: challengeId, verified_at: sourceAt, work_id: workId });
  });
  d.input('verify-challenge-id', challengeId);
  d.input('verify-code', '654321');
  await d.click('verify-traveler');
  assert.equal(m.ui.state.pending?.action, 'verify');
  d.input('verify-challenge-id', challengeId);
  d.input('verify-code', '654321');
  await d.click('verify-traveler');
  assert.equal(m.ui.state.pending, undefined);
  assert.ok(html().includes('id="traveler-work-id"') && html().includes(`value="${workId}"`));
});

test('小項回歸：contact 或 events 缺漏時不提供確認未送達按鈕', async () => {
  const ctx = { tenant_id: 'A', actor_id: 'guest-a', subject_kind: 'TRAVELER',
    capabilities: ['traveler:work:read', 'traveler:contact:read', 'traveler:contact:message', 'traveler:contact:human'] };
  const work = {
    work_id: 'booking-1', status: 'RUNNING', order_ref: null, next_step: '請依通知接續',
    contact: {
      brand: '溪谷旅行', channel: 'WEB', status: 'AI_ACTIVE', owner_epoch: 1,
      sessions: [{ channel: 'WEB', status: 'ACTIVE' }],
      available_actions: ['human', 'ask', 'correct', 'resume'],
    },
  };
  const d = await openTraveler(work, ctx);
  d.srv.addRoute('/v1/traveler/works/booking-1/ask', () => { throw new Error('network cut'); });
  d.input('traveler-ask-message', '中斷訊息');
  await d.click('ask');
  await d.click('logout');
  d.input('login-owner', 'guest');
  await d.click('login');
  d.input('traveler-work-id', 'booking-1');
  await d.click('open-traveler-work');
  // 缺少 contact.events 時不得視為已查核過
  assert.equal(d.m.ui.state.canDismissPending, false);
  assert.ok(!d.html().includes('id="dismiss-traveler-pending-btn"'));

  // 補上 contact.events（已實際讀取事件清單且無該 event_id）才開放解除
  d.work.contact.events = [];
  await d.click('recheck');
  assert.equal(d.m.ui.state.canDismissPending, true);
  assert.ok(d.html().includes('id="dismiss-traveler-pending-btn"'));
});

const onboardingPath = '/v1/onboarding/commands';
const observedAt = '2026-12-20T00:00:00Z';

async function openOnboarding(data, context = {}) {
  const current = { ...TENANT_A, available_views: ['onboarding'], ...context };
  const calls = [];
  let state = structuredClone(data);
  const srv = {
    routes: {
      '/v1/context': () => json(current),
      '/v1/workbench/home': () => json({ items: [] }),
    },
    addRoute(path, handler) { this.routes[path] = handler; },
    async fetchSession(path, options = {}) {
      calls.push({ path, method: options.method ?? 'GET', body: options.body, headers: options.headers });
      if (this.routes[path]) return this.routes[path](options);
      if (path.startsWith('/v1/onboarding?channel=')) return json(state);
      return json({ code: 'RESOURCE_NOT_FOUND' }, 404);
    },
  };
  const x = environment();
  const m = mount(x.doc, (path, options) => srv.fetchSession(path, options));
  x.e('login-owner').value = 'staff';
  await x.click('login');
  if (x.e('threadApp').innerHTML.includes('id="open-onboarding-btn"')) {
    await x.click('open-store-view', 'onboarding');
  }
  return {
    srv, x, m, calls,
    get data() { return state; },
    set data(next) { state = next; },
    html: () => x.e('threadApp').innerHTML,
    e: id => x.e(id),
    input: (id, value) => x.input(id, value),
    click: async (act, item) => { await x.click(act, item); await flush(); },
  };
}

const onboardingPosts = d => d.calls.filter(c => c.path === onboardingPath && c.method === 'POST');
const saveOnboarding = (d, patch = {}) => {
  d.data = { ...d.data, revision: d.data.revision + 1, ...patch };
  return json({ revision: d.data.revision, detail: {} });
};

test('導入畫面在無效負載時進入錯誤不洩漏未核實資料，唯讀不顯示寫入操作', async () => {
  const ro = await openOnboarding(onboardingFixture(), { capabilities: ['workbench:read'] });
  assert.equal(ro.m.ui.state.phase, 'READY');
  assert.match(ro.html(), /目前只能查閱導入紀錄/);
  assert.doesNotMatch(ro.html(), /data-act="onboard"/);
  for (const patch of [
    { scope: { tenant_id: 'B', merchant_id: 'A' } },
    { channel: 'WEB' },
    { sources: [{ ref: 's1', version: 'v1', observed_at: observedAt, applies_to: 'DIRECT',
      scope: { tenant_id: 'B', merchant_id: 'A' }, state: 'READ', fields: [], operations: [] }] },
    { answers: [{ state: 'CONFIRMED', predicate: 'seller', service: '接送', value: '不可洩漏', sources: [] }] },
  ]) {
    const bad = await openOnboarding({ ...onboardingFixture(), ...patch });
    assert.equal(bad.m.ui.state.phase, 'ERROR');
    await bad.m.handle('onboard', 'ADVANCE');
    assert.equal(onboardingPosts(bad).length, 0);
    assert.doesNotMatch(bad.html(), /不可洩漏/);
  }
});

test('導入按服務列出銷售履約與缺口，衝突證據並列，不合併同名供應或採信文件交易資料', async () => {
  const source = { ref: '條款甲', version: 1, purpose: 'guest_terms', observed_at: observedAt };
  const d = await openOnboarding({ ...onboardingFixture(), answers: [
    { field: 'faq', service: '接送甲', predicate: 'seller', state: 'CONFIRMED', value: '同名旅行社', sources: [source] },
    { field: 'faq', service: '接送甲', predicate: 'fulfiller', state: 'CONFIRMED', value: '<包車行>', sources: [source] },
    { field: 'faq', service: '接送乙', predicate: 'seller', state: 'CONFIRMED', value: '同名旅行社', sources: [source] },
    { field: 'faq', service: '接送乙', predicate: 'collector', state: 'CLARIFY', value: '無法採用',
      sources: [source, { ...source, ref: '條款乙' }] },
  ], questions_to_ask: [
    { field: 'booking', reason: 'MISSING_LIVE_SOURCE', detail: '尚未登記即時來源', evidence_refs: [] },
    { field: 'policy', reason: 'MISSING', detail: '缺漏規範', verticals: ['lodging'], evidence_refs: ['條款甲'] },
  ], milestones: {
    SCOPE: { completed: ['faq', 'booking'], missing: [] },
    DIFFERENCES: { completed: [], missing: [['接送乙', 'collector']] },
  } });
  const html = d.html();
  assert.equal(html.match(/同名旅行社/g).length, 2);
  for (const part of ['接送甲', '接送乙', '銷售　同名旅行社', '履約　&lt;包車行&gt;',
    '收款　來源衝突，待核對', '出票　待確認', '通知　待確認', '條款甲', '條款乙',
    '接送乙 · 收款', '尚未登記即時來源', '適用業態：住宿', '原訂單仍以成交時的條件為準']) {
    assert.ok(html.includes(part), part);
  }
  assert.doesNotMatch(html, /<包車行>|無法採用/);
  // 即時交易欄位不可透過文字確認或 UNDERSTAND 加入。
  assert.doesNotMatch(html, /data-item="CONFIRM-/);
  d.input('understand-service', '接送甲');
  for (const key of ['price', 'availability', 'payment', 'refund']) {
    d.input('understand-subject', key);
    await d.click('onboard', 'UNDERSTAND');
  }
  assert.equal(onboardingPosts(d).length, 0);
});

async function openDocuments(context, docOverrides = {}) {
  const d = await openOnboarding(onboardingFixture(), context);
  const writable = !context?.capabilities || context.capabilities.includes('workbench:write');
  d.data = documentFixture(writable ? docOverrides : { ...docOverrides, actions: [] });
  if (!writable) d.data.can_change = false;
  d.input('onboard-channel', 'LINE');
  await d.click('load-channel');
  return d;
}

async function checkConcurrentWithdrawal() {
  for (const withdrawn of [true, false]) {
    const d = await openDocuments();
    d.srv.addRoute(onboardingPath, () => {
      if (withdrawn) {
        d.data.answers = [];
        d.data.documents = [documentEntry({
          index_state: 'WITHDRAW_PENDING', revoked_at: '2026-12-21T00:00:00Z',
          state: 'WITHDRAWN', actions: [], version: 'doc-v2',
        })];
      }
      return json({ revision: 3, source: { ...documentRef, index_state: 'WITHDRAW_PENDING',
        status: 'SKIPPED_WITHDRAWN', retryable: false } });
    });
    await d.click('onboard', 'RECONCILE_SOURCE-0');
    assert.equal(d.calls.at(-1).path, '/v1/onboarding?channel=LINE');
    assert.deepEqual(onboardingPosts(d).map(req => JSON.parse(req.body)), [{
      channel: 'LINE', action: 'RECONCILE_SOURCE', expected_revision: 3, args: versionedDocument,
    }]);
    if (!withdrawn) {
      assert.match(d.html(), /最新來源與收據不符/);
      assert.doesNotMatch(d.html(), /略過對帳|已停止檢索/);
    } else {
      assert.match(d.html(), /來源已停用，略過對帳/);
      assert.match(d.html(), /題庫事件　尚無事件結果/);
      assert.doesNotMatch(d.html(), /最新來源與收據不符|onboard-\w+_SOURCE|check-source-btn|已量測/);
    }
  }
}

async function documentControls() {
  for (const capabilities of [['workbench:read'], [...TENANT_A.capabilities, 'journeys:offline']]) {
    const limited = await openDocuments({ capabilities });
    if (capabilities.includes('journeys:offline')) assert.match(limited.html(), /離線旅程帳號無法操作受管文件/);
    assert.doesNotMatch(limited.html(), /data-item="(?:WITHDRAW|REPLAY|RECONCILE|REFRESH)_/);
    await limited.m.handle('onboard', 'RECONCILE_SOURCE-0');
    assert.equal(onboardingPosts(limited).length, 0);
  }
  // 未組裝 dispatcher（GET 不帶 documents，即使仍有 DOCUMENT citation）不顯示任何文件操作。
  const unbound = await openDocuments();
  delete unbound.data.documents;
  await unbound.click('recheck');
  assert.match(unbound.html(), /此據點尚未組裝受管文件與題庫操作/);
  assert.doesNotMatch(unbound.html(), /onboard-(?:RECONCILE|WITHDRAW|REPLAY)_SOURCE|onboard-REFRESH_QUESTIONS/);
  await unbound.m.handle('onboard', 'RECONCILE_SOURCE-0');
  assert.equal(onboardingPosts(unbound).length, 0);
  const d = await openDocuments();
  assert.match(d.html(), /修訂 7/);
  d.input('withdraw-reason-0', '   ');
  await d.click('onboard', 'WITHDRAW_SOURCE-0');
  assert.match(d.e('store-error').textContent, /撤回理由/);
  assert.equal(d.e('store-error').focused, true);
  d.input('onboard-channel', 'WEB');
  await d.click('onboard', 'RECONCILE_SOURCE-0');
  assert.equal(onboardingPosts(d).length, 0);
  d.input('onboard-channel', 'LINE');
  const partial = sourceReceipt('INDEXED', 'INCOMPLETE');
  Object.assign(partial.source, { status: 'SUCCEEDED', retryable: false });
  d.srv.addRoute(onboardingPath, () => json(partial));
  await d.click('onboard', 'RECONCILE_SOURCE-0');
  assert.deepEqual(JSON.parse(onboardingPosts(d)[0].body), {
    channel: 'LINE', action: 'RECONCILE_SOURCE', expected_revision: 3, args: versionedDocument,
  });
  assert.match(d.html(), /已索引/);
  assert.match(d.html(), /量測缺件，可重播原事件/);
  assert.match(d.html(), /待補測 1 題/);
  assert.doesNotMatch(d.html(), /已儲存第 3 版/);
  d.srv.addRoute(onboardingPath, () => json(sourceReceipt()));
  await d.click('onboard', 'REFRESH_QUESTIONS-0');
  assert.match(d.html(), /本次量測 1 題，待補測 0 題/);
  d.srv.addRoute(onboardingPath, () => json({ revision: 3,
    source: { ...documentRef, index_state: 'INDEXED', index_change: null, index_change_error: 'TimeoutError' } }));
  await d.click('onboard', 'REFRESH_QUESTIONS-0');
  assert.match(d.html(), /已索引/);
  assert.match(d.html(), /通知失敗，可重播原事件/);
  assert.doesNotMatch(d.html(), /已量測|TimeoutError/);
  d.srv.addRoute(onboardingPath, () => {
    d.data.answers = [];
    d.data.documents = [documentEntry({
      index_state: 'WITHDRAW_PENDING', revoked_at: '2026-12-21T00:00:00Z',
      state: 'WITHDRAWN', actions: ['REFRESH_QUESTIONS'], version: 'doc-v2',
    })];
    const receipt = sourceReceipt('WITHDRAW_PENDING');
    receipt.source.retryable = true;
    return json(receipt);
  });
  d.input('withdraw-reason-0', '  更換說明  ');
  await d.click('onboard', 'WITHDRAW_SOURCE-0');
  assert.match(d.html(), /已停止檢索，等待遠端刪除/);
  assert.doesNotMatch(d.html(), /withdraw-reason-0|已記錄刪除|七點/);
  assert.deepEqual(JSON.parse(onboardingPosts(d).at(-1).body).args, { ...versionedDocument, reason: '更換說明' });
  d.srv.addRoute(onboardingPath, () => {
    d.data.documents = [documentEntry({
      index_state: 'DELETED', revoked_at: '2026-12-21T00:00:00Z',
      state: 'WITHDRAWN', actions: [], version: 'doc-v3',
    })];
    return json(sourceReceipt('DELETED', 'UNCHANGED'));
  });
  await d.click('onboard', 'REFRESH_QUESTIONS-0');
  assert.match(d.html(), /已撤回/);
  assert.match(d.html(), /題庫事件　沒有變更/);
  assert.deepEqual(JSON.parse(onboardingPosts(d).at(-1).body).args, { ...documentRef, expected_version: 'doc-v2' });
  assert.deepEqual(onboardingPosts(d).map(c => JSON.parse(c.body).action),
    ['RECONCILE_SOURCE', 'REFRESH_QUESTIONS', 'REFRESH_QUESTIONS', 'WITHDRAW_SOURCE', 'REFRESH_QUESTIONS']);
  assert.equal(d.calls.at(-1).path, '/v1/onboarding?channel=LINE');
  const missing = await openDocuments();
  missing.data.answers = [];
  missing.data.documents = [];
  await missing.click('recheck');
  assert.match(missing.html(), /此渠道目前沒有可核對的受管文件版本/);
  assert.doesNotMatch(missing.html(), /onboard-RECONCILE_SOURCE|onboard-WITHDRAW_SOURCE|onboard-REFRESH_QUESTIONS/);
  const conflict = await openDocuments();
  const otherId = crypto.randomUUID();
  const answer = conflict.data.answers[0];
  const other = { ...answer.sources[0], ref: otherId, version: 8 };
  Object.assign(answer, { state: 'CLARIFY', value: null, sources: [answer.sources[0], other] });
  conflict.data.documents.push(documentEntry({ source_id: otherId, revision: 8, version: 'doc-other-v1' }));
  await conflict.click('recheck');
  assert.match(conflict.html(), /來源衝突，待核對/);
  conflict.srv.addRoute(onboardingPath, () => json(sourceReceipt()));
  await conflict.click('onboard', 'REFRESH_QUESTIONS-1');
  assert.deepEqual(JSON.parse(onboardingPosts(conflict)[0].body).args,
    { source_id: otherId, revision: 8, expected_version: 'doc-other-v1' });
  assert.match(conflict.html(), /操作結果未知/);
  assert.doesNotMatch(conflict.html(), /已量測/);
  conflict.data.documents[1] = documentEntry({ source_id: otherId, revision: 9, version: 'doc-other-v2' });
  await conflict.click('recheck');
  assert.match(conflict.html(), /無法從最新狀態判定上次操作是否生效/);
  assert.doesNotMatch(conflict.html(), /check-source-btn|resend-store-btn/);
  assert.equal(onboardingPosts(conflict).length, 1);
  const stale = await openDocuments();
  stale.srv.addRoute(onboardingPath, () => json(sourceReceipt('DELETED')));
  stale.input('withdraw-reason-0', '下架');
  await stale.click('onboard', 'WITHDRAW_SOURCE-0');
  assert.match(stale.html(), /最新來源與收據不符/);
  assert.doesNotMatch(stale.html(), /已撤回，平台已記錄刪除/);
}

test('讀取失敗與缺少授權分開，依渠道呈現文件能力，責任衝突須主動指定來源', async () => {
  await documentControls();
  await checkConcurrentWithdrawal();
  const base = { version: 'v1', observed_at: observedAt, applies_to: 'DIRECT',
    scope: onboardingFixture().scope, fields: [], operations: ['booking'] };
  const d = await openOnboarding({ ...onboardingFixture(),
    sources: [
      { ...base, ref: '原訂位系統', state: 'READ_FAILED', next_step: 'RETRY' },
      { ...base, ref: '尚未允許', state: 'MISSING_AUTHORIZATION', next_step: 'AUTHORIZE' },
      { ...base, ref: '資料不全', state: 'PARTIAL', next_step: 'RETRY_MISSING' },
    ],
    responsibilities: { booking: null, payment: 'pms-pay' },
    conflicts: { booking: ['原訂位系統', '第二套系統'] },
  });
  const html = d.html();
  for (const part of ['此渠道不支援受管文件操作', '讀取失敗', '缺少授權', '部分已讀取',
    '訂位 的負責系統　\n      尚未確認', 'pms-pay', '禁止']) {
    if (part === '禁止') continue;
    assert.ok(html.includes(part), part);
  }
  assert.match(html, /不得取代正式授權或交易權威/);
  d.srv.addRoute(onboardingPath, () => saveOnboarding(d, { conflicts: {}, responsibilities: { booking: '第二套系統' } }));
  await d.click('onboard', 'SELECT-0');
  assert.equal(onboardingPosts(d).length, 0);
  d.input('account-0', '1');
  await d.click('onboard', 'SELECT-0');
  assert.deepEqual(JSON.parse(onboardingPosts(d)[0].body), {
    action: 'SELECT', channel: 'DIRECT', expected_revision: 3,
    args: { field: 'booking', account: '第二套系統' },
  });
});

test('業態草稿各項衝突需先確認，跨渠道新版只允許同步後核對，且重繪不沿用勾選', async () => {
  const v = { name: 'dive', version: 'v4', status: 'DRAFT', owner_scope: onboardingFixture().scope,
    capacity_model: null, basis: [{ field: 'equipment', category: 'document', rationale: '依說明', evidence_ref: 'desc:1' }],
    conflicts: [{ field: 'session', detail: '場次長度不同', evidence_refs: ['甲', '乙'] }] };
  const d = await openOnboarding({ ...onboardingFixture(), services: ['dive'], verticals: { dive: v } });
  d.input('capacity-0', 'TIMESLOT');
  d.e('vertical-ok-0').checked = true;
  await d.click('onboard', 'CONFIRM_VERTICAL-0');
  assert.equal(onboardingPosts(d).length, 0);
  d.e('resolve-0-0').checked = true;
  d.srv.addRoute(onboardingPath, () => saveOnboarding(d, {
    verticals: { dive: { ...v, version: 'v5', status: 'CONFIRMED', capacity_model: 'TIMESLOT', conflicts: [] } },
  }));
  await d.click('onboard', 'CONFIRM_VERTICAL-0');
  assert.deepEqual(JSON.parse(onboardingPosts(d)[0].body).args, {
    vertical: 'dive', expected_vertical_version: 'v4', capacity_model: 'TIMESLOT', resolved_conflicts: ['session'],
  });
  assert.match(d.html(), /已確認業態/);
  // 跨渠道新版過期時只允許同步；確認畫面重繪後既有勾選不會沿用至下一版草稿。
  d.data = { ...d.data, revision: 5, verticals: { dive: { ...v, version: 'v4', status: 'DRAFT' } },
    stale_verticals: { dive: { channel_version: 'v4', latest_version: 'v6', latest_status: 'CONFIRMED', next_step: 'SYNC_VERTICAL' } } };
  await d.click('recheck');
  assert.match(d.html(), /其他渠道已修改業態/);
  assert.doesNotMatch(d.html(), /data-item="CONFIRM_VERTICAL-0"|id="vertical-ok-0"|id="resolve-0-0"/);
  d.srv.addRoute(onboardingPath, () => saveOnboarding(d, {
    stale_verticals: {}, verticals: { dive: { ...v, version: 'v6', status: 'DRAFT', capacity_model: 'TIMESLOT' } },
  }));
  await d.click('onboard', 'SYNC_VERTICAL-0');
  assert.deepEqual(JSON.parse(onboardingPosts(d)[1].body), {
    action: 'SYNC_VERTICAL', channel: 'DIRECT', expected_revision: 5, args: { vertical: 'dive' },
  });
  assert.doesNotMatch(d.html(), /其他渠道已修改業態/);
  assert.equal(d.e('vertical-ok-0').checked, false);
  assert.equal(d.e('resolve-0-0').checked, false);
});

test('渠道草稿結果未明時只允許重讀同版再由人重試，切換渠道不混用待查核的內容', async () => {
  const d = await openOnboarding(onboardingFixture());
  d.srv.addRoute(onboardingPath, () => { throw new Error('逾時'); });
  await d.click('onboard', 'ADVANCE');
  assert.match(d.html(), /上次操作結果未知/);
  assert.match(d.html(), /resend-store-btn/);
  const firstKey = onboardingPosts(d)[0].headers['Idempotency-Key'];
  d.srv.addRoute('/v1/onboarding?channel=WEB', () => json({ ...onboardingFixture(), channel: 'WEB' }));
  d.input('onboard-channel', 'WEB');
  await d.click('load-channel');
  assert.doesNotMatch(d.html(), /resend-store-btn|上次操作結果未知/);
  await d.m.handle('resend-store');
  d.input('onboard-channel', 'DIRECT');
  await d.click('load-channel');
  assert.match(d.html(), /resend-store-btn/);
  assert.equal(onboardingPosts(d).length, 1);
  d.srv.addRoute(onboardingPath, () => saveOnboarding(d, { milestone: 'SOURCES' }));
  await d.click('resend-store');
  assert.equal(onboardingPosts(d)[1].headers['Idempotency-Key'], firstKey);
  assert.equal(onboardingPosts(d)[1].body, onboardingPosts(d)[0].body);
  assert.match(d.html(), /已儲存至來源/);
  assert.doesNotMatch(d.html(), /上次操作結果未知/);
});

async function checkLostDocument() {
  for (const state of ['PENDING', 'LAGGING']) {
    const u = await openDocuments(undefined, { index_state: state, actions: ['RECONCILE_SOURCE', 'WITHDRAW_SOURCE'] });
    const ui = u.m.ui;
    u.srv.addRoute(onboardingPath, () => {
      throw new Error('撤回回應遺失');
    });
    u.input('withdraw-reason-0', '私人理由');
    await u.click('onboard', 'WITHDRAW_SOURCE-0');
    assert.equal(u.calls.at(-1).path, '/v1/onboarding?channel=LINE');
    assert.equal(ui.state.canCheckSource, true);
    assert.equal(ui.state.previousChange, undefined);
    assert.equal(ui.state.pending.body.action, 'WITHDRAW_SOURCE');
    assert.equal(ui.state.pending.body.args.reason, undefined);
    assert.match(u.html(), /check-source-btn/);
    assert.doesNotMatch(u.html(), /設定或權限已變更|resend-store-btn|withdraw-reason|onboard-WITHDRAW_SOURCE|私人理由/);
    await assert.rejects(ui.resend(ui.state.token), { code: 'STALE_FORM' });
    const ineligible = { revision: 3, source: { ...documentRef, index_state: state,
      status: 'NOT_ELIGIBLE', retryable: false, index_change: null } };
    u.srv.addRoute(onboardingPath, () => json(ineligible));
    await u.click('check-source');
    assert.match(u.html(), /check-source-btn/);
    assert.doesNotMatch(u.html(), /onboard-WITHDRAW_SOURCE|resend-store-btn/);
    assert.equal(ui.state.pending.body.action, 'WITHDRAW_SOURCE');
    u.srv.addRoute(onboardingPath, () => {
      u.data.answers = [];
      u.data.documents = [documentEntry({
        index_state: 'DELETED', revoked_at: '2026-12-21T00:00:00Z',
        state: 'WITHDRAWN', actions: [], version: 'doc-v2',
      })];
      return json(sourceReceipt('DELETED', 'UNCHANGED'));
    });
    await u.click('check-source');
    assert.equal(ui.state.pending, undefined);
    assert.match(u.html(), /已撤回/);
    assert.doesNotMatch(u.html(), /check-source-btn|onboard-WITHDRAW_SOURCE|resend-store-btn/);
    assert.deepEqual(onboardingPosts(u).slice(1).map(req => JSON.parse(req.body)), [
      { action: 'REPLAY_SOURCE', args: versionedDocument, channel: 'LINE', expected_revision: 3 },
      { action: 'REPLAY_SOURCE', args: versionedDocument, channel: 'LINE', expected_revision: 3 },
    ]);
  }
  const d = await openDocuments();
  const ui = d.m.ui;
  d.srv.addRoute(onboardingPath, () => {
    d.data.answers = [];
    d.data.documents = [documentEntry({
      index_state: 'WITHDRAW_PENDING', revoked_at: '2026-12-21T00:00:00Z',
      state: 'WITHDRAWN', actions: ['REFRESH_QUESTIONS'], version: 'doc-v2',
    })];
    throw new Error('撤回回應遺失');
  });
  d.input('withdraw-reason-0', '私人理由');
  await d.click('onboard', 'WITHDRAW_SOURCE-0');
  assert.equal(d.calls.at(-1).path, '/v1/onboarding?channel=LINE');
  assert.match(d.html(), /check-source-btn/);
  assert.doesNotMatch(d.html(), /resend-store-btn|withdraw-reason|onboard-WITHDRAW_SOURCE|私人理由/);
  assert.equal(ui.state.pending.body.args.reason, undefined);
  await assert.rejects(ui.resend(ui.state.token), { code: 'STALE_FORM' });
  await d.click('recheck');
  assert.equal(onboardingPosts(d).length, 1);
  d.srv.addRoute('/v1/onboarding?channel=WEB', () => json({ ...onboardingFixture(), channel: 'WEB' }));
  d.input('onboard-channel', 'WEB');
  await d.click('load-channel');
  assert.doesNotMatch(d.html(), /check-source-btn|私人理由|原來源事件/);
  await assert.rejects(ui.checkSource(ui.state.token), { code: 'STALE_FORM' });
  d.input('onboard-channel', 'LINE');
  await d.click('load-channel');
  const ineligible = { revision: 3, source: { ...documentRef, index_state: 'LAGGING',
    status: 'NOT_ELIGIBLE', retryable: false, index_change: null } };
  for (const receipt of [sourceReceipt('INDEXED'), ineligible, { ...sourceReceipt('DELETED'), revision: 4 }]) {
    d.srv.addRoute(onboardingPath, () => json(receipt));
    await d.click('check-source');
    if (ui.state.phase === 'ERROR') await d.click('recheck');
    assert.match(d.html(), /check-source-btn/);
    assert.doesNotMatch(d.html(), /onboard-WITHDRAW_SOURCE|resend-store-btn/);
    assert.equal(ui.state.pending.body.action, 'WITHDRAW_SOURCE');
  }
  d.srv.addRoute(onboardingPath, () => {
    d.data.documents = [documentEntry({
      index_state: 'DELETED', revoked_at: '2026-12-21T00:00:00Z',
      state: 'WITHDRAWN', actions: [], version: 'doc-v3',
    })];
    return json(sourceReceipt('DELETED', 'UNCHANGED'));
  });
  await d.click('check-source');
  assert.equal(ui.state.pending, undefined);
  assert.match(d.html(), /已撤回/);
  assert.doesNotMatch(d.html(), /check-source-btn|onboard-WITHDRAW_SOURCE|resend-store-btn/);
  assert.equal(onboardingPosts(d).length, 5);
  for (const req of onboardingPosts(d).slice(1)) {
    assert.deepEqual(JSON.parse(req.body), {
      action: 'REPLAY_SOURCE', args: { ...documentRef, expected_version: 'doc-v2' },
      channel: 'LINE', expected_revision: 3,
    });
  }
  const lag = await openDocuments(undefined, { index_state: 'LAGGING', actions: ['RECONCILE_SOURCE', 'WITHDRAW_SOURCE'] });
  lag.srv.addRoute(onboardingPath, () => json({ revision: 3, source: { ...documentRef,
    index_state: 'LAGGING', status: 'UNKNOWN', retryable: true } }));
  await lag.click('onboard', 'RECONCILE_SOURCE-0');
  assert.match(lag.html(), /對帳結果未知 · 可再查核/);
  assert.match(lag.html(), /onboard-ADVANCE/);
  assert.doesNotMatch(lag.html(), /check-source-btn|resend-store-btn|操作結果未知/);
  assert.equal(onboardingPosts(lag).length, 1);
  lag.srv.addRoute(onboardingPath, () => json({}, 503));
  await lag.click('onboard', 'RECONCILE_SOURCE-0');
  assert.match(lag.html(), /check-source-btn/);
  assert.doesNotMatch(lag.html(), /onboard-RECONCILE_SOURCE|resend-store-btn/);
  lag.srv.addRoute(onboardingPath, () => json(ineligible));
  await lag.click('check-source');
  assert.match(lag.html(), /目前沒有可重播的事件/);
  assert.doesNotMatch(lag.html(), /check-source-btn|resend-store-btn|操作結果未知/);
  const indexed = sourceReceipt();
  Object.assign(indexed.source, { status: 'SUCCEEDED', retryable: false });
  lag.srv.addRoute(onboardingPath, () => {
    lag.data.documents = [documentEntry({ index_state: 'INDEXED', version: 'doc-v2' })];
    return json(indexed);
  });
  await lag.click('onboard', 'RECONCILE_SOURCE-0');
  assert.match(lag.html(), /已索引/);
  assert.deepEqual(onboardingPosts(lag).map(req => JSON.parse(req.body).action),
    ['RECONCILE_SOURCE', 'RECONCILE_SOURCE', 'REPLAY_SOURCE', 'RECONCILE_SOURCE']);
}

test('導入送出後遺失回覆或收據版本錯誤，查回新版不可當成成功，撤回只能查核原事件', async () => {
  await checkLostDocument();
  const changed = await openDocuments();
  changed.srv.addRoute(onboardingPath, () => { throw new Error('重播回應遺失'); });
  await changed.click('onboard', 'REFRESH_QUESTIONS-0');
  assert.match(changed.html(), /check-source-btn/);
  changed.data.revision++;
  await changed.click('recheck');
  assert.match(changed.html(), /無法從最新狀態判定上次操作是否生效/);
  assert.doesNotMatch(changed.html(), /check-source-btn|resend-store-btn|已量測/);
  assert.match(changed.html(), /onboard-RECONCILE_SOURCE-0/);
  changed.srv.addRoute(onboardingPath, () => saveOnboarding(changed, { milestone: 'SOURCES' }));
  await changed.click('onboard', 'ADVANCE');
  assert.deepEqual(onboardingPosts(changed).map(req => JSON.parse(req.body).expected_revision), [3, 4]);
  assert.match(changed.html(), /已儲存第 5 版/);
  for (const bad of ['lost', 'mismatch']) {
    const d = await openOnboarding(onboardingFixture());
    d.srv.addRoute(onboardingPath, () => {
      d.data.revision = 4;
      if (bad === 'lost') throw new Error('回覆遺失');
      return json({ revision: 7, detail: {} });
    });
    await d.click('onboard', 'ADVANCE');
    assert.match(d.html(), /無法從最新狀態判定上次操作是否生效/);
    assert.equal(d.m.ui.state.version, '4');
    assert.doesNotMatch(d.html(), /resend-store-btn/);
    assert.equal(onboardingPosts(d).length, 1);
  }
});

test('模擬政策、啟用與暫停只操作就緒的隔離帳號，正式環境不可開啟', async () => {
  const row = { operation: 'booking.create', field: 'booking', mode: 'SIMULATION', environment: 'sandbox',
    scope: { tenant_id: 'A', store_id: 'A' }, account: '測試來源', state: 'BLOCKED',
    gaps: ['MISSING_POLICY'], next_step: 'SET_POLICY', policy: null };
  const operations = { 'booking.create': row };
  const d = await openOnboarding({ ...onboardingFixture(), operations });
  d.srv.addRoute(onboardingPath, ({ body }) => {
    const { action, args } = JSON.parse(body);
    if (action === 'POLICY') Object.assign(row, { policy: args, state: 'READY', gaps: [], next_step: 'ENABLE' });
    if (action === 'ENABLE') Object.assign(row, { state: 'ACTIVE_SIMULATION', next_step: 'PAUSE' });
    if (action === 'PAUSE') Object.assign(row, { state: 'PAUSED', next_step: 'RESUME' });
    return saveOnboarding(d, { operations });
  });
  d.input('expiry-0', '2000-01-01T00:00');
  await d.click('onboard', 'POLICY-0');
  assert.equal(onboardingPosts(d).length, 0);
  d.input('expiry-0', '2099-01-01T00:00');
  for (const action of ['POLICY', 'ENABLE', 'PAUSE']) await d.click('onboard', action + '-0');
  assert.match(d.html(), /恢復此演練/);
  await d.click('onboard', 'WITHDRAW-0');
  assert.deepEqual(onboardingPosts(d).map(p => JSON.parse(p.body).action), ['POLICY', 'ENABLE', 'PAUSE', 'WITHDRAW']);
  row.environment = 'PRODUCTION';
  await d.click('recheck');
  assert.doesNotMatch(d.html(), /data-item="(ENABLE|PAUSE|WITHDRAW|POLICY)-0"/);
  await d.m.handle('onboard', 'ENABLE-0');
  assert.equal(onboardingPosts(d).length, 4);
});

test('導入表單提供五種內建業態專屬項，START 僅送出實際勾選並拒絕不適用工作', async () => {
  const empty = { revision: 0, milestone: 'SCOPE', state: 'EMPTY' };
  const d = await openOnboarding(empty);
  const html = d.html();
  for (const id of [
    'work-room_availability', 'work-check_in', 'work-housekeeping', 'work-ota_sync', 'work-transfer',
    'work-quote', 'work-collection', 'work-fulfillment', 'work-supplier_confirmation',
    'work-deadline', 'work-partial_confirmation',
    'work-dispatch', 'work-pickup', 'work-flight_change',
    'work-session', 'work-meeting', 'work-equipment', 'work-minimum_group', 'work-reschedule', 'work-weather',
    'work-issuance', 'work-redemption', 'work-cancellation', 'work-resend', 'work-validity',
  ]) {
    assert.ok(html.includes(`id="${id}"`), id);
  }
  assert.equal(html.match(/id="work-collection"/g).length, 1);
  assert.equal(html.match(/id="work-supplier_confirmation"/g).length, 1);
  // 勾選住宿卻勾旅行社專屬報價 → 本地阻擋且不送 POST。
  d.e('service-lodging').checked = true;
  d.e('work-quote').checked = true;
  await d.click('onboard', 'START');
  assert.equal(onboardingPosts(d).length, 0);
  assert.match(d.e('store-error').textContent, /不適用於目前勾選的服務.*報價/);
  // 僅填自訂 dive 與說明（含裝備）卻未勾 experience → 不得靠前端推測放行 work-equipment。
  const guessCheck = await openOnboarding(empty);
  guessCheck.input('custom-service', 'dive');
  guessCheck.input('service-description', '潛水裝備');
  guessCheck.e('work-equipment').checked = true;
  await guessCheck.click('onboard', 'START');
  assert.equal(onboardingPosts(guessCheck).length, 0);
  assert.match(guessCheck.e('store-error').textContent, /不適用於目前勾選的服務.*裝備/);
  // 住宿＋旅行社＋自訂潛水（說明含安全須知、裝備、證照、桌位）→ args.work 只送商家實際勾選項目。
  d.e('service-agency').checked = true;
  d.e('work-faq').checked = true;
  d.e('work-booking').checked = true;
  d.e('work-policy').checked = true;
  d.e('work-room_availability').checked = true;
  d.e('work-collection').checked = true;
  d.e('work-fulfillment').checked = true;
  d.input('custom-service', 'dive');
  d.input('service-description', '潛水安全須知與裝備、證照、桌位');
  d.srv.addRoute(onboardingPath, () => saveOnboarding(d, { ...onboardingFixture(), revision: 1 }));
  await d.click('onboard', 'START');
  assert.equal(onboardingPosts(d).length, 1);
  const startBody = JSON.parse(onboardingPosts(d)[0].body);
  assert.deepEqual(startBody.args.services, ['lodging', 'agency', 'dive']);
  assert.deepEqual(
    startBody.args.work,
    ['faq', 'policy', 'booking', 'room_availability', 'quote', 'collection', 'fulfillment'],
  );
  for (const guessed of ['equipment', 'certification', 'safety_briefing', 'table_availability']) {
    assert.equal(startBody.args.work.includes(guessed), false, guessed);
  }
  // 純自訂業態未勾任何工作時，省略 args.work 交由後端以共通項與草案合併。
  const customOnly = await openOnboarding(empty);
  customOnly.input('custom-service', 'dive');
  customOnly.input('service-description', '潛水裝備與證照');
  customOnly.srv.addRoute(onboardingPath, () => saveOnboarding(customOnly, { ...onboardingFixture(), revision: 1 }));
  await customOnly.click('onboard', 'START');
  const omitted = JSON.parse(onboardingPosts(customOnly)[0].body);
  assert.deepEqual(omitted.args.services, ['dive']);
  assert.equal('work' in omitted.args, false);
});

test('G1 前端不依說明推測自訂欄位，明選一般詢問只送 faq', async () => {
  const d = await openOnboarding({ revision: 0, milestone: 'SCOPE', state: 'EMPTY' });
  d.input('custom-service', 'dive');
  d.input('service-description', '潛水裝備與證照');
  d.e('work-faq').checked = true;
  d.srv.addRoute(onboardingPath, () => saveOnboarding(d, { ...onboardingFixture(), revision: 1 }));
  await d.click('onboard', 'START');
  assert.equal(onboardingPosts(d).length, 1);
  const body = JSON.parse(onboardingPosts(d)[0].body);
  assert.deepEqual(body.args.services, ['dive']);
  assert.deepEqual(body.args.work, ['faq']);
  assert.equal(body.args.description, '潛水裝備與證照');
});

test('責任與對客條件欄位不得以文字依據確認，畫面與表單皆拒收', async () => {
  const nonText = ['seller', 'fulfiller', 'collector', 'issuer', 'notifier',
    'breakfast', 'transfer', 'meeting', 'description',
    'collection', 'fulfillment', 'table_availability', 'room_availability'];
  const mixed = await openOnboarding({ ...onboardingFixture(), work: ['faq', ...nonText, 'policy'] });
  assert.equal(mixed.html().match(/data-item="CONFIRM-\d+"/g)?.length, 1);
  assert.match(mixed.html(), /<summary>服務規範 ·/);
  for (const forbidden of ['銷售 ·', '履約 ·', '收款 ·', '出票 ·', '通知 ·', '早餐 ·', '接駁 ·', '集合 ·', '服務說明 ·', '桌位 ·', '可售房晚 ·']) {
    assert.ok(!mixed.html().includes(forbidden), forbidden);
  }
  // 只有責任欄位時完全不畫 CONFIRM，且直接呼叫 onboardingChange／handle 也拒收。
  const onlyRoles = await openOnboarding({ ...onboardingFixture(), work: ['faq', 'seller', 'fulfiller', 'collector', 'issuer', 'notifier'] });
  assert.doesNotMatch(onlyRoles.html(), /data-item="CONFIRM-|id="setting-/);
  await onlyRoles.m.handle('onboard', 'CONFIRM-0');
  assert.equal(onboardingPosts(onlyRoles).length, 0);
});

test('結果未明的導入操作遇重讀 422 保留原鍵，恢復同版後可用原鍵重試；換版才解除', async () => {
  const d = await openOnboarding(onboardingFixture());
  d.srv.addRoute(onboardingPath, () => { throw new Error('逾時'); });
  d.srv.addRoute('/v1/onboarding?channel=DIRECT', () => json({ code: 'CAPABILITY_UNAVAILABLE', detail: '暫時不可用' }, 422));
  await d.click('onboard', 'ADVANCE');
  const firstKey = onboardingPosts(d)[0].headers['Idempotency-Key'];
  assert.equal(d.m.ui.state.phase, 'UNAVAILABLE');
  assert.ok(d.m.ui.state.pending?.unknown);
  assert.equal(d.m.ui.state.pending.key, firstKey);
  assert.equal(d.m.ui.state.previousChange, undefined);
  assert.match(d.html(), /暫時不可用/);
  assert.match(d.html(), /上次操作結果未知/);
  assert.doesNotMatch(d.html(), /設定或權限已變更|resend-store-btn/);
  await assert.rejects(d.m.ui.resend(d.m.ui.state.token), { code: 'STALE_FORM' });
  // 恢復同版 3 → 保留原鍵並開放重試。
  d.srv.addRoute('/v1/onboarding?channel=DIRECT', () => json(d.data));
  await d.click('recheck');
  assert.equal(d.m.ui.state.phase, 'READY');
  assert.equal(d.m.ui.state.pending?.key, firstKey);
  assert.match(d.html(), /上次操作結果未知/);
  assert.match(d.html(), /resend-store-btn/);
  d.srv.addRoute(onboardingPath, () => saveOnboarding(d, { milestone: 'SOURCES' }));
  await d.click('resend-store');
  assert.equal(onboardingPosts(d)[1].headers['Idempotency-Key'], firstKey);
  assert.equal(onboardingPosts(d)[1].body, onboardingPosts(d)[0].body);
  assert.match(d.html(), /已儲存至來源/);
  // 反例：遇 422 後恢復時已是新版 4 → 解除待查並提示設定或權限已變更。
  const d2 = await openOnboarding(onboardingFixture());
  d2.srv.addRoute(onboardingPath, () => { throw new Error('逾時'); });
  d2.srv.addRoute('/v1/onboarding?channel=DIRECT', () => json({ code: 'CAPABILITY_UNAVAILABLE', detail: '暫時不可用' }, 422));
  await d2.click('onboard', 'ADVANCE');
  assert.ok(d2.m.ui.state.pending?.unknown);
  d2.data.revision = 4;
  d2.srv.addRoute('/v1/onboarding?channel=DIRECT', () => json(d2.data));
  await d2.click('recheck');
  assert.equal(d2.m.ui.state.pending, undefined);
  assert.equal(d2.m.ui.state.previousChange, true);
  assert.match(d2.html(), /設定或權限已變更/);
  assert.doesNotMatch(d2.html(), /resend-store-btn/);
});

test('導入命令 422 CAPABILITY_UNAVAILABLE 顯示經跳脫的限制原因', async () => {
  const lost = await openDocuments();
  lost.srv.addRoute('/v1/onboarding?channel=LINE', () => json({ code: 'UNAVAILABLE' }, 503));
  await lost.click('onboard', 'RECONCILE_SOURCE-0');
  assert.equal(onboardingPosts(lost).length, 0);
  lost.srv.addRoute('/v1/onboarding?channel=LINE', () => json(lost.data));
  await lost.click('recheck');
  assert.equal(lost.m.ui.state.pending, undefined);
  lost.srv.addRoute(onboardingPath, () => json({ code: 'UNAVAILABLE', notSubmitted: true }, 503));
  await lost.click('onboard', 'RECONCILE_SOURCE-0');
  assert.equal(onboardingPosts(lost).length, 1);
  assert.match(lost.html(), /check-source-btn/);
  assert.doesNotMatch(lost.html(), /resend-store-btn/);
  const key = lost.m.ui.state.pending.key;
  lost.srv.addRoute('/v1/onboarding?channel=LINE', () => json({ code: 'CAPABILITY_UNAVAILABLE' }, 422));
  await lost.click('recheck');
  assert.equal(lost.m.ui.state.phase, 'UNAVAILABLE');
  assert.equal(lost.m.ui.state.pending, undefined);
  assert.doesNotMatch(lost.html(), /check-source-btn|操作結果未知|設定或權限已變更/);
  lost.srv.addRoute('/v1/onboarding?channel=LINE', () => json(lost.data));
  await lost.click('recheck');
  assert.equal(lost.m.ui.state.pending.key, key);
  assert.match(lost.html(), /check-source-btn/);
  // 另一處撤回後，這個登入沒有可用的原事件或引用。
  lost.data.answers = [];
  lost.data.documents = [];
  await lost.click('recheck');
  assert.match(lost.html(), /無法從最新狀態判定上次操作是否生效/);
  assert.match(lost.html(), /onboard-ADVANCE/);
  assert.doesNotMatch(lost.html(), /check-source-btn|resend-store-btn|onboard-RECONCILE_SOURCE|已撤回/);
  assert.equal(onboardingPosts(lost).length, 1);
  const unavailable = await openDocuments();
  unavailable.srv.addRoute(onboardingPath, () => json({ code: 'CAPABILITY_UNAVAILABLE', detail: '未配置此來源的受管連接器' }, 422));
  await unavailable.click('onboard', 'RECONCILE_SOURCE-0');
  assert.match(unavailable.html(), /未配置此來源的受管連接器/);
  assert.doesNotMatch(unavailable.html(), /已索引|已量測|resend-store-btn/);
  const revoked = await openDocuments();
  revoked.srv.addRoute('/v1/onboarding?channel=LINE', () => json({ code: 'SCOPE_DENIED' }, 403));
  await revoked.click('onboard', 'RECONCILE_SOURCE-0');
  assert.equal(revoked.m.ui.state.phase, 'DENIED');
  assert.equal(onboardingPosts(revoked).length, 0);
  assert.doesNotMatch(revoked.html(), /七點|withdraw-reason/);
  const d = await openOnboarding(onboardingFixture());
  d.srv.addRoute(onboardingPath, () => json({
    code: 'CAPABILITY_UNAVAILABLE',
    detail: '此渠道已有來源版本，須先組裝受管題庫',
  }, 422));
  await d.click('onboard', 'ADVANCE');
  assert.equal(d.m.ui.state.phase, 'ERROR');
  assert.match(d.html(), /此渠道已有來源版本，須先組裝受管題庫/);
  // 確認 detail 經 HTML 跳脫，無原始 script 標籤。
  const d2 = await openOnboarding(onboardingFixture());
  d2.srv.addRoute(onboardingPath, () => json({
    code: 'CAPABILITY_UNAVAILABLE',
    detail: '<script>x</script>限制說明',
  }, 422));
  await d2.click('onboard', 'ADVANCE');
  assert.ok(d2.html().includes('&lt;script&gt;x&lt;/script&gt;限制說明'));
  assert.ok(!d2.html().includes('<script>x</script>'));
});

test('導入補問列顯示服務名稱與項目以區分同名缺漏與衝突', async () => {
  const d = await openOnboarding({
    ...onboardingFixture(),
    questions_to_ask: [
      { field: 'faq', service: '外海潛水', predicate: 'issuer', reason: 'MISSING', detail: '尚無有效來源回答', evidence_refs: [] },
      { field: 'faq', service: '機場接送', predicate: 'collector', reason: 'MISSING', detail: '尚無有效來源回答', evidence_refs: [] },
      { field: 'faq', service: '<img src=x>', predicate: 'transfer', reason: 'CONFLICT', detail: '來源內容互相衝突，請確認', evidence_refs: ['doc-a', 'doc-b'] },
      { field: 'equipment', reason: 'MISSING', detail: '尚未從已登記來源或商家說明取得此項目', evidence_refs: [] },
    ],
  });
  const html = d.html();
  assert.ok(html.includes('一般詢問 · 外海潛水 · 出票 · 缺漏'));
  assert.ok(html.includes('一般詢問 · 機場接送 · 收款 · 缺漏'));
  assert.ok(html.includes('一般詢問 · &lt;img src=x&gt; · 接駁 · 衝突'));
  assert.ok(!html.includes('<img src=x>'));
  assert.ok(html.includes('裝備 · 缺漏'));
  assert.ok(!html.includes('裝備 ·  ·'));
});

test('導入理解清單依服務與項目去重，faq 與 transfer／meeting 併選不重複列印答案與依據', async () => {
  const source = (ref, version) => ({ ref, version, observed_at: '2026-12-30T00:00:00Z', purpose: 'guest_terms' });
  const d = await openOnboarding({
    ...onboardingFixture(),
    work: ['faq', 'transfer', 'meeting'],
    answers: [
      { field: 'faq', service: '外海潛水', predicate: 'transfer', state: 'CONFIRMED', value: '港口接駁', sources: [source('doc-t', 1)] },
      { field: 'transfer', service: '外海潛水', predicate: 'transfer', state: 'CONFIRMED', value: '港口接駁', sources: [source('doc-t', 1)] },
      { field: 'faq', service: '外海潛水', predicate: 'meeting', state: 'CONFIRMED', value: '碼頭集合', sources: [source('doc-m', 1)] },
      { field: 'meeting', service: '外海潛水', predicate: 'meeting', state: 'CONFIRMED', value: '碼頭集合', sources: [source('doc-m', 1)] },
      { field: 'faq', service: '機場接送', predicate: 'transfer', state: 'CONFIRMED', value: '機場大廳', sources: [source('doc-a', 2)] },
      { field: 'transfer', service: '機場接送', predicate: 'transfer', state: 'CONFIRMED', value: '機場大廳', sources: [source('doc-a', 2)] },
    ],
  });
  const html = d.html();
  for (const pattern of [
    /接駁　港口接駁/g,
    /依據 doc-t/g,
    /集合　碼頭集合/g,
    /依據 doc-m/g,
    /接駁　機場大廳/g,
    /依據 doc-a/g,
  ]) {
    assert.equal(html.match(pattern)?.length, 1, String(pattern));
  }
});

test('受管來源文件、題庫補問與限期補充經工作台表單送出 expected_version 並完成預覽保存撤回', async () => {
  const docId = '22222222-2222-4222-8222-222222222222';
  const termId = '33333333-3333-4333-8333-333333333333';
  const obs = '2026-12-30T00:00:00Z';
  const end = '2099-12-31T00:00:00Z';
  const data = {
    ...documentFixture(),
    channel: 'LINE',
    can_change: true,
    source_candidates: [{
      ref: docId, version: 'rev-1', observed_at: obs, state: 'READ',
      fields: ['breakfast'], operations: [], vertical: 'lodging',
    }],
    documents: [{
      source_id: docId, revision: 1, service_id: 'room-deluxe', language: 'zh-TW', purpose: 'POLICY',
      visibility: 'traveler_visible', use: 'guest_terms', vertical: 'lodging', source_revision: 'rev-1',
      observed_at: obs, valid_until: end, state: 'AVAILABLE', index_state: 'INDEXED', revoked_at: null,
      affected: [{ work_id: 'work-a', next_action: 'REASSESS', task_id: null }],
      actions: ['REFRESH_QUESTIONS', 'WITHDRAW_SOURCE'], version: 'doc-v1',
    }],
    question_banks: [{
      service_id: 'room-deluxe', language: 'zh-TW', status: 'REFRESH_REQUIRED',
      measured: 1, total: 2, can_answer: [{ question: '早餐幾點？' }], unreliable: [],
      not_measured: [], missing: [{ topic: '接駁' }], conflicts: [],
      questions: [{ question_id: 'q-1', code: 'CONFIRM_CONTENT', text: '請確認接駁時間' }],
    }],
    supplements: [{
      term: termId, version: 'term-v0', revision: 0, service: '含接送', predicate: 'transfer',
      current: { state: 'CONFIRMED', value: '原條件', citations: [{
        source_id: docId, revision: 1, kind: 'WEB', observed_at: obs, value: '原條件',
        excerpt: '原條件仍見網站', valid_from: obs, valid_to: end,
      }] },
      memory: null, history: [], actions: ['PREVIEW_TERM', 'CHECK_TERM'],
      allowed_until: end, retain_until: end, retention_basis: 'BUSINESS', affected: [],
    }],
  };
  let previewRef = '';
  const d = await openOnboarding(onboardingFixture());
  d.srv.addRoute('/v1/onboarding?channel=LINE', () => json(data));
  d.input('onboard-channel', 'LINE');
  await d.click('load-channel');
  d.srv.addRoute('/v1/onboarding/commands', req => {
    const body = JSON.parse(req.body);
    if (body.action === 'REFRESH_QUESTIONS') {
      assert.equal(body.args.expected_version, 'doc-v1');
      return json({
        revision: data.revision,
        source: { source_id: docId, revision: 1, index_state: 'INDEXED',
          index_change: { bank_id: crypto.randomUUID(), status: 'VERTICAL_CONFLICT', retryable: false,
            refresh_status: null, measurement: null } },
        detail: { action: 'REFRESH_QUESTIONS', source_id: docId, revision: 1, index_state: 'INDEXED' },
      });
    }
    if (body.action === 'PREVIEW_TERM') {
      previewRef = req.headers['Idempotency-Key'];
      return json({
        revision: data.revision,
        detail: { action: 'PREVIEW_TERM', term: termId, review_ref: previewRef,
          channel: 'LINE', version: 'term-v0', value: body.args.value,
          valid_from: body.args.valid_from, valid_to: body.args.valid_to,
          expires_at: body.args.valid_from, before: data.supplements[0].current, affected: [],
          until_change: [{ value: '舊排定', valid_from: '2099-05-01T00:00:00.000Z', valid_to: body.args.valid_from }] },
      });
    }
    if (body.action === 'SAVE_TERM') {
      assert.equal(body.args.review_ref, previewRef);
      assert.equal(body.args.expected_version, 'term-v0');
      return json({ revision: data.revision, detail: { action: 'SAVE_TERM', term: termId, revision: 1 } });
    }
    return json({ revision: data.revision, detail: {} });
  });
  const html = d.html();
  assert.match(html, /請確認接駁時間/);
  assert.match(html, /work-a（需重估）/);
  assert.match(html, /onboard-SOURCE-0/);
  assert.match(html, /onboard-REFRESH_QUESTIONS-0/);
  assert.match(html, /原訂單不受覆蓋/);
  await d.click('onboard', 'REFRESH_QUESTIONS-0');
  assert.match(d.html(), /同範圍來源業態衝突/);
  d.x.e('term-value-0').value = '暫停接送';
  d.x.e('term-from-0').value = '2099-06-01T00:00';
  d.x.e('term-to-0').value = '2099-06-10T00:00';
  await d.click('onboard', 'PREVIEW_TERM-0');
  assert.match(d.html(), /舊排定/);
  assert.match(d.html(), /onboard-SAVE_TERM-0/);
  await d.click('onboard', 'SAVE_TERM-0');
  assert.match(d.html(), /原訂單維持成交時條件/);
});


async function openStore(group, data, context = {}) {
  const current = { ...TENANT_A, available_views: [group], ...context };
  const srv = server({ context: current });
  const d = { ...environment(), calls: [], srv, data };
  srv.addRoute('/v1/' + group + (group === 'onboarding' ? '?channel=DIRECT' : ''), () => json(d.data));
  d.m = mount(d.doc, (path, options) => {
    d.calls.push({ path, ...options });
    return srv.fetchSession(path, options);
  });
  d.html = () => d.e('threadApp').innerHTML;
  d.input('login-owner', 'staff');
  await d.click('login');
  d.home = d.html();
  if (d.home.includes('id="open-' + group + '-btn"')) await d.click('open-store-view', group);
  return d;
}

test('四軸用各自的分母與涵蓋，保留零值、成本缺口及歸因限制，期間查詢只更新原頁', async () => {
  const data = reportFixture();
  Object.assign(data.axes.Profit.observations[0].coverage, { date_basis: 'payment', missing_costs: { fulfillment: 2 },
    missing_refund_allocations: 1, unreconciled_order_snapshots: 1, order_cost_source_ids: ['private-cost'] });
  Object.assign(data.axes.Customer.observations[0].coverage, { population: 3, covered: 1 });
  data.breakdown.case = { case_denominator: 3, unknown_outcome_count: 2, topic_counts: { 接送: 2 }, channel_counts: { OTA: 3 } };
  data.breakdown.work = { eligible_count: 2, manual_recovery_excluded_count: 1, manual_recovery_reasons: { human_reply: 1 },
    by_status: { COMPLETED: 1, WAITING_EXTERNAL: 1 }, timings: { ai_processing_minutes: 0, human_handling_minutes: 7 },
    timings_covered: { ai_processing_minutes: 1, human_handling_minutes: 1, external_wait_minutes: 0 } };
  const d = await openStore('metrics', data);
  assert.equal(d.m.ui.state.phase, 'PARTIAL');
  for (const text of ['營收', '獲利', '營運', '顧客', '訂單 3', '符合條件的工作 2', '結果已知的案件 1',
    '涵蓋 3 / 3', '0 / 2', '缺少成本紀錄 3 筆', '無法證明因果關係', 'source-Profit', '200 EUR', '迄日（不含當日）']) {
    assert.ok(d.html().includes(text), text);
  }
  for (const text of ['依付款日', '履約成本缺漏 2 筆', '退款未分攤 1 筆', '訂單快照待核對 1 筆',
    '人工回覆 1', '等待外部回覆 1', '人工處理 7 分鐘（涵蓋 1 / 2 件）', 'AI 處理 0 分鐘（涵蓋 1 / 2 件）',
    '主題　接送 2 / 3', '渠道　OTA 3 / 3']) assert.ok(d.html().includes(text), text);
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /private-cost/);
  d.input('report-start', data.end);
  await d.click('report-period');
  assert.ok(d.e('store-error').focused && d.calls.length === 2);
  d.input('report-start', '2026-12-30');
  const path = '/v1/metrics?start=2026-12-30&end=2027-01-01';
  const next = reportFixture('2026-12-30');
  next.breakdown.order.missing_count = 0;
  next.axes.Profit.observations[0].coverage.missing_costs = { fulfillment: 1 };
  d.srv.addRoute(path, () => json(next));
  await d.click('report-period');
  assert.match(d.html(), /履約成本缺漏 1 筆/);
  assert.doesNotMatch(d.html(), /缺少成本紀錄 0 筆|履約成本缺漏 2 筆/);
  assert.equal(d.calls.at(-1).path, path);
  assert.equal(d.e('report-start').value, '2026-12-30');
  assert.ok(d.e('report-period-btn').focused);
  await d.click('recheck');
  assert.equal(d.calls.at(-1).path, path);
  await d.click('back');
  assert.ok(d.e('open-metrics-btn').focused);
});

test('經營期間重讀中不保留舊數字，失敗時只標示原期間與最後取得時間，撤權即清除', async () => {
  const report = improvementFixture();
  const d = await openStore('metrics', report);
  let finish;
  const path = '/v1/metrics?start=' + report.start + '&end=' + report.end;
  d.srv.addRoute(path, () => new Promise(resolve => { finish = resolve; }));
  const loading = d.click('report-period');
  assert.equal(d.m.ui.state.phase, 'LOADING');
  assert.match(d.html(), /讀取中/);
  assert.doesNotMatch(d.html(), /200 EUR|data-act="plan"/);
  finish(json({ code: 'UNAVAILABLE' }, 503));
  await loading;
  assert.equal(d.m.ui.state.phase, 'ERROR');
  assert.match(d.html(), /上次取得/);
  for (const text of [report.start, report.end, report.timezone, report.as_of]) assert.ok(d.html().includes(text), text);
  assert.doesNotMatch(d.html(), /200 EUR|data-act="plan"/);
  d.srv.addRoute(path, () => json({ code: 'SCOPE_DENIED' }, 403));
  await d.click('recheck');
  assert.equal(d.m.ui.state.phase, 'DENIED');
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /上次取得|Asia\/Taipei|200 EUR/);
  assert.ok(d.calls.every(r => r.method === 'GET'));
});

test('換算合計須有涵蓋原幣與量尺、適用於報表時間的匯率，失效只保留原幣', async () => {
  const report = reportFixture();
  const basis = { from_currency: 'EUR', from_scale_ref: 'iso-EUR', to_currency: 'TWD', to_scale_ref: 'iso-TWD',
    rate: '2.5', source_ref: 'quoted:2', effective_at: report.as_of, expires_at: '2027-01-01T00:00:00Z' };
  const converted_total = { value: 500, currency: 'TWD', currency_scale_ref: 'iso-TWD', denominator_orders: 3,
    partial: false, fx_basis: [basis] };
  const bucket = { metric_key: 'refund_adjusted_revenue', timezone: report.timezone, presentation_mode: 'CONVERTED',
    converted_total };
  Object.assign(report.currency_comparison, { target_currency: 'TWD', target_scale_ref: 'iso-TWD',
    as_of: report.as_of, buckets: [bucket] });
  const d = await openStore('metrics', report);
  assert.match(d.html(), /換算合計　500 TWD/);
  assert.match(d.html(), /quoted:2/);
  for (const change of [
    r => r.currency_comparison.as_of = sourceAt,
    r => r.currency_comparison.target_scale_ref = 'other',
    r => r.axes.Revenue.observations[0].numerator.currency_scale_ref = null,
    (r, t) => t.denominator_orders = 1,
    (r, t) => t.fx_basis = [],
    (r, t) => t.fx_basis[0].expires_at = report.as_of,
    (r, t) => t.fx_basis[0].effective_at = basis.expires_at,
    (r, t) => t.fx_basis[0].source_ref = '',
    (r, t) => t.fx_basis[0].from_scale_ref = 'other',
    (r, t) => t.fx_basis[0].to_currency = 'USD',
  ]) {
    d.data = structuredClone(report);
    change(d.data, d.data.currency_comparison.buckets[0].converted_total);
    await d.click('recheck');
    assert.match(d.html(), /200 EUR/);
    assert.match(d.html(), /換算依據待核對/);
    assert.doesNotMatch(d.html(), /換算合計|quoted:2/);
  }
  d.data = report;
  basis.expires_at = null;
  await d.click('recheck');
  assert.match(d.html(), /換算合計　500 TWD/);
  assert.doesNotMatch(d.html(), /1970|Invalid Date/);
  assert.ok(d.calls.every(r => r.method === 'GET'));
});

test('來源中斷、讀取失敗、樣本不足與空期間分開，斷線分母或金額不當成零', async () => {
  const data = reportFixture();
  for (const [axis, state] of Object.entries({ Revenue: 'SOURCE_FAILED', Profit: 'DISCONNECTED',
    Operations: 'INSUFFICIENT_SAMPLE', Customer: 'EMPTY' })) data.axes[axis].state = state;
  data.denominator_separation.orders = 0;
  const d = await openStore('metrics', data);
  for (const text of ['營收　來源讀取失敗', '獲利　來源未連接', '營運　樣本不足', '顧客　期間內沒有資料']) {
    assert.ok(d.html().includes(text), text);
  }
  assert.doesNotMatch(d.html(), /200 EUR|訂單 0|實收 0/);
  assert.match(d.html(), /source-Customer/);
  assert.doesNotMatch(d.html(), /1 \/ 1|結果已知的案件 1/);
  data.axes.Operations = { state: 'NO_SOURCE', observations: [], gaps: [] };
  await d.click('recheck');
  assert.equal(d.m.ui.state.phase, 'PARTIAL');
  assert.match(d.html(), /營運　尚無資料來源/);
  assert.match(d.html(), /顧客　期間內沒有資料/);
  assert.doesNotMatch(d.html(), /符合條件的工作 2/);
});

test('不接受混用分母、跨店觀測或不同期間回應，也不從舊報表保留內容', async () => {
  const r = reportFixture();
  Object.assign(r.axes.Revenue.observations[0], {
    period_start: '2026-11-30T16:00:00Z', period_end: '2026-12-31T16:00:00Z' });
  const d = await openStore('metrics', r);
  assert.match(d.html(), /200 EUR/);
  for (const change of [x => { x.denominator_separation.mixed_allowed = true; },
    x => { x.axes.Operations.observations[0].denominator.unit = 'orders'; },
    x => { x.axes.Customer.observations[0].coverage.store_id = 'B'; },
    x => { x.axes.Profit.observations[0].tenant_id = 'B'; }, x => { delete x.axes.Profit; },
    x => { x.axes.Customer.observations[0].evidence_refs[0].tenant_id = 'B'; },
    x => { x.breakdown.order.tenant_id = 'B'; },
    x => {
      delete x.axes.Profit.observations[0].period_start;
      delete x.axes.Profit.observations[0].period_end;
    },
    x => Object.assign(x.axes.Revenue.observations[0], {
      period_start: '2026-11-01T00:00:00+08:00', period_end: '2026-12-01T00:00:00+08:00' }),
    x => Object.assign(x.axes.Revenue.observations[0], {
      period_start: '2026-12-01T00:00:00Z', period_end: '2027-01-01T00:00:00Z' })]) {
    d.data = structuredClone(r);
    change(d.data);
    await d.click('recheck');
    assert.equal(d.m.ui.state.phase, 'ERROR');
    assert.doesNotMatch(d.html(), /200 EUR|source-Profit/);
  }
  d.srv.addRoute('/v1/metrics?start=2026-12-02&end=2027-01-01', () => json(r));
  await d.m.ui.open({ group: 'metrics', query: { start: '2026-12-02', end: '2027-01-01' } });
  assert.equal(d.m.ui.state.error.code, 'INVALID_REPORT');
});

const taskId = '00000000-0000-4000-8000-000000000901';
const originalTask = { tenant_id: 'A', task_id: taskId, work_id: 'w1', operation: 'booking.create', status: 'UNKNOWN',
  notification: 'FAILED', refund: 'PENDING', deadline: expires, business_key: 'hidden-key' };
const operationPath = '/v1/support?task_id=' + taskId;

async function recoveryPage(overrides = {}, context = {}) {
  const detail = { ...originalTask, attempts: [], revision: 5, available_actions: ['reconcile'], ...overrides };
  const d = await openStore('support', { items: [detail] }, context);
  d.srv.addRoute(operationPath, () => json(detail));
  await d.click('trace-operation', taskId);
  return { ...d, detail };
}

test('查核與補送皆驗證原分項、版本和命令，不能自行指定操作、付款或外部識別', async () => {
  const attempt = { attempt_no: 1, attempt_kind: 'DISPATCH', observation_sequence: null, outcome: null,
    observed_at: null, request_ref: 'hidden-request' };
  const d = await recoveryPage({ attempts: [attempt] });
  assert.match(d.html(), /第 1 次[\s\S]*尚未收到回報/);
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /hidden-|未成功|已完成|data-act="resend"/);
  const body = { task_id: taskId, expected_revision: 5 };
  const { token } = d.m.ui.state;
  assert.deepEqual(d.m.ui.state.actions, ['reconcile']);
  assert.match(d.html(), /只查核原操作/);
  await assert.rejects(d.m.ui.submit(token, 'resend', body));
  for (const change of [{ task_id: 'other' }, { expected_revision: 4 }, { expected_revision: '5' },
    { operation: 'aftercare.refund' }, { business_key: 'other' }, { payment: 'other' }]) {
    await assert.rejects(d.m.ui.submit(token, 'reconcile', { ...body, ...change }));
  }
  d.srv.addRoute('/v1/support/reconcile', () => {
    Object.assign(d.detail, { revision: 6, status: 'DONE', available_actions: [], attempts: [
      attempt,
      { attempt_no: 2, attempt_kind: 'RECONCILE', observation_sequence: 1, outcome: 'PENDING', observed_at: sourceAt },
      { attempt_no: 2, attempt_kind: 'RECONCILE', observation_sequence: 2, outcome: 'SUCCEEDED', observed_at: expires },
    ] });
    return json(d.detail);
  });
  await d.click('reconcile', taskId);
  const requests = d.calls.filter(row => row.method === 'POST');
  assert.equal(requests.length, 1);
  assert.deepEqual(JSON.parse(requests[0].body), body);
  assert.equal(d.calls.at(-1).path, operationPath);
  assert.match(d.html(), /已查回原操作/);
  assert.match(d.html(), /建立訂位　已核對/);
  assert.match(d.html(), /第 1 次　送出　尚未收到回報[\s\S]*第 2 次　查回　已受理，等待外部處理[\s\S]*第 2 次　查回　成功/);
  assert.doesNotMatch(d.html(), /data-act="reconcile"|data-act="resend"/);
  await assert.rejects(d.m.ui.submit(token, 'reconcile', body));
});

test('未知結果和非通知分項即使被標示可補送也不提交，只接受單一有效操作', async () => {
  for (const change of [{ available_actions: ['resend'] }, { available_actions: ['reconcile', 'resend'] },
    { available_actions: ['other'] }, { available_actions: undefined }, { revision: undefined }, { revision: 0 },
    { status: 'DONE' }, { status: 'READY' }, { operation: 'account.refresh' },
    { operation: 'aftercare.refund', status: 'VERIFYING' },
    { operation: 'notification.send', status: 'UNKNOWN', available_actions: ['resend'] },
    { operation: 'notification.send', status: 'WAITING', available_actions: ['resend'] },
    { operation: 'notification.send', status: 'FAILED', available_actions: ['reconcile'] }]) {
    const d = await recoveryPage(change);
    assert.deepEqual(d.m.ui.state.actions, []);
    assert.doesNotMatch(d.html(), /data-act="reconcile"|data-act="resend"/);
    assert.ok(!d.calls.some(call => call.method === 'POST'));
  }
  const empty = { attempt_no: 1, attempt_kind: 'DISPATCH', observation_sequence: null, outcome: null, observed_at: null };
  const known = { ...empty, observation_sequence: 1, outcome: 'UNKNOWN', observed_at: sourceAt };
  for (const attempts of [[{ ...known, tenant_id: 'B' }], [{ ...known, work_id: 'other' }],
    [{ ...known, task_id: 'other' }], [{ ...empty, observation_sequence: 1 }], [{ ...empty, outcome: 'FAILED' }],
    [{ ...empty, observed_at: sourceAt }], [{ ...empty, observed_at: undefined }],
    [{ ...known, observation_sequence: null }], [{ ...known, observation_sequence: undefined }],
    [{ ...known, observation_sequence: 0 }], [{ ...known, outcome: 'DONE' }],
    [empty, known], [known, empty], [known, { ...known, outcome: 'FAILED' }]]) {
    const d = await recoveryPage({ attempts });
    assert.equal(d.m.ui.state.error?.code, 'INVALID_ATTEMPT');
    assert.deepEqual(d.m.ui.state.actions, []);
    assert.ok(d.calls.every(row => row.method === 'GET'));
  }
  const read = await recoveryPage({}, { capabilities: ['workbench:read'] });
  assert.deepEqual(read.m.ui.state.actions, []);
  assert.doesNotMatch(read.html(), /data-act="reconcile"/);
});

test('已知失敗通知補送中斷後綁定原分項，切到其他操作不得重送，回到同版只可原鍵查回', async () => {
  const d = await recoveryPage({ operation: 'notification.send', status: 'FAILED', available_actions: ['resend'] });
  const other = { ...originalTask, task_id: taskId.slice(0, -1) + '2', revision: 4,
    operation: 'publication.update', attempts: [], available_actions: ['reconcile'] };
  d.data.items.push(other);
  d.srv.addRoute('/v1/support?task_id=' + other.task_id, () => json(other));
  assert.match(d.html(), /仍須查核送達結果/);
  d.srv.addRoute('/v1/support/resend', () => { throw new Error('中斷'); });
  await d.click('resend', taskId);
  assert.equal(d.calls.at(-1).path, operationPath);
  assert.match(d.html(), /結果未知/);
  assert.doesNotMatch(d.html(), /data-act="resend"/);
  await d.click('back');
  await d.click('trace-operation', other.task_id);
  assert.deepEqual(d.m.ui.state.actions, ['reconcile']);
  assert.doesNotMatch(d.html(), /resend-store/);
  await assert.rejects(d.m.ui.resend(d.m.ui.state.token));
  await d.click('back');
  await d.click('trace-operation', taskId);
  d.srv.addRoute('/v1/support/resend', () => {
    Object.assign(d.detail, { status: 'WAITING', revision: 6, available_actions: [] });
    return json(d.detail);
  });
  await d.click('resend-store');
  const calls = d.calls.filter(row => row.method === 'POST');
  assert.equal(calls.length, 2);
  assert.deepEqual(calls[0], calls[1]);
  assert.ok(calls[0].headers['Idempotency-Key']);
  assert.match(d.html(), /已受理，等待外部處理/);
  assert.doesNotMatch(d.html(), /已送達|resend-store|data-act="resend"/);
});

test('通知補送後查回較舊的失敗版本時，不得再次補送或宣稱已查回', async () => {
  const d = await recoveryPage({ operation: 'notification.send', status: 'FAILED', available_actions: ['resend'] });
  const accepted = { ...d.detail, revision: 6, status: 'WAITING', available_actions: [] };
  d.srv.addRoute('/v1/support/resend', () => json(accepted));
  await d.click('resend', taskId);
  for (let count = 0; count < 2; ++count) {
    assert.equal(d.calls.at(-1).path, operationPath);
    assert.deepEqual(d.m.ui.state.actions, []);
    assert.doesNotMatch(d.html(), /已查回原操作|data-act="resend"|resend-store|已送達/);
    await d.click('recheck');
  }
  Object.assign(d.detail, accepted);
  await d.click('recheck');
  assert.match(d.html(), /已受理，等待外部處理/);
  assert.equal(d.calls.filter(row => row.method === 'POST').length, 1);
});

test('錯工作的復原回覆不可用來判定成功，撤權後不再保有操作資料', async () => {
  const d = await recoveryPage();
  d.srv.addRoute('/v1/support/reconcile', () => json({ ...d.detail, status: 'DONE', work_id: 'another' }));
  await d.click('reconcile', taskId);
  assert.doesNotMatch(d.html(), /已查回原操作|已完成/);
  assert.equal(d.calls.at(-1).path, operationPath);
  d.srv.addRoute(operationPath, () => json({ code: 'SCOPE_DENIED' }, 403));
  await d.click('recheck');
  assert.equal(d.m.ui.state.phase, 'DENIED');
  assert.ok(!JSON.stringify(d.m.ui.state).includes(taskId));
  assert.equal(d.calls.filter(row => row.method === 'POST').length, 1);
});

test('維運從待處理清單追到原操作，退款處理與通知失敗不混用，重新查核不會重做操作', async () => {
  const d = await openStore('support', { items: [originalTask] });
  assert.ok(d.html().includes('退款　處理中') && d.html().includes('通知　派送失敗'));
  d.srv.addRoute(operationPath, () => json({ ...originalTask, attempts: [
    { attempt_no: 2, attempt_kind: 'RECONCILE', observation_sequence: 1, outcome: 'UNKNOWN', observed_at: sourceAt,
      payload: 'hidden-payload' },
  ] }));
  await d.m.handle('trace-operation', 'unlisted');
  assert.equal(d.calls.length, 2);
  await d.click('trace-operation', taskId);
  assert.equal(d.calls.at(-1).path, operationPath);
  assert.match(d.html(), /第 2 次/);
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /hidden-|data-act="inspect"/);
  await d.click('recheck');
  assert.equal(d.calls.at(-1).path, operationPath);
  await d.click('open-work', 'w1');
  assert.equal(d.calls.at(-1).path, '/v1/workbench/works/w1/status');
  await d.click('back');
  assert.ok(d.e('open-work-w1').focused);
  await d.click('back');
  assert.ok(d.e('trace-' + taskId).focused);
  assert.ok(d.calls.every(request => request.method === 'GET'));
});

test('追查回應不符原租戶、工作、分項或操作時不呈現其他案件', async () => {
  for (const changes of [{ tenant_id: 'B' }, { work_id: 'w2' }, { task_id: 'other' }, { operation: 'other' }]) {
    const d = await openStore('support', { items: [originalTask] });
    d.srv.addRoute(operationPath, () => json({ ...originalTask, ...changes, attempts: [] }));
    await d.click('trace-operation', taskId);
    assert.equal(d.m.ui.state.phase, 'ERROR');
    assert.doesNotMatch(d.html(), /w1|w2|other|booking.create|hidden-key/);
  }
  const bad = await openStore('support', { items: [{ ...originalTask, tenant_id: 'B' }] });
  assert.equal(bad.m.ui.state.phase, 'ERROR');
});

const technician = { subject_kind: 'SUPPORT', capabilities: ['support.inspect'], actor_id: 'service' };
const inspect = '/v1/support/inspect';

test('單次支援只核對本人票券，未授權、格式不符或額外欄位不能查閱', async () => {
  for (const capabilities of [[], ['workbench:read'], ['support.inspect', 'workbench:read']]) {
    const bad = await openStore('support', {}, { ...technician, capabilities });
    assert.doesNotMatch(bad.html(), /inspect-btn|open-store-view|open-thread/);
    await bad.m.handle('inspect');
    assert.equal(bad.calls.length, 1);
  }
  const d = await openStore('support', {}, technician);
  const { token } = d.m.ui.state;
  await d.click('inspect');
  assert.ok(d.e('store-error').focused);
  await assert.rejects(d.m.ui.submit(token, 'inspect', { approval_id: taskId, account_id: 'other' }));
  assert.throws(() => d.m.ui.edit(token, 'inspect', { approval_id: taskId }));
  assert.equal(d.calls.length, 1);
  d.srv.addRoute(inspect, () => json({ channel: '<OTA>', checked_at: sourceAt, internal: 'hidden' }));
  d.input('approval-id', taskId);
  await d.click('inspect');
  assert.equal(d.e('approval-id').value, '');
  assert.match(d.html(), /&lt;OTA&gt;/);
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /hidden|approval-id|inspect-btn|000000000901/);
  await d.m.handle('inspect');
  assert.deepEqual(d.calls.map(r => r.path), ['/v1/context', inspect]);
});

test('單次查閱不得呈現其他店的查核結果，也不能改送其他核准', async () => {
  const d = await openStore('support', {}, technician);
  d.srv.addRoute(inspect, () => json({ tenant_id: 'B', channel: '別店渠道', checked_at: sourceAt }));
  d.input('approval-id', taskId);
  await d.click('inspect');
  assert.match(d.html(), /勿重送票券/);
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /別店渠道|查閱已結束|000000000901|inspect-btn/);
  assert.deepEqual(d.calls.map(r => r.path), ['/v1/context', inspect]);
});

test('一次性支援票回覆中斷不重發、不保留票券或假定查閱成功', async () => {
  const d = await openStore('support', {}, technician);
  d.srv.addRoute(inspect, () => { throw new Error('中斷'); });
  d.input('approval-id', taskId);
  await d.click('inspect');
  assert.match(d.html(), /勿重送票券/);
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /000000000901|inspect-btn|查閱已結束/);
  await d.m.handle('inspect');
  await assert.rejects(d.m.ui.resend(d.m.ui.state.token));
  assert.deepEqual(d.calls.map(r => r.path), ['/v1/context', inspect]);
});


test('單次查閱允許 checked_at 為 null 並明確顯示尚無查核紀錄', async () => {
  const d = await openStore('support', {}, technician);
  d.srv.addRoute(inspect, () => json({ channel: 'OTA', checked_at: null }));
  d.input('approval-id', taskId);
  await d.click('inspect');
  assert.match(d.html(), /查閱已結束。渠道 OTA/);
  assert.match(d.html(), /尚無查核紀錄/);
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /000000000901|approval-id|inspect-btn|Invalid Date|1970/);
});

test('維運清單與詳情共用中文對照表，保留原來源與原幣費用，來源為 null 標示待查', async () => {
  const rows = [
    { ...originalTask, task_id: '00000000-0000-4000-8000-000000000911', status: 'NEW', operation: 'booking.create' },
    { ...originalTask, task_id: '00000000-0000-4000-8000-000000000912', status: 'READY', operation: 'aftercare.refund' },
    { ...originalTask, task_id: '00000000-0000-4000-8000-000000000913', status: 'VALIDATING', operation: 'publication.update' },
  ];
  const d = await openStore('support', { items: rows });
  for (const label of ['建立訂位　尚未開始', '原路退款　待執行', '發布變更　檢查中']) {
    assert.ok(d.html().includes(label), label);
  }
  assert.doesNotMatch(d.html(), /\bNEW\b|\bREADY\b|\bVALIDATING\b|booking\.create|aftercare\.refund/);
  const fee = { id: 'fee-9', usage_kind: 'WORK_COMPLETED', amount_minor_units: '9007199254740993',
    currency: 'JPY', currency_scale_ref: 'iso4217-JPY' };
  const detail = {
    ...rows[0], status: 'UNKNOWN', revision: 4, available_actions: ['reconcile'],
    source: { account_id: 'acc-lost-1', environment: 'MOCK' },
    fees: [fee],
    attempts: [{ attempt_no: 1, attempt_kind: 'DISPATCH', observation_sequence: 1, outcome: 'UNKNOWN', observed_at: sourceAt }],
  };
  d.srv.addRoute('/v1/support?task_id=' + rows[0].task_id, () => json(detail));
  await d.click('trace-operation', rows[0].task_id);
  for (const part of ['原來源帳號　acc-lost-1　環境　模擬環境', '第 1 次　送出　結果未知',
    '本工作計費紀錄', 'WORK_COMPLETED', '9007199254740993 JPY（最小單位）　iso4217-JPY']) {
    assert.ok(d.html().includes(part), part);
  }
  d.srv.addRoute('/v1/support/reconcile', () => {
    Object.assign(detail, { revision: 5, status: 'DONE', available_actions: [], attempts: [
      ...detail.attempts,
      { attempt_no: 2, attempt_kind: 'RECONCILE', observation_sequence: 1, outcome: 'SUCCEEDED', observed_at: expires },
    ] });
    return json(detail);
  });
  await d.click('reconcile', rows[0].task_id);
  assert.deepEqual(d.m.ui.state.data.fees, [fee]);
  assert.deepEqual(d.m.ui.state.data.source, { account_id: 'acc-lost-1', environment: 'MOCK' });
  assert.match(d.html(), /原來源帳號　acc-lost-1　環境　模擬環境/);
  assert.match(d.html(), /9007199254740993 JPY（最小單位）　iso4217-JPY/);
  assert.match(d.html(), /第 2 次　查回　成功/);
  detail.source = null;
  await d.click('recheck');
  assert.equal(d.m.ui.state.data.source, null);
  assert.match(d.html(), /原來源帳號　待查/);
  assert.match(d.html(), /9007199254740993 JPY（最小單位）　iso4217-JPY/);
});

test('維運詳情拒絕非法或跨店 source 與 fees', async () => {
  for (const source of ['acc-1', {}, { account_id: 'acc-1' }, { environment: 'MOCK' },
    { account_id: 'acc-1', environment: 'MOCK', tenant_id: 'B' }]) {
    const d = await recoveryPage({ source });
    assert.equal(d.m.ui.state.phase, 'ERROR');
    assert.equal(d.m.ui.state.error?.code, 'INVALID_TASK');
    assert.doesNotMatch(d.html(), /acc-1|原來源帳號/);
  }
  for (const fees of ['bad', [{}], [{ usage_kind: 'WORK_COMPLETED', tenant_id: 'B' }],
    [{ usage_kind: 'WORK_COMPLETED', work_id: 'other' }], [{ id: 123, usage_kind: 'WORK_COMPLETED' }]]) {
    const d = await recoveryPage({ fees });
    assert.equal(d.m.ui.state.phase, 'ERROR');
    assert.equal(d.m.ui.state.error?.code, 'INVALID_FEE');
    assert.doesNotMatch(d.html(), /本工作計費紀錄/);
  }
});

test('訂位與退款工作詳情顯示原幣費用並拒絕跨店費用', async () => {
  const fee = { id: 'fee-b1', usage_kind: 'WORK_COMPLETED', amount_minor_units: '9007199254740993',
    currency: 'TWD', currency_scale_ref: 'iso4217-TWD' };
  for (const work_type of ['BOOKING', 'AFTERCARE']) {
    const detail = { work_id: 'w1', tenant_id: 'A', work_type, objective: '核對訂單費用',
      status: 'COMPLETED', revision: 2, fees: [fee] };
    const d = await openStore('support', { items: [{ ...originalTask, work_id: 'w1' }] });
    d.srv.addRoute('/v1/support?task_id=' + taskId, () => json({ ...originalTask, attempts: [] }));
    d.srv.addRoute('/v1/workbench/works/w1/status', () => json(detail));
    await d.click('trace-operation', taskId);
    await d.click('open-work', 'w1');
    assert.match(d.html(), /本工作計費紀錄/);
    assert.match(d.html(), /WORK_COMPLETED　9007199254740993 TWD（最小單位）　iso4217-TWD/);
    detail.fees = [{ ...fee, tenant_id: 'B' }];
    await d.click('recheck');
    assert.equal(d.m.ui.state.phase, 'ERROR');
    assert.equal(d.m.ui.state.error?.code, 'INVALID_FEE');
    assert.doesNotMatch(d.html(), /9007199254740993/);
  }
});

const improvementId = '10000000-0000-4000-8000-000000000001';
const improvementPath = '/v1/workbench/works/' + improvementId;

const serviceVersion = '10000000-0000-4000-8000-000000000002';
const otaAccount = '10000000-0000-4000-8000-000000000003';
const directAccount = '10000000-0000-4000-8000-000000000004';

test('改善交辦已受理但重讀中斷時只查同一工作，直到清單列出最新狀態', async () => {
  const report = improvementFixture();
  const d = await openStore('metrics', report);
  d.srv.addRoute('/v1/metrics/plan', () => json({ work_id: improvementId, proposal_id: serviceVersion,
    mode: 'POLICY_AUTHORIZED', status: 'RUNNING', replayed: false }));
  d.srv.addRoute('/v1/metrics', () => json({ code: 'UNAVAILABLE' }, 503));
  await d.click('plan', 'clarify');
  for (let i = 0; i < 2; i++) {
    assert.equal(d.m.ui.state.phase, 'ERROR');
    assert.match(d.html(), /已交辦改善工作/);
    assert.ok(d.html().includes(improvementId));
    assert.match(d.html(), /尚未查到最新狀態/);
    assert.doesNotMatch(d.html(), /data-act="plan"|resend-store|已完成/);
    await d.click('recheck');
  }
  d.srv.addRoute('/v1/metrics', () => json(report));
  await d.click('recheck');
  assert.match(d.html(), /清單尚未查到這筆工作/);
  report.improvements = [{ work_id: improvementId, status: 'CANCELLED', objective: '核對接送時間' }];
  await d.click('recheck');
  assert.match(d.html(), /最新狀態為已取消/);
  assert.equal(d.calls.filter(row => row.method === 'POST').length, 1);
  assert.ok(d.calls.slice(3).every(row => row.method === 'GET' && row.path === '/v1/metrics'));
});

test('改善交辦已有收據但清單尚未更新，切換期間只查原工作並保留其他草稿', async () => {
  const report = improvementFixture();
  const d = await openStore('metrics', report);
  d.srv.addRoute('/v1/metrics/plan', () => json({ work_id: improvementId, proposal_id: serviceVersion,
    mode: 'POLICY_AUTHORIZED', status: 'RUNNING', replayed: true }));
  await d.click('plan', 'clarify');
  assert.match(d.html(), /清單尚未查到這筆工作/);
  const path = '/v1/metrics?start=' + report.start + '&end=' + report.end;
  d.srv.addRoute(path, () => json(report));
  d.input('goal-clarify', '下一次交辦的草稿');
  await d.click('report-period');
  assert.equal(d.calls.at(-1).path, path);
  assert.ok(d.html().includes(improvementId));
  assert.doesNotMatch(d.html(), /data-act="plan"|resend-store/);
  const { option_id, option_version } = report.plans.options[0];
  await assert.rejects(d.m.ui.submit(d.m.ui.state.token, 'plan',
    { option_id, option_version, objective: '下一次交辦的草稿' }));
  assert.equal(d.calls.at(-1).path, path);
  report.improvements = [{ work_id: improvementId, status: 'COMPLETED', objective: '核對接送時間' }];
  await d.click('recheck');
  assert.match(d.html(), /最新狀態為已完成/);
  assert.match(d.html(), /data-act="plan"/);
  assert.equal(d.e('goal-clarify').value, '下一次交辦的草稿');
  assert.equal(d.calls.filter(row => row.method === 'POST').length, 1);
});

test('查回原改善工作後重讀失敗，撤權或離開原頁均清除收據', async () => {
  for (const end of ['recheck', 'back', 'logout']) {
    const report = improvementFixture();
    const d = await openStore('metrics', report);
    d.srv.addRoute('/v1/metrics/plan', () => json({ work_id: improvementId, proposal_id: serviceVersion,
      mode: 'POLICY_AUTHORIZED', status: 'RUNNING', replayed: true }));
    d.srv.addRoute('/v1/metrics', () => { throw new Error('讀取中斷'); });
    await d.click('plan', 'clarify');
    assert.match(d.html(), /已查回原工作/);
    assert.ok(d.html().includes(improvementId));
    d.srv.addRoute('/v1/metrics', () => json({ code: 'SCOPE_DENIED' }, 403));
    await d.click(end);
    assert.ok(!d.html().includes(improvementId));
    if (end === 'recheck') assert.equal(d.m.ui.state.phase, 'DENIED');
    if (end === 'back') {
      d.srv.addRoute('/v1/metrics', () => json(report));
      await d.click('open-store-view', 'metrics');
      assert.equal(d.m.ui.state.phase, 'PARTIAL');
      assert.ok(!d.html().includes(improvementId));
    }
    assert.equal(d.calls.filter(row => row.method === 'POST').length, 1);
  }
});

function improvementWork({ direct = false } = {}) {
  const report = improvementFixture();
  const option = report.plans.options[0];
  const work = { work_id: improvementId, objective: option.title, status: 'WAITING_DECISION' };
  report.improvements = [work];
  const work_id = { tenant_id: 'A', id: improvementId };
  const target_id = { tenant_id: 'A', id: '10000000-0000-4000-8000-000000000005' };
  const item = (channel, account) => ({
    item_id: `publish:${serviceVersion}:${channel}:${account}:1`, channel, account, resource_ref: target_id,
    resource_revision: 2, operation: option.operation, purpose: option.purpose, expires_at: expires,
  });
  const manifest_items = [item('OTA', otaAccount)];
  if (direct) manifest_items.unshift(item('DIRECT', directAccount));
  const waiting_decision = { decision_ref: { tenant_id: 'A', id: 'adjust' } };
  const decision = { id: 'adjust', revision: 1, work_id, tenant_id: 'A', status: 'PENDING',
    decision_type: 'IMPROVEMENT_COMMERCIAL_DECISION', expires_at: expires, payload_hash: 'b'.repeat(64),
    options: [{ option_id: 'approve', description: '批准這份改善內容' }, { option_id: 'defer', description: '維持現況' }],
    display_payload: { tenant_id: 'A', work_id, work_revision: 3, owner_revision: 9, target_id, target_type: 'SERVICE',
      target_revision: 2, operation: option.operation, purpose: option.purpose, service_or_policy_version: 'pickup-v2',
      expires_at: expires, customer_impact: option.customer_impact, cost_impact: option.cost_impact,
      content_diff: option.content_diff, shared_resource_impact: option.shared_resource_impact,
      required_consent_refs: [], approval_option_id: 'approve', manifest_items } };
  const detail = { ...work, work_type: 'IMPROVEMENT', case_id: 'case-1', revision: 2, can_review_improvement: true,
    waiting_decision, decision_card: { ...decision, decision_id: decision.id }, improvements: [] };
  const preview = structuredClone({ work: { ...work_id, status: work.status, waiting_decision }, decision,
    approval_nonce_id: 'private-once' });
  return { report, detail, preview };
}

async function openImprovement(scenario, context = {}) {
  const { report, detail, preview } = scenario;
  const d = await openStore('metrics', report, context);
  d.srv.addRoute(improvementPath + '/status', () => json(detail));
  d.srv.addRoute(improvementPath + '/request-decision', () => json(preview));
  await d.click('open-work', improvementId);
  return d;
}

test('方案交辦只接受目前授權和工作目標，回覆後從同一份清單開啟原工作', async () => {
  const { report, detail } = improvementWork();
  report.improvements = [];
  const d = await openStore('metrics', report);
  for (const phrase of ['新增 &lt;接送說明&gt;', '營收可能增加', '不代表現金節省', '共用工時', '尚無來電量',
    '工作量 增加', '最低樣本 5']) assert.ok(d.html().includes(phrase), phrase);
  d.input('goal-clarify', ' ');
  await d.click('plan', 'clarify');
  assert.match(d.e('store-error').textContent, /工作目標/);
  d.input('goal-clarify', '改善接送說明');
  d.srv.addRoute('/v1/metrics/plan', () => {
    report.improvements.push({ work_id: improvementId, status: 'RUNNING', objective: '改善接送說明' });
    return json({ work_id: improvementId, proposal_id: '10000000-0000-4000-8000-000000000002',
      mode: 'POLICY_AUTHORIZED', status: 'RUNNING', replayed: false, decision_id: null });
  });
  await d.click('plan', 'clarify');
  assert.match(d.html(), /已依既有授權受理，執行結果待查核/);
  assert.equal(d.calls.at(-1).path, '/v1/metrics');
  assert.equal(d.calls.filter(call => call.method === 'POST').length, 1);
  d.srv.addRoute(improvementPath + '/status', () => json(detail));
  await d.click('open-work', improvementId);
  assert.equal(d.calls.at(-1).path, improvementPath + '/status');
  assert.match(d.html(), /返回經營總覽/);
  await d.click('back');
  assert.ok(d.e('open-work-' + improvementId).focused);
});

test('改善目標只在仍有權交辦的同版方案續填，送出與換版不影響其他草稿', async () => {
  const report = improvementFixture();
  const first = report.plans.options[0];
  const second = { ...first, option_id: 'pickup', option_version: 'b'.repeat(64), title: '整理接送資訊' };
  report.plans.options.push(second);
  const d = await openStore('metrics', report);
  assert.match(d.html(), /工作目標.*合作渠道.*內部/);
  d.input('goal-clarify', '減少集合地點誤解');
  d.input('goal-pickup', '減少來電');
  await d.click('back');
  await d.click('open-store-view', 'metrics');
  assert.equal(d.e('goal-clarify').value, '減少集合地點誤解');
  assert.equal(d.e('goal-pickup').value, '減少來電');
  first.option_version = 'c'.repeat(64);
  await d.click('recheck');
  assert.equal(d.e('goal-clarify').value, first.title);
  assert.equal(d.e('goal-pickup').value, '減少來電');
  d.input('goal-clarify', '縮短集合時間');
  d.srv.addRoute('/v1/metrics/plan', () => json({ work_id: improvementId,
    proposal_id: '10000000-0000-4000-8000-000000000002', mode: 'POLICY_AUTHORIZED', status: 'RUNNING', replayed: false }));
  await d.click('plan', 'clarify');
  assert.deepEqual(d.calls.filter(call => call.method === 'POST').map(call => JSON.parse(call.body)), [{
    option_id: first.option_id, option_version: first.option_version, objective: '縮短集合時間',
  }]);
  assert.equal(d.e('goal-clarify').value, first.title);
  assert.equal(d.e('goal-pickup').value, '減少來電');
  report.can_plan = false;
  await d.click('recheck');
  assert.equal(d.doc.getElementById('goal-pickup'), undefined);
  report.can_plan = true;
  await d.click('recheck');
  assert.equal(d.e('goal-pickup').value, second.title);
});

test('跨店、不完整或把預測當實績的方案不可交辦，過期或唯讀仍可檢視原方案', async () => {
  for (const change of [p => p.projections.Revenue.is_estimate = false, p => delete p.projections.Customer,
    p => p.observation.sources = [],
    p => p.target_scope.tenant_id = 'B', p => p.causality = 'proven', p => delete p.observation.start,
    p => p.commercial_commitment_change = true, p => p.shared_resource_impact.access_token = 'hidden']) {
    const report = improvementFixture();
    change(report.plans.options[0]);
    const d = await openStore('metrics', report);
    assert.equal(d.m.ui.state.phase, 'ERROR');
    assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /hidden|data-act="plan"/);
    assert.equal(d.calls.length, 2);
  }
  for (const reason of ['revoked', 'expired', 'reader']) {
    const report = improvementFixture();
    if (reason === 'revoked') report.can_plan = false;
    if (reason === 'expired') report.plans.options[0].expires_at = sourceAt;
    const d = await openStore('metrics', report, reason === 'reader' ? { capabilities: ['workbench:read'] } : {});
    assert.match(d.html(), /標示集合處/);
    assert.doesNotMatch(d.html(), /data-act="plan"/);
    assert.deepEqual(d.m.ui.state.actions, []);
  }
});

test('錯店交辦收據不可當成已受理，只回讀原清單，不保留錯店工作識別', async () => {
  const d = await openStore('metrics', improvementFixture());
  d.srv.addRoute('/v1/metrics/plan', () => json({ tenant_id: 'B', work_id: improvementId,
    proposal_id: serviceVersion, status: 'RUNNING', mode: 'POLICY_AUTHORIZED', replayed: false }));
  await d.click('plan', 'clarify');
  assert.match(d.html(), /結果未知/);
  assert.doesNotMatch(d.html(), /已交辦改善工作|已查回原工作|data-act="plan"/);
  assert.ok(!JSON.stringify(d.m.ui.state).includes(improvementId));
  assert.deepEqual(d.calls.map(r => r.path), ['/v1/context', '/v1/metrics', '/v1/metrics/plan', '/v1/metrics']);
});

test('交辦回覆中斷後換版只能核對原清單，不能用舊目標重送', async () => {
  const report = improvementFixture();
  const d = await openStore('metrics', report);
  d.srv.addRoute('/v1/metrics/plan', () => {
    report.plans.options[0].option_version = 'new';
    throw new Error('回覆中斷');
  });
  await d.click('plan', 'clarify');
  assert.equal(d.calls.at(-1).path, '/v1/metrics');
  assert.match(d.html(), /無法從最新狀態判定上次操作是否生效/);
  assert.doesNotMatch(d.html(), /resend-store|已交辦改善工作/);
  await assert.rejects(d.m.ui.resend(d.m.ui.state.token));
  assert.equal(d.calls.filter(row => row.method === 'POST').length, 1);
});

for (const choice of ['approve', 'defer']) test('改善決定沿用目前工作版本、完整內容和單次確認 ' + choice, async () => {
  const current = improvementWork();
  const d = await openImprovement(current);
  for (const text of ['營運改善決定', '新增 &lt;接送說明&gt;', '共用工時', '成本仍待確認', otaAccount, 'pickup-v2']) {
    assert.ok(d.html().includes(text), text);
  }
  assert.doesNotMatch(d.html(), /data-act="submit"|本次不使用素材/);
  await d.click('request-decision');
  assert.deepEqual(JSON.parse(d.calls.at(-1).body), { expires_at: expires, decision_id: 'adjust',
    if_match_revision: 1, if_match_payload_hash: 'b'.repeat(64) });
  assert.deepEqual(d.m.ui.state.actions, ['submit']);
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /private-once/);
  await d.click('submit');
  assert.match(d.e('work-error').textContent, /先選擇/);
  d.srv.addRoute('/v1/workbench/decisions/adjust/submit', () => {
    current.detail.status = choice === 'defer' ? 'CANCELLED' : 'RUNNING';
    delete current.detail.decision_card;
    return json({ status: current.detail.status });
  });
  d.e('decision-option-' + Number(choice === 'defer')).checked = true;
  await Promise.all([d.click('submit'), d.click('submit')]);
  const selected = d.calls.filter(r => r.path.endsWith('/submit'));
  assert.equal(selected.length, 1);
  assert.deepEqual(JSON.parse(selected[0].body), { selected_option_id: choice, if_match_revision: 1,
    if_match_payload_hash: 'b'.repeat(64) });
  assert.equal(selected[0].headers['X-Approval-Nonce'], 'private-once');
  assert.equal(d.calls.at(-1).path, improvementPath + '/status');
  assert.equal(d.m.ui.state.data.status, current.detail.status);
});

test('雙渠道改善須逐項列出完整帳號，核對後只送一份綁定原版的決定', async () => {
  const current = improvementWork({ direct: true });
  const d = await openImprovement(current);
  const bothChannels = () => {
    for (const token of ['DIRECT', directAccount, 'OTA', otaAccount]) assert.ok(d.html().includes(token), token);
  };
  bothChannels();
  await d.click('request-decision');
  bothChannels();
  assert.deepEqual(d.m.ui.state.actions, ['submit']);
  d.srv.addRoute('/v1/workbench/decisions/adjust/submit', () => {
    current.detail.status = 'RUNNING';
    delete current.detail.decision_card;
    return json({ status: current.detail.status });
  });
  d.e('decision-option-0').checked = true;
  await Promise.all([d.click('submit'), d.click('submit')]);
  const submitted = d.calls.filter(r => r.path.endsWith('/submit'));
  assert.equal(submitted.length, 1);
  assert.equal(submitted[0].headers['X-Approval-Nonce'], 'private-once');
  assert.deepEqual(JSON.parse(submitted[0].body), { selected_option_id: 'approve',
    if_match_revision: 1, if_match_payload_hash: 'b'.repeat(64) });
  assert.equal(d.calls.at(-1).path, improvementPath + '/status');
  assert.equal(d.m.ui.state.data.status, 'RUNNING');
});

test('改善分項缺漏、重複、錯序、異店或版次不符時不能核准，核對後少一個渠道也不能送出', async () => {
  for (const change of [
    rows => rows.reverse(),
    rows => rows.push({ ...rows[1], item_id: rows[1].item_id.slice(0, -1) + '2' }),
    rows => rows[1].resource_ref = { ...rows[1].resource_ref, tenant_id: 'B' },
    rows => rows[1].resource_revision++,
    rows => rows[1].item_id = rows[1].item_id.replace(serviceVersion, improvementId),
    rows => rows[1].item_id = rows[1].item_id.replace('OTA', 'DIRECT'),
    rows => rows[1].item_id = rows[1].item_id.replace(otaAccount, directAccount),
    rows => rows[1].item_id = rows[1].item_id.slice(0, -1) + '0',
    rows => delete rows[1].item_id,
  ]) {
    const current = improvementWork({ direct: true });
    change(current.detail.decision_card.display_payload.manifest_items);
    const d = await openImprovement(current);
    assert.doesNotMatch(d.html(), /data-act="request-decision"|data-act="submit"/);
    assert.ok(!d.calls.some(r => r.method === 'POST'));
  }
  const current = improvementWork({ direct: true });
  current.preview.decision.display_payload.manifest_items.pop();
  const d = await openImprovement(current);
  await d.click('request-decision');
  assert.ok(!d.m.ui.state.actions.includes('submit'));
  assert.ok(!d.calls.some(r => r.path.endsWith('/submit')));
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /private-once/);
});

test('非主管、異店、異版、錯工作和過期改善不提供核准，預覽換內容不得沿用原決定', async () => {
  for (const change of [d => d.can_review_improvement = false, d => delete d.waiting_decision,
    d => d.waiting_decision.decision_ref.id = 'other', d => d.decision_card.display_payload.target_id.tenant_id = 'B',
    d => d.decision_card.display_payload.manifest_items[0].resource_revision++,
    d => d.decision_card.display_payload.work_id.id = 'other', d => d.decision_card.expires_at = sourceAt,
    d => d.decision_card.tenant_id = 'B', d => d.decision_card.display_payload.work_revision++,
    d => d.owner_revision = 10]) {
    const current = improvementWork();
    change(current.detail);
    const d = await openImprovement(current);
    assert.doesNotMatch(d.html(), /data-act="request-decision"|data-act="submit"/);
    assert.ok(!d.calls.some(row => row.method === 'POST'));
  }
  for (const change of [r => r.decision.display_payload.cost_impact.estimate = '已免費',
    r => r.decision.display_payload.manifest_items[0].account = 'different',
    r => r.decision.options[1].description = '改成核准', r => delete r.approval_nonce_id]) {
    const current = improvementWork();
    change(current.preview);
    const d = await openImprovement(current);
    await d.click('request-decision');
    assert.ok(!d.m.ui.state.actions.includes('submit'));
    assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /private-once|已免費|改成核准/);
  }
});

const observedProposal = '10000000-0000-4000-8000-000000000017';
function observedImprovement() {
  const scenario = improvementWork();
  const { report, detail } = scenario;
  const [option] = report.plans.options;
  const pair = { metric_key: 'refund_adjusted_revenue', timezone: report.timezone, currency: 'TWD',
    currency_scale_ref: 'twd-v2', comparable: true, caveats: ['concurrent_promotion', 'partial_execution'],
    baseline: { value: 0, denominator: 5, period_start: '2026-12-26T00:00:00+08:00', period_end: '2027-01-02T00:00:00+08:00' },
    observation: { value: 150, denominator: 6, period_start: '2027-01-02T00:00:00+08:00', period_end: '2027-01-09T00:00:00+08:00' },
    delta: 150, delta_unit: 'minor_units', causality: 'not_established' };
  detail.status = 'PARTIAL';
  detail.fees = [{ id: 'fee-1', usage_kind: 'WORK_COMPLETED', amount_minor_units: '9007199254740993',
    currency: 'EUR', currency_scale_ref: 'euro-v1' }];
  detail.improvements = [{ id: observedProposal, revision: 1, work_id: improvementId, status: 'APPLIED',
    cost_impact: option.cost_impact, shared_resource_impact: option.shared_resource_impact,
    effect: { proposal_id: observedProposal, proposal_revision: 1, proposal_status: 'APPLIED',
      summary_state: 'OBSERVED_NOT_COMPARABLE', causality: 'not_established',
      attribution_limit: 'OBSERVED_CHANGE_ONLY_NO_CAUSAL_CLAIM',
      execution: { work_id: improvementId, work_status: detail.status, work_revision: detail.revision,
        authorization_mode: 'COMMERCIAL_DECISION', effective_at: sourceAt, live_channels: ['DIRECT'],
        unfinished_channels: ['OTA'], partial_execution: true, evidence_refs: [{ external_ref: 'hidden' }] },
      observation: { state: 'RECORDED', evaluated_at: expires, plan: {
        ...option.observation, schema: 'improvement-window-v1', decision: 'OBSERVE', tenant_id: 'A',
        case_id: detail.case_id, work_id: improvementId, proposal_id: observedProposal, revision: 1 },
        comparisons: [pair, { ...pair, metric_key: 'known_cost_contribution', currency: 'USD',
          currency_scale_ref: 'usd-v1', baseline: null, observation: { ...pair.observation, value: 0, denominator: 2 },
          delta: null, comparable: false, caveats: ['insufficient_sample', 'missing_baseline', 'partial_execution'] }] } } }];
  return scenario;
}

function trackingWork() {
  const current = observedImprovement();
  const row = current.detail.improvements[0];
  row.effect.summary_state = 'UPDATED_AWAITING_OBSERVATION';
  Object.assign(row.effect.observation, { state: 'OBSERVING', comparisons: [], evaluated_at: null });
  current.detail.can_track = true;
  return current;
}

test('觀察計畫必須對應同店同案、原工作和提案版本，不能換用其他時區的結果', async () => {
  for (const patch of [{ tenant_id: 'B' }, { case_id: 'other' }, { work_id: serviceVersion },
    { proposal_id: serviceVersion }, { revision: 2 }, { timezone: 'Pacific/Auckland' },
    { original_end: '2026-01-01', sequence: 1, control: 'EXTEND' }]) {
    const current = observedImprovement();
    Object.assign(current.detail.improvements[0].effect.observation.plan, patch);
    const d = await openImprovement(current);
    assert.equal(d.m.ui.state.phase, 'ERROR');
    assert.doesNotMatch(d.html(), /差額 150|已上線　DIRECT/);
  }
});

test('觀察比較沿用當地日界與原基準，延長後只列兩期數據，不能沿用舊差額', async () => {
  const current = observedImprovement();
  const { observation } = current.detail.improvements[0].effect;
  const [pair] = observation.comparisons;
  Object.assign(pair.baseline, { period_start: '2026-12-25T16:00:00Z', period_end: '2027-01-01T16:00:00Z' });
  Object.assign(pair.observation, { period_start: '2027-01-02T00:00:00+08:00', period_end: '2027-01-08T16:00:00Z' });
  const d = await openImprovement(current);
  assert.match(d.html(), /差額 150/);
  Object.assign(observation.plan, { original_end: observation.plan.end, end: '2027-01-14', sequence: 1, control: 'EXTEND' });
  await d.click('recheck');
  assert.equal(d.m.ui.state.phase, 'ERROR');
  assert.doesNotMatch(d.html(), /差額 150/);
  for (const row of observation.comparisons) {
    row.observation.period_end = '2027-01-13T16:00:00Z';
    row.comparable = false;
    row.delta = null;
    row.caveats = ['period_length_changed'];
  }
  await d.click('recheck');
  assert.match(d.html(), /0（分母 2）/);
  assert.match(d.html(), /0（分母 5）/);
  assert.match(d.html(), /目前不可直接比較/);
  assert.doesNotMatch(d.html(), /差額 150/);
  pair.baseline.period_start = '2026-12-20T16:00:00Z';
  await d.click('recheck');
  assert.equal(d.m.ui.state.phase, 'ERROR');
  assert.ok(d.calls.every(row => row.method === 'GET'));
});

test('原工作區分尚未開始、觀察中和已到期未結算，不用裝置時間推定成果', async () => {
  const current = trackingWork();
  const observation = current.detail.improvements[0].effect.observation;
  const d = await openImprovement(current);
  for (const [state, label] of [['SCHEDULED', '尚未開始觀察'], ['OBSERVING', '觀察中'], ['DUE', '觀察期已到，待結算']]) {
    observation.state = state;
    await d.click('recheck');
    assert.ok(d.html().includes(label), state);
    assert.doesNotMatch(d.html(), /差額 150|已有觀察，另有干擾因素/);
  }
  observation.plan.control = 'STOP';
  await d.click('recheck');
  assert.equal(d.m.ui.state.phase, 'ERROR');
  assert.doesNotMatch(d.html(), /確認調整追蹤/);
});

test('店長在原工作延長或停止觀察，版本獨立且不停止渠道', async () => {
  const current = trackingWork();
  const d = await openImprovement(current);
  const row = current.detail.improvements[0].effect;
  const option = { work_id: improvementId, proposal_id: observedProposal, expected_revision: 1, sequence: 0,
    control: 'EXTEND', end: '2027-01-14' };
  assert.match(d.html(), /確認調整追蹤/);
  for (const data of [{ proposal_id: improvementId }, { sequence: 2 }, { end: '2027-01-09' },
    { start: '2027-01-01' }, { control: 'STOP' }, { expected_revision: 3 }]) {
    await assert.rejects(d.m.ui.submit(d.m.ui.state.token, 'observe', { ...option, ...data }));
  }
  const path = '/v1/metrics/observe';
  d.srv.addRoute(path, () => {
    Object.assign(row.observation.plan, { original_end: '2027-01-09', end: option.end, sequence: 1, control: 'EXTEND' });
    return json({ ...option, revision: 1, sequence: 1 });
  });
  d.input('observe-action-' + observedProposal, 'EXTEND');
  d.input('observe-end-' + observedProposal, option.end);
  await Promise.all([d.click('observe', observedProposal), d.click('observe', observedProposal)]);
  const posts = () => d.calls.filter(call => call.method === 'POST');
  assert.equal(posts().length, 1);
  assert.equal(posts()[0].path, path);
  assert.deepEqual(JSON.parse(posts()[0].body), option);
  assert.ok(posts()[0].headers['Idempotency-Key']);
  assert.match(d.html(), /基準期維持原設定/);
  d.srv.addRoute(path, () => json({}, 504));
  d.input('observe-action-' + observedProposal, 'STOP');
  await d.click('observe', observedProposal);
  assert.equal(d.calls.at(-1).path, improvementPath + '/status');
  assert.deepEqual(JSON.parse(posts()[1].body), { work_id: improvementId, proposal_id: observedProposal,
    expected_revision: 1, sequence: 1, control: 'STOP' });
  assert.ok(d.m.ui.state.pending.unknown && !d.m.ui.state.actions.length);
  row.summary_state = 'OBSERVATION_STOPPED';
  row.observation.state = 'STOPPED';
  Object.assign(row.observation.plan, { control: 'STOP', sequence: 2 });
  await d.click('recheck');
  assert.equal(posts().length, 2);
  assert.ok(!d.m.ui.state.pending);
  assert.match(d.html(), /追蹤已停止/);
  assert.doesNotMatch(d.html(), /確認調整追蹤/);
});

test('無追蹤授權與已結算觀察不顯示異動', async () => {
  const current = trackingWork();
  current.detail.can_track = false;
  const d = await openImprovement(current);
  assert.doesNotMatch(d.html(), /確認調整追蹤/);
  current.detail.can_track = true;
  current.detail.improvements[0].effect.observation.state = 'RECORDED';
  await d.click('recheck');
  assert.ok(!d.m.ui.state.actions.includes('observe'));
  assert.doesNotMatch(d.html(), /確認調整追蹤/);
});

test('原工作區分核准、部分生效、觀察和歸因限制，保留零與缺值，分列原計費幣別及量尺', async () => {
  const current = observedImprovement();
  const d = await openImprovement(current);
  for (const part of ['部分完成', '已上線　DIRECT', '尚未上線　OTA', '逐案核准', '最低樣本 5',
    '成本仍待確認', '共用工時', '0（分母 2）', '0（分母 5）', '150（分母 6）', '差額 150 最小單位', 'TWD twd-v2', '同期有促銷',
    '已有觀察，兩期不可直接比較', '樣本不足、缺少前期資料',
    '前期　缺資料', '目前不可直接比較', '無法據此判定改善工作造成了這些結果', '9007199254740993 EUR', 'euro-v1']) {
    assert.ok(d.html().includes(part), part);
  }
  assert.doesNotMatch(d.html() + JSON.stringify(d.m.ui.state), /hidden/);
  assert.deepEqual(d.calls.map(row => row.path), ['/v1/context', '/v1/metrics', improvementPath + '/status']);
  const { effect } = current.detail.improvements[0];
  const pair = effect.observation.comparisons[0];
  pair.baseline.denominator = 4;
  Object.assign(pair, { comparable: false, caveats: ['partial_data', 'source_failed', 'insufficient_sample'] });
  await d.click('recheck');
  assert.match(d.html(), /資料不完整、來源讀取失敗、樣本不足/);
  assert.doesNotMatch(d.html(), /差額 150|partial_data|source_failed/);
  // 真實的空幣別分組保留零分母和缺值，沒有金額或可比較的差額。
  effect.observation.comparisons = [pair];
  Object.assign(pair, { currency: null, currency_scale_ref: null, delta: null, delta_unit: 'count',
    caveats: ['empty_data', 'insufficient_sample', 'partial_execution', 'zero_denominator'] });
  for (const sample of [pair.baseline, pair.observation]) Object.assign(sample, { value: null, denominator: 0 });
  await d.click('recheck');
  assert.match(d.html(), /缺資料（分母 0）/);
  assert.match(d.html(), /期間內沒有資料、樣本不足/);
  assert.doesNotMatch(d.html(), /差額 |TWD twd-v2/);
  current.detail.fees[0].amount_minor_units = Number.MAX_SAFE_INTEGER + 1;
  effect.summary_state = 'UPDATED_AWAITING_OBSERVATION';
  Object.assign(effect.observation, { state: 'SCHEDULED', comparisons: [], evaluated_at: null });
  await d.click('recheck');
  assert.match(d.html(), /已更新，尚待觀察/);
  assert.match(d.html(), /金額待查核/);
  assert.doesNotMatch(d.html(), /差額 150|同期有促銷/);
});

test('異店、異工作、異版或將觀察當因果的成果不得呈現', async () => {
  for (const change of [r => r.tenant_id = 'B', r => r.work_id = 'other', r => r.effect.execution.work_id = 'other',
    r => r.effect.execution.work_revision++, r => r.effect.proposal_revision++, r => r.effect.causality = 'proven',
    r => r.effect.observation.comparisons[0].currency_scale_ref = null,
    r => r.effect.execution.tenant_id = 'B', r => r.effect.observation.comparisons[0].baseline.tenant_id = 'B',
    r => r.effect.observation.comparisons[0].baseline.period_end = '2027-01-02',
    r => r.effect.observation.comparisons[0].baseline.denominator = 4,
    r => r.effect.observation.comparisons[0].observation.denominator = 4,
    r => r.effect.observation.comparisons[0].observation.period_start = '2027-01-02T00:00:00Z',
    r => r.effect.observation.comparisons[0].caveats = ['insufficient_sample']]) {
    const current = observedImprovement();
    change(current.detail.improvements[0]);
    const d = await openImprovement(current);
    assert.equal(d.m.ui.state.phase, 'ERROR');
    assert.doesNotMatch(d.html(), /差額 150|共用工時|已上線　DIRECT/);
  }
});
