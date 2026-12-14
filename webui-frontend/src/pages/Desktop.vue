<script setup>
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import { request, post } from '../api'
import { loginLabel } from './runtimeFacts'
import { toast } from '../store'
import { useDesktopShot, windowKey } from '../useDesktopShot'
import AppIcon from '../components/AppIcon.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
const desktopStatus = ref(null)
const busy = ref(false)
const stopDialog = ref(false)
// 结束桌面上的微信会关掉用户自己开着的会话，与「结束隔离桌面上的微信」同级：
// 两处都先确认，别让一次误点直接关掉正在用的微信。
const quitDialog = ref(false)
const {
  imgUrl, lastError, shotAt, natural, frameStale, viewOnly, clicking,
  refresh: refreshShot, refreshing, onImgLoad, onImgError, click, invalidateFrame, clear,
} = useDesktopShot(desktopStatus)
const enabled = computed(() => !!desktopStatus.value?.enabled)
const running = computed(() => !!desktopStatus.value?.running)
const state = computed(() => desktopStatus.value?.state || 'absent')
const statusError = ref('')
const privilegeBlocked = computed(() => !!desktopStatus.value?.privilege?.blocked)
const unavailable = computed(() => busy.value || clicking.value || frameStale.value || viewOnly.value || !natural.value.w)
const shotHint = computed(() => {
  if (clicking.value) return '正在核对窗口并处理点击，请勿重复操作。'
  if (refreshing.value) return '正在加载画面。'
  if (imgUrl.value && viewOnly.value) return '无法核对窗口或操作权限，当前画面仅供查看。请刷新画面。'
  if (imgUrl.value && frameStale.value) return '画面已过期，请刷新后再点击。'
  if (!imgUrl.value) return '刷新时屏幕可能短暂切到隔离桌面。'
  if (state.value === 'unknown') return '登录状态未知，已核对微信窗口。请确认画面后手动点击。'
  return '点击会转发到微信。刷新时屏幕可能短暂切到隔离桌面。'
})
const stateLabel = computed(() => {
  // 「读不到状态」与「微信没在跑」是两回事：前者不能显示成后者
  if (statusError.value) return '读不到微信状态'
  return loginLabel(desktopStatus.value)
})
const emptyTitle = computed(() => {
  if (statusError.value) return '读不到微信状态'
  if (!desktopStatus.value) return '正在读取微信状态'
  if (!enabled.value) return '隔离桌面未开启'
  if (!running.value && desktopStatus.value.exe_found === false) return '没有可启动的微信'
  return running.value ? '正在等待微信画面' : '微信尚未启动'
})
const emptyHint = computed(() => {
  if (statusError.value) return '面板连不上桥接进程：先确认托盘里的管理器还在运行，再点「重试」。'
  if (!desktopStatus.value || !enabled.value) return ''
  if (!running.value && desktopStatus.value.exe_found === false) return '装好微信桌面版后刷新本页。'
  return running.value ? '可点击「刷新画面」重新获取。' : '点击「启动微信」开始查看隔离桌面。'
})
let statusTimer = 0
let clickTimer = 0
let pending = null
let disposed = false
function cancelEnd() {
  stopDialog.value = quitDialog.value = false
}
watch(() => windowKey(desktopStatus.value), cancelEnd, { flush: 'sync' })

