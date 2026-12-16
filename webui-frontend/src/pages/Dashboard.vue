<script setup>
import { ref, onMounted, onBeforeUnmount, computed, watch } from 'vue'
import { get, post, request } from '../api'
import { currentStatus as runtime, statusMeta, refreshStatus, toast } from '../store'
import { runtimeFacts, loginLabel } from './runtimeFacts'
import { on } from '../ws'
import { formatUptime, fmt, hexHwnd, formatClock } from '../utils/format'
import HourlyBarChart from '../components/HourlyBarChart.vue'
import Modal from '../components/Modal.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import AppIcon from '../components/AppIcon.vue'

const stats = ref({ today: {}, hourly: [], top_contacts: [] })
const busy = ref(false)
const winModal = ref(false)
const windows = ref([])
const winLoading = ref(false)
const winAction = ref(null)
const isAutoActive = computed(() => runtime.value?.window_locked === false)
const facts = computed(() => runtimeFacts(runtime.value))
const desktop = ref(null)
const login = computed(() => loginLabel(desktop.value))
const statsError = ref(false)
const winError = ref(false)
const count = n => Number.isSafeInteger(n) ? fmt(n) : '—'
let desktopRequest
async function loadDesktop(reset = false) {
  desktopRequest?.abort()
  desktopRequest = null
  if (reset || document.hidden || !runtime.value) desktop.value = null
  if (document.hidden || !runtime.value) return
  const controller = desktopRequest = new AbortController()
  const timer = setTimeout(() => controller.abort(), 7000)
  try {
    const res = await request('/api/desktop/status', { silent: true, signal: controller.signal })
    if (desktopRequest !== controller) return
    desktop.value = !controller.signal.aborted && res.ok && res.data?.ok === true ? res.data : null
  } finally {
    clearTimeout(timer)
    if (desktopRequest === controller) desktopRequest = null
  }
}
watch([() => !!runtime.value, () => runtime.value?.self?.wxid, () => runtime.value?.running], () => loadDesktop(true), { immediate: true })
const healthHint = computed(() => {
  const s = runtime.value
  if (!s) return statusMeta.stale ? '请确认托盘中的管理器正在运行。' : '正在读取服务状态…'
  if (!s.running) return '启动服务后，再核对收件源和客户端连接。'
  if (s.paused) return '暂停只改变在线状态，消息仍会接收和推送。'
  if (desktop.value?.privilege?.blocked) return '微信窗口操作受限，请查看「微信画面」中的提示。'
  if (desktop.value?.state === 'login') return '请在「微信画面」中确认登录。'
  if (s.inbound.ready === false) return '本地收件源尚未就绪，请查看「接入向导」。'
  if (s.ob.connected === false) return '尚无 OneBot 客户端连接，请核对「节点配置」。'
  if (s.window === null) return '未检测到发送窗口，请核对「微信画面」。'
  const d = desktop.value
  if (d?.state === 'chat' && d.logged_in === true) {
    if (!d.wxid || !s.self?.wxid) return '微信与桥接账号待确认，请核对「接入向导」。'
    if (d.wxid !== s.self.wxid) return '微信与桥接账号不一致，请核对「接入向导」。'
  }
  if (login.value !== '已登录' || !s.inbound.ready || !s.ob.connected || !s.window || s.paused !== false) return '部分状态待确认，请核对下方信息。'
  return '已检测到发送窗口，发送结果以收发记录为准。'
})

async function openWinModal() { winModal.value = true; await loadWindows() }
async function loadWindows() {
  winLoading.value = true
  const res = await get('/api/windows')
  winLoading.value = false
  winError.value = !res.ok || res.data?.ok === false || !Array.isArray(res.data?.windows)
  windows.value = winError.value ? [] : res.data.windows
}
async function flashWin(hwnd) {
  const res = await post('/api/windows/flash', { hwnd })
  if (res.ok && res.data && res.data.ok !== false) toast('请查看任务栏闪烁的微信图标', 'info')
  else toast('窗口闪烁失败', 'error')
}
async function selectWin(hwnd) {
  if (!runtime.value || winAction.value !== null || winLoading.value || winError.value) return
  winAction.value = hwnd
  const res = await post('/api/windows/select', { hwnd })
  winAction.value = null
  if (res.ok && res.data && res.data.ok !== false) {
    toast(hwnd === 0 ? '已切换到自动选择模式' : '已绑定窗口', 'success')
    refreshStatus(true)
    await loadWindows()
  } else toast('绑定失败：' + ((res.data && res.data.error) || '未知错误'), 'error')
}

