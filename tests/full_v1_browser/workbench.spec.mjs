// 以 Playwright 的 Chromium、Firefox 與 WebKit 載入正式的 clients/full_v1/thread-workbench.html 與其 mjs 模組。
// /v1 回應為合成資料。證據層級是瀏覽器引擎模擬，不是 Safari、實機、輔助科技或正式環境，範圍見
// docs/verification/workbench-browser/README.md。
//
// 焦點規則（每一步都核對）：
// 1. 開啟或返回一個畫面時，焦點在該畫面標題，或返回後的觸發按鈕。
// 2. 同一畫面重繪後，原本操作的元件還在就留在原處。元件已移除則落在標題。
// 3. 焦點不得掉到 body，也不得停在沒有可見焦點樣式的元件。
import { createHash } from 'node:crypto';
import { expect, test as base } from '@playwright/test';
import { AUDIO_STATUSES, DECISION, DENIED, ID, LONG, Scenario, UNAVAILABLE, clientFile, clientFiles, startServer } from './server.mjs';

const PAGE = '/thread-workbench.html';

const test = base.extend({
  // 影像比對用的空白分頁，與受測頁面分屬不同 context。
  lens: async ({ browser }, use) => {
    const context = await browser.newContext();
    await use(await context.newPage());
    await context.close();
  },
  open: async ({ page }, use) => {
    const servers = [];
    const problems = [];
    page.on('pageerror', error => problems.push(`pageerror: ${error.message}`));
    page.on('request', request => {
      if (!servers.some(server => request.url().startsWith(server.url + '/'))) problems.push(`外部請求: ${request.url()}`);
    });
    await use(async options => {
      const scenario = new Scenario(options);
      const server = await startServer(scenario);
      servers.push(server);
      await page.goto(server.url + PAGE);
      return Object.assign(scenario, { server });
    });
    await Promise.all(servers.map(server => server.close()));
    expect(problems).toEqual([]);
  },
});

const active = page => page.evaluate(() => {
  const el = document.activeElement;
  return el === document.body ? 'body' : el.id;
});

// 焦點位置用 soft 斷言：一個步驟掉焦點時仍走完流程，一次列出全部問題，案例結果仍為失敗。
async function focusIs(page, id, step) {
  await expect.soft.poll(() => active(page), { message: `${step} 後的焦點`, timeout: 2_000 }).toBe(id);
}

// 等到畫面真的重繪過，避免把重繪前的焦點當成結果。
async function redraw(page, action) {
  const old = await page.locator('#threadApp > *').first().elementHandle();
  await action();
  await expect.poll(() => old.evaluate(el => el.isConnected), { message: '應重繪畫面' }).toBe(false);
}

// 只按 Tab 或 Shift+Tab 走到指定元件。途中每一站都要有可見的焦點樣式設定。
async function tabTo(page, id, lens) {
  await expect(page.locator(`#${id}`)).toBeVisible();
  const back = await page.evaluate(target => {
    const from = document.activeElement;
    return from !== document.body && !!(from.compareDocumentPosition(document.getElementById(target)) & Node.DOCUMENT_POSITION_PRECEDING);
  }, id);
  for (let i = 0; i < 40 && await active(page) !== id; i++) {
    await page.keyboard.press(back ? 'Shift+Tab' : 'Tab');
    // 原生日期欄的各分段位於瀏覽器內部。每次 Tab 都量實際畫出的焦點框與對比。
    if (lens && await active(page) === 'work-date') {
      const date = page.locator('#work-date');
      await expect(date).toBeFocused();
      await expect(date).toHaveCSS('outline-style', 'solid');
      await expect(date).toHaveCSS('outline-width', '3px');
      await expect(date).toHaveCSS('outline-offset', '2px');
      await focusPainted(page, lens, '更新日期');
      continue;
    }
    const ring = await page.evaluate(() => {
      const el = document.activeElement;
      const style = getComputedStyle(el);
      return el === document.body || (el.matches(':focus-visible') && style.outlineStyle !== 'none' && parseFloat(style.outlineWidth) >= 1);
    });
    expect(ring, `Tab 停在 ${await active(page)} 時應有焦點樣式`).toBe(true);
  }
  expect(await active(page)).toBe(id);
}

async function press(page, id, key = 'Enter') {
  await tabTo(page, id);
  await page.keyboard.press(key);
}

async function typeInto(page, id, text) {
  await tabTo(page, id);
  await page.keyboard.press('ControlOrMeta+A');
  await page.keyboard.type(text);
  await expect(page.locator(`#${id}`)).toHaveValue(text);
}

// 焦點樣式真的畫得出來：同一位置比較有、無焦點樣式的影像，數出對比至少 3:1 的變動像素。
async function focusPixels(page, lens) {
  const { clip, perimeter } = await page.evaluate(() => {
    const el = document.activeElement;
    el.scrollIntoView({ block: 'nearest' });
    const r = el.getBoundingClientRect();
    const x = Math.max(0, r.left - 6), y = Math.max(0, r.top - 6);
    return { perimeter: 2 * (r.width + r.height), clip: { x, y,
      width: Math.min(innerWidth, r.right + 6) - x, height: Math.min(innerHeight, r.bottom + 6) - y } };
  });
  const shot = async () => (await page.screenshot({ clip, animations: 'disabled', scale: 'css' })).toString('base64');
  const focused = await shot();
  const style = await page.addStyleTag({ content: '*{outline:none!important;box-shadow:none!important}' });
  const plain = await shot();
  await style.evaluate(el => el.remove());
  return { perimeter, changed: await lens.evaluate(async images => {
    const [a, b] = await Promise.all(images.map(async data => {
      const image = new Image();
      image.src = `data:image/png;base64,${data}`;
      await image.decode();
      const canvas = new OffscreenCanvas(image.width, image.height).getContext('2d');
      canvas.drawImage(image, 0, 0);
      return canvas.getImageData(0, 0, image.width, image.height).data;
    }));
    const channel = v => (v /= 255) <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
    const light = (d, i) => 0.2126 * channel(d[i]) + 0.7152 * channel(d[i + 1]) + 0.0722 * channel(d[i + 2]);
    let count = 0;
    for (let i = 0; i < a.length; i += 4) {
      const [low, high] = [light(a, i), light(b, i)].sort((x, y) => x - y);
      if ((high + 0.05) / (low + 0.05) >= 3) count++;
    }
    return count;
  }, [focused, plain]) };
}

// 門檻取元件周長的一半（以 CSS px 計），少於這個數量視為看不見。
async function focusPainted(page, lens, step) {
  const { changed, perimeter } = await focusPixels(page, lens);
  expect.soft(changed, `${step} 的焦點樣式應看得見`).toBeGreaterThanOrEqual(perimeter / 2);
}

