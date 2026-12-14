<script setup>
import { ref, computed, onMounted, onBeforeUnmount, watch } from 'vue'
import { request, post } from '../api'
import { toast, currentStatus as runtime, statusMeta, refreshStatus } from '../store'
import { runtimeFacts } from './runtimeFacts'
import { useDesktopShot, windowKey } from '../useDesktopShot'
import { accessStatus } from './accessStatus'
import AppIcon from '../components/AppIcon.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
const wiz = ref(null)
const busy = ref(false)
const statusError = ref('')
const accepted = ref(false)
// 勾选是本地意图：轮询不能每 2 秒把它覆盖回后端事实，否则用户来不及点确认就被清空。
let acceptedTouched = false
function onAcceptedChange() { acceptedTouched = true }
const manual = ref('')
const showAdvanced = ref(false)
const autoRefresh = ref(true)
const resetDialog = ref(false)
const stopDialog = ref(false)
const replaceDialog = ref(null)
const desktopStatus = ref(null)
const desktopError = ref('')
const collapsed = ref(false)
const enlarged = ref(false)
const { imgUrl, lastError: shotError, shotAt, natural, refresh: refreshShot, refreshing, onImgLoad, onImgError, click, clear, frameStale, viewOnly, clicking } = useDesktopShot(desktopStatus)
let timer = null
let pending = null
let disposed = false
let clickTimer
function step(name) { return wiz.value?.steps?.[name] || { state: 'idle', message: '', log: [] } }
const disclaimer = computed(() => step('disclaimer'))
const dbkey = computed(() => step('dbkey'))
const imagekey = computed(() => step('imagekey'))
const verify = computed(() => step('verify'))
const dbKey = computed(() => wiz.value?.db_key || {})
const imageKey = computed(() => wiz.value?.image_key || {})
const manualRva = computed(() => wiz.value?.manual_rva || 0)
const keytoolRunning = computed(() => !!wiz.value?.keytool_running)
const imagekeyRunning = computed(() => !!wiz.value?.imagekey_running)
const authorized = computed(() => wiz.value?.disclaimer_accepted === true && disclaimer.value.state === 'ok')
const nowTick = ref(Date.now())
const facts = computed(() => runtimeFacts(runtime.value))
const report = computed(() => accessStatus(wiz.value || {}, desktopStatus.value, runtime.value))
const basicStatus = computed(() => {
  if (dbKey.value.error) return { label: '读取失败', tone: 'failed' }
  if (report.value.conflict) return { label: '账号不符', tone: 'failed' }
  if (keytoolRunning.value) return { label: '配置中', tone: 'pending' }
  if (!dbKey.value.present) return { label: '未配置' }
  return report.value.matched ? { label: '已配置', tone: 'ready' } : { label: '已保存，待确认', tone: 'pending' }
})
const imageStates = {
  empty: { label: '未配置', hint: '只收文字可以跳过。未配置时，图片可能显示为占位文本。' },
  pending: { label: '已保存，未验证', tone: 'pending', hint: '已保存图片配置，尚未确认是否可用。无需重复操作。' },
  verified: { label: '验证通过', tone: 'ready', hint: '当前账号的图片配置已通过验证，无需重新扫描。' },
  failed: { label: '验证失败', tone: 'failed', hint: '暂时无法确认图片可用性。文字收件不受影响，请查看下方诊断信息。' },
  conflict: { label: '账号不符', tone: 'failed', hint: '图片配置属于其他账号。请先核对登录账号，原配置已保留。' },
  running: { label: '扫描中', tone: 'pending', hint: '请等待当前任务结束。如需停止，请在进度提示旁取消扫描。' },
}
const imageStatus = computed(() => imageStates[report.value.imageState])
const imageHint = computed(() => {
  if (report.value.imageState === 'conflict' || imagekeyRunning.value) return imageStatus.value.hint
  if (!report.value.matched) return '请先确认微信账号与基础配置一致。只收文字可以跳过此项。'
  return imageStatus.value.hint
})
const diagnostics = { dbkey: '基础配置', imagekey: '图片配置', verify: '数据库校验' }
const activeTask = computed(() => keytoolRunning.value || imagekeyRunning.value || verify.value.state === 'running')
const canEdit = computed(() => authorized.value && !busy.value && !activeTask.value &&
  !statusError.value && !report.value.conflict && !!runtime.value && !!desktopStatus.value)
