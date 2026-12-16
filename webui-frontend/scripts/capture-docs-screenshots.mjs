import { readFile } from 'node:fs/promises'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { chromium } from '@playwright/test'
import { createServer } from 'vite'

import { mockApi, selectedDesktop, statusFixture } from '../tests/fixtures.js'

const frontendDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const outputDir = path.resolve(frontendDir, '../docs/shots')

const versionSource = await readFile(path.join(frontendDir, '../flandora/__init__.py'), 'utf8')
const version = versionSource.match(/^__version__\s*=\s*["']([^"']+)["']/m)?.[1]
if (!version) throw new Error('无法从 flandora/__init__.py 读取版本号')

const status = {
  ...statusFixture,
  version,
  web_port: 4950,
}

const desktopStatus = {
  ...selectedDesktop,
  wxid: status.self.wxid,
  width: 1080,
  height: 720,
  window_id: 'wx-demo',
}

const shots = [
  {
    name: 'dashboard.png',
    hash: '#/dashboard',
    viewport: { width: 1440, height: 1000 },
    ready: async (page) => {
      await page.getByText('已检测到发送窗口，发送结果以收发记录为准。', { exact: true }).waitFor()
      await page.waitForFunction(() => {
        const values = [...document.querySelectorAll('.status-tile strong')].map((el) => el.textContent.trim())
        return values.join('|') === '已登录|已初始化|1 个连接|已检测到'
      })
      await waitForMetrics(page)
    },
  },
  {
    name: 'messages.png',
    hash: '#/messages',
    viewport: { width: 1440, height: 1000 },
    ready: async (page) => {
      await page.getByText('今晚的讨论还是八点开始，记得带上上次的笔记。', { exact: true }).waitFor()
      await page.getByText('实时更新', { exact: true }).waitFor()
    },
  },
  {
    name: 'nodes.png',
    hash: '#/nodes',
    viewport: { width: 1440, height: 1000 },
    ready: async (page) => {
      await page.getByRole('heading', { name: '本机账号' }).waitFor()
      await page.getByRole('heading', { name: 'OneBot 协议端点' }).waitFor()
      await page.getByText('wxid_flandrescarlet', { exact: false }).waitFor()
      const tab = page.getByRole('tab', { name: /WS 服务端/ })
      await tab.click()
      await page.getByRole('button', { name: '编辑 default' }).waitFor()
      await page.locator('[role="tab"][aria-selected="true"]').filter({ hasText: 'WS 服务端' }).waitFor()
    },
  },
  {
    name: 'config.png',
    hash: '#/config',
    viewport: { width: 1440, height: 1000 },
    ready: async (page) => {
      await page.getByRole('heading', { name: '面板访问' }).waitFor()
      await page.getByRole('heading', { name: '服务监听' }).waitFor()
    },
  },
  {
    name: 'mobile.png',
    hash: '#/dashboard',
    viewport: { width: 390, height: 844 },
    ready: async (page) => {
      await page.getByText('已检测到发送窗口，发送结果以收发记录为准。', { exact: true }).waitFor()
      await waitForMetrics(page)
    },
  },
]

async function waitForMetrics(page) {
  await page.waitForFunction(() => {
    const totals = [...document.querySelectorAll('.metric-grid strong')].map(el => el.textContent.trim())
    return totals.join('|') === '91|151|108' && document.querySelectorAll('.bar-out').length === 24
  })
}

const server = await createServer({
  root: frontendDir,
  logLevel: 'warn',
  server: { host: '127.0.0.1', port: 4176, strictPort: false },
})

let browser
try {
  await server.listen()
  const baseUrl = server.resolvedUrls?.local?.[0]
  if (!baseUrl) throw new Error('Vite 开发服务器未提供本地地址')
  browser = await chromium.launch()

  for (const shot of shots) {
    const context = await browser.newContext({
      viewport: shot.viewport,
      locale: 'zh-CN',
      timezoneId: 'Asia/Shanghai',
      colorScheme: 'light',
      reducedMotion: 'reduce',
    })
    await context.addInitScript(() => localStorage.setItem('flandora-theme', 'light'))
    const page = await context.newPage()
    const errors = []
    page.on('pageerror', (error) => errors.push(error.message))
    await mockApi(page, { status, desktopStatus })
    await page.routeWebSocket('**/ws', () => {})
    await page.goto(`${baseUrl}${shot.hash}`, { waitUntil: 'domcontentloaded' })
    await page.getByRole('heading', { level: 1 }).waitFor()
    await page.getByText('实时连接正常', { exact: true }).waitFor()
    await page.evaluate(() => document.fonts.ready)
    await shot.ready(page)
    if (errors.length) throw new Error(`${shot.name}: ${errors.join('; ')}`)
    await page.screenshot({
      path: path.join(outputDir, shot.name),
      type: 'png',
      animations: 'disabled',
      caret: 'hide',
    })
    await context.close()
    console.log(`${shot.name}: ${shot.viewport.width}x${shot.viewport.height} (Flandora v${version})`)
  }
} finally {
  if (browser) await browser.close()
  await server.close()
}
