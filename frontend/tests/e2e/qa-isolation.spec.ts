import { createServer } from 'node:http'
import { expect, test } from '@playwright/test'

test('the browser cannot contact an unrelated loopback service even through route.continue', async ({ page }) => {
  let requests = 0
  const probe = createServer((_request, response) => {
    requests++
    response.end('unexpected connection')
  })
  await new Promise<void>((resolve, reject) => {
    probe.on('error', reject)
    probe.listen(0, '127.0.0.1', resolve)
  })
  try {
    const address = probe.address()
    if (!address || typeof address === 'string') throw new Error('Missing test server address')
    const url = `http://127.0.0.1:${address.port}/probe`
    await page.route(url, route => route.continue())
    await expect(page.goto(url, { timeout: 5000 })).rejects.toThrow(/ERR_PROXY_CONNECTION_FAILED/)
    expect(requests).toBe(0)
  } finally {
    probe.close()
  }
})
