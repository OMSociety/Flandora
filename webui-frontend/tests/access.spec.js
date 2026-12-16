import { test, expect } from '@playwright/test'
import { mockApi, selectedDesktop, statusFixture, wizardFixture } from './fixtures.js'

async function setup(page) {
  await mockApi(page)
  await page.clock.install()
  const runtime = structuredClone(statusFixture)
  const wizard = structuredClone(wizardFixture)
  const { wxid } = runtime.self
  const desktop = { ...selectedDesktop, wxid }
  wizard.db_key = { present: true, wxid, current_wxid: wxid, matches_current: true }
  wizard.steps.dbkey.state = 'ok'
  wizard.current = 'imagekey'
  const writes = [], shots = []
  page.on('request', req => {
    if (req.method() !== 'GET' && req.url().includes('/api/')) writes.push(new URL(req.url()).pathname)
  })
  for (const [path, json] of [['status', runtime], ['wizard/status', wizard], ['desktop/status', desktop]]) {
    await page.route('**/api/' + path, route => route.fulfill({ json }))
  }
  await page.route('**/api/desktop/screenshot**', route => {
    shots.push(new URL(route.request().url()).searchParams.get('reprobe'))
    return route.fulfill({ headers: { 'X-Window-Id': 'main', 'X-Frame-Id': `frame-${shots.length}` }, contentType: 'image/svg+xml', body: `<svg xmlns="http://www.w3.org/2000/svg" width="${desktop.width}" height="${desktop.height}"/>` })
  })
  return { runtime, wizard, desktop, writes, shots, title: page.locator('.wiz-page h2'),
    open: () => page.goto('/#/wizard'), advance: (ms = 2100) => page.clock.runFor(ms) }
}

test('first visit requires explicit consent and never opens a preview before confirmation', async ({ page }) => {
  const { wizard, desktop, open, writes, shots, advance } = await setup(page)
  wizard.disclaimer_accepted = false
  wizard.steps.disclaimer.state = 'idle'
  desktop.state = 'login'
  await open()
  await expect(page.locator('h1')).toHaveText('接入向导')
  const checkbox = page.getByRole('checkbox', { name: /我已阅读/ })
  await checkbox.focus()
  await checkbox.press('Space')
  await advance()
  await expect(checkbox).toBeChecked()
  expect(writes).toEqual([])
  expect(shots).toEqual([])
  await page.route('**/api/wizard/disclaimer', route => {
    wizard.disclaimer_accepted = true
    wizard.steps.disclaimer.state = 'ok'
    return route.fulfill({ json: { ok: true } })
  })
  await page.getByRole('button', { name: '确认并继续' }).click()
  await expect(page.locator('.shot')).toBeVisible()
  expect(writes).toEqual(['/api/wizard/disclaimer'])
})

test('restart, optional images, client connection and verification are independent', async ({ page }) => {
  const { runtime, wizard, open, writes, shots, title, advance } = await setup(page)
  runtime.ob.connected = false
  await open()
  await expect(title).toHaveText('基础接入就绪')
  await expect(page.locator('.facts dt')).toHaveText(['微信账号', '基础配置', '桥接服务', '本地收件源', 'OneBot 连接', '发送窗口'])
  await expect(page.locator('.account-state span')).toHaveText(['已登录', 'wxid_fla…let'])
  await expect(page.locator('.facts')).toContainText('未连接')
  await expect(page.locator('.wizard-card [role=status]')).toContainText('节点配置')
  const image = page.locator('summary').filter({ hasText: '图片配置' })
  await expect(image).toContainText('未配置')
  wizard.current = 'verify'
  wizard.image_key = { ...wizard.db_key, works: null }
  await page.reload()
  await expect(image).toContainText('已保存，未验证')
  for (const [works, text] of [[true, '验证通过'], [false, '验证失败']]) {
    wizard.image_key.works = works
    await advance()
    await expect(image).toContainText(text)
    await expect(title).toHaveText('基础接入就绪')
  }
  wizard.image_key.wxid = 'other'
  wizard.steps.verify.state = 'failed'
  await advance()
  await expect(image).toContainText('账号不符')
  await expect(title).toHaveText('最近一次校验未通过')
  expect(shots).toEqual([])
  expect(writes).toEqual([])
})

