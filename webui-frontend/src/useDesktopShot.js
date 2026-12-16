import { onBeforeUnmount, ref, watch } from 'vue'
import { request } from './api'
import { hasPreviewTarget } from './pages/runtimeFacts'

const FRAME_MS = 5000
const CLICK_WAIT_MS = 5000
const refreshHint = '画面已失效，请刷新后再点击。'

// 窗口标识只区分投递目标；同一个窗口也可能切换账号或登录状态。
export function windowKey(status) {
  if (!status?.ok) return ''
  const { enabled, running, desktop, window_id, state, width, height, wxid, privilege, error } = status
  // last_capture 是取帧的结果，不是窗口变化，不能触发下一次取帧。
  return JSON.stringify([enabled, running, desktop, status.desktop_open, status.process_state, status.selection,
    status.instance_id, window_id, state, status.logged_in, width, height, wxid, privilege?.blocked,
    status.restore_pending, error])
}

// 确认框绑定打开时的目标。窗口隐藏时仍需核对实例，默认桌面则核对整组实例。
export function endKey(d, isDefault = false) {
  if (!d?.ok || d.enabled !== true) return ''
  if (isDefault) {
    if (d.running !== false || !Number.isInteger(d.default_target_count) || d.default_target_count < 1 ||
        typeof d.default_target_id !== 'string' || !d.default_target_id) return ''
    return JSON.stringify([windowKey(d), d.default_target_id, d.default_target_count])
  }
  if (d.running !== true || d.process_state !== 'running' || typeof d.instance_id !== 'string' || !d.instance_id) return ''
  return windowKey(d)
}

function matchesWindow(status, id, width, height) {
  return hasPreviewTarget(status) && status.window_id === id && !status.error && status.privilege?.blocked === false &&
    status.width === width && status.height === height
}

/** 仅手动刷新允许备用切屏。过期只禁止操作，不自动取下一帧。 */
export function useDesktopShot(desktopStatus) {
  const imgUrl = ref('')
  const lastError = ref('')
  const shotAt = ref('')
  const natural = ref({ w: 0, h: 0 })
  const frameStale = ref(true)
  const viewOnly = ref(true)
  const refreshing = ref(false)
  const clicking = ref(false)
  const clickWarning = ref('')
  const autoPaused = ref(false)
  let clickController = null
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

  async function refresh({ reprobe = false } = {}) {
    if (disposed || document.hidden || refreshing.value || desktopStatus?.value?.restore_pending) return
    if (!reprobe && (clickWarning.value || autoPaused.value)) return
    invalidateFrame()
    refreshing.value = true
    const frame = {
      controller: new AbortController(), started: Date.now(), key: '', reprobe,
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
      if (!hasPreviewTarget(status)) return fail('无法确认微信窗口，请刷新重试。')
      const query = new URLSearchParams({ t: frame.started })
      if (reprobe) query.set('reprobe', '1')
      const res = await fetch('/api/desktop/screenshot?' + query, {
        cache: 'no-store', signal: frame.controller.signal,
      })
      if (!res.ok) {
        const data = await res.json().catch(() => null)
        if (active === frame) {
          if (res.status === 404) autoPaused.value = true
          fail(data?.error || `取画面失败 (${res.status})`)
        }
        return
      }
      frame.windowId = res.headers.get('X-Window-Id')
      frame.frameId = res.headers.get('X-Frame-Id')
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
    viewOnly.value = !active.frameId || !matchesWindow(active.status, active.windowId, target.naturalWidth, target.naturalHeight)
    if (active.reprobe) {
      autoPaused.value = false
      clickWarning.value = ''
    }
    frameStale.value = false
  }

  function onImgError({ target }) {
    if (imgUrl.value && target.src === imgUrl.value) fail('画面加载失败，请刷新重试。')
  }

  function usable(frame, img) {
    return frame && frame === active && !clickWarning.value && !viewOnly.value && !refreshing.value && !document.hidden && !frameStale.value &&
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
      // 投递之后，帧的时限不再代表请求的时限。中止等待也不代表微信没有收到点击。
      const controller = clickController = new AbortController()
      let timer
      const deadline = new Promise(resolve => {
        timer = setTimeout(() => { resolve(null); controller.abort() }, CLICK_WAIT_MS)
      })
      try {
        const res = await Promise.race([deadline, request('/api/desktop/click', {
          method: 'POST', silent: true, signal: controller.signal,
          body: { x, y, window_id: frame.windowId, frame_id: frame.frameId },
        })])
        if (disposed) return ''
        if (res?.ok && res.data?.ok) return ''
        if (res?.data?.error) return res.data.error
        clickWarning.value = `${res ? '' : '等待点击响应超时，'}点击结果不明。请手动刷新画面核对，不要重复点击。`
        return clickWarning.value
      } finally {
        clearTimeout(timer)
        clickController = null
      }
    } finally {
      clicking.value = false
    }
  }

  function onVisibilityChange() {
    if (document.hidden) clear()
  }
  if (desktopStatus) watch(() => windowKey(desktopStatus.value), () => {
    clear()
    autoPaused.value = false
  }, { flush: 'sync' })
  document.addEventListener('visibilitychange', onVisibilityChange)
  onBeforeUnmount(() => {
    disposed = true
    clickController?.abort()
    document.removeEventListener('visibilitychange', onVisibilityChange)
    clear()
  })

  return { imgUrl, lastError, shotAt, natural, frameStale, viewOnly, refreshing, clicking, clickWarning, autoPaused,
    refresh, onImgLoad, onImgError, click, invalidateFrame, clear }
}