// 版面檢查：回傳問題清單，空陣列代表通過。
async function layoutProblems(page) {
  return page.evaluate(() => {
    const problems = [];
    const root = document.getElementById('threadApp');
    const width = document.documentElement.clientWidth;
    const name = el => el.id ? `#${el.id}` : `${el.tagName.toLowerCase()}「${el.textContent.trim().slice(0, 24)}」`;
    if (document.documentElement.scrollWidth > width) problems.push(`頁面可水平捲動 ${document.documentElement.scrollWidth}>${width}`);
    const shown = [...root.querySelectorAll('*')].filter(el => !el.closest('option') && el.getClientRects().length);
    const texts = [];
    for (const el of shown) {
      const r = el.getBoundingClientRect();
      if (r.left < -0.5 || r.right > width + 0.5) problems.push(`${name(el)} 超出畫面`);
      const field = /^(INPUT|SELECT|TEXTAREA)$/.test(el.tagName);
      if (!field && el.clientWidth && el.scrollWidth > el.clientWidth + 1) problems.push(`${name(el)} 內容寬於容器`);
      if (field) continue;
      for (const node of el.childNodes) if (node.nodeType === Node.TEXT_NODE && node.data.trim()) texts.push(node.data);
    }
    const visibleText = texts.join('\n');
    // 關閉的下拉選單只顯示一行。放不下時，選項的完整內容必須在同一畫面另有可見文字。
    for (const select of root.querySelectorAll('select')) {
      const style = getComputedStyle(select);
      const pen = document.createElement('canvas').getContext('2d');
      pen.font = style.font;
      // 取不到字型時 canvas 會改用 10px 預設字型，量出的寬度偏小而誤判為放得下。
      if (parseFloat(pen.font.match(/[\d.]+px/)) !== parseFloat(style.fontSize)) problems.push(`${name(select)} 量不到實際字型`);
      const label = select.selectedOptions[0]?.text ?? '';
      // 箭頭區以 32px 計，WebKit 實際約 23px，寧可多要求可見文字也不誤判為放得下。
      const room = select.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight) - 32;
      if (pen.measureText(label).width <= room) continue;
      for (const part of label.split(/[（）]/).filter(Boolean)) {
        if (!visibleText.includes(part)) problems.push(`${name(select)} 顯示不全且畫面沒有 ${part}`);
      }
    }
    // 操作元件與文字區塊捲到畫面中央後，不得被其他元件蓋住。
    for (const el of root.querySelectorAll('button,input,select,textarea,h2,h3,p,label,li')) {
      el.scrollIntoView({ block: 'center' });
      const r = el.getClientRects()[0];
      if (!r || !r.width) continue;
      const y = Math.min(Math.max(r.top + Math.min(r.height / 2, 12), 0), innerHeight - 1);
      const hit = document.elementFromPoint(r.left + Math.min(r.width / 2, 12), y);
      if (!hit || !(el.contains(hit) || hit.contains(el)) || hit === document.body) problems.push(`${name(el)} 被遮住`);
      if (el.tagName === 'BUTTON' && r.height < 24) problems.push(`${name(el)} 高度不足 24px`);
    }
    window.scrollTo(0, 0);
    return problems;
  });
}

async function reflows(page, testInfo, view) {
  await testInfo.attach(`${testInfo.title.split(' ')[0]}-${view}.png`, { body: await page.screenshot({ fullPage: true, scale: 'css' }), contentType: 'image/png' });
  expect.soft(await layoutProblems(page), view).toEqual([]);
}

async function login(page) {
  await page.fill('#login-owner', 'staff');
  await page.click('#login-btn');
  await expect(page.locator('#thread-id-input')).toBeVisible();
}

async function openThread(page) {
  await login(page);
  await page.fill('#thread-id-input', ID.thread);
  await page.click('#open-thread-btn');
  await expect(page.locator('#thread-heading')).toContainText(ID.thread);
}

const app = page => page.locator('#threadApp');

// -- 必要處理事項 -----------------------------------------------------------
// 決定案例併入既有編號，工作流程的必要清單不變。

async function openDecision(page, kind) {
  await expect(page.locator('#open-decisions-btn, #decisions-heading')).toBeVisible();
  if (await page.locator('#open-decisions-btn').count()) await page.click('#open-decisions-btn');
  await page.click(`#open-decision-${DECISION[kind]}`);
  await expect(page.locator('#decision-heading')).toBeVisible();
}

const decided = (page, text) => expect(page.locator('#decision-status')).toContainText(text);
const choices = scenario => scenario.posts().filter(c => ['approve', 'decide'].includes(c.action));

// 畫面要看得到批准綁定的完整內容，不必回桌機或另開頁面。
async function showsCard(page, scenario, kind) {
  const card = scenario.desk.cards[DECISION[kind]];
  for (const value of [card.reason, card.evidence_summary, card.impact, `${card.amount} ${card.currency}`, card.payload_hash,
    ...card.options.map(o => o.description)]) await expect(app(page)).toContainText(value);
  await expect(page.locator('#threadApp dd time')).toBeVisible();
  // 退款總額與需裁量額是兩個數字，分開列出。
  await expect(page.locator('#threadApp dt', { hasText: '需裁量額' })).toHaveCount(kind === 'refund' ? 1 : 0);
  if (kind === 'refund') await expect(page.locator('#threadApp dt:text-is("需裁量額") + dd')).toHaveText(`${card.discretionary} ${card.currency}（最小單位）`);
}

// 在目前的寬度或縮放下檢查清單、兩種決定與結果的重排，並完成兩筆決定。
async function decidesReflowed(page, scenario, testInfo) {
  await page.click('#open-decisions-btn');
  await expect(page.locator('#decisions-list li')).toHaveCount(2);
  await reflows(page, testInfo, '必要處理事項');
  for (const [kind, option, result] of [['refund', '維持原條件', '已拒絕'], ['booking', '核准這份訂位', '已同意']]) {
    await openDecision(page, kind);
    await showsCard(page, scenario, kind);
    await reflows(page, testInfo, `${kind} 決定`);
    await page.locator('label.choice', { hasText: option }).click();
    await expect(page.locator('#choose-btn')).toBeVisible();
    await page.click('#choose-btn');
    await decided(page, result);
    await reflows(page, testInfo, `${kind} 結果`);
    await page.click('#back-btn');
    await expect(page.locator('#decisions-heading')).toBeVisible();
  }
  await expect(page.locator('#decisions-empty')).toBeVisible();
  expect(scenario.desk.accepted).toEqual([['refund', 'KEEP_ORIGINAL'], ['booking', 'approve']]);
}
const gate = () => { let open; const wait = new Promise(resolve => { open = resolve; }); return { wait, open }; };

