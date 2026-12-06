import { defineConfig } from '@playwright/test'
import { fileURLToPath } from 'node:url'

const baseURL = 'http://127.0.0.1:8766'

export default defineConfig({
  testDir: './tests',
  use: { baseURL, channel: 'chrome' },
  webServer: {
    command: 'python -m web.tests.serve',
    cwd: fileURLToPath(new URL('../', import.meta.url)),
    url: baseURL,
  },
})
