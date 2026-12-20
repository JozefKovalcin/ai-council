import { expect, test } from '@playwright/test'

test.beforeEach(async ({ page }) => {
  await page.route('**/api/sessions', (route) => route.fulfill({ json: [] }))
})

test('preserves the base revision of an agent draft across a catalog reload', async ({ page }) => {
  const original = { id: 'local-reviewer', display_name: 'Local reviewer', provider: 'ollama', model: 'fixture:1b' }
  let catalog = { revision: 1, agents: [original] }
  const submittedRevisions: number[] = []
  await page.route('**/api/agents', async (route) => {
    if (route.request().method() === 'GET') return route.fulfill({ json: catalog })
    const body = route.request().postDataJSON() as typeof catalog
    submittedRevisions.push(body.revision)
    if (body.revision !== catalog.revision) {
      return route.fulfill({ status: 409, json: { detail: 'The agent catalog revision changed.' } })
    }
    catalog = { revision: catalog.revision + 1, agents: body.agents }
    return route.fulfill({ json: catalog })
  })

  await page.goto('/#agents')
  await page.getByRole('button', { name: 'Edit Local reviewer' }).click()
  await page.getByLabel('Configuration JSON').fill(JSON.stringify({ ...original, display_name: 'Old draft' }))

  catalog = { revision: 2, agents: [{ ...original, display_name: 'Other editor' }] }
  await page.getByRole('button', { name: 'Reload catalog' }).click()
  await expect(page.getByRole('heading', { name: 'Profiles · revision 2' })).toBeVisible()
  await page.getByRole('button', { name: 'Save profile' }).click()
  await expect(page.getByRole('alert').filter({ hasText: 'The catalog changed while this draft was open.' })).toBeVisible()
  expect(submittedRevisions).toEqual([])

  await page.getByRole('button', { name: 'Cancel' }).click()
  await page.getByRole('button', { name: 'Edit Other editor' }).click()
  await page.getByLabel('Configuration JSON').fill(JSON.stringify({ ...original, display_name: 'New draft' }))
  await page.getByRole('button', { name: 'Save profile' }).click()
  await expect(page.getByRole('status').filter({ hasText: 'Catalog revision 3 saved.' })).toBeVisible()
  expect(submittedRevisions).toEqual([2])
})

test('imports an exported catalog with a large nested output schema', async ({ page }) => {
  const properties = Object.fromEntries(Array.from({ length: 900 }, (_, index) => [
    `field_${index}`, { type: 'string', description: 'A sample result field.' },
  ]))
  let schema: Record<string, unknown> = { type: 'object', properties }
  for (let depth = 0; depth < 8; depth++) {
    schema = { type: 'object', properties: { group: schema } }
  }
  const agents = [{
    id: 'local-reviewer', display_name: 'Local reviewer', provider: 'ollama', model: 'fixture:1b',
    role: 'Reviewer', instructions: 'Review the task.', capabilities: ['generate', 'structured_output'],
    generation: {}, context_budget: 8192, timeout: 120, retry_policy: { max_retries: 0 },
    output_schema: schema, input_scope: 'selected_proposals', stages: ['cross_examination'],
  }]
  const catalog = { version: 1, agents }
  expect(Buffer.byteLength(JSON.stringify(catalog, null, 2))).toBeGreaterThan(100_000)
  let revision = 1
  let exported: { filename: string; text: string } | undefined
  await page.exposeFunction('captureAgentCatalog', (filename: string, text: string) => {
    exported = { filename, text }
  })
  await page.addInitScript(() => {
    const files = new Map<string, Blob>()
    const createObjectURL = URL.createObjectURL.bind(URL)
    URL.createObjectURL = (object) => {
      const url = createObjectURL(object)
      if (object instanceof Blob) files.set(url, object)
      return url
    }
    const click = HTMLAnchorElement.prototype.click
    HTMLAnchorElement.prototype.click = function () {
      const file = files.get(this.href)
      if (!file || !this.download.startsWith('ai-council-agents-')) return click.call(this)
      const send = (window as typeof window & { captureAgentCatalog: (filename: string, text: string) => void }).captureAgentCatalog
      void file.text().then((text) => send(this.download, text))
    }
  })
  await page.route('**/api/agents', async (route) => {
    if (route.request().method() === 'POST') {
      expect(route.request().postDataJSON()).toEqual({ revision: 1, agents })
      revision += 1
    }
    return route.fulfill({ json: { revision, agents } })
  })

  await page.goto('/#agents')
  await page.getByRole('button', { name: 'Export catalog' }).click()
  await expect.poll(() => exported?.filename).toBe('ai-council-agents-r1.json')
  const contents = Buffer.from(exported?.text ?? '', 'utf8')
  expect(contents.byteLength).toBeLessThan(100_000)
  expect(JSON.parse(contents.toString('utf8'))).toEqual(catalog)
  await page.getByRole('button', { name: 'Import catalog' }).click()
  await page.getByLabel('Open a JSON file').setInputFiles({
    name: 'ai-council-agents-r1.json', mimeType: 'application/json', buffer: contents,
  })
  await expect(page.getByLabel('Configuration JSON')).not.toHaveValue('')
  await page.getByRole('button', { name: 'Import and replace catalog' }).click()
  await expect(page.getByRole('heading', { name: 'Profiles · revision 2' })).toBeVisible()
})
