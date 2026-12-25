import { expect, test } from '@playwright/test'
import { readFile } from 'node:fs/promises'

test('opens recent sessions by status on the dashboard', async ({ page }) => {
  await page.goto('/#dashboard')
  const dashboard = page.getByRole('main', { name: 'Dashboard' })
  await expect(dashboard.getByRole('heading', { name: 'Dashboard' })).toBeVisible()
  await expect(dashboard.getByRole('region', { name: 'Recently completed' })
    .getByRole('link', { name: /Validate CSV offline without changing the source/ })).toBeVisible()
  const failed = dashboard.getByRole('region', { name: 'Needs attention' })
    .getByRole('link', { name: /Review a saved draft/ })
  await expect(failed).toBeVisible()
  for (const width of [320, 768, 1024, 1440]) {
    await page.setViewportSize({ width, height: 900 })
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
  }
  await failed.focus()
  await page.keyboard.press('Enter')
  await expect(page.getByRole('main').getByRole('heading', { name: 'Review a saved draft.' })).toBeVisible()
})

test('opens saved history, coverage, checkpoints and older sessions from SQLite', async ({ context, page, baseURL }) => {
  const unexpectedRequests: string[] = []
  page.on('request', (request) => {
    if (new URL(request.url()).origin !== baseURL) unexpectedRequests.push(request.url())
  })
  await context.grantPermissions(['clipboard-read', 'clipboard-write'])
  await page.goto('/')
  const detail = page.getByRole('main')
  await expect(detail.getByRole('heading', { name: 'Validate CSV offline without changing the source.' })).toBeVisible()
  await expect(detail.getByRole('heading', { name: 'Final coverage' })).toBeVisible()
  const findings = detail.getByRole('region', { name: 'Review findings' })
  await expect(findings.getByText('Check the source preservation requirement.')).toBeVisible()
  await expect(findings.locator('blockquote').first()).toContainText('without changing the source')
  await expect(findings.getByText('Needs a read-only fixture.')).toBeVisible()
  await expect(findings.locator('mark')).toHaveText(['source preservation'])
  await expect(detail.getByRole('region', { name: 'Final coverage' }).getByText('R002', { exact: true })).toBeVisible()
  await expect(detail.getByRole('region', { name: 'Final prompt' }).getByText(/<img src=x onerror=alert\(1\)>/)).toBeVisible()
  await expect(detail.locator('img')).toHaveCount(0)
  await detail.getByRole('button', { name: 'Copy prompt' }).click()
  await expect(detail.getByRole('status')).toHaveText('Copied')
  expect(await page.evaluate(() => navigator.clipboard.readText())).toContain('Validate CSV offline.')
  const proposal = detail.getByRole('group').filter({ hasText: 'Local proposal' })
  await proposal.getByText('Local proposal', { exact: true }).click()
  await expect(proposal.getByText('Proposal', { exact: true })).toBeVisible()
  await page.getByRole('link', { name: /Review a saved draft/ }).click()
  await expect(detail.getByRole('heading', { name: 'Saved synthesis' })).toBeVisible()
  await expect(detail.getByRole('button', { name: 'Export session' })).toHaveCount(0)
  await expect(detail.getByText('Final verification has yet to be saved.')).toBeVisible()
  await expect(detail.getByRole('heading', { name: 'Final coverage' })).toHaveCount(0)
  await page.reload()
  await expect(detail.getByRole('heading', { name: 'Review a saved draft.' })).toBeVisible()
  await page.getByRole('searchbox').fill('older workflow')
  await expect(page.getByRole('navigation').getByRole('link')).toHaveCount(1)
  await page.getByRole('link', { name: /Recover an older workflow/ }).click()
  await expect(detail.getByRole('region', { name: 'Final prompt' }).getByText('Legacy final', { exact: true })).toBeVisible()
  await expect(detail.getByRole('heading', { name: 'Final coverage' })).toHaveCount(0)
  expect(unexpectedRequests).toEqual([])
})

