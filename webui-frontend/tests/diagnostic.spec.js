import { test, expect } from '@playwright/test'
import { mockApi, selectedDesktop, statusFixture } from './fixtures.js'
import { desktopReport, diagnosticReport } from '../src/pages/diagnosticReport.js'

const privateText = 'wxid_example 私人联系人 测试群 消息正文 C:/private/keys token=example'

test('diagnostics only accept typed facts, version numbers and numeric log times', () => {
  const runtime = {
    running: true, paused: 'false', version: `1.2.3\n${privateText}`,
    ob: { connected: true, clients: 123456789, error: privateText },
    inbound: { ready: 'true' }, window: { title: privateText },
  }
  const report = diagnosticReport(runtime, { receivedAt: 1 }, [
    { level: 'WARNING', ts: privateText, get text() { throw new Error('不要读取日志正文') } },
    { level: privateText, ts: 1700000000, send_issue: `正文输入：未发送${privateText}`, media_issue: privateText },
  ])
  const desktop = desktopReport({
    ok: true, selection: 'constructor', desktop_open: privateText, process_state: privateText, login_evidence: privateText,
    candidate_count: privateText, capture_in_progress: privateText, wechat_version: `4.2.1.52\n${privateText}`, windows_build: '26100',
    last_capture: { method: privateText, stage: privateText, result: privateText, lines: -1, height: '160', ts: privateText },
  })
  expect(`${report}\n${desktop}`.split('\n')).toEqual([
    'Flandora 诊断信息', '状态采样：已获取', '程序版本：待确认', '桥接：暂停状态待确认',
    '发送器绑定：待确认', 'OneBot：已连接', '收件：待确认', '最近异常：警告（时间待确认）',
    '隔离桌面：待确认', '预览窗口：待确认', '微信进程：待确认', '登录依据：待确认', 'Windows 构建：待确认',
    '微信版本：待确认', '候选窗口数：待确认', '当前取帧：待确认', '最近取帧：待确认', '取帧方法：待确认',
    '取帧阶段：待确认', '读取行数：待确认 / 待确认', '取帧时间：时间待确认',
  ])
  expect(diagnosticReport(null, { stale: true }, [])).toContain('状态采样：获取失败')
  expect(diagnosticReport(null, { stale: false }, [])).toContain('状态采样：等待获取')
  expect(desktopReport({ ok: true, windows_build: { toString: privateText } })).toContain('Windows 构建：待确认')
  expect(desktopReport({ ...selectedDesktop, login_evidence: 'size' })).toContain('登录依据：尺寸推测')
})

test('preview precedes local copy and excludes filtered log text and account details', async ({ page }) => {
  const requests = await mockApi(page, { desktopStatus: {
    ...selectedDesktop, capture_in_progress: true, error: privateText, title: privateText, wxid: privateText, window_id: privateText,
    last_capture: { method: 'printwindow', result: 'failed', stage: 'read', lines: 42, height: 160, ts: 1700000001, error: privateText },
  } })
  const desktopRequests = []
  page.on('request', req => { if (req.url().includes('/api/desktop/')) desktopRequests.push(new URL(req.url()).pathname) })
  await page.routeWebSocket('**/ws', () => {})
  await page.route('**/api/logs?*', route => route.fulfill({ json: { logs: [
    { level: 'WARNING', ts: 1699999999, text: privateText, media_issue: '图片：图片配置未就绪' },
    { level: 'ERROR', ts: 1700000000.5, text: privateText, send_issue: '发送确认：结果不确定，请核对会话，勿重复发送' },
    { level: 'INFO', ts: 1700000001, text: privateText },
  ] } }))
  await page.addInitScript(() => {
    window.copies = []
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: async text => window.copies.push(text) } })
    document.execCommand = () => false
  })
  await page.goto('/#/logs')
  await expect(page.locator('.log-status')).toContainText('正在跟随最新日志')
  await expect(page.locator('.bridge-state')).toContainText('运行中')
  await expect(page.locator('.log-line')).toHaveCount(3)
  await page.getByRole('searchbox').fill('没有匹配的日志')
  await expect(page.getByRole('button', { name: '导出日志' })).toBeDisabled()
  const open = page.getByRole('button', { name: '复制诊断信息' })
  expect(desktopRequests).toEqual([])
  await open.click()
  const dialog = page.getByRole('dialog', { name: '诊断信息预览' })
  const preview = dialog.getByRole('textbox')
  const expected = [
    'Flandora 诊断信息', '状态采样：已获取', `程序版本：${statusFixture.version}`, '桥接：运行中',
    '发送器绑定：已检测到', 'OneBot：已连接', '收件：已初始化', '最近异常：错误（2023-11-14 22:13:20 UTC）',
    '最近发送异常：发送确认：结果不确定，请核对会话，勿重复发送（2023-11-14 22:13:20 UTC）',
    '最近媒体降级：图片：图片配置未就绪（2023-11-14 22:13:19 UTC）',
    '隔离桌面：已打开', '预览窗口：已选定', '微信进程：运行中', '登录依据：控件', 'Windows 构建：26100',
    '微信版本：4.2.1.52', '候选窗口数：1', '当前取帧：进行中', '最近取帧：失败', '取帧方法：PrintWindow',
    '取帧阶段：读取', '读取行数：42 / 160', '取帧时间：2023-11-14 22:13:21 UTC',
  ].join('\n')
  await expect(preview).toHaveValue(expected)
  await expect(preview).not.toBeEditable()
  expect(await page.evaluate(() => window.copies)).toEqual([])
  await dialog.getByRole('button', { name: '复制到剪贴板' }).click()
  await expect(dialog.getByText('已复制诊断信息')).toBeVisible()
  expect(await page.evaluate(() => window.copies)).toEqual([expected])
  expect(desktopRequests).toEqual(['/api/desktop/status'])
  const allowed = ['/api/auth', '/api/status', '/api/update/notes', '/api/desktop/status']
  expect(requests.every(r => r.method === 'GET' && allowed.includes(r.path))).toBe(true)
  let release
  const waiting = new Promise(resolve => { release = resolve })
  await page.route('**/api/desktop/status', async route => {
    await waiting
    await route.fulfill({ json: selectedDesktop })
  })
  const started = page.waitForRequest('**/api/desktop/status')
  await dialog.getByRole('button', { name: '重新生成' }).click()
  await started
  await expect(dialog.getByRole('button', { name: '复制到剪贴板' })).toBeDisabled()
  await page.keyboard.press('Escape')
  release()
  await expect(open).toBeFocused()
  await expect(dialog).toHaveCount(0)
})

