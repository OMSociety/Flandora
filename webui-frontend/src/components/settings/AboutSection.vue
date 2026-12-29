<script setup>
import { ref, computed, onBeforeUnmount, watch, inject } from 'vue'
import { request } from '../../api'
import { status } from '../../store'
import AppIcon from '../AppIcon.vue'
import ConfirmDialog from '../ConfirmDialog.vue'

const REPO_URL = 'https://github.com/OMSociety/Flandora'

const props = defineProps({ active: Boolean })
const openReleaseNotes = inject('openReleaseNotes')
const updateInfo = ref({})
const action = ref('')
const retryStatus = ref(false)
const updateMsg = ref('')
const updateError = ref(false)
const installDialog = ref(false)
const pendingUpdate = computed(() => updateInfo.value.pending?.version ? updateInfo.value.pending : null)
const latestUpdate = computed(() => updateInfo.value.newer && updateInfo.value.latest?.version ? updateInfo.value.latest : null)
const canInstall = computed(() => updateInfo.value.mode === 'frozen' && updateInfo.value.app_dir_writable)
const modeText = computed(() => ({ frozen: '打包安装', source: '源码运行' })[updateInfo.value.mode])
const job = computed(() => updateInfo.value.job || {})
const progress = computed(() => job.value.phase === 'downloading' && !retryStatus.value)
const asMiB = bytes => `${(bytes / 1048576).toFixed(1)} MiB`

const DOWNLOAD_LIMIT = 15 * 60_000
const RESTART_LIMIT = 3 * 60_000
const TIMEOUTS = { status: 5000, check: 90_000, download: DOWNLOAD_LIMIT, install: 30_000, cancel: 30_000 }
const lifetime = new AbortController()
let pollTimer, deadline, targetVersion
let generation = 0

function report(message, error = false) {
  updateMsg.value = message
  updateError.value = error
}

function stopPolling() {
  generation++
  clearTimeout(pollTimer)
  action.value = ''
}

function unavailable(message) {
  stopPolling()
  retryStatus.value = true
  report(message, true)
}

function call(name) {
  const signal = AbortSignal.any([lifetime.signal, AbortSignal.timeout(TIMEOUTS[name])])
  return request(`/api/update/${name}`, {
    method: name === 'status' ? 'GET' : 'POST', silent: true, cache: 'no-store', signal,
  })
}

function schedulePoll() {
  if (Date.now() >= deadline) {
    unavailable('等待更新状态超时。请检查托盘和更新日志，重新读取状态后再操作。')
    return
  }
  pollTimer = setTimeout(loadUpdate, 1000)
}

function startPolling(stage, version) {
  targetVersion = version
  action.value = stage
  deadline = Date.now() + (stage === 'restart' ? RESTART_LIMIT : DOWNLOAD_LIMIT)
  schedulePoll()
}

async function loadUpdate() {
  if (!action.value) action.value = 'status'
  const stage = action.value
  const ticket = generation
  const { ok, data, status: code } = await call('status')
  // 下载 POST 和进度查询并行。迟到的进度响应不能覆盖已暂存的包或下一次操作。
  if (lifetime.signal.aborted || ticket !== generation) return
  if (!ok || !data?.ok || !data.current) {
    if (stage === 'status' || (code >= 400 && code < 500)) {
      unavailable(data?.error || '无法读取更新状态，请检查桥接服务。')
      return
    }
    report(stage === 'restart' ? '正在重新连接桥接服务，等待确认安装结果…' : '进度暂时不可用，正在重新连接…')
    schedulePoll()
    return
  }
  retryStatus.value = false
  updateInfo.value = data
  const { phase, message, version } = job.value
  if (stage === 'download' || phase === 'downloading' || phase === 'staging') {
    report(phase === 'staging' ? '正在校验并解压安装包…' : '正在下载安装包…')
    if (stage === 'status') startPolling('follow', version)
    else schedulePoll()
    return
  }
  if (phase === 'failed' || phase === 'rolled_back') {
    report(message || (phase === 'rolled_back' ? '更新失败，已恢复原版本。' : '更新失败，请查看更新日志。'), true)
  } else if (phase === 'success') {
    if (data.current !== (stage === 'restart' ? targetVersion : version)) {
      report('当前版本与安装目标不一致，请核对更新日志。', true)
    } else report(message || `已更新到 ${data.current}，请刷新页面加载新版面板。`)
  } else if (stage === 'restart' || phase === 'installing' || phase === 'restarting') {
    report(message || '正在安装并重启，等待桥接服务确认…')
    if (stage === 'restart') schedulePoll()
    else startPolling('restart', version)
    return
  } else {
    report('')
  }
  stopPolling()
}

