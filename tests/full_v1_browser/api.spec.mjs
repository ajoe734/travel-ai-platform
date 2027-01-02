// 三種瀏覽器載入正式的 clients/full_v1 頁面，/v1 由 api_server.py 轉交正式 Application、ThreadRuntime 與
// PostgreSQL 16。每個案例各有一個主機程序與一組新據點，寫入結果以管理連線直接查表核對。
// 登入由瀏覽器 context 的 Authorization 標頭注入，頁面本身沒有憑證。範圍與替身見
// docs/verification/workbench-browser/README.md。
import { spawn } from 'node:child_process';
import { createHash, randomBytes, randomUUID } from 'node:crypto';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import { expect, test as base } from '@playwright/test';
import { DECISION, ID, Scenario, clientFile, clientFiles, startServer } from './server.mjs';

const HOST = fileURLToPath(new URL('./api_server.py', import.meta.url));
const RUN_FULL_V1 = fileURLToPath(new URL('../../scripts/run_full_v1.py', import.meta.url));
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const PHONE_PORTS = {
  chromium: 18090,
  firefox: 18100,
  webkit: 18110,
  'chromium-touch': 18120,
  'firefox-touch': 18130,
  'webkit-touch': 18140,
};

function phoneDbEnv(extra = {}) {
  const adminUrl = process.env.ENG02_ADMIN_DATABASE_URL;
  if (!adminUrl) throw new Error('只能使用本機的拋棄式 PostgreSQL（缺少 ENG02_ADMIN_DATABASE_URL）');
  const parsed = new URL(adminUrl);
  if (!['localhost', '127.0.0.1'].includes(parsed.hostname)) {
    throw new Error('只能使用本機的拋棄式 PostgreSQL');
  }
  return {
    PATH: process.env.PATH ?? '',
    FV1_PROVIDER_MODE: 'offline',
    FV1_DEV_PORT: parsed.port || '5432',
    ...extra,
  };
}

function phoneAdminPassword() {
  return decodeURIComponent(new URL(process.env.ENG02_ADMIN_DATABASE_URL).password);
}