test('SRC-01 瀏覽器載入的是 repo 內正式頁面與模組', async ({ page, open, browser }, testInfo) => {
  const loaded = {};
  page.on('response', async response => {
    const name = new URL(response.url()).pathname.slice(1);
    // 只讀成功的回應：WebKit 讀不到沒有本文的 404（最後一步的 README.md）。
    // 正式檔案若載入失敗，會因下方的檔名清單缺項而失敗。
    if (!name.startsWith('v1/') && response.ok()) loaded[name] = response.body();
  });
  const scenario = await open();
  await expect(page.locator('#login-btn')).toBeVisible();
  expect(scenario.server.address).toBe('127.0.0.1');
  expect(clientFiles.filter(name => name.endsWith('.html'))).toEqual(['thread-workbench.html']);
  expect(Object.keys(loaded).sort()).toEqual(clientFiles);
  for (const [name, body] of Object.entries(loaded)) {
    const sha256 = data => createHash('sha256').update(data).digest('hex');
    expect(sha256(await body), name).toBe(sha256(clientFile(name)));
    testInfo.annotations.push({ type: 'sha256', description: `${name} ${sha256(await body)}` });
  }
  // 核對結果掛名的瀏覽器就是實際啟動的瀏覽器。
  expect(browser.browserType().name()).toBe(testInfo.project.name);
  testInfo.annotations.push({ type: 'browser', description: `${browser.browserType().name()} ${browser.version()}` });
  expect(await page.evaluate(async () => (await fetch('/README.md')).status)).toBe(404);
});

test('KB-01 只用鍵盤完成登入、開啟、接手、回覆、轉接查核、交還與返回，以及退款與訂位決定', async ({ page, open, lens }) => {
  const scenario = await open();
  const step = async (name, id) => { await focusIs(page, id, name); if (await active(page) !== 'body') await focusPainted(page, lens, name); };

  await page.keyboard.press('Tab');
  await step('進入登入頁', 'login-owner');
  // 檢查方法本身的反向驗證：拿掉焦點樣式後必須量不到變動。
  const hidden = await page.addStyleTag({ content: ':focus-visible{outline:none}' });
  expect((await focusPixels(page, lens)).changed).toBe(0);
  await hidden.evaluate(el => el.remove());
  await typeInto(page, 'login-owner', 'staff');
  await press(page, 'login-btn');
  await expect(page.locator('#thread-id-input')).toBeVisible();
  await step('登入', 'home-heading');

  await typeInto(page, 'thread-id-input', ID.thread);
  await press(page, 'open-thread-btn', 'Space');
  await expect(app(page)).toContainText('HUMAN_QUEUED');
  await step('開啟 Thread', 'thread-heading');

  await typeInto(page, 'take-over-reason', '旅客要求改期');
  await press(page, 'claim-btn');
  await expect(app(page)).toContainText('HUMAN_ACTIVE');
  await step('接手', 'claim-btn');
  // 焦點留在原按鈕。它已不能操作，再按一次不送出，也不會變成交還。
  await page.keyboard.press('Enter');
  await expect(page.locator('#claim-btn')).toHaveAttribute('aria-disabled', 'true');
  expect(scenario.posts('take-over')[0].body.reason).toBe('旅客要求改期');

  await typeInto(page, 'reply-text', '已為您查核保留');
  await press(page, 'reply-submit');
  await expect(page.locator('li.event')).toHaveCount(7);
  await step('回覆', 'reply-submit');
  await expect(page.locator('#reply-text')).toHaveValue('');
  expect(scenario.posts('reply')[0].body).toEqual({ expected_epoch: 3, causation_id: ID.inbound, text: '已為您查核保留' });

  await press(page, 'transfer-submit');
  await expect(app(page)).toContainText('尚未接通');
  await step('送出轉接', 'transfer-submit');
  // 還有另一通電話可轉接。沒有重新選擇前，再按一次不會轉接另一通。
  await page.keyboard.press('Enter');
  await expect(page.locator('#transfer-session')).toHaveValue('');
  await press(page, 'check-transfer-btn');
  await expect(app(page)).toContainText('已查核尚未接通');
  await step('查核轉接，尚未接通', 'check-transfer-btn');
  await press(page, 'check-transfer-btn');
  await expect(app(page)).toContainText('已查核接通');
  await step('查核轉接，已接通', 'thread-heading');

  await typeInto(page, 'return-summary', '已改期，待系統確認');
  await tabTo(page, 'return-unresolved');
  await page.keyboard.type('確認車次');
  await page.keyboard.press('Enter');
  await page.keyboard.type('寄送新票');
  await press(page, 'release-btn');
  await expect(app(page)).toContainText('AI_ACTIVE');
  await step('交還', 'release-btn');
  await page.keyboard.press('Enter');
  await expect(page.locator('#release-btn')).toHaveAttribute('aria-disabled', 'true');
  await expect(page.locator('#take-over-reason')).toHaveValue('inbox');
  await expect(page.locator('#return-summary')).toHaveValue('');
  await expect(page.locator('#return-unresolved')).toHaveValue('');
  expect(scenario.posts('return-to-ai')[0].body.ai_proposal).toEqual({ summary: '已改期，待系統確認', unresolved: ['確認車次', '寄送新票'] });

  await press(page, 'back-btn');
  await expect(page.locator('#thread-id-input')).toBeVisible();
  await step('返回', 'open-thread-btn');
  expect(scenario.writes().map(c => c.action)).toEqual(['claim', 'take-over', 'reply', 'transfer', 'release', 'return-to-ai']);

  await press(page, 'open-decisions-btn');
  await expect(page.locator('#decisions-list li')).toHaveCount(2);
  await step('開啟必要處理事項', 'decisions-heading');
  await press(page, `open-decision-${DECISION.refund}`);
  await expect(page.locator('#choose-btn')).toBeVisible();
  await step('開啟退款決定', 'decision-heading');
  await showsCard(page, scenario, 'refund');
  // 沒有預選，不選就送出不成立，焦點留在原按鈕。
  await press(page, 'choose-btn');
  await expect(page.locator('#decision-notice')).toContainText('請先選擇一項決定');
  await step('尚未選擇就送出', 'choose-btn');
  expect(choices(scenario)).toEqual([]);
  // 往回進入還沒選擇的群組，停在哪一項由瀏覽器決定。Chromium 與 WebKit 到不了第一項，之後一律以方向鍵移動。
  await page.keyboard.press('Shift+Tab');
  expect(await active(page)).toMatch(/^decision-option-[01]$/);
  await page.keyboard.press(await active(page) === 'decision-option-0' ? 'Space' : 'ArrowUp');
  await expect(page.locator('#decision-option-0')).toBeChecked();
  await step('選擇決定', 'decision-option-0');
  await page.keyboard.press('ArrowDown');
  await expect(page.locator('#decision-option-1')).toBeChecked();
  await page.keyboard.press('ArrowUp');
  await expect(page.locator('#decision-option-0')).toBeChecked();
  await press(page, 'choose-btn');
  await decided(page, '已同意');
  await expect(app(page)).toContainText('同意本次例外（由您決定）');
  await expect(app(page)).toContainText('退款仍須旅客確認');
  await step('退款決定成立', 'decision-heading');
  await press(page, 'back-btn');
  await expect(page.locator('#decisions-list li')).toHaveCount(1);
  await step('已決定的一筆離開清單', 'decisions-heading');
  await press(page, `open-decision-${DECISION.booking}`);
  await expect(page.locator('#choose-btn')).toBeVisible();
  // 還沒決定就返回，焦點回到觸發的按鈕。
  await press(page, 'back-btn');
  await expect(page.locator('#decisions-list li')).toHaveCount(1);
  await step('沒有決定就返回', `open-decision-${DECISION.booking}`);
  await page.keyboard.press('Enter');
  await tabTo(page, 'decision-option-0');
  await page.keyboard.press('Space');
  await press(page, 'choose-btn', 'Space');
  await decided(page, '已同意');
  await expect(app(page)).toContainText('仍以供應商的查核結果為準');
  await press(page, 'back-btn');
  await expect(page.locator('#decisions-empty')).toBeVisible();
  await press(page, 'back-btn');
  await expect(page.locator('#thread-id-input')).toBeVisible();
  await step('返回工作台', 'open-decisions-btn');
  expect(scenario.desk.accepted).toEqual([['refund', 'APPROVE_EXCEPTION'], ['booking', 'approve']]);
});