const online = computed(() => runtime.value?.running && runtime.value.paused === false)
const restartDialog = ref(false)
const stopDialog = ref(false)
watch(() => runtime.value?.running, () => { stopDialog.value = restartDialog.value = false })
async function sendControl(action) {
  if (action === 'restart') { restartDialog.value = true; return }
  // 停止比暂停更重：客户端会断开、期间不推送。重启有确认框，停止也该有。
  if (action === 'stop') { stopDialog.value = true; return }
  await applyControl(action)
}
async function applyControl(action) {
  if (!runtime.value || busy.value) return
  busy.value = true
  const res = await post('/api/control', { action })
  if (res.ok && res.data && res.data.ok !== false) toast('操作成功', 'success')
  else toast('操作失败' + (res.data?.error ? ': ' + res.data.error : ''), 'error')
  await refreshStatus(true)
  busy.value = false
}
let statsRequest
async function loadStats() {
  statsRequest?.abort()
  const controller = statsRequest = new AbortController()
  const res = await request('/api/stats', { silent: true, signal: controller.signal })
  if (controller.signal.aborted) return
  statsRequest = null
  statsError.value = !res.ok || !res.data?.today || !Array.isArray(res.data.hourly) || !Array.isArray(res.data.top_contacts)
  stats.value = statsError.value ? { today: {}, hourly: [], top_contacts: [] } : res.data
}
// 统计跟着事件走：桥接推来新消息就刷新，另每 30 秒兜底拉一次
let statsTimer = null
let offMessage = null
onMounted(() => {
  loadStats()
  offMessage = on('msg', loadStats)
  document.addEventListener('visibilitychange', loadDesktop)
  statsTimer = setInterval(() => { if (!document.hidden) { loadStats(); loadDesktop() } }, 30000)
})
onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', loadDesktop)
  desktopRequest?.abort()
  desktopRequest = null
  statsRequest?.abort()
  if (offMessage) offMessage()
  if (statsTimer) clearInterval(statsTimer)
})
</script>

