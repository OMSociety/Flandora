import { test, expect } from '@playwright/test'
import { desktopFixture, mockApi, selectedDesktop } from './fixtures.js'

const screenshot = {
  headers: { 'X-Window-Id': 'main', 'X-Frame-Id': 'frame-1' },
  contentType: 'image/svg+xml',
  body: '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="160"/>',
}

async function desktop(page, initial = {}, { freeze = false } = {}) {
  await mockApi(page)
  await page.clock.install({ time: new Date('2026-01-01T00:00:00Z') })
  if (freeze) await page.clock.pauseAt(new Date('2026-01-01T00:01:00Z'))
  const status = { ...selectedDesktop, ...initial }
  const clicks = []
  await page.route('**/api/desktop/status**', route => route.fulfill({ json: status }))
  await page.route('**/api/desktop/screenshot**', route => route.fulfill({
    ...screenshot, body: `<svg xmlns="http://www.w3.org/2000/svg" width="${status.width}" height="${status.height}"/>`,
  }))
  await page.route('**/api/desktop/click', route => {
    clicks.push(route.request().postDataJSON())
    return route.fulfill({ json: { ok: true } })
  })
  await page.goto('/#/desktop')
  const image = page.locator('.shot')
  await expect(image).toBeVisible()
  if (status.state !== 'unknown') await expect(image).toHaveAttribute('aria-disabled', 'false')
  return { status, clicks, image, refresh: page.getByRole('button', { name: '刷新微信画面' }) }
}

test('a replaced window invalidates the stop confirmation even before the next poll', async ({ page }) => {
  const { status } = await desktop(page)
  const stops = []
  page.on('request', r => { if (r.url().endsWith('/api/desktop/stop')) stops.push(r.url()) })
  const stop = page.getByRole('button', { name: '结束', exact: true })
  await stop.click()
  status.window_id = 'replacement'
  await page.getByRole('button', { name: '结束微信', exact: true }).click()
  await expect(page.getByText(/微信状态已变化/)).toBeVisible()
  expect(stops).toEqual([])
  await stop.click()
  status.running = false
  await page.clock.runFor(3500)
  await expect(page.getByRole('dialog')).toHaveCount(0)
  expect(stops).toEqual([])
})

test('unknown login state allows one manual click on a verified main window', async ({ page }) => {
  const { clicks, image } = await desktop(page, { state: 'unknown', width: 296, height: 388 })
  await expect(image).toHaveAttribute('aria-disabled', 'false')
  await image.click({ position: { x: 149, y: 295 } })
  await expect.poll(() => clicks.length).toBe(1)
  expect(clicks[0]).toMatchObject({ window_id: 'main', frame_id: 'frame-1' })
  expect(Math.abs(clicks[0].x - 148)).toBeLessThanOrEqual(1)
  expect(Math.abs(clicks[0].y - 294)).toBeLessThanOrEqual(1)
  await expect(image).toBeVisible()
  await expect(page.locator('.viewer-error')).toHaveCount(0)
})

test('a hidden instance can only be stopped by its current identity', async ({ page }) => {
  const { status } = await desktop(page)
  const stops = []
  await page.route('**/api/desktop/stop', route => {
    stops.push(route.request().postDataJSON())
    return route.fulfill({ status: 409, json: { ok: false, error: '实例状态无法核实' } })
  })
  Object.assign(status, { selection: 'hidden', window_id: '', state: 'absent', instance_id: '' })
  await page.clock.runFor(3100)
  const stop = page.getByRole('button', { name: '结束', exact: true })
  await expect(stop).toBeDisabled()
  status.instance_id = 'hidden-a'
  await page.clock.runFor(3100)
  await stop.click()
  status.instance_id = 'hidden-b'
  await page.clock.runFor(3100)
  await expect(page.getByRole('dialog')).toHaveCount(0)
  expect(stops).toEqual([])
  await stop.click()
  await page.getByRole('dialog').getByText('结束微信', { exact: true }).click()
  await expect(page.locator('.toast-item.error')).toContainText('实例状态无法核实')
  expect(stops).toEqual([{ instance_id: 'hidden-b' }])
  await expect(page.locator('.toast-item.success')).toHaveCount(0)
})