test('FOCUS-01 讀取中移到回覆欄輸入，重繪後焦點與未送出的文字都保留', async ({ page, open }) => {
  const scenario = await open();
  await openThread(page);
  await typeInto(page, 'return-summary', '重新整理前已填的摘要');
  const { wait, open: release } = gate();
  scenario.fault('timeline', { gate: wait });
  await press(page, 'thread-refresh-btn');
  await expect.poll(() => scenario.calls.filter(c => c.action === 'timeline').length).toBe(2);
  await focusIs(page, 'thread-refresh-btn', '讀取中');
  await typeInto(page, 'reply-text', '讀取期間輸入的回覆');
  await redraw(page, release);
  await focusIs(page, 'reply-text', '重繪');
  await expect.soft(page.locator('#reply-text')).toHaveValue('讀取期間輸入的回覆');
  await expect.soft(page.locator('#return-summary')).toHaveValue('重新整理前已填的摘要');
});

test('FOCUS-02 讀取中重複按重新整理，畫面與焦點不消失', async ({ page, open }) => {
  const scenario = await open();
  await openThread(page);
  const first = gate(), second = gate();
  scenario.fault('timeline', { gate: first.wait });
  await press(page, 'thread-refresh-btn');
  await expect.poll(() => scenario.calls.filter(c => c.action === 'timeline').length).toBe(2);
  scenario.fault('timeline', { gate: second.wait });
  await page.keyboard.press('Enter');
  await expect.poll(() => scenario.calls.filter(c => c.action === 'timeline').length).toBe(3);
  const answered = page.waitForResponse(response => response.url().endsWith('/timeline'));
  first.open();
  await (await answered).finished();
  await page.evaluate(() => new Promise(resolve => setTimeout(resolve, 50)));
  await focusIs(page, 'thread-refresh-btn', '第一次讀取結束、第二次仍在讀取');
  await redraw(page, second.open);
  await expect(page.locator('#thread-refresh-btn')).toBeVisible();
  await focusIs(page, 'thread-refresh-btn', '兩次讀取都結束');
});

test('FOCUS-03 看過三個子頁再返回，焦點逐層回到觸發按鈕', async ({ page, open }) => {
  await open();
  await openThread(page);
  for (const view of ['citations', 'receipts', 'audio']) {
    await press(page, `view-${view}-btn`);
    await focusIs(page, `${view}-heading`, `開啟 ${view}`);
    await press(page, 'back-btn');
    await expect(page.locator('#thread-heading')).toBeVisible();
    await focusIs(page, `view-${view}-btn`, `從 ${view} 返回`);
  }
  await press(page, 'back-btn');
  await expect(page.locator('#thread-id-input')).toBeVisible();
  await focusIs(page, 'open-thread-btn', '返回首頁');
});

// 送出接手後回應中斷，查核原操作後出現人工確認。claim 與 take-over 都只能送出一次。
async function claimThenConfirm(page, scenario, beforeConfirm) {
  scenario.fault('claim', { apply: true, cut: true });
  await press(page, 'claim-btn');
  await expect(page.locator('#recheck-btn')).toBeVisible();
  await focusIs(page, 'thread-heading', '接手結果不明');
  await beforeConfirm('結果不明');
  await press(page, 'recheck-btn');
  await expect(page.locator('#confirm-take-over-btn')).toBeVisible();
  await focusIs(page, 'thread-heading', '查核後等待確認');
  await beforeConfirm('等待確認');
  await press(page, 'confirm-take-over-btn');
  await expect(page.locator('#confirm-take-over-btn')).toHaveCount(0);
  await expect(app(page)).toContainText('HUMAN_ACTIVE');
  await focusIs(page, 'thread-heading', '確認接手');
  expect(scenario.writes().map(c => c.action)).toEqual(['claim', 'take-over']);
}

