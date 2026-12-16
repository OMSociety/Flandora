<script setup>
import { ref, computed, onMounted, watch } from 'vue'
import AppIcon from '../AppIcon.vue'
import ConfirmDialog from '../ConfirmDialog.vue'
import SectionFoot from './SectionFoot.vue'
import { useSettingsSave } from '../../composables/useSettingsSave'
import { get, post } from '../../api'
import { toast } from '../../store'

const props = defineProps({
  cfg: { type: Object, required: true },
  logDirty: Boolean,
  active: { type: Boolean, default: true },
})
const emit = defineEmits(['commit'])

// 占用多少、盘上还剩哪些文件，只有服务端数得出来，所以整块从 /api/storage 读。
const stats = ref(null)
const loadError = ref('')
const cleanMsg = ref('')
const cleanWarning = ref(false)
const busy = ref('')
const pending = ref(null)
const locked = computed(() => !!busy.value || !!pending.value)

// 确认期间保留这一次的请求参数。写入和随后的重新统计共用一个锁，不排队补发。
async function runTask(label, task) {
  if (locked.value) {
    toast(busy.value ? `正在${busy.value}，请稍后再试。` : '请先确认或取消当前操作。', 'info')
    return
  }
  busy.value = label
  try {
    await task()
  } finally {
    busy.value = ''
  }
}

function confirmTask() {
  const task = pending.value
  pending.value = null
  task?.submit()
}

async function loadStorage() {
  const res = await get('/api/storage')
  if (res.ok && res.data && res.data.ok !== false) {
    stats.value = res.data
    loadError.value = ''
  } else {
    stats.value = null
    loadError.value = res.data?.error || (res.status ? `HTTP ${res.status}` : '无法连接桥接服务')
  }
}
function refresh() {
  if (!locked.value) runTask('统计存储占用', loadStorage)
}
onMounted(refresh)
watch(() => props.active, (on) => {
  if (on) refresh()
  else pending.value = null
})