test('default desktop confirmation checks the entire target set and reports partial failure', async ({ page }) => {
  const { status } = await desktop(page)
  const quits = []
  await page.route('**/api/desktop/quit-default-wechat', route => {
    quits.push(route.request().postDataJSON())
    return route.fulfill({ status: 409, json: { ok: false, killed: 1, failed: 1, error: '已结束 1 个微信实例，另有 1 个无法确认结束' } })
  })
  Object.assign(status, desktopFixture, { error: '默认桌面上已有微信在运行', default_target_count: 2 })
  await page.clock.runFor(3100)
  await expect(page.locator('.viewer-error')).toContainText('已有微信在运行')
  const quit = page.getByRole('button', { name: '结束桌面上的微信' })
  await expect(quit).toHaveCount(0)
  status.default_target_id = 'a+b'
  await page.clock.runFor(3100)
  await quit.click()
  const dialog = page.getByRole('dialog')
  await expect(dialog).toContainText('2 个微信实例')
  status.default_target_id = 'a+c'
  await dialog.getByText('结束微信', { exact: true }).click()
  await expect(page.getByText(/微信状态已变化/)).toBeVisible()
  expect(quits).toEqual([])
  await quit.click()
  status.default_target_id = 'c+d'
  await page.clock.runFor(3100)
  await expect(dialog).toHaveCount(0)
  await quit.click()
  await dialog.getByText('结束微信', { exact: true }).click()
  await expect(page.getByText(/另有 1 个无法确认结束/)).toBeVisible()
  expect(quits).toEqual([{ default_target_id: 'c+d' }])
})

test('unknown ownership needs explicit inspection, and manual refresh probes a missing installation', async ({ page }) => {
  const { status, refresh } = await desktop(page)
  const starts = []
  await page.route('**/api/desktop/start', route => {
    starts.push(route.request().url())
    Object.assign(status, desktopFixture, { exe_found: false, restart_required: true })
    return route.fulfill({ status: 500, json: { ok: false, error: '找不到微信可执行文件' } })
  })
  Object.assign(status, desktopFixture, { process_state: 'unprobed' })
  await page.clock.runFor(3100)
  await expect(page.locator('.shot-empty strong')).toHaveText('尚未探测隔离微信')
  status.process_state = 'unknown'
  await page.clock.runFor(3100)
  await expect(page.locator('.shot-empty strong')).toHaveText('微信进程状态未知')
  expect(starts).toEqual([])
  await page.getByRole('button', { name: '重新核实微信' }).click()
  const start = page.getByRole('button', { name: '启动微信' })
  await expect(start).toBeDisabled()
  await expect(page.getByText(/当前仍使用原配置/)).toBeVisible()
  status.exe_found = true
  const probe = page.waitForRequest('**/api/desktop/status?reprobe=true')
  await refresh.click()
  await probe
  await expect(start).toBeEnabled()
  expect(starts).toHaveLength(1)
})

test('unknown privilege is not diagnosed as elevated; a missing frame id is read only', async ({ page }) => {
  const { image, clicks, refresh, status } = await desktop(page)
  status.privilege = { blocked: true, wechat_elevated: null, self_elevated: false }
  await page.clock.runFor(3100)
  await expect(page.locator('.banner-danger')).toContainText('暂时无法核实')
  await expect(page.locator('.banner-danger')).not.toContainText('微信权限高于')
  await expect(image).toHaveAttribute('aria-disabled', 'true')
  status.privilege.wechat_elevated = true
  await page.clock.runFor(3100)
  await expect(page.locator('.banner-danger')).toContainText('微信权限高于')
  status.privilege = selectedDesktop.privilege
  await page.route('**/api/desktop/screenshot**', route => route.fulfill({ ...screenshot, headers: { 'X-Window-Id': 'main' } }))
  await refresh.click()
  await expect(page.locator('.banner-danger')).toHaveCount(0)
  await expect(page.locator('.viewer-footer')).toContainText('仅供查看')
  await image.click()
  expect(clicks).toEqual([])
})

