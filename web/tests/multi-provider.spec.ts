import { expect, test } from '@playwright/test'

test('selects Claude as main brain and Gemini as a paid council member with separate approvals', async ({ page }) => {
  const task = 'Multi-provider fixture preserves offline constraints.'
  await page.goto('/#new')
  await expect(page.getByLabel('Ollama model')).toHaveValue('browser-test-model')
  await page.getByLabel('Task', { exact: true }).fill(task)

  await page.getByLabel('Main brain (synthesizer)').selectOption('claude')
  await expect(page.getByLabel('Main brain model')).toHaveValue('sonnet')
  await page.getByLabel('Include Gemini in council').check()
  await page.getByLabel('Gemini model').selectOption('gemini-2.5-pro')
  await page.getByLabel('Gemini role').selectOption('proposer')
  await expect(page.getByText(/2 cloud calls: Gemini \(proposer\), Claude \(synthesis\)/)).toBeVisible()

  await page.getByRole('button', { name: 'Start hybrid council' }).click()

  const review = page.getByRole('region', { name: 'Review Gemini payload' })
  await expect(review.getByText('Gemini via Gemini CLI · Request 1 of 2')).toBeVisible()
  await expect(review.getByLabel('Exact Gemini payload')).toContainText(task)
  await review.getByRole('button', { name: 'Approve and send to Gemini' }).click()

  const claudeReview = page.getByRole('region', { name: 'Review Claude payload' })
  await expect(claudeReview.getByText('Claude via Claude Code CLI · Request 2 of 2')).toBeVisible()
  await expect(claudeReview.getByLabel('Exact Claude payload')).toContainText('Gemini independent proposal.')
  await claudeReview.getByRole('button', { name: 'Approve and send to Claude' }).click()

  await expect(page.getByRole('heading', { name: 'Final coverage' })).toBeVisible()
  await expect(page.getByText('Claude main brain synthesis preserves input.').first()).toBeVisible()
  await expect(page.getByText(/Main brain: Claude \(sonnet\)/)).toBeVisible()
  await expect(page.getByText(/Gemini \(gemini-2.5-pro, proposer\)/)).toBeVisible()
  const location = `/api/sessions/${new URL(page.url()).hash.split('/')[1]}`
  const detail = await (await page.request.get(location)).json()
  expect(detail.cloud_budget.attempted_stages).toEqual(['cloud_proposal:gemini', 'synthesis'])
})

test('executes Balanced preset with Claude selected as preset main brain', async ({ page }) => {
  const task = 'Balanced preset with Claude main brain fixture.'
  await page.goto('/#new')
  await page.getByText('Explore workflow presets', { exact: true }).click()
  await page.getByRole('combobox', { name: 'Workflow preset', exact: true }).selectOption('balanced')
  await page.getByRole('combobox', { name: 'Preset main brain', exact: true }).selectOption('claude')
  await page.getByRole('button', { name: 'Preview preset' }).click()
  await expect(page.getByText(/Up to 8 local calls and 2 cloud calls/)).toBeVisible()
  await page.getByLabel('Preset task', { exact: true }).fill(task)
  await page.getByRole('button', { name: 'Start Balanced preset' }).click()
  await expect(page.getByRole('main').getByText('Balanced preset', { exact: true })).toBeVisible()

  const first = page.getByRole('region', { name: 'Review Claude payload' })
  await expect(first.getByText('Claude via Claude Code CLI · Request 1 of 2')).toBeVisible()
  await first.getByRole('button', { name: 'Approve and send to Claude' }).click()

  const second = page.getByRole('region', { name: 'Review Claude payload' })
  await expect(second.getByText('Claude via Claude Code CLI · Request 2 of 2')).toBeVisible()
  await second.getByRole('button', { name: 'Approve and send to Claude' }).click()

  await expect(page.getByRole('heading', { name: 'Final coverage' })).toBeVisible()
  const location = `/api/sessions/${new URL(page.url()).hash.split('/')[1]}`
  const completed = await (await page.request.get(location)).json()
  expect(completed.preset).toBe('balanced')
  expect(completed.cloud_budget.attempted_stages).toEqual([
    'independent_proposals:0:independent-analyst', 'synthesis',
  ])
})