test('unknown login status shows a verified preview without assuming login or triggering actions', async ({ page }) => {
  const { desktop, open, title, writes, advance } = await setup(page)
  Object.assign(desktop, { state: 'unknown', logged_in: false, width: 296, height: 388 })
  await open()
  await expect(title).toHaveText('暂时无法确认登录状态')
  const image = page.locator('.shot')
  await expect(image).toHaveAttribute('aria-disabled', 'false')
  desktop.privilege = null
  await advance()
  await expect(page.locator('.frame-time')).toContainText('仅供查看')
  await image.click()
  await expect(image).toBeVisible()
  expect(writes).toEqual([])
})

test('login preview auto refresh is independent of progress and collapses without fetching', async ({ page }) => {
  const { desktop, open, writes, shots, title, advance } = await setup(page)
  desktop.state = 'login'
  desktop.logged_in = false
  await open()
  await expect(title).toHaveText('等待微信登录')
  await expect(page.locator('.account-state')).toHaveText('等待登录')
  await expect(page.locator('.shot')).toBeVisible()
  await page.getByRole('checkbox', { name: /自动刷新画面/ }).uncheck()
  desktop.last_capture = { ts: 1700000000, method: 'screen', result: 'ok', stage: 'ok', lines: 160, height: 160 }
  await advance(5500)
  await expect(page.locator('.shot')).toHaveAttribute('aria-disabled', 'true')
  expect(shots).toEqual([null])
  await page.getByRole('button', { name: '刷新微信画面' }).click()
  await expect(page.locator('.shot')).toHaveAttribute('aria-disabled', 'false')
  await page.getByRole('button', { name: '收起画面' }).click()
  await advance()
  expect(shots).toEqual([null, '1'])
  desktop.state = 'chat'
  desktop.logged_in = true
  await advance()
  await expect(title).toHaveText('基础接入就绪')
  expect(shots).toEqual([null, '1'])
  expect(writes).toEqual([])
})

test('login polls only in the background, a click and login each refresh even with polling off', async ({ page }) => {
  const { desktop, shots, open, title, advance, writes } = await setup(page)
  Object.assign(desktop, { state: 'login', logged_in: false })
  const image = page.locator('.shot')
  await open()
  await expect(image).toHaveAttribute('aria-disabled', 'false')
  const auto = page.getByRole('checkbox', { name: /自动刷新画面/ })
  await expect(auto).toBeChecked()
  for (let i = 0; i < 2; i++) {
    const old = await image.getAttribute('src')
    await advance(2000)
    await expect(image).not.toHaveAttribute('src', old)
    await expect(image).toHaveAttribute('aria-disabled', 'false')
  }
  expect(shots).toEqual([null, null, null])
  await auto.uncheck()
  const click = page.waitForRequest('**/api/desktop/click')
  await page.route('**/api/desktop/click', route => route.fulfill({ json: { ok: true } }))
  await image.click()
  expect((await click).postDataJSON()).toMatchObject({ frame_id: 'frame-3', window_id: 'main' })
  await expect(page.getByRole('button', { name: '刷新微信画面' })).toBeEnabled()
  await advance(500)
  await expect(image).toHaveAttribute('aria-disabled', 'false')
  expect(shots).toEqual([null, null, null, null])
  Object.assign(desktop, { state: 'absent', selection: 'absent' })
  await advance()
  await expect(image).toHaveCount(0)
  Object.assign(desktop, { state: 'chat', logged_in: true, selection: 'selected' })
  await advance()
  await expect(title).toHaveText('基础接入就绪')
  await expect(page.getByText('登录后不再定时刷新。')).toBeVisible()
  await expect(image).toHaveAttribute('aria-disabled', 'false')
  await advance(5500)
  await expect(image).toHaveAttribute('aria-disabled', 'true')
  expect(shots).toEqual([null, null, null, null, null])
  expect(writes).toEqual(['/api/desktop/click'])
})

test('background drawing failure pauses polling; restoration must be confirmed before manual retry', async ({ page }) => {
  const { desktop, open, shots, advance } = await setup(page)
  Object.assign(desktop, { state: 'login', logged_in: false })
  await page.route('**/api/desktop/screenshot**', route => {
    shots.push(new URL(route.request().url()).searchParams.get('reprobe'))
    return route.fulfill({ status: 404, json: { error: '后台绘制失败，可手动刷新尝试切屏获取画面。' } })
  }, { times: 1 })
  await open()
  await expect(page.locator('aside [role=alert]')).toContainText('后台绘制失败')
  await advance(4200)
  expect(shots).toEqual([null])
  const refresh = page.getByRole('button', { name: '刷新微信画面' })
  await refresh.click()
  await expect(page.locator('.shot')).toHaveAttribute('aria-disabled', 'false')
  desktop.restore_pending = true
  await advance()
  await expect(page.getByText(/尚未确认已切回原桌面/)).toBeVisible()
  await expect(refresh).toBeDisabled()
  await expect(page.locator('.shot')).toHaveCount(0)
  await advance()
  expect(shots).toEqual([null, '1'])
  desktop.restore_pending = false
  await advance()
  await expect(page.locator('.shot')).toHaveAttribute('aria-disabled', 'false')
  expect(shots).toEqual([null, '1', null])
})

