import { expect, test } from '@playwright/test'
import { configFixture, mockApi, statusFixture, storageFixture } from './fixtures.js'

const foreground = page => page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
const messages = page => page.getByRole('button', { name: /消息记录/ })
const section = (page, name) => page.locator('.settings-nav').getByRole('button', { name }).click()
const leave = page => page.getByRole('dialog', { name: '离开当前页面？' })

async function mockEditor(page) {
  const config = structuredClone(configFixture)
  const status = structuredClone(statusFixture)
  Object.assign(status.ob.nodes[0], { target: '127.0.0.1:7999/', enabled: true })
  const api = { config, live: status.ob.nodes[0], revision: '"one"', writes: [] }
  await mockApi(page, { status })
  await page.route('**/api/config', async route => {
    const req = route.request()
    if (req.method() === 'PUT') {
      const match = req.headers()['if-match']
      const body = req.postDataJSON()
      api.writes.push({ match, body })
      await api.hold
      if (api.fail) return route.fulfill({ status: 503, json: { ok: false, error: '写入异常' } })
      if ((body.ob_networks || match) && match !== api.revision) {
        return route.fulfill({ status: 412, json: { ok: false, error: '配置已有更新' } })
      }
      Object.assign(config, body, api.normalized)
      api.revision = `"saved-${api.writes.length}"`
      return route.fulfill({ headers: { ETag: api.revision }, json: { ok: true } })
    }
    await api.holdRead
    if (api.failRead) return route.fulfill({ status: 503, json: { ok: false, error: '读取异常' } })
    return route.fulfill({ headers: api.revision ? { ETag: api.revision } : {}, json: config })
  })
  return api
}

test('foreground refresh pairs live connections only with the matching target and enabled flag', async ({ page }) => {
  const api = await mockEditor(page)
  await page.goto('/#/nodes')
  await page.getByRole('tab', { name: /WS 服务端/ }).click()
  const row = page.locator('.node-row')
  await expect(row).toContainText('1 个连接')
  Object.assign(api.live, { target: '127.0.0.1:8001/', connections: 3 })
  await foreground(page)
  await expect(row).toContainText('待确认')
  await expect(row.locator('.node-conn')).toHaveText('—')
  api.config.ob_networks[0].port = 8001
  api.revision = '"two"'
  await foreground(page)
  await expect(row).toContainText('127.0.0.1:8001/')
  await expect(row).toContainText('3 个连接')
  api.live.enabled = false
  await foreground(page)
  await expect(row).toContainText('待确认')
  await expect(row.locator('.node-conn')).toHaveText('—')
  await page.locator('#attach-dir').fill('D:/draft')
  await page.locator('.save-btn').click()
  await expect.poll(() => api.writes.length).toBe(1)
  expect(api.writes[0].match).toBe('"two"')
  expect(api.writes[0].body.ob_networks[0].port).toBe(8001)
})

for (const via of ['foreground', '412']) {
  test(`node ${via} conflict keeps a comparable draft and requires explicit discard`, async ({ page }) => {
    const api = await mockEditor(page)
    await page.goto('/#/nodes')
    await page.locator('#attach-dir').fill('D:/draft')
    api.config.ob_networks[0].port = 8001
    api.revision = '"two"'
    if (via === 'foreground') await foreground(page)
    else await page.locator('.save-btn').click()
    const conflict = page.getByRole('alert').filter({ hasText: '配置已在其他位置修改' })
    await expect(conflict).toBeVisible()
    await expect(page.locator('#attach-dir')).toHaveValue('D:/draft')
    await expect(page.locator('.save-btn')).toBeDisabled()
    await conflict.getByText('比较配置').click()
    await expect(conflict).toContainText('127.0.0.1:7999/')
    await expect(conflict).toContainText('127.0.0.1:8001/')
    await expect(conflict).toContainText('D:/draft')
    await conflict.getByRole('button', { name: '重新读取' }).click()
    await page.getByRole('button', { name: '取消' }).click()
    await expect(page.locator('#attach-dir')).toHaveValue('D:/draft')
    await conflict.getByRole('button', { name: '重新读取' }).click()
    await page.getByRole('button', { name: '放弃草稿并读取' }).click()
    await expect(page.locator('#attach-dir')).toHaveValue(configFixture.client_attachments)
    await page.getByRole('tab', { name: /WS 服务端/ }).click()
    await expect(page.locator('.node-row')).toContainText('127.0.0.1:8001/')
    expect(api.writes.map(w => w.match)).toEqual(via === 'foreground' ? [] : ['"one"'])
    expect(api.config.ob_networks[0].port).toBe(8001)
  })
}

