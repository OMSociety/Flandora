import { test, expect } from '@playwright/test'
import { mockApi } from './fixtures'

test('debug writes require one confirmation and double clicks submit once', async ({ page }) => {
  const requests = await mockApi(page)
  await page.goto('/#/dev')

  await expect(page.getByRole('button', { name: '执行' })).toBeVisible()
  await page.getByLabel('动作', { exact: true }).selectOption('send_msg')
  await expect(page.getByText('发送一条消息')).toBeVisible()

  const execute = page.getByRole('button', { name: '执行', exact: true })
  await execute.click()
  await expect(page.getByText('请填写必填参数 message_type')).toBeVisible()
  await page.locator('#param-message_type').fill('group')
  await execute.click()
  const dialog = page.getByRole('dialog', { name: '确认执行动作' })
  await expect(dialog).toContainText('send_msg')
  await expect(dialog).toContainText('group')
  await dialog.getByRole('button', { name: '取消' }).click()
  expect(requests.filter((r) => r.path === '/api/debug/invoke')).toHaveLength(0)
  await execute.click()
  await dialog.getByRole('button', { name: '确认执行' }).evaluate((button) => { button.click(); button.click() })
  await expect(page.getByText('成功 · 12 ms')).toBeVisible()
  await expect(page.locator('pre.code-block').first()).toContainText('"message_id": 41')

  expect(requests.filter((r) => r.path === '/api/debug/invoke')).toEqual([
    { method: 'POST', path: '/api/debug/invoke', body: { action: 'send_msg', params: { message_type: 'group' } } },
  ])
})

test('only explicitly read-only actions bypass confirmation, and a category change clears the previous target', async ({ page }) => {
  const requests = await mockApi(page)
  await page.route('**/api/debug/actions', (route) => route.fulfill({ json: {
    categories: ['信息', '消息'],
    actions: [
      { name: 'get_status', summary: '查询状态', category: '信息', readOnly: true, implemented: true, params: [] },
      { name: 'get_contact_id', summary: '分配并记录 ID', category: '信息', implemented: true, params: [] },
    ],
  } }))
  await page.goto('/#/dev')
  const action = page.getByLabel('动作', { exact: true })
  await action.selectOption('get_status')
  await page.getByRole('button', { name: '只读查询' }).click()
  await expect(page.getByText('成功 · 12 ms')).toBeVisible()
  await action.selectOption('get_contact_id')
  await page.getByRole('button', { name: '执行', exact: true }).click()
  await expect(page.getByRole('dialog')).toContainText('get_contact_id')
  await page.getByRole('button', { name: '取消' }).click()
  await page.locator('#debug-category').selectOption('消息')
  await expect(action).toHaveValue('')
  await expect(page.getByRole('button', { name: '执行', exact: true })).toBeDisabled()
  expect(requests.filter((r) => r.path === '/api/debug/invoke').map((r) => r.body.action)).toEqual(['get_status'])
})

test('send shortcut previews the recipient and text, and an unknown result preserves the draft', async ({ page }) => {
  await mockApi(page)
  const sends = []
  await page.route('**/api/send', (route) => {
    sends.push(route.request().postDataJSON())
    return route.abort()
  })
  await page.goto('/#/dev?tab=send')
  await expect(page.locator('.compose-card')).toContainText('桥接运行中 · 微信窗口已检测到')
  await expect(page.getByText('发送通道已就绪')).toHaveCount(0)
  await page.locator('#test-contact').fill(' 文件传输助手 ')
  const draft = page.locator('#test-message')
  await draft.fill('核对文本')
  await draft.press('Control+Enter')
  const dialog = page.getByRole('dialog', { name: '发送到微信？' })
  await expect(dialog).toContainText('文件传输助手')
  await expect(dialog).toContainText('核对文本')
  await dialog.getByRole('button', { name: '取消' }).click()
  expect(sends).toHaveLength(0)
  await page.getByRole('button', { name: '发送测试消息' }).click()
  await dialog.getByRole('button', { name: '确认发送' }).evaluate((button) => { button.click(); button.click() })
  await expect(page.locator('.compose-card [role=alert]')).toContainText('避免重复发送')
  await expect(draft).toHaveValue('核对文本')
  expect(sends).toEqual([{ contact: '文件传输助手', text: '核对文本' }])
})

