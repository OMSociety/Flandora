import { test, expect } from '@playwright/test'
import { mockApi, statusFixture } from './fixtures.js'
import { diagnosticReport } from '../src/pages/diagnosticReport.js'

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
  expect(report.split('\n')).toEqual([
    'Flandora 诊断信息', '状态采样：已获取', '程序版本：待确认', '桥接：暂停状态待确认',
    '微信窗口：待确认', 'OneBot：已连接', '收件：待确认', '最近异常：警告（时间待确认）',
  ])
  expect(diagnosticReport(null, { stale: true }, [])).toContain('状态采样：获取失败')
  expect(diagnosticReport(null, { stale: false }, [])).toContain('状态采样：等待获取')
})

test('preview precedes local copy and excludes filtered log text and account details', async ({ page }) => {
  const requests = await mockApi(page)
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
  await open.click()
  const dialog = page.getByRole('dialog', { name: '诊断信息预览' })
  const preview = dialog.getByRole('textbox')
  const expected = [
    'Flandora 诊断信息', '状态采样：已获取', `程序版本：${statusFixture.version}`, '桥接：运行中',
    '微信窗口：已检测到', 'OneBot：已连接', '收件：已初始化', '最近异常：错误（2023-11-14 22:13:20 UTC）',
    '最近发送异常：发送确认：结果不确定，请核对会话，勿重复发送（2023-11-14 22:13:20 UTC）',
    '最近媒体降级：图片：图片配置未就绪（2023-11-14 22:13:19 UTC）',
  ].join('\n')
  await expect(preview).toHaveValue(expected)
  await expect(preview).not.toBeEditable()
  expect(await page.evaluate(() => window.copies)).toEqual([])
  await dialog.getByRole('button', { name: '复制到剪贴板' }).click()
  await expect(dialog.getByText('已复制诊断信息')).toBeVisible()
  expect(await page.evaluate(() => window.copies)).toEqual([expected])
  expect(requests.every(r => r.method === 'GET' && ['/api/auth', '/api/status'].includes(r.path))).toBe(true)
  await page.keyboard.press('Escape')
  await expect(open).toBeFocused()
})

test('a stale preview must be regenerated; failed copy leaves selectable text on a narrow dark screen', async ({ page }) => {
  await mockApi(page)
  await page.clock.install()
  await page.setViewportSize({ width: 320, height: 640 })
  await page.emulateMedia({ colorScheme: 'dark' })
  await page.routeWebSocket('**/ws', () => {})
  let failed = false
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
  failed = true
  await page.clock.runFor(5100)
  await expect(copy).toBeDisabled()
  await expect(preview).toHaveValue(before)
  await dialog.getByRole('button', { name: '重新生成' }).click()
  await expect(preview).toHaveValue([
    'Flandora 诊断信息', '状态采样：已过时', '程序版本：待确认', '桥接：待确认',
    '微信窗口：待确认', 'OneBot：待确认', '收件：待确认', '最近异常：暂无日志',
  ].join('\n'))
  await copy.click()
  await expect(dialog.getByRole('alert')).toContainText('复制失败')
  await expect(preview).toBeFocused()
  expect(await preview.evaluate(el => el.selectionStart === 0 && el.selectionEnd === el.value.length)).toBe(true)
  expect(await dialog.locator('.modal-body').evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
})
