<script setup>
import { ref, computed, watch, onMounted } from 'vue'
import AppIcon from '../AppIcon.vue'
import PasswordInput from '../PasswordInput.vue'
import ConfirmDialog from '../ConfirmDialog.vue'
import SectionFoot from './SectionFoot.vue'
import { useSettingsLock, useSettingsSave } from '../../composables/useSettingsSave'
import { get, post } from '../../api'
import { toast } from '../../store'

const props = defineProps({
  cfg: { type: Object, required: true },
  baseline: { type: Object, required: true },
  listenDirty: Boolean,
  active: { type: Boolean, default: true },
})
const emit = defineEmits(['reload', 'commit', 'dirty', 'restore-failed'])

// 证书文件是否真的在盘上、当前监听在哪，只有服务端自己知道，配置接口答不了，所以读 /api/status。
const webui = ref({})
async function loadStatus() {
  const res = await get('/api/status', true)
  webui.value = res.ok && res.data?.ok !== false ? res.data?.webui || {} : {}
}
onMounted(() => { loadStatus(); loadAutostart() })
watch(() => props.active, (on) => { if (on) { loadStatus(); loadAutostart() } })

const writing = useSettingsLock()
const restartFrom = ref('')
const restartHint = '请从托盘菜单选择「重启桥接」，再用新地址打开面板。'

// ---------- 面板访问 ----------

const pwEnabled = ref(!!props.cfg.webui_password_set)
const pwNew = ref('')
const { saving: pwSaving, saved: pwSaved, save: savePassword } = useSettingsSave()
watch(() => props.cfg.webui_password_set, (set) => { pwEnabled.value = !!set })
const pwDirty = computed(() => pwEnabled.value !== !!props.cfg.webui_password_set || !!pwNew.value)
// 清密码要顺带收回监听：绑在所有网卡上时，后端不许留「0.0.0.0 + 无密码」，
// 硬这么干的话重启后面板直接拒绝启动。
const clearDialog = ref(false)
const clearingOpenBind = computed(() => !pwEnabled.value && [props.baseline.web_bind_host, props.cfg.web_bind_host].includes('0.0.0.0'))

async function applyPassword() {
  let payload
  if (!pwEnabled.value) {
    if (clearingOpenBind.value) { clearDialog.value = true; return }
    payload = { webui_password_clear: true }
  } else if (pwNew.value) {
    if (pwNew.value.length < 6) { toast('密码至少 6 位', 'error'); return }
    payload = { webui_password: pwNew.value }
  } else if (!props.cfg.webui_password_set) { toast('请输入面板密码', 'error'); return }
  else return
  if (await savePassword(payload)) {
    pwNew.value = ''
    emit('reload')
  }
}

async function clearPasswordAndBind() {
  clearDialog.value = false
  if (await savePassword({ webui_password_clear: true, web_bind_host: '127.0.0.1' })) {
    props.cfg.web_bind_host = '127.0.0.1'
    pwNew.value = ''
    emit('reload')
  }
}

// ---------- 服务监听 ----------

const { saving: listenSaving, saved: listenSaved, save: saveListenConfig } = useSettingsSave()

function listenPayload() {
  return {
    web_port: Number(props.cfg.web_port) || 0,
    web_bind_host: props.cfg.web_bind_host || '127.0.0.1',
  }
}
async function saveListen() {
  restartFrom.value = ''
  const payload = listenPayload()
  if (await saveListenConfig(payload)) {
    emit('commit', payload)
    restartFrom.value = 'listen'
    loadStatus()
  }
}
function onListenInput() { restartFrom.value = '' }

// 监听地址要对外开放时，先得有一道门：没有密码就只让本机连。
const canOpenBind = computed(() => !!props.cfg.webui_password_set || props.cfg.web_bind_host === '0.0.0.0')

// ---------- HTTPS ----------

