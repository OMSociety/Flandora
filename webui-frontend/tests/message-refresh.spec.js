import { test, expect } from '@playwright/test'
import { mockApi } from './fixtures'

const message = (ts, text, sender = '甲') => ({ type: 'msg', ts, dir: 'in', kind: 'group', contact: '测试群', sender, text })
const first = message(1, '第一条')
const second = message(2, '第二条')
const texts = page => page.locator('.message-body p')

async function openFeed(page) {
  await mockApi(page)
  const sockets = []
  await page.routeWebSocket('**/ws', ws => { sockets.push(ws) })
  let calls = 0
  const pending = []
  await page.route('**/api/messages**', route => {
    calls++
    if (calls === 1) return route.fulfill({ json: { messages: [first] } })
    if (calls === 2) return route.fulfill({ status: 503, json: { error: '暂不可用' } })
    pending.push(route)
  })
  await page.goto('/#/messages')
  await expect(texts(page)).toHaveText(['第一条'])
  await expect.poll(() => sockets.length).toBe(1)
  await page.goto('/#/dev')
  await expect(page.getByRole('tablist')).toBeVisible()
  await page.goto('/#/messages')
  const feed = page.getByRole('region', { name: '消息列表' })
  await expect(feed.getByRole('alert')).toContainText('暂不可用')
  await expect(texts(page)).toHaveText(['第一条'])
  await feed.getByRole('button', { name: '重试' }).click()
  await expect.poll(() => pending.length).toBe(1)
  return { sockets, pending, feed }
}

test('initial loading preserves a newer live row and keeps overlapping rows in snapshot order', async ({ page }) => {
  await mockApi(page)
  let socket, pending
  await page.routeWebSocket('**/ws', ws => { socket = ws })
  await page.route('**/api/messages**', route => { pending = route })
  await page.goto('/#/messages')
  await expect.poll(() => Boolean(socket && pending)).toBe(true)
  socket.send(JSON.stringify(second))
  socket.send(JSON.stringify(message(4, '第四条')))
  await expect(texts(page)).toHaveText(['第四条', '第二条'])
  await pending.fulfill({ json: { messages: [message(3, '第三条'), second, first] } })
  await expect(texts(page)).toHaveText(['第四条', '第三条', '第二条', '第一条'])
})

test('retry refreshes a cached list while the live connection is down', async ({ page }) => {
  const { sockets, pending } = await openFeed(page)
  await sockets[0].close()
  await expect(page.locator('.live-label')).toContainText('正在重连')
  await pending[0].fulfill({ json: { messages: [second, first] } })
  await expect(texts(page)).toHaveText(['第二条', '第一条'])
})

test('a successful empty retry removes stale records', async ({ page }) => {
  const { pending } = await openFeed(page)
  await pending[0].fulfill({ json: { messages: [] } })
  await expect(page.getByText('暂无消息')).toBeVisible()
  await expect(texts(page)).toHaveCount(0)
})

test('retry merges live arrivals once and distinguishes senders of identical group text', async ({ page }) => {
  const { sockets, pending } = await openFeed(page)
  const a = message(3, '同文')
  const b = message(3, '同文', '乙')
  sockets[0].send(JSON.stringify(a))
  sockets[0].send(JSON.stringify(b))
  await expect(page.locator('.message-meta .sender')).toHaveText(['乙', '甲', '甲'])
  await pending[0].fulfill({ json: { messages: [a, second, first] } })
  await expect(texts(page)).toHaveText(['同文', '同文', '第二条', '第一条'])
  await expect(page.locator('.message-meta .sender')).toHaveText(['乙', '甲', '甲', '甲'])
})

test('a reconnect snapshot supersedes a pending retry, even when empty', async ({ page }) => {
  const { sockets, pending, feed } = await openFeed(page)
  await sockets[0].close()
  await expect.poll(() => sockets.length).toBe(2)
  sockets[1].send(JSON.stringify({ type: 'snapshot', messages: [] }))
  await expect(texts(page)).toHaveCount(0)
  await pending[0].fulfill({ json: { messages: [first] } })
  await expect(feed.getByText('暂无消息')).toBeVisible()
  sockets[1].send(JSON.stringify(second))
  await expect(texts(page)).toHaveText(['第二条'])
})