function fmtBytes(bytes) {
  const n = Number(bytes) || 0
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  if (n < 1024 * 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)} MB`
  return `${(n / 1024 / 1024 / 1024).toFixed(2)} GB`
}

function fmtDay(seconds) {
  if (!seconds) return '—'
  const d = new Date(seconds * 1000)
  const pad = (x) => String(x).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}

function databaseCount(db) {
  if (db.status === 'missing') return '未创建'
  if (db.status === 'uninitialized') return '未初始化'
  if (db.status === 'error') return '读取失败'
  return `${db.rows} 条`
}

const archiveReady = computed(() => stats.value?.messages.status === 'ready')
const archiveSpan = computed(() => {
  const m = stats.value?.messages
  if (!m || !m.rows || !m.oldest || !m.newest) return ''
  const first = fmtDay(m.oldest)
  const last = fmtDay(m.newest)
  return first === last ? first : `${first} 至 ${last}`
})

// ---------- 清理 ----------

// 只有「删了会有代价」的两类才多问一句：清理解密缓存会让收件卡一下，
// 更新暂存里可能躺着已经下载好的更新包。图片缓存与历史日志删了没有代价，直接做。
const CLEAN_CARDS = {
  wx_cache: {
    title: '清理微信数据缓存',
    message: '清理不会删除微信聊天记录。重建缓存期间，收件可能延迟。',
  },
  updates: {
    title: '清空更新暂存',
    message: '将删除更新包、下载登记和解包暂存，安装前需重新下载。保留回滚备份、更新日志和结果。',
  },
}
const cleanLabels = {
  images: '清理图片缓存', wx_cache: '清理微信数据缓存', updates: '清空更新暂存',
  old_logs: '清理历史日志', rotate_log: '轮转日志',
}

function askClean(target) {
  if (locked.value) return
  const submit = () => runTask(cleanLabels[target], () => runClean(target))
  const card = CLEAN_CARDS[target]
  if (!card) return submit()
  pending.value = { ...card, confirmText: '清理', submit }
}

async function runClean(target) {
  cleanMsg.value = ''
  cleanWarning.value = false
  const { ok, data, status } = await post('/api/storage/clean', { target }, true)
  const rotating = target === 'rotate_log'
  const partial = data?.partial === true
  const failed = data?.ok !== true || (rotating && data.redecrypt_error)
  if (!ok || (failed && !partial)) {
    cleanMsg.value = (rotating ? '日志轮转失败：' : '清理失败：')
      + (data?.error || data?.redecrypt_error || (status ? `HTTP ${status}` : '无法连接桥接服务'))
    toast(cleanMsg.value, 'error')
    return
  }
  const counts = `已删除 ${data.removed_files} 个文件，释放 ${fmtBytes(data.freed_bytes)}。`
    + (data.note ? ` ${data.note}` : '')
  if (partial || data.warning || data.redecrypt_error) {
    cleanWarning.value = true
    const warning = data.warning || data.redecrypt_error || '请检查运行日志。'
    cleanMsg.value = `清理未全部完成。${counts} ${warning}`
    toast(`清理未全部完成：${warning}`, 'warning', 6500)
  } else if (rotating) {
    toast(data.note || '日志已轮转', 'info')
  } else {
    cleanMsg.value = counts
    toast(`清理完成，释放 ${fmtBytes(data.freed_bytes)}`, 'success')
  }
  await loadStorage()
}

// ---------- 日志策略 ----------

const { saving: logSaving, saved: logSaved, save: saveLogConfig } = useSettingsSave()

const logProblem = computed(() => {
  const { log_max_mb: mb, log_backup_count: count } = props.cfg
  if (!Number.isInteger(mb) || mb < 1 || mb > 1024) return '单份上限应为 1–1024 MB，请输入整数。'
  if (!Number.isInteger(count) || count < 1 || count > 20) return '保留份数应为 1–20，请输入整数。'
  return ''
})
function saveLogPolicy() {
  if (logProblem.value) return toast(logProblem.value, 'error')
  const { log_max_mb, log_backup_count } = props.cfg
  const payload = { log_max_mb, log_backup_count }
  runTask('保存日志策略', async () => {
    if (await saveLogConfig(payload)) {
      emit('commit', payload)
      await loadStorage()
    }
  })
}

// ---------- 消息存档 ----------

const pruneDays = ref(30)
const archiveMsg = ref('')
function requestArchive(action) {
  if (locked.value || !archiveReady.value) return
  if (action === 'vacuum') return runTask('压缩数据库', () => archiveAction({ action }))
  if (!stats.value?.messages.rows) return
  const days = pruneDays.value
  const prune = action === 'prune'
  if (prune && (!Number.isInteger(days) || days < 1 || days > 3650)) {
    return toast('保留天数应为 1–3650，请输入整数。', 'error')
  }
  const body = prune ? { action, days } : { action }
  pending.value = {
    title: prune ? '按天数清理消息存档' : '清空整个消息存档',
    message: (prune ? `将删除 ${days} 天前的全部存档记录。` : '将删除全部存档记录。')
      + '删除后，客户端将无法查询这些消息的原文。消息 ID 映射不受影响。',
    confirmText: prune ? '清理' : '清空',
    submit: () => runTask(prune ? '清理旧记录' : '清空存档', () => archiveAction(body)),
  }
}

async function archiveAction(body) {
  const { action } = body
  archiveMsg.value = ''
  const res = await post('/api/storage/messages', body, true)
  if (!res.ok || res.data?.ok !== true) {
    archiveMsg.value = '操作失败：' + (res.data?.error || (res.status ? `HTTP ${res.status}` : '无法连接桥接服务'))
    toast(archiveMsg.value, 'error')
    return
  }
  const data = res.data
  if (action === 'prune') {
    archiveMsg.value = `已删除 ${data.days} 天前的记录 ${data.removed_rows} 条，剩余 ${data.rows} 条。`
  } else if (action === 'clear') {
    archiveMsg.value = `存档已清空，共删除 ${data.removed_rows} 条记录。`
  } else {
    archiveMsg.value = `数据库已压缩，释放 ${fmtBytes(data.freed_bytes)}。`
  }
  toast('消息存档已处理', 'success')
  await loadStorage()
}
</script>

<template>
  <div class="storage-section">
    <section class="card settings-section" aria-labelledby="storage-overview-heading">
      <div class="section-head">
        <h3 id="storage-overview-heading" class="card-title">存储占用</h3>
        <button type="button" class="btn btn-outline btn-sm" :disabled="locked" @click="refresh">
          <AppIcon name="RefreshCw" :size="14" />重新统计
        </button>
      </div>

      <p v-if="loadError" class="load-note">统计失败：{{ loadError }}</p>
      <div v-else-if="!stats" class="load-note">正在统计…</div>
      <template v-else>
        <div class="stat-grid">
          <div class="stat">
            <span class="stat-label">数据目录总量</span>
            <strong class="stat-value">{{ fmtBytes(stats.total_bytes) }}</strong>
            <span class="stat-meta">{{ stats.total_files }} 个文件 · 其它 {{ fmtBytes(stats.other_bytes) }}</span>
          </div>
          <div class="stat">
            <span class="stat-label">日志</span>
            <strong class="stat-value">{{ fmtBytes(stats.logs.bytes) }}</strong>
            <span class="stat-meta">历史 {{ stats.logs.rotated_files }} 份 {{ fmtBytes(stats.logs.rotated_bytes) }} · 上限 {{ stats.logs.max_mb }} MB × {{ stats.logs.backup_count }}</span>
          </div>
          <div class="stat">
            <span class="stat-label">消息存档</span>
            <strong class="stat-value">{{ databaseCount(stats.messages) }}</strong>
            <span class="stat-meta">{{ fmtBytes(stats.messages.bytes) }}<template v-if="archiveReady"> · {{ archiveSpan || '暂无记录' }}</template></span>
            <span class="stat-meta">消息 ID 映射：{{ databaseCount(stats.msg_ids) }} · {{ fmtBytes(stats.msg_ids.bytes) }}</span>
          </div>
          <div class="stat">
            <span class="stat-label">图片缓存</span>
            <strong class="stat-value">{{ fmtBytes(stats.images.bytes) }}</strong>
            <span class="stat-meta">{{ stats.images.files }} 张图片</span>
          </div>
          <div class="stat">
            <span class="stat-label">微信数据缓存</span>
            <strong class="stat-value">{{ fmtBytes(stats.wx_cache.bytes) }}</strong>
            <span class="stat-meta">{{ stats.wx_cache.files }} 个文件</span>
          </div>
          <div class="stat">
            <span class="stat-label">更新目录</span>
            <strong class="stat-value">{{ fmtBytes(stats.updates.bytes) }}</strong>
            <span class="stat-meta">{{ stats.updates.files }} 个文件</span>
          </div>
        </div>
        <p v-if="stats.wx_cache.external" class="hint hint-below">外置缓存共 {{ fmtBytes(stats.external_bytes) }}（含图片和微信数据），不计入数据目录总量。</p>
        <p class="path-hint mono">{{ stats.data_dir }}<span v-if="stats.generated_at"> · 统计于 {{ stats.generated_at }}</span></p>
      </template>
    </section>

    <section class="card settings-section" aria-labelledby="storage-log-heading">
      <div class="section-head">
        <h3 id="storage-log-heading" class="card-title">日志策略</h3>
        <button type="button" class="btn btn-outline btn-sm" :disabled="locked" @click="askClean('rotate_log')">
          <AppIcon name="RotateCcw" :size="14" />立即轮转
        </button>
      </div>
      <div class="grid-2">
        <div class="field">
          <label for="log-max-mb">单份上限（MB）</label>
          <input id="log-max-mb" v-model.number="cfg.log_max_mb" class="input" type="number" min="1" max="1024" />
        </div>
        <div class="field">
          <label for="log-backup-count">历史日志保留份数</label>
          <input id="log-backup-count" v-model.number="cfg.log_backup_count" class="input" type="number" min="1" max="20" />
        </div>
      </div>
      <SectionFoot :saving="logSaving" :saved="logSaved && !logDirty" :disabled="locked || !logDirty" label="保存日志策略" :hint="logProblem ? '上限和份数均需填写整数。' : `预计占用上限 ${cfg.log_max_mb * (cfg.log_backup_count + 1)} MB`" @save="saveLogPolicy" />
    </section>

    <section class="card settings-section" aria-labelledby="storage-clean-heading">
      <div class="section-head">
        <h3 id="storage-clean-heading" class="card-title">缓存与暂存</h3>
        <AppIcon name="Eraser" :size="19" />
      </div>

      <template v-if="stats">
        <div class="clean-row">
          <div class="clean-text">
            <strong>图片缓存</strong>
            <span>{{ stats.images.files }} 个文件 · {{ fmtBytes(stats.images.bytes) }}</span>
          </div>
          <button type="button" class="btn btn-outline btn-sm" :disabled="locked || !stats.images.files" @click="askClean('images')">
            <AppIcon name="Trash2" :size="14" />清理图片缓存
          </button>
        </div>
        <div class="clean-row">
          <div class="clean-text">
            <strong>微信数据缓存</strong>
            <span>{{ stats.wx_cache.files }} 个文件 · {{ fmtBytes(stats.wx_cache.bytes) }}</span>
          </div>
          <button type="button" class="btn btn-outline btn-sm" :disabled="locked || !stats.wx_cache.files" @click="askClean('wx_cache')">
            <AppIcon name="Trash2" :size="14" />清理解密缓存
          </button>
        </div>
        <div class="clean-row">
          <div class="clean-text">
            <strong>历史日志</strong>
            <span>{{ stats.logs.rotated_files }} 份 · {{ fmtBytes(stats.logs.rotated_bytes) }} · 仅清理超出保留份数的日志</span>
          </div>
          <button type="button" class="btn btn-outline btn-sm" :disabled="locked || !stats.logs.rotated_files" @click="askClean('old_logs')">
            <AppIcon name="Trash2" :size="14" />清理历史日志
          </button>
        </div>
        <div class="clean-row">
          <div class="clean-text">
            <strong>更新暂存</strong>
            <span>可清理 {{ stats.updates.cleanable_files }} 个文件 · {{ fmtBytes(stats.updates.cleanable_bytes) }} · 保留回滚备份、更新日志和结果</span>
          </div>
          <button type="button" class="btn btn-outline btn-sm" :disabled="locked || !stats.updates.cleanable_files" @click="askClean('updates')">
            <AppIcon name="Trash2" :size="14" />清空更新暂存
          </button>
        </div>
      </template>
      <p v-else class="load-note">{{ loadError ? '请重新统计存储占用。' : '正在统计…' }}</p>
      <p v-if="cleanMsg" role="status" class="clean-msg" :class="{ warning: cleanWarning }">{{ cleanMsg }}</p>
    </section>

    <section class="card settings-section" aria-labelledby="storage-archive-heading">
      <div class="section-head">
        <h3 id="storage-archive-heading" class="card-title">消息存档</h3>
        <AppIcon name="MessagesSquare" :size="19" />
      </div>
      <template v-if="stats">
        <div class="archive-facts">
          <span>{{ databaseCount(stats.messages) }}{{ archiveReady ? '记录' : '' }}</span>
          <span>{{ fmtBytes(stats.messages.bytes) }}</span>
          <span v-if="archiveSpan">{{ archiveSpan }}</span>
          <span>仅手动清理</span>
        </div>
        <div class="archive-actions">
          <div class="field prune-field">
            <label for="prune-days">保留天数</label>
            <input id="prune-days" v-model.number="pruneDays" class="input" type="number" min="1" max="3650" step="1" :disabled="locked || !archiveReady" />
          </div>
          <button type="button" class="btn btn-outline btn-sm" :disabled="locked || !archiveReady || !stats.messages.rows" @click="requestArchive('prune')">
            <AppIcon name="Trash2" :size="14" />清理旧记录
          </button>
          <button type="button" class="btn btn-outline btn-sm" :disabled="locked || !archiveReady" @click="requestArchive('vacuum')">
            <AppIcon name="Eraser" :size="14" />压缩数据库
          </button>
          <button type="button" class="btn btn-outline-danger btn-sm" :disabled="locked || !archiveReady || !stats.messages.rows" @click="requestArchive('clear')">
            <AppIcon name="Trash2" :size="14" />清空存档
          </button>
        </div>
        <p class="hint hint-below">清理存档不删除消息 ID 映射。<template v-if="archiveReady">清理后，选择「压缩数据库」释放磁盘空间。</template><template v-else>存档尚不可用，请稍后重新统计。</template></p>
      </template>
      <p v-else class="load-note">{{ loadError ? '请重新统计存储占用。' : '正在统计…' }}</p>
      <p v-if="archiveMsg" role="status" class="clean-msg">{{ archiveMsg }}</p>
    </section>

    <p v-if="busy && stats" role="status" class="task-status">正在{{ busy }}，请稍候…</p>
    <ConfirmDialog
      :open="!!pending"
      :title="pending?.title"
      :message="pending?.message"
      :confirm-text="pending?.confirmText"
      danger
      @cancel="pending = null"
      @confirm="confirmTask"
    />
  </div>
</template>

<style scoped>
.storage-section { display:flex; flex-direction:column; gap:16px; }
.load-note { padding:14px 0 4px; font-size:12px; color:var(--muted); }
.stat-grid { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:12px; }
.stat { display:flex; flex-direction:column; gap:4px; padding:12px 14px; border:1px solid var(--border); border-radius:10px; background:var(--inset); }
.stat-label { font-size:11px; color:var(--muted); }
.stat-value { font-size:16px; font-weight:600; color:var(--text-strong); }
.stat-meta { font-size:10px; color:var(--faint); line-height:1.6; }
.path-hint { margin-top:14px; font-size:10px; color:var(--faint); word-break:break-all; }
.clean-row { display:flex; align-items:center; gap:12px 16px; margin-top:12px; padding:12px 14px; border:1px solid var(--border); border-radius:10px; background:var(--inset); }
.clean-text { display:flex; flex-direction:column; gap:3px; min-width:0; }
.clean-text strong { font-size:12px; font-weight:600; color:var(--text-strong); }
.clean-text span { font-size:11px; color:var(--muted); line-height:1.6; }
.clean-row .btn { margin-left:auto; flex:none; }
.clean-msg { margin-top:12px; font-size:11px; color:var(--muted); line-height:1.7; }
.clean-msg.warning { color:var(--warning); }
.task-status { position:sticky; bottom:8px; align-self:center; padding:8px 12px; background:var(--card); border:1px solid var(--border); border-radius:8px; font-size:12px; color:var(--text-strong); }
.archive-facts { display:flex; flex-wrap:wrap; gap:8px 18px; margin:14px 0; font-size:12px; color:var(--muted); }
.archive-actions { display:flex; flex-wrap:wrap; align-items:flex-end; gap:10px 12px; }
.prune-field { max-width:190px; }
@media(max-width:1100px) { .stat-grid { grid-template-columns:repeat(2,minmax(0,1fr)); } }
@media(max-width:767px) {
  .stat-grid { grid-template-columns:minmax(0,1fr); }
  .clean-row { align-items:stretch; flex-direction:column; }
  .clean-row .btn { margin-left:0; min-height:44px; }
  .archive-actions { align-items:stretch; flex-direction:column; }
  .archive-actions .btn { width:100%; min-height:44px; }
  .prune-field { max-width:none; }
}
</style>
