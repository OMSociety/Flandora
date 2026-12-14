import { test, expect } from '@playwright/test'
import { mockApi, statusFixture, wizardFixture } from './fixtures.js'

test('missing observations never become negative or reuse a previous success', async ({ page }) => {
  const { wxid } = statusFixture.self
  await mockApi(page, { desktopStatus: { running: true, state: 'chat', logged_in: true, wxid } })
  const data = structuredClone(statusFixture)
  const db_key = { present: true, wxid, current_wxid: wxid, matches_current: true }
  await page.route('**/api/wizard/status', r => r.fulfill({ json: { ...wizardFixture, db_key } }))
  await page.route('**/api/status', r => r.fulfill({ json: data }))
  const refresh = () => page.evaluate(async () => (await import('/src/store.js')).refreshStatus(true))
  await page.goto('/#/dashboard')
  const tiles = page.locator('.status-tile strong')
  await expect(tiles).toHaveText(['已登录', '已初始化', '1 个连接', '已检测到'])
  delete data.ob
  delete data.window
  await refresh()
  await expect(tiles).toHaveText(['已登录', '已初始化', '待确认', '待确认'])
  await page.goto('/#/wizard')
  await expect(page.locator('.wizard-card [role=status]')).toContainText('OneBot 连接状态待确认')
  await expect(page.locator('.facts')).not.toContainText('未连接')
  data.ob = { connected: true }
  data.window = null
  data.inbound.ready = 'false'
  await refresh()
  await expect(page.locator('.facts dd').last()).toHaveText('未检测到')
  await expect(page.locator('.facts')).toContainText('已连接')
  await expect(page.locator('.wiz-page h2')).toHaveText('暂时无法确认接入状态')
})

test('stale service readings invalidate confirmation and recover without a write', async ({ page }) => {
  const requests = await mockApi(page)
  await page.goto('/#/dashboard')
  await page.getByRole('button', { name: '重启桥接' }).click()
  await expect(page.getByRole('dialog')).toBeVisible()
  await page.route('**/api/status', r => r.fulfill({ json: { ok: false, running: true } }))
  await page.evaluate(async () => (await import('/src/store.js')).refreshStatus(true))
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.locator('.bridge-state')).toHaveText('服务待确认')
  await expect(page.locator('.status-tile strong')).toHaveText(Array(4).fill('待确认'))
  await page.route('**/api/status', r => r.fulfill({ json: { ...statusFixture, paused: true } }))
  await page.getByRole('button', { name: '重试', exact: true }).click()
  await expect(page.locator('.bridge-state')).toHaveText('服务已暂停')
  await expect(page.locator('.health-hint')).toContainText('仍会接收和推送')
  expect(requests.filter(req => req.path === '/api/control')).toEqual([])
})