const editContext = computed(() => JSON.stringify([canEdit.value, desktopStatus.value?.state,
  report.value.account, dbKey.value.wxid, dbKey.value.present, imageKey.value.wxid, imageKey.value.present]))
const canReset = computed(() => authorized.value && !statusError.value && !busy.value && !activeTask.value)
const canStop = computed(() => canReset.value && !clicking.value && desktopStatus.value?.enabled && desktopStatus.value.running)
watch(editContext, () => {
  replaceDialog.value = null
  resetDialog.value = stopDialog.value = false
  manual.value = ''
})
watch(canReset, allowed => { if (!allowed) resetDialog.value = false })
watch(canStop, allowed => { if (!allowed) stopDialog.value = false })
function requestChange(section, action) {
  if (!canEdit.value) return
  const saved = section === '图片支持' ? imageKey.value : dbKey.value
  if (!saved.present && !saved.error) return action()
  replaceDialog.value = { section, action, context: editContext.value }
}
function confirmChange() {
  const change = replaceDialog.value
  replaceDialog.value = null
  if (canEdit.value && change?.context === editContext.value) change.action()
}
const needLive = computed(() => {
  const d = desktopStatus.value
  return authorized.value && !statusError.value && !!runtime.value && d?.enabled && d.running &&
    (d.state === 'login' || (d.state === 'unknown' && d.width > 0 && d.height > 0) ||
      (d.state === 'chat' && (keytoolRunning.value || imagekeyRunning.value)))
})
const live = computed(() => needLive.value && !collapsed.value)
const locked = computed(() => busy.value || clicking.value || !natural.value.w || frameStale.value || viewOnly.value)
watch(needLive, needed => { if (!needed) collapsed.value = false })
watch(() => live.value && windowKey(desktopStatus.value), key => {
  clearTimeout(clickTimer)
  if (key) refreshShot()
  else { clear(); enlarged.value = false }
})
// 扫描一轮可能就要数秒，若只靠 2 秒轮询返回的 started_at 计算，秒数会跳着走；
// 用本地时钟每秒自增，再与后端起点对齐，才能给出平滑的已等待时长。
const SCAN_LIMIT_SECONDS = 600
const scanLimitMin = SCAN_LIMIT_SECONDS / 60
let tickTimer = null
const scanStartedAt = computed(() => {
  const started = Number(imagekey.value.started_at) || 0
  if (!imagekeyRunning.value) return 0
  return started > 0 ? started * 1000 : 0
})
const scanElapsedText = computed(() => {
  if (!imagekeyRunning.value) return '00:00'
  if (!scanStartedAt.value) return '刚刚开始'
  const seconds = Math.max(0, Math.floor((nowTick.value - scanStartedAt.value) / 1000))
  const mm = String(Math.floor(seconds / 60)).padStart(2, '0')
  const ss = String(seconds % 60).padStart(2, '0')
  return `已等待 ${mm}:${ss}`
})
const chipText = (state) => ({ idle: '待开始', running: '进行中', ok: '已完成', failed: '未通过', cancelled: '已取消' }[state] || state)
function shortWxid(id) { return !id ? '未知' : id.length > 12 ? `${id.slice(0, 8)}…${id.slice(-3)}` : id }
async function loadStatus() {
  if (pending || disposed || document.hidden) return
  const controller = pending = new AbortController()
  const timeout = setTimeout(() => controller.abort(), 7000)
  const options = { silent: true, cache: 'no-store', signal: controller.signal }
  const [res, desktop] = await Promise.all([
    request('/api/wizard/status', options), request('/api/desktop/status', options),
  ])
  clearTimeout(timeout)
  if (pending !== controller) return
  pending = null
  desktopStatus.value = desktop.ok && desktop.data?.ok ? desktop.data : null
  desktopError.value = desktopStatus.value ? '' : desktop.data?.error || '暂时无法读取微信状态'
  if (!res.ok || !res.data?.ok || !res.data.steps?.disclaimer || typeof res.data.disclaimer_accepted !== 'boolean') {
    statusError.value = res.data?.error || '暂时无法确认接入进度，请检查面板连接。'
    return
  }
  statusError.value = ''
  wiz.value = res.data
  // 只在用户还没动过勾选时同步服务端状态；确认成功后重置，改由后端事实驱动。
  if (res.data.disclaimer_accepted) {
    accepted.value = true
    acceptedTouched = false
  } else if (!acceptedTouched) {
    accepted.value = false
  }
}
function invalidate() {
  pending?.abort()
  pending = null
  clearTimeout(clickTimer)
  clear()
}
function retry() {
  if (!runtime.value) refreshStatus(true)
  loadStatus()
}
async function call(path, body, okMsg) {
  if (busy.value || statusError.value) return false
  invalidate()
  busy.value = true
  const res = await post(path, body || {}, true)
  pending?.abort()
  pending = null
  busy.value = false
  if (res.ok && res.data?.ok) { if (okMsg) toast(okMsg, 'success'); await loadStatus(); return true }
  toast(res.data?.error || `请求失败 (${res.status})`, 'error')
  await loadStatus()
  return false
}
const accept = () => call('/api/wizard/disclaimer', {}, '免责声明已确认')
const startDbkey = () => call('/api/wizard/dbkey/start', {}, '基础配置任务已启动')
const cancelDbkey = () => call('/api/wizard/dbkey/cancel')
const startImagekey = () => call('/api/wizard/imagekey/start', {}, '已开始扫描，请点开一张没看过的图片')
const cancelImagekey = () => call('/api/wizard/imagekey/cancel')
const runVerify = () => call('/api/wizard/verify')
async function resetWizard() {
  resetDialog.value = false
  if (!canReset.value) return
  await call('/api/wizard/reset', {}, '已重置进度，使用须知与配置已保留')
}
async function saveManual() {
  if (!manual.value.trim()) { toast('请先填入微信数据库口令', 'error'); return }
  if (await call('/api/wizard/dbkey/manual', { passphrase: manual.value })) manual.value = ''
}
async function startWeChat() {
  await call('/api/desktop/start')
}
async function stopWeChat() {
  stopDialog.value = false
  if (!canStop.value) return
  await call('/api/desktop/stop')
}
async function onClickShot(event) {
  if (locked.value || !live.value) return
  const src = imgUrl.value
  const error = await click(event)
  if (!live.value || disposed || document.hidden) return
  if (error) return toast(error, 'error')
  clickTimer = setTimeout(() => { if (live.value && src === imgUrl.value) refreshShot() }, 300)
}
function visibilityChanged() {
  if (document.hidden) { invalidate(); desktopStatus.value = null }
  else { nowTick.value = Date.now(); loadStatus() }
}
onMounted(() => {
  document.addEventListener('visibilitychange', visibilityChanged)
  loadStatus()
  tickTimer = setInterval(() => { nowTick.value = Date.now() }, 1000)
  timer = setInterval(async () => {
    if (pending || document.hidden) return
    const src = imgUrl.value
    await loadStatus()
    if (!disposed && autoRefresh.value && live.value && !clicking.value && src === imgUrl.value) refreshShot()
  }, 2000)
})
onBeforeUnmount(() => {
  disposed = true
  invalidate()
  clearInterval(timer)
  clearInterval(tickTimer)
  document.removeEventListener('visibilitychange', visibilityChanged)
})
</script>