test('downloads a completed session in all three formats', async ({ page }) => {
  await page.goto('/')
  const prompt = page.getByRole('region', { name: 'Final prompt' })
  await expect(prompt.getByRole('button', { name: 'Copy prompt' })).toBeVisible()
  const exportButton = prompt.getByRole('button', { name: 'Export session' })
  const exportRequests = '**/api/sessions/*/export?format=*'
  await page.route(exportRequests, (route) => route.fulfill({ status: 503 }), { times: 1 })
  await exportButton.click()
  await expect(prompt.getByRole('alert')).toHaveText('Could not export this session. Try again.')

  for (const [format, extension] of [['markdown', 'md'], ['text', 'txt'], ['json', 'json']]) {
    await prompt.getByLabel('Export format').selectOption(format)
    const [download, response] = await Promise.all([
      page.waitForEvent('download'),
      page.waitForResponse((response) => response.url().endsWith(`/export?format=${format}`)),
      exportButton.click(),
    ])
    expect(response.ok()).toBe(true)
    const sessionId = new URL(response.url()).pathname.split('/').at(-2)
    const filename = `ai-council-${sessionId}.${extension}`
    expect(response.headers()['content-disposition']).toBe(`attachment; filename="${filename}"`)
    expect(download.suggestedFilename()).toBe(filename)
    const bytes = await readFile(await download.path())
    expect(bytes.equals(await response.body())).toBe(true)
    await expect(prompt.getByRole('alert')).toHaveCount(0)
    const contents = bytes.toString('utf8')
    if (format === 'json') {
      const report = JSON.parse(contents)
      expect(report.final).toContain('Validate CSV offline.')
      expect(report.final_verification.unresolved_targets).toContain('R002')
    } else {
      expect(contents).toContain('Validate CSV offline.')
      expect(contents).toContain('Execution metrics')
    }
  }
})

test('fits a narrow viewport and offers dark mode', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/')
  await expect(page.getByRole('heading', { name: 'Final prompt' })).toBeVisible()
  await page.getByRole('button', { name: 'Switch to dark mode' }).click()
  await expect(page.locator('.app-shell')).toHaveCSS('color-scheme', 'dark')
  await page.reload()
  await expect(page.locator('.app-shell')).toHaveCSS('color-scheme', 'dark')
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390)
})

test('starts a local session and opens its saved result', async ({ page }) => {
  await page.goto('/#new')
  const task = page.getByLabel('Task', { exact: true })
  const start = page.getByRole('button', { name: 'Start local council' })
  await expect(page.getByLabel('Ollama model')).toHaveValue('browser-test-model')
  await task.fill('a'.repeat(3001))
  await expect(start).toBeDisabled()
  await expect(task).toHaveValue('a'.repeat(3001))
  await task.fill('Create a CSV validator from the browser.')
  await page.getByRole('combobox', { name: 'Context', exact: true }).selectOption('16384')
  const accepted = page.waitForResponse((response) =>
    response.request().method() === 'POST' && response.url().endsWith('/api/sessions'))
  await start.click()
  expect((await accepted).status()).toBe(202)
  await expect(page).toHaveURL(/#session\/[a-f0-9]{32}$/)
  await expect(page.getByRole('heading', { name: 'Live progress' })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Final prompt' })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Final coverage' })).toBeVisible()
  await page.reload()
  await expect(page.getByRole('heading', { name: 'Create a CSV validator from the browser.' })).toBeVisible()
  await expect(page.getByText('Validate CSV with the local parser.', { exact: true }).first()).toBeVisible()
})

test('a late start response preserves the session opened in the meantime', async ({ page }) => {
  let releaseResponse!: () => void
  const pendingResponse = new Promise<void>((resolve) => { releaseResponse = resolve })
  await page.route('**/api/sessions', async (route) => {
    if (route.request().method() !== 'POST') return route.continue()
    const response = await route.fetch()
    await pendingResponse
    await route.fulfill({ response })
  })
  await page.goto('/#new')
  await expect(page.getByLabel('Ollama model')).toHaveValue('browser-test-model')
  await page.getByLabel('Task', { exact: true }).fill('Create a session while reading another.')
  const request = page.waitForRequest((request) => request.method() === 'POST')
  const response = page.waitForResponse((response) => response.request().method() === 'POST')
  await page.getByRole('button', { name: 'Start local council' }).click()
  await request
  try {
    await page.getByRole('link', { name: /Recover an older workflow/ }).click()
    await expect(page.getByRole('heading', { name: 'Recover an older workflow.' })).toBeVisible()
  } finally {
    releaseResponse()
  }
  const accepted = await response
  expect(accepted.status()).toBe(202)
  await expect.poll(async () => {
    const result = await page.request.get(accepted.headers()['location'])
    return (await result.json()).status
  }).toBe('complete')
  await expect(page.getByRole('heading', { name: 'Recover an older workflow.' })).toBeVisible()
})