async function run(name) {
  if (action.value || retryStatus.value) return
  const ticket = generation
  action.value = name
  report('')
  if (name === 'download') {
    report('正在下载安装包…')
    startPolling('download', latestUpdate.value.version)
  }
  const { ok, data, status: code } = await call(name)
  if (lifetime.signal.aborted || ticket !== generation) return
  stopPolling()
  updateInfo.value.job = null
  if (name === 'install' && ((ok && data?.ok) || !code)) {
    // 交接时连接可能先于响应断开。只查结果，不重放安装请求。
    report(code ? '正在安装并重启，等待桥接服务确认…' : '安装响应中断，正在重新连接…')
    startPolling('restart', pendingUpdate.value.version)
  } else if (!ok || !data?.ok) {
    if (!code || code === 409) unavailable(data?.error || '请求超时或连接中断，请重新读取更新状态。')
    else report(data?.error || `更新请求失败（HTTP ${code}），请重试。`, true)
  } else if (name === 'check') {
    if (!data.latest?.version || typeof data.newer !== 'boolean') {
      unavailable('无法核实最新版本，请重新读取状态。')
      return
    }
    updateInfo.value.latest = data.latest
    updateInfo.value.newer = data.newer
    report(data.newer ? `发现新版本 ${data.latest.version}` : '已经是最新版本')
  } else if (name === 'download') {
    if (!data.pending?.version) {
      unavailable('未收到安装包暂存信息，请重新读取状态。')
      return
    }
    updateInfo.value.pending = data.pending
    report('安装包已下载并暂存')
  } else {
    updateInfo.value.pending = null
    report('已放弃待安装的包')
  }
}

watch(() => props.active, active => { if (active && !action.value) loadUpdate() }, { immediate: true })
onBeforeUnmount(() => {
  clearTimeout(pollTimer)
  lifetime.abort()
})
</script>

<template>
  <section class="card settings-section about-section" aria-labelledby="about-heading">
    <div class="section-head">
      <div>
        <h3 id="about-heading" class="card-title">关于 Flandora</h3>
        <p class="card-description">微信与 OneBot v11 的本地桥接服务</p>
      </div>
      <AppIcon name="Info" :size="19" />
    </div>

    <div class="update-head">
      <div>
        <h4 class="about-sub-title">版本与更新</h4>
        <p class="update-current">当前 <span class="mono">{{ updateInfo.current || status.version || '待确认' }}</span><span v-if="modeText" class="update-sep"> · </span>{{ modeText }}</p>
      </div>
      <div class="update-actions">
        <button class="btn btn-outline btn-sm" :disabled="action === 'install' || action === 'restart'" @click="openReleaseNotes">更新日志</button>
        <button v-if="retryStatus" class="btn btn-outline btn-sm" :disabled="!!action" @click="loadUpdate">重新读取状态</button>
        <button v-else class="btn btn-outline btn-sm" :disabled="!!action" @click="run('check')">{{ action === 'check' ? '检查中…' : '检查更新' }}</button>
      </div>
    </div>
    <p v-if="updateMsg" class="update-msg" :class="{ bad: updateError, busy: action }" role="status">{{ updateMsg }}</p>
    <div v-if="progress" class="download-progress">
      <template v-if="job.total > 0">
        <progress class="progress-track" aria-label="下载进度" :value="job.received" :max="job.total"></progress>
        <span>{{ asMiB(job.received) }} / {{ asMiB(job.total) }}</span>
      </template>
      <span v-else>已下载 {{ asMiB(job.received) }}</span>
    </div>
    <div v-if="latestUpdate && !pendingUpdate && !retryStatus && !['download','follow','restart'].includes(action)" class="update-line">
      <span><AppIcon name="Info" :size="15" />最新 {{ latestUpdate.version }}</span>
      <a :href="latestUpdate.url" target="_blank" rel="noreferrer">发布页<AppIcon name="ArrowUpRight" :size="13" /></a>
      <button v-if="canInstall" class="btn btn-sm" :disabled="!!action" @click="run('download')">下载并暂存</button>
    </div>
    <div v-if="pendingUpdate && !retryStatus && action !== 'restart'" class="update-line pending">
      <span><AppIcon name="ArrowDownToLine" :size="15" />{{ pendingUpdate.version }} 已下载暂存</span>
      <button v-if="canInstall" class="btn btn-sm" :disabled="!!action" @click="installDialog = true">{{ action === 'install' ? '正在准备安装…' : '安装并重启' }}</button>
      <button class="btn btn-outline btn-sm" :disabled="!!action" @click="run('cancel')">取消暂存</button>
    </div>
    <p v-if="!canInstall && !retryStatus && (latestUpdate || pendingUpdate)" class="hint">{{ updateInfo.mode === 'frozen' ? '程序目录不可写，请从发行版页面下载安装包并手动更新。' : '源码模式下，请手动更新源码并重新安装依赖。' }}</p>

    <div class="about-links">
      <h4 class="about-sub-title">项目</h4>
      <div class="link-list">
        <a :href="REPO_URL" target="_blank" rel="noreferrer">仓库<AppIcon name="ArrowUpRight" :size="13" /></a>
        <a :href="`${REPO_URL}/releases`" target="_blank" rel="noreferrer">发行版<AppIcon name="ArrowUpRight" :size="13" /></a>
        <a :href="`${REPO_URL}/issues`" target="_blank" rel="noreferrer">反馈问题<AppIcon name="ArrowUpRight" :size="13" /></a>
      </div>
    </div>
    <ConfirmDialog
      :open="installDialog"
      title="安装并重启"
      :message="`即将安装 Flandora ${pendingUpdate?.version}。安装期间消息收发将中断，完成后将自动重启。`"
      confirm-text="安装并重启"
      :danger="true"
      @cancel="installDialog = false"
      @confirm="installDialog = false; run('install')"
    />
  </section>
