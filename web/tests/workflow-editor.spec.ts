import { expect, test } from '@playwright/test'

test('validates budget, previews, and executes a custom workflow from the Workflow Editor', async ({ page }) => {
  await page.goto('/#workflows')
  await expect(page.getByRole('heading', { name: 'Workflow Editor' })).toBeVisible()
  await page.getByLabel('Local calls limit').fill('1')
  await page.getByRole('button', { name: 'Validate & preview plan' }).click()
  await expect(page.getByRole('alert')).toContainText('call limit')

  await page.getByLabel('Local calls limit').fill('7')
  await page.getByRole('button', { name: 'Validate & preview plan' }).click()
  await expect(page.getByText(/Plan valid: up to 7 local calls and 0 cloud calls/)).toBeVisible()
  await expect(page.getByRole('list', { name: 'Compiled custom stages' }).getByRole('listitem')).toHaveCount(7)

  const task = 'Custom workflow editor fixture task.'
  await page.getByLabel('Custom workflow task').fill(task)
  await page.getByRole('button', { name: 'Start custom workflow' }).click()
  await expect(page.getByRole('heading', { name: task })).toBeVisible()
  await expect(page.getByRole('main').getByText('Custom preset', { exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Final coverage' })).toBeVisible()
})

test('runs a specialized Architecture Design template from New session', async ({ page }) => {
  const task = 'Compare event-driven vs request-response boundaries.'
  await page.goto('/#new')
  await expect(page.getByLabel('Ollama model')).toHaveValue('browser-test-model')
  await page.getByLabel('Task', { exact: true }).fill(task)
  await page.getByRole('combobox', { name: 'Workflow template' }).selectOption('architecture_design')
  await page.getByRole('button', { name: 'Start local council' }).click()
  await expect(page.getByRole('heading', { name: task })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Architecture design' })).toBeVisible()
  await expect(page.getByText('Agent catalog r1', { exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Final coverage' })).toBeVisible()
})
