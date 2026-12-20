import { expect, test } from '@playwright/test'

type ReadinessAction = {
  id: string
  title: string
  description: string
  severity: 'blocking' | 'important' | 'info'
  progress: 'pending' | 'completed' | 'dismissed' | 'stale'
  action_type: string
  official_open_at?: string
  official_deadline?: string
  suggested_check_at?: string
  trusted_url?: string
  trusted_domain?: string
  materials: string[]
  evidence: Array<{ source_ref: string; source_kind: string; title?: string; captured_at: string }>
}

const action: ReadinessAction = {
  id: 'action-1', title: '预订博物馆', description: '打开可信入口完成预订。', severity: 'blocking', progress: 'pending', action_type: 'reservation',
  official_open_at: '2026-08-01T10:00:00+08:00', official_deadline: '2026-08-02T18:00:00+08:00', trusted_url: 'https://official.example/book?tracking=removed', trusted_domain: 'official.example', materials: ['证件'],
  evidence: [{ source_ref: 'evidence-1', source_kind: 'official_page', title: '官方页面', captured_at: '2026-07-20T00:00:00+08:00' }]
}
const suggested: ReadinessAction = {
  id: 'action-2', title: '重新核查公园预约要求', description: '当前没有确定的官方要求。', severity: 'important', progress: 'pending', action_type: 'requirement_check', suggested_check_at: '2026-08-03T00:00:00+08:00', materials: [], evidence: []
}

async function auth(page: import('@playwright/test').Page) {
  await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
}

test('readiness generates, polls, exposes evidence and records every user action', async ({ page }) => {
  await auth(page)
  let pollCount = 0
  let hasGenerated = false
  let currentActions = [action, suggested]
  const events: string[] = []
  let override: Record<string, unknown> | undefined
  await page.route('**/api/trips/trip-readiness/versions', route => route.fulfill({ json: [
    { trip_version_id: 'old-version', version_no: 1, is_current: false }, { trip_version_id: 'current-version', version_no: 2, is_current: true }
  ] }))
  await page.route('**/api/trips/trip-readiness/readiness/current', route => hasGenerated
    ? route.fulfill({ json: { id: 'run-1', status: 'ready', trip_version_id: 'current-version', is_current_trip_version: true, actions: currentActions, summary: {} } })
    : route.fulfill({ status: 404, json: { detail: { error_code: 'readiness_trip_not_found' } } }))
  await page.route('**/api/trips/trip-readiness/readiness-runs', route => {
    expect(route.request().method()).toBe('POST')
    expect(route.request().postDataJSON()).toEqual({ expected_trip_version_id: 'current-version', audit_run_id: 'audit-1' })
    expect(route.request().headers()['idempotency-key']).toBeTruthy()
    hasGenerated = true
    return route.fulfill({ status: 202, json: { run_id: 'run-1', status: 'queued' } })
  })
  await page.route('**/api/readiness-runs/run-1', route => {
    pollCount += 1
    const status = pollCount === 1 ? 'queued' : pollCount === 2 ? 'running' : 'ready'
    return route.fulfill({ json: { id: 'run-1', status, trip_version_id: 'current-version', is_current_trip_version: true, actions: currentActions, summary: {} } })
  })
  await page.route('**/api/readiness-actions/*/events', route => {
    events.push(route.request().postDataJSON().event_type)
    const item = currentActions.find(candidate => route.request().url().includes(candidate.id))
    if (item) item.progress = route.request().postDataJSON().event_type === 'complete' ? 'completed' : route.request().postDataJSON().event_type === 'dismiss' ? 'dismissed' : 'pending'
    return route.fulfill({ json: { action_id: 'action-1', event_type: route.request().postDataJSON().event_type } })
  })
  await page.route('**/api/readiness-actions/*/override', route => {
    override = route.request().postDataJSON()
    return route.fulfill({ json: { action_id: 'action-1', updated: true } })
  })
  await page.route('**/api/readiness-runs/run-1/actions/manual', route => {
    currentActions = [...currentActions, { id: 'manual-1', title: '带雨具', description: '个人事项', severity: 'info', progress: 'pending', action_type: 'other', materials: [], evidence: [] }]
    return route.fulfill({ status: 201, json: { id: 'manual-1', title: '带雨具' } })
  })
  await page.goto('/trips/trip-readiness/readiness?audit=audit-1')
  await page.getByRole('button', { name: /生成/ }).click()
  await expect(page.getByText('预订博物馆')).toBeVisible()
  await expect(page.getByText(/官方开始|官方开放/)).toBeVisible()
  await expect(page.getByText(/^官方截止：/)).toBeVisible()
  await expect(page.getByText(/建议检查时间/)).toBeVisible()
  const link = page.locator('a.entry')
  await expect(link).toHaveAttribute('rel', 'noopener noreferrer')
  await expect(link).toHaveAttribute('target', '_blank')
  await page.getByText(/证据摘要/).click()
  await expect(page.getByText('官方页面')).toBeVisible()

  await page.getByPlaceholder('添加备注').first().fill('我已确认')
  await page.locator('.ant-picker').first().click()
  await page.locator('.ant-picker-cell:not(.ant-picker-cell-disabled)').first().click()
  await page.getByRole('button', { name: /保存覆盖/ }).first().click()
  expect(override?.user_note).toBe('我已确认')
  if (override?.user_due_at !== undefined) expect(typeof override.user_due_at).toBe('string')

  const actionCard = page.locator('.action-card').first()
  await actionCard.getByRole('button', { name: /完\s*成/ }).click(); await expect.poll(() => events.at(-1)).toBe('complete')
  await actionCard.getByRole('button', { name: /忽\s*略/ }).click(); await expect.poll(() => events.at(-1)).toBe('dismiss')
  await actionCard.getByRole('button', { name: /重\s*开/ }).click(); await expect.poll(() => events.at(-1)).toBe('reopen')

  await page.locator('form input').fill('带雨具')
  await page.locator('form').getByRole('button').click()
  await expect(page.getByText('带雨具')).toBeVisible()
})

test('stale readiness is read-only and audit entry preserves both identifiers', async ({ page }) => {
  await auth(page)
  let writes = 0
  const staleRun = { id: 'stale-run', status: 'stale', trip_version_id: 'old-version', is_current_trip_version: false, actions: [{ ...suggested, id: 'stale-action', progress: 'stale' }] }
  await page.route('**/api/audits/audit-1', route => route.fulfill({ json: { id: 'audit-1', trip_id: 'trip-readiness', status: 'completed', findings: [], evidence: [], suggestions: [], booking_readiness: [] } }))
  await page.route('**/api/trips/trip-readiness/readiness/current', route => route.fulfill({ json: staleRun }))
  await page.route('**/api/readiness-actions/**', route => { writes += 1; return route.fulfill({ status: 500, json: {} }) })
  await page.goto('/trips/trip-readiness/readiness')
  await expect(page.getByText(/旧行程版本/)).toBeVisible()
  await expect(page.getByRole('button', { name: '完成' })).toHaveCount(0)
  expect(writes).toBe(0)

  await page.goto('/trips/trip-readiness/audits/audit-1')
  await page.getByRole('button', { name: /生成/ }).click()
  await expect(page).toHaveURL(/\/trips\/trip-readiness\/readiness\?audit=audit-1/)
})
