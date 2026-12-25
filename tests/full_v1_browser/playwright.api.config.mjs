import base from './playwright.config.mjs';

// 正式 API 與 PostgreSQL 的案例。瀏覽器清單、不重試與不允許 test.only 沿用 playwright.config.mjs，
// 案例與結果分開存放，不混入合成 API 的必要清單。
export default {
  ...base,
  testMatch: 'api.spec.mjs',
  outputDir: 'api-test-results/artifacts',
  expect: { timeout: 10_000 },
  reporter: [['list'], ['json', { outputFile: 'api-test-results/results.json' }]],
};