test('missing config revision blocks whole-page node writes until a fresh read', async ({ page }) => {
  const api = await mockEditor(page)
  api.revision = null
  await page.goto('/#/nodes')
  await expect(page.getByRole('alert')).toContainText('修订号')
  api.revision = '"two"'
  await page.getByRole('button', { name: '重新读取' }).click()
  await expect(page.locator('#attach-dir')).toBeEditable()
  expect(api.writes).toEqual([])
})

for (const view of ['config?section=storage', 'nodes']) {
  for (const fail of [false, true]) {
    test(`${view} navigation waits for ${fail ? 'failed' : 'successful'} save before deciding`, async ({ page }) => {
      const api = await mockEditor(page)
      const nodes = view === 'nodes'
      await page.goto(`/#/${view}`)
      const field = page.locator(nodes ? '#attach-dir' : '#log-max-mb')
      const value = nodes ? 'D:/draft' : '19'
      await field.fill(value)
      api.fail = fail
      let release
      api.hold = new Promise(resolve => { release = resolve })
      await page.getByRole('button', { name: nodes ? '保存' : '保存日志策略', exact: true }).click()
      await expect.poll(() => api.writes.length).toBe(1)
      try {
        if (nodes) await page.evaluate(() => { location.hash = '/messages' })
        else await messages(page).click()
        await expect(page.getByRole('status').filter({ hasText: '等待保存结果' })).toBeVisible()
        await expect(leave(page)).toHaveCount(0)
        await expect(field).toHaveValue(value)
      } finally { release() }
      if (fail) {
        await expect(page.getByText(/保存失败：写入异常/)).toBeVisible()
        await expect(page).toHaveURL(url => url.hash === `#/${view}`)
        await expect(field).toBeEditable()
        await expect(field).toHaveValue(value)
        await expect(leave(page)).toHaveCount(0)
      } else {
        await expect(page.locator('h1')).toHaveText('消息记录')
        await expect(leave(page)).toHaveCount(0)
      }
    })
  }
}

test('verified log values refresh storage and JSON without swallowing the unsaved listener', async ({ page }) => {
  const api = await mockEditor(page)
  api.normalized = { log_max_mb: 18, log_backup_count: 4 }
  await page.route('**/api/storage', route => route.fulfill({ json: {
    ...storageFixture, logs: { ...storageFixture.logs, max_mb: api.config.log_max_mb, backup_count: api.config.log_backup_count },
  } }))
  await page.goto('/#/config')
  await page.getByLabel('Web 面板端口').fill('9500')
  await section(page, /存储/)
  await page.locator('#log-max-mb').fill('19')
  let release
  api.holdRead = new Promise(resolve => { release = resolve })
  await page.getByRole('button', { name: '保存日志策略' }).click()
  try {
    await expect(page.getByText('配置已保存', { exact: true })).toBeVisible()
    await messages(page).click()
    await expect(page.getByRole('status').filter({ hasText: '等待保存结果' })).toBeVisible()
    await expect(leave(page)).toHaveCount(0)
  } finally { release() }
  await expect(leave(page)).toBeVisible()
  await leave(page).getByRole('button', { name: '留在本页' }).click()
  await expect(page.locator('.settings-page .banner').first()).toContainText('未保存：服务监听。')
  await expect(page.locator('#log-max-mb')).toHaveValue('18')
  await expect(page.locator('#log-backup-count')).toHaveValue('4')
  await expect(page.getByText(/上限 18 MB × 4/)).toBeVisible()
  await section(page, /高级/)
  expect(JSON.parse(await page.getByLabel('原始 JSON 配置').inputValue())).toMatchObject({ ...api.normalized, web_port: 4950 })
  await section(page, /安全与服务/)
  await expect(page.getByLabel('Web 面板端口')).toHaveValue('9500')
})