<template>
  <div class="dashboard">
    <div v-if="statusMeta.stale" class="stale-banner">
      <AppIcon name="CircleAlert" :size="15" />
      <span>{{ statusMeta.updatedAt ? `状态已过期，上次更新于 ${statusMeta.updatedAt}。` : '暂时无法读取桥接状态。' }}</span>
      <button class="btn btn-outline btn-sm" @click="refreshStatus(true)">重试</button>
    </div>
    <section class="card service-panel" aria-labelledby="service-heading">
      <div class="service-main">
        <div class="service-icon" :class="{ online }"><AppIcon :name="online ? 'Activity' : 'Zap'" :size="25" /></div>
        <div class="service-copy">
          <div class="service-title"><h3 id="service-heading">桥接服务</h3><span class="badge" :class="online ? 'badge-green' : 'badge-gray'">{{ facts.bridge }}</span></div>
          <p class="health-hint">{{ healthHint }}</p>
          <p v-if="runtime"><span v-if="runtime.running">已运行 {{ formatUptime(runtime.uptime_sec) }} · </span>PID {{ runtime.pid ?? '—' }} · 面板端口 {{ runtime.web_port ?? '—' }}</p>
        </div>
      </div>
      <div v-if="runtime" class="service-controls">
        <button v-if="!runtime.running" class="btn" :disabled="busy" @click="sendControl('start')"><AppIcon name="Play" :size="15" />启动服务</button>
        <template v-else><button class="btn btn-outline" :disabled="busy || runtime.paused === null" @click="sendControl(runtime.paused ? 'resume' : 'pause')"><AppIcon :name="runtime.paused ? 'Play' : 'Pause'" :size="15" />{{ runtime.paused ? '恢复' : '暂停' }}</button><button class="btn btn-outline-danger btn-sm" :disabled="busy" @click="sendControl('stop')"><AppIcon name="Square" :size="13" />停止</button></template>
        <button class="icon-btn restart-btn" title="重启桥接" aria-label="重启桥接" :disabled="busy" @click="sendControl('restart')"><AppIcon name="RotateCcw" :size="16" /></button>
      </div>
    </section>

    <section class="status-grid" aria-label="链路状态">
      <article class="card status-tile"><div class="tile-top"><span>微信登录</span><AppIcon name="Monitor" :size="17" /></div><strong :class="{green: login === '已登录'}">{{ login }}</strong><a class="text-action" href="#/desktop">微信画面<AppIcon name="ChevronRight" :size="13" /></a></article>
      <article class="card status-tile"><div class="tile-top"><span>本地收件源</span><AppIcon name="MessageCircle" :size="17" /></div><strong :class="{green: runtime?.inbound.ready}">{{ facts.inbound }}</strong><a class="text-action" href="#/wizard">接入向导<AppIcon name="ChevronRight" :size="13" /></a></article>
      <article class="card status-tile"><div class="tile-top"><span>OneBot 连接</span><AppIcon name="Zap" :size="17" /></div><strong :class="{green: runtime?.ob.connected}">{{ facts.ob }}</strong><a class="text-action" href="#/nodes">节点配置<AppIcon name="ChevronRight" :size="13" /></a></article>
      <article class="card status-tile"><div class="tile-top"><span>发送窗口</span><AppIcon name="Send" :size="17" /></div><strong :class="{green: runtime?.window}">{{ facts.window }}</strong><button class="text-action" :disabled="!runtime" aria-label="识别与绑定微信窗口" @click="openWinModal">识别与绑定<AppIcon name="ChevronRight" :size="13" /></button></article>
    </section>

    <div v-if="statsError" class="stale-banner">无法读取消息统计。<button class="btn btn-outline btn-sm" @click="loadStats">重试统计</button></div>
    <div v-else class="dashboard-grid">
      <div class="main-column">
        <section class="card activity-card">
          <div class="section-head"><h3 class="card-title">今日消息</h3></div>
          <div class="metric-grid"><div><strong>{{ count(stats.today.recv) }}</strong><span><i class="metric-dot received"></i>接收消息</span></div><div><strong>{{ count(stats.today.pushed) }}</strong><span><i class="metric-dot pushed"></i>已存档事件</span></div><div><strong>{{ count(runtime?.counters.sent) }}</strong><span><i class="metric-dot sent"></i>发送（本次运行）</span></div></div>
          <div v-if="runtime?.counters.dropped > 0" class="drop-note"><AppIcon name="CircleAlert" :size="14" />{{ fmt(runtime.counters.dropped) }} 条消息被丢弃</div>
        </section>
        <section class="card chart-card"><div class="section-head"><h3 class="card-title">24 小时消息量</h3><span class="section-note">发送量仅统计本次运行</span></div><HourlyBarChart :data="stats.hourly" /><div v-if="!stats.hourly?.length" class="chart-empty">暂无消息统计</div></section>
      </div>
      <aside class="side-column">
        <section class="card contacts-card"><div class="section-head"><h3 class="card-title">活跃联系人</h3><AppIcon name="MoreHorizontal" :size="17" /></div><div v-if="stats.top_contacts?.length" class="contacts"><div v-for="(c, i) in stats.top_contacts" :key="i" class="contact-row"><span class="rank">{{ String(i + 1).padStart(2, '0') }}</span><span class="cname">{{ c.contact }}</span><span class="ccount">{{ fmt(c.count) }}</span></div></div><div v-else class="empty"><AppIcon name="MessagesSquare" :size="24" /><span>暂无活跃联系人</span></div></section>
      </aside>
    </div>

    <Modal :open="winModal" title="识别微信窗口" @close="winModal = false">
      <div class="auto-window"><strong>自动选择窗口</strong><button class="btn btn-sm" :class="isAutoActive ? '' : 'btn-outline'" :disabled="!runtime || winAction !== null || winLoading || winError || isAutoActive" @click="selectWin(0)">{{ isAutoActive ? '当前生效' : '设为自动' }}</button></div>
      <div v-if="winLoading" class="empty">正在识别窗口…</div><div v-else-if="winError || !runtime" class="empty">暂时无法识别微信窗口<button class="btn btn-outline btn-sm" @click="loadWindows">重试</button></div><div v-else-if="!windows.length" class="empty">未找到微信窗口</div>
      <div v-else class="win-list"><div v-for="w in windows" :key="w.hwnd" class="win-row"><div class="win-info"><strong>{{ w.title || '微信' }}<span v-if="w.current" class="badge badge-green">当前绑定</span></strong><p>{{ w.process || 'Weixin.exe' }} · PID {{ w.pid ?? '—' }}</p><span class="mono">句柄 {{ hexHwnd(w.hwnd) }} · {{ w.iconic ? '最小化' : '正常' }} · 启动 {{ formatClock(w.start_time) }}</span></div><div class="win-actions"><button class="btn btn-ghost btn-sm" @click="flashWin(w.hwnd)"><AppIcon name="Zap" :size="13" />闪烁</button><button class="btn btn-sm" :disabled="winAction === w.hwnd" @click="selectWin(w.hwnd)">绑定</button></div></div></div>
      <p class="hint modal-hint">同时运行多个微信时，请绑定机器人账号所在的窗口。微信重启后需重新绑定。</p>
    </Modal>
    <ConfirmDialog
      :open="restartDialog"
      title="重启桥接服务"
      message="重启会中断当前连接，OneBot 客户端需重新连接。"
      confirm-text="重启"
      :danger="true"
      @cancel="restartDialog = false"
      @confirm="restartDialog = false; applyControl('restart')"
    />
    <ConfirmDialog
      :open="stopDialog"
      title="停止桥接服务"
      message="停止后将断开 OneBot 客户端连接并停止推送。重新启动后，停止期间的消息可能不会补发。"
      confirm-text="停止服务"
      :danger="true"
      @cancel="stopDialog = false"
      @confirm="stopDialog = false; applyControl('stop')"
    />
  </div>
