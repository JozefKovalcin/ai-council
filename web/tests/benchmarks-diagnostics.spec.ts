import { expect, test } from '@playwright/test'

test('runs blinded A-E benchmark comparison, saves human review, and reveals metrics', async ({ page }) => {
  const consoleErrors: string[] = []
  page.on('console', (message) => {
    if (message.type() === 'error') consoleErrors.push(message.text())
  })

  await page.goto('/#benchmarks')
  await expect(page.getByRole('heading', { name: 'Benchmarking' })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Measured RX 9070 XT hardware baselines' })).toBeVisible()

  await page.getByLabel('Fixture').selectOption('requirement-extraction')
  await page.getByLabel('Locale').selectOption('en')
  await page.getByRole('button', { name: 'Create A–E comparison' }).click()

  await expect(page.getByRole('heading', { name: /Active comparison · requirement-extraction \(EN\)/ })).toBeVisible()
  await expect(page.getByRole('table').first().getByText('pending authorization')).toHaveCount(4)

  await page.getByRole('button', { name: 'Run local-only arm (E)' }).click()
  await expect(page.getByText('Local-only arm (E) completed and scored deterministically.')).toBeVisible()

  // Before reveal: blind review panel must NOT disclose Arm E or model label.
  const blindPanel = page.locator('.benchmark-blind-panel')
  await expect(blindPanel.getByRole('heading', { name: 'Blinded review' })).toBeVisible()
  await expect(blindPanel).not.toContainText('Local-only council')
  await expect(blindPanel).not.toContainText('gemma4:12b')

  const completedCard = blindPanel.locator('article.benchmark-candidate').filter({ hasText: 'Deterministic check: Pass' }).first()
  await expect(completedCard).toBeVisible()
  await completedCard.getByLabel('Clarity (1–5)').selectOption('5')
  await completedCard.getByLabel('Accuracy (1–5)').selectOption('5')
  await completedCard.getByLabel('Human evaluation notes').fill('All expected IDs matched cleanly.')
  await completedCard.getByLabel('Mark as preferred candidate').check()
  await completedCard.getByRole('button', { name: 'Save review' }).click()
  await expect(completedCard.getByText(/Saved review for Candidate \d\./)).toBeVisible()

  await page.getByRole('button', { name: 'Reveal models & metrics' }).click()
  await expect(page.getByText('Identities revealed')).toBeVisible()
  await expect(blindPanel.getByText(/Arm E: Local-only council/)).toBeVisible()
  await expect(blindPanel.getByText('gemma4:12b')).toBeVisible()
  await expect(blindPanel.getByText('1 local / 0 cloud')).toBeVisible()
  expect(consoleErrors).toEqual([])
})

test('shows redacted diagnostics, security boundaries, and all five providers', async ({ page }) => {
  const consoleErrors: string[] = []
  page.on('console', (message) => {
    if (message.type() === 'error') consoleErrors.push(message.text())
  })

  await page.goto('/#diagnostics')
  await expect(page.getByRole('heading', { name: 'Diagnostics' })).toBeVisible()
  await expect(page.getByText('Schema v14')).toBeVisible()
  await expect(page.getByText('Loopback-only binding (127.0.0.1)')).toBeVisible()
  await expect(page.getByText('Cloud API key environment variables stripped')).toBeVisible()
  await expect(page.getByText('Per-request explicit cloud authorization required')).toBeVisible()

  const providersTable = page.getByRole('region', { name: 'Provider health & CLI discovery' })
  await expect(providersTable.getByText('Ollama', { exact: true })).toBeVisible()
  await expect(providersTable.getByText('Codex', { exact: true })).toBeVisible()
  await expect(providersTable.getByText('Claude', { exact: true })).toBeVisible()
  await expect(providersTable.getByText('Gemini', { exact: true })).toBeVisible()
  await expect(providersTable.getByText('Kimi', { exact: true })).toBeVisible()

  await page.getByRole('button', { name: 'Refresh diagnostics' }).click()
  await expect(page.getByText('Schema v14')).toBeVisible()
  expect(consoleErrors).toEqual([])
})

test('fits narrow viewport in dark mode across new pages and renders benchmark outputs as text', async ({ page }) => {
  const consoleErrors: string[] = []
  page.on('console', (message) => {
    if (message.type() === 'error') consoleErrors.push(message.text())
  })

  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/#workflows')
  await page.getByRole('button', { name: 'Switch to dark mode' }).click()
  await expect(page.getByRole('heading', { name: 'Workflow Editor' })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true)

  await page.goto('/#diagnostics')
  await expect(page.getByRole('heading', { name: 'Diagnostics' })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true)

  await page.goto('/#benchmarks')
  await expect(page.getByRole('heading', { name: 'Benchmarking' })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true)

  const xssPayload = '<img src=x onerror="window.__xss=1">'
  await page.getByLabel('Fixture').selectOption('requirement-extraction')
  await page.getByRole('button', { name: 'Create A–E comparison' }).click()
  await expect(page.getByRole('heading', { name: /Active comparison · requirement-extraction/ })).toBeVisible()

  await page.getByText('Record external arm output (offline evaluation)').click()
  await page.getByLabel('Output JSON / text').fill(xssPayload)
  await page.getByRole('button', { name: 'Record arm output' }).click()
  await expect(page.getByText('Recorded offline output for Arm A.')).toBeVisible()
  await expect(page.locator('.benchmark-blind-panel pre').filter({ hasText: xssPayload })).toBeVisible()
  expect(await page.evaluate(() => (window as unknown as { __xss?: unknown }).__xss)).toBeUndefined()
  expect(consoleErrors).toEqual([])
})