// 手动刷新、隐藏和卸载均撤销旧状态请求的回填资格。
function invalidate() {
  cancelEnd()
  pending = null
  clearTimeout(clickTimer)
  clear()
}
async function loadStatus(force = false) {
  if (disposed || document.hidden || busy.value || (pending && !force)) return
  if (force) {
    clearTimeout(clickTimer)
    invalidateFrame()
  }
  const ticket = {}
  pending = ticket
  const res = await request('/api/desktop/status', { silent: true, signal: AbortSignal.timeout(7000) })
  if (ticket !== pending || document.hidden) return
  pending = null
  if (res.ok && res.data?.ok && typeof res.data.enabled === 'boolean' && typeof res.data.running === 'boolean') {
    const changed = windowKey(desktopStatus.value) !== windowKey(res.data)
    desktopStatus.value = res.data
    statusError.value = ''
    if (enabled.value && running.value && state.value !== 'absent' && (force || changed)) await refreshShot()
    return
  }
  desktopStatus.value = null
  statusError.value = res.data?.error || '面板连不上后端'
}
async function onClickShot(event) {
  if (unavailable.value) return
  const src = imgUrl.value
  const error = await click(event)
  if (disposed || document.hidden || src !== imgUrl.value) return
  if (error) return toast(error, 'error')
  clickTimer = setTimeout(() => {
    if (src === imgUrl.value) loadStatus(true)
  }, 300)
}
function onVisibilityChange() {
  if (document.hidden) invalidate()
  else loadStatus(true)
}
async function startWeChat() {
  invalidate()
  busy.value = true
  const res = await post('/api/desktop/start', {}, true)
  busy.value = false
  if (res.ok && res.data?.ok) { toast('微信已在隔离桌面上启动', 'success'); await loadStatus(true) }
  else toast(res.data?.error || '启动失败', 'error')
}
const defaultWeChatBlocking = computed(() => /已有微信在运行/.test(desktopStatus.value?.error || ''))
async function endWeChat(isDefault) {
  if (busy.value || disposed || document.hidden || !(isDefault ? quitDialog.value : stopDialog.value)) return
  const expected = windowKey(desktopStatus.value)
  invalidate()
  busy.value = true
  const ticket = pending = {}
  try {
    const latest = await request('/api/desktop/status', { cache: 'no-store', silent: true, signal: AbortSignal.timeout(7000) })
    if (disposed || document.hidden || ticket !== pending) return
    if (!expected || !latest.ok || windowKey(latest.data) !== expected ||
        !(isDefault ? defaultWeChatBlocking.value : enabled.value && running.value)) {
      toast('微信状态已变化或无法核对，操作已取消。请重新确认。', 'error')
      return
    }
    const res = await post(isDefault ? '/api/desktop/quit-default-wechat' : '/api/desktop/stop', {}, true)
    if (res.ok && res.data?.ok) toast(isDefault ? '已结束桌面上的微信，可以重新启动了' : '已结束隔离桌面上的微信', 'success')
    else toast(res.data?.error || '结束失败', 'error')
  } finally {
    busy.value = false
    pending = null
    await loadStatus(true)
  }
}
onMounted(() => {
  loadStatus(true)
  statusTimer = window.setInterval(() => loadStatus(), 3000)
  document.addEventListener('visibilitychange', onVisibilityChange)
})
onUnmounted(() => {
  disposed = true
  invalidate()
  window.clearInterval(statusTimer)
  document.removeEventListener('visibilitychange', onVisibilityChange)
})
</script>
<template>
  <div class="desktop-page">
    <div class="page-tools"><span class="badge" :class="stateLabel === '已登录' ? 'badge-green' : 'badge-gray'">{{ stateLabel }}</span></div>
    <div v-if="desktopStatus && !enabled" class="banner"><AppIcon name="Info" :size="17" /><span>隔离桌面模式未开启。请在「系统设置」中将 <code>isolated_desktop</code> 设为 true 并重启。开启后，自动化操作不会抢占你正在使用的桌面。</span></div>
    <div v-if="enabled && !running && desktopStatus.exe_found === false" class="banner banner-danger"><AppIcon name="CircleAlert" :size="17" /><span>这台电脑上没找到微信。装好微信桌面版后刷新本页即可；装在非默认目录的话，在「系统设置」里把 <code>wechat_exe</code> 填成 <code>Weixin.exe</code> 的完整路径。</span></div>
    <div v-if="privilegeBlocked" class="banner banner-danger"><AppIcon name="CircleAlert" :size="17" /><span>微信的权限级别高于 Flandora，Windows 会拦下发送消息与点击转发（画面查看与扫码登录不受影响）。修复：退出 Flandora 后右键「以管理员身份运行」；或重启电脑后让自动启动的 Flandora 以普通权限重新拉起微信。</span></div>
    <section class="card viewer-card">
      <div class="viewer-toolbar">
        <div class="viewer-title">
          <AppIcon name="Monitor" :size="17" /><strong>隔离桌面实况</strong>
          <span v-if="desktopStatus?.desktop" class="desktop-name">{{ desktopStatus.desktop }}</span>
        </div>
        <div class="viewer-actions">
          <button class="icon-btn" title="刷新画面" aria-label="刷新微信画面" :disabled="busy || clicking" @click="loadStatus(true)"><AppIcon name="RefreshCw" :size="16" /></button>
          <button class="btn btn-outline btn-sm" :disabled="!enabled || busy || clicking || !desktopStatus?.exe_found" @click="startWeChat"><AppIcon name="Play" :size="13" />{{ running ? '再次启动' : '启动微信' }}</button>
          <button v-if="enabled && running" class="btn btn-outline-danger btn-sm" :disabled="busy || clicking" @click="stopDialog = true"><AppIcon name="Square" :size="12" />结束</button>
        </div>
      </div>
      <div v-if="lastError || desktopStatus?.error" class="viewer-error"><AppIcon name="CircleAlert" :size="16" />{{ lastError || desktopStatus.error }}</div>
      <div v-if="defaultWeChatBlocking" class="viewer-quit">
        <button class="btn btn-outline-danger btn-sm" :disabled="busy || clicking" @click="quitDialog = true"><AppIcon name="Square" :size="12" />结束桌面上的微信</button>
        <span>确认后将结束你在自己桌面上开着的微信。</span>
      </div>
      <div class="shot-wrap">
        <img v-if="imgUrl" :src="imgUrl" class="shot" alt="隔离桌面上的微信窗口"
          :aria-disabled="unavailable" @load="onImgLoad" @error="onImgError" @click="onClickShot" />
        <div v-else class="shot-empty">
          <div class="empty-screen"><AppIcon name="Monitor" :size="32" /></div>
          <strong>{{ emptyTitle }}</strong><span>{{ emptyHint }}</span>
          <button v-if="statusError" class="btn btn-outline btn-sm" @click="loadStatus(true)">重试</button>
        </div>
      </div>
      <div class="viewer-footer">
        <span role="status"><AppIcon name="Info" :size="13" />{{ shotHint }}</span>
        <div><span v-if="natural.w">{{ natural.w }} × {{ natural.h }}</span><span v-if="shotAt">更新于 {{ shotAt }}</span></div>
      </div>
    </section>
    <section v-if="desktopStatus" class="desktop-info"><div><span class="info-label">运行模式</span><strong>{{ enabled ? '隔离桌面' : '未开启' }}</strong></div><div><span class="info-label">微信进程</span><strong>{{ running ? '运行中' : '未运行' }}</strong></div><div><span class="info-label">登录状态</span><strong :class="{ warning: state === 'login' }">{{ stateLabel }}</strong></div><p v-if="!unavailable && state !== 'chat'">请核对账号，按微信提示完成登录。</p></section>
    <ConfirmDialog
      :open="stopDialog"
      title="结束隔离桌面上的微信"
      message="结束微信会断开当前登录与发送通道，未发送的内容可能丢失。确定结束吗？"
      confirm-text="结束微信"
      :danger="true"
      @cancel="stopDialog = false"
      @confirm="endWeChat(false)"
    />
    <ConfirmDialog
      :open="quitDialog"
      title="结束桌面上的微信"
      message="结束的是你自己桌面上开着的微信：未发送的内容与登录状态会一起丢失，重新启动后要重新登录。确定结束吗？"
      confirm-text="结束微信"
      :danger="true"
      @cancel="quitDialog = false"
      @confirm="endWeChat(true)"
    />
  </div>