</template>

<style scoped>
.section-head .card-description { margin-bottom:0; }
.about-sub-title { font-size:13.5px; font-weight:600; color:var(--text-strong); }
.update-head { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:12px; margin-top:18px; }
.update-actions { display:flex; flex-wrap:wrap; gap:8px; }
.update-head > div, .update-msg, .update-line span { min-width:0; overflow-wrap:anywhere; }
.update-current { margin-top:4px; font-size:12px; line-height:1.55; color:var(--muted); }
.update-current .mono { color:var(--text); }
.update-sep { margin:0 2px; color:var(--border-strong); }
.update-msg { margin:14px 0 0; font-size:12px; line-height:1.6; color:var(--success); }
.update-msg.bad { color:var(--danger); }
.update-msg.busy { color:var(--text); }
.download-progress { display:flex; flex-wrap:wrap; align-items:center; gap:8px 14px; margin-top:8px; color:var(--muted); font-size:12px; font-variant-numeric:tabular-nums; }
.download-progress progress { flex:1 1 120px; min-width:0; appearance:none; border:0; background:var(--border); }
.download-progress progress::-webkit-progress-bar { background:transparent; }
.download-progress progress::-webkit-progress-value { background:var(--primary-strong); border-radius:inherit; }
.download-progress progress::-moz-progress-bar { background:var(--primary-strong); border-radius:inherit; }
@media(forced-colors:active) { .download-progress progress { appearance:auto; } }
.update-line { display:flex; flex-wrap:wrap; align-items:center; gap:8px 14px; margin-top:14px; font-size:12px; line-height:1.6; }
.update-line span, .update-line a { display:inline-flex; align-items:center; gap:6px; }
.update-line a { color:var(--primary-deep); text-decoration:none; }
.update-line a:hover { text-decoration:underline; }
.update-line .btn:first-of-type { margin-left:auto; }
.update-line.pending { margin-top:8px; }
.about-links { margin-top:22px; padding-top:16px; border-top:1px solid var(--border); }
.link-list { display:flex; flex-wrap:wrap; gap:8px 22px; margin-top:12px; }
.link-list a { display:inline-flex; align-items:center; gap:5px; font-size:12px; color:var(--primary-deep); text-decoration:none; }
.link-list a:hover { text-decoration:underline; }
@media(max-width:767px) {
  .update-head { align-items:flex-start; }
  .update-line { gap:8px 10px; }
  .update-line .btn:first-of-type { margin-left:0; }
  .update-line.pending span { flex-basis:100%; }
}
</style>
