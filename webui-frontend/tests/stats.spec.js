import { test, expect } from '@playwright/test'
import { mockApi } from './fixtures.js'

test.use({ timezoneId: 'Asia/Shanghai' })

test('hourly bars keep both totals and exact cross-day intervals', async ({ page }) => {
  await mockApi(page)
  await page.goto('/#/dashboard')
  const chart = page.locator('.chart-svg')
  await expect(chart.locator('.bar-in title').first()).toHaveText('12/15 12:30:01 – 12/15 13:30:01 · 接收 0')
  await expect(chart.locator('.bar-out title').last()).toHaveText('12/16 11:30:01 – 12/16 12:30:01 · 发送 9')
  await expect(chart.locator('.bar-in title').nth(11)).toContainText('12/15 23:30:01 – 12/16 00:30:01')
  await expect(chart.locator('.axis-label').filter({ hasText: '12:30:01' })).toHaveCount(1)
  for (const [direction, expected] of [['in', 168], ['out', 108]]) {
    const labels = await chart.locator(`.bar-${direction} title`).allTextContents()
    expect(labels).toHaveLength(24)
    expect(labels.reduce((sum, label) => sum + Number(label.split(' ').at(-1)), 0)).toBe(expected)
  }
})
