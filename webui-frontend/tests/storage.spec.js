import { expect, test } from '@playwright/test'
import { configFixture, mockApi, storageFixture } from './fixtures.js'

const storage = '/#/config?section=storage'
const button = (scope, name) => scope.getByRole('button', { name, exact: true })
const chooseBackup = (page, text) => page.setInputFiles('.file-input', {
  name: 'backup.json', mimeType: 'application/json', buffer: Buffer.from(text),
})

test.beforeEach(async ({ page }) => {
  await page.routeWebSocket('**/ws', () => {})
})

test('archive deletion uses the confirmed integer and a danger button', async ({ page }) => {
  const requests = await mockApi(page)
  await page.goto(storage)
  const days = page.getByLabel('保留天数')
  const dialog = page.getByRole('dialog')
  const actions = () => requests.filter(r => r.path === '/api/storage/messages').map(r => r.body)
  await days.fill('1.5')
  await button(page, '清理旧记录').click()
  await expect(page.locator('.toast-item.error')).toContainText('整数')
  await expect(dialog).toHaveCount(0)
  expect(actions()).toEqual([])
  for (const count of [1, 3650]) {
    await days.fill(String(count))
    await button(page, '清理旧记录').click()
    await expect(button(dialog, '清理')).toHaveClass(/btn-danger/)
    await expect(button(page, '压缩数据库')).toBeDisabled()
    // 模拟确认期间表单值被重置；文案和请求仍须使用原值。
    await days.evaluate(input => {
      input.value = '42'
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await expect(dialog).toContainText(`${count} 天前`)
    await button(dialog, '清理').click()
    await expect(days).toBeEnabled()
    expect(actions().at(-1)).toEqual({ action: 'prune', days: count })
  }
  await button(page, '清空存档').click()
  await expect(button(dialog, '清空')).toHaveClass(/btn-danger/)
  await button(dialog, '取消').click()
  expect(actions()).toHaveLength(2)
})

test('a pending vacuum locks all storage operations without queuing deletes', async ({ page }) => {
  const requests = await mockApi(page)
  let release
  const wait = new Promise(resolve => { release = resolve })
  await page.route('**/api/storage/messages', async route => {
    await wait
    await route.fallback()
  })
  await page.goto(storage)
  await page.getByLabel('单份上限（MB）').fill('12')
  await button(page, '压缩数据库').click()
  try {
    await expect(page.getByText(/正在压缩数据库/)).toBeVisible()
    for (const label of ['清空存档', '清理旧记录', '重新统计', '立即轮转', '清理图片缓存', '清理解密缓存', '清理历史日志', '保存日志策略']) {
      await expect(button(page, label)).toBeDisabled()
    }
    await button(page, '清空存档').evaluate(el => el.click())
    await expect(page.getByRole('dialog')).toHaveCount(0)
  } finally {
    release()
  }
  await expect(button(page, '清空存档')).toBeEnabled()
  expect(requests.filter(r => r.path.startsWith('/api/storage/')).map(r => r.body)).toEqual([{ action: 'vacuum' }])
})

test('log policy requires integers and uses the saved snapshot without discarding other drafts', async ({ page }) => {
  await mockApi(page)
  let saved = null
  await page.route('**/api/config', route => {
    if (route.request().method() === 'PUT') {
      saved = route.request().postDataJSON()
      return route.fulfill({ json: { ok: true, restart_required: [], ignored_keys: [] } })
    }
    return route.fulfill({ json: { ...configFixture, ...(saved ? { log_max_mb: 13, log_backup_count: 2 } : {}) } })
  })
  await page.goto('/#/config')
  await page.getByLabel('Web 面板端口').fill('5001')
  const nav = page.getByRole('navigation', { name: '设置分区' })
  await nav.getByRole('button', { name: /存储/ }).click()
  const mb = page.getByLabel('单份上限（MB）')
  const count = page.getByLabel('历史日志保留份数')
  for (const [input, value, error] of [[mb, '2.5', '单份上限应为'], [count, '3.5', '保留份数应为']]) {
    await input.fill(value)
    await button(page, '保存日志策略').click()
    await expect(page.locator('.toast-item.error').filter({ hasText: error })).toBeVisible()
    expect(saved).toBeNull()
    await input.fill('3')
  }
  await button(page, '保存日志策略').click()
  await expect(mb).toHaveValue('13')
  await expect(count).toHaveValue('2')
  expect(saved).toEqual({ log_max_mb: 3, log_backup_count: 3 })
  await nav.getByRole('button', { name: /高级/ }).click()
  expect(JSON.parse(await page.getByLabel('原始 JSON 配置').inputValue())).toMatchObject({ log_max_mb: 13, log_backup_count: 2 })
  await nav.getByRole('button', { name: /安全与服务/ }).click()
  await expect(page.getByLabel('Web 面板端口')).toHaveValue('5001')
})

test('storage separates external caches, mappings, unavailable archives and recoverable updates', async ({ page }) => {
  await mockApi(page)
  await page.setViewportSize({ width: 375, height: 812 })
  let status = 'missing'
  let cleanable = 0
  await page.route('**/api/storage', route => route.fulfill({ json: {
    ...storageFixture, external_bytes: 96, wx_cache: { bytes: 64, files: 2, external: true },
    images: { bytes: 32, files: 1 }, messages: { rows: 0, bytes: 0, status },
    updates: { files: 3, bytes: 300, cleanable_files: cleanable, cleanable_bytes: cleanable * 80 },
  } }))
  await page.goto(storage)
  const overview = page.getByRole('region', { name: '存储占用' })
  await expect(overview).toContainText('外置缓存共 96 B')
  await expect(overview).toContainText('消息 ID 映射：35 条 · 20.0 KB')
  await expect(overview).toContainText('未创建')
  await expect(button(page, '清空更新暂存')).toBeDisabled()
  for (const [next, label] of [['uninitialized', '未初始化'], ['error', '读取失败'], ['ready', '暂无记录']]) {
    status = next
    await button(page, '重新统计').click()
    await expect(overview).toContainText(label)
    if (status !== 'ready') {
      await expect(overview).not.toContainText('暂无记录')
      await expect(button(page, '压缩数据库')).toBeDisabled()
    }
  }
  cleanable = 1
  await button(page, '重新统计').click()
  await expect(page.getByText(/可清理 1 个文件 · 80 B/)).toBeVisible()
  await button(page, '清空更新暂存').click()
  await expect(page.getByRole('dialog')).toContainText('保留回滚备份')
  await button(page.getByRole('dialog'), '取消').click()
  expect(await page.locator('.storage-section').evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
})

test('partial cleanup preserves counts and reports rebuild failure without a success notice', async ({ page }) => {
  const requests = await mockApi(page)
  await page.route('**/api/storage/clean', route => route.fulfill({ json: {
    ok: false, partial: true, removed_files: 1, freed_bytes: 5, failed_files: 1,
    redecrypt_error: '缓存重建失败', warning: '有 1 个文件未能删除；缓存重建失败',
  } }))
  await page.goto(storage)
  await button(page, '清理解密缓存').click()
  await button(page.getByRole('dialog'), '清理').click()
  await expect(page.locator('.clean-msg.warning')).toContainText('已删除 1 个文件，释放 5 B')
  await expect(page.locator('.toast-item.warning')).toContainText('有 1 个文件未能删除；缓存重建失败')
  await expect(page.locator('.toast-item.success')).toHaveCount(0)
  await expect.poll(() => requests.filter(r => r.path === '/api/storage').length).toBeGreaterThan(1)
})

test('restore rejects invalid backup shapes and displays the actual restore receipt', async ({ page }) => {
  const requests = await mockApi(page)
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  await page.goto('/#/config')
  const result = page.locator('.backup-msg')
  const dialog = page.getByRole('dialog', { name: '恢复配置' })
  for (const text of ['{"config":null}', '{', '{"config":[]}', '{"config":{}}']) {
    await chooseBackup(page, text)
    await expect(result).toContainText(text === '{' ? 'JSON 文件' : '非空对象')
    await expect(dialog).toHaveCount(0)
  }
  expect(errors).toEqual([])
  expect(requests.some(r => r.path === '/api/config/restore')).toBe(false)
  const restore = async config => {
    await chooseBackup(page, JSON.stringify({ config }))
    await button(dialog, '恢复').click()
  }
  await restore({ web_port: 5002 })
  await expect(result).toContainText('已恢复 1 项配置')
  await expect(page.getByText(/部分配置需要重启/)).toBeVisible()
  const receipt = { ok: true, restored: ['log_max_mb'], ignored_keys: ['unknown'], restart_required: [], backup_name: 'config.bak' }
  await page.route('**/api/config/restore', route => route.fulfill({ json: receipt }))
  await restore({ log_max_mb: 8, unknown: 3 })
  await expect(result).toContainText('已恢复 1 项配置，原配置已备份至 config.bak。 已忽略：unknown')
  await expect(page.getByText(/部分配置需要重启/)).toHaveCount(0)
  await page.route('**/api/config/restore', route => route.fulfill({ status: 400, json: {
    ok: false, error: '备份里没有可恢复的配置项', ignored_keys: ['unknown'],
  } }))
  await restore({ unknown: 3 })
  await expect(result).toContainText('备份里没有可恢复的配置项 已忽略：unknown')
  await page.route('**/api/config/restore', route => route.fulfill({ json: { ...receipt, backup_name: '' } }))
  await restore({ log_max_mb: 8 })
  await expect(result).toContainText('无法确认恢复和备份结果')
  await expect(result).not.toContainText('已备份至')
})

for (const candidate of ['current.exe', '']) {
  test(`an old autostart registration can be cancelled with ${candidate || 'no candidate'}`, async ({ page }) => {
    await mockApi(page)
    const posted = []
    await page.route('**/api/autostart', route => {
      if (route.request().method() === 'POST') posted.push(route.request().postDataJSON())
      const enabled = posted.length === 0
      return route.fulfill({ json: {
        ok: true, enabled, command: enabled ? 'old.exe' : '', candidate_command: candidate,
        matches: false, reason: candidate ? (enabled ? '登记与当前管理器不一致' : '') : '找不到管理器入口',
      } })
    })
    await page.goto('/#/config')
    const toggle = page.getByLabel('登录 Windows 后自动启动 Flandora')
    await expect(toggle).toBeChecked()
    await expect(page.getByText('已登记：old.exe')).toBeVisible()
    await expect(page.getByText(candidate ? '当前候选：current.exe' : /仍可取消旧登记/)).toBeVisible()
    await toggle.uncheck()
    await expect(page.getByText('已取消开机自启')).toBeVisible()
    if (candidate) await expect(toggle).toBeEnabled()
    else await expect(toggle).toBeDisabled()
    await expect(page.getByText('已登记：old.exe')).toHaveCount(0)
    expect(posted).toEqual([{ enabled: false }])
  })
}
