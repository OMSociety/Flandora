import { test, expect } from '@playwright/test'
import { configFixture, mockApi } from './fixtures.js'

for (const [id, heading] of [['nodes', '无法读取节点配置'], ['config', '无法读取配置']]) {
  test(`${id} blocks editing on an error envelope and retries with real data`, async ({ page }) => {
    const requests = await mockApi(page)
    await page.route('**/api/config', (route) => route.fulfill({ json: { ok: false, error: '读取异常' } }), { times: 1 })
    await page.goto(`/#/${id}`)
    await expect(page.getByRole('heading', { name: heading })).toBeVisible()
    await expect(page.locator('.settings-layout, .nodes-layout')).toHaveCount(0)
    await page.getByRole('button', { name: '重新读取' }).click()
    const field = id === 'nodes' ? '客户端附件目录' : 'Web 面板端口'
    await expect(page.getByLabel(field)).toHaveValue(id === 'nodes' ? configFixture.client_attachments : String(configFixture.web_port))
    expect(requests.filter((r) => r.method === 'PUT')).toEqual([])
  })
}

test('node status distinguishes missing data from stopped or zero connections', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/status', (route) => route.fulfill({ json: { ok: false } }))
  await page.goto('/#/nodes')
  const stats = page.locator('.account-stats')
  await expect(stats.locator('li').filter({ hasText: '桥接' })).toContainText('待确认')
  await expect(stats.locator('li').filter({ hasText: '在线连接' })).toContainText('待确认')
  await page.getByRole('tab', { name: /WS 服务端/ }).click()
  await expect(page.locator('.node-state')).toHaveText('待确认')
  await expect(page.locator('.node-conn')).toHaveText('—')
  await expect(page.locator('.dirty-flag')).toHaveCount(0)
})

test('discarding a new endpoint leaves no hidden draft and deleting the last warns about fallback', async ({ page }) => {
  const requests = await mockApi(page)
  await page.goto('/#/nodes')
  await page.getByRole('tab', { name: /HTTP 服务端/ }).click()
  await page.getByRole('button', { name: '新建HTTP 服务端' }).click()
  const dialog = page.getByRole('dialog', { name: '编辑 HTTP 服务' })
  await dialog.getByLabel('名称').fill('草稿')
  await dialog.getByRole('button', { name: '取消' }).click()
  await page.getByRole('button', { name: '放弃改动', exact: true }).click()
  await expect(page.locator('.node-empty')).toBeVisible()
  await expect(page.getByRole('button', { name: '保存', exact: true })).toBeDisabled()
  await page.getByRole('tab', { name: /WS 服务端/ }).click()
  await page.getByRole('button', { name: '删除 default' }).click()
  const remove = page.getByRole('dialog', { name: '删除这个入口' })
  await expect(remove).toContainText('按通用设置监听 ws://127.0.0.1:7999')
  await remove.getByRole('button', { name: '删除', exact: true }).click()
  await page.getByRole('button', { name: '转为独立入口' }).click()
  await page.getByRole('dialog', { name: '编辑 WebSocket 服务' }).getByRole('button', { name: '取消' }).click()
  await expect(page.getByText('通用设置生成的入口')).toBeVisible()
  expect(requests.filter((r) => r.method === 'PUT')).toEqual([])
})

test('a delayed save locks all settings sections and releases the draft on failure', async ({ page }) => {
  await mockApi(page)
  await page.goto('/#/config')
  const port = page.getByLabel('Web 面板端口')
  await port.fill('9500')
  let release
  const delayed = new Promise(resolve => { release = resolve })
  await page.route('**/api/config', async route => {
    await delayed
    await route.fulfill({ json: { ok: false, error: '保存异常' } })
  })
  const layout = page.locator('.settings-layout')
  await page.getByRole('button', { name: '保存监听' }).click()
  try {
    await expect(layout).toHaveJSProperty('inert', true)
    await expect(layout).toHaveAttribute('aria-busy', 'true')
  } finally { release() }
  await expect(layout).toHaveJSProperty('inert', false)
  await expect(port).toHaveValue('9500')
  await expect(page.locator('.settings-page')).toContainText('未保存：服务监听')
})

test('settings keep independent drafts and block writes from stale advanced JSON', async ({ page }) => {
  const requests = await mockApi(page)
  await page.goto('/#/config')
  const nav = page.getByRole('navigation', { name: '设置分区' })
  const port = page.getByLabel('Web 面板端口')
  await port.fill('9500')
  await nav.getByRole('button', { name: /存储/ }).click()
  await page.getByLabel('单份上限（MB）').fill('42')
  await nav.getByRole('button', { name: /高级/ }).click()
  const editor = page.getByLabel('原始 JSON 配置')
  const save = page.getByRole('button', { name: '应用并保存' })
  await expect(editor).toBeVisible()
  expect(JSON.parse(await editor.inputValue())).toMatchObject({ web_port: 4950, log_max_mb: 8 })
  await editor.fill('[]')
  await expect(save).toBeDisabled()
  const draft = '{"web_port":9300}'
  await editor.fill(draft)
  await expect(save).toBeEnabled()
  await nav.getByRole('button', { name: /安全与服务/ }).click()
  await page.getByRole('button', { name: '保存监听' }).click()
  await expect(page.locator('.settings-page .banner').first()).toContainText('未保存：日志策略、高级 JSON')
  await nav.getByRole('button', { name: /高级/ }).click()
  await expect(editor).toHaveValue(draft)
  await expect(save).toBeDisabled()
  await page.getByRole('button', { name: '放弃编辑并刷新' }).click()
  await page.getByRole('dialog', { name: '放弃 JSON 编辑' }).getByRole('button', { name: '放弃编辑' }).click()
  await expect(editor).toHaveValue(/"web_port": 9500/)
  await page.getByRole('button', { name: /消息记录/ }).click()
  await page.getByRole('button', { name: '留在本页' }).click()
  await nav.getByRole('button', { name: /存储/ }).click()
  await expect(page.getByLabel('单份上限（MB）')).toHaveValue('42')
  expect(requests.filter((r) => r.method === 'PUT').map((r) => r.body)).toEqual([{ web_port: 9500, web_bind_host: '127.0.0.1' }])
})