// 同一套 RWD 工作台在各寬度以既有合成 API 進行選店，核對瀏覽器實際送出的內容與焦點。
async function switchStoreReflowed(page, scenario, testInfo, lens) {
  const option = { label: '山海旅宿', tenant_id: 'B', selection_id: 'b'.repeat(32) };
  const first = { tenant_id: 'A', actor_id: ID.staff, subject_kind: 'MERCHANT_USER', login_ref: 'c'.repeat(32),
    capabilities: ['workbench:read', 'workbench:write'], available_views: [],
    store_snapshot: 'a'.repeat(64), store_label: '海行旅行社', store_choices: [option] };
  const second = { ...first, tenant_id: option.tenant_id, store_label: option.label,
    capabilities: ['workbench:read'], available_views: [], store_snapshot: 'b'.repeat(64), store_choices: [] };
  await page.reload();
  scenario.fault('context', { response: { status: 200, json: first } });
  await login(page);
  await press(page, 'switch-store-btn');
  await focusIs(page, 'store-choice', '尚未選店');
  await page.selectOption('#store-choice', option.selection_id);
  await reflows(page, testInfo, '選店');
  scenario.fault('context', { response: { status: 200, json: second } });
  scenario.fault('home', { response: { status: 200, json: { items: [] } } });
  const switching = page.waitForRequest(req => req.method() === 'POST' && req.url().endsWith('/v1/context'));
  const reading = page.waitForRequest(req => req.method() === 'GET' && req.url().endsWith('/v1/workbench/home'));
  await press(page, 'switch-store-btn');
  await expect(app(page)).toContainText('店家 山海旅宿');
  await focusIs(page, 'home-heading', '切換店家');
  const post = await switching;
  expect(post.postDataJSON()).toEqual({ selection_id: option.selection_id });
  expect(post.headers()['x-store-snapshot']).toBe(first.store_snapshot);
  expect((await reading).headers()['x-store-snapshot']).toBe(second.store_snapshot);
  await expect(page.locator('#switch-store-btn, #open-proposal-btn')).toHaveCount(0);
  await reflows(page, testInfo, '切換後工作台');
  // 查詢尚在途時登出、重登另一店。即使舊店資料成功回來也不能重繪新畫面的輸入。
  const late = gate();
  scenario.fault('search', { gate: late.wait, response: { status: 200, json: { items: [{
    tenant_id: 'B', work_id: ID.work, objective: '山海限定工作', work_type: 'BOOKING', status: 'RUNNING', matched_by: ['q'],
  }] } } });
  await page.fill('#work-query', '山海');
  await tabTo(page, 'work-date', lens);
  await tabTo(page, 'search-works-btn', lens);
  const searching = page.waitForRequest(req => new URL(req.url()).pathname === '/v1/search');
  await page.keyboard.press('Enter');
  const query = await searching;
  expect(query.headers()['x-store-snapshot']).toBe(second.store_snapshot);
  await expect(app(page)).toContainText('讀取中');
  await press(page, 'logout-btn');
  const returned = { ...first, login_ref: 'f'.repeat(32), store_snapshot: 'f'.repeat(64) };
  scenario.fault('context', { response: { status: 200, json: returned } });
  await login(page);
  await page.fill('#thread-id-input', ID.thread);
  const input = await page.locator('#thread-id-input').elementHandle();
  late.open();
  await (await query.response()).finished();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  expect(await input.evaluate(el => el.isConnected && el.value)).toBe(ID.thread);
  await expect(app(page)).not.toContainText('山海限定工作');
  await expect(app(page)).toContainText('海行旅行社');
  // 同一分頁的未送交代只在原身分、原案件重驗成功後恢復。每次登入換發快照。
  const start = scenario.calls.length;
  const intent = '不對外的集合說明';
  const works = { response: { status: 200, json: { items: [] } } };
  async function openDraft(context) {
    scenario.fault('works', works);
    await press(page, 'open-works-btn');
    scenario.fault('home', { response: { status: 200, json: { items: [],
      available_cases: [{ case_id: ID.case, label: '集合說明' }] } } });
    const home = page.waitForRequest(req => req.method() === 'GET' && req.url().endsWith('/v1/workbench/home'));
    await press(page, 'open-proposal-btn');
    await expect(page.locator('#proposal-heading')).toBeFocused();
    expect((await home).headers()['x-store-snapshot']).toBe(context.store_snapshot);
  }
  await openDraft(returned);
  await page.selectOption('#proposal-case', ID.case);
  await page.fill('#proposal-intent', intent);
  scenario.fault('works', { response: { status: 401, json: { code: 'SESSION_INVALID' } } });
  await page.locator('#back-btn').press('Enter');
  await expect(app(page)).toContainText('登入逾時');
  await expect(page.locator('#proposal-intent')).toHaveCount(0);
  const renewed = { ...first, login_ref: 'd'.repeat(32), store_snapshot: 'd'.repeat(64) };
  scenario.fault('context', { response: { status: 200, json: renewed } });
  await login(page);
  await openDraft(renewed);
  await expect(page.locator('#proposal-case')).toHaveValue(ID.case);
  await expect(page.locator('#proposal-intent')).toHaveValue(intent);
  scenario.fault('works', works);
  await page.locator('#back-btn').press('Enter');
  await expect(page.locator('#open-proposal-btn')).toBeFocused();
  await page.locator('#back-btn').press('Enter');
  await expect(page.locator('#open-works-btn')).toBeFocused();
  scenario.revoked = true;
  await press(page, 'open-works-btn');
  await expect(page.locator('#login-btn')).toBeVisible();
  await expect(app(page)).not.toContainText('海行旅行社');
  await expect(page.locator('#open-decisions-btn, #switch-store-btn')).toHaveCount(0);
  scenario.revoked = false;
  const restored = { ...first, login_ref: 'e'.repeat(32), store_snapshot: 'e'.repeat(64) };
  scenario.fault('context', { response: { status: 200, json: restored } });
  await login(page);
  await openDraft(restored);
  await expect(page.locator('#proposal-case')).toHaveValue('');
  await expect(page.locator('#proposal-intent')).toHaveValue('');
  expect(scenario.calls.slice(start).every(call => call.method === 'GET')).toBe(true);
}

const LONG_CASE = { long: true, voiceAudio: ['CONSENT_REQUIRED', 'DENIED'], transcriptAudio: ['REDACTED'] };

for (const width of [320, 390, 1280]) {
  test(`RWD-${width} 寬 ${width} CSS px 沒有水平捲動、裁切或遮擋，含長識別碼與長 business_key，並完成兩筆決定`, async ({ page, open, lens }, testInfo) => {
    await page.setViewportSize({ width, height: 800 });
    const scenario = await open(LONG_CASE);
    await reflows(page, testInfo, '登入');
    await login(page);
    await reflows(page, testInfo, '首頁');
    await page.fill('#thread-id-input', ID.thread);
    await page.click('#open-thread-btn');
    await expect(app(page)).toContainText(LONG.business_key);
    await expect(app(page)).toContainText(LONG.external_ref);
    await reflows(page, testInfo, 'Thread');
    for (const view of ['citations', 'receipts', 'audio']) {
      await page.click(`#view-${view}-btn`);
      await expect(page.locator(`#${view}-heading`)).toBeVisible();
      await reflows(page, testInfo, view);
      await page.click('#back-btn');
      await expect(page.locator('#thread-heading')).toBeVisible();
    }
    await claimThenConfirm(page, scenario, view => reflows(page, testInfo, view));
    await page.click('#transfer-submit');
    await expect(app(page)).toContainText(LONG.transfer_id);
    await reflows(page, testInfo, '轉接收據');
    scenario.fault('timeline', { response: UNAVAILABLE });
    await page.click('#thread-refresh-btn');
    await expect(app(page)).toContainText('CHANNEL_UNAVAILABLE');
    await reflows(page, testInfo, '讀取失敗');
    await page.click('#back-btn');
    await decidesReflowed(page, scenario, testInfo);
    await switchStoreReflowed(page, scenario, testInfo, lens);
  });
}