function phoneCli(args, env) {
  return new Promise(resolve => {
    const child = spawn(process.env.PYTHON ?? 'python3', [RUN_FULL_V1, 'phone-acceptance', ...args], {
      env,
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', chunk => { stdout += chunk; });
    child.stderr.on('data', chunk => { stderr += chunk; });
    child.once('close', code => resolve({ code, stdout: stdout.trim(), stderr: stderr.trim() }));
  });
}

async function startHost(options) {
  const child = spawn(process.env.PYTHON ?? 'python3', [HOST], { stdio: ['pipe', 'pipe', 'pipe'] });
  let log = '';
  child.stderr.on('data', data => { log += data; });
  const exited = new Promise(resolve => child.once('close', resolve));
  const lines = createInterface({ input: child.stdout })[Symbol.asyncIterator]();
  const send = async (op, args = {}) => {
    child.stdin.write(`${JSON.stringify({ op, ...args })}\n`);
    const { value, done } = await lines.next();
    if (done) {
      await exited;
      throw new Error(`測試主機已結束：\n${log}`);
    }
    const { result, error } = JSON.parse(value);
    if (error) throw new Error(`${op}：${error}\n${log}`);
    return result;
  };
  const close = async () => { child.stdin.end(); await exited; return log; };
  try {
    return Object.assign(await send('open', options), { send, close, facts: () => send('facts') });
  } catch (error) {
    await close();
    throw error;
  }
}

function sanitizeTimingError(error) {
  return String(error ?? '')
    .replace(/\x1b\[[0-9;]*m/g, '')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 160);
}

const stepTimers = new WeakMap();

function finalizeStepTimer(testInfo) {
  stepTimers.get(testInfo)?.finalize();
}

function createStepTimer(testInfo) {
  const testStarted = performance.now();
  const completed = [];
  let current = null;
  let firstFailed = null;
  let frozenInFlight = null;
  let frozen = false;
  let frozenDescription = null;
  const isBoundaryStatus = () => testInfo.status === 'timedOut' || testInfo.status === 'interrupted';
  const boundaryNow = () => {
    const now = performance.now();
    if (testInfo.status === 'timedOut' && typeof testInfo.timeout === 'number' && testInfo.timeout > 0) {
      return Math.min(now, testStarted + testInfo.timeout);
    }
    return now;
  };
  const extractBoundaryError = errorsBefore => {
    const added = Array.isArray(testInfo.errors) ? testInfo.errors.slice(errorsBefore) : [];
    const candidate = added.find(e => e?.message || e?.value)
      ?? testInfo.error
      ?? (Array.isArray(testInfo.errors) ? testInfo.errors.at(-1) : null);
    if (candidate) return sanitizeTimingError(candidate.message ?? candidate.value ?? candidate);
    if (testInfo.status === 'timedOut') return 'timedOut';
    if (testInfo.status === 'interrupted') return 'interrupted';
    return 'unfinished';
  };
  const format = () => {
    const parts = completed.map(([name, ms]) => `${name}_ms=${ms}`);
    parts.push(`steps_total_ms=${completed.reduce((sum, [, ms]) => sum + ms, 0)}`);
    if (firstFailed) {
      parts.push(`first_failed_action=${firstFailed.name}`);
      if (firstFailed.inFlightMs != null) parts.push(`in_flight_ms=${firstFailed.inFlightMs}`);
      else parts.push(`first_failed_ms=${firstFailed.ms}`);
      parts.push(`first_failed_error=${firstFailed.error}`);
      if (frozenInFlight) {
        parts.push(`in_flight_action=${frozenInFlight.name}`);
        parts.push(`in_flight_ms=${frozenInFlight.ms}`);
      } else if (current) {
        parts.push(`in_flight_action=${current.name}`);
        parts.push(`in_flight_ms=${Math.max(0, Math.round(performance.now() - current.started))}`);
      }
    } else if (current) {
      parts.push(`first_failed_action=${current.name}`);
      parts.push(`in_flight_ms=${Math.max(0, Math.round(performance.now() - current.started))}`);
    } else {
      parts.push('first_failed_action=none');
    }
    return parts.join(', ');
  };
  const finalize = () => {
    if (frozen) return;
    if (current) {
      const ms = Math.max(0, Math.round(boundaryNow() - current.started));
      const error = extractBoundaryError(current.errorsBefore);
      if (!firstFailed) {
        firstFailed = { name: current.name, inFlightMs: ms, error };
      } else {
        frozenInFlight = { name: current.name, ms };
      }
      current = null;
    } else if (!firstFailed && isBoundaryStatus()) {
      firstFailed = { name: 'after_last_step', ms: 0, error: extractBoundaryError(0) };
    }
    frozen = true;
    frozenDescription = format();
    Object.defineProperty(annotation, 'description', {
      value: frozenDescription,
      enumerable: true,
      writable: true,
      configurable: true,
    });
  };
  const annotation = {
    type: 'timing',
    get description() {
      if (!frozen && isBoundaryStatus()) finalize();
      return frozenDescription ?? format();
    },
  };
  testInfo.annotations.push(annotation);
  const timer = {
    async run(name, fn) {
      if (frozen) return fn();
      if (isBoundaryStatus()) {
        finalize();
        return fn();
      }
      const started = performance.now();
      const errorsBefore = testInfo.errors?.length ?? 0;
      current = { name, started, errorsBefore };
      try {
        const result = await fn();
        if (frozen) return result;
        if (isBoundaryStatus()) {
          finalize();
          return result;
        }
        const ms = Math.max(0, Math.round(performance.now() - started));
        completed.push([name, ms]);
        if ((testInfo.errors?.length ?? 0) > errorsBefore && !firstFailed) {
          firstFailed = {
            name,
            ms,
            error: sanitizeTimingError(testInfo.errors[errorsBefore]?.message ?? 'soft assertion failed'),
          };
        }
        current = null;
        return result;
      } catch (error) {
        if (frozen) throw error;
        if (isBoundaryStatus()) {
          finalize();
          throw error;
        }
        const ms = Math.max(0, Math.round(performance.now() - started));
        if (!firstFailed) {
          const hasSoft = (testInfo.errors?.length ?? 0) > errorsBefore;
          firstFailed = {
            name,
            ms,
            error: sanitizeTimingError(hasSoft ? (testInfo.errors[errorsBefore]?.message ?? error?.message ?? error) : (error?.message ?? error)),
          };
        }
        current = null;
        finalize();
        throw error;
      }
    },
    finalize,
    finish: finalize,
  };
  stepTimers.set(testInfo, timer);
  return timer;
}

const test = base.extend({
  open: async ({}, use, testInfo) => {
    const hosts = [];
    await use(async options => {
      const failCase = process.env.WORKBENCH_TEST_FAIL_CASE;
      if (failCase && testInfo.title.split(' ')[0] === failCase) {
        throw new Error(`負測注入前段失敗：${failCase}`);
      }
      const host = await startHost(options);
      hosts.push(host);
      return host;
    });
    finalizeStepTimer(testInfo);
    for (const host of hosts) {
      // 每個案例結束時的資料庫紀錄留在結果檔，摘要由工作流程列出。
      const { fingerprint, ...facts } = await host.facts();
      if (facts.operations) {
        testInfo.annotations.push({ type: 'database', description: `改善工作 ${facts.works.length}、` +
          `派送 ${facts.submit_calls.length}、查核 ${facts.reconcile_calls.length}、` +
          `計費 ${facts.fees.length}、支援稽核 ${facts.support_audit.join('→')}` });
        await testInfo.attach('operations.json', { body: JSON.stringify(facts, null, 1), contentType: 'application/json' });
        const log = await host.close();
        if (log.trim()) await testInfo.attach('api_server.log', { body: log, contentType: 'text/plain' });
        continue;
      }
      if (facts.merchant_controls) {
        testInfo.annotations.push({ type: 'database', description: `成員 ${facts.members.length}、` +
          `發布 ${JSON.stringify(facts.channel_access)}、核准 ${facts.approvals.length}、` +
          `規則控制 ${facts.rule_controls.length}、通知同意事件 ${facts.notification_events.length}` });
        await testInfo.attach(facts.documents ? 'merchant-documents.json' : 'merchant-controls.json', { body: JSON.stringify(facts, null, 1), contentType: 'application/json' });
        const log = await host.close();
        if (log.trim()) await testInfo.attach('api_server.log', { body: log, contentType: 'text/plain' });
        continue;
      }
      if (facts.decisions) {
        testInfo.annotations.push({ type: 'database', description: `決定 ${facts.decisions.map(d => d.slice(1).join(' ')).join('、')}，` +
          `批准 ${facts.approvals.length}、訂位任務 ${facts.tasks}、退款 ${facts.refunds.join('、') || '零筆'}` });
        await testInfo.attach('decisions.json', { body: JSON.stringify(facts, null, 1), contentType: 'application/json' });
        const log = await host.close();
        if (log.trim()) await testInfo.attach('api_server.log', { body: log, contentType: 'text/plain' });
        continue;
      }
      const [epoch, state] = facts.leases.at(-1), [kind, , revision] = facts.case;
      const claims = facts.lease_events.filter(([event]) => event === 'CLAIM').length;
      testInfo.annotations.push({ type: 'database', description: `epoch ${epoch} ${state}，案件 ${kind} 版次 ${revision}，` +
        `接手 ${claims}、回覆 ${facts.replies.length}、待送 ${facts.queued.length}、轉接 ${facts.transfers.length}` });
      await testInfo.attach('database.json', { body: JSON.stringify(facts, null, 1), contentType: 'application/json' });
      const log = await host.close();
      if (log.trim()) await testInfo.attach('api_server.log', { body: log, contentType: 'text/plain' });
    }
  },
  // 每次登入各用一個瀏覽器 context。sent 記錄瀏覽器送出的 /v1 請求與收到的回應標頭。
  // 依賴 open，讓主機在核對完 trace 之後才結束。
  signIn: async ({ browser, open }, use, testInfo) => {
    const contexts = [], problems = [], pairs = [];
    await use(async (host, token) => {
      const context = await browser.newContext(token ? { extraHTTPHeaders: { Authorization: `Bearer ${token}` } } : {});
      contexts.push(context);
      const page = await context.newPage();
      const sent = [];
      page.on('pageerror', error => problems.push(`pageerror: ${error.message}`));
      page.on('request', request => {
        const url = request.url();
        if (!url.startsWith(host.url + '/') && !url.startsWith(`blob:${host.url}/`)) {
          problems.push(`外部請求: ${url}`);
        }
        const path = new URL(url).pathname;
        if (path.startsWith('/v1/')) {
          sent.push({ request, method: request.method(), path, action: path.split('/').at(-1),
            key: request.headers()['idempotency-key'], body: request.postDataJSON() });
        }
      });
      page.on('response', response => {
        const entry = sent.find(call => call.request === response.request());
        if (entry) Object.assign(entry, { status: response.status(), headers: response.headers(), response });
      });
      pairs.push({ host, sent });
      await page.goto(`${host.url}/thread-workbench.html`);
      const user = { context, page, sent, posts: action => sent.filter(c => c.method === 'POST' && (!action || c.action === action)) };
      return user;
    });
    finalizeStepTimer(testInfo);
    // 瀏覽器收到的每個 /v1 回應都對得上 Application 產生的 trace，沒有其他來源。
    for (const host of new Set(pairs.map(pair => pair.host))) {
      const traces = new Set((await host.send('calls')).map(call => call.trace));
      for (const { sent } of pairs.filter(pair => pair.host === host)) {
        for (const call of sent.filter(c => c.headers)) {
          if (!traces.has(call.headers['x-trace-id'])) problems.push(`不是 Application 的回應: ${call.path}`);
        }
      }
    }
    await Promise.all(contexts.map(context => context.close()));
    expect(problems).toEqual([]);
  },
});

if (typeof test.afterEach === 'function') {
  test.afterEach(({}, testInfo) => {
    finalizeStepTimer(testInfo);
  });
}

const app = page => page.locator('#threadApp');

async function login(page) {
  await page.fill('#login-owner', 'staff');
  await page.click('#login-btn');
}

async function openThread(page, host) {
  await login(page);
  await page.fill('#thread-id-input', host.thread);
  await page.click('#open-thread-btn');
}

// 登入並開啟 Thread，等到排隊中的租約出現。
async function queued({ page }, host) {
  await openThread(page, host);
  await expect(app(page)).toContainText('HUMAN_QUEUED　epoch 3');
}

async function claim({ page }, host) {
  await queued({ page }, host);
  await page.click('#claim-btn');
  await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 4');
}

async function redraw(page, action) {
  const old = await page.locator('#threadApp > *').first().elementHandle();
  await action();
  await expect.poll(() => old.evaluate(el => el.isConnected), { message: '應重繪畫面' }).toBe(false);
}

// 以頁面所在來源直接送出請求，用來核對頁面不提供的操作也由伺服器拒絕。
const post = (page, path, body, key) => page.evaluate(async ([url, payload, idempotency]) => {
  const response = await fetch(url, { method: 'POST', body: JSON.stringify(payload),
    headers: { 'Content-Type': 'application/json', ...(idempotency ? { 'Idempotency-Key': idempotency } : {}) } });
  return { status: response.status, contentType: response.headers.get('content-type'), ...(await response.json()) };
}, [path, body, key]);

const refusal = (status, code) => ({ status, code, contentType: 'application/problem+json' });

async function unchanged(host, before, step) {
  expect((await host.facts()).fingerprint, `${step}不得新增寫入`).toEqual(before.fingerprint);
}

// 受限資料不得留在頁面、欄位或瀏覽器儲存。
async function cleared(page, host, extra = []) {
  const left = await page.evaluate(() => ({ html: document.documentElement.outerHTML, title: document.title, url: location.href,
    fields: [...document.querySelectorAll('input,textarea,select')].map(el => [el.id, el.value]),
    stored: localStorage.length + sessionStorage.length, cookie: document.cookie }));
  const { url, address, south, ...ids } = host;
  for (const value of [...Object.values(ids).filter(v => typeof v === 'string'), ...extra]) {
    expect(JSON.stringify(left).includes(value), `不得留下 ${value}`).toBe(false);
  }
  expect(left.fields).toEqual([['login-owner', '']]);
  expect([left.stored, left.cookie]).toEqual([0, '']);
}

// -- 必要處理事項 -----------------------------------------------------------
// 由正式組裝建立一筆待核准訂位與一筆超出自動上限的退款，登入者是店長。獨立建立為必要清單中的獨立決定案例，由工作流程逐筆核對。

const deciding = { refund: ['decide', 'APPROVE_EXCEPTION'], booking: ['approve', 'approve'] };

async function decisions({ open, signIn }) {
  const host = await open({ kind: 'decisions' });
  const user = await signIn(host, 'dev-merchant');
  await login(user.page);
  await user.page.click('#open-decisions-btn');
  await expect(user.page.locator('#decisions-list li')).toHaveCount(2);
  return { host, user };
}

async function operationsFlow({ open, signIn }, { touch = false, narrowKeyboard = false } = {}) {
  const host = await open({ kind: 'operations' });
  const user = await signIn(host, 'merchant');
  const { page, sent, posts } = user;
  if (narrowKeyboard) await page.setViewportSize({ width: 320, height: 568 });
  if (touch) await watchTouch(page);
  const narrow = touch || narrowKeyboard;
  const press = (u, id, action) => touch ? (action ? tapRapidly(u, id, action) : tap(u.page, id)) : u.page.locator('#' + id).press('Enter');
  const input = async (u, id, value) => {
    await u.page.locator('#' + id).fill('');
    if (touch) await type(u.page, id, value);
    else {
      await u.page.locator('#' + id).focus();
      await u.page.keyboard.insertText(value);
      await expect(u.page.locator('#' + id)).toHaveValue(value);
    }
  };
  const check = async (p, id) => {
    if (touch) await p.tap('#' + id);
    else await p.locator('#' + id).press('Space');
    await expect(p.locator('#' + id)).toBeChecked();
  };
  const verifyWidth = async () => {
    if (narrow) expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  };
  const latestSnapshot = async log => (await log.filter(c => c.path === '/v1/context' && c.status === 200).at(-1).response.json()).store_snapshot;

  // 1. UI-13 經營總覽：四面向、原幣分列、有效匯率換算與期間重讀
  await input(user, 'login-owner', 'merchant');
  await press(user, 'login-btn');
  await expect(page.locator('#open-metrics-btn')).toBeVisible();
  const snap = await latestSnapshot(sent);
  await press(user, 'open-metrics-btn');
  await expect(page.locator('#store-heading')).toHaveText('經營總覽');
  for (const name of ['營收', '獲利', '營運', '顧客']) {
    await expect(page.locator('#threadApp h3').filter({ hasText: new RegExp('^' + name + '\\s') })).toHaveCount(1);
  }
  for (const text of ['5 USD', '10 TWD', '換算合計　160 TWD', '獲利　資料不完整', '最低樣本 8',
    '不能據此判定因果', '已知成本貢獻可能下降', '工作量也可能增加']) {
    await expect(app(page)).toContainText(text);
  }
  expect(await app(page).innerHTML()).not.toContain(host.south);
  await verifyWidth();
  const from = await page.locator('#report-start').inputValue();
  const to = await page.locator('#report-end').inputValue();
  const [period] = await Promise.all([
    page.waitForResponse(r => r.url() === `${host.url}/v1/metrics?start=${from}&end=${to}`),
    press(user, 'report-period-btn'),
  ]);
  expect(period.status()).toBe(200);
  expect(period.request().headers()['x-store-snapshot']).toBe(snap);

  // 2. UI-14 比較與交辦：持續授權（clarify）與商業決定（extend），皆不回傳 nonce
  await input(user, 'goal-clarify', '標示集合處');
  await press(user, 'plan-clarify', 'plan');
  await expect.poll(() => posts('plan').filter(c => c.status).length).toBe(1);
  await expect(app(page)).toContainText('已交辦改善工作');
  const clarifyCall = only(posts('plan'));
  expect(clarifyCall.status).toBe(200);
  expect(clarifyCall.key).toMatch(UUID);
  expect(clarifyCall.request.headers()['x-store-snapshot']).toBe(snap);
  const clarifyReceipt = await clarifyCall.response.json();
  expect(clarifyReceipt).toMatchObject({ mode: 'POLICY_AUTHORIZED', status: 'RUNNING', replayed: false });
  expect(JSON.stringify(clarifyReceipt)).not.toContain('nonce');
  await expect(app(page)).toContainText(clarifyReceipt.work_id);

  await input(user, 'goal-extend', '增加接送點');
  await press(user, 'plan-extend');
  await expect.poll(() => posts('plan').filter(c => c.status).length).toBe(2);
  await expect(app(page)).toContainText('仍待決定，改變商業承諾');
  const planCalls = posts('plan');
  expect(planCalls).toHaveLength(2);
  const extendCall = planCalls[1];
  expect(extendCall.status).toBe(200);
  expect(extendCall.key).toMatch(UUID);
  const extendReceipt = await extendCall.response.json();
  expect(extendReceipt).toMatchObject({ mode: 'REQUIRES_DECISION', status: 'WAITING_DECISION', replayed: false });
  expect(JSON.stringify(extendReceipt)).not.toContain('nonce');
  await verifyWidth();

  // 3. UI-14/15 改善商業決定：開啟 extend 原工作 → request-decision → 核准送出
  await press(user, 'open-work-' + extendReceipt.work_id);
  await expect(app(page)).toContainText('營運改善決定');
  await expect(page.locator('#back-btn')).toHaveText('返回經營總覽');
  await verifyWidth();
  await press(user, 'request-decision-btn');
  await expect(page.locator('#submit-btn')).toBeVisible();
  await check(page, 'decision-option-0');
  await press(user, 'submit-btn', 'submit');
  await expect(app(page)).toContainText('執行中');
  const decisionSubmit = only(posts('submit'));
  expect(decisionSubmit.status).toBe(200);
  expect(decisionSubmit.key).toMatch(UUID);
  expect(decisionSubmit.request.headers()['x-approval-nonce']).toBeTruthy();
  await press(user, 'back-btn');
  await expect(page.locator('#store-heading')).toHaveText('經營總覽');
  await press(user, 'back-btn');
  await expect(page.locator('#open-support-btn')).toBeVisible();
  if (!touch) await expect(page.locator('#open-metrics-btn')).toBeFocused();

  // 4. UI-22 原操作查核：模擬失聯產生 UNKNOWN 任務與大整數原幣計費，核對來源與費用保留不變
  const dispatched = await host.send('dispatch_improvement', {
    work_id: clarifyReceipt.work_id, store_snapshot: snap, lost: true,
  });
  expect(dispatched.status).toBe('UNKNOWN');
  const beforeReconcileFees = (await host.facts()).fees;
  const [queue] = await Promise.all([
    page.waitForResponse(r => r.url() === host.url + '/v1/support'),
    press(user, 'open-support-btn'),
  ]);
  expect(queue.status()).toBe(200);
  await expect(page.locator('#store-heading')).toHaveText('維運與查核');
  await expect(app(page)).toContainText('發布變更　結果未知，先查核原操作');
  await verifyWidth();
  const [detailResp] = await Promise.all([
    page.waitForResponse(r => r.url() === `${host.url}/v1/support?task_id=${dispatched.task_id}`),
    press(user, 'trace-' + dispatched.task_id),
  ]);
  expect(detailResp.status()).toBe(200);
  await expect(app(page)).toContainText(`原來源帳號　${host.account}　環境　模擬環境`);
  await expect(app(page)).toContainText('WORK_COMPLETED　9007199254740993 TWD（最小單位）　iso4217-TWD');
  await expect(app(page)).toContainText('第 1 次　送出');
  await expect(page.locator('[data-act="resend"]')).toHaveCount(0);
  await verifyWidth();

  await press(user, 'reconcile-' + dispatched.task_id, 'reconcile');
  await expect.poll(() => posts('reconcile').filter(c => c.status).length).toBe(1);
  await expect(app(page)).toContainText('已查回原操作');
  const recCall = only(posts('reconcile'));
  expect(recCall.status).toBe(200);
  expect(recCall.key).toMatch(UUID);
  expect(recCall.body).toEqual({ task_id: dispatched.task_id, expected_revision: dispatched.revision });
  await expect(app(page)).toContainText('已受理，等待外部處理');
  await expect(app(page)).toContainText('第 2 次　查回');
  await expect(app(page)).toContainText(`原來源帳號　${host.account}　環境　模擬環境`);
  await expect(app(page)).toContainText('WORK_COMPLETED　9007199254740993 TWD（最小單位）　iso4217-TWD');
  await expect(page.locator('[data-act="reconcile"], [data-act="resend"]')).toHaveCount(0);
  await verifyWidth();
  expect((await host.facts()).fees).toEqual(beforeReconcileFees);

  // 5. UI-15 同一 Work 查成果與調整觀察（EXTEND → STOP）
  await press(user, 'open-work-' + clarifyReceipt.work_id);
  await expect(page.locator('#work-heading')).toBeVisible();
  await expect(page.locator('#back-btn')).toHaveText('返回操作查核');
  await expect(app(page)).toContainText('WORK_COMPLETED　9007199254740993 TWD（最小單位）　iso4217-TWD');
  await expect(app(page)).toContainText('尚未開始觀察');
  await verifyWidth();
  const proposalId = clarifyReceipt.proposal_id;
  await page.selectOption('#observe-action-' + proposalId, 'EXTEND');
  await page.fill('#observe-end-' + proposalId, host.extend_end);
  await press(user, 'observe-' + proposalId, 'observe');
  await expect(app(page)).toContainText('兩期天數不同，無法直接比較');
  await page.selectOption('#observe-action-' + proposalId, 'STOP');
  await press(user, 'observe-' + proposalId);
  await expect(app(page)).toContainText('已停止追蹤');
  await expect(app(page)).toContainText('追蹤已停止，已生效的渠道變更與原交易仍保留');
  const observeCalls = posts('observe');
  expect(observeCalls.map(c => [c.status, c.body.sequence, c.body.control])).toEqual([
    [200, 0, 'EXTEND'], [200, 1, 'STOP'],
  ]);
  expect(observeCalls.every(c => UUID.test(c.key) && c.body.work_id === clarifyReceipt.work_id)).toBe(true);
  await verifyWidth();

  // 6. UI-22 單次支援票（SUPPORT）
  const supportUser = await signIn(host, 'support');
  if (narrowKeyboard) await supportUser.page.setViewportSize({ width: 320, height: 568 });
  if (touch) await watchTouch(supportUser.page);
  await input(supportUser, 'login-owner', 'support');
  await press(supportUser, 'login-btn');
  await input(supportUser, 'approval-id', host.support_approval);
  await press(supportUser, 'inspect-btn', 'inspect');
  await expect.poll(() => supportUser.posts('inspect').filter(c => c.status).length).toBe(1);
  await expect(app(supportUser.page)).toContainText('查閱已結束。渠道 OTA');
  await expect(app(supportUser.page)).not.toContainText('尚無查核紀錄');
  const inspectCall = only(supportUser.posts('inspect'));
  expect(inspectCall.status).toBe(200);
  const inspectReceipt = await inspectCall.response.json();
  expect(inspectReceipt.checked_at).not.toBeNull();
  expect(inspectReceipt).toEqual({ channel: 'OTA', checked_at: host.checked_at });
  const checkedTime = supportUser.page.locator('#threadApp p[role="status"] time');
  await expect(checkedTime).toHaveAttribute('datetime', host.checked_at);
  const expectedTimeText = await supportUser.page.evaluate(
    value => new Date(value).toLocaleString('zh-TW', {
      year: 'numeric', month: 'numeric', day: 'numeric',
      hour: '2-digit', minute: '2-digit', hour12: false, timeZoneName: 'short',
    }),
    host.checked_at,
  );
  await expect(checkedTime).toHaveText(expectedTimeText);
  expect(await app(supportUser.page).innerHTML()).not.toContain(host.support_approval);
  if (narrow) expect(await supportUser.page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  expect(supportUser.sent.map(c => [c.method, c.path, c.status])).toEqual([
    ['GET', '/v1/context', 200], ['POST', '/v1/support/inspect', 200],
  ]);

  // 7. PostgreSQL 16 事實核對：原操作只派送一次、查核同鍵、費用不變、支援稽核完整
  const facts = await host.facts();
  expect(facts.submit_calls).toEqual([[host.tenant, dispatched.business_key]]);
  expect(facts.reconcile_calls).toEqual([[host.tenant, dispatched.business_key]]);
  expect(facts.attempts.filter(r => r[0] === dispatched.task_id).map(r => r[2])).toEqual(['DISPATCH', 'RECONCILE']);
  expect(facts.fees).toEqual(beforeReconcileFees);
  expect(facts.fees.filter(r => r[0] === dispatched.fee_id)).toEqual([
    [dispatched.fee_id, 'WORK_COMPLETED', '9007199254740993', 'TWD', 'iso4217-TWD'],
  ]);
  expect(facts.support_audit).toEqual(['AUTHORIZE', 'ENTER', 'INSPECT', 'EXIT']);
}

async function openDecision({ page }, host, kind) {
  await page.click(`#open-decision-${host[kind]}`);
  await expect(page.locator('#choose-btn')).toBeVisible();
}

// 目前這筆決定在資料庫的狀態與選項，以及批准筆數。
async function decisionFacts(host, kind) {
  const { decisions: rows, approvals } = await host.facts();
  const [id, , status, option] = rows.filter(([, type]) => type === { booking: 'BOOKING_APPROVAL', refund: 'AFTERCARE_EXCEPTION' }[kind]).at(-1);
  return { status, option, approvals: approvals.filter(decision => decision === id).length };
}

// 依畫面上的說明選擇，不依位置。
const optionFor = (page, text) => page.locator('label.choice', { hasText: text });

const undecided = { status: 'PENDING', option: null, approvals: 0 };

// 畫面內容與正式 API 回應逐項相同，批准送出的就是這個版本。
async function submitted({ page, sent, posts }, host, kind) {
  const [action, option] = deciding[kind];
  const command = only(posts(action));
  const card = await sent.filter(c => c.action === 'challenge' && c.path.includes(host[kind])).at(0).response.json();
  expect(command.path).toBe(`/v1/${kind}s/${host[kind]}/${action}`);
  expect(command.key).toMatch(UUID);
  expect(command.body).toEqual({ id: card.id, revision: card.revision, payload_hash: card.payload_hash, option });
  expect(await decisionFacts(host, kind)).toEqual({ status: 'APPROVED', option, approvals: 1 });
  for (const value of [card.reason, card.evidence_summary, card.impact, `${card.amount} ${card.currency}`, card.payload_hash]) {
    await expect(app(page)).toContainText(value);
  }
  if (kind === 'refund') {
    expect(Number(card.discretionary)).toBeLessThan(Number(card.amount));
    await expect(page.locator('#threadApp dt:text-is("需裁量額") + dd')).toHaveText(`${card.discretionary} ${card.currency}（最小單位）`);
  }
  return command;
}

// 開啟後商家決策換成內容相同的第二版。舊畫面送不出去，重新開啟後照常核准，只成立一筆批准與一筆任務。
async function approveSecondVersion({ page, posts }, host, press) {
  await press(`open-decision-${host.booking}`);
  await expect(app(page)).toContainText('內容版本 1');
  await press('decision-option-0');
  const [decision] = (await host.facts()).decisions.filter(([, type]) => type === 'BOOKING_APPROVAL').at(-1);
  await host.send('renew', { decision });
  const before = await host.facts();
  await press('choose-btn');
  await expect(page.locator('#decision-notice')).toContainText('這次決定沒有成立');
  await expect(app(page)).toContainText('內容版本 2');
  expect(await host.facts()).toEqual(before);
  await press('back-btn');
  await press(`open-decision-${host.booking}`);
  await expect(page.locator('#decision-status')).toContainText('等待決定');
  await expect(app(page)).toContainText('內容版本 2');
  await press('decision-option-0');
  await press('choose-btn');
  await expect(page.locator('#decision-status')).toContainText('已同意');
  expect(posts('approve').map(c => [c.status, c.body.id, c.body.revision, c.body.option]))
    .toEqual([[409, decision, 1, 'approve'], [200, decision, 2, 'approve']]);
  expect(await decisionFacts(host, 'booking')).toEqual({ status: 'APPROVED', option: 'approve', approvals: 1 });
  const after = await host.facts();
  expect([after.approvals.length, after.tasks]).toEqual([before.approvals.length + 1, before.tasks + 1]);
}

const kinds = facts => facts.lease_events.map(([kind]) => kind);
const only = list => { expect(list).toHaveLength(1); return list[0]; };

// 沿用同一位員工的正式工作台與既有營運案件。草稿階段只有讀取，不應送出任何文字。
async function reviewProposalDraft({ page, sent, posts }, touch, host) {
  const start = sent.length;
  const press = id => touch ? tap(page, id) : page.locator('#' + id).press('Enter');
  const intent = '只調整集合說明，原價格與接送條件待查。';
  await press('open-works-btn');
  await press('open-proposal-btn');
  await expect(page.locator('#proposal-heading')).toBeFocused();
  if (touch) await type(page, 'proposal-intent', intent);
  else {
    await page.keyboard.press('Tab');
    await expect(page.locator('#proposal-intent')).toBeFocused();
    await page.keyboard.insertText(intent);
  }
  await expect(page.locator('#proposal-next')).toContainText(/案件.*發布內容.*金額/);
  await press('back-btn');
  await expect(page.locator('#open-proposal-btn')).toBeFocused();
  await press('open-proposal-btn');
  await expect(page.locator('#proposal-intent')).toHaveValue(intent);
  await expect(page.locator('#proposal-merchant')).toHaveValue('');
  await expect(page.locator('#proposal-amount')).toHaveValue('');
  expect(sent.slice(start).every(call => call.method === 'GET' && !decodeURIComponent(call.request.url()).includes(intent))).toBe(true);
  expect(await page.evaluate(() => localStorage.length + sessionStorage.length)).toBe(0);
  if (touch) {
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
    await press('back-btn');
    await press('open-work-' + host.work);
    await expect(page.locator('#work-heading')).toBeFocused();
    expect(sent.at(-1).path).toBe(`/v1/workbench/works/${host.work}/status`);
    await press('open-thread-' + host.thread);
    await expect(page.locator('#thread-heading')).toContainText(host.thread);
    expect(sent.at(-1).path).toBe(`/v1/threads/${host.thread}/timeline`);
    await press('back-btn');
    await expect(page.locator('#open-thread-' + host.thread)).toBeFocused();
    await press('open-notifications-btn');
    await expect(page.locator('#notifications-heading')).toBeFocused();
    expect(sent.at(-1).path).toBe(`/v1/works/${host.work}/notifications`);
    expect(sent.at(-1).status).toBe(200);
    await expect(app(page)).toContainText('此工作目前沒有通知');
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
    await press('back-btn');
    await expect(page.locator('#open-notifications-btn')).toBeFocused();
    await press('back-btn');
    await expect(page.locator('#open-work-' + host.work)).toBeFocused();
    expect(sent.slice(start).every(call => call.method === 'GET')).toBe(true);
    return;
  }
  const content = '午後茶席請提早十分鐘到正門集合。';
  const id = await page.locator('#proposal-case option').filter({ hasText: '服務改版需求' }).getAttribute('value');
  await page.selectOption('#proposal-case', id);
  for (const [key, value] of Object.entries({
    due: '2099-01-01T12:00', name: '午後茶席', merchant: content, amount: '68000', currency: 'TWD', scale: 'twd-v1',
    duration: '60', capacity: '4', times: '平日 14:00', note: '中文導覽',
  })) await page.fill('#proposal-' + key, value);
  await page.locator('#proposal-WEB').press('Space');
  await expect(page.locator('#proposal-scope')).toContainText(/服務改版需求.*午後茶席.*WEB/);
  await expect(page.locator('#proposal-next')).toContainText(/建立工作.*素材.*核准/);
  await press('propose-btn');
  await expect(page.locator('#work-heading')).toBeFocused();
  await expect(app(page)).toContainText('補齊發布素材');
  const request = only(posts('works'));
  expect(request.status).toBe(201);
  expect(request.body).toMatchObject({ case_id: id, merchant_text: content, fields: { content, channels: ['WEB'] } });
  expect(JSON.stringify(request.body)).not.toContain(intent);
  const work = await request.response.json();
  expect(work.status).toBe('WAITING_INPUT');
  expect(sent.at(-1).path).toBe(`/v1/workbench/works/${work.id}/status`);
  await press('back-btn');
  await expect(page.locator('#open-proposal-btn')).toBeFocused();
  await page.fill('#work-query', '午後茶席');
  await page.selectOption('#work-status', 'WAITING_INPUT');
  await page.selectOption('#work-type', 'SERVICE_REVISION');
  await press('search-works-btn');
  await expect(page.locator('#works-heading')).toBeFocused();
  const search = sent.at(-1);
  expect([search.method, search.path, search.status]).toEqual(['GET', '/v1/search', 200]);
  expect(Object.fromEntries(new URL(search.request.url()).searchParams)).toEqual({
    q: '午後茶席', status: 'WAITING_INPUT', work_type: 'SERVICE_REVISION',
  });
  expect((await search.response.json()).items.map(item => item.work_id)).toEqual([work.id]);
  await press('open-work-' + work.id);
  await expect(page.locator('#work-heading')).toBeFocused();
  expect(sent.at(-1).path).toBe(`/v1/workbench/works/${work.id}/status`);
  await press('open-notifications-btn');
  await expect(page.locator('#notifications-heading')).toBeFocused();
  expect(sent.at(-1).path).toBe(`/v1/works/${work.id}/notifications`);
  expect(await sent.at(-1).response.json()).toEqual({ work_id: work.id, items: [] });
  await press('back-btn');
  await expect(page.locator('#open-notifications-btn')).toBeFocused();
  await press('back-btn');
  await expect(page.locator('#open-work-' + work.id)).toBeFocused();
  await expect(page.locator('#work-query')).toHaveValue('午後茶席');
  await expect(page.locator('#work-status')).toHaveValue('WAITING_INPUT');
  await expect(page.locator('#work-type')).toHaveValue('SERVICE_REVISION');
  expect(posts('works')).toHaveLength(1);
  await press('open-proposal-btn');
  await expect(page.locator('#proposal-intent')).toHaveValue('');
}

// 兩個登入共用一個受管應用，供應與收款由原 worker 在測試主機重建後查核。
async function travelerBooking({ open, signIn }, touch) {
  const host = await open({ kind: 'journey' });
  const guest = await signIn(host, 'traveler');
  const manager = await signIn(host, 'merchant');
  const { page, posts } = guest;
  const input = (p, id, value) => touch ? type(p, id, value) : p.fill('#' + id, value);
  const press = (user, id, action) => touch ?
    (action ? tapRapidly(user, id, action) : tap(user.page, id)) : user.page.locator('#' + id).press('Enter');
  const check = async (p, id) => {
    if (touch) await p.tap('#' + id);
    else await p.locator('#' + id).press('Space');
    await expect(p.locator('#' + id)).toBeChecked();
  };
  const returnManagerHome = async () => {
    for (let i = 0; i < 3; i++) {
      if (await manager.page.locator('#open-decisions-btn').isVisible()) return;
      await press(manager, 'back-btn');
    }
    await expect(manager.page.locator('#open-decisions-btn')).toBeVisible();
  };
  // 單一旅客身分：驗身前不可讀單 -> 錯碼仍 403 -> 正碼於交易內建立連結並讀回後，同一旅客不換人直接進入行程。
  if (touch) await watchTouch(page);
  await input(page, 'login-owner', 'guest');
  await press(guest, 'login-btn');
  await expect(page.locator('#traveler-verify-card')).toBeVisible();
  await expect(page.locator('#traveler-work-id')).toHaveCount(0);
  expect(await page.evaluate(async w => (await fetch(`/v1/traveler/works/${w}`)).status, host.booking)).toBe(403);
  await input(page, 'verify-challenge-id', host.challenge);
  await input(page, 'verify-code', '987654');
  await press(guest, 'verify-traveler-btn', 'verify');
  await expect(app(page)).toContainText('驗證碼不符');
  expect(await page.evaluate(async w => (await fetch(`/v1/traveler/works/${w}`)).status, host.booking)).toBe(403);
  await input(page, 'verify-challenge-id', host.challenge);
  await input(page, 'verify-code', '654321');
  await press(guest, 'verify-traveler-btn', 'verify');
  await expect(app(page)).toContainText('身分驗證完成');
  await expect(page.locator('#traveler-work-id')).toHaveValue(host.booking);

  if (touch) await watchTouch(manager.page);
  await input(manager.page, 'login-owner', 'staff');
  await press(manager, 'login-btn');
  await press(guest, 'open-traveler-work-btn');
  await expect(app(page)).toContainText('溪谷旅行');
  await expect(app(page)).toContainText('8402 EUR');
  await expect(app(page)).toContainText(host.order);
  await expect(app(page)).toContainText('語音（已斷線） → 網站文字（進行中）');
  await expect(page.locator('#open-decisions-btn, #claim-btn, #payment-handoff-btn')).toHaveCount(0);
  if (touch) expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);

  // 旅客對話互動：詢問（中斷後自動查核不重送）、更正、受管補件（BOOKING_DOCUMENT internal + EvidenceLink）、文字語音接續與本人正文授權查閱。
  await input(page, 'traveler-ask-message', '請問可加購機場接送嗎？');
  await host.send('cut', { action: 'ask' });
  await press(guest, 'traveler-ask-btn', 'ask');
  await expect.poll(() => posts('ask').length).toBe(1);
  const asked = only(posts('ask'));
  expect(asked.key).toMatch(UUID);
  await expect(page.locator(`[data-traveler-event-id="${asked.key}"]`)).toBeVisible();
  await input(page, 'traveler-correct-text', '改成 3 人入住');
  await press(guest, 'traveler-correct-btn', 'correct');
  await expect.poll(() => posts('correct').length).toBe(1);
  const corrected = only(posts('correct'));
  expect(corrected.key).toMatch(UUID);
  await expect(page.locator(`[data-traveler-event-id="${corrected.key}"]`)).toBeVisible();
  await page.selectOption('#traveler-attach-id', host.attachment_booking);
  await input(page, 'traveler-attach-note', '補充說明');
  await press(guest, 'traveler-attach-btn', 'attach');
  await expect.poll(() => posts('attach').length).toBe(1);
  const attached = only(posts('attach'));
  expect(attached.body).toEqual({
    attachment_id: host.attachment_booking, purpose: 'BOOKING_DOCUMENT', note: '補充說明',
  });
  await expect(page.locator(`[data-traveler-event-id="${attached.key}"]`)).toHaveCount(0);
  await expect(page.locator(`[data-traveler-receipt-id="${attached.key}"]`)).toBeVisible();
  await input(page, 'traveler-resume-ref', 'voice-prev');
  await input(page, 'traveler-resume-message', '接續通話確認日期');
  await press(guest, 'traveler-resume-btn', 'resume');
  await expect.poll(() => posts('resume').length).toBe(1);
  const resumed = only(posts('resume'));
  expect(resumed.key).toMatch(UUID);
  await expect(page.locator(`[data-traveler-event-id="${resumed.key}"]`)).toBeVisible();
  expect(await host.facts()).toMatchObject({
    inbound_messages: 5, retained_texts: 4,
    attachment_evidence: [['internal', 1, 'BOOKING_DOCUMENT']],
  });
  await host.send('authorize_traveler_event', { event_id: asked.key, text: '請問可加購機場接送嗎？' });
  await redraw(page, () => press(guest, 'recheck-btn'));
  await press(guest, `traveler-open-text-${asked.key}`);
  await expect(page.locator(`#traveler-event-content-${asked.key}`)).toContainText('請問可加購機場接送嗎？');
  await host.send('revoke_traveler_event', { event_id: asked.key });
  await expect(page.locator(`#traveler-event-content-${asked.key}`)).not.toContainText('請問可加購機場接送嗎？', { timeout: 10000 });

  await press(guest, 'human-btn', 'human');
  await expect(app(page)).toContainText('已要求真人，等待接手');
  await expect(app(page)).not.toContainText('真人已接手');
  expect(only(posts('human')).body).toEqual({ expected_epoch: 1 });
  expect(await host.facts()).toMatchObject({ leases: [[1, 'AI_ACTIVE'], [2, 'HUMAN_REQUESTED']],
    decisions: [], tasks: 0, payments: [] });

  await press(guest, 'review-booking-btn');
  await check(page, 'consent-confirmed');
  await press(guest, 'accept-btn', 'confirm');
  await expect(app(page)).toContainText('已記錄本人同意');
  const confirmed = only(posts('confirm'));
  expect(confirmed.path).toBe(`/v1/bookings/${host.booking}/confirm`);
  expect(confirmed.body.option).toBe('accept');
  expect(confirmed.key).toMatch(UUID);
  expect(await decisionFacts(host, 'booking')).toEqual(undecided);
  await press(manager, 'open-decisions-btn');
  await press(manager, 'open-decision-' + host.booking);
  await check(manager.page, 'decision-option-0');
  await press(manager, 'choose-btn', 'approve');
  await expect(manager.page.locator('#decision-status')).toContainText('已同意');
  await submitted(manager, host, 'booking');
  expect(await host.facts()).toMatchObject({ tasks: 1, payments: [] });

  const attempts = await host.send('dispatch_booking');
  expect(attempts).toEqual([['submit', expect.any(String)], ['lookup', attempts[0][1]]]);
  await redraw(page, () => press(guest, 'recheck-btn'));
  await press(guest, 'review-booking-btn');
  await press(guest, 'payment-handoff-btn', 'payment-handoff');
  await expect(app(page)).toContainText('已交接付款，尚待查核');
  await press(guest, 'payment-return-btn', 'payment-return');
  await expect(app(page)).toContainText('結果未知');
  await expect(app(page)).not.toContainText('已確認收款');
  expect(only(posts('payment-handoff')).body).toEqual({});
  expect(only(posts('payment-return')).body).toEqual({});
  const checks = [['payment.handoff', null], ['payment.checked', 'UNKNOWN']];
  expect(await host.facts()).toMatchObject({ order: ['CONFIRMED', 'UNKNOWN'], checks });
  await host.send('settle_payment');
  await press(guest, 'recheck-btn');
  await expect(app(page)).toContainText('已確認收款');
  await expect(app(page)).toContainText(host.order);
  await expect(app(page)).toContainText('金額有出入');
  await expect(app(page)).toContainText('客訴進度　查核中');
  const checking = only((await host.facts()).complaints);
  expect(checking).toEqual([expect.stringMatching(UUID), 'CHECKING', 2]);
  await expect(page.locator('#human-btn, #payment-handoff-btn')).toHaveCount(0);
  expect(await host.facts()).toMatchObject({ tasks: 1, order: ['CONFIRMED', 'CAPTURED'],
    payments: [['8402', 'EUR', '0']], checks: [...checks, ['payment.checked', 'CAPTURED']] });

  // 退款試算由正式 WSGI 端點建立（FV1-UI-MERCHANT 詢價／退款按鈕不在本卡範圍）。
  host.refund = await host.send('refund_trial');
  await returnManagerHome();
  await redraw(page, () => press(guest, 'recheck-btn'));
  await expect(page.locator('#review-refund-btn')).toHaveCount(0);
  await press(manager, 'open-decisions-btn');
  await press(manager, 'open-decision-' + host.refund);
  await check(manager.page, 'decision-option-0');
  await press(manager, 'choose-btn', 'decide');
  await expect(manager.page.locator('#decision-status')).toContainText('已同意');
  await submitted(manager, host, 'refund');
  expect(await host.facts()).toMatchObject({ consents: [], refunds: [] });

  await press(guest, 'recheck-btn');
  await press(guest, 'review-refund-btn');
  await expect(page.locator('#accept-btn')).toBeVisible();
  await expect(app(page)).toContainText('原付款途徑全額退款');
  await expect(app(page)).toContainText(host.order);
  await expect(app(page)).toContainText('8402 EUR');
  const trial = await only(posts('challenge').filter(c => c.path === `/v1/refunds/${host.refund}/challenge`)).response.json();
  expect(trial).toMatchObject({ id: host.refund, order_id: host.order, amount: 8402, route: 'original', fee: 0,
    currency: 'EUR', currency_scale_ref: 'iso4217-EUR', consent_status: 'PENDING' });
  await check(page, 'consent-confirmed');
  // 伺服器已記錄同意，刻意截斷回應。頁面須從本人原行程查回，不能再簽一次。
  await host.send('cut', { action: 'confirm' });
  await press(guest, 'accept-btn', 'confirm');
  await expect(app(page)).toContainText('已同意退款');
  await expect(app(page)).not.toContainText('已確認原路退回');
  await expect(page.locator('#review-refund-btn, #accept-btn')).toHaveCount(0);
  const choice = only(posts('confirm').filter(c => c.path === `/v1/refunds/${host.refund}/confirm`));
  expect(choice.key).toMatch(UUID);
  expect(choice.body).toEqual({ id: trial.id, revision: trial.revision, payload_hash: trial.payload_hash, option: 'accept' });
  expect(await host.facts()).toMatchObject({ consents: [[host.refund, trial.payload_hash]], refunds: [] });

  const sent = only(await host.send('dispatch_refund'));
  expect(sent).toEqual(['submit', expect.any(String)]);
  await press(guest, 'recheck-btn');
  await expect(app(page)).toContainText('結果未知，請先查核');
  expect(await host.facts()).toMatchObject({ refunds: ['UNKNOWN'] });
  expect(await host.send('finish_refund')).toEqual([sent, ['lookup', sent[1]]]);
  await press(guest, 'recheck-btn');
  await expect(app(page)).toContainText('已確認原路退回');
  await expect(app(page)).toContainText('退款通知　尚未派送');
  await host.send('deliver_refund');
  await press(guest, 'recheck-btn');
  await expect(app(page)).toContainText('退款通知　已送達');
  await expect(app(page)).toContainText('客訴進度　查核中');
  expect(await host.facts()).toMatchObject({ consents: [[host.refund, trial.payload_hash]], refunds: ['SUCCEEDED'],
    payments: [['8402', 'EUR', '8402']], complaints: [checking] });

  // 即使原路退款已送達，仍須從原工作處理爭議。只有店長能對核對完的項目結案。
  await returnManagerHome();
  await press(manager, 'open-works-btn');
  await press(manager, 'open-work-' + host.booking);
  await expect(app(manager.page)).toContainText('金額有出入');
  await input(manager.page, 'follow-items', '核對匯差');
  await check(manager.page, 'wait-for-customer');
  await press(manager, 'follow-up-btn', 'complain');
  await expect(app(manager.page)).toContainText('客訴進度　等待旅客回覆');
  await check(manager.page, 'cleared-0');
  await input(manager.page, 'resolution-reason', '已逐筆說明匯差');
  await check(manager.page, 'resolve-confirm');
  await press(manager, 'resolve-btn', 'complain');
  await expect(app(manager.page)).toContainText('客訴進度　已解決');
  const complaint = { complaint_id: checking[0], order_id: host.order };
  const updates = manager.posts('complain');
  expect(updates.map(c => c.body)).toMatchObject([
    { ...complaint, operation: 'FOLLOW_UP', expected_revision: 2, unresolved_items: ['核對匯差'], waiting_for_customer: true },
    { ...complaint, operation: 'RESOLVE', expected_revision: 3, resolution_reason: '已逐筆說明匯差', cleared_items: ['核對匯差'] },
  ]);

  await press(guest, 'recheck-btn');
  await expect(app(page)).toContainText('已逐筆說明匯差');
  await input(page, 'reopen-reason', '另有扣款');
  await input(page, 'reopen-evidence', '第二筆明細');
  await input(page, 'reopen-pending', '重複請款');
  await host.send('cut', { action: 'complain' });
  await press(guest, 'reopen-btn', 'complain');
  await expect(app(page)).toContainText('客訴進度　已重開');
  await expect(app(page)).toContainText('前次結案理由');
  await expect(app(page)).not.toContainText(/第二筆明細|private-proof/);
  const reopened = only(posts('complain'));
  expect(reopened.body).toMatchObject({ operation: 'REOPEN', complaint_id: checking[0], expected_revision: 4,
    reason: '另有扣款', evidence: '第二筆明細', unresolved_items: ['重複請款'] });
  for (const c of [...updates, reopened]) {
    expect(c.path).toBe(`/v1/journeys/${host.booking}/complain`);
    expect(c.key).toMatch(UUID);
  }
  expect(new Set([...updates, reopened].map(c => c.key)).size).toBe(3);
  expect(await host.facts()).toMatchObject({ complaints: [[checking[0], 'REOPENED', 5]], refunds: ['SUCCEEDED'],
    complaint_events: [[1, 'Complaint.OPEN'], [2, 'Complaint.CHECKING'], [3, 'Complaint.WAITING_CUSTOMER'],
      [4, 'Complaint.RESOLVED'], [5, 'Complaint.REOPENED']] });
  expect(posts('confirm')).toHaveLength(2); // 一次訂位，一次原路退款
  const download = page.waitForEvent('download');
  await press(guest, 'save-traveler-btn');
  const stream = await (await download).createReadStream();
  const chunks = [];
  for await (const chunk of stream) chunks.push(chunk);
  const copy = Buffer.concat(chunks).toString('utf8');
  for (const line of [host.order, '8402 EUR', '已確認收款', '已確認原路退回', '已送達']) expect(copy).toContain(line);
  expect(copy).not.toMatch(/payment-link|approved\/checkout|nonce|payload_hash|金額有出入|第二筆明細|另有扣款|重複請款|護照資料頁|補充說明/);
  // 撤銷身分連結後，同一旅客重新查核即遭 403 拒絕並清除畫面私密資料。
  await host.send('revoke_traveler_identity');
  await press(guest, 'recheck-btn');
  await expect(page.locator('#login-owner')).toBeVisible();
  await cleared(page, host, ['溪谷旅行']);
}

test('SRC-01 正式頁面、正式 Application 與非管理員資料庫連線', async ({ browser, open, signIn }, testInfo) => {
  const host = await open({ media: true });
  const { page, sent } = await signIn(host);
  expect(host.address).toBe('127.0.0.1');
  expect(await host.send('database')).toEqual({ login: 'eng02_test_app_user', role: 'app_role', member: true,
    privileged: false, version: 16 });
  for (const name of clientFiles) {
    const served = await page.evaluate(async path => (await fetch(path)).text(), `/${name}`);
    const sha256 = data => createHash('sha256').update(data).digest('hex');
    expect(sha256(served), name).toBe(sha256(clientFile(name)));
    testInfo.annotations.push({ type: 'sha256', description: `${name} ${sha256(served)}` });
  }
  expect(browser.browserType().name()).toBe(testInfo.project.name);
  testInfo.annotations.push({ type: 'browser', description: `${browser.browserType().name()} ${browser.version()}` });
  // 沒有注入登入時，頁面自己沒有任何憑證，正式 API 回 401。
  await login(page);
  await expect(app(page)).toContainText('登入逾時');
  const context = only(sent);
  expect([context.status, context.headers['content-type']]).toEqual([401, 'application/problem+json']);
  expect((await context.request.allHeaders()).authorization).toBeUndefined();

  // 同一工作台與資料庫，登入後逐次核對可見事件及原始內容。播放時撤銷聲音不影響文字。
  const staff = await signIn(host, 'staff');
  const desk = staff.page;
  await openThread(desk, { thread: host.media_thread });
  const event = desk.locator(`li[data-event-id="${host.media_event}"]`);
  const text = '我改成星期五出發，保留 <原單>。';
  await expect(event).toBeVisible();
  await expect(event).not.toContainText(text);
  await event.getByRole('button', { name: '查看逐字稿' }).press('Enter');
  await expect(event).toContainText(text);
  await event.getByRole('button', { name: '載入錄音' }).press('Enter');
  const player = event.locator('audio');
  await expect(player).toBeVisible();
  await player.evaluate(element => { element.muted = true; element.loop = true; return element.play(); });
  await expect.poll(() => player.evaluate(element => element.currentTime)).toBeGreaterThan(0);
  expect(await player.evaluate(element => element.duration)).toBeCloseTo(1, 1);
  await host.send('revoke_content', { kind: 'AUDIO' });
  await expect(player).toBeHidden({ timeout: 10000 });
  expect(await player.evaluate(element => element.paused && !element.getAttribute('src'))).toBe(true);
  await expect(event).toContainText(text);
  await host.send('revoke_content', { kind: 'TEXT' });
  await expect(event).not.toContainText(text, { timeout: 10000 });
  expect(staff.sent.filter(c => c.path.includes('/content/') && c.method === 'GET').map(c => c.status))
    .toEqual([200, 200]);
  await desk.click('#logout-btn');
  await cleared(desk, host, [text]);
});

test('FLOW-01 接手、回覆、轉接查核、交還與鍵盤交代草稿，逐步核對資料庫', async ({ open, signIn }, testInfo) => {
  const timer = createStepTimer(testInfo);
  try {
    const host = await timer.run('db_init', () => open());
    const user = await timer.run('sign_in', () => signIn(host, 'staff'));
    const { page, posts } = user;
    const waiting = [[1, 'AI_ACTIVE', host.ai], [2, 'HUMAN_REQUESTED', host.ai], [3, 'HUMAN_QUEUED', host.ai]];
    let facts, reply;

    await timer.run('login_thread', async () => {
      await queued(user, host);
      await expect(page.locator(`li[data-event-id="${host.inbound}"]`)).toBeVisible();
      facts = await host.facts();
      expect(facts).toMatchObject({ leases: waiting, case: ['AI_AGENT', host.ai, 0], ownership: [], work_events: [],
        replies: [], reply_outbox: [], queued: [], transfers: [] });
    });

    await timer.run('claim', async () => {
      await page.fill('#take-over-reason', '   ');
      await page.locator('#claim-btn').press('Enter');
      await expect(page.locator('#claim-error')).toContainText('請填寫接手原因');
      await expect(page.locator('#take-over-reason')).toBeFocused();
      expect(posts()).toHaveLength(0);
      await unchanged(host, facts, '接手原因空白');
      await page.fill('#take-over-reason', '旅客要求改期');
      await page.click('#claim-btn');
      await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 4');
      await expect(app(page)).toContainText(`Owner：${host.staff}`);
      const claimed = only(posts('claim'));
      expect(claimed.key).toMatch(UUID);
      expect(claimed.body).toEqual({ expected_epoch: 3 });
      expect(only(posts('take-over')).body).toEqual({ case_id: host.case, reason: '旅客要求改期',
        expected_lease: { thread_id: host.thread, attempt_id: host.attempt, owner_epoch: 4 } });
      facts = await host.facts();
      expect(facts).toMatchObject({ leases: [...waiting, [4, 'HUMAN_ACTIVE', host.staff]],
        case: ['EMPLOYEE', host.staff, 1], ownership: [[1, 'EXECUTION', host.staff], [1, 'REPLY', host.staff]],
        work_events: [['work.taken_over', 1]] });
      expect(facts.lease_events.at(-1)).toEqual(['CLAIM', claimed.key, 4]);
    });

    await timer.run('reply', async () => {
      await page.fill('#reply-text', '已為您查核保留');
      await page.click('#reply-submit');
      await expect(page.locator('li.event')).toHaveCount(2);
      await expect(page.locator('#reply-text')).toHaveValue('');
      reply = only(posts('reply'));
      expect(reply.key).toMatch(UUID);
      expect(reply.body).toEqual({ expected_epoch: 4, causation_id: host.inbound, text: '已為您查核保留' });
      // 已排入待送，但沒有送達回執，畫面不得顯示為已送出。
      await expect(page.locator(`li[data-event-id="${reply.key}"]`)).toContainText('尚未確認，不得顯示為已送出');
      facts = await host.facts();
      expect(facts).toMatchObject({ replies: [[reply.key, 4, host.staff]], reply_outbox: [[reply.key, true]],
        queued: [[reply.key, 4, '已為您查核保留', true]] });
    });

    await timer.run('transfer_check', async () => {
      const voice = page.locator(`li[data-session-id="${host.voice}"]`);
      await page.click('#transfer-submit');
      await expect(app(page)).toContainText('已送出轉接請求');
      // 轉接中的通話不能再次提出轉接，Session 列要看得出原因。
      await expect(page.locator('#transfer-submit')).toHaveCount(0);
      await expect.soft(voice).toContainText('轉接中', { timeout: 1_000 });
      const attempt = async () => only((await host.facts()).transfers);
      const requested = only(posts('transfer')), transferId = requested.key;
      expect(transferId).toMatch(UUID);
      expect(await requested.response.json()).toMatchObject({ state: 'REQUESTED', attempt_id: transferId });
      expect(await attempt()).toEqual([transferId, 'REQUESTED', 'TRANSFERRING']);
      await page.click('#check-transfer-btn');
      await expect(app(page)).toContainText('已查核尚未接通（REQUESTED');
      await host.send('pbx', { state: 'RINGING' });
      await page.click('#check-transfer-btn');
      await expect(app(page)).toContainText('已查核尚未接通（RINGING');
      await host.send('pbx', { state: 'BRIDGED_CONNECTED' });
      await page.click('#check-transfer-btn');
      await expect(app(page)).toContainText('已查核接通');
      expect(await attempt()).toEqual([transferId, 'CONNECTED', 'CLOSED']);
      expect(posts('transfer-evidence').map(c => c.body)).toEqual(Array(3).fill(
        { case_id: host.voice_case, session_id: host.voice, attempt_id: transferId }));
    });

    await timer.run('release', async () => {
      await page.fill('#return-summary', '已改期，待系統確認');
      await page.fill('#return-unresolved', '確認車次\n寄送新票');
      await page.click('#release-btn');
      await expect(app(page)).toContainText('AI_ACTIVE　epoch 6');
      await expect(app(page)).toContainText(`Owner：${host.ai}`);
      const released = only(posts('release'));
      expect(released.key).toMatch(UUID);
      expect(released.body).toEqual({ expected_epoch: 4 });
      expect(only(posts('return-to-ai')).body).toEqual({ case_id: host.case,
        ai_proposal: { summary: '已改期，待系統確認', unresolved: ['確認車次', '寄送新票'] },
        expected_lease: { thread_id: host.thread, attempt_id: host.attempt, owner_epoch: 5 } });
      facts = await host.facts();
      expect(facts).toMatchObject({
        leases: [...waiting, [4, 'HUMAN_ACTIVE', host.staff], [5, 'AI_RESUME_PENDING', host.staff], [6, 'AI_ACTIVE', host.ai]],
        case: ['AI_AGENT', host.ai, 2], work_events: [['work.taken_over', 1], ['work.returned_to_ai', 2]],
        replies: [[reply.key, 4, host.staff]], reply_outbox: [[reply.key, true]],
        queued: [[reply.key, 4, '已為您查核保留', true]] });
      expect(kinds(facts)).toEqual(['REQUEST', 'QUEUE', 'CLAIM', 'RETURN', 'RESUME']);
      expect(facts.lease_events[3]).toEqual(['RETURN', released.key, 5]);
      expect(posts().map(c => [c.action, c.status])).toEqual([['claim', 200], ['take-over', 200], ['reply', 200],
        ['transfer', 200], ['transfer-evidence', 200], ['transfer-evidence', 200], ['transfer-evidence', 200],
        ['release', 200], ['return-to-ai', 200]]);
      await page.click('#back-btn');
      await expect(page.locator('#thread-id-input')).toBeVisible();
    });

    await timer.run('proposal_draft', () =>
      test.step('鍵盤續填交代草稿，只有正式發布內容進入工作', () => reviewProposalDraft(user, false)));
  } finally {
    timer.finish();
  }
});

test('FLOW-DECISION 退款與訂位決定，逐步核對資料庫', async ({ open, signIn }) => {
  const { host: shop, user: manager } = await decisions({ open, signIn });
  const before = await shop.facts();
  for (const kind of ['refund', 'booking']) {
    await openDecision(manager, shop, kind);
    expect(await decisionFacts(shop, kind)).toEqual(undecided);
    await optionFor(manager.page, kind === 'refund' ? '同意本次例外' : '核准這份訂位').click();
    await manager.page.click('#choose-btn');
    await expect(manager.page.locator('#decision-status')).toContainText('已同意');
    await submitted(manager, shop, kind);
    await manager.page.click('#back-btn');
    await expect(manager.page.locator(`#open-decision-${shop[kind]}`)).toHaveCount(0);
  }
  await expect(manager.page.locator('#decisions-empty')).toBeVisible();
  // 商家同意不等於已退款。旅客確認後才執行，而且只退一次。
  expect(await shop.facts()).toMatchObject({ tasks: before.tasks + 1, refunds: [] });
  expect(await shop.send('finish_refund')).toBe(200);
  expect((await shop.facts()).refunds).toEqual(['SUCCEEDED']);
});

test('FLOW-OPS-DESKTOP 受管營運報表、方案交辦、改善決定、觀察期控制、原操作查核與支援票（桌面鍵盤）', async ({ open, signIn }) => {
  await operationsFlow({ open, signIn });
});

test('FLOW-OPS-NARROW 受管營運工作台窄屏 320px 鍵盤流程', async ({ open, signIn }) => {
  await operationsFlow({ open, signIn }, { narrowKeyboard: true });
});

test('FLOW-SAME-CASE 同一案件接手前後實讀文字、AI 回覆與語音改口逐字稿及錄音、斷線接回、轉接未接、停舊 AI、交還與撤權', async ({ open, signIn }) => {
  const same = await open({ voice_case: 'same', same_case_content: true });
  const reviewer = await signIn(same, 'staff');
  const desk = reviewer.page;
  const activeId = () => desk.evaluate(() => (document.activeElement === document.body ? 'body' : document.activeElement.id));
  await openThread(desk, same);
  await expect(app(desk)).toContainText('HUMAN_QUEUED　epoch 3');
  await expect(desk.locator('#thread-heading')).toBeFocused();

  // 鍵盤順序：事件清單內已授權按鈕（含 AI 回覆與逐字稿錄音）排在三個子頁按鈕之前。
  const expectedTabs = [
    `open-text-${same.inbound}`,
    `open-text-${same.ai_reply}`,
    `open-text-${same.transcript}`,
    `open-audio-${same.transcript}`,
    'view-citations-btn',
    'view-receipts-btn',
  ];
  for (const target of expectedTabs) {
    await desk.keyboard.press('Tab');
    expect(await activeId()).toBe(target);
  }

  // 接手前實讀 LINE、AI 回覆與語音改口逐字稿，並播放在線錄音 WAV。
  for (const [eid, expectedText] of [
    [same.inbound, same.line_text],
    [same.ai_reply, same.ai_text],
    [same.transcript, same.voice_text],
  ]) {
    const btn = desk.locator(`#open-text-${eid}`);
    const row = desk.locator(`li[data-event-id="${eid}"]`);
    await expect(row).not.toContainText(expectedText);
    await btn.press('Enter');
    await expect(row).toContainText(expectedText);
    await expect(btn).toHaveText('收起文字');
    await btn.press('Enter');
    await expect(row).not.toContainText(expectedText);
    await expect(btn).toHaveText(/查看(正文|逐字稿)/);
  }
  const trRow = desk.locator(`li[data-event-id="${same.transcript}"]`);
  await desk.locator(`#open-audio-${same.transcript}`).press('Enter');
  const player = trRow.locator('audio');
  await expect(player).toBeVisible();
  await player.evaluate(el => { el.muted = true; el.loop = true; return el.play(); });
  await expect.poll(() => player.evaluate(el => el.currentTime)).toBeGreaterThan(0);
  expect(await player.evaluate(el => el.duration)).toBeCloseTo(1, 1);

  // 同案斷線與認證接回：確認畫面連線狀態文字與授權正文、錄音仍可讀，無新增通話。
  const voiceRow = desk.locator(`li[data-session-id="${same.voice}"]`);
  await expect(voiceRow).toContainText('未接通');
  await expect(desk.locator('#transfer-submit')).toBeVisible();
  expect(await same.send('disconnect_voice')).toEqual({
    state: 'DISCONNECTED', status: 'DISCONNECTED', connection_generation: 1,
  });
  await redraw(desk, () => desk.click('#thread-refresh-btn'));
  await expect(voiceRow).toContainText('已斷線');
  await expect(desk.locator('#transfer-submit')).toHaveCount(0);
  await expect(app(desk)).toContainText('目前沒有可轉接的語音 session。');
  expect(await same.facts()).toMatchObject({
    voice_sessions: [[same.voice, same.case, 'DISCONNECTED']],
    case: ['AI_AGENT', same.ai, 0],
  });
  await desk.locator(`#open-text-${same.transcript}`).press('Enter');
  await expect(trRow).toContainText(same.voice_text);
  await desk.locator(`#open-audio-${same.transcript}`).press('Enter');
  await expect(player).toBeVisible();
  await player.evaluate(el => { el.muted = true; el.loop = true; return el.play(); });
  await expect.poll(() => player.evaluate(el => el.currentTime)).toBeGreaterThan(0);
  expect(await player.evaluate(el => el.duration)).toBeCloseTo(1, 1);

  expect(await same.send('reconnect_voice')).toEqual({
    state: 'ACTIVE', status: 'ACTIVE', connection_generation: 2, session_id: same.voice, case_id: same.case,
  });
  await redraw(desk, () => desk.click('#thread-refresh-btn'));
  await expect(voiceRow).toContainText('未接通');
  await expect(voiceRow).not.toContainText('已斷線');
  await expect(desk.locator('#transfer-submit')).toBeVisible();
  expect((await same.facts()).voice_sessions).toEqual([[same.voice, same.case, 'ACTIVE']]);
  await desk.locator(`#open-text-${same.transcript}`).press('Enter');
  await expect(trRow).toContainText(same.voice_text);
  await desk.locator(`#open-audio-${same.transcript}`).press('Enter');
  await expect(player).toBeVisible();
  await player.evaluate(el => { el.muted = true; el.loop = true; return el.play(); });
  await expect.poll(() => player.evaluate(el => el.currentTime)).toBeGreaterThan(0);

  // 同案轉接未接（FAILED_NO_AGENT）：案件未轉給真人、跟催留在原案，重整後正文與錄音仍可讀。
  await desk.click('#transfer-submit');
  await expect(app(desk)).toContainText('已送出轉接請求');
  await expect(voiceRow).toContainText('轉接中（尚未接通）');
  await expect(desk.locator('#transfer-submit')).toHaveCount(0);
  const missedTransfer = only(reviewer.posts('transfer'));
  expect(missedTransfer.key).toMatch(UUID);
  expect(missedTransfer.body).toEqual({ session_id: same.voice });
  await same.send('pbx', { state: 'FAILED_NO_AGENT' });
  await desk.click('#check-transfer-btn');
  await expect(app(desk)).toContainText('上次轉接結果：已查核未接通（失敗');
  await expect(desk.locator(`#open-work-${missedTransfer.key}`)).toBeVisible();
  expect(only(reviewer.posts('transfer-evidence')).body).toEqual({
    case_id: same.case, session_id: same.voice, attempt_id: missedTransfer.key,
  });
  await redraw(desk, () => desk.click('#thread-refresh-btn'));
  await expect(voiceRow).toContainText('未接通');
  await expect(voiceRow).not.toContainText('轉接中');
  await expect(desk.locator('#transfer-submit')).toBeVisible();
  await expect(desk.locator(`#open-work-${missedTransfer.key}`)).toBeVisible();
  expect(await same.facts()).toMatchObject({
    transfers: [[missedTransfer.key, 'FAILED', 'ACTIVE']],
    case: ['AI_AGENT', same.ai, 0],
    voice_sessions: [[same.voice, same.case, 'ACTIVE']],
    followup_works: [[missedTransfer.key, same.case, 'VOICE_TRANSFER_FOLLOWUP', 'RUNNING']],
  });
  expect(await same.send('provider')).toBe(1);
  const lineRow = desk.locator(`li[data-event-id="${same.inbound}"]`);
  await desk.locator(`#open-text-${same.inbound}`).press('Enter');
  await expect(lineRow).toContainText(same.line_text);
  await desk.locator(`#open-text-${same.transcript}`).press('Enter');
  await expect(trRow).toContainText(same.voice_text);
  await desk.locator(`#open-audio-${same.transcript}`).press('Enter');
  await expect(player).toBeVisible();
  await player.evaluate(el => { el.muted = true; el.loop = true; return el.play(); });
  await expect.poll(() => player.evaluate(el => el.currentTime)).toBeGreaterThan(0);

  // 真人接手後停舊 AI，並於接手後實讀舊 AI 回覆與改口逐字稿。
  await desk.fill('#take-over-reason', '改口週五改期接手');
  await desk.click('#claim-btn');
  await expect(app(desk)).toContainText('HUMAN_ACTIVE　epoch 4');
  expect([403, 409]).toContain(await same.send('try_stale_ai_turn'));
  const aiRow = desk.locator(`li[data-event-id="${same.ai_reply}"]`);
  await expect(aiRow).toContainText('舊回合（換手前）');
  await desk.locator(`#open-text-${same.ai_reply}`).press('Enter');
  await expect(aiRow).toContainText(same.ai_text);
  await desk.locator(`#open-text-${same.transcript}`).press('Enter');
  await expect(trRow).toContainText(same.voice_text);

  // 真人回覆在未核發授權前不得出現必然失敗按鈕，核發並重新整理後可實讀。
  const replyText = '已依週五需求為您保留';
  await desk.fill('#reply-text', replyText);
  await desk.click('#reply-submit');
  const replyCall = only(reviewer.posts('reply'));
  const replyRow = desk.locator(`li[data-event-id="${replyCall.key}"]`);
  await expect(replyRow).toContainText('無可讀文字');
  await expect(desk.locator(`#open-text-${replyCall.key}`)).toHaveCount(0);
  await same.send('authorize_event', { event_id: replyCall.key, kind: 'TEXT', text: replyText });
  await redraw(desk, () => desk.click('#thread-refresh-btn'));
  await desk.locator(`#open-text-${replyCall.key}`).press('Enter');
  await expect(replyRow).toContainText(replyText);

  // 交還並獨立撤銷音訊與文字；確認音訊留言 AUDIO_MESSAGE 與即時語音通話分開紀錄。
  await desk.fill('#return-summary', '已完成改口核對並交還');
  await desk.fill('#return-unresolved', '等待系統確認');
  await desk.click('#release-btn');
  await expect(app(desk)).toContainText('AI_ACTIVE　epoch 6');
  await desk.locator(`#open-text-${same.transcript}`).press('Enter');
  await expect(trRow).toContainText(same.voice_text);
  await desk.locator(`#open-audio-${same.transcript}`).press('Enter');
  await expect(player).toBeVisible();
  await same.send('revoke_event_content', { event_id: same.transcript, kind: 'AUDIO' });
  await expect(player).toBeHidden({ timeout: 10000 });
  await expect(trRow).toContainText(same.voice_text);
  await same.send('revoke_event_content', { event_id: same.transcript, kind: 'TEXT' });
  await expect(trRow).not.toContainText(same.voice_text, { timeout: 10000 });
  await redraw(desk, () => desk.click('#thread-refresh-btn'));
  await expect(desk.locator(`#open-audio-${same.transcript}`)).toHaveCount(0);
  await expect(desk.locator(`#open-text-${same.transcript}`)).toHaveCount(0);
  await expect(trRow).toContainText('目前身分或範圍沒有播放這段錄音的權限');
  await expect(trRow).toContainText('無可讀文字');
  expect((await same.facts()).async_media).toEqual([['AUDIO_MESSAGE', 'RECEIVED']]);
  await desk.click('#logout-btn');
  await cleared(desk, same, [same.line_text, same.ai_text, same.voice_text, replyText, missedTransfer.key]);
});

test('FLOW-TRAVELER 旅客本人與店長核對同一張訂單', async ({ open, signIn }) => {
  await travelerBooking({ open, signIn }, false);
});

test('FLOW-MERCHANT-CONTROLS 商家工作台設定、渠道連線、持續授權規則與導入', async ({ open, signIn }) => {
  await merchantControls({ open, signIn }, false);
});

test('FLOW-MERCHANT-DOCS 商家受管文件對帳、題庫補測與撤回遺失回應', async ({ open, signIn }) => {
  await merchantDocuments({ open, signIn }, false);
});

// 商家共用操作 helper，供設定／連線／規則／導入與受管文件案例各自獨立啟動時沿用。
function merchantHelpers(touch) {
  const press = async (user, id) => {
    if (touch) return tap(user.page, id);
    await user.page.locator(`#${id}`).press('Enter');
  };
  const input = async (page, id, value) => {
    if (touch) return type(page, id, value);
    await page.fill(`#${id}`, value);
  };
  const check = async (page, id) => {
    if (touch) await page.tap(`#${id}`);
    else await page.locator(`#${id}`).press('Space');
    await expect(page.locator(`#${id}`)).toBeChecked();
  };
  const assertNarrow = async page => {
    if (touch) expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  };
  const latestJson = async (sent, method, path) => {
    const entry = sent.filter(c => c.method === method && c.path === path && c.status === 200).at(-1);
    expect(entry, `${method} ${path} 應有 200 回應`).toBeTruthy();
    return entry.response.json();
  };
  const latestSnapshot = async sent => {
    const entry = sent.filter(c => c.path === '/v1/context' && c.status === 200).at(-1);
    expect(entry, '/v1/context 應有 200 回應').toBeTruthy();
    return (await entry.response.json()).store_snapshot;
  };
  const apiCall = (page, method, path, snapshot, body, key) => page.evaluate(
    async ([m, url, snap, payload, idempotency]) => {
      const headers = { 'X-Store-Snapshot': snap };
      if (m === 'POST') {
        headers['Content-Type'] = 'application/json';
        headers['Idempotency-Key'] = idempotency;
      }
      const res = await fetch(url, { method: m, headers, ...(m === 'POST' ? { body: JSON.stringify(payload) } : {}) });
      return { status: res.status, json: await res.json() };
    },
    [method, path, snapshot, body, key],
  );
  return { press, input, check, assertNarrow, latestJson, latestSnapshot, apiCall };
}

// 商家三組（settings、connection、rules）由預設工作台走正式 WSGI 與隔離 PostgreSQL。
async function merchantControls({ open, signIn }, touch) {
  const host = await open({ kind: 'merchant' });
  const { press, input, check, assertNarrow, latestJson, latestSnapshot, apiCall } = merchantHelpers(touch);

  // 1) 無權成員（VIEWER）：不顯示四組入口，直呼四組 GET 皆回 403。
  const viewer = await signIn(host, 'viewer');
  if (touch) await watchTouch(viewer.page);
  await input(viewer.page, 'login-owner', 'viewer');
  await press(viewer, 'login-btn');
  await expect(viewer.page.locator('#home-heading')).toHaveText('工作台');
  await expect(viewer.page.locator('#open-onboarding-btn, #open-settings-btn, #open-connection-btn, #open-rules-btn')).toHaveCount(0);
  const viewerSnap = await latestSnapshot(viewer.sent);
  for (const path of ['/v1/onboarding', '/v1/settings', '/v1/connection', '/v1/rules']) {
    expect((await apiCall(viewer.page, 'GET', path, viewerSnap)).status, path).toBe(403);
  }

  // 2) 營運人員（OPERATOR，降權前）：可見渠道連線但不可見導入，直呼導入 GET／POST 皆回 403。
  const operator = await signIn(host, 'operator');
  if (touch) await watchTouch(operator.page);
  await input(operator.page, 'login-owner', 'operator');
  await press(operator, 'login-btn');
  await expect(operator.page.locator('#open-connection-btn')).toBeVisible();
  await expect(operator.page.locator('#open-onboarding-btn')).toHaveCount(0);
  const operatorSnap = await latestSnapshot(operator.sent);
  expect((await apiCall(operator.page, 'GET', '/v1/onboarding', operatorSnap)).status).toBe(403);
  expect((await apiCall(operator.page, 'POST', '/v1/onboarding/commands', operatorSnap,
    { action: 'START', channel: 'DIRECT', expected_revision: 0, args: { services: ['lodging'], work: ['faq'] } },
    randomUUID())).status).toBe(403);

  // 3) 唯讀管理者（MANAGER，無 workbench:write）：可檢視但零寫入按鈕，直呼 POST 皆回 403。
  const reader = await signIn(host, 'reader');
  if (touch) await watchTouch(reader.page);
  await input(reader.page, 'login-owner', 'reader');
  await press(reader, 'login-btn');
  await expect(reader.page.locator('#open-onboarding-btn')).toBeVisible();
  await expect(reader.page.locator('#open-settings-btn')).toBeVisible();
  await expect(reader.page.locator('#open-connection-btn')).toBeVisible();
  await expect(reader.page.locator('#open-rules-btn')).toBeVisible();
  for (const group of ['onboarding', 'settings', 'connection', 'rules']) {
    await press(reader, `open-${group}-btn`);
    await expect(reader.page.locator('#store-heading')).toBeVisible();
    await expect(reader.page.locator(
      `[data-act="onboard"], #permissions-${host.operator}, #recover-btn, [data-act="export"], [data-act="notifications"], #pause-${host.account}, #renew-${host.account}, #preview-${host.rule}`,
    )).toHaveCount(0);
    await press(reader, 'back-btn');
    await expect(reader.page.locator('#home-heading')).toHaveText('工作台');
  }
  const readerSnap = await latestSnapshot(reader.sent);
  for (const [path, body] of [
    ['/v1/onboarding/commands', { action: 'START', channel: 'DIRECT', expected_revision: 0, args: { services: ['lodging'], work: ['faq'] } }],
    ['/v1/settings/permissions', { member: host.operator, change: 'VIEWER', expected_version: 'v0' }],
    ['/v1/connection/pause', { account_id: host.account, operation: 'publication.update', expected_version: 'v0' }],
    ['/v1/rules/preview', { rule: host.rule, expected_version: 'v0' }],
  ]) {
    expect((await apiCall(reader.page, 'POST', path, readerSnap, body, randomUUID())).status, path).toBe(403);
  }

  // 3) 完整權限店長：settings、connection、rules 讀寫重讀與 A→B→A 切店。
  const merchant = await signIn(host, 'merchant');
  const { page, sent } = merchant;
  if (touch) await watchTouch(page);
  await input(page, 'login-owner', 'staff');
  await press(merchant, 'login-btn');
  await expect(page.locator('#home-heading')).toHaveText('工作台');
  await assertNarrow(page);
  const snap1 = await latestSnapshot(sent);

  // -- settings：降權交接、來源參照匯出、本人 LINE 行銷通知撤回與重新同意 --
  await press(merchant, 'open-settings-btn');
  await expect(page.locator('#store-heading')).toHaveText('成員與交接');
  await assertNarrow(page);
  await expect(app(page)).toContainText('用量與費用');
  await expect(app(page)).not.toContainText('private:proof');
  await expect(app(page)).not.toContainText('fixture:terms');
  const settingsBefore = await latestJson(sent, 'GET', '/v1/settings');
  const sourceVer = settingsBefore.sources.find(s => s.source_id === host.source && s.purpose === 'QUOTE').version;
  await page.selectOption(`#member-role-${host.operator}`, 'VIEWER');
  await press(merchant, `permissions-${host.operator}`);
  await expect(app(page)).toContainText('已套用變更，已交接 1 件工作');
  await expect(app(page)).toContainText(host.work);
  await press(merchant, `export-${sourceVer}`);
  await expect(app(page)).toContainText('已取得來源參照　fixture:terms');
  for (const [expectedLabel, expectedText] of [
    ['WITHDRAWN', '已核對LINE · 行銷訊息，目前已撤回'],
    ['GRANTED', '已核對LINE · 行銷訊息，目前已同意'],
  ]) {
    const current = await latestJson(sent, 'GET', '/v1/settings');
    const marketing = current.notification_preferences.find(p => p.channel === 'LINE' && p.purpose === 'MARKETING');
    expect(marketing.change).toBe(expectedLabel);
    await check(page, `notice-${marketing.version}`);
    await press(merchant, `notifications-${marketing.version}`);
    await expect(app(page)).toContainText(expectedText);
  }
  await press(merchant, 'back-btn');
  await expect(page.locator('#home-heading')).toHaveText('工作台');

  // -- connection：暫停、改綁阻擋 409、補齊綁定證據後恢復 --
  await press(merchant, 'open-connection-btn');
  await expect(page.locator('#store-heading')).toHaveText('渠道連線');
  await assertNarrow(page);
  await expect(app(page)).toContainText('publication.update');
  await expect(app(page)).toContainText('publication.read');
  await expect(app(page)).toContainText('已允許後續發布');
  await press(merchant, `pause-${host.account}`);
  await expect(app(page)).toContainText('後續發布已暫停');
  await expect(page.locator(`#renew-${host.account}`)).toBeVisible();
  await host.send('rebind_connection');
  await press(merchant, 'recheck-btn');
  await expect(app(page)).toContainText('需要處理　未核實');
  await expect(page.locator(`#renew-${host.account}`)).toHaveCount(0);
  await expect(app(page)).not.toContainText('provider-b');
  await expect(app(page)).not.toContainText('doc-b');
  const blockedConn = await latestJson(sent, 'GET', '/v1/connection');
  const blockedVer = blockedConn.accounts.find(a => a.account_id === host.account).version;
  expect((await apiCall(page, 'POST', '/v1/connection/renew', snap1,
    { account_id: host.account, operation: 'publication.update', expected_version: blockedVer }, randomUUID())).status).toBe(409);
  await host.send('restore_connection_binding');
  await press(merchant, 'recheck-btn');
  await expect(page.locator(`#renew-${host.account}`)).toBeVisible();
  await press(merchant, `renew-${host.account}`);
  await expect(app(page)).toContainText('已允許後續發布');
  await expect(app(page)).toContainText('已記錄第 3 版發布設定');
  await press(merchant, 'back-btn');
  await expect(page.locator('#home-heading')).toHaveText('工作台');

  // -- rules：預覽、勾選核准、暫停、恢復、撤回 --
  await press(merchant, 'open-rules-btn');
  await expect(page.locator('#store-heading')).toHaveText('持續授權規則');
  await assertNarrow(page);
  await expect(app(page)).toContainText('availability.read');
  await expect(app(page)).toContainText('待核准');
  await press(merchant, `preview-${host.rule}`);
  await expect(page.locator('#rule-confirmed')).toBeVisible();
  await expect(page.locator(`#save-${host.rule}`)).toBeVisible();
  await expect(app(page)).not.toContainText('root_business_key');
  await expect(app(page)).not.toContainText('nonce');
  await check(page, 'rule-confirmed');
  await press(merchant, `save-${host.rule}`);
  await expect(app(page)).toContainText('已記錄核准');
  await expect(app(page)).toContainText('授權中');
  await expect(app(page)).toContainText('剩餘 2');
  await press(merchant, `pause-${host.rule}`);
  await expect(app(page)).toContainText('已暫停');
  await expect(page.locator(`#resume-${host.rule}`)).toBeVisible();
  await press(merchant, `resume-${host.rule}`);
  await expect(app(page)).toContainText('授權中');
  await expect(page.locator(`#withdraw-${host.rule}`)).toBeVisible();
  await press(merchant, `withdraw-${host.rule}`);
  await expect(app(page)).toContainText('已撤回');
  await expect(page.locator(
    `#pause-${host.rule}, #resume-${host.rule}, #withdraw-${host.rule}, #preview-${host.rule}, #save-${host.rule}`,
  )).toHaveCount(0);
  await press(merchant, 'back-btn');
  await expect(page.locator('#home-heading')).toHaveText('工作台');

  // -- onboarding：多業態建立、責任關係與衝突、跨渠道業態確認與同步、查核與店內設定、中斷與反例 --
  await press(merchant, 'open-onboarding-btn');
  await expect(page.locator('#store-heading')).toHaveText('商家導入');
  await assertNarrow(page);
  await expect(app(page)).toContainText('直營 · 第 0 版');
  await check(page, 'service-lodging');
  await check(page, 'service-agency');
  await input(page, 'custom-service', 'dive');
  await input(page, 'service-description', '潛水安全須知與裝備、證照、桌位');
  await check(page, 'work-faq');
  await check(page, 'work-booking');
  await check(page, 'work-policy');
  await check(page, 'work-room_availability');
  await check(page, 'work-quote');
  await check(page, 'work-collection');
  await check(page, 'work-fulfillment');
  await press(merchant, 'onboard-START');
  await expect(app(page)).toContainText('直營 · 第 1 版');
  await assertNarrow(page);
  const started = await latestJson(sent, 'GET', '/v1/onboarding');
  expect(started.channel).toBe('DIRECT');
  for (const field of ['room_availability', 'quote', 'collection', 'fulfillment',
    'equipment', 'certification', 'table_availability', 'seller']) {
    expect(started.work).toContain(field);
  }
  for (const unselected of ['payment', 'refund']) {
    expect(started.work).not.toContain(unselected);
  }
  // G2b：單渠道 START 即帶入 seller 責任欄位，且不得出現文字確認表單。
  await expect(page.locator('details:has(input[id^="setting-"]) > summary', {
    hasText: /訂位|可售房晚|報價|桌位|銷售|履約|收款|出票|通知/,
  })).toHaveCount(0);
  const startedQuestions = started.questions_to_ask.map(q => q.field);
  for (const field of ['room_availability', 'equipment', 'certification', 'table_availability']) {
    expect(startedQuestions).toContain(field);
  }
  await expect(app(page)).toContainText('業態草稿');
  await expect(app(page)).toContainText('可售房晚');
  await expect(app(page)).toContainText('報價');
  await expect(app(page)).toContainText('裝備');
  await expect(app(page)).toContainText('證照');
  await expect(app(page)).toContainText('桌位');
  await expect(app(page)).toContainText('此渠道不支援受管文件操作');
  await expect(app(page)).toContainText('銷售　海風旅行社');
  await expect(app(page)).toContainText('履約　珊瑚潛水社');
  await expect(app(page)).toContainText('收款　海風旅行社');
  await expect(app(page)).toContainText('機場接送');
  await expect(app(page)).toContainText('收款　來源衝突，待核對');
  // G3：補問列須顯示服務名稱與項目。
  await expect(app(page)).toContainText('一般詢問 · 機場接送 · 收款 · 衝突');
  // 切至 LINE 渠道（dive 為草稿、說明無關鍵詞、僅勾 faq），驗證 G2a 與不擅加未選共通項。
  await page.locator('#onboard-channel').fill('');
  await input(page, 'onboard-channel', 'LINE');
  await press(merchant, 'load-channel-btn');
  await expect(app(page)).toContainText('LINE · 第 0 版');
  await input(page, 'custom-service', 'dive');
  await input(page, 'service-description', '潛水活動');
  await check(page, 'work-faq');
  await press(merchant, 'onboard-START');
  await expect(app(page)).toContainText('LINE · 第 1 版');
  const lineStarted = await latestJson(sent, 'GET', '/v1/onboarding');
  expect(lineStarted.channel).toBe('LINE');
  await expect(app(page)).toContainText('此據點尚未組裝受管文件與題庫操作');
  await expect(page.locator('#onboard-RECONCILE_SOURCE-0, #onboard-REFRESH_QUESTIONS-0, #onboard-WITHDRAW_SOURCE-0, #onboard-REPLAY_SOURCE-0')).toHaveCount(0);
  const unbound = await apiCall(page, 'POST', '/v1/onboarding/commands', snap1, {
    action: 'REPLAY_SOURCE', channel: 'LINE', expected_revision: 1, args: { source_id: host.source, revision: 1 },
  }, randomUUID());
  expect(unbound).toMatchObject({ status: 422, json: { code: 'CAPABILITY_UNAVAILABLE' } });
  for (const field of ['faq', 'equipment', 'certification', 'table_availability', 'seller']) {
    expect(lineStarted.work).toContain(field);
  }
  for (const unselected of ['policy', 'booking', 'payment', 'refund']) {
    expect(lineStarted.work).not.toContain(unselected);
  }
  expect(lineStarted.questions_to_ask.map(q => q.field)).toContain('equipment');
  await page.selectOption('#capacity-0', 'TIMESLOT');
  await check(page, 'vertical-ok-0');
  await press(merchant, 'onboard-CONFIRM_VERTICAL-0');
  await expect(app(page)).toContainText('已確認業態');
  await expect(app(page)).toContainText('活動場次');
  await assertNarrow(page);
  // G1：已確認 dive 在第二渠道 WEB 遇新關鍵詞「教練」(instructor)，仍可建立且不新增未確認欄位。
  await page.locator('#onboard-channel').fill('');
  await input(page, 'onboard-channel', 'WEB');
  await press(merchant, 'load-channel-btn');
  await expect(app(page)).toContainText('網站 · 第 0 版');
  await input(page, 'custom-service', 'dive');
  await input(page, 'service-description', '潛水裝備與教練');
  await check(page, 'work-faq');
  await press(merchant, 'onboard-START');
  await expect(app(page)).toContainText('網站 · 第 1 版');
  await assertNarrow(page);
  const webStarted = await latestJson(sent, 'GET', '/v1/onboarding');
  expect(webStarted.channel).toBe('WEB');
  expect(webStarted.verticals.dive.status).toBe('CONFIRMED');
  expect(webStarted.verticals.dive.clarification_fields).not.toContain('instructor');
  expect(webStarted.work).toContain('faq');
  expect(webStarted.work).toContain('equipment');
  for (const absent of ['instructor', 'policy', 'booking', 'payment', 'refund']) {
    expect(webStarted.work).not.toContain(absent);
  }
  expect(webStarted.questions_to_ask.map(q => q.field)).toContain('equipment');
  expect(webStarted.questions_to_ask.map(q => q.field)).not.toContain('instructor');
  await page.locator('#onboard-channel').fill('');
  await input(page, 'onboard-channel', 'DIRECT');
  await press(merchant, 'load-channel-btn');
  await expect(app(page)).toContainText('直營 · 第 1 版');
  await expect(app(page)).toContainText('其他渠道已修改業態');
  await expect(page.locator('#onboard-CONFIRM_VERTICAL-0')).toHaveCount(0);
  await press(merchant, 'onboard-SYNC_VERTICAL-0');
  await expect(app(page)).toContainText('已確認業態');
  await expect(app(page)).toContainText('活動場次');
  await assertNarrow(page);
  const synced = await latestJson(sent, 'GET', '/v1/onboarding');
  expect(synced.channel).toBe('DIRECT');
  expect(synced.work).toContain('seller');
  // 責任、對客條件與即時交易欄位均不得出現文字確認表單。
  await expect(page.locator('details:has(input[id^="setting-"]) > summary', {
    hasText: /訂位|可售房晚|報價|桌位|銷售|履約|收款|出票|通知/,
  })).toHaveCount(0);
  // 查核項目與店內設定確認。
  await input(page, 'understand-service', '外海潛水');
  await page.selectOption('#understand-subject', 'issuer');
  await press(merchant, 'onboard-UNDERSTAND');
  await expect(app(page)).toContainText('出票　待確認');
  await expect(app(page)).toContainText('一般詢問 · 外海潛水 · 出票 · 缺漏');
  await expect(page.locator('#setting-0')).toBeVisible();
  await input(page, 'setting-0', '店內規範第一版');
  await press(merchant, 'onboard-CONFIRM-0');
  await expect(app(page)).toContainText('店內規範第一版');
  // F6 反例：由畫面送出舊版命令，須顯示「導入版本已變更」並可重新查核續辦。
  expect((await apiCall(page, 'POST', '/v1/onboarding/commands', snap1,
    { action: 'ADVANCE', channel: 'DIRECT', expected_revision: 4, args: {} }, randomUUID())).status).toBe(200);
  await press(merchant, 'onboard-ADVANCE');
  await expect(app(page)).toContainText('導入版本已變更');
  await press(merchant, 'recheck-btn');
  await expect(app(page)).toContainText('直營 · 第 5 版');
  await expect(app(page)).toContainText('已儲存至來源');
  // 反例：舊版號回 400、未配置受管來源與對帳回 422。
  expect((await apiCall(page, 'POST', '/v1/onboarding/commands', snap1,
    { action: 'ADVANCE', channel: 'DIRECT', expected_revision: 0, args: {} }, randomUUID())).status).toBe(400);
  for (const action of ['SOURCE', 'RECONCILE_SOURCE']) {
    expect((await apiCall(page, 'POST', '/v1/onboarding/commands', snap1,
      { action, channel: 'DIRECT', expected_revision: 5, args: {} }, randomUUID())).status, action).toBe(422);
  }
  // 回應中斷但伺服器已進版：重讀後不得顯示重試按鈕。
  await host.send('cut', { action: 'commands' });
  await press(merchant, 'onboard-ADVANCE');
  await expect(app(page)).toContainText('無法從最新狀態判定上次操作是否生效');
  await expect(page.locator('#resend-store-btn')).toHaveCount(0);
  await press(merchant, 'back-btn');
  await expect(page.locator('#home-heading')).toHaveText('工作台');

  // -- A→B→A 切店：B 店查無 A 店規則與導入資料且攜帶新快照，切回 A 店產生第三個快照 --
  await page.selectOption('#store-choice', { label: '南店' });
  await press(merchant, 'switch-store-btn');
  await expect(app(page)).toContainText('南店');
  const snapB = await latestSnapshot(sent);
  expect(snapB).not.toBe(snap1);
  await press(merchant, 'open-rules-btn');
  await expect(app(page)).toContainText('目前沒有可查看的持續授權規則');
  const southRulesReq = sent.filter(c => c.method === 'GET' && c.path === '/v1/rules').at(-1);
  expect(southRulesReq.request.headers()['x-store-snapshot']).toBe(snapB);
  await press(merchant, 'back-btn');
  await press(merchant, 'open-onboarding-btn');
  await expect(app(page)).toContainText('直營 · 第 0 版');
  await expect(app(page)).not.toContainText('外海潛水');
  const southOnboardReq = sent.filter(c => c.method === 'GET' && c.path.startsWith('/v1/onboarding')).at(-1);
  expect(southOnboardReq.request.headers()['x-store-snapshot']).toBe(snapB);
  await press(merchant, 'back-btn');
  await page.selectOption('#store-choice', { label: '北店' });
  await press(merchant, 'switch-store-btn');
  await expect(app(page)).toContainText('北店');
  const snapA2 = await latestSnapshot(sent);
  expect(snapA2).not.toBe(snap1);
  expect(snapA2).not.toBe(snapB);
  await press(merchant, 'open-onboarding-btn');
  await expect(app(page)).toContainText('外海潛水');
  await expect(app(page)).toContainText('直營 · 第 6 版');
  await press(merchant, 'back-btn');

  // -- 核對真實 PG 資料表並登出清理 --
  const facts = await host.facts();
  expect(facts.merchant_controls).toBe(true);
  expect(facts.transport_calls).toBe(0);
  expect(facts.members.find(([id]) => id === host.operator)).toEqual([host.operator, 'VIEWER', false]);
  expect(facts.ownership).toEqual([['EXECUTION', host.staff], ['REPLY', host.staff]]);
  expect(facts.channel_access).toEqual([[true, null, 3]]);
  expect(facts.notification_events).toEqual([
    ['MARKETING', 1, 'GRANTED'], ['MARKETING', 2, 'WITHDRAWN'], ['MARKETING', 3, 'GRANTED'], ['SERVICE', 1, 'GRANTED'],
  ]);
  expect(facts.approvals).toHaveLength(1);
  expect(facts.rule_controls).toEqual([[1, 'PAUSE'], [2, 'RESUME']]);
  expect(facts.rule_decisions).toEqual([[host.rule, 'APPROVED', true]]);
  expect(facts.onboarding_revisions).toEqual([
    ['DIRECT', 1, 'START'],
    ['DIRECT', 2, 'SYNC_VERTICAL'],
    ['DIRECT', 3, 'UNDERSTAND'],
    ['DIRECT', 4, 'CONFIRM'],
    ['DIRECT', 5, 'ADVANCE'],
    ['DIRECT', 6, 'ADVANCE'],
    ['LINE', 1, 'START'],
    ['LINE', 2, 'CONFIRM_VERTICAL'],
    ['WEB', 1, 'START'],
  ]);
  expect(facts.onboarding_verticals.at(-1)).toEqual(['dive', expect.any(Number), 'CONFIRMED']);
  expect(facts.onboarding_verticals[0][0]).toBe('dive');
  expect(facts.onboarding_verticals[0][2]).toBe('DRAFT');
  await press(merchant, 'logout-btn');
  await cleared(page, host, ['fixture:terms', 'provider-a', 'provider-b', 'doc-a', 'doc-b',
    '海風旅行社', '珊瑚潛水社', '甲車行', '乙車行', '店內規範第一版']);
}

async function merchantDocuments({ open, signIn }, touch) {
  const { press, input, check, latestSnapshot, latestJson, apiCall } = merchantHelpers(touch);
  const host = await open({ kind: 'documents' });
  const path = '/v1/onboarding/commands';
  const enter = async token => {
    const user = await signIn(host, token);
    if (touch) await watchTouch(user.page);
    await input(user.page, 'login-owner', token);
    await press(user, 'login-btn');
    await press(user, 'open-onboarding-btn');
    await expect(user.page.locator('#onboard-channel')).toHaveValue('DIRECT');
    await user.page.locator('#onboard-channel').fill('');
    await input(user.page, 'onboard-channel', 'LINE');
    await press(user, 'load-channel-btn');
    await expect(app(user.page)).toContainText('目前渠道　LINE');
    return user;
  };
  const user = await enter('merchant');
  const { page, sent, posts } = user;
  const snap = await latestSnapshot(sent);
  await check(page, 'service-lodging');
  await check(page, 'work-faq');
  await press(user, 'onboard-START');
  await expect(app(page)).toContainText('已儲存第 1 版導入紀錄');
  await expect(app(page)).toContainText('07:00 至 10:00');
  const view = await latestJson(sent, 'GET', '/v1/onboarding');
  const [citation] = view.answers.find(a => a.predicate === 'breakfast').sources;
  expect(citation).toMatchObject({ version: 1, kind: 'DOCUMENT', purpose: 'guest_terms' });
  expect(view.sources).toContainEqual(expect.objectContaining({ ref: citation.ref, version: 'rev-1' }));
  const [initialDoc] = view.documents;
  expect(initialDoc).toMatchObject({ source_id: citation.ref, revision: citation.version });
  const target = { source_id: citation.ref, revision: citation.version, expected_version: initialDoc.version };
  const body = { action: 'RECONCILE_SOURCE', channel: 'LINE', expected_revision: 1, args: target };
  const reader = await enter('reader');
  await expect(app(reader.page)).toContainText(citation.ref);
  await expect(reader.page.locator('[data-act="onboard"]')).toHaveCount(0);
  expect((await apiCall(reader.page, 'POST', path, await latestSnapshot(reader.sent), body, randomUUID())).status).toBe(403);
  const start = { action: 'START', channel: 'WEB', expected_revision: 0, args: { services: ['lodging'], work: ['faq'] } };
  expect((await apiCall(page, 'POST', path, snap, start, randomUUID())).status).toBe(200);
  for (const [patch, status] of [
    [{ channel: 'WEB' }, 403], [{ expected_revision: 0 }, 400],
    [{ args: { ...target, revision: '1' } }, 400], [{ args: { ...target, revision: 2 } }, 403],
    [{ args: { source_id: citation.ref, revision: citation.version } }, 400],
    [{ action: 'WITHDRAW_SOURCE' }, 400],
  ]) {
    expect((await apiCall(page, 'POST', path, snap, { ...body, ...patch }, randomUUID())).status).toBe(status);
  }
  expect((await host.facts()).ingestion).toEqual([]);
  const offset = sent.length;
  await press(user, 'onboard-RECONCILE_SOURCE-0');
  await expect(app(page)).toContainText('已索引');
  await expect(app(page)).toContainText('量測缺件');
  await expect(app(page)).toContainText('待補測 1 題');
  expect(posts('commands').at(-1).body).toEqual(body);
  const indexed = await latestJson(sent, 'POST', path);
  expect(indexed).toMatchObject({ revision: 1, source: { source_id: citation.ref, revision: citation.version,
    index_state: 'INDEXED', index_change: { status: 'INCOMPLETE', retryable: true } } });
  const missing = indexed.source.index_change.measurement.incomplete;
  expect(missing).toHaveLength(1);
  const afterIndexView = await latestJson(sent, 'GET', '/v1/onboarding');
  const [indexedDoc] = afterIndexView.documents;
  await press(user, 'onboard-REFRESH_QUESTIONS-0');
  await expect(app(page)).toContainText('本次量測 1 題，待補測 0 題');
  const replay = await latestJson(sent, 'POST', path);
  expect(replay.source.index_change.measurement.measured).toEqual(missing);
  expect((await host.facts()).measured[1]).toEqual(missing);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  if (!touch) {
    await page.setViewportSize({ width: 320, height: 568 });
    await page.locator('#withdraw-reason-0').focus();
    await page.keyboard.press('Tab');
    await expect(page.locator('#onboard-WITHDRAW_SOURCE-0')).toBeFocused();
  }
  await press(user, 'onboard-WITHDRAW_SOURCE-0');
  await expect(page.locator('#store-error')).toBeFocused();
  await expect(page.locator('#store-error')).toHaveText('請填寫 1 至 500 字的撤回理由。');
  const reason = '早餐公告停止適用';
  await input(page, 'withdraw-reason-0', reason);
  const preWithdrawView = await latestJson(sent, 'GET', '/v1/onboarding');
  const [withdrawDoc] = preWithdrawView.documents;
  await host.send('cut', { action: 'commands' });
  await press(user, 'onboard-WITHDRAW_SOURCE-0');
  await expect(page.locator('#check-source-btn')).toBeVisible();
  await expect(app(page)).toContainText('操作結果未知');
  await expect(app(page)).not.toContainText('07:00 至 10:00');
  await expect(page.locator('#onboard-WITHDRAW_SOURCE-0, #resend-store-btn')).toHaveCount(0);
  await press(user, 'check-source-btn');
  await expect(app(page)).toContainText('已撤回，平台已記錄刪除');
  await expect(app(page)).toContainText('題庫事件　沒有變更');
  await expect(page.locator('#check-source-btn, #withdraw-reason-0')).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  const calls = sent.slice(offset).filter(c => c.path.startsWith('/v1/onboarding'));
  expect(calls.map(c => c.method)).toEqual(Array(4).fill(['GET', 'POST', 'GET']).flat());
  expect(calls.every(c => c.request.headers()['x-store-snapshot'] === snap)).toBe(true);
  const refreshBody = { ...body, action: 'REFRESH_QUESTIONS', args: {
    source_id: citation.ref, revision: citation.version, expected_version: indexedDoc.version,
  } };
  const withdrawBody = { ...body, action: 'WITHDRAW_SOURCE', args: {
    source_id: citation.ref, revision: citation.version, expected_version: withdrawDoc.version, reason,
  } };
  const final = await latestJson(sent, 'GET', '/v1/onboarding');
  expect(final.revision).toBe(1);
  expect(final.answers).toEqual([]);
  const [withdrawnDoc] = final.documents;
  const replayBody = { ...body, action: 'REPLAY_SOURCE', args: {
    source_id: citation.ref, revision: citation.version, expected_version: withdrawnDoc.version,
  } };
  expect(calls.filter(c => c.method === 'POST').map(c => c.body)).toEqual([
    body, refreshBody, withdrawBody, replayBody,
  ]);
  expect((await latestJson(sent, 'POST', path)).source).toMatchObject({
    source_id: citation.ref, revision: citation.version,
    index_state: 'DELETED', index_change: { status: 'UNCHANGED', retryable: false },
  });
  await test.info().attach('source-event-320.png', {
    body: await page.screenshot({ fullPage: true, scale: 'css' }), contentType: 'image/png',
  });

  await press(user, 'back-btn');
  await page.selectOption('#store-choice', { label: '南店' });
  await press(user, 'switch-store-btn');
  await expect(app(page)).toContainText('南店');
  const south = await latestSnapshot(sent);
  expect(south).not.toBe(snap);
  expect((await apiCall(page, 'POST', path, south, { ...start, channel: 'LINE' }, randomUUID())).status).toBe(200);
  expect((await apiCall(page, 'POST', path, south, replayBody, randomUUID())).status).toBe(403);
  await expect(app(page)).not.toContainText(citation.ref);
  await host.send('revoke_membership');
  await press(reader, 'recheck-btn');
  await expect(reader.page.locator('#login-btn')).toBeVisible();
  await cleared(reader.page, host, [citation.ref, reason, '07:00 至 10:00']);

  const facts = await host.facts();
  expect(facts.documents).toEqual([[target.source_id, 1, 'DELETED', true]]);
  expect(facts.withdrawals).toBe(1);
  expect(facts.ingestion).toEqual(['GET', 'PATCH', 'DELETE', 'GET']);
  expect(facts.onboarding_revisions).toEqual([['LINE', 1, 'START'], ['WEB', 1, 'START']]);
  expect(facts.frozen_kinds[0]).toContain('ANSWERABLE');
  expect(facts.frozen_kinds[1]).toEqual(['WITHDRAWN']);
  const measurement = ['QUESTION_BANK_MEASURE_START', 'QUESTION_BANK_MEASURE_RESULT'];
  expect(facts.bank_events).toEqual(['QUESTION_BANK_FREEZE', ...measurement, ...measurement,
    'QUESTION_BANK_FREEZE', ...measurement]);
}


test('CUT-REPLY 回覆提交後中斷，只查核原操作', async ({ open, signIn }) => {
  const host = await open();
  const user = await signIn(host, 'staff');
  const { page, posts } = user;
  await claim(user, host);
  await page.fill('#reply-text', '只能送出一次');
  await host.send('cut', { action: 'reply' });
  await page.click('#reply-submit');
  await expect(app(page)).toContainText('上一個操作的結果尚未確認，請勿重新送出');
  const { key, body } = only(posts('reply'));
  const after = await host.facts();
  expect(after).toMatchObject({ replies: [[key, 4, host.staff]], reply_outbox: [[key, true]],
    queued: [[key, 4, '只能送出一次', true]] });
  await page.click('#recheck-btn');
  await expect(page.locator(`li[data-event-id="${key}"]`)).toBeVisible();
  await expect(page.locator('#reply-submit')).toBeVisible();
  expect(posts('reply')).toHaveLength(1);
  // 以原鍵重送同一內容，伺服器拒絕而不產生第二筆。
  expect(await post(page, `/v1/threads/${host.thread}/reply`, body, key)).toMatchObject(refusal(409, 'THREAD_CONFLICT'));
  await unchanged(host, after, '查核與原鍵重送');
});

test('CUT-DECISION 決定提交後中斷，只查核原操作', async ({ open, signIn }) => {
  const { host: shop, user: manager } = await decisions({ open, signIn });
  for (const kind of ['refund', 'booking']) {
    await openDecision(manager, shop, kind);
    await manager.page.check('#decision-option-0');
    await shop.send('cut', { action: deciding[kind][0] });
    await manager.page.click('#choose-btn');
    await expect(app(manager.page)).toContainText('這次決定的結果尚未確認，請勿重新送出');
    const recorded = await shop.facts();
    await manager.page.click('#recheck-btn');
    await expect(manager.page.locator('#decision-status')).toContainText('已同意');
    const command = await submitted(manager, shop, kind);
    // 沒有頁面取得的確認，直接重送同一內容也不成立。
    expect(await post(manager.page, command.path, command.body, randomUUID())).toMatchObject({ status: 400 });
    expect(await shop.facts()).toEqual(recorded);
    await manager.page.click('#back-btn');
  }
});

test('CUT-CLAIM 接手提交後中斷，查核原鍵並確認後才續辦', async ({ open, signIn }) => {
  const host = await open();
  const user = await signIn(host, 'staff');
  const { page, posts } = user;
  await queued(user, host);
  await page.fill('#take-over-reason', '中斷前填寫的原因');
  await host.send('cut', { action: 'claim' });
  await page.click('#claim-btn');
  await expect(app(page)).toContainText('上一個操作的結果尚未確認，請勿重新送出');
  const { key, body } = only(posts('claim'));
  const after = await host.facts();
  expect(after.leases.at(-1)).toEqual([4, 'HUMAN_ACTIVE', host.staff]);
  expect(after.lease_events.filter(([kind]) => kind === 'CLAIM')).toEqual([['CLAIM', key, 4]]);
  expect(after).toMatchObject({ case: ['AI_AGENT', host.ai, 0], work_events: [] });
  await page.click('#recheck-btn');
  await expect(page.locator('#confirm-take-over-btn')).toBeVisible();
  const evidence = only(posts('lease-evidence'));
  expect(evidence.body).toEqual({ event_id: key, kind: 'CLAIM', attempt_id: host.attempt, expected_epoch: 3 });
  expect(await evidence.response.json()).toEqual({ verified: true, state: 'HUMAN_ACTIVE', resulting_epoch: 4 });
  await unchanged(host, after, '查核');
  await page.click('#confirm-take-over-btn');
  await expect(page.locator('#confirm-take-over-btn')).toHaveCount(0);
  await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 4');
  expect(only(posts('take-over')).body.reason).toBe('中斷前填寫的原因');
  expect(posts('claim')).toHaveLength(1);
  const done = await host.facts();
  expect(done).toMatchObject({ case: ['EMPLOYEE', host.staff, 1], work_events: [['work.taken_over', 1]] });
  expect(kinds(done)).toEqual(['REQUEST', 'QUEUE', 'CLAIM']);
  expect(await post(page, `/v1/threads/${host.thread}/claim`, body, key)).toMatchObject(refusal(409, 'THREAD_CONFLICT'));
  await unchanged(host, done, '原鍵重送');
});

test('CUT-TAKEOVER 併入 Work 提交後中斷，查核到原操作後回 Thread 續辦', async ({ open, signIn }) => {
  const host = await open();
  const user = await signIn(host, 'staff');
  const { page, posts } = user;
  await queued(user, host);
  await page.fill('#take-over-reason', '中斷前填寫的原因');
  await host.send('cut', { action: 'take-over' });
  await page.click('#claim-btn');
  await expect(app(page)).toContainText('Work 操作查核中');
  const after = await host.facts();
  expect(after).toMatchObject({ case: ['EMPLOYEE', host.staff, 1], work_events: [['work.taken_over', 1]] });
  await page.click('#recheck-btn');
  await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 4');
  const evidence = only(posts('takeover-evidence')), sent = only(posts('take-over'));
  expect([evidence.path, evidence.body]).toEqual([`/v1/threads/${host.thread}/takeover-evidence`,
    { case_id: host.case, work_id: host.work, attempt_id: host.attempt, owner_epoch: 4 }]);
  expect(await evidence.response.json()).toEqual({ verified: true });
  expect(posts('claim')).toHaveLength(1);
  // 同店同事以相同欄位查核，不能認領別人的操作。
  const colleague = await signIn(host, 'colleague');
  expect(await post(colleague.page, evidence.path, evidence.body)).toMatchObject({ status: 200, verified: false });
  // 以原內容重送，伺服器拒絕而不產生第二筆。
  expect(await post(page, sent.path, sent.body)).toMatchObject(refusal(409, 'VERSION_CONFLICT'));
  await unchanged(host, after, '查核與重送');
  await page.click('#release-btn');
  await expect(app(page)).toContainText('AI_ACTIVE　epoch 6');
  expect(await host.facts()).toMatchObject({ case: ['AI_AGENT', host.ai, 2],
    work_events: [['work.taken_over', 1], ['work.returned_to_ai', 2]] });
});

test('LOST-TAKEOVER 併入 Work 沒有送達，顯示尚未查到並由真人決定再送', async ({ open, signIn }) => {
  const host = await open();
  const user = await signIn(host, 'staff');
  const { page, posts } = user;
  await queued(user, host);
  await page.fill('#take-over-reason', '沒有送達的原因');
  await page.route('**/take-over', route => route.abort(), { times: 1 });
  await page.click('#claim-btn');
  await expect(app(page)).toContainText('Work 操作查核中');
  const before = await host.facts();
  expect(before).toMatchObject({ case: ['AI_AGENT', host.ai, 0], work_events: [] });
  for (let i = 0; i < 2; i++) {
    await redraw(page, () => page.click('#recheck-btn'));
    await expect(app(page)).toContainText('尚未查到');
    await expect(app(page)).toContainText('沒有送達的原因');
  }
  expect(posts('take-over')).toHaveLength(1);
  await unchanged(host, before, '反覆查核');
  await page.click('#resend-take-over-btn');
  await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 4');
  const [first, second] = posts('take-over');
  expect(posts('take-over')).toHaveLength(2);
  expect(first.key).toMatch(UUID);
  expect(second.key).toBe(first.key);
  expect(second.body).toEqual(first.body);
  const done = await host.facts();
  expect(done).toMatchObject({ case: ['EMPLOYEE', host.staff, 1], work_events: [['work.taken_over', 1]] });
  // 原請求晚到時由資料庫擋下。
  expect(await post(page, first.path, first.body)).toMatchObject(refusal(409, 'VERSION_CONFLICT'));
  await unchanged(host, done, '晚到的原請求');
});

test('CUT-RELEASE 交還提交後中斷，查核原鍵後只續辦一次', async ({ open, signIn }) => {
  const host = await open();
  const user = await signIn(host, 'staff');
  const { page, posts } = user;
  await claim(user, host);
  await page.fill('#return-summary', '中斷前填寫的摘要');
  await host.send('cut', { action: 'release' });
  await page.click('#release-btn');
  await expect(app(page)).toContainText('上一個操作的結果尚未確認，請勿重新送出');
  const { key } = only(posts('release'));
  const after = await host.facts();
  expect(after.leases.at(-1)).toEqual([5, 'AI_RESUME_PENDING', host.staff]);
  expect(after).toMatchObject({ case: ['EMPLOYEE', host.staff, 1], work_events: [['work.taken_over', 1]] });
  await page.click('#recheck-btn');
  await expect(app(page)).toContainText('AI_ACTIVE　epoch 6');
  expect(only(posts('lease-evidence')).body).toEqual({ event_id: key, kind: 'RETURN', attempt_id: host.attempt, expected_epoch: 4 });
  expect(posts('release')).toHaveLength(1);
  expect(only(posts('return-to-ai')).body.ai_proposal).toEqual({ summary: '中斷前填寫的摘要', unresolved: [] });
  const done = await host.facts();
  expect(done).toMatchObject({ case: ['AI_AGENT', host.ai, 2], work_events: [['work.taken_over', 1], ['work.returned_to_ai', 2]] });
  expect(kinds(done)).toEqual(['REQUEST', 'QUEUE', 'CLAIM', 'RETURN', 'RESUME']);
});

test('CUT-RETURN 恢復 AI 提交後中斷，重讀原 Thread 確認', async ({ open, signIn }) => {
  const host = await open();
  const user = await signIn(host, 'staff');
  const { page, posts } = user;
  await claim(user, host);
  await host.send('cut', { action: 'return-to-ai' });
  await page.click('#release-btn');
  await expect(app(page)).toContainText('Work 操作查核中');
  const after = await host.facts();
  expect(after.leases.at(-1)).toEqual([6, 'AI_ACTIVE', host.ai]);
  expect(after).toMatchObject({ case: ['AI_AGENT', host.ai, 2] });
  await page.click('#recheck-btn');
  await expect(app(page)).toContainText('AI_ACTIVE　epoch 6');
  expect([posts('release').length, posts('return-to-ai').length]).toEqual([1, 1]);
  await unchanged(host, after, '查核');
});

test('CUT-RELOGIN-WORK 接手與交還各中斷一次，重登後用鍵盤從清單查回原工作', async ({ open, signIn }) => {
  const shop = await open();
  const user = await signIn(shop, 'staff');
  const { page, sent, posts } = user;
  const press = id => page.locator('#' + id).press('Enter');
  await page.setViewportSize({ width: 320, height: 800 });
  await queued(user, shop);
  for (const action of ['take-over', 'return-to-ai']) {
    const claim = action === 'take-over';
    const input = claim ? '重登前的接手原因' : '重登前的交還摘要';
    await page.fill(claim ? '#take-over-reason' : '#return-summary', input);
    if (!claim) await page.fill('#return-unresolved', '重登前的未完事項');
    await shop.send('cut', { action });
    await press(claim ? 'claim-btn' : 'release-btn');
    await expect(app(page)).toContainText('Work 操作查核中');
    const applied = await shop.facts();
    expect(applied.leases.at(-1)).toEqual(claim ? [4, 'HUMAN_ACTIVE', shop.staff] : [6, 'AI_ACTIVE', shop.ai]);
    expect(applied.work_events.at(-1)).toEqual(claim ? ['work.taken_over', 1] : ['work.returned_to_ai', 2]);
    await press('logout-btn');
    await expect(page.locator('#login-owner')).toBeVisible();
    await cleared(page, shop, [input, '重登前的未完事項']);
    await login(page);
    await press('open-works-btn');
    await press('open-work-' + shop.work);
    await expect(page.locator('#work-heading')).toBeFocused();
    await expect(page.locator('#work-heading')).toHaveText('Work 操作查核中');
    await expect(app(page)).not.toContainText(/重登前的/);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
    const start = sent.length;
    await press('recheck-btn');
    await expect(page.locator('#work-heading')).toHaveText('工作詳情');
    const status = '/v1/workbench/works/' + shop.work + '/status';
    expect(sent.slice(start).map(c => [c.method, c.path, c.status])).toEqual([
      ['GET', status, 200],
      ['GET', '/v1/threads/' + shop.thread + '/timeline', 200],
      ...(claim ? [['POST', '/v1/threads/' + shop.thread + '/takeover-evidence', 200]] : []),
      ['GET', status, 200],
    ]);
    if (claim) expect(only(posts('takeover-evidence')).body).toEqual({
      case_id: shop.case, work_id: shop.work, attempt_id: shop.attempt, owner_epoch: 4,
    });
    expect(posts(action)).toHaveLength(1);
    await unchanged(shop, applied, '重登後查核');
    await press('back-btn');
    await expect(page.locator('#open-work-' + shop.work)).toBeFocused();
    if (claim) {
      await press('open-work-' + shop.work);
      await press('open-thread-' + shop.thread);
      await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 4');
    }
  }
  expect(posts().map(c => c.action)).toEqual(['claim', 'take-over', 'takeover-evidence', 'release', 'return-to-ai']);
});

test('CUT-SWITCHED-WORK 交還失聯後同案換工作，從清單查核原工作不能冒認成功', async ({ open, signIn }) => {
  const shop = await open();
  const clerk = await signIn(shop, 'staff');
  const { page, sent, posts } = clerk;
  const press = id => page.locator('#' + id).press('Enter');
  await page.setViewportSize({ width: 320, height: 800 });
  await claim(clerk, shop);
  await shop.send('cut', { action: 'return-to-ai' });
  await press('release-btn');
  await expect(app(page)).toContainText('Work 操作查核中');
  const next = await shop.send('switch_running_work');
  const before = await shop.facts();
  expect(before.leases.at(-1)).toEqual([6, 'AI_ACTIVE', shop.ai]);
  expect(before.work_events.at(-1)).toEqual(['work.returned_to_ai', 2]);
  await press('back-btn');
  await expect(app(page)).toContainText('活動 Work：' + next);
  await press('back-btn');
  await press('open-works-btn');
  await press('open-work-' + shop.work);
  await expect(page.locator('#work-heading')).toHaveText('Work 操作查核中');
  const start = sent.length;
  await press('recheck-btn');
  await expect(page.locator('#work-heading')).toHaveText('工作詳情');
  await expect(page.locator('#work-error')).toContainText(/原租約.*無法確認/);
  await expect(app(page)).not.toContainText(/已交還|交還成功|查核暫時失敗/);
  const status = '/v1/workbench/works/' + shop.work + '/status';
  expect(sent.slice(start).map(c => [c.method, c.path, c.status])).toEqual([
    ['GET', status, 200], ['GET', '/v1/threads/' + shop.thread + '/timeline', 200], ['GET', status, 200],
  ]);
  expect((await sent[start + 1].response.json()).header.active_work.id).toBe(next);
  expect(await sent.at(-1).response.json()).toMatchObject({ work_id: shop.work, status: 'VERIFYING' });
  expect([posts('release').length, posts('return-to-ai').length]).toEqual([1, 1]);
  await press('back-btn');
  await expect(page.locator('#open-work-' + shop.work)).toBeFocused();
  await unchanged(shop, before, '換工作後查核交還');
});

// 送出轉接後看到結果尚未確認。中斷方式由各案例事先安排。
async function transferUnknown({ page, posts }, host) {
  await queued({ page }, host);
  await page.click('#transfer-submit');
  await expect(app(page)).toContainText('上一個操作的結果尚未確認，請勿重新送出');
  const { key, body, path } = only(posts('transfer'));
  expect(key).toMatch(UUID);
  return { key, body, path, evidence: { case_id: host.voice_case, session_id: host.voice, attempt_id: key } };
}

// 結果不明時，畫面不得顯示成功、失敗、衝突或確定未送出，也沒有其他可寫操作。
async function staysUnknown(page) {
  await expect(app(page)).toContainText('尚未查到這次轉接的紀錄');
  await expect(app(page)).not.toContainText(/已查核|轉接失敗|已送出轉接|THREAD_CONFLICT|CHANNEL_UNAVAILABLE|未送出/);
  await expect(page.locator('#actions-panel button')).toHaveCount(0);
}

test('CUT-TRANSFER 轉接提交後中斷，以原鍵查到實際狀態並恢復操作', async ({ open, signIn }) => {
  const host = await open();
  const user = await signIn(host, 'staff');
  const { page, posts } = user;
  await host.send('cut', { action: 'transfer' });
  const { key, body, path, evidence } = await transferUnknown(user, host);
  const after = await host.facts();
  expect(after.transfers).toEqual([[key, 'REQUESTED', 'TRANSFERRING']]);
  await page.click('#recheck-btn');
  await expect(app(page)).toContainText('上次轉接結果：已查核尚未接通（REQUESTED）');
  await expect(app(page)).not.toContainText('transfer_id');
  const checked = only(posts('transfer-evidence'));
  expect([checked.path, checked.body]).toEqual([`/v1/threads/${host.thread}/transfer-evidence`, evidence]);
  await unchanged(host, after, '查核');
  // 晚到的原請求與其他範圍的查核都不改變結果。
  expect(await post(page, path, body, key)).toMatchObject(refusal(409, 'THREAD_CONFLICT'));
  for (const change of [{ case_id: host.case }, { session_id: host.line }, { attempt_id: randomUUID() }]) {
    expect(await post(page, checked.path, { ...evidence, ...change })).toMatchObject({ status: null, connected: false });
  }
  const south = await signIn(host, 'south');
  expect(await post(south.page, checked.path, evidence)).toMatchObject(refusal(403, 'SCOPE_DENIED'));
  await unchanged(host, after, '晚到的原請求與他人查核');
  // 其他操作已恢復，轉接可繼續查核到接通。
  await page.click('#claim-btn');
  await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 4');
  await host.send('pbx', { state: 'RINGING' });
  await host.send('pbx', { state: 'BRIDGED_CONNECTED' });
  await page.click('#check-transfer-btn');
  await expect(app(page)).toContainText('上次轉接結果：已查核接通');
  expect((await host.facts()).transfers).toEqual([[key, 'CONNECTED', 'CLOSED']]);
  // 頁面只送出一次，另一次是上面模擬的晚到請求。
  expect(posts('transfer')).toHaveLength(2);
  expect(await host.send('provider')).toBe(1);
});

test('LOST-TRANSFER 轉接沒有送達，顯示尚未查到並由真人決定以同一鍵再送', async ({ open, signIn }) => {
  const host = await open();
  const user = await signIn(host, 'staff');
  const { page, posts } = user;
  await page.route('**/transfer', route => route.abort(), { times: 1 });
  const { key, body, path, evidence } = await transferUnknown(user, host);
  const before = await host.facts();
  expect(before.transfers).toEqual([]);
  for (let i = 0; i < 3; i++) {
    await redraw(page, () => page.click('#recheck-btn'));
    await staysUnknown(page);
  }
  expect(posts('transfer-evidence').map(c => c.body)).toEqual(Array(3).fill(evidence));
  expect(posts('transfer')).toHaveLength(1);
  await unchanged(host, before, '反覆查核');
  await page.click('#resend-transfer-btn');
  await expect(app(page)).toContainText('已送出轉接請求');
  await expect(page.locator('#claim-btn')).toBeVisible();
  const second = posts('transfer')[1];
  expect(posts('transfer')).toHaveLength(2);
  expect([second.key, second.body, second.status]).toEqual([key, body, 200]);
  const done = await host.facts();
  expect(done.transfers).toEqual([[key, 'REQUESTED', 'TRANSFERRING']]);
  // 原請求晚到時由資料庫擋下。
  expect(await post(page, path, body, key)).toMatchObject(refusal(409, 'THREAD_CONFLICT'));
  await unchanged(host, done, '晚到的原請求');
  expect(await host.send('provider')).toBe(1);
});

test('LATE-TRANSFER 再送前原請求已晚到，先以原鍵查到結果而不顯示衝突', async ({ open, signIn }) => {
  const host = await open();
  const user = await signIn(host, 'staff');
  const { page, posts } = user;
  await page.route('**/transfer', route => route.abort(), { times: 1 });
  const { key, body, path } = await transferUnknown(user, host);
  await page.click('#recheck-btn');
  await staysUnknown(page);
  expect(await post(page, path, body, key)).toMatchObject({ status: 200, attempt_id: key });
  const arrived = await host.facts();
  await page.click('#resend-transfer-btn');
  await expect(app(page)).toContainText('上次轉接結果：已查核尚未接通（REQUESTED）');
  await expect(app(page)).not.toContainText('THREAD_CONFLICT');
  expect(posts('transfer').map(c => [c.key, c.status])).toEqual([[key, undefined], [key, 200], [key, 409]]);
  await unchanged(host, arrived, '被拒的再送');
  expect(await host.send('provider')).toBe(1);
});

test('RETRY-TRANSFER 查核為 FAILED 後再次轉接使用新鍵並成立', async ({ open, signIn }) => {
  const host = await open();
  const user = await signIn(host, 'staff');
  const { page, posts } = user;
  await host.send('cut', { action: 'transfer' });
  const { key, body, path } = await transferUnknown(user, host);
  await host.send('pbx', { state: 'FAILED_NO_AGENT' });
  await page.click('#recheck-btn');
  await expect(app(page)).toContainText('上次轉接結果：已查核未接通（失敗）');
  const failed = await host.facts();
  expect(failed.transfers).toEqual([[key, 'FAILED', 'ACTIVE']]);
  // 通話已回到 ACTIVE，晚到的原請求仍被同一把鍵擋下。
  expect(await post(page, path, body, key)).toMatchObject(refusal(409, 'THREAD_CONFLICT'));
  await unchanged(host, failed, '失敗後晚到的原請求');
  await page.click('#transfer-submit');
  await expect(app(page)).toContainText('已送出轉接請求');
  const again = posts('transfer').at(-1);
  expect(again.key).toMatch(UUID);
  expect(again.key).not.toBe(key);
  expect((await host.facts()).transfers).toEqual([[key, 'FAILED', 'TRANSFERRING'], [again.key, 'REQUESTED', 'TRANSFERRING']]);
  expect(await host.send('provider')).toBe(2);
});

test('HALF-TRANSFER 轉接意圖提交失敗時供應商零受理，真人再送才成立', async ({ open, signIn }) => {
  // 呼叫供應商之前就提交失敗：沒有送出，真人再送才成立。
  const early = await open();
  const first = await signIn(early, 'staff');
  const before = await early.facts();
  await early.send('lose_commit', { stage: 'INTENT' });
  const lost = await transferUnknown(first, early);
  await first.page.click('#recheck-btn');
  await staysUnknown(first.page);
  await unchanged(early, before, '沒有提交的意圖');
  expect(await early.send('provider')).toBe(0);
  await first.page.click('#resend-transfer-btn');
  await expect(app(first.page)).toContainText('已送出轉接請求');
  expect(first.posts('transfer').map(c => [c.key, c.status])).toEqual([[lost.key, 503], [lost.key, 200]]);
  const sent = await early.facts();
  expect(sent).toMatchObject({ transfers: [[lost.key, 'REQUESTED', 'TRANSFERRING']], links: [[lost.key]] });
  expect(await post(first.page, lost.path, lost.body, lost.key)).toMatchObject(refusal(409, 'THREAD_CONFLICT'));
  await unchanged(early, sent, '晚到的原請求');
  expect(await early.send('provider')).toBe(1);
});

test('HALF-RESULT-TRANSFER 轉接受理後結果未落帳，以原鍵查回結果且不再送出', async ({ open, signIn }) => {
  // 供應商已受理，只有結果沒有落帳：查核補回結果，不再送出。
  const late = await open();
  const user = await signIn(late, 'staff');
  const { page, posts } = user;
  await late.send('lose_commit', { stage: 'RESULT' });
  const { key, body, path } = await transferUnknown(user, late);
  expect(await late.facts()).toMatchObject({ transfers: [[key, 'REQUESTED', 'TRANSFERRING']], links: [] });
  await page.click('#recheck-btn');
  await expect(app(page)).toContainText('上次轉接結果：已查核尚未接通（REQUESTED）');
  const settled = await late.facts();
  expect(settled.links).toEqual([[key]]);
  expect(await post(page, path, body, key)).toMatchObject(refusal(409, 'THREAD_CONFLICT'));
  await unchanged(late, settled, '晚到的原請求');
  await late.send('pbx', { state: 'RINGING' });
  await late.send('pbx', { state: 'BRIDGED_CONNECTED' });
  await page.click('#check-transfer-btn');
  await expect(app(page)).toContainText('上次轉接結果：已查核接通');
  expect(await late.facts()).toMatchObject({ transfers: [[key, 'CONNECTED', 'CLOSED']], links: [[key]] });
  expect(posts('transfer').map(c => c.status)).toEqual([503, 409]);
  expect(await late.send('provider')).toBe(1);
});

test('DOUBT-TRANSFER 轉接紀錄互相矛盾，查核與再送都維持尚未查到', async ({ open, signIn }) => {
  const host = await open();
  const user = await signIn(host, 'staff');
  const { page, posts } = user;
  await host.send('cut', { action: 'transfer' });
  const { key } = await transferUnknown(user, host);
  await host.send('contradict', { transfer: key });
  const before = await host.facts();
  await page.click('#recheck-btn');
  await staysUnknown(page);
  await redraw(page, () => page.click('#resend-transfer-btn'));
  await staysUnknown(page);
  expect(posts('transfer').map(c => c.key)).toEqual([key, key]);
  expect(posts('transfer')[1].status).toBe(409);
  await unchanged(host, before, '查核與再送');
  expect(await host.send('provider')).toBe(1);
});

test('RACE-01 兩個工作階段搶同一次接手，只有一方成功', async ({ open, signIn }) => {
  const host = await open();
  const users = { [host.staff]: await signIn(host, 'staff'), [host.colleague]: await signIn(host, 'colleague') };
  for (const user of Object.values(users)) await queued(user, host);
  // 兩個請求都到達主機後才一起交給 Application。
  await host.send('together', { action: 'claim', count: 2 });
  await Promise.all(Object.values(users).map(({ page }) => page.click('#claim-btn')));
  await expect.poll(async () => (await host.facts()).work_events).toEqual([['work.taken_over', 1]]);
  const facts = await host.facts();
  const owner = facts.leases.at(-1)[2];
  const winner = users[owner], loser = users[owner === host.staff ? host.colleague : host.staff];
  await expect(app(winner.page)).toContainText('HUMAN_ACTIVE　epoch 4');
  await expect(app(loser.page)).toContainText('THREAD_CONFLICT：對話狀態或證據不符，請重新讀取');
  expect(facts).toMatchObject({ case: ['EMPLOYEE', owner, 1], ownership: [[1, 'EXECUTION', owner], [1, 'REPLY', owner]] });
  expect(facts.leases).toHaveLength(4);
  expect(facts.leases[3]).toEqual([4, 'HUMAN_ACTIVE', owner]);
  expect(facts.lease_events.slice(2)).toEqual([['CLAIM', only(winner.posts('claim')).key, 4]]);
  expect(only(winner.posts('claim')).status).toBe(200);
  expect(loser.posts().map(c => [c.action, c.status])).toEqual([['claim', 409]]);
  await loser.page.click('#recheck-btn');
  await expect(app(loser.page)).toContainText(`Owner：${owner}`);
  await unchanged(host, facts, '落敗方重新讀取');
});

// 頁面目前提供的租約操作。其餘按鈕留在原位但不能按。
async function offers(page, ids) {
  for (const id of ['claim-btn', 'release-btn', 'reply-submit']) {
    const button = page.locator(`#${id}`);
    if (ids.includes(id)) await expect(button).toHaveAttribute('data-act');
    else await expect(button).toHaveAttribute('aria-disabled', 'true');
  }
}

test('STATE-01 租約不符時由伺服器拒絕，不登出也不寫入', async ({ open, signIn }) => {
  const host = await open();
  const thread = `/v1/threads/${host.thread}`;
  // 繞過頁面直接送出，核對伺服器在各種 epoch 與接手者的拒絕。
  const refused = async (user, action, expected_epoch, status, code, step) => {
    const before = await host.facts();
    const body = action === 'reply' ? { expected_epoch, causation_id: host.inbound, text: step } : { expected_epoch };
    expect(await post(user.page, `${thread}/${action}`, body, randomUUID()), step).toMatchObject(refusal(status, code));
    await unchanged(host, before, step);
  };
  // 畫面開啟後租約才變動，按鈕仍在，由伺服器拒絕後重試回到原 Thread。
  const stale = async (user, id, step) => {
    const before = await host.facts();
    await user.page.click(id);
    await expect(app(user.page), step).toContainText('THREAD_CONFLICT');
    expect(user.posts().at(-1).status, step).toBe(409);
    await unchanged(host, before, step);
    await user.page.click('#recheck-btn');
  };
  const colleague = await signIn(host, 'colleague');
  await queued(colleague, host);
  await offers(colleague.page, ['claim-btn']);
  await refused(colleague, 'release', 3, 409, 'THREAD_CONFLICT', '尚未接手就交還');
  await refused(colleague, 'reply', 3, 409, 'THREAD_CONFLICT', '尚未接手就回覆');

  const staff = await signIn(host, 'staff'), second = await signIn(host, 'staff');
  await claim(staff, host);
  await openThread(second.page, host);
  await expect(app(second.page)).toContainText('您已接手，可以回覆或交還');
  await offers(second.page, ['release-btn', 'reply-submit']);
  // 另一位員工已接手。
  await stale(colleague, '#claim-btn', '以舊 epoch 接手');
  await expect(app(colleague.page)).toContainText('已由其他人員接手');
  await offers(colleague.page, []);
  await refused(colleague, 'reply', 3, 409, 'THREAD_CONFLICT', '以舊 epoch 回覆');
  await refused(colleague, 'reply', 4, 409, 'THREAD_CONFLICT', '非接手者回覆');
  await refused(colleague, 'release', 4, 409, 'THREAD_CONFLICT', '非接手者交還');
  // epoch 有效但沒有這次認領的證據，仍是拒絕存取，不改成衝突。
  await refused(colleague, 'claim', 4, 403, 'SCOPE_DENIED', '其他人已接手後沒有證據的接手');
  await refused(staff, 'claim', 4, 403, 'SCOPE_DENIED', '本人已接手後沒有證據的接手');

  // 接手者本人在別處交還後，仍停在接手中的兩個畫面。
  expect(await post(staff.page, `${thread}/release`, { expected_epoch: 4 }, randomUUID())).toMatchObject({ status: 200, owner_epoch: 5 });
  await staff.page.fill('#reply-text', '交還後才送出的回覆');
  await stale(staff, '#reply-submit', '接手者以舊 epoch 回覆');
  await stale(second, '#release-btn', '接手者以舊 epoch 交還');
  for (const { page } of [staff, second]) {
    await expect(app(page)).toContainText('AI_RESUME_PENDING　epoch 5');
    await offers(page, []);
  }
});

test('STATE-DECISION-CHANGED 決定開啟後變更或由他人拒絕時舊畫面送出遭拒', async ({ open, signIn }) => {
  const { host: shop, user: manager } = await decisions({ open, signIn });
  const other = await signIn(shop, 'dev-merchant');
  await login(other.page);
  await other.page.click('#open-decisions-btn');
  // 每一輪先在兩個畫面開啟，再改變狀態，最後由舊畫面送出。
  const late = async (kind, change, label) => {
    const { page, posts } = manager;
    await openDecision(manager, shop, kind);
    await page.check('#decision-option-0');
    await change();
    const expected = await shop.facts();
    await page.click('#choose-btn');
    await expect(page.locator('#decision-notice'), label).toContainText('這次決定沒有成立');
    await expect(page.locator('#decision-status'), label).toContainText(label);
    await expect(page.locator('#choose-btn')).toHaveCount(0);
    expect(posts(deciding[kind][0]).at(-1).status, label).toBe(409);
    expect(await shop.facts(), label).toEqual(expected);
    await page.click('#back-btn');
    await expect(page.locator('#decisions-heading')).toBeVisible();
  };
  await late('booking', () => shop.send('revise'), '內容已變更');
  await late('refund', async () => {
    await openDecision(other, shop, 'refund');
    await optionFor(other.page, '維持原條件').click();
    await other.page.click('#choose-btn');
    await expect(other.page.locator('#decision-status')).toContainText('已拒絕');
    await expect(app(other.page)).toContainText('決定內容：維持原條件（由您決定）');
    expect(await decisionFacts(shop, 'refund')).toEqual({ ...undecided, status: 'REJECTED', option: 'KEEP_ORIGINAL' });
  }, '已拒絕');
  expect(await shop.send('finish_refund')).toBe(409);
  expect((await shop.facts()).refunds).toEqual([]);
});

test('STATE-DECISION-EXPIRED 退款決定開啟後過期，送出遭拒且不寫入', async ({ open, signIn }) => {
  const { host: expiring, user: slow } = await decisions({ open, signIn });
  await openDecision(slow, expiring, 'refund');
  await slow.page.check('#decision-option-0');
  await expiring.send('expire', { decision: expiring.refund });
  await slow.page.click('#choose-btn');
  await expect(slow.page.locator('#decision-notice')).toContainText('決策已過期');
  await expect(slow.page.locator('#decision-status')).toContainText('已過期');
  expect(await decisionFacts(expiring, 'refund')).toEqual(undecided);
});

test('STATE-DECISION-SWAPPED 退款選項對調與新版同意不誤示原決定，同主機續完成訂位第二版核准', async ({ open, signIn }) => {
  // 新版只把兩個選項的說明對調。舊畫面送不出去，重新開啟也不提供選項。
  const { host: swapped, user: reader } = await decisions({ open, signIn });
  await openDecision(reader, swapped, 'refund');
  await optionFor(reader.page, '維持原條件').click();
  await swapped.send('swap', { decision: swapped.refund });
  const recorded = await swapped.facts();
  await reader.page.click('#choose-btn');
  await expect(reader.page.locator('#decision-notice')).toContainText('這次決定沒有成立');
  for (const again of [false, true]) {
    if (again) {
      await reader.page.click('#back-btn');
      await reader.page.click(`#open-decision-${swapped.refund}`);
    }
    await expect(reader.page.locator('#decision-status')).toContainText('內容已變更');
    await expect(reader.page.locator('#decision-panel, #choose-btn')).toHaveCount(0);
  }
  expect(only(reader.posts('decide')).status).toBe(409);
  expect(await swapped.facts()).toEqual(recorded);
  expect(await decisionFacts(swapped, 'refund')).toEqual(undecided);
  // 這個新版另外取得同意。畫面不得把它的選項、決定人或下一步當成原試算的決定。
  await swapped.send('settle', { decision: swapped.refund });
  // 重讀前後的狀態文字相同，先標記舊標題，確定畫面已換過才核對。
  await reader.page.locator('#decision-heading').evaluate(el => { el.dataset.old = '1'; });
  await reader.page.click('#decision-refresh-btn');
  await expect(reader.page.locator('#decision-heading:not([data-old])')).toBeVisible();
  await expect(reader.page.locator('#decision-status')).toContainText('內容已變更');
  for (const claim of ['決定內容', '由您決定', '退款仍須旅客確認', '同意本次例外', '維持原條件']) {
    await expect(app(reader.page), claim).not.toContainText(claim);
  }
  expect(await swapped.send('finish_refund')).toBe(409);
  expect((await swapped.facts()).refunds).toEqual([]);
  await reader.page.click('#back-btn');
  await approveSecondVersion(reader, swapped, id => reader.page.click(`#${id}`));
});

// 訂位的新版換到同案另一個工作，或缺少原因所依據的內容，或旅客同意的報價本身換版且金額不同。
// 舊畫面送出後重讀，以及從清單重開，都仍是原來那一筆。
for (const [change, id, summary] of [
  ['move', 'STATE-DECISION-MOVE', '訂位決策換工作時拒絕且不阻擋同清單退款'],
  ['strip', 'STATE-DECISION-STRIP', '訂位決策缺內容時拒絕且不阻擋同清單退款'],
  ['requote', 'STATE-DECISION-REQUOTE', '訂位報價換版時拒絕且不阻擋同清單退款'],
]) {
  test(`${id} ${summary}`, async ({ open, signIn }) => {
    const { host: moved, user: clerk } = await decisions({ open, signIn });
    const { page } = clerk;
    await openDecision(clerk, moved, 'booking');
    await page.check('#decision-option-0');
    const [decision] = (await moved.facts()).decisions.filter(([, type]) => type === 'BOOKING_APPROVAL').at(-1);
    await moved.send(change, { decision });
    const kept = await moved.facts();
    await page.click('#choose-btn');
    await expect(page.locator('#decision-notice'), change).toContainText('這次決定沒有成立');
    for (const again of [false, true]) {
      if (again) {
        await page.click('#back-btn');
        await expect(page.locator('#decisions-list li'), change).toHaveCount(2);
        await expect(page.locator('#decisions-list'), change).not.toContainText('旅客已同意');
        await page.click(`#open-decision-${moved.booking}`);
      }
      await expect(page.locator('#decision-status'), change).toContainText('內容已變更');
      await expect(app(page), change).toContainText(moved.booking);
      await expect(app(page), change).toContainText('3600 TWD');
      await expect(page.locator('#decision-panel, #choose-btn'), change).toHaveCount(0);
    }
    expect(only(clerk.posts('approve')).status, change).toBe(409);
    expect(await moved.facts(), change).toEqual(kept);
    // 同一份清單的退款照常完成。
    await page.click('#back-btn');
    await openDecision(clerk, moved, 'refund');
    await optionFor(page, '同意本次例外').click();
    await page.click('#choose-btn');
    await expect(page.locator('#decision-status'), change).toContainText('已同意');
    expect(await decisionFacts(moved, 'refund'), change).toEqual({ status: 'APPROVED', option: 'APPROVE_EXCEPTION', approvals: 1 });
  });
}

// 在頁面的請求送達前，先由同一位員工的另一個工作階段改變租約。
async function overtake(page, other, action, path, body) {
  let result;
  await page.route(`**/${action}`, async route => {
    result = await post(other.page, path, body ?? route.request().postDataJSON(), randomUUID());
    await route.continue();
  }, { times: 1 });
  return () => result;
}

test('MOVED-TAKEOVER 併入 Work 前租約已變動，顯示衝突且不登出', async ({ open, signIn }) => {
  const host = await open();
  const user = await signIn(host, 'staff'), other = await signIn(host, 'staff');
  const { page, posts } = user;
  await queued(user, host);
  const moved = await overtake(page, other, 'take-over', `/v1/threads/${host.thread}/release`, { expected_epoch: 4 });
  await page.click('#claim-btn');
  await expect(app(page)).toContainText('VERSION_CONFLICT');
  expect(moved()).toMatchObject({ status: 200, owner_epoch: 5 });
  expect(only(posts('take-over')).status).toBe(409);
  const facts = await host.facts();
  expect(facts.leases.at(-1)).toEqual([5, 'AI_RESUME_PENDING', host.staff]);
  expect(facts).toMatchObject({ case: ['AI_AGENT', host.ai, 0], ownership: [], work_events: [] });
  await page.click('#recheck-btn');
  await expect(app(page)).toContainText('AI_RESUME_PENDING　epoch 5');
  expect(posts('take-over')).toHaveLength(1);
  await unchanged(host, facts, '衝突後重新讀取');
});

for (const [changed, id, desc] of [
  [false, 'MOVED-RETRY-SAME', '保留原工作'],
  [true, 'MOVED-RETRY-SWITCHED', '換工作'],
]) {
  test(`${id} 接手未送達且另一分頁交還後${desc}，409 後先讀租約再查本人事件`, async ({ open, signIn }) => {
    const shop = await open();
    const clerk = await signIn(shop, 'staff'), second = await signIn(shop, 'staff');
    const { page, posts, sent } = clerk;
    const press = id => page.locator('#' + id).press('Enter');
    await page.setViewportSize({ width: 320, height: 800 });
    await queued(clerk, shop);
    await page.route('**/take-over', route => route.abort(), { times: 1 });
    await press('claim-btn');
    await expect(app(page)).toContainText('Work 操作查核中');
    await press('recheck-btn');
    await expect(page.locator('#resend-take-over-btn')).toBeVisible();
    const thread = `/v1/threads/${shop.thread}`, work = `/v1/workbench/works/${shop.work}`;
    expect(await post(second.page, thread + '/release', { expected_epoch: 4 }, randomUUID()))
      .toMatchObject({ status: 200, owner_epoch: 5 });
    const active = changed ? await shop.send('switch_running_work') : shop.work;
    const previous = await shop.facts();
    expect(previous.work_events).toEqual([]);
    const start = sent.length;
    await press('resend-take-over-btn');
    await expect(app(page)).toContainText('AI_RESUME_PENDING　epoch 5');
    await expect(app(page)).toContainText(/原租約.*無法確認/);
    await expect(app(page)).toContainText('活動 Work：' + active);
    await expect(page.locator('#thread-heading')).toBeFocused();
    expect(sent.slice(start).map(c => [c.method, c.path, c.status])).toEqual([
      ['POST', work + '/take-over', 409], ['GET', work + '/status', 200],
      ['GET', thread + '/timeline', 200], ['POST', thread + '/takeover-evidence', 200],
      ['GET', thread + '/timeline', 200],
    ]);
    const [initial, retry] = posts('take-over');
    expect(posts('take-over')).toHaveLength(2);
    expect(initial.key).toMatch(UUID);
    expect([retry.key, retry.body]).toEqual([initial.key, initial.body]);
    expect((await sent[start + 2].response.json()).header.active_work.id).toBe(active);
    expect(posts('takeover-evidence').at(-1).body).toEqual({
      case_id: shop.case, work_id: shop.work, attempt_id: shop.attempt, owner_epoch: 4,
    });
    expect(await posts('takeover-evidence').at(-1).response.json()).toEqual({ verified: false });
    await press('back-btn');
    await press('open-works-btn');
    await press('open-work-' + shop.work);
    await expect(page.locator('#work-heading')).toHaveText('工作詳情');
    await expect(page.locator('#work-heading')).toBeFocused();
    await unchanged(shop, previous, '租約失效後查核及重開工作');
  });
}

test('MOVED-RETURN 恢復 AI 前租約已變動，顯示衝突且不登出', async ({ open, signIn }) => {
  const host = await open();
  const user = await signIn(host, 'staff'), other = await signIn(host, 'staff');
  const { page, posts } = user;
  await claim(user, host);
  const moved = await overtake(page, other, 'return-to-ai', `/v1/workbench/works/${host.work}/return-to-ai`);
  await page.click('#release-btn');
  await expect(app(page)).toContainText('VERSION_CONFLICT');
  expect(moved()).toMatchObject({ status: 200, owner_epoch: 6 });
  expect(only(posts('return-to-ai')).status).toBe(409);
  const facts = await host.facts();
  expect(facts).toMatchObject({ case: ['AI_AGENT', host.ai, 2],
    work_events: [['work.taken_over', 1], ['work.returned_to_ai', 2]] });
  await page.click('#recheck-btn');
  await expect(app(page)).toContainText('AI_ACTIVE　epoch 6');
  expect(posts('return-to-ai')).toHaveLength(1);
  await unchanged(host, facts, '衝突後重新讀取');
});

test('TRANSFER-BUSY 同一通話已由同事提出轉接，後到者顯示衝突且不登出', async ({ open, signIn }) => {
  const host = await open();
  const first = await signIn(host, 'staff'), second = await signIn(host, 'colleague');
  await queued(first, host);
  await queued(second, host);
  await first.page.click('#transfer-submit');
  await expect(app(first.page)).toContainText('已送出轉接請求');
  const before = await host.facts();
  await second.page.click('#transfer-submit');
  await expect(app(second.page)).toContainText('THREAD_CONFLICT');
  expect(only(second.posts('transfer')).status).toBe(409);
  await second.page.click('#recheck-btn');
  await expect(second.page.locator(`li[data-session-id="${host.voice}"]`)).toContainText('轉接中');
  await expect(second.page.locator('#transfer-submit')).toHaveCount(0);
  expect(only((await host.facts()).transfers).slice(1)).toEqual(['REQUESTED', 'TRANSFERRING']);
  await unchanged(host, before, '後到的轉接');
});

test('TRANSFER-OWNED 真人已接手的案件不能再由 AI 通話提出轉接', async ({ open, signIn }) => {
  const host = await open({ voice_case: 'own' });
  const user = await signIn(host, 'staff');
  const { page, posts } = user;
  await claim(user, host);
  const before = await host.facts();
  await page.click('#transfer-submit');
  await expect(app(page)).toContainText('THREAD_CONFLICT');
  expect(only(posts('transfer')).status).toBe(409);
  await unchanged(host, before, '被拒的轉接');
  await page.click('#recheck-btn');
  await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 4');
});

test('TENANT-01 其他租戶登入看不到也改不了本店 Thread', async ({ open, signIn }) => {
  const host = await open();
  const { page, sent } = await signIn(host, 'south');
  const before = await host.facts();
  await openThread(page, host);
  await expect(app(page)).toContainText('目前身分沒有這個範圍的存取權');
  const timeline = only(sent.filter(c => c.action === 'timeline'));
  expect(await timeline.response.json()).toMatchObject({ status: 403, code: 'SCOPE_DENIED' });
  await cleared(page, host);
  const thread = `/v1/threads/${host.thread}`, work = `/v1/workbench/works/${host.work}`;
  const lease = { thread_id: host.thread, attempt_id: host.attempt, owner_epoch: 3 };
  const key = '7c9e6679-7425-40de-944b-e07fc1f90ae7';
  // 需要租約的動作在他店查無租約，回 409。Work 在他店不存在，回 404。都沒有透露本店資料。
  for (const [path, body, status, code] of [
    [`${thread}/claim`, { expected_epoch: 3 }, 409, 'THREAD_CONFLICT'],
    [`${thread}/release`, { expected_epoch: 3 }, 409, 'THREAD_CONFLICT'],
    [`${thread}/reply`, { expected_epoch: 3, causation_id: host.inbound, text: '他店回覆' }, 409, 'THREAD_CONFLICT'],
    [`${thread}/transfer`, { session_id: host.voice }, 403, 'SCOPE_DENIED'],
    [`${work}/take-over`, { case_id: host.case, reason: '他店接手', expected_lease: lease }, 404, 'WORK_NOT_FOUND'],
  ]) {
    const result = await post(page, path, body, key);
    expect(result, path).toMatchObject(refusal(status, code));
    expect(JSON.stringify(result), path).not.toContain(host.tenant);
  }
  await unchanged(host, before, '他店請求');
});

for (const when of ['寫入', '讀取']) {
  test(`REVOKE-${when === '寫入' ? 'WRITE' : 'READ'} 據點成員被撤權後${when}，由正式 API 拒絕並清空畫面`, async ({ open, signIn }) => {
    const host = await open();
    const user = await signIn(host, 'staff');
    const { page, sent } = user;
    await claim(user, host);
    await page.fill('#reply-text', '撤權前輸入的內容');
    await host.send('revoke_membership');
    const before = await host.facts();
    await page.click(when === '寫入' ? '#reply-submit' : '#thread-refresh-btn');
    await expect(app(page)).toContainText('工作階段已被收回');
    expect(sent.at(-1)).toMatchObject({ action: when === '寫入' ? 'reply' : 'timeline', status: 403 });
    await cleared(page, host, ['撤權前輸入的內容']);
    // 登入憑證仍有效，但據點授權已撤，重新登入也讀不到。
    await openThread(page, host);
    await expect(app(page)).toContainText('工作階段已被收回');
    await cleared(page, host);
    await unchanged(host, before, '撤權後');
  });
}

for (const when of ['寫入', '讀取']) {
  test(`REVOKE-DECISION-${when === '寫入' ? 'WRITE' : 'READ'} 停在決定畫面時撤權後${when}，由正式 API 拒絕並清空畫面`, async ({ open, signIn }) => {
    const { host: shop, user: manager } = await decisions({ open, signIn });
    await openDecision(manager, shop, 'refund');
    const card = await manager.posts('challenge').at(-1).response.json();
    await manager.page.check('#decision-option-0');
    await shop.send('revoke_membership');
    const pending = await shop.facts();
    await manager.page.click(when === '寫入' ? '#choose-btn' : '#decision-refresh-btn');
    await expect(app(manager.page)).toContainText('工作階段已被收回');
    expect(manager.sent.at(-1)).toMatchObject({ action: when === '寫入' ? 'decide' : 'challenge', status: 403 });
    await cleared(manager.page, shop, [card.reason, card.evidence_summary, card.payload_hash]);
    expect(await shop.facts()).toEqual(pending);
    expect(await decisionFacts(shop, 'refund')).toEqual(undecided);
  });
}

test('REVOKE-SESSION 登入被撤銷後寫入，回到登入畫面', async ({ open, signIn }) => {
  const host = await open();
  const user = await signIn(host, 'staff');
  const { page, sent } = user;
  await claim(user, host);
  await page.fill('#reply-text', '撤銷前輸入的內容');
  await host.send('revoke_session', { token: 'staff' });
  const before = await host.facts();
  await page.click('#reply-submit');
  await expect(app(page)).toContainText('登入逾時');
  expect(sent.at(-1)).toMatchObject({ action: 'reply', status: 401 });
  await cleared(page, host, ['撤銷前輸入的內容']);
  await redraw(page, () => login(page));
  await expect(app(page)).toContainText('登入逾時');
  await unchanged(host, before, '登入撤銷後');
});

test('SCOPE-01 沒有寫入權限時不能操作，伺服器也拒絕', async ({ open, signIn }) => {
  const host = await open();
  const reader = await signIn(host, 'reader');
  await queued(reader, host);
  await expect(app(reader.page)).toContainText('目前身分或狀態沒有可操作的項目');
  await expect(reader.page.locator('#actions-panel button')).toHaveCount(0);
  const before = await host.facts();
  const thread = `/v1/threads/${host.thread}`;
  for (const [path, body] of [
    [`${thread}/claim`, { expected_epoch: 3 }], [`${thread}/release`, { expected_epoch: 3 }],
    [`${thread}/reply`, { expected_epoch: 3, causation_id: host.inbound, text: '唯讀回覆' }],
    [`${thread}/transfer`, { session_id: host.voice }],
    [`/v1/workbench/works/${host.work}/take-over`, { case_id: host.case, reason: '唯讀接手' }],
    [`${thread}/takeover-evidence`, { case_id: host.case, work_id: host.work, attempt_id: host.attempt, owner_epoch: 4 }],
  ]) {
    expect(await post(reader.page, path, body, '7c9e6679-7425-40de-944b-e07fc1f90ae7'), path)
      .toMatchObject(refusal(403, 'SCOPE_DENIED'));
  }
  // 畫面已開啟後才失去寫入權限，按鈕仍在，由伺服器拒絕。
  const { context, page, posts } = await signIn(host, 'staff');
  await queued({ page }, host);
  await context.setExtraHTTPHeaders({ Authorization: 'Bearer reader' });
  await page.click('#claim-btn');
  await expect(app(page)).toContainText('目前身分沒有這個範圍的存取權');
  expect(only(posts()).status).toBe(403);
  await cleared(page, host);
  await unchanged(host, before, '沒有寫入權限時');
});

// 合成伺服器與正式回應的逐層欄位差異。timeline 的陣列以渠道或事件種類配對。
function differences(formal, synthetic, path) {
  const kind = v => v === null ? 'null' : Array.isArray(v) ? 'array' : typeof v;
  if (kind(formal) !== kind(synthetic)) {
    // timeline 的值隨情境有無，不同情境的 null 不是欄位差異。
    return path.startsWith('timeline') && [formal, synthetic].includes(null) ? [] :
      [`${path}：正式 ${kind(formal)}，合成 ${kind(synthetic)}`];
  }
  if (kind(formal) === 'array') {
    const name = v => v?.event_type ?? v?.channel_type;
    return synthetic.flatMap(item => {
      const same = name(item) && formal.find(other => name(other) === name(item));
      return same ? differences(same, item, `${path}.${name(item)}`) : [];
    });
  }
  if (kind(formal) !== 'object') return [];
  const extra = (a, b) => Object.keys(a).filter(key => !(key in b));
  return [...extra(formal, synthetic).map(key => `${path}.${key}：只有正式回應有`),
    ...extra(synthetic, formal).map(key => `${path}.${key}：只有合成回應有`),
    ...Object.keys(formal).filter(key => key in synthetic).flatMap(key => differences(formal[key], synthetic[key], `${path}.${key}`))];
}

test('SHAPE-01 合成伺服器的狀態碼、標頭與欄位和正式 API 一致', async ({ open, signIn }) => {
  const host = await open();
  const user = await signIn(host, 'staff');
  const { page, sent } = user;
  await claim(user, host);
  for (const view of ['citations', 'receipts', 'audio']) {
    await page.click(`#view-${view}-btn`);
    await expect(page.locator(`#${view}-heading`)).toBeVisible();
    await page.click('#back-btn');
    await expect(page.locator(`#view-${view}-btn`)).toBeVisible();
  }
  await page.fill('#reply-text', '比對欄位');
  await page.click('#reply-submit');
  await expect(page.locator('li.event')).toHaveCount(2);
  await page.click('#transfer-submit');
  await page.click('#check-transfer-btn');
  await expect(app(page)).toContainText('已查核尚未接通');
  await redraw(page, () => page.click('#thread-refresh-btn'));
  await page.click('#release-btn');
  await expect(app(page)).toContainText('AI_ACTIVE　epoch 6');
  // 同一組動作與拒絕情境，依序送給合成伺服器。
  const scenario = new Scenario();
  const server = await startServer(scenario);
  try {
    const claimKey = sent.find(c => c.action === 'claim').key, replyKey = sent.find(c => c.action === 'reply').key;
    const swap = { [host.thread]: ID.thread, [host.case]: ID.case, [host.voice_case]: ID.voiceCase, [host.work]: ID.work, [host.attempt]: ID.attempt,
      [host.inbound]: ID.inbound, [host.voice]: scenario.sessions.find(s => s.channel_type === 'VOICE').session_id };
    const translate = value => value === undefined ? undefined : JSON.parse(Object.entries(swap)
      .reduce((text, [from, to]) => text.replaceAll(from, to), JSON.stringify(value)));
    const shift = body => {
      // 合成情境從 epoch 2 開始，正式資料從 epoch 3 開始。
      const copy = translate(body);
      if (copy?.expected_epoch) copy.expected_epoch -= 1;
      if (copy?.expected_lease) copy.expected_lease.owner_epoch -= 1;
      if (copy?.owner_epoch) copy.owner_epoch -= 1;
      return copy;
    };
    // 時間線除了欄位，也比對租約與語音會話的狀態值。
    const states = ({ header, sessions }) => {
      const voice = sessions?.find(s => s.channel_type === 'VOICE');
      return header && [header.ownership.state, header.ownership.human_connected, voice.raw_status, voice.connection_status].join();
    };
    const compare = async (label, formal, method, path, key, body) => {
      const copy = shift(body);
      const response = await fetch(server.url + translate(path), { method, body: copy && JSON.stringify(copy),
        headers: key ? { 'Idempotency-Key': key } : {} });
      const json = await response.json();
      return [...['status', 'content-type', 'x-trace-id'].flatMap(name => {
        const values = [formal[name], name === 'status' ? response.status : response.headers.get(name)];
        const [a, b] = name === 'x-trace-id' ? values.map(value => UUID.test(value)) : values;
        return a === b ? [] : [`${label} ${name}：正式 ${a}，合成 ${b}`];
      }), ...(states(formal.json) === states(json) ? [] : [`${label} 狀態：正式 ${states(formal.json)}，合成 ${states(json)}`]),
      // 錯誤代碼、查核結論與轉接的鍵也要相同。
      ...['code', 'verified', 'connected', 'attempt_id'].flatMap(name => formal.json[name] === json[name] ? [] :
        [`${label} ${name}：正式 ${formal.json[name]}，合成 ${json[name]}`]),
      // work_events 以 Work 識別值為鍵，先換成合成伺服器的識別值再比對。
      ...differences(translate(formal.json), json, label)];
    };
    const found = [];
    for (const { action, method, path, key, body, response } of [...sent]) {
      found.push(...await compare(action, { status: response.status(), ...response.headers(), json: await response.json() },
        method, path, key, body));
    }
    const thread = `/v1/threads/${host.thread}`;
    const { key: transferKey } = sent.find(c => c.action === 'transfer');
    const transferred = { case_id: host.voice_case, session_id: host.voice, attempt_id: transferKey };
    const takeover = { case_id: host.case, work_id: host.work, attempt_id: host.attempt, owner_epoch: 4 };
    for (const [label, path, body, key] of [
      ['查核併入 Work', `${thread}/takeover-evidence`, takeover],
      ['以別的 epoch 查核併入 Work', `${thread}/takeover-evidence`, { ...takeover, owner_epoch: 5 }],
      ['以別的 attempt 查核併入 Work', `${thread}/takeover-evidence`, { ...takeover, attempt_id: randomUUID() }],
      ['查核併入 Work 缺欄位', `${thread}/takeover-evidence`, { ...takeover, work_id: undefined }],
      ['重送 claim', `${thread}/claim`, { expected_epoch: 3 }, claimKey],
      ['重送 reply', `${thread}/reply`, { expected_epoch: 4, causation_id: host.inbound, text: '比對欄位' }, replyKey],
      ['非標準 UUID 的鍵', `${thread}/claim`, { expected_epoch: 6 }, 'not-a-uuid'],
      ['空白回覆', `${thread}/reply`, { expected_epoch: 6, causation_id: host.inbound, text: ' ' }, replyKey],
      ['轉接中再轉接', `${thread}/transfer`, { session_id: host.voice }, randomUUID()],
      ['重送 transfer', `${thread}/transfer`, { session_id: host.voice }, transferKey],
      ['轉接缺少鍵', `${thread}/transfer`, { session_id: host.voice }],
      ['轉接使用非標準 UUID 的鍵', `${thread}/transfer`, { session_id: host.voice }, 'not-a-uuid'],
      ['轉接未知會話', `${thread}/transfer`, { session_id: randomUUID() }, randomUUID()],
      ['查核未知的轉接', `${thread}/transfer-evidence`, { ...transferred, attempt_id: randomUUID() }],
      ['以別的 Case 查核轉接', `${thread}/transfer-evidence`, { ...transferred, case_id: host.case }],
      ['查核轉接缺欄位', `${thread}/transfer-evidence`, { ...transferred, case_id: undefined }],
      ['交還後回覆', `${thread}/reply`, { expected_epoch: 6, causation_id: host.inbound, text: '已交還' }, randomUUID()],
      ['交還後再交還', `${thread}/release`, { expected_epoch: 6 }, randomUUID()],
      ['交還後沒有新認領就再接手', `${thread}/claim`, { expected_epoch: 6 }, randomUUID()],
      ['已交還後接手 Work', `/v1/workbench/works/${host.work}/take-over`, { case_id: host.case, reason: 'inbox',
        expected_lease: { thread_id: host.thread, attempt_id: host.attempt, owner_epoch: 4 } }],
      ['已交還後再恢復 AI', `/v1/workbench/works/${host.work}/return-to-ai`, { case_id: host.case, ai_proposal: {},
        expected_lease: { thread_id: host.thread, attempt_id: host.attempt, owner_epoch: 5 } }],
    ]) {
      await post(page, path, body, key);
      const entry = sent.at(-1);
      await expect.poll(() => !!entry.response).toBe(true);
      const { response } = entry;
      found.push(...await compare(label, { status: response.status(), ...response.headers(), json: await response.json() },
        'POST', path, key, body));
    }
    expect([...new Set(found)]).toEqual([]);
  } finally {
    await server.close();
  }
});

test('SHAPE-DECISION 合成伺服器決定 API 的 JSON 欄位與收據業務狀態和正式 API 一致', async ({ open, signIn }) => {
  const server = await startServer(new Scenario());
  try {
    const found = [];
    // 決定的清單、內容、收據與已處理狀態。quote 與 quote_id 沿用旅客確認的欄位，頁面不使用，不列入比對。
    const { host: shop, user: manager } = await decisions({ open, signIn });
    for (const kind of ['refund', 'booking']) {
      await openDecision(manager, shop, kind);
      await manager.page.check('#decision-option-0');
      await manager.page.click('#choose-btn');
      await expect(manager.page.locator('#decision-status')).toContainText('已同意');
      await manager.page.click('#back-btn');
    }
    await expect(manager.page.locator('#decisions-empty')).toBeVisible();
    const decide = async (method, path, headers = {}, body) => (await fetch(server.url + path, { method, headers, body: body && JSON.stringify(body) })).json();
    const formal = async (action, part, at = 0) => {
      const { quote, quote_id, ...json } = await manager.sent.filter(c => c.action === action && c.path.includes(part)).at(at).response.json();
      return json;
    };
    const listed = await decide('GET', '/v1/decisions');
    found.push(...differences((await formal('decisions', '')).items[0], listed.items[0], 'decisions.items'));
    for (const kind of ['refund', 'booking']) {
      const path = `/v1/${kind}s/${DECISION[kind]}`, [action, option] = deciding[kind];
      const { nonce, ...card } = await decide('POST', `${path}/challenge`, {}, {});
      found.push(...differences(await formal('challenge', shop[kind]), { ...card, nonce }, `${kind}.challenge`));
      const receipt = await decide('POST', `${path}/${action}`, { 'Idempotency-Key': randomUUID(), 'X-Approval-Nonce': nonce },
        { id: card.id, revision: card.revision, payload_hash: card.payload_hash, option });
      const accepted = await formal(action, shop[kind]);
      found.push(...differences(accepted, receipt, `${kind}.${action}`), ...(accepted.status === receipt.status ? [] : [`${kind} 收據狀態不同`]));
      found.push(...differences(await formal('challenge', shop[kind], -1), await decide('POST', `${path}/challenge`, {}, {}), `${kind} 已處理`));
    }
    expect([...new Set(found)]).toEqual([]);
  } finally {
    await server.close();
  }
});

// 以下為窄螢幕觸控案例，由 playwright.api.config.mjs 的 -touch 專案執行。觸控由瀏覽器自動化介面送出，
// 不是手指操作實體螢幕。

// 記錄瀏覽器實際派送的事件。id 是落點所在的按鈕（含目前不能操作的按鈕），落在按鈕以外時為空字串。
async function watchTouch(page) {
  await page.evaluate(() => {
    window.touchLog = [];
    for (const type of ['touchstart', 'touchend', 'pointerdown', 'click']) {
      document.addEventListener(type, event => window.touchLog.push({ type, trusted: event.isTrusted,
        pointer: event.pointerType, fingers: event.changedTouches?.length,
        id: event.target.closest('button')?.id ?? '' }), { capture: true, passive: true });
    }
  });
}

// 執行 act 並等到 count 次操作都產生最後的事件，回傳這段期間的事件。
async function touches(page, act, count = 1, last = 'click') {
  const from = await page.evaluate(() => window.touchLog.length);
  const log = () => page.evaluate(start => window.touchLog.slice(start), from);
  await act();
  await expect.poll(async () => (await log()).filter(e => e.type === last).length, { message: `應產生 ${last}` }).toBe(count);
  return log();
}

// 每次觸控都是瀏覽器派送的單指 touchstart、touchend 與 click，而且都落在指定按鈕。
function touched(events, id, count = 1) {
  for (const type of ['touchstart', 'touchend', 'click']) {
    expect(events.filter(e => e.type === type).map(e => [e.id, e.trusted, e.fingers ?? 1]), `${id} ${type}`)
      .toEqual(Array(count).fill([id, true, 1]));
  }
}

async function tap(page, id, options) {
  const events = await touches(page, () => page.tap(`#${id}`, options));
  touched(events, id);
  return events;
}

async function type(page, id, value) {
  await page.tap(`#${id}`);
  await expect(page.locator(`#${id}`)).toBeFocused();
  await page.keyboard.insertText(value);
  await expect(page.locator(`#${id}`)).toHaveValue(value);
}

async function tapThread(user, host) {
  const { page } = user;
  await watchTouch(page);
  await type(page, 'login-owner', 'staff');
  await tap(page, 'login-btn');
  await type(page, 'thread-id-input', host.thread);
  await tap(page, 'open-thread-btn');
  await expect(app(page)).toContainText('HUMAN_QUEUED　epoch 3');
}

// 按鈕中心在目前視窗的座標。
async function center(page, id) {
  await page.locator(`#${id}`).scrollIntoViewIfNeeded();
  const { x, y, width, height } = await page.locator(`#${id}`).boundingBox();
  return [x + width / 2, y + height / 2];
}

// 捲動到按鈕盡量靠近視窗的指定高度，回傳按鈕內最接近該高度的座標。頁尾附近可能捲不到中心對齊。
async function pointAt(page, id, y) {
  await page.locator(`#${id}`).evaluate((el, target) => {
    const { top, height } = el.getBoundingClientRect();
    window.scrollBy(0, top + height / 2 - target);
  }, y);
  const box = await page.locator(`#${id}`).boundingBox();
  return [box.x + box.width / 2, Math.min(Math.max(y, box.y + 6), box.y + box.height - 6)];
}

// 等到所有請求都有結果，而且一段時間內沒有新的請求。
async function quiet({ page, sent }) {
  await expect.poll(async () => {
    const before = sent.length;
    await page.waitForTimeout(150);
    return sent.length === before && sent.every(c => c.status || c.request.failure());
  }, { message: '請求應全部結束' }).toBe(true);
}

// 請求先停在瀏覽器，連點全部落在同一個按鈕之後才一起放行，因此每一下都發生在結果回來之前。
// 頁面若多送出請求，會一併放行並留在 sent 與資料庫。
async function tapRapidly(user, id, action, first = route => route.continue()) {
  const { page } = user;
  let release, seen = 0;
  const held = new Promise(resolve => { release = resolve; });
  await page.route(url => url.pathname.endsWith(`/${action}`), async route => {
    const act = seen++ ? r => r.continue() : first;
    await held;
    await act(route);
  });
  const [x, y] = await center(page, id);
  const events = await touches(page, async () => {
    for (let i = 0; i < 4; i++) await page.touchscreen.tap(x, y);
  }, 4);
  touched(events, id, 4);
  await expect.poll(() => seen).toBeGreaterThan(0);
  release();
  await quiet(user);
}

const WRITES = ['claim', 'take-over', 'reply', 'transfer', 'release', 'return-to-ai'];
const writes = posts => posts().map(c => c.action).filter(action => WRITES.includes(action));

// 沒有確認之前，畫面不得出現已送出、接通或失敗的結論。
const unconfirmed = page => expect(app(page)).not.toContainText(/已查核|轉接失敗|已送出轉接|未送出/);

test('TOUCH-ENV 窄螢幕觸控環境、事件來源與按鈕可操作範圍', async ({ browser, open, signIn }, testInfo) => {
  const host = await open();
  const user = await signIn(host, 'staff');
  const { page } = user;
  const name = browser.browserType().name();
  expect(testInfo.project.name).toBe(`${name}-touch`);
  const environment = await page.evaluate(() => ({ width: innerWidth, height: innerHeight, scale: devicePixelRatio,
    touch: 'ontouchstart' in window, points: navigator.maxTouchPoints, coarse: matchMedia('(pointer: coarse)').matches }));
  testInfo.annotations.push({ type: 'browser', description: `${name} ${browser.version()} ${JSON.stringify(environment)}` });
  expect(environment).toMatchObject({ width: 320, height: 568, scale: 2, touch: true });
  await tapThread(user, host);

  // 觸控與滑鼠由事件分辨得出來，沒有啟用觸控的環境不能 tap。
  const describe = events => events.map(e => `${e.type}${e.pointer ? `(${e.pointer})` : ''}`).join(' ');
  let finger, mouse;
  await redraw(page, async () => { finger = await tap(page, 'thread-refresh-btn'); });
  await redraw(page, async () => { mouse = await touches(page, () => page.click('#thread-refresh-btn')); });
  testInfo.annotations.push({ type: 'tap', description: describe(finger) }, { type: 'mouse', description: describe(mouse) });
  expect(mouse.filter(e => e.type.startsWith('touch'))).toEqual([]);
  const desktop = await browser.newContext({ hasTouch: false, isMobile: false });
  await expect((await desktop.newPage()).tap('body')).rejects.toThrow('does not support tap');
  await desktop.close();

  // 每個按鈕都能完整捲入畫面，寬高至少 24 px，中心與四邊內側都點得到自己。
  await tap(page, 'transfer-submit');
  await expect(app(page)).toContainText('已送出轉接請求');
  await tap(page, 'claim-btn');
  await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 4');
  const sizes = [];
  for (const button of await page.locator('[data-act]').all()) {
    await button.scrollIntoViewIfNeeded();
    const { id, box, hits } = await button.evaluate(el => {
      const { left, top, right, bottom, width, height } = el.getBoundingClientRect();
      const [x, y] = [left + width / 2, top + height / 2];
      return { id: el.id, box: { left, top, right, bottom, width, height },
        hits: [[x, y], [left + 3, y], [right - 3, y], [x, top + 3], [x, bottom - 3]].map(p => document.elementFromPoint(...p) === el) };
    });
    expect(hits, `${id} 的中心與四邊`).toEqual(Array(5).fill(true));
    // 捲動停在整數像素，按鈕邊界可能有小數。
    expect(Math.min(box.left, box.top, 320 - box.right, 568 - box.bottom), `${id} 應完整在畫面內`).toBeGreaterThan(-1);
    expect(Math.min(box.width, box.height), `${id} 的寬高`).toBeGreaterThanOrEqual(24);
    sizes.push([Math.round(box.height), Math.round(box.width), id]);
  }
  expect(sizes.map(([, , id]) => id)).toEqual(expect.arrayContaining(['release-btn', 'reply-submit', 'check-transfer-btn', 'thread-refresh-btn']));
  const [height, width, id] = sizes.sort((a, b) => a[0] - b[0])[0];
  testInfo.annotations.push({ type: 'target', description: `${sizes.length} 個按鈕，最矮 ${id} ${width}x${height}` });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
  const { width: w, height: h } = await page.locator('#thread-refresh-btn').boundingBox();
  for (const position of [{ x: 3, y: h / 2 }, { x: w - 3, y: h / 2 }, { x: w / 2, y: 3 }, { x: w / 2, y: h - 3 }]) {
    await redraw(page, () => tap(page, 'thread-refresh-btn', { position }));
  }
  await tap(page, 'back-btn');
  await test.step('窄螢幕續填交代，從原工作開啟對話與通知再返回', () => reviewProposalDraft(user, true, host));
});

test('TOUCH-FLOW 只用觸控接手、回覆、轉接查核與交還，每次寫入連點四下都只成立一筆', async ({ open, signIn }, testInfo) => {
  const timer = createStepTimer(testInfo);
  try {
    const host = await timer.run('db_init', () => open());
    const user = await timer.run('sign_in', () => signIn(host, 'staff'));
    const { page, posts } = user;
    let reply, key;

    await timer.run('login_thread', () => tapThread(user, host));

    await timer.run('claim', async () => {
      await tapRapidly(user, 'claim-btn', 'claim');
      await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 4');
    });

    await timer.run('reply', async () => {
      await type(page, 'reply-text', '已為您查核保留');
      await tapRapidly(user, 'reply-submit', 'reply');
      await expect(page.locator('li.event')).toHaveCount(2);
    });

    await timer.run('transfer_check', async () => {
      await tapRapidly(user, 'transfer-submit', 'transfer');
      await expect(app(page)).toContainText('已送出轉接請求');
      await expect(app(page)).toContainText('尚未接通');
      reply = only(posts('reply'));
      const transfer = only(posts('transfer'));
      key = transfer.key;
      const { body } = transfer;
      expect(key).toMatch(UUID);
      expect(body).toEqual({ session_id: host.voice });
      for (const [state, text] of [[null, '尚未接通（REQUESTED'], ['RINGING', '尚未接通（RINGING'], ['BRIDGED_CONNECTED', '接通']]) {
        if (state) await host.send('pbx', { state });
        await tapRapidly(user, 'check-transfer-btn', 'transfer-evidence');
        await expect(app(page)).toContainText(`已查核${text}`);
      }
      for (const { body: checked } of posts('transfer-evidence')) {
        expect(checked).toEqual({ case_id: host.voice_case, session_id: host.voice, attempt_id: key });
      }
    });

    await timer.run('release', async () => {
      await type(page, 'return-summary', '已改期，待系統確認');
      await tapRapidly(user, 'release-btn', 'release');
      await expect(app(page)).toContainText('AI_ACTIVE　epoch 6');
      expect(writes(posts)).toEqual(['claim', 'take-over', 'reply', 'transfer', 'release', 'return-to-ai']);
      expect(posts().every(c => c.status === 200)).toBe(true);
      const facts = await host.facts();
      expect(facts).toMatchObject({ case: ['AI_AGENT', host.ai, 2], work_events: [['work.taken_over', 1], ['work.returned_to_ai', 2]],
        replies: [[reply.key, 4, host.staff]], reply_outbox: [[reply.key, true]], queued: [[reply.key, 4, '已為您查核保留', true]],
        transfers: [[key, 'CONNECTED', 'CLOSED']], links: [[key]] });
      expect(kinds(facts)).toEqual(['REQUEST', 'QUEUE', 'CLAIM', 'RETURN', 'RESUME']);
      expect(await host.send('provider')).toBe(1);
    });
  } finally {
    timer.finish();
  }
});

test('TOUCH-DECISION-FLOW 只用觸控完成退款與訂位決定，每次寫入連點四下都只成立一筆', async ({ open, signIn }) => {
  const shop = await open({ kind: 'decisions' });
  const manager = await signIn(shop, 'dev-merchant');
  const { page: phone, posts: sentBy } = manager;
  await watchTouch(phone);
  await type(phone, 'login-owner', 'staff');
  await tap(phone, 'login-btn');
  await tap(phone, 'open-decisions-btn');
  await expect(phone.locator('#decisions-list li')).toHaveCount(2);
  for (const kind of ['refund', 'booking']) {
    await tap(phone, `open-decision-${shop[kind]}`);
    await expect(phone.locator('#choose-btn')).toBeVisible();
    expect(await phone.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
    await phone.tap('#decision-option-0');
    await expect(phone.locator('#decision-option-0')).toBeChecked();
    await tapRapidly(manager, 'choose-btn', deciding[kind][0]);
    await expect(phone.locator('#decision-status')).toContainText('已同意');
    await submitted(manager, shop, kind);
    await tap(phone, 'back-btn');
  }
  await expect(phone.locator('#decisions-empty')).toBeVisible();
  expect(sentBy().map(c => c.action).filter(action => action !== 'challenge')).toEqual(['decide', 'approve']);
  expect(await shop.send('finish_refund')).toBe(200);
  expect((await shop.facts()).refunds).toEqual(['SUCCEEDED']);
});

test('TOUCH-OPS 受管營運報表、方案交辦、改善決定、觀察期控制、原操作查核與支援票（320px 觸控）', async ({ open, signIn }) => {
  await operationsFlow({ open, signIn }, { touch: true });
});

test('TOUCH-DECISION-RENEW 只用觸控完成訂位決策換成相同內容的第二版', async ({ open, signIn }) => {
  const shop = await open({ kind: 'decisions' });
  const manager = await signIn(shop, 'dev-merchant');
  const { page: phone } = manager;
  await watchTouch(phone);
  await type(phone, 'login-owner', 'staff');
  await tap(phone, 'login-btn');
  await tap(phone, 'open-decisions-btn');
  await approveSecondVersion(manager, shop, id => id === 'decision-option-0' ? phone.tap(`#${id}`) : tap(phone, id));
  expect(await phone.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
  await test.info().attach('TOUCH-DECISION-RENEW-booking-v2-320.png',
    { body: await phone.screenshot({ fullPage: true, scale: 'css' }), contentType: 'image/png' });
});

test('TOUCH-TRAVELER 觸控旅客本人與店長核對同一張訂單', async ({ open, signIn }) => {
  await travelerBooking({ open, signIn }, true);
});

test('TOUCH-MERCHANT-CONTROLS 觸控商家工作台設定、渠道連線、持續授權規則與導入', async ({ open, signIn }) => {
  await merchantControls({ open, signIn }, true);
});

test('TOUCH-MERCHANT-DOCS 觸控商家受管文件對帳、題庫補測與撤回遺失回應', async ({ open, signIn }) => {
  await merchantDocuments({ open, signIn }, true);
});

// 連點送出轉接後看到結果尚未確認。中斷方式由各案例事先安排。
async function tapTransferUnknown(user, host, first) {
  const { page, posts } = user;
  await tapThread(user, host);
  await tapRapidly(user, 'transfer-submit', 'transfer', first);
  await expect(app(page)).toContainText('上一個操作的結果尚未確認，請勿重新送出');
  await unconfirmed(page);
  const { key, body, path } = only(posts('transfer'));
  expect(key).toMatch(UUID);
  return { key, body, path, evidence: { case_id: host.voice_case, session_id: host.voice, attempt_id: key } };
}

test('TOUCH-CUT 轉接受理後回應中斷，連點只受理一次，以原鍵查核到接通', async ({ open, signIn }) => {
  const host = await open();
  const user = await signIn(host, 'staff');
  const { page, posts } = user;
  await host.send('cut', { action: 'transfer' });
  const { key, body, path, evidence } = await tapTransferUnknown(user, host);
  const after = await host.facts();
  expect(after).toMatchObject({ transfers: [[key, 'REQUESTED', 'TRANSFERRING']], links: [[key]] });
  expect(await host.send('provider')).toBe(1);
  await tapRapidly(user, 'recheck-btn', 'timeline');
  await expect(app(page)).toContainText('上次轉接結果：已查核尚未接通（REQUESTED）');
  const checks = posts('transfer-evidence');
  expect(checks.length).toBeGreaterThan(0);
  for (const check of checks) expect([check.path, check.body]).toEqual([`/v1/threads/${host.thread}/transfer-evidence`, evidence]);
  expect(posts('transfer')).toHaveLength(1);
  await unchanged(host, after, '連點查核');
  // 晚到的原請求由同一把鍵擋下。
  expect(await post(page, path, body, key)).toMatchObject(refusal(409, 'THREAD_CONFLICT'));
  await unchanged(host, after, '晚到的原請求');
  // 其他操作已恢復，仍以觸控接手並查核到接通。
  await tapRapidly(user, 'claim-btn', 'claim');
  await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 4');
  await host.send('pbx', { state: 'RINGING' });
  await host.send('pbx', { state: 'BRIDGED_CONNECTED' });
  await tap(page, 'check-transfer-btn');
  await expect(app(page)).toContainText('上次轉接結果：已查核接通');
  expect(await host.facts()).toMatchObject({ transfers: [[key, 'CONNECTED', 'CLOSED']], links: [[key]],
    work_events: [['work.taken_over', 1]] });
  expect(posts('transfer').map(c => c.key)).toEqual([key, key]);
  expect(await host.send('provider')).toBe(1);
});

test('TOUCH-LOST 轉接沒有送達，連點查核不重送，連點再次送出也只受理一次', async ({ open, signIn }) => {
  const host = await open();
  const user = await signIn(host, 'staff');
  const { page, posts } = user;
  const { key, body, path } = await tapTransferUnknown(user, host, route => route.abort());
  const before = await host.facts();
  expect(before.transfers).toEqual([]);
  await redraw(page, () => tapRapidly(user, 'recheck-btn', 'timeline'));
  await staysUnknown(page);
  expect(posts('transfer')).toHaveLength(1);
  await unchanged(host, before, '連點查核');
  expect(await host.send('provider')).toBe(0);
  await tapRapidly(user, 'resend-transfer-btn', 'transfer');
  await expect(app(page)).toContainText('已送出轉接請求');
  expect(posts('transfer').map(c => [c.key, c.body, c.status])).toEqual([[key, body, undefined], [key, body, 200]]);
  const done = await host.facts();
  expect(done).toMatchObject({ transfers: [[key, 'REQUESTED', 'TRANSFERRING']], links: [[key]] });
  expect(await post(page, path, body, key)).toMatchObject(refusal(409, 'THREAD_CONFLICT'));
  await unchanged(host, done, '晚到的原請求');
  expect(await host.send('provider')).toBe(1);
});

// 轉接結果不明的畫面上，晚到的一下不得落在任何按鈕，仍在原登入，並能以原鍵查到同一次轉接。
async function stillQueryable({ page, posts }, host, landed, label) {
  expect.soft(landed, `${label}：不得落在按鈕上`).toBe('');
  await expect.soft(page.locator('#login-btn'), `${label}：不得登出`).toHaveCount(0, { timeout: 1_000 });
  if (await page.locator('#login-btn').count()) return; // 已登出就沒有原鍵可查，上一行已記為失敗。
  const { key } = only(posts('transfer'));
  if (await page.locator('#recheck-btn').count()) await page.tap('#recheck-btn');
  await expect(app(page), label).toContainText('上次轉接結果：已查核尚未接通（REQUESTED）');
  expect(only(posts('transfer-evidence')).body, label)
    .toEqual({ case_id: host.voice_case, session_id: host.voice, attempt_id: key });
  expect((await host.facts()).transfers, label).toEqual([[key, 'REQUESTED', 'TRANSFERRING']]);
}

// 連點的最後一下可能晚於重繪，落在同一位置的新畫面上。落點與多送出的請求寫入結果檔。
for (const [id, label, targetId, action, done, setup] of [
  ['TOUCH-REPAINT-REPLY', '回覆', 'reply-submit', 'reply', '尚未確認，不得顯示為已送出', 'claim'],
  ['TOUCH-REPAINT-TRANSFER', '轉接', 'transfer-submit', 'transfer', '已送出轉接請求'],
  ['TOUCH-REPAINT-CUT', '轉接後中斷', 'transfer-submit', 'transfer', '上一個操作的結果尚未確認', 'cut'],
  ['TOUCH-REPAINT-LOST', '轉接未送達後查核', 'recheck-btn', undefined, '尚未查到這次轉接的紀錄', 'lost'],
  ['TOUCH-REPAINT-RESEND', '再次送出轉接', 'resend-transfer-btn', 'transfer', '已送出轉接請求', 'missing'],
]) {
  test(`${id} ${label}重繪後在同一位置再點一下，不送出第二筆寫入${setup === 'cut' ? '且不登出' : ''}`, async ({ open, signIn }, testInfo) => {
    const host = await open();
    const user = await signIn(host, 'staff');
    const { page, posts } = user;
    if (setup === 'cut') await host.send('cut', { action: 'transfer' });
    if (['lost', 'missing'].includes(setup)) await tapTransferUnknown(user, host, route => route.abort());
    else await tapThread(user, host);
    if (setup === 'missing') {
      await tap(page, 'recheck-btn');
      await staysUnknown(page);
    }
    if (setup === 'claim') {
      await tap(page, 'claim-btn');
      await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 4');
    }
    if (action === 'reply') await type(page, 'reply-text', '只送一次');
    const [x, y] = await center(page, targetId);
    touched(await touches(page, () => page.touchscreen.tap(x, y)), targetId);
    await expect(app(page)).toContainText(done);
    const sent = posts().length, before = await host.facts(), accepted = await host.send('provider');
    // 落在文字或標籤上時不一定有 click，因此只等 touchend。
    const late = await touches(page, () => page.touchscreen.tap(x, y), 1, 'touchend');
    await quiet(user);
    const landed = late.find(e => e.type === 'touchstart').id;
    const extra = posts().slice(sent).filter(c => WRITES.includes(c.action));
    testInfo.annotations.push({ type: 'late', description: `${label}：重繪後落在 ${landed || '按鈕以外'}，` +
      `多送出 ${extra.map(c => `${c.action} ${c.status}`).join('、') || '零筆'}` });
    expect.soft(extra.map(c => [c.action, c.status]), label).toEqual([]);
    expect.soft((await host.facts()).fingerprint, label).toEqual(before.fingerprint);
    expect.soft(await host.send('provider'), label).toBe(accepted);
    if (setup === 'cut') await stillQueryable(user, host, landed, label);
  });
}

// 自然落點隨版面而變。先在遠離其他按鈕的位置送出，量出結果不明畫面的登出位置，再讓轉接按鈕落在同一
// 高度送出，三種瀏覽器都核對最不利的位置。
test('TOUCH-LATE 轉接後中斷重繪，依遠離登出實測高度對準登出再點一下不誤登出且仍可查核', async ({ open, signIn }, testInfo) => {
  let target = 540;
  for (const label of ['遠離登出', '對準登出']) {
    const host = await open();
    const user = await signIn(host, 'staff');
    const { page } = user;
    await host.send('cut', { action: 'transfer' });
    await tapThread(user, host);
    const [x, y] = await pointAt(page, 'transfer-submit', target);
    touched(await touches(page, () => page.touchscreen.tap(x, y)), 'transfer-submit');
    await expect(app(page)).toContainText('上一個操作的結果尚未確認');
    const { y: top, height } = await page.locator('#logout-btn').boundingBox();
    const late = await touches(page, () => page.touchscreen.tap(x, y), 1, 'touchend');
    await quiet(user);
    const landed = late.find(e => e.type === 'touchstart').id;
    testInfo.annotations.push({ type: 'late', description: `轉接後中斷，${label}：送出位置 ${Math.round(y)}，` +
      `登出位置 ${Math.round(top)}–${Math.round(top + height)}，重繪後落在 ${landed || '按鈕以外'}` });
    if (label === '遠離登出') {
      target = top + height / 2;
      expect(landed).toBe('');
      // 登出仍是明確可用的入口。
      await tap(page, 'logout-btn');
      await expect(page.locator('#login-btn')).toBeVisible();
    } else {
      expect(Math.abs(y - target), '送出位置應在登出的範圍內').toBeLessThan(height / 2);
      await stillQueryable(user, host, landed, label);
    }
    expect(await host.send('provider')).toBe(1);
  }
});

for (const [id, label, action, done, flow] of [
  ['TOUCH-AGAIN', '接手', 'claim', 'HUMAN_ACTIVE　epoch 4', ['transfer', 'claim', 'take-over']],
  ['TOUCH-RELEASE-AGAIN', '交還', 'release', 'AI_ACTIVE　epoch 6', ['transfer', 'claim', 'take-over', 'release', 'return-to-ai']],
]) {
  test(`${id} ${label}成立後重點原位置，仍在原 Thread 且保留輸入與轉接收據`, async ({ open, signIn }, testInfo) => {
    const host = await open();
    const user = await signIn(host, 'staff');
    const { page, posts } = user;
    await tapThread(user, host);
    await tap(page, 'transfer-submit');
    await expect(app(page)).toContainText('已送出轉接請求');
    if (action === 'release') {
      await tap(page, 'claim-btn');
      await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 4');
    }
    await type(page, 'reply-text', '尚未送出的回覆');
    const [x, y] = await center(page, `${action}-btn`);
    touched(await touches(page, () => page.touchscreen.tap(x, y)), `${action}-btn`);
    await expect(app(page)).toContainText(done);
    const before = await host.facts();
    const landed = [];
    for (let i = 0; i < 3; i++) {
      const late = await touches(page, () => page.touchscreen.tap(x, y), 1, 'touchend');
      await quiet(user);
      landed.push(late.find(e => e.type === 'touchstart').id || '按鈕以外');
    }
    testInfo.annotations.push({ type: 'again', description: `${action} 成立後重點三次，落在 ${landed.join('、')}，` +
      `${action} 的回應為 ${posts(action).map(c => c.status).join('、')}` });
    expect.soft(posts(action).map(c => c.status), `${action} 只有一筆請求`).toEqual([200]);
    expect.soft(writes(posts), `${action} 後不得有其他寫入`).toEqual(flow);
    const stays = { timeout: 1_000 };
    await expect.soft(page.locator('#thread-heading'), `${action} 後仍在原 Thread`).toContainText(host.thread, stays);
    await expect.soft(app(page), action).toContainText(done, stays);
    await expect.soft(app(page), action).not.toContainText(/THREAD_CONFLICT|SCOPE_DENIED|已被收回|登入逾時/, stays);
    await expect.soft(page.locator('#reply-text'), `${action} 後保留未送出的輸入`).toHaveValue('尚未送出的回覆', stays);
    await expect.soft(app(page), `${action} 後保留轉接收據`).toContainText('已送出轉接請求', stays);
    await unchanged(host, before, `${action} 重點原位置`);
    // 保留下來的輸入與收據都還能繼續使用。
    if (action === 'claim') {
      await tap(page, 'reply-submit');
      await expect(page.locator('li.event')).toHaveCount(2);
      expect(only(posts('reply'))).toMatchObject({ status: 200, body: { expected_epoch: 4, text: '尚未送出的回覆' } });
    }
    await tap(page, 'check-transfer-btn');
    await expect(app(page)).toContainText('已查核尚未接通（REQUESTED');
  });
}

// 使用 scripts/run_full_v1.py phone-acceptance 的單一指令啟動固定埠同源工作台。
// 不注入 Playwright extraHTTPHeaders；結果只屬於瀏覽器引擎模擬，不是實機證據。
test('PHONE-ENTRY 隔離固定埠入口、正式模式拒絕、修正前後登入與鍵盤實測包流程', async ({ browser }, testInfo) => {
  const port = PHONE_PORTS[testInfo.project.name];
  expect(port, `未設定專案埠：${testInfo.project.name}`).toBeTruthy();
  mkdirSync(testInfo.outputDir, { recursive: true });
  const stateFile = join(testInfo.outputDir, 'phone-acceptance.json');
  const dbName = `fv1_dev_${randomBytes(8).toString('hex')}`;
  const appPassword = randomBytes(16).toString('hex');
  const adminPassword = phoneAdminPassword();
  const baseEnv = phoneDbEnv({ FV1_DEV_DB: dbName, FV1_DEV_APP_PASSWORD: appPassword });
  const createEnv = { ...baseEnv, FV1_DEV_ADMIN_PASSWORD: adminPassword };

  const activeId = page => page.evaluate(() => (document.activeElement === document.body ? 'body' : document.activeElement.id));
  const tabTimes = async (page, count, key = 'Tab') => {
    for (let i = 0; i < count; i++) await page.keyboard.press(key);
  };
  // 離線 phone-acceptance 無外部授權核發端，未授權事件不渲染必然 403 的正文按鈕。
  const expectNoBrokenEventText = async (page, types) => {
    const events = page.locator('#events-list > li.event');
    await expect(events.locator('em')).toHaveText(types);
    expect(await page.locator('[data-act="event-text"]').count()).toBe(0);
    await expect(events.first()).toContainText('無可讀文字');
  };

  let created = false;
  let context;
  try {
    // 正式模式與非回環綁定必須在啟動前就被拒絕。
    const prodRefused = await phoneCli(['start', '--port', String(port), '--state-file', stateFile],
      { ...baseEnv, ENVIRONMENT: 'production' });
    expect(prodRefused.code).toBe(1);
    expect(prodRefused.stderr).toContain('正式模式');

    const hostRefused = await phoneCli(['start', '--host', '0.0.0.0', '--port', String(port), '--state-file', stateFile],
      baseEnv);
    expect(hostRefused.code).toBe(1);
    expect(hostRefused.stderr).toContain('127.0.0.1');

    // 未啟用合成登入時，不帶額外標頭的瀏覽器登入必停在 401「登入逾時」（重現缺口 2）。
    const noInjectStart = await phoneCli(
      ['start', '--create-db', '--no-synthetic-login', '--port', String(port), '--lease-hours', '4', '--state-file', stateFile],
      createEnv,
    );
    expect(noInjectStart.code, noInjectStart.stderr).toBe(0);
    created = true;
    const noInjectInfo = JSON.parse(noInjectStart.stdout);
    expect(noInjectInfo.host).toBe('127.0.0.1');
    expect(noInjectInfo.port).toBe(port);
    expect(noInjectInfo.synthetic_login_enabled).toBe(false);

    context = await browser.newContext();
    const unauthPage = await context.newPage();
    await unauthPage.goto(noInjectInfo.url);
    await unauthPage.fill('#login-owner', 'phone-staff');
    const unauthorized = unauthPage.waitForResponse(res => res.url().endsWith('/v1/context'));
    await unauthPage.click('#login-btn');
    expect((await unauthorized).status()).toBe(401);
    await expect(app(unauthPage)).toContainText('登入逾時');
    await context.close();
    context = undefined;

    // 建庫時的環境仍在，未帶 --drop-db 的暫停必須保留同一庫供下次登入。
    const pauseStop = await phoneCli(['stop', '--port', String(port), '--state-file', stateFile], createEnv);
    expect(pauseStop.code, pauseStop.stderr).toBe(0);
    expect(JSON.parse(pauseStop.stdout).dropped_db).toBe(false);

    // 同一顆已初始化拋棄式資料庫不需管理員密碼即可啟動合成登入入口。
    const started = await phoneCli(
      ['start', '--port', String(port), '--lease-hours', '4', '--state-file', stateFile],
      baseEnv,
    );
    expect(started.code, started.stderr).toBe(0);
    const info = JSON.parse(started.stdout);
    expect(info.host).toBe('127.0.0.1');
    expect(info.port).toBe(port);
    expect(info.synthetic_login_enabled).toBe(true);
    expect(info.thread_mobile_id).toMatch(UUID);
    expect(info.thread_keyboard_id).toMatch(UUID);
    expect(info.thread_mobile_id).not.toBe(info.thread_keyboard_id);
    expect(Date.parse(info.expires_at) - Date.now()).toBeGreaterThan(3 * 60 * 60 * 1000);

    const status = await phoneCli(['status', '--port', String(port), '--state-file', stateFile], baseEnv);
    expect(status.code, status.stderr).toBe(0);
    expect(JSON.parse(status.stdout).thread_keyboard_id).toBe(info.thread_keyboard_id);

    // 依手機實測包第二部分（B01–B41）全程只用鍵盤操作，無 extraHTTPHeaders。
    context = await browser.newContext({ viewport: { width: 1280, height: 720 } });
    const page = await context.newPage();
    await page.goto(info.url);
    await tabTimes(page, 1);
    expect(await activeId(page)).toBe('login-owner');
    await page.keyboard.type('phone-staff');
    await tabTimes(page, 1);
    expect(await activeId(page)).toBe('login-btn');
    await page.keyboard.press('Enter');
    await expect(page.locator('#home-heading')).toHaveText('工作台');
    expect(await activeId(page)).toBe('home-heading');

    await tabTimes(page, 1);
    expect(await activeId(page)).toBe('thread-id-input');
    await page.keyboard.type(info.thread_keyboard_id);
    await tabTimes(page, 1);
    expect(await activeId(page)).toBe('open-thread-btn');
    await page.keyboard.press('Space');
    await expect(page.locator('#thread-heading')).toContainText(info.thread_keyboard_id);
    await expect(app(page)).toContainText('HUMAN_QUEUED　epoch 3');
    expect(await activeId(page)).toBe('thread-heading');

    await expectNoBrokenEventText(page, ['INBOUND_MESSAGE']);
    for (const [btn, heading] of [
      ['view-citations-btn', 'citations-heading'],
      ['view-receipts-btn', 'receipts-heading'],
      ['view-audio-btn', 'audio-heading'],
    ]) {
      await tabTimes(page, 1);
      expect(await activeId(page)).toBe(btn);
      await page.keyboard.press('Enter');
      await expect(page.locator(`#${heading}`)).toBeVisible();
      expect(await activeId(page)).toBe(heading);
      await tabTimes(page, 1);
      expect(await activeId(page)).toBe('back-btn');
      await page.keyboard.press('Enter');
      await expect(page.locator('#thread-heading')).toBeVisible();
      expect(await activeId(page)).toBe(btn);
    }

    await tabTimes(page, 1);
    expect(await activeId(page)).toBe('claim-btn');
    await page.keyboard.press('Enter');
    await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 4');
    expect(await activeId(page)).toBe('claim-btn');
    await page.keyboard.press('Enter');
    await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 4');

    await tabTimes(page, 6);
    expect(await activeId(page)).toBe('reply-text');
    await page.keyboard.insertText('已為您查核保留');
    await tabTimes(page, 1, 'Shift+Tab');
    expect(await activeId(page)).toBe('reply-causation');
    await tabTimes(page, 1);
    expect(await activeId(page)).toBe('reply-text');
    await expect(page.locator('#reply-text')).toHaveValue('已為您查核保留');
    await tabTimes(page, 1);
    expect(await activeId(page)).toBe('reply-submit');
    await page.keyboard.press('Enter');
    await expect(page.locator('li.event')).toHaveCount(2);
    await expect(page.locator('#reply-text')).toHaveValue('');

    await tabTimes(page, 2);
    expect(await activeId(page)).toBe('transfer-submit');
    await page.keyboard.press('Enter');
    await expect(app(page)).toContainText('已送出轉接請求');
    expect(await activeId(page)).toBe('thread-heading');

    await expectNoBrokenEventText(page, ['INBOUND_MESSAGE', 'HUMAN_RESPONSE']);
    await tabTimes(page, 12);
    expect(await activeId(page)).toBe('check-transfer-btn');
    await page.keyboard.press('Enter');
    await expect(app(page)).toContainText('已查核尚未接通（REQUESTED');
    expect(await activeId(page)).toBe('check-transfer-btn');

    const pbxRinging = await phoneCli(
      ['pbx', '--thread', 'keyboard', '--state', 'RINGING', '--port', String(port), '--state-file', stateFile],
      baseEnv,
    );
    expect(pbxRinging.code, pbxRinging.stderr).toBe(0);
    await page.keyboard.press('Enter');
    await expect(app(page)).toContainText('已查核尚未接通（RINGING');
    expect(await activeId(page)).toBe('check-transfer-btn');

    const pbx = await phoneCli(
      ['pbx', '--thread', 'keyboard', '--state', 'BRIDGED_CONNECTED', '--port', String(port), '--state-file', stateFile],
      baseEnv,
    );
    expect(pbx.code, pbx.stderr).toBe(0);
    await page.keyboard.press('Enter');
    await expect(app(page)).toContainText('已查核接通');
    expect(await activeId(page)).toBe('thread-heading');

    await expectNoBrokenEventText(page, ['INBOUND_MESSAGE', 'HUMAN_RESPONSE']);
    await tabTimes(page, 7);
    expect(await activeId(page)).toBe('return-summary');
    await page.keyboard.insertText('已協助回覆並完成轉接查核');
    await tabTimes(page, 1);
    expect(await activeId(page)).toBe('return-unresolved');
    await page.keyboard.insertText('確認車次');
    await tabTimes(page, 2, 'Shift+Tab');
    expect(await activeId(page)).toBe('release-btn');
    await page.keyboard.press('Enter');
    await expect(app(page)).toContainText('AI_ACTIVE　epoch 6');
    expect(await activeId(page)).toBe('release-btn');

    await tabTimes(page, 7);
    expect(await activeId(page)).toBe('back-btn');
    await page.keyboard.press('Enter');
    await expect(page.locator('#home-heading')).toHaveText('工作台');
    expect(await activeId(page)).toBe('open-thread-btn');

    // B29–B41 視窗寬度與無音訊文字替代核對。
    await tabTimes(page, 1, 'Shift+Tab');
    expect(await activeId(page)).toBe('thread-id-input');
    await page.keyboard.type(info.thread_keyboard_id);
    await tabTimes(page, 1);
    await page.keyboard.press('Enter');
    await expect(page.locator('#thread-heading')).toContainText(info.thread_keyboard_id);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await expect(app(page)).toContainText('目前無法判定錄音存取狀態。');
    await expect(app(page)).not.toContainText('目前也沒有可呈現的文字替代內容');
    expect(await page.locator('audio,video').count()).toBe(0);

    // 重置資料後應拿到全新的 Thread 與涵蓋整段實測的租約期限。
    const reset = await phoneCli(['reset', '--port', String(port), '--state-file', stateFile], baseEnv);
    expect(reset.code, reset.stderr).toBe(0);
    const resetInfo = JSON.parse(reset.stdout);
    expect(resetInfo.thread_mobile_id).not.toBe(info.thread_mobile_id);
    expect(resetInfo.thread_keyboard_id).not.toBe(info.thread_keyboard_id);
    expect(Date.parse(resetInfo.expires_at) - Date.now()).toBeGreaterThan(3 * 60 * 60 * 1000);
    await page.goto(info.url);
    await page.fill('#login-owner', 'phone-staff');
    await page.click('#login-btn');
    await page.fill('#thread-id-input', resetInfo.thread_keyboard_id);
    await page.click('#open-thread-btn');
    await expect(app(page)).toContainText('HUMAN_QUEUED　epoch 3');

    testInfo.annotations.push({
      type: 'simulation_only',
      description: '瀏覽器引擎模擬（非實機證據，不得填入 device_test 或 PHYSICAL_DEVICE_SOURCES）',
    });
  } finally {
    if (context) await context.close();
    const stopped = await phoneCli(
      ['stop', ...(created ? ['--drop-db'] : []), '--port', String(port), '--state-file', stateFile],
      createEnv,
    );
    if (created) {
      expect(stopped.code, stopped.stderr).toBe(0);
      expect(JSON.parse(stopped.stdout).dropped_db).toBe(true);
      const afterStatus = await phoneCli(['status', '--port', String(port), '--state-file', stateFile], baseEnv);
      expect(afterStatus.code).not.toBe(0);
      await expect(fetch(`http://127.0.0.1:${port}/healthz`)).rejects.toThrow();
    }
  }
});

test('TOUCH-PHONE 手機觸控視窗以單一指令啟動隔離入口並走完手機實測包 A01–A39 核心操作', async ({ browser }, testInfo) => {
  const port = PHONE_PORTS[testInfo.project.name];
  expect(port, `未設定專案埠：${testInfo.project.name}`).toBeTruthy();
  mkdirSync(testInfo.outputDir, { recursive: true });
  const stateFile = join(testInfo.outputDir, 'phone-acceptance-touch.json');
  const dbName = `fv1_dev_${randomBytes(8).toString('hex')}`;
  const appPassword = randomBytes(16).toString('hex');
  const adminPassword = phoneAdminPassword();
  const baseEnv = phoneDbEnv({ FV1_DEV_DB: dbName, FV1_DEV_APP_PASSWORD: appPassword });
  const createEnv = { ...baseEnv, FV1_DEV_ADMIN_PASSWORD: adminPassword };

  let created = false;
  let context;
  try {
    const started = await phoneCli(
      ['start', '--create-db', '--port', String(port), '--lease-hours', '4', '--state-file', stateFile],
      createEnv,
    );
    expect(started.code, started.stderr).toBe(0);
    created = true;
    const info = JSON.parse(started.stdout);
    expect(info.host).toBe('127.0.0.1');
    expect(info.port).toBe(port);
    expect(Date.parse(info.expires_at) - Date.now()).toBeGreaterThan(3 * 60 * 60 * 1000);

    context = await browser.newContext();
    const page = await context.newPage();
    await page.goto(info.url);
    await watchTouch(page);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);

    // A01–A05：登入並開啟 THREAD_MOBILE_ID
    await type(page, 'login-owner', 'phone-staff');
    await tap(page, 'login-btn');
    await type(page, 'thread-id-input', info.thread_mobile_id);
    await tap(page, 'open-thread-btn');
    await expect(app(page)).toContainText('HUMAN_QUEUED　epoch 3');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);

    // A07–A12：三個子頁檢視與返回
    for (const [btn, heading] of [
      ['view-citations-btn', 'citations-heading'],
      ['view-receipts-btn', 'receipts-heading'],
      ['view-audio-btn', 'audio-heading'],
    ]) {
      await tap(page, btn);
      await expect(page.locator(`#${heading}`)).toBeVisible();
      await tap(page, 'back-btn');
      await expect(page.locator('#thread-heading')).toBeVisible();
    }

    // A15–A17：清除預填 inbox、輸入中文接手原因、接手並原位連點兩下
    await page.locator('#take-over-reason').fill('');
    await type(page, 'take-over-reason', '旅客要求改期');
    const [claimX, claimY] = await center(page, 'claim-btn');
    await page.touchscreen.tap(claimX, claimY);
    await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 4');
    await page.touchscreen.tap(claimX, claimY);
    await page.touchscreen.tap(claimX, claimY);
    await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 4');

    // A20–A21：回覆
    await type(page, 'reply-text', '已為您查核保留');
    await tap(page, 'reply-submit');
    await expect(page.locator('li.event')).toHaveCount(2);
    await expect(page.locator('#reply-text')).toHaveValue('');

    // A23–A27：轉接、查核、控制端送入 PBX 結果、重新查核
    await tap(page, 'transfer-submit');
    await expect(app(page)).toContainText('已送出轉接請求');
    await tap(page, 'check-transfer-btn');
    await expect(app(page)).toContainText('已查核尚未接通（REQUESTED');
    const pbxRinging = await phoneCli(
      ['pbx', '--thread', 'mobile', '--state', 'RINGING', '--port', String(port), '--state-file', stateFile],
      baseEnv,
    );
    expect(pbxRinging.code, pbxRinging.stderr).toBe(0);
    await tap(page, 'check-transfer-btn');
    await expect(app(page)).toContainText('已查核尚未接通（RINGING');
    const pbx = await phoneCli(
      ['pbx', '--thread', 'mobile', '--state', 'BRIDGED_CONNECTED', '--port', String(port), '--state-file', stateFile],
      baseEnv,
    );
    expect(pbx.code, pbx.stderr).toBe(0);
    await tap(page, 'check-transfer-btn');
    await expect(app(page)).toContainText('已查核接通');

    // A28–A31：交還並原位再點一下
    await type(page, 'return-summary', '已協助回覆並完成轉接查核');
    await type(page, 'return-unresolved', '確認車次');
    await page.keyboard.press('Enter');
    await page.keyboard.insertText('寄送新票');
    await expect(page.locator('#return-unresolved')).toHaveValue('確認車次\n寄送新票');
    const [releaseX, releaseY] = await center(page, 'release-btn');
    await page.touchscreen.tap(releaseX, releaseY);
    await expect(app(page)).toContainText('AI_ACTIVE　epoch 6');
    await page.touchscreen.tap(releaseX, releaseY);
    await expect(app(page)).toContainText('AI_ACTIVE　epoch 6');

    // A39：登出清空畫面與瀏覽器儲存
    await tap(page, 'logout-btn');
    await expect(page.locator('#login-btn')).toBeVisible();
    expect(await page.evaluate(() => ({
      stored: localStorage.length + sessionStorage.length,
      cookie: document.cookie,
      owner: document.getElementById('login-owner')?.value ?? '',
    }))).toEqual({ stored: 0, cookie: '', owner: '' });
    expect(await page.locator('#threadApp').innerHTML()).not.toContain(info.thread_mobile_id);

    testInfo.annotations.push({
      type: 'simulation_only',
      description: '窄螢幕觸控瀏覽器引擎模擬（非實機證據，不得填入 device_test 或 PHYSICAL_DEVICE_SOURCES）',
    });
  } finally {
    if (context) await context.close();
    if (created) {
      const stopped = await phoneCli(['stop', '--drop-db', '--port', String(port), '--state-file', stateFile], createEnv);
      expect(stopped.code, stopped.stderr).toBe(0);
      expect(JSON.parse(stopped.stdout).dropped_db).toBe(true);
    }
  }
});