test('streams a provisional fragment across reload and cancels without saving it', async ({ page }) => {
  await page.goto('/#new')
  await expect(page.getByLabel('Ollama model')).toHaveValue('browser-test-model')
  await page.getByLabel('Task', { exact: true }).fill('Cancel the local fixture during synthesis.')
  await page.getByRole('button', { name: 'Start local council' }).click()
  const live = page.getByRole('region', { name: 'Live progress' })
  await expect(live.getByText('Synthesis', { exact: true })).toBeVisible()
  await expect(live.getByText('Ollama · browser-test-model', { exact: true })).toBeVisible()
  await expect(live.getByText('Validate CSV with', { exact: true })).toBeVisible()
  const id = new URL(page.url()).hash.split('/')[1]
  const saved = await (await page.request.get(`/api/sessions/${id}`)).json()
  expect(saved.steps.map((step: { stage: string }) => step.stage)).toContain('ollama_proposal')
  expect(saved.steps.map((step: { stage: string }) => step.stage)).not.toContain('synthesis')
  await page.reload()
  await expect(live.getByText('Validate CSV with', { exact: true })).toBeVisible()
  await live.getByRole('button', { name: 'Cancel session' }).click()
  await expect(live.getByText('Cancellation requested.')).toBeVisible()
  await expect(page.getByRole('main').getByText('cancelled', { exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Final prompt' })).toHaveCount(0)
  await expect(page.getByRole('region', { name: 'Saved stages' }).getByText('Local proposal', { exact: true })).toBeVisible()
})

test('watches for a CLI outcome after a browser recovery notice', async ({ page }) => {
  let resumed = false
  await page.route(/\/api\/sessions\/[a-f0-9]{32}$/, async (route) => {
    const response = await route.fetch()
    if (resumed) return route.fulfill({ response })
    const detail = await response.json()
    await route.fulfill({
      response, json: { ...detail, status: 'running', recovery_required: true, steps: [], final: null,
        final_verification: null },
    })
  })
  await page.goto('/')
  await page.getByRole('link', { name: /Recover an older workflow/ }).click()
  await expect(page.getByRole('heading', { name: 'Recover an older workflow.' })).toBeVisible()
  const notice = page.getByText('The previous worker stopped before its final status could be saved.')
  await expect(notice).toBeVisible()
  resumed = true
  await expect(notice).toHaveCount(0)
  await expect(page.getByRole('heading', { name: 'Final prompt' })).toBeVisible()
})

test('requires a separate browser approval for each exact Codex preview', async ({ page }) => {
  const task = 'Hybrid fixture keeps <strong>literal text</strong> intact.'
  await page.goto('/#new')
  await expect(page.getByLabel('Ollama model')).toHaveValue('browser-test-model')
  await page.getByLabel('Task', { exact: true }).fill(task)
  await page.getByLabel('Execution mode').selectOption('hybrid')
  await page.getByRole('button', { name: 'Start hybrid council' }).click()
  const review = page.getByRole('region', { name: 'Review Codex payload' })
  const payload = review.getByLabel('Exact Codex payload')
  const approve = review.getByRole('button', { name: 'Approve and send to Codex' })
  await expect(payload).toContainText(task)
  await expect(payload.locator('strong')).toHaveCount(0)
  await expect(review.getByText('Codex via ChatGPT · Request 1 of 2')).toBeVisible()
  await expect(review.getByText(/Approval expires in \d+ s\./)).toBeVisible()
  const location = `/api/sessions/${new URL(page.url()).hash.split('/')[1]}`
  const first = await (await page.request.get(location + '/cloud-preview')).json()
  expect(await payload.textContent()).toBe(first.prompt)
  let detail = await (await page.request.get(location)).json()
  expect(detail.cloud_budget.attempted_stages).toEqual([])
  await page.reload()
  await expect(payload).toHaveText(first.prompt)
  await approve.click()

  await expect(review.getByText('Codex via ChatGPT · Request 2 of 2')).toBeVisible()
  await expect(payload).toContainText('Local proposal saved.')
  await expect(payload).toContainText('Codex draft.')
  detail = await (await page.request.get(location)).json()
  expect(detail.cloud_budget.attempted_stages).toEqual(['codex_proposal'])
  await approve.click()
  await expect(page.getByRole('heading', { name: 'Final coverage' })).toBeVisible()
  detail = await (await page.request.get(location)).json()
  expect(detail.cloud_budget.attempted_stages).toEqual(['codex_proposal', 'synthesis'])
  expect(detail.final).toBe('Hybrid synthesis keeps the input intact.')
})
