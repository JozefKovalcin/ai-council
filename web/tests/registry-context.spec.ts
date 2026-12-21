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

test('previews workflow presets and explicitly starts the Local Only plan', async ({ page }) => {
  const sessionPosts: string[] = []
  page.on('request', (request) => {
    const path = new URL(request.url()).pathname
    if (request.method() === 'POST' && path.startsWith('/api/sessions')) sessionPosts.push(path)
  })

  await page.goto('/#new')
  await page.getByText('Explore workflow presets', { exact: true }).click()
  await page.getByRole('button', { name: 'Preview preset' }).click()
  const stages = page.getByRole('list', { name: 'Planned stages' })
  await expect(page.getByText(/Up to 8 local calls and 2 Codex calls/)).toBeVisible()
  await expect(stages.getByText('Cross-examination · Round 2')).toBeVisible()

  await page.getByRole('combobox', { name: 'Workflow preset', exact: true }).selectOption('local_only')
  await expect(stages).toHaveCount(0)
  await page.getByRole('button', { name: 'Preview preset' }).click()
  await expect(page.getByText(/Up to 10 local calls and 0 Codex calls/)).toBeVisible()
  await expect(stages.getByRole('listitem')).toHaveCount(10)
  expect(sessionPosts).toEqual([])

  const start = page.getByRole('button', { name: 'Start Local Only preset' })
  await expect(start).toBeDisabled()
  const task = 'Design a local CSV validator.'
  await page.getByLabel('Preset task', { exact: true }).fill(task)
  await start.click()
  const detail = page.getByRole('main')
  await expect(detail.getByRole('heading', { name: task })).toBeVisible()
  await expect(detail.getByRole('heading', { name: 'Final coverage' })).toBeVisible()
  await expect(detail.getByText('Local Only preset', { exact: true })).toBeVisible()
  await expect(detail.getByText('Review round 1 found no new issues.')).toBeVisible()
  await expect(detail.getByRole('button', { name: 'Export session' })).toBeVisible()
  expect(sessionPosts).toEqual(['/api/sessions/preset'])
})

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

test('opens a finding citation at the pinned requirement revision', async ({ page }) => {
  await page.goto('/')
  await page.getByRole('link', { name: /Validate CSV offline without changing the source/ }).click()
  const detail = page.getByRole('main')
  const requirementsTab = detail.getByRole('button', { name: 'Requirements', exact: true })
  await requirementsTab.click()
  const registry = detail.getByRole('region', { name: 'Requirements' })
  const revision = registry.getByRole('combobox', { name: 'Revision' })
  const entry = registry.locator('details.registry-item').filter({ has: page.getByText('R002', { exact: true }) })
  const summary = entry.locator(':scope > summary')
  await expect(revision).toHaveValue('1')
  await summary.click()
  await entry.getByRole('textbox', { name: 'Interpretation' }).fill('Preserve the original source file.')
  await entry.getByRole('button', { name: 'Save requirement' }).click()
  await expect(revision).toHaveValue('2')

  await detail.getByRole('button', { name: 'Overview', exact: true }).click()
  await detail.getByRole('button', { name: 'Open requirement R002' }).click()
  await expect(revision).toHaveValue('1')
  await expect(summary).toBeFocused()
  await expect(entry.getByText('Leave the source unchanged.', { exact: true })).toBeVisible()
  await expect(entry.getByRole('button', { name: 'Save requirement', includeHidden: true })).toHaveCount(0)

  await detail.getByRole('button', { name: 'Overview', exact: true }).click()
  await requirementsTab.click()
  await expect(revision).toHaveValue('2')
  await expect(summary).toContainText('Preserve the original source file.')
  await expect(entry).not.toHaveAttribute('open')
})

test('compares requirement revisions with explicit orientation and no editing actions', async ({ page }) => {
  await prepare(page, 'Compare requirement changes across draft revisions.')
  const registry = page.getByRole('region', { name: 'Requirements' })
  const revision = registry.getByRole('combobox', { name: 'Revision', exact: true })
  const requirement = registry.locator('details.registry-item').filter({ has: page.getByText('R001', { exact: true }) })
  await requirement.locator(':scope > summary').click()
  await requirement.getByRole('textbox', { name: 'Interpretation' }).fill('Validate locally with a CSV parser.')
  await requirement.getByRole('textbox', { name: 'Acceptance criterion' }).fill('Run against the saved CSV example.')
  await requirement.getByRole('combobox', { name: 'Priority' }).selectOption('preferred')
  await requirement.getByRole('combobox', { name: 'Scope' }).selectOption('not_applicable')
  await requirement.getByRole('button', { name: 'Save requirement' }).click()
  await expect(revision).toHaveValue('2')

  await registry.getByText('Add a requirement', { exact: true }).click()
  await registry.getByRole('textbox', { name: 'Requirement', exact: true }).fill('Retain the source CSV.')
  await registry.getByRole('button', { name: 'Add requirement' }).click()
  await expect(revision).toHaveValue('3')

  await requirement.locator(':scope > summary').click()
  await requirement.getByText('Record a conflict', { exact: true }).click()
  await requirement.getByRole('combobox', { name: 'Conflicting requirement' }).selectOption('R002')
  await requirement.getByLabel('Conflict description').fill('Network use conflicts with local validation.')
  await requirement.getByRole('button', { name: 'Save conflict' }).click()
  await expect(revision).toHaveValue('4')

  const compare = registry.getByRole('combobox', { name: 'Compare with' })
  await compare.selectOption('1')
  const comparison = registry.getByRole('region', { name: 'Revision comparison' })
  const changed = comparison.getByRole('table', { name: 'R001 · Changed' })
  await expect(changed.getByRole('columnheader', { name: 'Revision 1', exact: true })).toBeVisible()
  await expect(changed.getByRole('columnheader', { name: 'Revision 4 (selected)' })).toBeVisible()
  for (const [field, values] of [
    ['Interpretation', ['Validate CSV offline.', 'Validate locally with a CSV parser.']],
    ['Acceptance criterion', ['—', 'Run against the saved CSV example.']],
    ['Priority', ['required', 'preferred']],
    ['Status', ['pending', 'not applicable']],
  ] as const) {
    await expect(changed.getByRole('row').filter({ has: page.getByRole('rowheader', { name: field, exact: true }) })
      .getByRole('cell')).toHaveText([...values])
  }
  await expect(changed.getByRole('cell', { name: /Network use conflicts with local validation/ })).toBeVisible()
  await expect(comparison.getByRole('table', { name: 'R003 · Added' })).toContainText('Retain the source CSV.')
  await expect(registry.getByRole('button', { name: /Save requirement|Approve revision|Add requirement/ })).toHaveCount(0)

  await revision.selectOption('1')
  await compare.selectOption('4')
  await expect(comparison.getByRole('table', { name: 'R003 · Removed' })).toContainText('Retain the source CSV.')
  await compare.selectOption('')
  await expect(comparison).toHaveCount(0)
  await expect(requirement.locator(':scope > summary')).toContainText('Validate CSV offline.')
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