// 以 1280x1024 為 100%，放大後的可用 CSS px 等比縮小。這是等效重排，不是操作瀏覽器的縮放功能。
for (const [zoom, viewport] of [[100, { width: 1280, height: 1024 }], [200, { width: 640, height: 512 }], [400, { width: 320, height: 256 }]]) {
  test.describe(() => {
    test.use({ viewport, deviceScaleFactor: zoom / 100 });
    test(`ZOOM-${zoom} 等效 ${zoom}% 縮放下可檢閱並完成接手確認與兩筆決定`, async ({ page, open, lens }, testInfo) => {
      const scenario = await open(LONG_CASE);
      expect(await page.evaluate(() => [innerWidth, innerHeight, devicePixelRatio])).toEqual([viewport.width, viewport.height, zoom / 100]);
      await openThread(page);
      await reflows(page, testInfo, 'Thread');
      await claimThenConfirm(page, scenario, async view => {
        await reflows(page, testInfo, view);
        if (view !== '等待確認') return;
        await expect(app(page)).toContainText(`Owner ${ID.staff}、epoch 3`);
        await tabTo(page, 'confirm-take-over-btn');
        await expect(page.locator('#confirm-take-over-btn')).toBeInViewport({ ratio: 1 });
        await focusPainted(page, lens, '確認接手按鈕');
      });
      await page.click('#back-btn');
      await decidesReflowed(page, scenario, testInfo);
    });
  });
}

const REASONS = {
  CONSENT_REQUIRED: '需要先取得錄音同意', NOT_RECORDED: '沒有錄音', REDACTED: '已依保留政策刪除', EXPIRED: '保存期限已過',
  METADATA_ONLY: '僅保留錄音中繼資料', DENIED: '沒有播放這段錄音的權限', UNAVAILABLE: '沒有可播放的錄音檔案',
  UNKNOWN: '無法判定錄音存取狀態',
};

test('AUDIO-01 八種不可播放狀態在 Session 與錄音頁都有可見原因', async ({ page, open }) => {
  expect(Object.keys(REASONS)).toEqual(AUDIO_STATUSES);
  const scenario = await open({ voiceAudio: AUDIO_STATUSES });
  await openThread(page);
  const voices = scenario.sessions.filter(s => s.audio);
  expect(voices).toHaveLength(8);
  for (const { session_id, audio } of voices) {
    await expect(page.locator(`li[data-session-id="${session_id}"]`).getByText(REASONS[audio.access_status])).toBeVisible();
  }
  await page.click('#view-audio-btn');
  await expect(page.locator('#audio-heading')).toBeVisible();
  for (const { session_id, audio } of voices) {
    await expect(app(page).locator('li', { hasText: session_id })).toContainText(REASONS[audio.access_status]);
  }
});

test('AUDIO-02 逐字稿自己的錄音狀態也有可見原因', async ({ page, open }) => {
  // 事件可有與 session 不同的錄音紀錄，見 timeline_projection.py 的 _resolve_audio_access()。
  const scenario = await open({ transcriptAudio: AUDIO_STATUSES });
  await openThread(page);
  for (const { event_id, audio } of scenario.events.filter(e => e.event_type === 'TRANSCRIPT')) {
    await expect.soft(page.locator(`li[data-event-id="${event_id}"]`), audio.access_status)
      .toContainText(REASONS[audio.access_status], { timeout: 1000 });
  }
});

test('AUDIO-03 不需音訊即可完成轉接查核、回覆與兩筆決定', async ({ page, open }) => {
  await page.addInitScript(() => {
    window.audioUse = [];
    HTMLMediaElement.prototype.play = async function () { window.audioUse.push('play'); };
    for (const name of ['AudioContext', 'webkitAudioContext', 'Audio']) window[name] = class { constructor() { window.audioUse.push(name); } };
  });
  const scenario = await open();
  await openThread(page);
  await page.click('#claim-btn');
  await expect(app(page)).toContainText('HUMAN_ACTIVE');
  await page.click('#transfer-submit');
  await page.click('#check-transfer-btn');
  await expect(app(page)).toContainText('已查核尚未接通');
  await page.fill('#reply-text', '已查核轉接狀態，改以文字回覆');
  await page.click('#reply-submit');
  await expect(app(page)).toContainText('尚未確認，不得顯示為已送出');
  await expect(page.locator('li.event')).toHaveCount(7);
  expect(scenario.posts('reply')).toHaveLength(1);
  await page.click('#back-btn');
  for (const kind of ['refund', 'booking']) {
    await openDecision(page, kind);
    await showsCard(page, scenario, kind);
    await page.check('#decision-option-0');
    await page.click('#choose-btn');
    await decided(page, '已同意');
    await page.click('#back-btn');
  }
  expect(scenario.desk.accepted).toHaveLength(2);
  expect(await page.locator('audio,video').count()).toBe(0);
  expect(await page.evaluate(() => window.audioUse)).toEqual([]);
});

test('NEG-01 回覆或決定結果不明：只能查核，查到原結果後不重送', async ({ page, open }) => {
  const scenario = await open();
  await openThread(page);
  await page.click('#claim-btn');
  await expect(app(page)).toContainText('HUMAN_ACTIVE');
  const before = scenario.writes().length;
  await page.fill('#reply-text', '只能送出一次');
  scenario.fault('reply', { apply: true, cut: true });
  await press(page, 'reply-submit');
  await expect(app(page)).toContainText('上一個操作的結果尚未確認，請勿重新送出');
  await focusIs(page, 'thread-heading', '回覆結果不明');
  await expect(page.locator('#threadApp button')).toHaveText(['重新查核', '返回', '登出']);
  await page.keyboard.press('Enter');
  await press(page, 'recheck-btn');
  await expect(page.locator('#reply-submit')).toBeVisible();
  await expect(page.locator(`li[data-event-id="${scenario.posts('reply')[0].key}"]`)).toBeVisible();
  await focusIs(page, 'thread-heading', '查核完成');
  expect(scenario.posts('reply')).toHaveLength(1);
  expect(scenario.writes()).toHaveLength(before + 1);

  // 決定已成立但回應中斷，查核後直接顯示原決定。沒有送達的那一筆仍待決定，由真人重新選擇。
  await page.click('#back-btn');
  for (const [kind, apply] of [['refund', true], ['booking', false]]) {
    const action = kind === 'refund' ? 'decide' : 'approve';
    await openDecision(page, kind);
    await page.check('#decision-option-0');
    scenario.fault(action, { apply, cut: true });
    await press(page, 'choose-btn');
    await expect(app(page)).toContainText('這次決定的結果尚未確認，請勿重新送出');
    await focusIs(page, 'decision-heading', `${kind} 決定結果不明`);
    await expect(page.locator('#threadApp button')).toHaveText(['重新查核', '返回', '登出']);
    await press(page, 'recheck-btn');
    if (!apply) {
      await expect(page.locator('#decision-notice')).toContainText('沒有查到上次送出的決定');
      expect(scenario.posts(action)).toHaveLength(1);
      await page.check('#decision-option-0');
      await press(page, 'choose-btn');
    }
    await decided(page, '已同意');
    expect(scenario.posts(action)).toHaveLength(apply ? 1 : 2);
    await page.click('#back-btn');
  }
  expect(scenario.desk.accepted).toEqual([['refund', 'APPROVE_EXCEPTION'], ['booking', 'approve']]);
});