test('wizard stop is bound to a fresh window, instance and task state', async ({ page }) => {
  const { desktop, wizard, open, advance, writes } = await setup(page)
  await open()
  await page.locator('.diagnostics summary').click()
  const stop = page.locator('.diagnostics').getByRole('button', { name: '结束微信' })
  const dialog = page.getByRole('dialog')
  const confirm = dialog.getByRole('button', { name: '结束微信' })
  await stop.click()
  desktop.window_id = 'another'
  await advance()
  await expect(dialog).toHaveCount(0)
  await stop.click()
  desktop.window_id = 'replaced-before-poll'
  await confirm.click()
  await expect(page.getByText(/微信状态已变化/)).toBeVisible()
  await stop.click()
  wizard.steps.verify.state = 'running'
  await confirm.click()
  await expect(stop).toBeDisabled()
  wizard.steps.verify.state = 'ok'
  Object.assign(desktop, { selection: 'hidden', window_id: '', state: 'absent', logged_in: false })
  await advance()
  await expect(stop).toBeEnabled()
  await stop.press('Enter')
  desktop.instance_id = 'hidden-b'
  await advance()
  await expect(dialog).toHaveCount(0)
  await stop.press('Enter')
  desktop.ok = false
  await confirm.click()
  await expect(page.getByText('暂时无法确认接入状态')).toBeVisible()
  expect(writes).toEqual([])
  desktop.ok = true
  await advance()
  await expect(stop).toBeEnabled()
  await stop.press('Enter')
  const stopped = page.waitForRequest('**/api/desktop/stop')
  await confirm.click()
  expect((await stopped).postDataJSON()).toEqual({ instance_id: 'hidden-b' })
  expect(writes).toEqual(['/api/desktop/stop'])
})

test('account verification requires a matching current account and does not hide true conflicts', async ({ page }) => {
  const { desktop, runtime, open, advance, title, writes } = await setup(page)
  await open()
  await page.locator('.diagnostics summary').click()
  const verify = page.getByRole('button', { name: '校验数据库访问' })
  await expect(verify).toBeEnabled()
  desktop.wxid = ''
  await advance()
  await expect(title).toHaveText('等待账号确认')
  await expect(verify).toBeDisabled()
  desktop.wxid = 'another-account'
  await advance()
  await expect(title).toHaveText('账号不一致')
  await expect(verify).toBeDisabled()
  desktop.wxid = runtime.self.wxid
  await advance()
  await expect(title).toHaveText('基础接入就绪')
  await expect(verify).toBeEnabled()
  expect(writes).toEqual([])
})

test('auto refresh keeps the last frame and controls in place but disables stale clicks', async ({ page }) => {
  const { desktop, wizard, open, advance, writes, shots } = await setup(page)
  Object.assign(desktop, { width: 1080, height: 880 })
  wizard.keytool_running = true
  await open()
  const image = page.locator('.shot')
  await expect(image).toHaveAttribute('aria-disabled', 'false')
  const previous = await image.elementHandle()
  const src = await image.getAttribute('src')
  const layout = () => page.locator('aside.wizard-card').evaluate(el => ({
    height: el.querySelector('.shot-wrap').offsetHeight,
    controls: el.querySelector('.step-footer').offsetTop,
    visible: !!el.querySelector('img')?.naturalWidth,
  }))
  const initial = await layout()
  let release
  const waiting = new Promise(resolve => { release = resolve })
  await page.route('**/api/desktop/screenshot**', async route => {
    await waiting
    await route.fallback()
  }, { times: 1 })
  const started = page.waitForRequest('**/api/desktop/screenshot**')
  await advance()
  await started
  try {
    expect(await layout()).toEqual(initial)
    await expect(image).toHaveAttribute('src', src)
    await expect(image).toHaveAttribute('aria-disabled', 'true')
    await image.click()
  } finally { release() }
  await expect(image).not.toHaveAttribute('src', src)
  await expect(image).toHaveAttribute('aria-disabled', 'false')
  expect(await previous.evaluate(img => img.isConnected)).toBe(true)
  expect(shots).toEqual([null, null])
  expect(await layout()).toEqual(initial)
  expect(writes).toEqual([])
})