<template>
  <div class="wiz-page" :class="{ enlarged }">
    <div v-if="statusError" role="alert" class="card wizard-offline">
      <span>{{ statusError }}</span><button class="btn btn-outline" @click="retry">重试</button>
    </div>
    <p v-else-if="!wiz" role="status">正在读取接入状态…</p>
    <template v-else>
      <details class="card terms-panel" :open="!authorized" :key="String(authorized)">
        <summary>使用须知与授权 <span v-if="authorized" class="ready">已确认</span></summary>
        <div class="terms"><p>本工具会读取并解密<strong>你自己这台电脑上</strong>已登录微信的本地数据库，用来把消息转给机器人。请确认：</p><ul><li>这是<strong>你自己的账号</strong>，或你已获得账号主人的明确同意；</li><li>你了解本工具不提供批量加人、自动营销等功能；</li><li>你自行承担使用它带来的账号风险与合规责任。</li></ul><p>口令使用 Windows DPAPI 加密保存在本机，不能在其他机器或 Windows 用户下使用。</p></div>
        <div v-if="!authorized" class="step-footer">
          <label class="chk"><input type="checkbox" v-model="accepted" @change="onAcceptedChange" />我已阅读并同意上述内容</label>
          <button class="btn" :disabled="busy || !accepted" @click="accept">确认并继续</button>
        </div>
      </details>
      <template v-if="authorized">
        <section class="card wizard-card">
          <div role="status">
            <h2 :class="{ ready: report.ready }">{{ report.title }}</h2>
            <p class="step-description">{{ report.hint }}</p>
          </div>
          <div v-if="desktopError || statusMeta.stale || !runtime" class="notice">
            {{ desktopError || '正在核对桥接状态' }}
            <button class="btn btn-outline btn-sm" @click="retry">重试</button>
          </div>
          <p v-if="desktopStatus?.error" class="err">{{ desktopStatus.error }}</p>
          <p v-if="dbKey.error" class="err">{{ dbKey.error }}</p>
          <dl class="facts">
            <div><dt>微信账号</dt><dd>{{ report.account ? shortWxid(report.account) : '待确认' }}</dd></div>
            <div><dt>基础配置</dt><dd><span :class="basicStatus.tone">{{ basicStatus.label }}</span> {{ dbKey.present && !report.matched ? shortWxid(dbKey.wxid) : '' }}</dd></div>
            <div><dt>桥接服务</dt><dd>{{ facts.bridge }}</dd></div>
            <div><dt>本地收件源</dt><dd>{{ facts.inbound }}</dd></div>
            <div><dt>OneBot 连接</dt><dd>{{ facts.ob }}</dd></div>
            <div><dt>发送窗口</dt><dd>{{ facts.window }}</dd></div>
          </dl>
          <p v-if="verify.state === 'failed'" class="err">数据库校验未通过。{{ verify.message || '请核对账号和本地收件源状态。' }}</p>
          <p v-if="dbkey.state === 'failed'" class="err">{{ dbkey.message || '最近一次配置未成功，请查看诊断信息。' }}</p>
          <div v-if="keytoolRunning" class="notice">
            <span>{{ report.loggedIn ? '基础配置任务仍在运行。' : dbkey.message || '基础配置进行中…' }}</span>
            <button class="btn btn-outline" :disabled="busy" @click="cancelDbkey">取消</button>
          </div>
          <button v-if="desktopStatus?.enabled && !desktopStatus.running && desktopStatus.exe_found" class="btn" :disabled="busy" @click="startWeChat">启动微信</button>
          <button v-if="needLive && collapsed" class="btn btn-outline" @click="collapsed = false">展开微信画面</button>
        </section>
        <aside v-if="live" class="card wizard-card" aria-label="微信画面">
          <div class="section-head"><h3>微信画面</h3>
            <div class="step-actions">
              <button class="btn btn-ghost btn-sm" :aria-pressed="enlarged" @click="enlarged = !enlarged">{{ enlarged ? '还原' : '放大' }}</button>
              <button class="btn btn-outline btn-sm" @click="collapsed = true">收起画面</button>
            </div>
          </div>
          <p class="hint">请核对画面中的账号。刷新时可能短暂切换桌面。</p>
          <div class="shot-wrap">
            <img v-if="imgUrl" :src="imgUrl" class="shot" alt="隔离桌面上的微信窗口" :aria-disabled="!!locked" @load="onImgLoad" @error="onImgError" @click="onClickShot" />
            <span v-else-if="shotError" role="alert" class="err">{{ shotError }}</span>
            <span v-else>{{ refreshing ? '正在加载画面…' : '尚未获取画面' }}</span>
          </div>
          <p role="status" class="hint frame-time">{{ clicking ? '正在核对窗口，请勿重复点击。' : natural.w && viewOnly ? '无法核对窗口或操作权限，当前画面仅供查看。' : natural.w && frameStale && !refreshing ? '画面已过期，请刷新后再点击。' : shotAt && !locked ? `更新于 ${shotAt}，点击会转发到微信。` : shotAt }}</p>
          <div class="step-footer">
            <label class="chk"><input type="checkbox" v-model="autoRefresh" />每 2 秒自动刷新画面</label>
            <button class="btn btn-outline btn-sm" :disabled="clicking" @click="refreshShot">刷新微信画面</button>
          </div>
        </aside>
        <section v-if="imagekeyRunning || verify.state === 'running'" class="card wizard-card">
          <div v-if="imagekeyRunning" class="notice"><span>{{ imagekey.message || '图片配置进行中…' }}　{{ scanElapsedText }}（上限 {{ scanLimitMin }} 分钟）</span><button class="btn btn-outline" :disabled="busy" @click="cancelImagekey">取消扫描</button></div>
          <p v-if="verify.state === 'running'">正在校验数据库访问…</p>
        </section>
        <section class="card options">
          <details :key="String(!!dbKey.present)" :open="!dbKey.present && !dbKey.error">
            <summary>基础配置 <span :class="basicStatus.tone">{{ basicStatus.label }}</span></summary>
            <fieldset :disabled="!canEdit">
              <div class="basic-actions">
                <button class="btn" :class="{ 'btn-outline': dbKey.present }" @click="requestChange('基础配置', startDbkey)"><AppIcon name="KeyRound" :size="14" />{{ keytoolRunning ? '取钥器运行中…' : dbKey.present ? '重新取钥' : '开始取钥' }}</button>
                <button class="advanced-toggle" :aria-expanded="showAdvanced" aria-controls="wizard-advanced" @click="showAdvanced = !showAdvanced">{{ showAdvanced ? '收起高级选项' : '高级选项' }}<AppIcon name="ChevronRight" :size="13" :class="{ rotated: showAdvanced }" /></button>
              </div>
              <div v-if="showAdvanced" id="wizard-advanced" class="advanced">
                <h4>高级定位选项</h4>
                <p>当前设置：<code>{{ manualRva ? '0x' + manualRva.toString(16) : '0（自动）' }}</code></p>
                <h4>手动填入口令</h4>
                <p>校验当前账号数据库成功后才会保存。</p>
                <div class="manual-row">
                  <input v-model="manual" class="input" type="password" aria-label="手动数据库口令" autocomplete="off" />
                  <button class="btn btn-outline" :disabled="!manual" @click="requestChange('基础配置', saveManual)">校验并保存</button>
                </div>
              </div>
            </fieldset>
          </details>
          <details class="image-options">
            <summary>图片支持（可选） <span :class="imageStatus.tone">{{ imageStatus.label }}</span></summary>
            <p id="image-hint" class="step-description">{{ imageHint }}</p>
            <p v-if="imagekey.state === 'failed' && !imagekeyRunning" class="err">上次扫描未成功。请以当前配置的验证结果为准。</p>
            <button class="btn btn-outline" aria-describedby="image-hint"
              :disabled="!canEdit || !report.matched || report.imageState === 'conflict'"
              @click="requestChange('图片支持', startImagekey)">
              <AppIcon name="Eye" :size="14" />{{ imagekeyRunning ? '正在扫描…' : imageKey.present ? '重新扫描' : '开始扫描' }}
            </button>
          </details>
          <details class="diagnostics">
            <summary>诊断信息与维护</summary>
            <h3>最近任务</h3>
            <p class="step-description">这里只记录任务结果。当前能否收发消息，请看上方接入状态。</p>
            <dl class="results">
              <div v-for="(label, name) in diagnostics" :key="name">
                <dt>{{ label }}</dt>
                <dd :class="{ ready: step(name).state === 'ok', failed: step(name).state === 'failed', pending: step(name).state === 'running' }">{{ step(name).state === 'idle' ? '暂无记录' : chipText(step(name).state) }}</dd>
              </div>
              <div v-if="dbKey.dll_version"><dt>保存配置时的微信版本</dt><dd class="mono">{{ dbKey.dll_version }}</dd></div>
            </dl>
            <div class="maintenance-row">
              <p class="step-description">{{ !report.matched ? '请先确认登录账号与基础配置一致。' : '校验本机数据库能否访问，不会发送消息。' }}</p>
              <button class="btn btn-outline" :disabled="!canEdit || !report.matched" @click="runVerify">校验数据库访问</button>
            </div>
            <h3>维护操作</h3>
            <p v-if="activeTask" class="step-description pending">请等待当前任务结束，或先取消任务。</p>
            <div class="maintenance-row">
              <p class="step-description">清空步骤记录和日志，保留授权与已保存的配置。</p>
              <button class="btn btn-outline" :disabled="!canReset" @click="resetDialog = true">重置进度</button>
            </div>
            <div v-if="desktopStatus?.enabled && desktopStatus.running" class="maintenance-row">
              <p class="step-description">关闭隔离桌面上的微信，消息收发会中断。</p>
              <button class="btn btn-outline-danger" :disabled="!canStop" @click="stopDialog = true">结束微信</button>
            </div>
          </details>
        </section>
      </template>
    </template>
    <ConfirmDialog
      :open="!!replaceDialog"
      :title="`重新配置${replaceDialog?.section || ''}`"
      message="保存新配置会替换这项已有配置。请先核对当前微信账号，确定继续吗？"
      confirm-text="确认重新配置"
      :danger="true"
      @cancel="replaceDialog = null"
      @confirm="confirmChange"
    />
    <ConfirmDialog
      :open="resetDialog"
      title="重置接入向导进度"
      message="只清空步骤状态和日志，保留使用须知的确认记录与已保存的配置。确定重置吗？"
      confirm-text="重置进度"
      :danger="true"
      @cancel="resetDialog = false"
      @confirm="resetWizard"
    />
    <ConfirmDialog
      :open="stopDialog"
      title="结束隔离桌面上的微信"
      message="这会关闭隔离桌面上的微信，打断登录和消息收发。确定结束吗？"
      confirm-text="结束微信"
      :danger="true"
      @cancel="stopDialog = false"
      @confirm="stopWeChat"
    />
  </div>