</template>

<style scoped>

.stale-banner {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 14px;
  padding: 10px 14px;
  border: 1px solid var(--warning-border, #d9a600);
  border-radius: 10px;
  background: var(--warning-soft, rgba(217, 166, 0, 0.12));
  color: var(--text);
  font-size: 13px;
}
.dashboard { display:flex; flex-direction:column; gap:16px; }
.service-panel { display:flex; justify-content:space-between; align-items:center; gap:20px; padding:20px; box-shadow:none; }
.service-main { display:flex; align-items:center; gap:15px; min-width:0; }
.service-icon { display:grid; place-items:center; width:48px; height:48px; flex-shrink:0; border-radius:12px; color:var(--muted); background:var(--inset); }
.service-icon.online { color:var(--primary-deep); background:var(--primary-soft); }
.service-title { display:flex; align-items:center; gap:10px; }
.service-title h3 { font-size:16px; font-weight:600; color:var(--text-strong); }
.service-copy p { margin-top:4px; font-size:11px; color:var(--muted); }
.service-controls { display:flex; align-items:center; gap:9px; flex-shrink:0; }
.restart-btn { border:1px solid var(--border); height:36px; width:36px; }
.status-grid { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:16px; }
.status-tile { display:flex; flex-direction:column; min-height:132px; padding:18px; box-shadow:none; }
.tile-top { display:flex; align-items:center; justify-content:space-between; gap:10px; color:var(--muted); font-size:11px; line-height:1.5; }
.tile-top .app-icon { color:var(--faint); }
.status-tile > strong { display:flex; align-items:center; min-height:26px; margin-top:12px; color:var(--text-strong); font-size:18px; font-weight:600; line-height:1.35; letter-spacing:-.01em; }
.status-tile > strong.green { color:var(--success); }
.service-copy .health-hint { font-size:12px; line-height:1.6; color:var(--text); }
.text-action { display:flex; align-items:center; gap:5px; min-height:24px; margin-top:auto; padding:8px 0 0; font-size:11px; line-height:1.5; color:var(--muted); border:0; background:none; cursor:pointer; text-align:left; text-decoration:none; }
.text-action:hover { color:var(--primary-deep); }
.dashboard-grid { display:grid; grid-template-columns:minmax(0,1.75fr) minmax(260px,1fr); gap:16px; align-items:start; }
.main-column, .side-column { display:flex; flex-direction:column; gap:16px; min-width:0; }
.activity-card, .chart-card, .contacts-card { box-shadow:none; }
.metric-grid { display:grid; grid-template-columns:repeat(3,1fr); }
.metric-grid > div { padding:4px 18px; border-right:1px solid var(--border); }
.metric-grid > div:first-child { padding-left:0; }
.metric-grid > div:last-child { border:0; }
.metric-grid strong { display:block; font-size:28px; font-weight:600; line-height:1.2; letter-spacing:-.03em; color:var(--text-strong); font-variant-numeric:tabular-nums; }
.metric-grid span { display:flex; align-items:center; gap:6px; margin-top:8px; color:var(--muted); font-size:11px; line-height:1.5; white-space:nowrap; }
.metric-dot { width:5px; height:5px; border-radius:50%; background:var(--primary); }
.metric-dot.pushed { background:var(--muted); }
.metric-dot.sent { background:var(--text); }
.drop-note { display:flex; align-items:center; gap:5px; margin-top:10px; font-size:11px; color:var(--warning); }
.chart-card { padding-bottom:14px; }
.chart-empty { text-align:center; color:var(--muted); font-size:11px; margin-top:-20px; padding-bottom:12px; }
.contacts { display:flex; flex-direction:column; }
.contact-row { display:flex; align-items:center; gap:12px; padding:10px 0; border-bottom:1px solid var(--border); }
.contact-row:last-child { border-bottom:0; }
.rank { font-family:var(--mono); color:var(--faint); font-size:10px; }
.cname { flex:1; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:12px; }
.ccount { font-size:11px; color:var(--muted); font-variant-numeric:tabular-nums; }
.contacts-card .empty { min-height:130px; font-size:11px; padding-inline:10px; }
.auto-window { display:flex; justify-content:space-between; align-items:center; gap:10px; padding:14px; background:var(--inset); border-radius:9px; }
.auto-window strong { font-size:12px; }
.win-list { margin-top:12px; }
.win-row { display:flex; align-items:center; justify-content:space-between; gap:12px; padding:14px 0; border-bottom:1px solid var(--border); }
.win-info { min-width:0; }
.win-info strong { display:flex; align-items:center; gap:7px; }
.win-info p, .win-info > span { font-size:10px; color:var(--muted); margin-top:4px; }
.win-actions { display:flex; gap:6px; flex-shrink:0; }
.modal-hint { margin-top:16px; }
@media(min-width:1500px) { .status-tile { padding:20px 22px; } }
@media(max-width:1100px) { .status-grid { grid-template-columns:repeat(2,1fr); } .dashboard-grid { grid-template-columns:1fr; } .side-column { display:grid; grid-template-columns:1fr 1fr; align-items:start; } }
@media(max-width:767px) {
  .dashboard { gap:12px; }
  .service-panel { align-items:flex-start; flex-direction:column; gap:16px; padding:16px; }
  .service-controls { width:100%; }
  .service-controls .btn:first-child { flex:1; }
  .status-grid { gap:10px; }
  .status-tile { min-height:0; padding:14px; }
  .status-tile > strong { min-height:22px; margin-top:10px; font-size:16px; }
  .tile-top { font-size:10px; }
  .text-action { padding-top:10px; font-size:10px; }
  .side-column { display:flex; }
  .metric-grid > div { padding-inline:10px; }
  .metric-grid strong { font-size:24px; }
  .metric-grid span { font-size:10px; white-space:normal; }
  .win-row { align-items:flex-start; flex-direction:column; }
}
</style>