for (const path of ['desktop', 'wizard']) {
  test(`${path}: click timeout frees manual review, ignores a late success and never resubmits`, async ({ page }) => {
    const { image, clicks, refresh } = await desktop(page, { state: 'login', logged_in: false }, { freeze: true })
    if (path === 'wizard') {
      await page.goto('/#/wizard')
      await expect(page.locator('aside.wizard-card .shot')).toHaveAttribute('aria-disabled', 'false')
    }
    const shots = []
    page.on('request', r => { if (r.url().includes('/desktop/screenshot')) shots.push(new URL(r.url()).searchParams.get('reprobe')) })
    // 请求体已读完再延迟交付，验证晚到结果不依赖 fetch 能否被中止。
    await page.evaluate(() => {
      const json = Response.prototype.json
      Response.prototype.json = async function () {
        const data = await json.call(this)
        if (this.url.endsWith('/api/desktop/click')) await new Promise(resolve => { window.finishClick = resolve })
        return data
      }
    })
    await image.click()
    await expect.poll(() => page.evaluate(() => !!window.finishClick)).toBe(true)
    await expect(refresh).toBeDisabled()
    await page.clock.runFor(4999)
    await expect(refresh).toBeDisabled()
    await page.clock.runFor(1)
    await expect(page.getByText(/点击结果不明/)).toBeVisible()
    await expect(refresh).toBeEnabled()
    await expect(image).toHaveAttribute('aria-disabled', 'true')
    await image.click()
    await page.clock.runFor(2200)
    expect(shots).toEqual([])
    await refresh.click()
    await expect(image).toHaveAttribute('aria-disabled', 'false')
    await expect(page.getByText(/点击结果不明/)).toHaveCount(0)
    const current = await image.getAttribute('src')
    await page.evaluate(() => window.finishClick())
    // 迟到回包后覆盖 300ms 的成功刷新延时，但不跨越向导的第 4 次自动刷新。
    await page.clock.runFor(799)
    await expect(image).toHaveAttribute('src', current)
    expect(shots).toEqual(['1'])
    if (path === 'wizard') {
      await page.clock.runFor(1)
      await expect(image).not.toHaveAttribute('src', current)
      expect(shots).toEqual(['1', null])
    }
    expect(clicks).toHaveLength(1)
    expect(clicks[0]).toMatchObject({ window_id: 'main', frame_id: 'frame-1' })
  })
}

test('mismatched window keeps the preview visible without forwarding a click', async ({ page }) => {
  const { status, clicks, image } = await desktop(page, { state: 'unknown', width: 296, height: 388, window_id: 'other' })
  const before = await image.getAttribute('src')
  await image.click()
  await expect(page.locator('.viewer-footer')).not.toContainText('正在核对窗口')
  expect(clicks).toHaveLength(0)
  expect(await page.locator('.viewer-error').allTextContents()).toEqual([])
  await expect(image).toHaveAttribute('src', before)
  await expect(image).toHaveAttribute('aria-disabled', 'true')
  await expect(page.locator('.viewer-footer')).toContainText('仅供查看')
  status.state = 'login'
  status.window_id = 'main'
  await page.clock.runFor(3100)
  await expect(image).not.toHaveAttribute('src', before)
  await expect(image).toHaveAttribute('aria-disabled', 'false')
  expect(clicks).toHaveLength(0)
})

test('a single click consumes the frame even when the user double clicks', async ({ page }) => {
  const { image, clicks, refresh } = await desktop(page)
  const before = await image.getAttribute('src')
  await image.evaluate(img => {
    const rect = img.getBoundingClientRect()
    const options = { clientX: Math.ceil(rect.left) + 20, clientY: Math.ceil(rect.top) + 30 }
    img.dispatchEvent(new MouseEvent('click', options))
    img.dispatchEvent(new MouseEvent('click', options))
  })
  await expect.poll(() => clicks.length).toBe(1)
  await expect(refresh).toBeEnabled()
  await page.clock.runFor(600)
  await expect(image).not.toHaveAttribute('src', before)
  await expect(image).toHaveAttribute('aria-disabled', 'false')
  expect(clicks).toHaveLength(1)
})

test('window size, state, and loss of status invalidate a click before the next poll', async ({ page }) => {
  const { status, image, clicks, refresh } = await desktop(page)
  for (const change of [{ width: 320 }, { state: 'login' }, { window_id: 'other' }, { ok: false },
    { selection: 'ambiguous' }, { process_state: 'unknown' }, { desktop_open: false }]) {
    Object.assign(status, change)
    await image.click()
    await expect(image).toHaveCount(0)
    expect(clicks).toHaveLength(0)
    Object.assign(status, selectedDesktop)
    await refresh.click()
    await expect(image).toHaveAttribute('aria-disabled', 'false')
  }
})