test('unknown bridge status prevents a send from either the button or shortcut', async ({ page }) => {
  const requests = await mockApi(page)
  await page.route('**/api/status', (route) => route.fulfill({ status: 503, json: { ok: false } }))
  await page.goto('/#/dev?tab=send')
  await page.locator('#test-contact').fill('文件传输助手')
  await expect(page.locator('.compose-card')).toContainText('暂时无法确认桥接状态')
  await expect(page.getByRole('button', { name: '发送测试消息' })).toBeDisabled()
  await page.locator('#test-message').press('Control+Enter')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  expect(requests.filter((r) => r.path === '/api/send')).toHaveLength(0)
})

test('debug page shows unimplemented actions with their reason', async ({ page }) => {
  await mockApi(page)
  await page.goto('/#/dev')

  await page.getByLabel('动作', { exact: true }).selectOption('set_group_kick')
  await expect(page.getByText('微信 PC 客户端不提供对应接口')).toBeVisible()
  await expect(page.getByRole('button', { name: '执行', exact: true })).toBeDisabled()
})

test('message builder renders CQ preview', async ({ page }) => {
  await mockApi(page)
  await page.goto('/#/dev')

  await page.locator('.builder-row input').first().fill('你好，[世界]')
  await expect(page.getByLabel('CQ 码预览')).toHaveValue('你好，&#91;世界&#93;')
})

test('message builder maps a face row to the expression id', async ({ page }) => {
  await mockApi(page)
  await page.goto('/#/dev')

  await page.getByRole('button', { name: 'face', exact: true }).click()
  await page.locator('.builder-row input').first().fill('你好')
  await page.locator('.builder-row input').nth(1).fill('14')

  // face 段的规范字段是 id，不是 file：填 14 就该产出 [CQ:face,id=14]
  await expect(page.getByLabel('CQ 码预览')).toHaveValue('你好[CQ:face,id=14]')
  await expect(page.locator('.builder-row input').nth(1)).toHaveAttribute('placeholder', 'QQ 表情编号（如 14）')
})

test('events panel reports a failed load instead of showing an empty state', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/debug/events**', (route) =>
    route.fulfill({ status: 500, contentType: 'application/json', body: JSON.stringify({ ok: false, error: '存档打不开' }) }),
  )
  await page.goto('/#/dev')

  await expect(page.getByText('存档打不开')).toBeVisible()
  await expect(page.getByRole('button', { name: '重试' })).toBeVisible()
  await expect(page.getByText('还没有推送过消息')).toHaveCount(0)
})

test('debug panel tabs move with the arrow keys', async ({ page }) => {
  await mockApi(page)
  const errors = []
  page.on('pageerror', (e) => errors.push(e.message))
  await page.goto('/#/dev')
  await page.getByRole('tab', { name: '动作调试' }).focus()
  await page.keyboard.press('ArrowRight')
  await expect(page.getByRole('tab', { name: '发送测试' })).toHaveAttribute('aria-selected', 'true')
  // 末尾再按右键回到第一个，形成循环
  await page.keyboard.press('ArrowRight')
  await expect(page.getByRole('tab', { name: '动作调试' })).toHaveAttribute('aria-selected', 'true')
  await page.keyboard.press('ArrowLeft')
  await expect(page.getByRole('tab', { name: '发送测试' })).toHaveAttribute('aria-selected', 'true')
  expect(errors).toEqual([])
})

test('debug panel switches tabs and keeps the tab in the address', async ({ page }) => {
  await mockApi(page)
  await page.goto('/#/dev')

  await expect(page.getByRole('tab', { name: '动作调试' })).toHaveAttribute('aria-selected', 'true')
  await expect(page.getByRole('button', { name: '执行' })).toBeVisible()
  await expect(page.getByRole('button', { name: '发送测试消息', exact: true })).toHaveCount(0)

  await page.getByRole('tab', { name: '发送测试' }).click()
  await expect(page).toHaveURL(/#\/dev\?tab=send$/)
  await expect(page.getByRole('button', { name: '发送测试消息', exact: true })).toBeVisible()
  await page.reload()
  await expect(page.getByRole('tab', { name: '发送测试' })).toHaveAttribute('aria-selected', 'true')
})
