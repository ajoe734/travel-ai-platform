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
    browserName: 'chromium',
    // 使用完整 Chromium 的 headless 模式，不用精簡的 headless shell。
    channel: 'chromium',
    headless: true,
    locale: 'zh-TW',
    screenshot: 'only-on-failure',
    trace: 'retain-on-failure',
  },
});
