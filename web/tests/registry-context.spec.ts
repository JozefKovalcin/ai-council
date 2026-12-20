import { expect, test as base, type Page } from '@playwright/test'
import { mkdtemp, rmdir, unlink, writeFile } from 'node:fs/promises'
import { basename, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const fixtureText = 'Snapshot fixture: <mark>local CSV</mark>.'

const test = base.extend<{ source: { absolute: string; relative: string } }>({
  source: async ({}, use) => {
    const root = fileURLToPath(new URL('../../', import.meta.url))
    const directory = await mkdtemp(join(root, 'browser-project-fixture-'))
    const absolute = join(directory, 'saved-result.txt')
    try {
      await writeFile(absolute, fixtureText, 'utf8')
      await use({ absolute, relative: `${basename(directory)}/saved-result.txt` })
    } finally {
      try {
        await unlink(absolute)
      } finally {
        await rmdir(directory)
      }
    }
  },
})

async function prepare(page: Page, task: string) {
  await page.goto('/#new')
  await page.getByLabel('Task', { exact: true }).fill(task)
  await page.getByLabel('Requirements to review (optional)').fill('Validate CSV offline.\nAllow optional network checks.')
  await expect(page.getByRole('combobox', { name: 'Workflow template' })).toHaveCount(0)
  await page.getByRole('button', { name: 'Prepare requirements' }).click()
  await expect(page.getByRole('heading', { name: task })).toBeVisible()
}

test('selects a workflow template when starting without a requirements draft', async ({ page }) => {
  const task = 'Compare two local CSV parsing approaches.'
  await page.goto('/#new')
  const template = page.getByRole('combobox', { name: 'Workflow template' })
  await expect(template).toHaveValue('master_prompt')
  await template.selectOption('problem_solving')
  const requirements = page.getByLabel('Requirements to review (optional)')
  await requirements.fill('Temporary draft requirement.')
  await expect(template).toHaveCount(0)
  await requirements.clear()
  await expect(template).toHaveValue('problem_solving')
  await page.getByLabel('Task', { exact: true }).fill(task)
  const started = page.waitForResponse((response) =>
    response.request().method() === 'POST' && response.url().endsWith('/api/sessions'))
  await page.getByRole('button', { name: 'Start local council' }).click()
  const response = await started
  expect(response.request().postDataJSON().template).toBe('problem_solving')
  expect(response.status()).toBe(202)
  await expect(page.getByRole('heading', { name: task })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Final coverage' })).toBeVisible({ timeout: 15_000 })
  await expect(page.getByRole('heading', { name: 'Final answer' })).toBeVisible()
  await page.reload()
  await expect(page.getByRole('heading', { name: 'Final answer' })).toBeVisible()
})

test('edits a requirements revision, resolves a conflict, and approves the pinned revision', async ({ page }) => {
  await prepare(page, 'Review and approve the browser requirements fixture.')
  await page.getByRole('button', { name: 'Requirements', exact: true }).click()
  const registry = page.getByRole('region', { name: 'Requirements' })
  const revision = registry.getByRole('combobox', { name: 'Revision' })
  const requirement = registry.locator('details.registry-item').filter({ has: page.getByText('R001', { exact: true }) })
  const summary = requirement.locator(':scope > summary')
  await expect(revision).toHaveValue('1')
  await summary.click()
  await requirement.getByRole('textbox', { name: 'Interpretation' }).fill('Validate locally with a CSV parser.')
  await requirement.getByRole('textbox', { name: 'Acceptance criterion' }).fill('Run against the saved CSV example.')
  await requirement.getByRole('button', { name: 'Save requirement' }).click()
  await expect(revision).toHaveValue('2')

  await revision.selectOption('1')
  await expect(summary).toContainText('Validate CSV offline.')
  await expect(registry.getByRole('button', { name: 'Save requirement', includeHidden: true })).toHaveCount(0)
  await revision.selectOption('2')
  await expect(summary).toContainText('Validate locally with a CSV parser.')
  await summary.click()
  await requirement.getByText('Record a conflict', { exact: true }).click()
  await requirement.getByRole('combobox', { name: 'Conflicting requirement' }).selectOption('R002')
  await requirement.getByLabel('Conflict description').fill('Network checks conflict with offline validation.')
  await requirement.getByRole('button', { name: 'Save conflict' }).click()
  await expect(registry.getByRole('button', { name: 'Approve revision 3 and start' })).toBeDisabled()

  await summary.click()
  await requirement.getByLabel('Resolution').fill('Use saved inputs for all checks.')
  await requirement.getByRole('button', { name: 'Resolve conflict' }).click()
  const approve = registry.getByRole('button', { name: 'Approve revision 4 and start' })
  await expect(approve).toBeEnabled()
  const template = registry.getByRole('combobox', { name: 'Workflow template' })
  await expect(template).toHaveValue('master_prompt')
  await template.selectOption('problem_solving')
  const approved = page.waitForResponse((response) =>
    response.request().method() === 'POST' && response.url().endsWith('/requirements/approve'))
  await approve.click()
  const response = await approved
  expect(response.request().postDataJSON().template).toBe('problem_solving')
  expect(response.status()).toBe(202)
  await page.getByRole('button', { name: 'Overview' }).click()
  await expect(page.getByRole('heading', { name: 'Final coverage' })).toBeVisible({ timeout: 15_000 })
  await expect(page.getByRole('heading', { name: 'Final answer' })).toBeVisible()
  await page.reload()
  await page.getByRole('button', { name: 'Requirements', exact: true }).click()
  await expect(revision.locator('option:checked')).toHaveText('4 · Latest · Used for execution')
})

test('records typed evidence and human verification, then surfaces source drift', async ({ page, source }) => {
  await prepare(page, 'Verify evidence in the browser fixture.')
  await page.getByRole('button', { name: 'Evidence', exact: true }).click()
  const evidence = page.getByRole('region', { name: 'Evidence' })
  await evidence.getByText('R001', { exact: true }).click()
  const requirement = evidence.locator('details.registry-item').filter({ hasText: 'R001' })
  await requirement.getByText('Add an evidence reference', { exact: true }).click()
  await requirement.getByRole('combobox', { name: 'Source type' }).selectOption('test')
  await requirement.getByLabel('Project-relative path').fill(source.relative)
  await requirement.getByLabel('Source label').fill('Saved CSV test result')
  await requirement.getByRole('button', { name: 'Save reference' }).click()
  const references = requirement.getByRole('list', { name: 'R001 evidence references', includeHidden: true })
  await expect(references).toContainText('Saved test result · current')

  await evidence.getByText('R001', { exact: true }).click()
  await requirement.getByText('Record verification', { exact: true }).click()
  const verification = requirement.locator('details').filter({ has: page.getByText('Record verification', { exact: true }) })
  await verification.getByRole('combobox', { name: 'Verification status' }).selectOption('verified')
  await verification.getByLabel('Verification note').fill('Checked the saved CSV test.')
  await verification.getByLabel('Evidence references').selectOption({ index: 0 })
  await verification.getByRole('button', { name: 'Save verification' }).click()
  await expect(requirement.getByRole('list', { name: 'R001 verification history', includeHidden: true })).toContainText('Checked the saved CSV test.')
  await expect(requirement.getByText(fixtureText, { exact: true })).toHaveCount(0)

  await writeFile(source.absolute, 'The fixture source changed after it was verified.', 'utf8')
  await evidence.getByRole('button', { name: 'Recheck evidence' }).click()
  await expect(references).toContainText('Saved test result · changed')
  await evidence.getByText('R001', { exact: true }).click()
  await expect(requirement.getByText('Recorded verified. Recheck the changed or unavailable evidence.')).toBeVisible()
})

test('previews and saves project context, then runs with the frozen local snapshot', async ({ page, source }) => {
  await page.goto('/#context')
  const files = page.getByRole('region', { name: 'Project files' })
  await files.getByLabel('Project-relative path').fill(source.relative)
  await files.getByRole('button', { name: 'Add path' }).click()
  await page.getByRole('button', { name: 'Preview selection' }).click()
  const preview = page.getByRole('region', { name: 'Snapshot preview' })
  await expect(preview.getByText(fixtureText, { exact: true })).toBeVisible()
  await expect(preview.locator('mark')).toHaveCount(0)
  await expect(preview.getByRole('combobox', { name: 'Snapshot scope' })).toHaveValue('local_only')
  const saved = page.waitForResponse((response) =>
    response.request().method() === 'POST' && response.url().endsWith('/api/project-context/snapshots'))
  await preview.getByRole('button', { name: 'Save reviewed snapshot' }).click()
  const snapshot = await (await saved).json()
  expect(snapshot.scope).toBe('local_only')
  await expect(preview.getByRole('status')).toContainText(`Snapshot #${snapshot.id} saved.`)
  await writeFile(source.absolute, 'The live source changed after snapshot creation.', 'utf8')

  await preview.getByRole('link', { name: 'Use it in a new session' }).click()
  await page.getByLabel('Task', { exact: true }).fill('Use the saved project snapshot in the browser fixture.')
  await page.getByRole('combobox', { name: 'Project context' }).selectOption(String(snapshot.id))
  await page.getByRole('button', { name: 'Start local council' }).click()
  await expect(page.getByRole('heading', { name: 'Final coverage' })).toBeVisible({ timeout: 15_000 })
})