</template>
<style scoped>
.desktop-page { display:flex; flex-direction:column; gap:16px; }
.viewer-card { padding:0; overflow:hidden; box-shadow:none; }
.viewer-toolbar { display:flex; align-items:center; justify-content:space-between; gap:12px; padding:12px 16px; border-bottom:1px solid var(--border); }
.viewer-title, .viewer-actions { display:flex; align-items:center; gap:9px; }
.viewer-title > .app-icon { color:var(--primary-deep); }
.viewer-title strong { font-size:12px; font-weight:500; }
.desktop-name { color:var(--muted); font-size:10px; padding-left:8px; border-left:1px solid var(--border); }
.viewer-actions .chk { font-size:10px; }
.viewer-error { display:flex; align-items:center; gap:8px; padding:10px 16px; color:var(--danger); background:var(--danger-soft); font-size:11px; }
.viewer-quit { display:flex; align-items:center; gap:10px; padding:10px 16px; border-bottom:1px solid var(--border); background:var(--inset); }
.viewer-quit span { font-size:11px; color:var(--muted); }
.shot-wrap { display:flex; align-items:center; justify-content:center; min-height:400px; padding:20px; background:var(--inset); }
.shot { display:block; max-width:100%; max-height:65dvh; border:1px solid var(--border-strong); border-radius:6px; background:var(--media-bg); cursor:crosshair; box-shadow:0 8px 28px rgb(0 0 0 / .12); }
.shot[aria-disabled="true"] { cursor:not-allowed; }
.shot-empty { display:flex; align-items:center; flex-direction:column; gap:8px; min-height:330px; justify-content:center; color:var(--muted); }
.empty-screen { display:grid; place-items:center; width:66px; height:54px; margin-bottom:9px; border:1px solid var(--border-strong); border-radius:8px; color:var(--faint); }
.shot-empty strong { color:var(--text); font-size:13px; font-weight:500; }
.shot-empty span { font-size:11px; }
.viewer-footer { display:flex; align-items:center; justify-content:space-between; gap:12px; padding:10px 16px; color:var(--muted); font-size:10px; }
.viewer-footer > span, .viewer-footer > div { display:flex; align-items:center; gap:7px; }
.viewer-footer > div { gap:16px; }
.desktop-info { display:flex; align-items:center; gap:36px; padding:3px 3px 0; }
.desktop-info > div { display:flex; flex-direction:column; gap:4px; }
.info-label { font-size:10px; color:var(--muted); }
.desktop-info strong { font-size:12px; font-weight:500; }
.desktop-info strong.warning { color:var(--warning); }
.desktop-info > p { margin-left:auto; max-width:330px; font-size:10px; color:var(--muted); line-height:1.7; }
@media(max-width:1000px) { .viewer-toolbar { align-items:flex-start; } .viewer-actions { flex-wrap:wrap; justify-content:flex-end; } .desktop-info { flex-wrap:wrap; gap:20px; } .desktop-info > p { width:100%; margin-left:0; max-width:none; } }
@media(max-width:767px) { .viewer-toolbar { flex-direction:column; } .viewer-actions { width:100%; justify-content:flex-start; } .viewer-actions .btn { font-size:10px; } .shot-wrap { min-height:310px; padding:12px; } .shot-empty { min-height:260px; } .viewer-footer { align-items:flex-start; flex-direction:column; gap:6px; } .desktop-info { gap:18px; } }
</style>
