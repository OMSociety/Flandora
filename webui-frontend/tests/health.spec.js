import { test, expect } from '@playwright/test'
import { mockApi, selectedDesktop, statusFixture, wizardFixture } from './fixtures.js'

test('missing observations never become negative or reuse a previous success', async ({ page }) => {
  const { wxid } = statusFixture.self
  await mockApi(page, { desktopStatus: { ...selectedDesktop, wxid } })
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

test('size evidence qualifies login on all three pages without overriding account checks', async ({ page }) => {
  await mockApi(page, { desktopStatus: { ...selectedDesktop, login_evidence: 'size', wxid: 'other' } })
  for (const path of ['dashboard', 'wizard', 'desktop']) {
    await page.goto('/#/' + path)
    await expect(page.getByText('推测已登录，需核对').first()).toBeVisible()
    if (path === 'dashboard') await expect(page.locator('.health-hint')).toContainText('账号不一致')
    if (path === 'wizard') await expect(page.locator('.wiz-page h2')).toHaveText('账号不一致')
  }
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

test('dashboard distinguishes missing and conflicting accounts without relying on AbortSignal.any', async ({ page }) => {
  await mockApi(page)
  await page.addInitScript(() => { AbortSignal.any = undefined })
  const desktop = { ...selectedDesktop, wxid: statusFixture.self.wxid }
  await page.route('**/api/desktop/status', r => r.fulfill({ json: desktop }))
  await page.goto('/#/dashboard')
  const hint = page.locator('.health-hint')
  await expect(hint).toContainText('已检测到发送窗口')
  const refresh = () => page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
  desktop.wxid = ''
  await refresh()
  await expect(hint).toContainText('账号待确认')
  desktop.wxid = 'another'
  await refresh()
  await expect(hint).toContainText('账号不一致')
  desktop.privilege = { blocked: true, self_elevated: false, wechat_elevated: null }
  await refresh()
  await expect(hint).toContainText('微信窗口操作受限')
  await expect(hint).not.toContainText('权限高于')
})

test('late stats successes and failures cannot override newer data; leaving cancels pending work', async ({ page }) => {
  await mockApi(page)
  let socket
  await page.routeWebSocket('**/ws', ws => { socket = ws })
  await page.addInitScript(() => {
    const original = window.fetch
    // 让过时请求在取消后仍可返回，模拟响应和取消同时到达。
    window.statsRequests = []
    window.fetch = (url, options) => url !== '/api/stats' ? original(url, options) : new Promise(resolve => {
      window.statsRequests.push({ signal: options.signal, finish: recv => resolve(Response.json(
        { today: { recv }, hourly: [], top_contacts: [] }, { status: recv === null ? 503 : 200 },
      )) })
    })
  })
  const pending = () => page.evaluate(() => window.statsRequests.length)
  await page.goto('/#/dashboard')
  await expect.poll(pending).toBe(1)
  await expect.poll(() => !!socket).toBe(true)
  for (const ts of [1, 2]) socket.send(JSON.stringify({ type: 'msg', ts }))
  await expect.poll(pending).toBe(3)
  const received = page.locator('.metric-grid strong').first()
  await page.evaluate(() => window.statsRequests[2].finish(20))
  await expect(received).toHaveText('20')
  for (const [index, value] of [[0, 10], [1, null]]) {
    await page.evaluate(([i, n]) => window.statsRequests[i].finish(n), [index, value])
    await expect(received).toHaveText('20')
  }
  socket.send(JSON.stringify({ type: 'msg', ts: 3 }))
  await expect.poll(pending).toBe(4)
  await page.goto('/#/logs')
  await expect(page.getByRole('log')).toBeVisible()
  expect(await page.evaluate(() => window.statsRequests[3].signal?.aborted)).toBe(true)
})
