import { test, expect } from '@playwright/test'
import { mockApi } from './fixtures'

test('messages distinguish load failures from an empty list and allow retry', async ({ page }) => {
  await mockApi(page)
  let calls = 0
  await page.route('**/api/messages**', (route) => {
    calls++
    if (calls === 1) return route.fulfill({ status: 503, json: { error: '消息服务不可用' } })
    if (calls === 2) return route.fulfill({ json: { ok: false, error: '读取失败', messages: [] } })
    return route.fulfill({ json: { messages: [] } })
  })
  await page.goto('/#/messages')
  const feed = page.getByRole('region', { name: '消息列表' })
  const retry = feed.getByRole('button', { name: '重试' })
  await expect(feed.getByRole('alert')).toContainText('消息服务不可用')
  await expect(feed.getByText('还没有消息')).toHaveCount(0)
  await retry.click()
  await expect(feed.getByRole('alert')).toContainText('读取失败')
  await retry.click()
  await expect(feed.getByText('还没有消息')).toBeVisible()
  await expect(feed.getByRole('alert')).toHaveCount(0)
  expect(calls).toBe(3)
})

test('a filtered list with no matches does not imply a failed load or empty feed', async ({ page }) => {
  await mockApi(page)
  await page.goto('/#/messages')
  await expect(page.getByText('桥接连接测试', { exact: true })).toBeVisible()
  await page.getByLabel('搜索消息').fill('没有这个联系人')
  await expect(page.getByText('没有匹配的消息')).toBeVisible()
  await expect(page.getByText('还没有消息')).toHaveCount(0)
  await expect(page.getByRole('region', { name: '消息列表' }).getByRole('alert')).toHaveCount(0)
})