test('clearing the list invalidates an in-flight response', async ({ page }) => {
  const { pending, feed } = await openFeed(page)
  await page.getByRole('button', { name: '清空当前列表' }).click()
  await page.getByRole('button', { name: '确认清空列表，保留存档' }).click()
  await pending[0].fulfill({ json: { messages: [second, first] } })
  await expect(feed.getByText('暂无消息')).toBeVisible()
  await expect(texts(page)).toHaveCount(0)
})

test('a later page load wins over an older pending retry', async ({ page }) => {
  const { pending } = await openFeed(page)
  await page.goto('/#/dev')
  await expect(page.getByRole('tablist')).toBeVisible()
  await page.goto('/#/messages')
  await expect.poll(() => pending.length).toBe(2)
  await pending[1].fulfill({ json: { messages: [second, first] } })
  await expect(texts(page)).toHaveText(['第二条', '第一条'])
  const settled = page.waitForEvent('requestfinished', request => request === pending[0].request())
  await pending[0].fulfill({ json: { messages: [] } })
  await settled
  await expect(texts(page)).toHaveText(['第二条', '第一条'])
})

test('unknown debug tabs use the first tab and correct the address without mounting both panels', async ({ page }) => {
  const requests = await mockApi(page)
  await page.goto('/#/dev?tab=unknown')
  await expect(page.getByRole('tabpanel', { name: '动作调试' })).toBeVisible()
  await expect(page).toHaveURL(/#\/dev\?tab=debug$/)
  expect(requests.some(r => r.path === '/api/contacts')).toBe(false)
  await page.goto('/#/dev?tab=send')
  await expect(page.getByRole('tabpanel', { name: '发送测试' })).toBeVisible()
  await page.locator('#test-contact').fill('临时草稿')
  await page.goto('/#/dev?tab=bad')
  await expect(page).toHaveURL(/#\/dev\?tab=debug$/)
  await expect(page.getByRole('tabpanel', { name: '动作调试' })).toBeVisible()
  await page.getByRole('tab', { name: '发送测试' }).click()
  await expect(page.locator('#test-contact')).toHaveValue('临时草稿')
})

test('message input shows a quoted CQ string and rejects malformed arrays before confirmation', async ({ page }) => {
  const requests = await mockApi(page)
  await page.route('**/api/debug/actions', route => route.fulfill({ json: {
    categories: ['消息'], actions: [{ name: 'example', category: '消息', implemented: true, readOnly: false,
      summary: '测试动作', params: [{ name: 'message', type: 'message', required: true }] }],
  } }))
  await page.goto('/#/dev')
  await page.locator('#debug-action').selectOption('example')
  const input = page.locator('#param-message')
  await expect(input).toHaveAccessibleDescription(/"你好\[CQ:face,id=14\]"/)
  await page.setViewportSize({ width: 375, height: 812 })
  const hint = page.locator('#message-hint-message')
  await expect(hint).toBeVisible()
  expect(await hint.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
  const execute = page.getByRole('button', { name: '执行', exact: true })
  await input.fill('[{"type":')
  await execute.click()
  await expect(page.getByText(/JSON 格式无效/)).toBeVisible()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await input.fill('"你好[CQ:face,id=14]"')
  await execute.click()
  await expect(page.getByRole('dialog')).toContainText('你好[CQ:face,id=14]')
  expect(requests.some(r => r.path === '/api/debug/invoke')).toBe(false)
})

test('contact options display the supplied group, private and unknown labels for numeric identifiers', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/contacts', route => route.fulfill({ json: { contacts: [
    { id: '1', name: '历史群', kind: 'group' },
    { id: '2', name: '名册好友', kind: 'private' },
    { id: '3', name: '未分类', kind: 'unknown' },
  ] } }))
  await page.goto('/#/dev?tab=send')
  const options = page.locator('#contact-list option')
  await expect(options).toHaveCount(3)
  expect(await options.evaluateAll(rows => rows.map(row => row.label))).toEqual(['历史群 · 群聊', '名册好友 · 私聊', '未分类 · 未知'])
})