const certPem = ref('')
const keyPem = ref('')
const { saving: tlsSaving, saved: tlsSaved, save: saveTlsConfig } = useSettingsSave()
const installed = computed(() => !!(webui.value.tls_cert_set && webui.value.tls_key_set))
const certDirty = computed(() => !!certPem.value.trim() || !!keyPem.value.trim() || props.cfg.webui_tls !== props.baseline.webui_tls)
watch([pwDirty, certDirty], ([password, tls]) => {
  emit('dirty', [password && '面板访问', tls && 'HTTPS 证书'].filter(Boolean))
})
const canToggleTls = computed(() => installed.value || (!!certPem.value.trim() && !!keyPem.value.trim()))

async function saveTls() {
  restartFrom.value = ''
  const payload = { webui_tls: !!props.cfg.webui_tls }
  if (certPem.value.trim() || keyPem.value.trim()) {
    payload.webui_tls_cert = certPem.value.trim()
    payload.webui_tls_key = keyPem.value.trim()
  }
  if (await saveTlsConfig(payload)) {
    certPem.value = ''
    keyPem.value = ''
    emit('commit', { webui_tls: payload.webui_tls })
    restartFrom.value = 'tls'
    await loadStatus()
  }
}

// ---------- 开机启动 ----------

const autostart = ref({ enabled: false, command: '', candidate_command: '', reason: '' })
const autostartBusy = ref(false)
const autostartError = ref('')
const staleCommand = computed(() => autostart.value.enabled && !autostart.value.matches)

async function loadAutostart() {
  if (autostartBusy.value) return
  autostartBusy.value = true
  const res = await get('/api/autostart', true)
  autostartBusy.value = false
  if (res.ok && res.data?.ok === true && typeof res.data.enabled === 'boolean') {
    autostart.value = res.data
    autostartError.value = ''
  } else {
    autostartError.value = '无法确认开机启动状态，请重新打开此分区。'
  }
}

async function toggleAutostart(event) {
  const want = event.target.checked
  autostartError.value = ''
  autostartBusy.value = true
  const res = await post('/api/autostart', { enabled: want })
  autostartBusy.value = false
  if (!res.ok || res.data?.ok !== true || typeof res.data.enabled !== 'boolean') {
    event.target.checked = autostart.value.enabled
    autostartError.value = '设置失败：' + (res.data?.error || `HTTP ${res.status}`)
    return
  }
  autostart.value = res.data
  event.target.checked = res.data.enabled
  if (want !== res.data.enabled || staleCommand.value) {
    autostartError.value = '开机启动登记与预期不符，请核对启动命令。'
    return
  }
  toast(want ? '已设置开机自启' : '已取消开机自启', 'success')
}

// ---------- 备份与恢复 ----------

const exportSensitive = ref(false)
const restoreSensitive = ref(false)
const backupMsg = ref('')
const restoreMsg = ref('')
const pending = ref(null)
const readingBackup = ref(false)
const filePicker = ref(null)

function stamp() {
  return new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')
}