</template>

<style scoped>
.wiz-page { display:flex; flex-direction:column; gap:16px; max-width:860px; margin:auto; overflow-wrap:anywhere; }
.wiz-page.enlarged { max-width:1200px; }
.wizard-card, .wizard-offline { padding:20px; box-shadow:none; }
h2 { font-size:19px; font-weight:600; margin-bottom:6px; }
.wiz-page .ready { color:var(--success); }
.wiz-page .pending { color:var(--warning); }
.wiz-page .failed { color:var(--danger); }
.notice, .wizard-offline { display:flex; gap:12px; align-items:center; justify-content:space-between; flex-wrap:wrap; }
.notice { margin-top:10px; }
.facts { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:16px; margin:18px 0 8px; }
dt, summary span { color:var(--muted); font-size:12px; font-weight:400; }
dd { margin:3px 0; font-weight:500; }
.options, .terms-panel { padding:0 20px; box-shadow:none; }
.options details + details { border-top:1px solid var(--border); }
summary { cursor:pointer; padding:16px 0; font-weight:600; }
summary span { float:right; }
details[open] { padding-bottom:16px; }
fieldset { border:none; min-width:0; padding:0; margin:0; }
.hint, .err { margin:8px 0; }
.shot-wrap { display:flex; align-items:center; justify-content:center; height:max(150px, 48svh); margin:12px 0; background:var(--inset); border-radius:8px; }
.shot { max-width:100%; max-height:100%; cursor:crosshair; }
.enlarged .shot-wrap { height:auto; min-height:48svh; }
.enlarged .shot { max-height:none; width:100%; }
.frame-time { min-height:1lh; font-variant-numeric:tabular-nums; }
.shot[aria-disabled=true] { cursor:not-allowed; }

