// 工作台的必要處理事項與訂位、退款決定。Node 的最小 DOM 替身，不是瀏覽器或實機。
// 不併入 thread_workbench_dom：那一套會在原卡固定版重跑並核對失敗數，固定版沒有這個功能，不算反例。
import test from 'node:test';
import assert from 'node:assert/strict';
import { mount } from '../../clients/full_v1/thread-workbench.mjs';

// 只承認這次畫面真的畫出來的 id、data-act 與 data-item。
function environment() {
  const elements = new Map();
  let clickHandler, html = '';
  const e = id => {
    if (!elements.has(id)) elements.set(id, { id, value: '', focused: false, focus() { this.focused = true; } });
    return elements.get(id);
  };
  Object.defineProperty(e('threadApp'), 'innerHTML', { get: () => html, set(value) { html = value; } });
  return {
    e,
    doc: {
      getElementById: id => id === 'threadApp' || html.includes(` id="${id}"`) ? e(id) : undefined,
      addEventListener(kind, fn) { if (kind === 'click') clickHandler = fn; },
    },
    click(act, item) {
      assert.ok(html.includes(`data-act="${act}"${item ? ` data-item="${item}"` : ''}`), `畫面上沒有 ${act} ${item ?? ''}`);
      return clickHandler({ preventDefault() {}, target: { closest: () => ({ dataset: { act, item } }) } });
    },
  };
}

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
async function openDecisions({ context = TENANT_A, change = {} } = {}) {
  const srv = server({ context });
  const cards = Object.fromEntries(Object.entries(DECISIONS).map(([key, card]) => [key, { ...card, revision: 1,
    payload_hash: key.repeat(32), status: 'PENDING', can_decide: true, selected_option_id: null, decided_by: null, work_status: 'RUNNING',
    amount: '3600', currency: 'TWD', expires_at: '2099-12-20T12:00:00Z', reason: `<原因> ${key}`, evidence_summary: `證據 ${key}`,
    impact: `影響 ${key}`, ...change }]));
  const sent = [];
  srv.addRoute('/v1/decisions', () => json({ view_state: 'READY', items: Object.entries(cards)
    .filter(([, card]) => card.status === 'PENDING').map(([id, card]) => ({ ...card, id })) }));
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
  return { srv, x, m, cards, sent, html: () => x.e('threadApp').innerHTML,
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