async function exportBackup() {
  backupMsg.value = ''
  const res = await get('/api/config/backup?include_sensitive=' + (exportSensitive.value ? 1 : 0))
  if (!res.ok || !res.data || !res.data.config) {
    backupMsg.value = '导出失败：' + (res.data?.error || `HTTP ${res.status}`)
    return
  }
  const blob = new Blob([JSON.stringify(res.data, null, 2)], { type: 'application/json' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = `flandora-config-${stamp()}.json`
  link.click()
  URL.revokeObjectURL(url)
  const excluded = res.data.excluded_sensitive || []
  backupMsg.value = `已导出 ${Object.keys(res.data.config).length} 项配置`
    + (excluded.length ? `，不含 ${excluded.join('、')}` : '，包含令牌与密码')
}

function pickBackup() { filePicker.value?.click() }

async function onBackupChosen(event) {
  const file = event.target.files && event.target.files[0]
  event.target.value = ''
  if (!file || writing.value || readingBackup.value || pending.value) return
  readingBackup.value = true
  restoreMsg.value = ''
  let parsed
  try {
    parsed = JSON.parse(await file.text())
  } catch {
    restoreMsg.value = '文件格式无效，请选择 JSON 文件。'
    return
  } finally {
    readingBackup.value = false
  }
  if (!props.active) return
  const config = parsed?.config
  if (!config || typeof config !== 'object' || Array.isArray(config) || !Object.keys(config).length) {
    restoreMsg.value = '备份中的 config 必须是非空对象，请重新选择 Flandora 配置备份。'
    return
  }
  pending.value = { config, include_sensitive: restoreSensitive.value ? 1 : 0 }
}

async function applyRestore() {
  const body = pending.value
  pending.value = null
  if (!body) return
  if (writing.value) {
    restoreMsg.value = '正在保存配置，请稍后重新选择备份。'
    return
  }
  writing.value = true
  let res
  try {
    res = await post('/api/config/restore', body, true)
  } finally {
    writing.value = false
  }
  const data = res.data
  const ignored = Array.isArray(data?.ignored_keys) ? data.ignored_keys : []
  const ignoredMsg = ignored.length ? ` 已忽略：${ignored.join('、')}。` : ''
  if (!res.ok || data?.ok !== true || !Array.isArray(data.restored) || !data.restored.length
      || !Array.isArray(data.restart_required) || typeof data.backup_name !== 'string' || !data.backup_name.trim()) {
    restoreMsg.value = (data?.error ? `恢复失败：${data.error}` : '无法确认恢复和备份结果，请先核对当前配置。') + ignoredMsg
    toast('未能确认配置恢复成功，请查看恢复结果。', 'error')
    emit('restore-failed')
    return
  }
  restoreMsg.value = `已恢复 ${data.restored.length} 项配置，原配置已备份至 ${data.backup_name}。`
    + ignoredMsg + (data.password_restored ? '面板密码已恢复，请重新登录。' : '')
  if (ignored.length) toast(`已忽略 ${ignored.length} 项配置，请查看恢复结果。`, 'warning')
  else toast('配置已恢复', 'success')
  if (data.restart_required.length) restartFrom.value = 'restore'
  else if (restartFrom.value === 'restore') restartFrom.value = ''
  emit('reload')
  await loadStatus()
}
</script>

<template>
  <div class="access-section">
    <section class="card settings-section" aria-labelledby="access-autostart-heading">
      <div class="section-head">
        <h3 id="access-autostart-heading" class="card-title">开机启动</h3>
        <AppIcon name="Zap" :size="19" />
      </div>
      <label class="check-label">
        <input type="checkbox" :checked="autostart.enabled" :disabled="autostartBusy || (!autostart.enabled && !autostart.candidate_command)" @change="toggleAutostart" />
        登录 Windows 后自动启动 Flandora
      </label>
      <details v-if="autostart.command || autostart.candidate_command" :open="staleCommand" class="autostart-command">
        <summary>启动命令</summary>
        <p v-if="autostart.enabled">已登记：<code class="mono">{{ autostart.command }}</code></p>
        <p v-if="autostart.candidate_command && !autostart.matches">当前候选：<code class="mono">{{ autostart.candidate_command }}</code></p>
      </details>
      <p v-if="autostart.reason || staleCommand" class="hint hint-below" role="status">{{ autostart.reason || '已登记的命令与当前管理器不一致。' }}<template v-if="staleCommand && !autostart.candidate_command">仍可取消旧登记。</template></p>
      <p v-if="autostartError" class="autostart-error">{{ autostartError }}</p>
    </section>

    <section class="card settings-section" aria-labelledby="access-password-heading">
      <div class="section-head">
        <h3 id="access-password-heading" class="card-title">面板访问</h3>
        <AppIcon name="KeyRound" :size="19" />
      </div>
      <div class="grid-2">
        <div class="field">
          <label class="check-label"><input type="checkbox" v-model="pwEnabled" /> 启用密码登录</label>
          <PasswordInput v-if="pwEnabled" id="webui-password" v-model="pwNew" :placeholder="cfg.webui_password_set ? '留空保留原密码' : '至少 6 位'" />
          <p v-if="cfg.webui_password_set && pwEnabled" class="hint">修改密码后，其他浏览器需重新登录。</p>
        </div>
      </div>
      <SectionFoot :saving="pwSaving" :saved="pwSaved && !pwDirty" :disabled="!pwDirty" label="保存密码" @save="applyPassword" />
    </section>

    <section class="card settings-section" aria-labelledby="access-listen-heading">
      <div class="section-head">
        <h3 id="access-listen-heading" class="card-title">服务监听</h3>
        <AppIcon name="Server" :size="19" />
      </div>
      <div class="grid-2">
        <div class="field">
          <label for="web-port">Web 面板端口</label>
          <input id="web-port" v-model.number="cfg.web_port" class="input" type="number" min="1" max="65535" @input="onListenInput" />
        </div>
        <div class="field">
          <span class="field-label">绑定地址</span>
          <label class="radio-label"><input type="radio" name="bind-host" value="127.0.0.1" v-model="cfg.web_bind_host" @change="onListenInput" /> 仅本机 127.0.0.1</label>
          <label class="radio-label"><input type="radio" name="bind-host" value="0.0.0.0" v-model="cfg.web_bind_host" :disabled="!canOpenBind" @change="onListenInput" /> 所有网卡 0.0.0.0</label>
          <p v-if="!canOpenBind" class="hint">设置面板密码后可选。</p>
        </div>
      </div>
      <p class="hint hint-below">当前监听：{{ webui.host && webui.port ? `${webui.host}:${webui.port}` : '待确认' }}</p>
      <p v-if="restartFrom === 'listen'" class="restart-row" role="status">监听设置已保存。{{ restartHint }}</p>
      <SectionFoot :saving="listenSaving" :saved="listenSaved && !listenDirty" label="保存监听" :hint="restartFrom === 'listen' ? '' : '从托盘重启桥接后生效'" @save="saveListen" />
    </section>

    <section class="card settings-section" aria-labelledby="access-tls-heading">
      <div class="section-head">
        <h3 id="access-tls-heading" class="card-title">HTTPS 证书</h3>
        <AppIcon name="Lock" :size="19" />
      </div>
      <p class="cert-state" :class="installed ? 'ok' : 'missing'">
        <AppIcon :name="installed ? 'CircleCheck' : 'CircleAlert'" :size="15" />
        {{ installed ? '证书已配置' : webui.tls_cert_set === false || webui.tls_key_set === false ? '证书未配置' : '证书状态待确认' }}<span v-if="webui.tls"> · HTTPS 已生效</span>
      </p>
      <label class="check-label"><input type="checkbox" v-model="cfg.webui_tls" :disabled="!canToggleTls" /> 启用 HTTPS</label>
      <div class="grid-2">
        <div class="field">
          <label for="tls-cert">证书 PEM</label>
          <textarea id="tls-cert" v-model="certPem" class="input mono" rows="4" placeholder="-----BEGIN CERTIFICATE-----"></textarea>
        </div>
        <div class="field">
          <label for="tls-key">私钥 PEM</label>
          <textarea id="tls-key" v-model="keyPem" class="input mono" rows="4" placeholder="-----BEGIN PRIVATE KEY-----"></textarea>
        </div>
      </div>
      <p class="hint hint-below">证书与私钥需同时填写。</p>
      <p v-if="restartFrom === 'tls'" class="restart-row" role="status">HTTPS 设置已保存。{{ restartHint }}</p>
      <SectionFoot :saving="tlsSaving" :saved="tlsSaved && !certDirty" :disabled="!certDirty" label="保存证书" :hint="restartFrom === 'tls' ? '' : '从托盘重启桥接后生效'" @save="saveTls" />
    </section>

    <section class="card settings-section" aria-labelledby="access-backup-heading">
      <div class="section-head">
        <h3 id="access-backup-heading" class="card-title">配置备份与恢复</h3>
        <AppIcon name="Download" :size="19" />
      </div>
      <div class="backup-block">
        <label class="check-label"><input type="checkbox" v-model="exportSensitive" /> 导出时包含令牌与密码</label>
        <p v-if="exportSensitive" class="hint hint-below">备份含敏感信息，请勿分享。</p>
        <button type="button" class="btn btn-outline btn-sm" @click="exportBackup"><AppIcon name="Download" :size="14" />导出备份</button>
        <p v-if="backupMsg" class="backup-msg">{{ backupMsg }}</p>
      </div>
      <div class="backup-block">
        <label class="check-label"><input type="checkbox" v-model="restoreSensitive" /> 同时恢复令牌与密码</label>
        <button type="button" class="btn btn-outline btn-sm" :disabled="readingBackup || !!pending || writing" @click="pickBackup"><AppIcon name="Upload" :size="14" />{{ readingBackup ? '正在读取…' : '从备份恢复' }}</button>
        <input ref="filePicker" class="file-input" type="file" accept=".json,application/json" @change="onBackupChosen" />
        <p v-if="restoreMsg" role="status" class="backup-msg">{{ restoreMsg }}</p>
      </div>
      <p v-if="restartFrom === 'restore'" class="restart-row" role="status">部分配置需要重启。{{ restartHint }}</p>
    </section>

    <ConfirmDialog
      :open="clearDialog"
      title="清除密码并限制为本机访问"
      message="密码将立即清除。请从托盘菜单选择「重启桥接」，使面板仅允许本机访问。"
      confirm-text="清除密码"
      :danger="true"
      @cancel="clearDialog = false"
      @confirm="clearPasswordAndBind"
    />
    <ConfirmDialog
      :open="!!pending"
      title="恢复配置"
      message="系统将先备份当前配置，再覆盖备份中包含的设置。其他设置不变。"
      confirm-text="恢复"
      @cancel="pending = null"
      @confirm="applyRestore"
    />
  </div>
</template>

<style scoped>
.access-section { display:flex; flex-direction:column; gap:16px; }
.check-label, .radio-label { display:flex; align-items:center; gap:8px; font-size:12px; color:var(--text); }
.check-label input, .radio-label input { width:15px; height:15px; accent-color:var(--primary-strong); }
.check-label + .grid-2 { margin-top:var(--field-gap); }
.radio-label:has(input:disabled) { color:var(--muted); }
.cert-state { display:flex; align-items:center; gap:7px; margin:4px 0 14px; font-size:12px; color:var(--muted); }
.cert-state > .app-icon { color:var(--primary-strong); }
.cert-state.missing > .app-icon { color:var(--warning); }
.mono { font-family:var(--mono, ui-monospace, monospace); font-size:11px; resize:vertical; }
.autostart-command { margin-top:12px; font-size:11px; color:var(--muted); line-height:1.7; word-break:break-all; }
.autostart-command summary { cursor:pointer; width:fit-content; }
.autostart-error { margin-top:9px; font-size:11px; color:var(--danger); line-height:1.7; word-break:break-all; }
.backup-block { padding:12px 14px; border:1px solid var(--border); border-radius:10px; background:var(--inset); }
.backup-block + .backup-block { margin-top:12px; }
.backup-block .btn { margin-top:10px; }
.backup-msg { margin-top:9px; font-size:11px; color:var(--muted); line-height:1.7; word-break:break-all; }
.file-input { display:none; }
.restart-row { display:flex; flex-wrap:wrap; align-items:center; gap:10px 14px; margin-top:14px; padding:11px 14px; border:1px solid var(--border); border-radius:10px; background:var(--inset); font-size:12px; color:var(--muted); }
@media(max-width:767px) {
  .radio-label, .check-label { min-height:44px; }
}
</style>