test('narrow preview reserves space during a failed refresh and recovers at the same position', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 })
  await page.emulateMedia({ colorScheme: 'dark' })
  const { desktop, open, advance } = await setup(page)
  Object.assign(desktop, { width: 1080, height: 880, state: 'login', logged_in: false })
  await open()
  const image = page.locator('.shot')
  const controls = page.locator('aside .step-footer')
  await expect(image).toHaveAttribute('aria-disabled', 'false')
  const top = await controls.evaluate(el => el.offsetTop)
  expect(await page.locator('.wiz-page').evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
  await page.route('**/api/desktop/screenshot**', route => route.abort(), { times: 1 })
  await advance()
  await expect(page.locator('aside [role=alert]')).toContainText('取画面失败')
  await expect(image).toHaveCount(0)
  expect(await controls.evaluate(el => el.offsetTop)).toBe(top)
  await advance()
  await expect(image).toHaveAttribute('aria-disabled', 'false')
  expect(await controls.evaluate(el => el.offsetTop)).toBe(top)
})

test('automatic login does not imply that basic setup succeeded or require another login', async ({ page }) => {
  const { wizard, open, title, advance, writes } = await setup(page)
  wizard.db_key = { present: false }
  wizard.keytool_running = true
  wizard.steps.dbkey = { state: 'running', message: '请在微信里重新登录' }
  await open()
  await expect(page.locator('.shot')).toBeVisible()
  expect(await title.textContent()).toBe('微信已登录，基础配置尚未完成')
  await expect(page.getByText('请在微信里重新登录')).not.toBeVisible()
  await expect(page.getByRole('button', { name: '取消', exact: true })).toBeEnabled()
  wizard.keytool_running = false
  wizard.steps.dbkey.state = 'cancelled'
  await advance()
  await expect(title).toHaveText('尚未配置基础接入')
  expect(writes).toEqual([])
})

test('account conflict, unavailable desktop and recovery do not erase consent', async ({ page }) => {
  const { wizard, desktop, open, title, advance, writes } = await setup(page)
  desktop.login_evidence = 'size'
  desktop.wxid = 'different'
  await open()
  await expect(title).toHaveText('账号不一致')
  desktop.enabled = false
  await advance()
  await expect(title).toHaveText('请在本机核对微信')
  desktop.ok = false
  await advance()
  await expect(title).toHaveText('暂时无法确认接入状态')
  wizard.ok = false
  await advance()
  await expect(page.getByRole('alert')).toContainText('暂时无法确认接入进度')
  await expect(page.getByText('确认并继续')).toHaveCount(0)
  wizard.ok = desktop.ok = desktop.enabled = true
  desktop.wxid = wizard.db_key.wxid
  await page.getByRole('button', { name: '重试' }).click()
  await expect(title).toHaveText('基础接入就绪')
  expect(writes).toEqual([])
})

test('basic setup folds when saved and stays open after manual expansion', async ({ page }) => {
  const { wizard, open, advance, writes } = await setup(page)
  const saved = wizard.db_key
  wizard.db_key = { present: false }
  wizard.steps.dbkey.state = 'idle'
  await open()
  const summary = page.locator('.options summary').filter({ hasText: '基础配置' })
  await expect(summary).toHaveText('基础配置 未配置')
  await expect(page.getByRole('button', { name: '开始取钥' })).toBeVisible()
  wizard.keytool_running = true
  await advance()
  await expect(summary).toContainText('配置中')
  wizard.keytool_running = false
  wizard.steps.dbkey.state = 'ok'
  wizard.db_key = saved
  await advance()
  await expect(summary).toHaveText('基础配置 已配置')
  const repeat = page.getByRole('button', { name: '重新取钥' })
  await expect(repeat).not.toBeVisible()
  await summary.press('Enter')
  await advance()
  await expect(repeat).toBeVisible()
  await expect(page.locator('.basic-actions')).toHaveCSS('border-top-width', '0px')
  wizard.db_key.matches_current = false
  await advance()
  await expect(summary).toContainText('已保存，待确认')
  wizard.db_key.error = '读取失败'
  await advance()
  await expect(summary).toContainText('读取失败')
  expect(writes).toEqual([])
})