test('readback failure cancels queued navigation; retry verifies values without a second PUT', async ({ page }) => {
  const api = await mockEditor(page)
  await page.goto('/#/config?section=storage')
  await page.locator('#log-max-mb').fill('19')
  api.normalized = { log_max_mb: 18 }
  api.failRead = true
  let release
  api.holdRead = new Promise(resolve => { release = resolve })
  await page.getByRole('button', { name: '保存日志策略' }).click()
  try {
    await expect(page.getByText('正在核对已保存的配置…')).toBeVisible()
    await page.evaluate(() => { location.hash = '/nodes' })
    await expect(page.getByRole('status').filter({ hasText: '等待保存结果' })).toBeVisible()
    await messages(page).click()
  } finally { release() }
  await expect(page.locator('.load-error')).toContainText('读取异常')
  await expect(page).toHaveURL(/#\/config\?section=storage$/)
  await expect(page.locator('.settings-layout')).toHaveJSProperty('inert', true)
  await expect(leave(page)).toHaveCount(0)
  api.failRead = false
  await page.getByRole('button', { name: '重新读取' }).click()
  await expect(page.locator('#log-max-mb')).toHaveValue('18')
  await expect(page.locator('#log-max-mb')).toBeEditable()
  expect(api.writes).toHaveLength(1)
})

test('cancel keeps the complete accepted hash for sidebar and history navigation', async ({ page }) => {
  await mockApi(page)
  await page.goto('/#/messages')
  await page.getByRole('button', { name: /系统设置/ }).click()
  await section(page, /存储/)
  await page.locator('#log-max-mb').fill('19')
  await messages(page).click()
  await leave(page).getByRole('button', { name: '留在本页' }).click()
  await expect(page).toHaveURL(/#\/config\?section=storage$/)
  await page.goBack()
  await leave(page).getByRole('button', { name: '留在本页' }).click()
  await expect(page).toHaveURL(/#\/config\?section=storage$/)
  await expect(page.locator('#log-max-mb')).toHaveValue('19')
  await page.evaluate(() => { location.hash = '/config?section=advanced&view=full' })
  await expect(page.getByLabel('原始 JSON 配置')).toBeVisible()
  await page.evaluate(() => { location.hash = '/messages?section=access' })
  await leave(page).getByRole('button', { name: '留在本页' }).click()
  await expect(page).toHaveURL(/#\/config\?section=advanced&view=full$/)
  await expect(page.getByLabel('原始 JSON 配置')).toBeVisible()
})

test('narrow settings navigation keeps four 44px targets and horizontal scrolling', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 })
  await mockApi(page)
  await page.goto('/#/config?section=storage')
  const nav = page.locator('.settings-nav')
  await expect(nav.locator('button')).toHaveCount(4)
  const heights = await nav.locator('button').evaluateAll(items => items.map(el => el.getBoundingClientRect().height))
  expect(Math.min(...heights)).toBeGreaterThanOrEqual(44)
  await page.setViewportSize({ width: 320, height: 800 })
  await expect(nav).toHaveCSS('overflow-x', 'auto')
  await section(page, /关于/)
  await expect(page).toHaveURL(/#\/config\?section=about$/)
})