test('NEG-02 轉接回應中斷：重新查核以原鍵查到狀態並恢復操作，不重送', async ({ page, open }) => {
  const scenario = await open();
  await openThread(page);
  scenario.fault('transfer', { apply: true, response: UNAVAILABLE });
  await press(page, 'transfer-submit');
  await expect(page.locator('#recheck-btn')).toBeVisible();
  await focusIs(page, 'thread-heading', '轉接結果不明');
  await press(page, 'recheck-btn');
  await expect(app(page)).toContainText('上次轉接結果：已查核尚未接通（REQUESTED）');
  await focusIs(page, 'thread-heading', '查到原轉接');
  await expect(page.locator('#claim-btn')).toBeVisible();
  const { key, body } = scenario.posts('transfer')[0];
  expect(scenario.posts('transfer-evidence').map(c => c.body))
    .toEqual([{ case_id: ID.voiceCase, session_id: body.session_id, attempt_id: key }]);
  await press(page, 'check-transfer-btn');
  await expect(app(page)).toContainText('上次轉接結果：已查核接通');
  await expect(app(page)).not.toContainText('transfer_id');
  expect(scenario.writes().map(c => c.action)).toEqual(['transfer']);
});

test('NEG-03 撤權：寫入或讀取被拒後清空受限資料，不再送出', async ({ page, open }) => {
  for (const when of ['寫入', '讀取']) {
    const scenario = await open();
    await openThread(page);
    await page.click('#claim-btn');
    await expect(app(page)).toContainText('HUMAN_ACTIVE');
    await page.fill('#reply-text', '撤權前輸入的內容');
    const before = scenario.writes().length;
    scenario.revoked = true;
    await press(page, when === '寫入' ? 'reply-submit' : 'thread-refresh-btn');
    await expect(app(page)).toContainText('工作階段已被收回');
    await focusIs(page, 'home-heading', `${when}被撤權`);
    const left = await page.evaluate(() => ({ html: document.documentElement.outerHTML, title: document.title, url: location.href,
      fields: [...document.querySelectorAll('input,textarea,select')].map(el => [el.id, el.value]),
      stored: localStorage.length + sessionStorage.length, cookie: document.cookie }));
    for (const [name, value] of Object.entries({ ...ID, ...scenario.refs, text: '撤權前輸入的內容' })) {
      expect(JSON.stringify(left).includes(value), `${when}被撤權後不得留下 ${name}`).toBe(false);
    }
    expect(left.fields).toEqual([['login-owner', '']]);
    expect([left.stored, left.cookie]).toEqual([0, '']);
    expect(scenario.writes()).toHaveLength(before + (when === '寫入' ? 1 : 0));
    // 用同一身分重新登入仍被拒絕，也不會補送先前的寫入。
    await page.fill('#login-owner', 'staff');
    await redraw(page, () => page.click('#login-btn'));
    expect(scenario.calls.at(-1).action).toBe('context');
    await expect(page.locator('#login-btn')).toBeVisible();
    expect(scenario.writes()).toHaveLength(before + (when === '寫入' ? 1 : 0));
  }
  // 停在決定畫面時撤權：這次決定不成立，原因、證據與金額都不留在畫面。
  const scenario = await open();
  await login(page);
  await openDecision(page, 'refund');
  await page.check('#decision-option-0');
  scenario.revoked = true;
  await press(page, 'choose-btn');
  await expect(app(page)).toContainText('工作階段已被收回');
  await focusIs(page, 'home-heading', '決定時被撤權');
  const { id, payload_hash, reason, evidence_summary } = scenario.desk.cards[DECISION.refund];
  const html = await page.content();
  for (const value of [id, payload_hash, reason, evidence_summary]) expect(html.includes(value)).toBe(false);
  expect(scenario.desk.accepted).toEqual([]);
});

test('NEG-04 讀取失敗可重試，已完成的寫入不重送。過期、內容變更或他人已處理的決定被拒並顯示目前狀態', async ({ page, open }) => {
  const scenario = await open();
  await openThread(page);
  await page.click('#claim-btn');
  await expect(app(page)).toContainText('HUMAN_ACTIVE');
  const before = scenario.writes().length;
  await page.fill('#reply-text', '寫入成功但重新讀取失敗');
  scenario.fault('timeline', { response: UNAVAILABLE });
  await press(page, 'reply-submit');
  await expect(app(page)).toContainText('CHANNEL_UNAVAILABLE');
  await expect(app(page)).not.toContainText(ID.thread);
  await focusIs(page, 'home-heading', '讀取失敗');
  scenario.fault('timeline', { response: UNAVAILABLE });
  await redraw(page, () => press(page, 'recheck-btn'));
  await expect(app(page)).toContainText('CHANNEL_UNAVAILABLE');
  await focusIs(page, 'recheck-btn', '重試仍失敗');
  await press(page, 'recheck-btn');
  await expect(page.locator(`li[data-event-id="${scenario.posts('reply')[0].key}"]`)).toBeVisible();
  await focusIs(page, 'thread-heading', '重試成功');
  expect(scenario.posts('reply')).toHaveLength(1);
  expect(scenario.writes()).toHaveLength(before + 1);

  for (const [status, label, reason] of [['EXPIRED', '已過期', '決策已過期'], ['CHANGED', '內容已變更', '內容已變更'], ['REJECTED', '已拒絕', '決策已處理']]) {
    const late = await open();
    await login(page);
    await openDecision(page, 'refund');
    await page.check('#decision-option-0');
    Object.assign(late.desk.cards[DECISION.refund], { status, ...(status === 'REJECTED' ? { selected_option_id: 'KEEP_ORIGINAL', decided_by: ID.colleague } : {}) });
    await press(page, 'choose-btn');
    await expect(page.locator('#decision-notice')).toContainText(`這次決定沒有成立：${reason}`);
    await decided(page, label);
    await expect(page.locator('#choose-btn')).toHaveCount(0);
    await focusIs(page, 'decision-heading', `${label} 的決定被拒`);
    if (status === 'REJECTED') await expect(app(page)).toContainText('維持原條件');
    expect(late.desk.accepted).toEqual([]);
    expect(choices(late)).toHaveLength(1);
  }
});

