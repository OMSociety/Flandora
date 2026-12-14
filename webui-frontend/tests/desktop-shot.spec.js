import { test, expect } from '@playwright/test'
import { mockApi } from './fixtures.js'

const screenshot = {
  headers: { 'X-Window-Id': 'main' },
  contentType: 'image/svg+xml',
  body: '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="160"/>',
}

async function desktop(page, initial = {}) {
  await mockApi(page)
  await page.clock.install()
  const status = { ok: true, running: true, enabled: true, exe_found: true, state: 'chat', width: 240, height: 160,
    window_id: 'main', privilege: { blocked: false }, ...initial }
  const clicks = []
  await page.route('**/api/desktop/status', route => route.fulfill({ json: status }))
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
  expect(clicks[0]).toMatchObject({ window_id: 'main' })
  expect(Math.abs(clicks[0].x - 148)).toBeLessThanOrEqual(1)
  expect(Math.abs(clicks[0].y - 294)).toBeLessThanOrEqual(1)
  await expect(image).toBeVisible()
  await expect(page.locator('.viewer-error')).toHaveCount(0)
})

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
  for (const change of [{ width: 320 }, { state: 'login' }, { window_id: 'other' }, { ok: false }]) {
    Object.assign(status, change)
    await image.click()
    await expect(image).toHaveCount(0)
    expect(clicks).toHaveLength(0)
    Object.assign(status, { width: 240, state: 'chat', ok: true, window_id: 'main' })
    await refresh.click()
    await expect(image).toHaveAttribute('aria-disabled', 'false')
  }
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
