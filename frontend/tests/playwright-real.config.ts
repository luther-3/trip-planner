import { defineConfig } from '@playwright/test'
import { qaBrowser } from './playwright-qa.ts'
import { realFixture } from './real-fixture.ts'

const { baseURL, additionalOrigin, testMatch } = realFixture()

export default defineConfig({
  testDir: './e2e',
  testMatch,
  workers: 1,
  timeout: 180_000,
  expect: { timeout: 20_000 },
  reporter: 'line',
  use: qaBrowser(baseURL, additionalOrigin),
})