test('NEG-05 送出中連按不重複寫入', async ({ page, open }) => {
  const scenario = await open();
  await openThread(page);
  await page.click('#claim-btn');
  await expect(app(page)).toContainText('HUMAN_ACTIVE');
  const { wait, open: release } = gate();
  await page.fill('#reply-text', '連按只算一次');
  scenario.fault('reply', { gate: wait });
  await tabTo(page, 'reply-submit');
  for (let i = 0; i < 3; i++) await page.keyboard.press('Enter');
  await expect.poll(() => scenario.posts('reply').length).toBe(1);
  release();
  await expect(page.locator('li.event')).toHaveCount(7);
  expect(scenario.posts('reply')).toHaveLength(1);
  await page.click('#back-btn');
  await openDecision(page, 'booking');
  await page.check('#decision-option-0');
  const held = gate();
  scenario.fault('approve', { gate: held.wait });
  await tabTo(page, 'choose-btn');
  for (let i = 0; i < 3; i++) await page.keyboard.press('Enter');
  await expect.poll(() => scenario.posts('approve').length).toBe(1);
  held.open();
  await decided(page, '已同意');
  expect(scenario.posts('approve')).toHaveLength(1);
  expect(scenario.desk.accepted).toEqual([['booking', 'approve']]);
});

test('NEG-06 併入 Work 結果不明：查核失敗與尚未查到都保留原因，只有真人能再送', async ({ page, open }) => {
  const scenario = await open();
  await openThread(page);
  await typeInto(page, 'take-over-reason', '沒有送達的原因');
  // 請求沒有生效，只看到連線中斷。
  scenario.fault('take-over', { cut: true });
  await press(page, 'claim-btn');
  await expect(app(page)).toContainText('Work 操作查核中');
  await focusIs(page, 'home-heading', '併入 Work 結果不明');
  await expect(page.locator('#resend-take-over-btn')).toHaveCount(0);
  scenario.fault('takeover-evidence', { response: UNAVAILABLE });
  await redraw(page, () => press(page, 'recheck-btn'));
  await expect(app(page)).toContainText('查核暫時失敗');
  await expect(app(page)).toContainText('沒有送達的原因');
  await expect(page.locator('#resend-take-over-btn')).toHaveCount(0);
  await focusIs(page, 'recheck-btn', '查核暫時失敗');
  const timeline = scenario.timeline();
  Object.assign(timeline.header, { active_work: null, active_work_status: 'UNKNOWN' });
  scenario.fault('timeline', { response: { status: 200, json: timeline } });
  await redraw(page, () => press(page, 'recheck-btn'));
  await expect(app(page)).toContainText('結果尚未確認');
  await expect(app(page)).not.toContainText(/查核暫時失敗|原租約已失效/);
  await expect(page.locator('#resend-take-over-btn')).toHaveCount(0);
  await focusIs(page, 'recheck-btn', '租約未變但無活動工作');
  await redraw(page, () => press(page, 'recheck-btn'));
  await expect(app(page)).toContainText('尚未查到');
  await expect(app(page)).toContainText('沒有送達的原因');
  await focusIs(page, 'recheck-btn', '尚未查到');
  expect(scenario.posts('take-over')).toHaveLength(1);
  await press(page, 'resend-take-over-btn');
  await expect(app(page)).toContainText('HUMAN_ACTIVE');
  await focusIs(page, 'thread-heading', '再次送出');
  expect(scenario.posts('take-over').map(c => c.body.reason)).toEqual(['沒有送達的原因', '沒有送達的原因']);
  const [first, second] = scenario.posts('take-over');
  expect(first.key).toBeTruthy();
  expect([second.key, second.body]).toEqual([first.key, first.body]);
  expect(scenario.takeovers).toHaveLength(1);

  await test.step('交還已成立但回應中斷，旅客再次排隊後依新租約接手', async () => {
    scenario.fault('return-to-ai', { apply: true, cut: true });
    await press(page, 'release-btn');
    await expect(app(page)).toContainText('Work 操作查核中');
    expect(scenario.ownership.state).toBe('AI_ACTIVE');
    const attempt = '7c9e6679-7425-40de-944b-000000000904';
    scenario.claimEpoch = 7;
    Object.assign(scenario.ownership, { state: 'HUMAN_QUEUED', owner_epoch: 7,
      handoff_attempt: { tenant_id: ID.tenant, id: attempt } });
    await press(page, 'recheck-btn');
    await expect(app(page)).toContainText('HUMAN_QUEUED　epoch 7');
    await expect(app(page)).toContainText(/原租約.*無法確認/);
    await typeInto(page, 'take-over-reason', '第二次請求真人');
    await press(page, 'claim-btn');
    await expect(app(page)).toContainText('HUMAN_ACTIVE　epoch 8');
    expect(scenario.posts('return-to-ai')).toHaveLength(1);
    expect(scenario.posts('claim').map(c => c.body.expected_epoch)).toEqual([2, 7]);
    expect(scenario.posts('take-over').at(-1).body).toEqual({ case_id: ID.case, reason: '第二次請求真人',
      expected_lease: { thread_id: ID.thread, attempt_id: attempt, owner_epoch: 8 } });
    expect(scenario.takeovers.map(row => row.owner_epoch)).toEqual([3, 8]);
  });
});

test('NEG-07 轉接沒有送達：查核失敗與尚未查到都不重送，真人再送後沿用同一鍵', async ({ page, open }, testInfo) => {
  await page.setViewportSize({ width: 320, height: 800 });
  const scenario = await open(LONG_CASE);
  await openThread(page);
  // 請求沒有生效，只看到連線中斷。
  scenario.fault('transfer', { cut: true });
  await press(page, 'transfer-submit');
  await expect(page.locator('#recheck-btn')).toBeVisible();
  scenario.fault('transfer-evidence', { response: UNAVAILABLE });
  await redraw(page, () => press(page, 'recheck-btn'));
  await expect(app(page)).toContainText('轉接查核暫時失敗');
  await expect(page.locator('#resend-transfer-btn')).toHaveCount(0);
  for (let i = 0; i < 2; i++) {
    await redraw(page, () => press(page, 'recheck-btn'));
    await expect(app(page)).toContainText('尚未查到這次轉接的紀錄');
    await expect(page.locator('[data-act="recheck"]')).toHaveCount(1);
    await expect(page.locator('#actions-panel button')).toHaveCount(0);
  }
  await focusIs(page, 'recheck-btn', '尚未查到');
  await reflows(page, testInfo, '尚未查到');
  expect(scenario.writes().map(c => c.action)).toEqual(['transfer']);
  await press(page, 'resend-transfer-btn');
  await expect(app(page)).toContainText('已送出轉接請求');
  await expect(page.locator('#claim-btn')).toBeVisible();
  await focusIs(page, 'thread-heading', '再次送出');
  const [first, second] = scenario.posts('transfer');
  expect([second.key, second.body]).toEqual([first.key, first.body]);
  expect(scenario.posts('transfer')).toHaveLength(2);
  expect(scenario.transfers.map(t => t.attempt_id)).toEqual([first.key]);
});
