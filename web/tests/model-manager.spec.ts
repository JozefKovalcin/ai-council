import { expect, test } from '@playwright/test'

test('shows model diagnostics and confirms unload separately from removal', async ({ page }) => {
  const model = 'fixture:1b'
  const digest = '2'.repeat(64)
  let settings = { context: 8192, temperature: 0, top_p: 1, seed: null, keep_alive: 0 }
  let installed = true
  let resident = true
  let previewNumber = 0
  const pending = new Map<string, 'unload' | 'remove'>()
  const confirmed: string[] = []
  await page.route(/\/api\/model-manager(?:\/[^?]*)?(?:\?.*)?$/, async (route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    switch (path) {
      case '/api/model-manager':
        return route.fulfill({ json: {
          models: installed ? [{
            name: model, digest, disk_bytes: 2 * 2 ** 30, family: 'fixture', parameters: '1B',
            quantization: 'Q4', resident_vram_bytes: resident ? 2 ** 30 : null, resident_context: resident ? 8192 : null,
          }] : [],
          providers: [
            { id: 'ollama', status: 'available', version: '0.40.21' },
            { id: 'codex', status: 'provider_authentication', version: null },
          ],
          downloadable: [], disk_free_bytes: 100 * 2 ** 30,
          hardware: {
            system: 'Windows', architecture: 'AMD64', cpu: 'Fixture CPU', logical_processors: 8,
            ram_bytes: 32 * 2 ** 30,
            display_adapters: [{ name: 'Fixture GPU', driver: '1.2.3', dedicated_vram_bytes: 16 * 2 ** 30 }],
          },
        } })
      case '/api/model-manager/details':
        return route.fulfill({ json: { settings, capabilities: {
          streaming_text: true, structured_output: true, cooperative_stream_cancellation: true, context_limit: 16384,
        } } })
      case '/api/model-manager/settings': {
        const { model: selected, ...saved } = request.postDataJSON()
        expect(selected).toBe(model)
        settings = saved
        return route.fulfill({ json: settings })
      }
      case '/api/model-manager/smoke':
        expect(request.postDataJSON()).toEqual({ model })
        return route.fulfill({ json: { passed: true, elapsed_seconds: 0.2, usage: { output_tokens: 1 } } })
      case '/api/model-manager/prepare-change': {
        const { action, model: requestedModel } = request.postDataJSON()
        expect(requestedModel).toBe(model)
        expect(['unload', 'remove']).toContain(action)
        previewNumber += 1
        const token = String(previewNumber).padStart(32, '0')
        pending.set(token, action)
        return route.fulfill({ json: {
          token, action, model, digest,
          download_bytes_estimate: null, expires_in_seconds: 120,
        } })
      }
      case '/api/model-manager/confirm-change': {
        const { token } = request.postDataJSON()
        const action = pending.get(token)
        expect(action).toBeDefined()
        confirmed.push(token)
        pending.delete(token)
        if (action === 'unload') resident = false
        if (action === 'remove') installed = false
        return route.fulfill({ json: { action, model, installed } })
      }
      default:
        return route.fulfill({ status: 404 })
    }
  })

  await page.goto('/#models')
  await expect(page.getByRole('heading', { name: 'Model Manager' })).toBeVisible()
  await expect(page.getByRole('table').getByRole('row', { name: /fixture:1b/ })).toContainText('2 GiB')
  await expect(page.getByRole('table').getByRole('row', { name: /fixture:1b/ })).toContainText('1 GiB')
  await expect(page.getByText('Sign-in required')).toBeVisible()
  await expect(page.getByText(/Fixture GPU.*16 GiB/)).toBeVisible()

  await page.getByLabel('Smoke-test context').selectOption('16384')
  await page.getByRole('button', { name: 'Save smoke-test settings' }).click()
  await expect(page.getByText('Smoke-test settings saved.')).toBeVisible()
  expect(settings.context).toBe(16384)
  await page.getByRole('button', { name: 'Test saved settings' }).click()
  await expect(page.getByText(/Smoke test passed/)).toBeVisible()

  const modelRow = page.getByRole('table').getByRole('row', { name: /fixture:1b/ })
  await page.getByRole('button', { name: 'Review unload' }).click()
  const unload = page.getByRole('region', { name: 'Confirm unload' })
  await expect(unload.getByText(/model stays installed on disk/)).toBeVisible()
  expect(confirmed).toEqual([])
  const refreshed = page.waitForResponse((response) =>
    response.request().method() === 'GET' && response.url().endsWith('/api/model-manager'))
  await unload.getByRole('button', { name: 'Unload model', exact: true }).click()
  expect((await refreshed).ok()).toBe(true)
  await expect(page.getByText(`${model} unloaded from memory. It is still installed.`)).toBeVisible()
  await expect(modelRow).toContainText('Unknown')
  await expect(page.getByRole('button', { name: 'Review unload' })).toHaveCount(0)
  const unloadToken = '1'.padStart(32, '0')
  expect(confirmed).toEqual([unloadToken])

  await page.getByRole('button', { name: 'Review removal' }).click()
  await expect(page.getByRole('heading', { name: 'Confirm removal' })).toBeVisible()
  await expect(page.getByText(`Installed digest ${digest}`)).toBeVisible()
  expect(confirmed).toEqual([unloadToken])
  await page.getByRole('button', { name: 'Cancel confirmation' }).click()
  await expect(page.getByRole('heading', { name: 'Confirm removal' })).toHaveCount(0)
  expect(confirmed).toEqual([unloadToken])
  await page.getByRole('button', { name: 'Review removal' }).click()
  await page.getByRole('button', { name: 'Remove model', exact: true }).click()
  await expect(page.getByText('No installed local models were discovered.')).toBeVisible()
  expect(confirmed).toEqual([unloadToken, '3'.padStart(32, '0')])
})
