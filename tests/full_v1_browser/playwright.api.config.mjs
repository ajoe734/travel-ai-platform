import base from './playwright.config.mjs';

// 觸控案例的環境。以工作台支援的最窄寬度執行，全部操作都用觸控。
const touch = { viewport: { width: 320, height: 568 }, deviceScaleFactor: 2, hasTouch: true, isMobile: true };
const engineUse = (name, use) => name === 'firefox'
  ? { ...use, launchOptions: { ...(use.launchOptions ?? {}), firefoxUserPrefs: { 'media.autoplay.default': 0, 'media.volume_scale': '0.0' } } }
  : use;

// 正式 API 與 PostgreSQL 的案例。瀏覽器清單、不重試與不允許 test.only 沿用 playwright.config.mjs，
// 案例與結果分開存放，不混入合成 API 的必要清單。
export default {
  ...base,
  testMatch: 'api.spec.mjs',
  outputDir: 'api-test-results/artifacts',
  expect: { timeout: 10_000 },
  reporter: [['list'], ['json', { outputFile: 'api-test-results/results.json' }]],
  // 桌面專案維持原名與原案例。觸控案例（TOUCH- 開頭）在同一種瀏覽器的 -touch 專案執行。
  // 三種瀏覽器都啟用觸控與行動版面，實際能力由 TOUCH-ENV 核對。
  projects: base.projects.flatMap(({ name, use }) => {
    const baseUse = engineUse(name, use);
    return [
      { name, use: baseUse, grepInvert: /TOUCH-/ },
      { name: `${name}-touch`, grep: /TOUCH-/, use: { ...baseUse, ...touch } },
    ];
  }),
};