.terms { font-size:12px; line-height:1.9; }
.terms strong { font-weight:600; color:var(--text-strong); }
.terms p:last-child { color:var(--muted); font-size:11px; }
.terms ul { margin:8px 0 12px; padding-left:20px; }
.basic-actions, .step-footer { display:flex; align-items:center; justify-content:space-between; gap:12px; }
.step-footer, .image-options > .btn { margin-top:12px; }
.step-actions { display:flex; gap:8px; flex-wrap:wrap; }
.step-description { font-size:12px; line-height:1.8; color:var(--muted); }
.advanced-toggle { display:flex; align-items:center; gap:4px; min-height:24px; padding:0 4px; border:0; border-radius:4px; background:transparent; color:var(--muted); font-size:11px; cursor:pointer; }
.advanced-toggle:hover { color:var(--text-strong); }
.advanced-toggle .rotated { transform:rotate(90deg); }
.advanced { margin-top:16px; padding:15px; border:1px dashed var(--border-strong); border-radius:8px; }
.advanced h4 { font-size:11px; font-weight:500; }
.advanced h4:not(:first-child) { margin-top:16px; }
.advanced p { margin-top:5px; color:var(--muted); font-size:11px; line-height:1.7; }
.manual-row { display:flex; gap:9px; margin-top:10px; }
.diagnostics h3 { font-size:13px; font-weight:600; margin-bottom:4px; }
.diagnostics h3:not(:first-of-type) { margin-top:24px; }
.results { display:grid; gap:8px; margin:12px 0 16px; padding:12px 16px; border-radius:8px; background:var(--inset); }
.results div, .maintenance-row { display:flex; align-items:center; justify-content:space-between; gap:12px; }
.results dd { margin:0; font-size:12px; font-variant-numeric:tabular-nums; }
.maintenance-row + .maintenance-row, .diagnostics h3 + .maintenance-row { margin-top:12px; }
.maintenance-row .btn { min-width:128px; }
@media(max-width:767px) {
  .facts { grid-template-columns:repeat(2,minmax(0,1fr)); }
  .wizard-card { padding:16px; }
  .basic-actions, .step-footer { flex-wrap:wrap; }
  .manual-row { flex-direction:column; }
  .options, .terms-panel { padding-inline:16px; }
  .maintenance-row { flex-direction:column; align-items:flex-start; gap:8px; }
  .maintenance-row + .maintenance-row { margin-top:16px; }
  .maintenance-row .btn { width:100%; }
}
</style>