test('image support follows the current account and shares the success colour and action spacing', async ({ page }) => {
  const { wizard, open, advance, writes } = await setup(page)
  wizard.image_key = { ...wizard.db_key, works: true }
  await open()
  const panel = page.locator('.image-options')
  const state = panel.locator('summary span')
  await expect(state).toHaveText('验证通过')
  await panel.locator('summary').press('Enter')
  const action = panel.getByRole('button')
  await expect(action).toHaveText('重新扫描')
  await expect(action).toHaveClass(/btn-outline/)
  await expect(panel.locator('#image-hint')).toContainText('无需重新扫描')
  await expect(panel.locator('.step-footer')).toHaveCount(0)
  for (const colorScheme of ['light', 'dark']) {
    await page.emulateMedia({ colorScheme })
    await expect(page.locator('html')).toHaveAttribute('data-theme', colorScheme)
    // 同一帧读取，避免主题切换期间把上一帧的颜色当成期望值。
    const [terms, basic, image, hint] = await page.evaluate(() =>
      ['.terms-panel summary span', '.options > details:first-child summary span', '.image-options summary span', '#image-hint']
        .map(selector => getComputedStyle(document.querySelector(selector)).color))
    expect([basic, image]).toEqual([terms, terms])
    expect(image).not.toBe(hint)
  }
  wizard.imagekey_running = true
  await advance()
  await expect(state).toHaveText('扫描中')
  await expect(action).toBeDisabled()
  wizard.imagekey_running = false
  wizard.image_key.wxid = 'another'
  await advance()
  await expect(panel.locator('#image-hint')).toContainText('其他账号')
  await expect(action).toBeDisabled()
  wizard.image_key = { present: false }
  wizard.db_key.error = '读取失败'
  await advance()
  await expect(action).toHaveText('开始扫描')
  await expect(action).toBeDisabled()
  await expect(panel.locator('#image-hint')).toContainText('基础配置')
  expect(writes).toEqual([])
})

test('diagnostics show results without raw logs and dismiss maintenance prompts when a task begins', async ({ page }) => {
  const { wizard, open, advance, writes } = await setup(page)
  wizard.steps.imagekey = { state: 'ok', log: ['private-log-line'], message: 'private-message' }
  wizard.db_key.dll_version = '4.2.1.52'
  await open()
  const panel = page.locator('.diagnostics')
  await panel.locator('summary').click()
  await expect(panel.locator('.results')).toContainText('4.2.1.52')
  await expect(panel.locator('.results dd')).toHaveText(['已完成', '已完成', '暂无记录', '4.2.1.52'])
  await expect(page.locator('.wiz-page')).not.toContainText('private-')
  for (const name of ['重置进度', '结束微信']) {
    const button = panel.getByRole('button', { name })
    await button.click()
    await expect(page.getByRole('dialog')).toBeVisible()
    wizard.steps.verify.state = 'running'
    await advance()
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await expect(button).toBeDisabled()
    wizard.steps.verify.state = 'ok'
    await advance()
    await expect(button).toBeEnabled()
  }
  expect(writes).toEqual([])
})

test('reconfiguration needs consent and an account change dismisses the prompt', async ({ page }) => {
  const { wizard, desktop, open, advance, writes } = await setup(page)
  wizard.image_key = { ...wizard.db_key, works: true }
  await open()
  const summary = page.locator('.options summary').filter({ hasText: '基础配置' })
  await summary.click()
  const start = page.getByRole('button', { name: '重新取钥' })
  await start.click()
  await page.getByRole('button', { name: '取消', exact: true }).click()
  await page.locator('summary').filter({ hasText: '图片配置' }).click()
  await page.getByRole('button', { name: '重新扫描' }).click()
  const confirm = page.getByRole('button', { name: '确认重新配置' })
  await expect(confirm).toBeVisible()
  desktop.wxid = 'changed'
  await advance()
  await expect(summary).toContainText('账号不符')
  await expect(confirm).toHaveCount(0)
  await expect(start).toBeDisabled()
  expect(writes).toEqual([])
})

test('service lifecycle and cancelled actions on a narrow dark screen', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 })
  await page.emulateMedia({ colorScheme: 'dark' })
  const { runtime, open, title, advance, writes } = await setup(page)
  runtime.running = false
  await open()
  await expect(title).toHaveText('桥接未运行')
  runtime.running = runtime.paused = true
  await advance(5100)
  await expect(title).toHaveText('桥接已暂停')
  runtime.paused = false
  runtime.inbound.ready = false
  await advance(5100)
  await expect(title).toHaveText('等待本地收件源')
  await page.getByText('诊断信息与维护', { exact: true }).press('Enter')
  for (const name of ['重置进度', '结束微信']) {
    await page.getByRole('button', { name, exact: true }).click()
    await page.getByRole('button', { name: '取消', exact: true }).click()
  }
  expect(await page.locator('.wiz-page').evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
  expect(writes).toEqual([])
})