test('unavailable targets suppress previews and unknown processes never suggest launching', async ({ page }) => {
  const { status, image } = await desktop(page)
  const shots = []
  page.on('request', req => { if (req.url().includes('/desktop/screenshot')) shots.push(req.url()) })
  for (const [selection, title] of [['hidden', '微信窗口已隐藏'], ['minimized', '微信窗口已最小化'],
    ['ambiguous', '检测到多个微信窗口'], ['unrecognized', '无法识别微信窗口'], ['absent', '等待微信窗口']]) {
    status.selection = selection
    await page.clock.runFor(3100)
    await expect(page.locator('.shot-empty strong')).toHaveText(title)
    await expect(image).toHaveCount(0)
  }
  Object.assign(status, { process_state: 'unknown', running: false, state: 'absent', selection: 'unknown' })
  await page.clock.runFor(3100)
  await expect(page.locator('.shot-empty strong')).toHaveText('微信进程状态未知')
  await expect(page.getByRole('button', { name: /启动微信|再次启动/ })).toHaveCount(0)
  status.selection = 'ambiguous'
  await page.clock.runFor(3100)
  await expect(page.locator('.shot-empty')).toContainText('检测到多个微信窗口')
  await expect(page.locator('.shot-empty')).toContainText('微信进程状态未知')
  await page.goto('/#/wizard')
  await expect(page.locator('.wiz-page h2')).toContainText('微信进程状态未知')
  await expect(page.locator('.wizard-card [role=status]')).toContainText('检测到多个微信窗口')
  await expect(page.getByRole('button', { name: '启动微信' })).toHaveCount(0)
  expect(shots).toEqual([])
})

test('the five-second lifetime includes download time; failed refresh removes the image', async ({ page }) => {
  const { image, clicks, refresh } = await desktop(page)
  let release
  const delayed = new Promise(resolve => { release = resolve })
  await page.route('**/api/desktop/screenshot**', async route => {
    await delayed
    await route.fulfill(screenshot)
  }, { times: 1 })
  const started = page.waitForRequest('**/api/desktop/screenshot**')
  await refresh.click()
  await started
  await page.clock.runFor(3000)
  release()
  await expect(image).toHaveAttribute('aria-disabled', 'false')
  await page.clock.runFor(2200)
  await expect(image).toHaveAttribute('aria-disabled', 'true')
  await image.dispatchEvent('click', { clientX: 20, clientY: 20 })
  await page.route('**/api/desktop/screenshot**', route => route.abort())
  await refresh.click()
  await expect(page.locator('.viewer-error')).toContainText('取画面失败')
  await expect(image).toHaveCount(0)
  expect(clicks).toHaveLength(0)
})

test('a stalled decode keeps the old view inert, times out and cannot replace a later frame', async ({ page }) => {
  const { image, refresh, clicks } = await desktop(page)
  const before = await image.getAttribute('src')
  await page.evaluate(() => {
    const original = HTMLImageElement.prototype.decode
    HTMLImageElement.prototype.decode = async function () {
      HTMLImageElement.prototype.decode = original
      await original.call(this)
      await new Promise(resolve => { window.finishDecode = resolve })
    }
  })
  await refresh.click()
  await page.waitForFunction(() => !!window.finishDecode)
  await expect(image).toHaveAttribute('src', before)
  await expect(image).toHaveAttribute('aria-disabled', 'true')
  await image.click()
  await page.clock.runFor(5100)
  await expect(page.locator('.viewer-error')).toContainText('画面加载超时')
  await expect(image).toHaveCount(0)
  await refresh.click()
  await expect(image).toHaveAttribute('aria-disabled', 'false')
  const current = await image.getAttribute('src')
  await page.evaluate(() => window.finishDecode())
  await expect(image).toHaveAttribute('src', current)
  expect(clicks).toEqual([])
})

test('hiding the page discards a delayed frame without blocking a fresh one', async ({ page }) => {
  const { image, refresh } = await desktop(page)
  // 即使请求已成功返回、只剩响应体读取未完成，abort 也不能代替身份检查。
  await page.evaluate(() => {
    const original = Response.prototype.blob
    Response.prototype.blob = async function () {
      Response.prototype.blob = original
      const blob = await original.call(this)
      await new Promise(resolve => { window.releaseFrame = resolve })
      return blob
    }
  })
  await refresh.click()
  await page.waitForFunction(() => !!window.releaseFrame)
  await page.evaluate(() => {
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    document.dispatchEvent(new Event('visibilitychange'))
  })
  await expect(image).toHaveCount(0)
  await page.evaluate(() => {
    delete document.hidden
    document.dispatchEvent(new Event('visibilitychange'))
  })
  await expect(image).toHaveAttribute('aria-disabled', 'false')
  const current = await image.getAttribute('src')
  await page.evaluate(() => window.releaseFrame())
  await expect(image).toHaveAttribute('src', current)
})