test('a stale preview must be regenerated; failed copy leaves selectable text on a narrow dark screen', async ({ page }) => {
  await mockApi(page)
  await page.clock.install()
  await page.setViewportSize({ width: 320, height: 640 })
  await page.emulateMedia({ colorScheme: 'dark' })
  await page.routeWebSocket('**/ws', () => {})
  let failed = false
  let samples = 0
  await page.route('**/api/desktop/status', route => {
    samples++
    return failed ? route.abort() : route.fulfill({ json: selectedDesktop })
  })
  await page.route('**/api/status', route => route.fulfill({ json: failed ? { ok: false, error: privateText } : statusFixture }))
  await page.route('**/api/logs?*', route => route.fulfill({ json: { logs: [] } }))
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: async () => { throw new Error('denied') } } })
    document.execCommand = () => false
  })
  await page.goto('/#/logs')
  await expect(page.locator('.bridge-state')).toContainText('运行中')
  await page.getByRole('button', { name: '复制诊断信息' }).click()
  const dialog = page.getByRole('dialog', { name: '诊断信息预览' })
  const preview = dialog.getByRole('textbox')
  const copy = dialog.getByRole('button', { name: '复制到剪贴板' })
  const before = await preview.inputValue()
  expect(before).toContain('桥接：运行中')
  expect(before).toContain('最近取帧：暂无记录')
  failed = true
  await page.clock.runFor(5100)
  await expect(copy).toBeDisabled()
  await expect(preview).toHaveValue(before)
  expect(samples).toBe(1)
  await dialog.getByRole('button', { name: '重新生成' }).click()
  await expect(preview).toHaveValue([
    'Flandora 诊断信息', '状态采样：已过时', '程序版本：待确认', '桥接：待确认',
    '发送器绑定：待确认', 'OneBot：待确认', '收件：待确认', '最近异常：暂无日志', '桌面状态：待确认（获取失败）',
  ].join('\n'))
  expect(samples).toBe(2)
  await copy.click()
  await expect(dialog.getByRole('alert')).toContainText('复制失败')
  await expect(preview).toBeFocused()
  expect(await preview.evaluate(el => el.selectionStart === 0 && el.selectionEnd === el.value.length)).toBe(true)
  expect(await dialog.locator('.modal-body').evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
})

