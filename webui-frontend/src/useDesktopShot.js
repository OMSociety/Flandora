import { onBeforeUnmount, ref, watch } from 'vue'
import { post, request } from './api'

const FRAME_MS = 5000
const refreshHint = '画面已失效，请刷新后再点击。'

// 窗口标识只区分投递目标；同一个窗口也可能切换账号或登录状态。
export function windowKey(status) {
  if (!status?.ok) return ''
  const { enabled, running, desktop, window_id, state, width, height, wxid, privilege, error } = status
  return JSON.stringify([enabled, running, desktop, window_id, state, width, height, wxid, privilege?.blocked, error])
}

function matchesWindow(status, id, width, height) {
  return !!id && status?.window_id === id && status.enabled && status.running && !status.error &&
    ['chat', 'login', 'unknown'].includes(status.state) && status.privilege?.blocked === false &&
    status.width === width && status.height === height
}

/** 取帧可能短暂切屏。由页面决定何时刷新，过期只禁止操作，不自动取下一帧。 */
export function useDesktopShot(desktopStatus) {
  const imgUrl = ref('')
  const lastError = ref('')
  const shotAt = ref('')
  const natural = ref({ w: 0, h: 0 })
  const frameStale = ref(true)
  const viewOnly = ref(true)
  const refreshing = ref(false)
  const clicking = ref(false)
  let active = null
  let disposed = false

  // 先撤销操作资格；同一窗口换帧时，旧图仍可展示，但不能再转发点击。
  function invalidateFrame() {
    frameStale.value = true
    refreshing.value = false
    if (active) {
      clearTimeout(active.timer)
      active.controller.abort()
      if (active.pendingUrl) URL.revokeObjectURL(active.pendingUrl)
      active = null
    }
  }

  function clear() {
    invalidateFrame()
    if (imgUrl.value) URL.revokeObjectURL(imgUrl.value)
    imgUrl.value = ''
    viewOnly.value = true
    natural.value = { w: 0, h: 0 }
    shotAt.value = ''
    lastError.value = ''
  }

  function fail(message) {
    clear()
    lastError.value = message
  }

  async function readStatus(frame) {
    const res = await request('/api/desktop/status', {
      cache: 'no-store', silent: true, signal: frame.controller.signal,
    })
    return res.ok && res.data?.ok ? res.data : null
  }

  async function refresh() {
    if (disposed || document.hidden || refreshing.value) return
    invalidateFrame()
    refreshing.value = true
    const frame = {
      controller: new AbortController(), started: Date.now(), key: '',
    }
    active = frame
    // 计时从发出请求开始，不能把网络等待、解码时间当作新的操作窗口。
    frame.timer = setTimeout(() => {
      if (active !== frame) return
      if (refreshing.value) return fail('画面加载超时，请刷新重试。')
      frameStale.value = true
      frame.controller.abort()
    }, FRAME_MS)
    try {
      const status = desktopStatus ? desktopStatus.value : await readStatus(frame)
      if (active !== frame) return
      frame.status = status
      frame.key = windowKey(status)
      if (!frame.key) return fail('读不到微信状态，请刷新重试。')
      const res = await fetch('/api/desktop/screenshot?t=' + frame.started, {
        cache: 'no-store', signal: frame.controller.signal,
      })
      if (!res.ok) {
        const data = await res.json().catch(() => null)
        if (active === frame) fail(data?.error || `取画面失败 (${res.status})`)
        return
      }
      frame.windowId = res.headers.get('X-Window-Id')
      const blob = await res.blob()
      if (active !== frame) return
      if (document.hidden || expired(frame)) return fail(refreshHint)
      if (!blob.type.startsWith('image/')) return fail('取画面失败：响应不是图片')
      const next = new Image()
      frame.pendingUrl = URL.createObjectURL(blob)
      next.src = frame.pendingUrl
      try {
        await next.decode()
      } catch {
        if (active === frame) fail('画面加载失败，请刷新重试。')
        return
      }
      if (active !== frame) return
      if (document.hidden || expired(frame)) return fail(refreshHint)
      if (imgUrl.value) URL.revokeObjectURL(imgUrl.value)
      frame.url = frame.pendingUrl
      frame.pendingUrl = ''
      imgUrl.value = frame.url
    } catch {
      if (active === frame) fail('取画面失败，请检查桥接服务后刷新。')
    }
  }

  function expired(frame) {
    const age = Date.now() - frame.started
    return age < 0 || age >= FRAME_MS
  }

  function onImgLoad({ target }) {
    if (!refreshing.value || !active?.url || target.currentSrc !== active.url || !target.complete) return
    if (document.hidden || expired(active)) return fail(refreshHint)
    if (!target.naturalWidth || !target.naturalHeight) return fail('画面加载失败，请刷新重试。')
    refreshing.value = false
    lastError.value = ''
    shotAt.value = new Date(active.started).toLocaleTimeString()
    natural.value = { w: target.naturalWidth, h: target.naturalHeight }
    viewOnly.value = !matchesWindow(active.status, active.windowId, target.naturalWidth, target.naturalHeight)
    frameStale.value = false
  }

  function onImgError({ target }) {
    if (imgUrl.value && target.src === imgUrl.value) fail('画面加载失败，请刷新重试。')
  }

  function usable(frame, img) {
    return frame && frame === active && !viewOnly.value && !refreshing.value && !document.hidden && !frameStale.value &&
      !expired(frame) && img.isConnected && img.complete && img.currentSrc === imgUrl.value &&
      img.naturalWidth === natural.value.w && img.naturalHeight === natural.value.h
  }

  /** 同一帧只能发出一次点击；等待窗口复查期间也不接受第二次点击。 */
  async function click({ target: img, clientX, clientY }) {
    if (clicking.value) return '正在处理上一次点击。'
    const frame = active
    if (!usable(frame, img)) return refreshHint
    const rect = img.getBoundingClientRect()
    const x = Math.floor((clientX - rect.left - img.clientLeft) * img.naturalWidth / img.clientWidth)
    const y = Math.floor((clientY - rect.top - img.clientTop) * img.naturalHeight / img.clientHeight)
    if (!(x >= 0 && x < img.naturalWidth && y >= 0 && y < img.naturalHeight)) return '请点击画面内部。'
    clicking.value = true
    try {
      const status = await readStatus(frame)
      if (!usable(frame, img)) return refreshHint
      if (windowKey(status) !== frame.key || !matchesWindow(status, frame.windowId, img.naturalWidth, img.naturalHeight)) {
        const message = status ? '微信窗口已变化或不可用，请刷新画面。' : '无法确认微信状态，请刷新画面。'
        fail(message)
        return message
      }
      frameStale.value = true
      const res = await post('/api/desktop/click', { x, y, window_id: frame.windowId }, true)
      if (res.ok && res.data?.ok) return ''
      return res.data?.error || '无法确认点击结果，请先刷新画面核对。'
    } finally {
      clicking.value = false
    }
  }

  function onVisibilityChange() {
    if (document.hidden) clear()
  }
  if (desktopStatus) watch(() => windowKey(desktopStatus.value), clear, { flush: 'sync' })
  document.addEventListener('visibilitychange', onVisibilityChange)
  onBeforeUnmount(() => {
    disposed = true
    document.removeEventListener('visibilitychange', onVisibilityChange)
    clear()
  })

  return { imgUrl, lastError, shotAt, natural, frameStale, viewOnly, refreshing, clicking, refresh, onImgLoad, onImgError, click, invalidateFrame, clear }
}
