import { test, expect } from '@playwright/test'
import { readFileSync } from 'node:fs'
import { mockApi } from './fixtures.js'

const source = readFileSync(new URL('../../CHANGELOG.md', import.meta.url), 'utf8')
const versions = [...source.matchAll(/^## \[([\d.]+)\]/gm)].map(match => match[1])
const current = versions[0]
const endpoint = '**/api/update/notes'

test('升级展示未读版本，关闭后仅从关于打开完整历史', async ({ page }) => {
  await mockApi(page, { status: { version: current } })
  let since = versions[2]
  const reads = []
  await page.route(endpoint, route => {
    if (route.request().method() === 'POST') {
      reads.push(route.request().postDataJSON())
      since = null
    }
    return route.fulfill({ json: { ok: true, current, since, waiting: false } })
  })
  await page.goto('/#/config?section=about')
  const dialog = page.getByRole('dialog')
  await expect(dialog).toHaveAccessibleName(`Flandora ${current} 更新内容`)
  await expect(dialog.locator('article h3')).toHaveText(versions.slice(0, 2))
  await expect(dialog).not.toContainText('###')
  await dialog.getByText('知道了').click()
  await expect.poll(() => reads).toEqual([{ version: current }])
  await page.reload()
  const button = page.getByRole('button', { name: '更新日志', exact: true })
  await button.click()
  await expect(dialog.locator('article h3')).toHaveText(versions)
  await page.keyboard.press('Escape')
  await expect(button).toBeFocused()
  expect(reads).toHaveLength(1)
})

test('等待安装成功和向导退出，窄屏可浏览历史并提示保存失败', async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 640 })
  await mockApi(page, { status: { version: current } })
  let checks = 0
  await page.route(endpoint, route => {
    if (route.request().method() === 'POST') return route.fulfill({ status: 409, json: { ok: false } })
    const waiting = ++checks === 1
    return route.fulfill({ json: { ok: true, current, waiting, since: waiting ? null : versions[1] } })
  })
  await page.goto('/#/wizard')
  await expect.poll(() => checks).toBe(2)
  const dialog = page.getByRole('dialog')
  await expect(dialog).toHaveCount(0)
  await page.goto('/#/dashboard')
  await expect(dialog.locator('article')).toHaveCount(1)
  await dialog.getByText('查看完整更新日志').click()
  await expect(dialog.locator('article h3')).toHaveText(versions)
  expect(await dialog.locator('.modal-body').evaluate(el => el.scrollHeight > el.clientHeight && el.scrollWidth === el.clientWidth)).toBe(true)
  await dialog.getByLabel('关闭对话框').click()
  await expect(page.getByText(/未能保存已读版本/)).toBeVisible()
})
