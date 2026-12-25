import { defineConfig } from '@playwright/test';

// 案例不重試、不允許 test.only。伺服器由每個案例自行在 127.0.0.1 啟動，見 server.mjs。
export default defineConfig({
  testDir: '.',
  testMatch: 'workbench.spec.mjs',
  outputDir: 'test-results/artifacts',
  forbidOnly: true,
  retries: 0,
  workers: 2,
  timeout: 90_000,
  expect: { timeout: 5_000 },
  reporter: [['list'], ['json', { outputFile: 'test-results/results.json' }]],
  use: {
    headless: true,
    locale: 'zh-TW',
    screenshot: 'only-on-failure',
    trace: 'retain-on-failure',
  },
  // 每個案例在三種瀏覽器各執行一次。project 名稱就是瀏覽器名稱，工作流程據此逐筆核對。
  projects: [
    // 使用完整 Chromium 的 headless 模式，不用精簡的 headless shell。
    { name: 'chromium', use: { browserName: 'chromium', channel: 'chromium' } },
    { name: 'firefox', use: { browserName: 'firefox' } },
    { name: 'webkit', use: { browserName: 'webkit' } },
  ],
});
