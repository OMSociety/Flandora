import { computed, reactive } from 'vue'
import { get, request } from './api'

// ============ toasts ============
export const toasts = reactive([])
let toastId = 0
export function toast(message, type = 'info', duration = 3000) {
  const t = { id: ++toastId, message, type }
  toasts.push(t)
  setTimeout(() => {
    const i = toasts.findIndex((x) => x.id === t.id)
    if (i > -1) toasts.splice(i, 1)
  }, duration)
}

// ============ status ============
export const status = reactive({
  running: false,
  paused: false,
  uptime_sec: null,
  pid: null,
  version: '',
  web_port: null,
  send_method: 'uia',
  ob: { connected: null, clients: null },
  inbound: { ready: null },
  counters: { recv: 0, pushed: 0, sent: 0, dropped: 0 },
  window: undefined,
  window_locked: false,
})

let statusTimer = null

// 面板进程停了以后 /api/status 会一直失败，界面上的 PID、端口都是最后一帧；
// 记下最后一次成功读数的时间；失败时页面标出「数据截至」，别把上一次的数值当现状。
export const statusMeta = reactive({ stale: false, updatedAt: '', receivedAt: 0 })
export const currentStatus = computed(() => statusMeta.receivedAt && !statusMeta.stale ? status : null)
let expiryTimer = null
let pendingStatus = null

export function refreshStatus(silent = false) {
  if (!pendingStatus) {
    pendingStatus = readStatus(silent).finally(() => { pendingStatus = null })
  }
  return pendingStatus
}

async function readStatus(silent) {
  const res = await request('/api/status', { silent, signal: AbortSignal.timeout(8000) })
  const data = res.data
  if (res.ok && data?.ok !== false && typeof data?.running === 'boolean') {
    // 每次按完整快照替换。缺字段表示待确认，不能沿用上次结果或当作明确的否定。
    for (const key of Object.keys(status)) if (!Object.hasOwn(data, key)) delete status[key]
    const boolean = value => typeof value === 'boolean' ? value : null
    Object.assign(status, data, {
      paused: boolean(data.paused),
      ob: { ...data.ob, connected: boolean(data.ob?.connected), clients: Number.isSafeInteger(data.ob?.clients) && data.ob.clients >= 0 ? data.ob.clients : null },
      inbound: { ...data.inbound, ready: boolean(data.inbound?.ready) },
      counters: data.counters || {},
      window: data.window === null || (Number.isSafeInteger(data.window?.hwnd) && data.window.hwnd > 0) ? data.window : undefined,
    })
    statusMeta.stale = false
    statusMeta.receivedAt = Date.now()
    statusMeta.updatedAt = new Date().toLocaleTimeString('zh-CN', { hour12: false })
    clearTimeout(expiryTimer)
    expiryTimer = setTimeout(() => { statusMeta.stale = true }, 12000)
  } else {
    statusMeta.stale = true
  }
}

export function startStatusPolling(interval = 5000) {
  stopStatusPolling()
  refreshStatus()
  statusTimer = setInterval(() => {
    // 标签页在后台时跳过这一轮：没人看的状态不必每 5 秒打一次接口，
    // 切回前台由 App 的 visibilitychange 立刻补一次，定时器本身不重建。
    if (document.hidden) return
    refreshStatus(true)
  }, interval)
}

export function stopStatusPolling() {
  clearTimeout(expiryTimer)
  statusMeta.stale = true
  if (statusTimer) clearInterval(statusTimer)
  statusTimer = null
}

// ============ messages (newest first) ============
export const MSG_CAP = 500
export const messages = reactive([])

export function setMessages(list) {
  messages.splice(0, messages.length, ...(Array.isArray(list) ? list : []))
}

export function addMessage(m) {
  if (!m || typeof m !== 'object') return
  const top = messages[0]
  if (
    top &&
    top.ts === m.ts &&
    top.dir === m.dir &&
    top.contact === m.contact &&
    top.text === m.text
  ) {
    return
  }
  messages.unshift(m)
  if (messages.length > MSG_CAP) messages.length = MSG_CAP
}

// 只清空内存里的列表（消息页那个「清空当前列表」）；存档在服务端，删它要在「系统设置 → 存储」里操作。
export function clearMessages() {
  messages.splice(0, messages.length)
}

export async function loadInitialMessages(limit = 200) {
  const res = await get(`/api/messages?limit=${limit}`, true)
  if (res.ok && res.data?.ok !== false && Array.isArray(res.data?.messages) && res.data.messages.length) {
    // 仅在未被 WS 快照填充时使用 REST 作为初始种子
    if (messages.length === 0) setMessages(res.data.messages)
  }
  return res
}

// ============ logs (oldest first) ============
export const LOG_CAP = 1000
export const logs = reactive([])

export function setLogs(list) {
  logs.splice(0, logs.length, ...(Array.isArray(list) ? list : []))
}

export function addLog(l) {
  if (!l || typeof l !== 'object') return
  const last = logs[logs.length - 1]
  if (last && last.ts === l.ts && last.level === l.level && last.text === l.text) return
  logs.push(l)
  if (logs.length > LOG_CAP) logs.splice(0, logs.length - LOG_CAP)
}

export function clearLogs() {
  logs.splice(0, logs.length)
}

export async function loadInitialLogs(limit = 300) {
  const res = await get(`/api/logs?limit=${limit}`)
  if (res.ok && res.data && Array.isArray(res.data.logs) && res.data.logs.length) {
    if (logs.length === 0) setLogs(res.data.logs)
  }
}