test('an expired preview stays expired after identical service recovery until explicitly regenerated', async ({ page }) => {
  await mockApi(page)
  let samples = 0
  let online = true
  await page.route('**/api/status', r => r.fulfill({ json: online ? statusFixture : { ok: false } }))
  await page.route('**/api/desktop/status', r => r.fulfill({ json: {
    ...selectedDesktop, capture_in_progress: false, last_capture: { result: ++samples === 1 ? 'ok' : 'failed' },
  } }))
  await page.goto('/#/logs')
  await expect(page.locator('.bridge-state')).toContainText('运行中')
  await expect(page.locator('.log-line').first()).toBeVisible()
  await page.getByRole('button', { name: '复制诊断信息' }).click()
  const dialog = page.getByRole('dialog')
  const preview = dialog.getByRole('textbox')
  const copy = dialog.getByRole('button', { name: '复制到剪贴板' })
  await expect(preview).toHaveValue(/最近取帧：成功/)
  const refresh = () => page.evaluate(async () => (await import('/src/store.js')).refreshStatus(true))
  online = false
  await refresh()
  await expect(copy).toBeDisabled()
  online = true
  await refresh()
  await expect(page.locator('.bridge-state')).toContainText('运行中')
  await expect(copy).toBeDisabled()
  await expect(preview).toHaveValue(/最近取帧：成功/)
  expect(samples).toBe(1)
  await dialog.getByRole('button', { name: '重新生成' }).click()
  await expect(preview).toHaveValue(/当前取帧：空闲\n最近取帧：失败/)
  await expect(copy).toBeEnabled()
  expect(samples).toBe(2)
})

test('without AbortSignal.any a timed out desktop sample still allows retry', async ({ page }) => {
  await mockApi(page)
  await page.addInitScript(() => { AbortSignal.any = undefined })
  await page.clock.install()
  let requests = 0
  await page.route('**/api/desktop/status', r => {
    if (++requests > 1) return r.fulfill({ json: selectedDesktop })
  })
  await page.goto('/#/logs')
  await page.getByRole('button', { name: '复制诊断信息' }).click()
  await expect.poll(() => requests).toBe(1)
  await page.clock.runFor(5100)
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('textbox')).toHaveValue(/桌面状态：待确认（获取失败）/)
  await dialog.getByRole('button', { name: '重新生成' }).click()
  await expect(dialog.getByRole('textbox')).toHaveValue(/预览窗口：已选定/)
  expect(requests).toBe(2)
})

test('a closed preview cannot complete or clear a newer desktop request', async ({ page }) => {
  await mockApi(page, { desktopStatus: selectedDesktop })
  await page.addInitScript(() => {
    const original = window.fetch
    window.samples = []
    window.fetch = (url, options) => {
      if (url !== '/api/desktop/status') return original(url, options)
      return new Promise(resolve => window.samples.push(result => resolve(Response.json({ ok: true, last_capture: { result } }))))
    }
  })
  await page.goto('/#/logs')
  const open = page.getByRole('button', { name: '复制诊断信息' })
  const dialog = page.getByRole('dialog')
  await open.click()
  await page.evaluate(() => window.samples[0]('ok'))
  await dialog.getByRole('button', { name: '重新生成' }).click()
  await page.keyboard.press('Escape')
  await open.click()
  await page.evaluate(() => window.samples[1]('ok'))
  await expect(page.getByRole('button', { name: '正在生成预览…' })).toBeDisabled()
  await expect(dialog).toHaveCount(0)
  await page.evaluate(() => window.samples[2]('failed'))
  await expect(dialog.getByRole('textbox')).toHaveValue(/最近取帧：失败/)
})

test('following logs tracks taller replacements at capacity and respects pausing and filtering', async ({ page }) => {
  await mockApi(page)
  let socket
  await page.routeWebSocket('**/ws', ws => { socket = ws })
  await page.goto('/#/logs')
  const box = page.getByRole('log')
  const follow = page.getByRole('checkbox', { name: '跟随最新' })
  const gap = () => box.evaluate(el => el.scrollHeight - el.clientHeight - el.scrollTop)
  await expect(page.locator('.log-status')).toContainText('正在跟随最新日志')
  const logs = Array.from({ length: 1000 }, (_, ts) => ({ ts, level: 'INFO', text: `行 ${ts}` }))
  socket.send(JSON.stringify({ type: 'snapshot', logs }))
  await expect(box.locator('.log-line')).toHaveCount(1000)
  await expect.poll(gap).toBeLessThan(2)
  const append = ts => socket.send(JSON.stringify({ type: 'log', ts, level: 'INFO', text: `行 ${ts}\n` + '详情\n'.repeat(12) }))
  append(1001)
  await expect(box.locator('.log-line').last()).toContainText('行 1001')
  await expect.poll(gap).toBeLessThan(2)
  await follow.uncheck()
  append(1002)
  await expect.poll(gap).toBeGreaterThan(30)
  await expect(follow).not.toBeChecked()
  await follow.check()
  await expect.poll(gap).toBeLessThan(2)
  await page.getByRole('searchbox').fill('行 100')
  await expect(box.locator('.log-line')).toHaveCount(3)
  await expect.poll(gap).toBeLessThan(2)
})
