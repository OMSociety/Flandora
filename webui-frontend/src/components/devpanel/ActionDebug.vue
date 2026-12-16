<script setup>
import { ref, computed, onMounted } from 'vue'
import { get, post } from '../../api'
import { toast } from '../../store'
import AppIcon from '../AppIcon.vue'
import ConfirmDialog from '../ConfirmDialog.vue'
import { segmentsToCq } from '../../utils/cq'
import { copyText } from '../../utils/clipboard'

const catalog = ref({ categories: [], actions: [] })
const catalogError = ref('')
const category = ref('')
const actionName = ref('')
const values = ref({})
const running = ref(false)
const pending = ref(null)
const invokeError = ref('')
const result = ref(null)

const events = ref([])
const eventsLoading = ref(false)
const eventsError = ref('')
const openedEvent = ref(null)

const builder = ref([{ type: 'text', value: '你好' }])

const actions = computed(() =>
  catalog.value.actions.filter((a) => !category.value || a.category === category.value),
)
const action = computed(() => actions.value.find((a) => a.name === actionName.value) || null)
const isReadOnly = computed(() => action.value?.readOnly === true)
const confirmation = computed(() => {
  if (!pending.value) return ''
  const { action, params } = pending.value
  const preview = JSON.stringify(params)
  return `将实际执行 ${action}：${pending.value.summary}。\n请核对参数：${preview.length > 600 ? preview.slice(0, 600) + '…\n仅显示前 600 个字符。' : preview}`
})
const builderSegments = computed(() =>
  builder.value
    .filter((row) => String(row.value ?? '').trim() !== '')
    .map((row) => {
      if (row.type === 'text') return { type: 'text', data: { text: row.value } }
      if (row.type === 'at') return { type: 'at', data: { qq: Number(row.value) || 0 } }
      // face 段的规范字段是 id（QQ 表情编号），image 才是 file
      if (row.type === 'face') return { type: 'face', data: { id: row.value } }
      return { type: row.type, data: { file: row.value } }
    }),
)
const builderCq = computed(() => segmentsToCq(builderSegments.value))

const BUILDER_PLACEHOLDERS = {
  text: '文字内容',
  at: '群成员的 user_id',
  face: 'QQ 表情编号，如 14',
  image: '文件路径或 base64://',
}
function builderPlaceholder(type) {
  return BUILDER_PLACEHOLDERS[type] || '文件路径或 base64://'
}

async function loadCatalog() {
  catalogError.value = ''
  const res = await get('/api/debug/actions', true)
  if (res.ok && res.data?.ok !== false && Array.isArray(res.data?.categories) && Array.isArray(res.data?.actions)) {
    catalog.value = res.data
  } else {
    catalogError.value = res.data?.error || '动作目录加载失败，请检查桥接服务。'
  }
}

function onActionChange() {
  values.value = {}
  result.value = null
  invokeError.value = ''
}

function invoke() {
  if (running.value || pending.value || action.value?.implemented !== true) return
  const params = {}
  for (const p of action.value.params) {
    const v = values.value[p.name]
    if (p.required && !String(v ?? '').trim()) {
      toast(`请填写必填参数 ${p.name}`, 'error')
      return
    }
    if (p.type === 'message') {
      const raw = String(v ?? '').trim()
      if (!raw) continue
      try {
        params[p.name] = JSON.parse(raw)
      } catch {
        toast(`${p.name} 的 JSON 格式无效`, 'error')
        return
      }
      continue
    }
    if (v === '' || v === undefined || v === null) continue
    if (p.type === 'int') params[p.name] = Number(v)
    else if (p.type === 'bool') params[p.name] = !!v
    else params[p.name] = v
  }
  const payload = { action: action.value.name, params }
  if (isReadOnly.value) execute(payload)
  else pending.value = { ...payload, summary: action.value.summary }
}

async function execute(payload) {
  if (!payload || running.value) return
  pending.value = null
  running.value = true
  result.value = null
  invokeError.value = ''
  try {
    const res = await post('/api/debug/invoke', { action: payload.action, params: payload.params }, true)
    if (!res.ok || !res.data?.response || typeof res.data.ok !== 'boolean') {
      const reason = res.data?.error || (res.status ? `未收到有效响应，HTTP ${res.status}` : '无法连接桥接服务')
      invokeError.value = isReadOnly.value ? `查询失败：${reason}` : `无法确认执行结果：${reason}。请先核实，避免重复执行。`
      return
    }
    result.value = res.data
    toast(res.data.ok ? `已执行，用时 ${res.data.elapsed_ms} ms` : '执行失败，请查看响应', res.data.ok ? 'success' : 'error')
  } finally {
    running.value = false
  }
}

function addRow(type) {
  builder.value.push({ type, value: '' })
}

function removeRow(index) {
  builder.value.splice(index, 1)
}

function fillSendMsg() {
  if (running.value || pending.value) return
  if (!builderSegments.value.length) {
    toast('请至少填写一个消息段', 'error')
    return
  }
  category.value = ''
  actionName.value = 'send_msg'
  onActionChange()
  values.value = {
    message_type: 'group',
    message: JSON.stringify(builderSegments.value, null, 2),
  }
  toast('已填入 send_msg，请在执行前填写 group_id 或 user_id', 'info')
}

async function copyCq() {
  if (await copyText(builderCq.value)) toast('CQ 码已复制', 'success')
  else toast('复制失败，请手动选中文本', 'error')
}

async function loadEvents() {
  eventsLoading.value = true
  const res = await get('/api/debug/events?limit=30', true)
  eventsLoading.value = false
  if (res.ok && res.data?.events) {
    events.value = res.data.events
    eventsError.value = ''
    return
  }
  // 读失败与「确实还没有事件」是两件事：前者显示错误行并给重试，不装成空态
  eventsError.value = res.data?.error || '无法读取事件存档，请查看运行日志'
}

function toggleEvent(event) {
  openedEvent.value = openedEvent.value === event ? null : event
}

function eventTitle(event) {
  const who = event.message_type === 'group' ? `群 ${event.group_id}` : `用户 ${event.user_id}`
  return `${event.nickname || ''} ${who}`.trim()
}

onMounted(() => {
  loadCatalog()
  loadEvents()
})
</script>

<template>
  <div class="debug-panel">
    <div class="debug-layout">
      <section class="card invoke-card">
        <div class="section-head">
          <h3 class="card-title">动作调用</h3>
          <AppIcon name="Wrench" :size="18" />
        </div>

        <div v-if="catalogError" class="banner banner-danger" role="alert">
          <span>{{ catalogError }}</span>
          <button class="btn btn-outline btn-sm" type="button" @click="loadCatalog">重试</button>
        </div>
        <div v-else class="form-grid">
          <div class="field">
            <label for="debug-category">分类</label>
            <select id="debug-category" v-model="category" class="input" :disabled="running" @change="actionName = ''; onActionChange()">
              <option value="">全部 · {{ catalog.actions.length }} 个动作</option>
              <option v-for="c in catalog.categories" :key="c" :value="c">{{ c }}</option>
            </select>
          </div>
          <div class="field">
            <label for="debug-action">动作</label>
            <select id="debug-action" v-model="actionName" class="input" :disabled="running" @change="onActionChange">
              <option value="">请选择</option>
              <option v-for="a in actions" :key="a.name" :value="a.name">
                {{ a.implemented ? a.name : a.name + ' · 未实现' }}
              </option>
            </select>
          </div>
        </div>

        <div v-if="action" class="action-brief">
          <p class="action-summary">{{ action.summary }}</p>
          <p v-if="!action.implemented" class="action-wip">
            <AppIcon name="CircleAlert" :size="14" /><span>{{ action.wip || '暂未实现' }}</span>
          </p>
          <p v-else-if="!isReadOnly" class="action-wip">确认后可能发送微信消息或写入数据。</p>
          <p v-if="action.aliases?.length" class="hint hint-below">别名：{{ action.aliases.join('、') }}</p>
        </div>

        <div v-if="action?.params.length" class="params">
          <div v-for="p in action.params" :key="p.name" class="field">
            <label :for="`param-${p.name}`">
              {{ p.name }}<span class="param-type">{{ p.type }}</span>
              <span v-if="p.required" class="param-required">必填</span>
            </label>
            <textarea
              v-if="p.type === 'message'"
              :id="`param-${p.name}`"
              v-model="values[p.name]"
              :disabled="running"
              class="textarea mono"
              rows="5"
              :aria-describedby="`message-hint-${p.name}`"
              placeholder='[{"type":"text","data":{"text":"你好"}}]'
            ></textarea>
            <label v-else-if="p.type === 'bool'" class="check-label">
              <input v-model="values[p.name]" type="checkbox" :disabled="running" />{{ p.desc || p.name }}
            </label>
            <input
              v-else
              :id="`param-${p.name}`"
              v-model="values[p.name]"
              :disabled="running"
              class="input"
              :type="p.type === 'int' ? 'number' : 'text'"
            />
            <p v-if="p.type === 'message'" :id="`message-hint-${p.name}`" class="hint">
              请输入 JSON 消息段数组，或用英文双引号括起 CQ 码字符串，例如 <code>"你好[CQ:face,id=14]"</code>。
            </p>
            <p v-if="p.type !== 'bool' && p.desc" class="hint">{{ p.desc }}</p>
          </div>
        </div>

        <div class="invoke-footer">
          <span v-if="action?.params.some(p => !p.required)" class="hint">留空的可选参数不会提交。</span>
          <button class="btn" :disabled="action?.implemented !== true || running" @click="invoke">
            <AppIcon :name="running ? 'LoaderCircle' : 'Play'" :size="15" />
            {{ running ? '执行中…' : isReadOnly ? '只读查询' : '执行' }}
          </button>
        </div>

        <div v-if="invokeError" class="result banner banner-danger" role="alert">{{ invokeError }}</div>
        <div v-else-if="result" class="result">
          <div class="result-head">
            <span class="badge" :class="result.ok ? 'badge-green' : 'badge-red'">
              {{ result.ok ? '成功' : '失败' }} · {{ result.elapsed_ms }} ms
            </span>
          </div>
          <pre class="code-block">{{ JSON.stringify(result.response, null, 2) }}</pre>
        </div>
      </section>

      <aside class="debug-aside">
        <section class="card builder-card">
          <div class="section-head">
            <h3 class="card-title">消息构造器</h3>
            <AppIcon name="Blocks" :size="18" />
          </div>
          <div v-for="(row, i) in builder" :key="i" class="builder-row">
            <span class="builder-type">{{ row.type }}</span>
            <input
              v-model="row.value"
              class="input"
              :placeholder="builderPlaceholder(row.type)"
              :aria-label="`第 ${i + 1} 段内容`"
            />
            <button class="row-del" type="button" :aria-label="`删除第 ${i + 1} 段`" @click="removeRow(i)">
              <AppIcon name="Trash2" :size="15" />
            </button>
          </div>
          <div class="builder-actions">
            <button v-for="t in ['text', 'at', 'image', 'face']" :key="t" class="btn btn-outline btn-sm" type="button" @click="addRow(t)">
              <AppIcon name="Plus" :size="14" />{{ t }}
            </button>
          </div>
          <div class="field">
            <label for="builder-cq">CQ 码预览</label>
            <textarea id="builder-cq" class="textarea mono" rows="3" readonly :value="builderCq"></textarea>
          </div>
          <div class="builder-actions">
            <button class="btn btn-outline btn-sm" type="button" :disabled="running" @click="fillSendMsg">
              <AppIcon name="ArrowUpRight" :size="14" />填入 send_msg
            </button>
            <button class="btn btn-outline btn-sm" type="button" @click="copyCq">
              <AppIcon name="Copy" :size="14" />复制 CQ 码
            </button>
          </div>
        </section>

        <section class="card events-card">
          <div class="section-head">
            <h3 class="card-title">最近推送的事件</h3>
            <button class="btn btn-outline btn-sm" type="button" :disabled="eventsLoading" @click="loadEvents">
              <AppIcon name="RefreshCw" :size="14" />刷新
            </button>
          </div>
          <div v-if="eventsError" class="hint error-text">
            {{ eventsError }}
            <button class="btn btn-outline btn-sm" type="button" @click="loadEvents">重试</button>
          </div>
          <div v-else-if="!events.length" class="hint">暂无推送事件</div>
          <ul v-else class="event-list">
            <li v-for="event in events" :key="event.message_id">
              <button class="event-row" type="button" :aria-expanded="openedEvent === event" @click="toggleEvent(event)">
                <span class="event-id mono">#{{ event.message_id }}</span>
                <span class="event-who">{{ eventTitle(event) }}</span>
                <span class="event-text">{{ event.raw_message }}</span>
              </button>
              <pre v-if="openedEvent === event" class="code-block">{{ JSON.stringify(event, null, 2) }}</pre>
            </li>
          </ul>
        </section>
      </aside>
    </div>
    <ConfirmDialog
      :open="!!pending" title="确认执行动作" :message="confirmation" confirm-text="确认执行" danger
      @cancel="pending = null" @confirm="execute(pending)"
    />
  </div>
</template>

<style scoped>
.debug-panel { display:flex; flex-direction:column; gap:16px; }
.error-text { display:flex; align-items:center; gap:10px; color:var(--danger); }
.debug-layout { display:grid; grid-template-columns:minmax(0,1.6fr) minmax(280px,1fr); gap:16px; align-items:start; max-width:1180px; }
.invoke-card, .builder-card, .events-card { padding:20px; }
.section-head > .app-icon { color:var(--primary-deep); }
.action-brief { margin-top:14px; padding:12px 14px; border-radius:8px; background:var(--inset); }
.action-summary { font-size:12.5px; color:var(--text-strong); }
.action-wip { display:flex; gap:7px; align-items:flex-start; margin-top:8px; font-size:12px; color:var(--warn); }
.params { margin-top:16px; display:flex; flex-direction:column; gap:14px; }
.param-type { margin-left:7px; padding:1px 6px; border-radius:4px; background:var(--inset); font-size:10px; color:var(--muted); }
.param-required { margin-left:6px; font-size:10px; color:var(--danger); }
.check-label { display:flex; align-items:center; gap:8px; font-size:12.5px; }
.invoke-footer { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; margin-top:18px; padding-top:16px; border-top:1px solid var(--border); }
.invoke-footer .btn { margin-left:auto; }
.invoke-card .banner { overflow-wrap:anywhere; }
.result { margin-top:18px; }
.result-head { margin-bottom:8px; }
.code-block { margin:0; padding:12px 14px; max-height:320px; overflow:auto; border-radius:8px; background:var(--inset); font-family:var(--mono); font-size:11.5px; line-height:1.6; white-space:pre-wrap; word-break:break-all; }
.debug-aside { display:flex; flex-direction:column; gap:20px; }
.builder-row { display:grid; grid-template-columns:58px minmax(0,1fr) 30px; gap:8px; align-items:center; margin-bottom:8px; }
.builder-type { font-family:var(--mono); font-size:11px; color:var(--muted); }
.row-del { display:grid; place-items:center; width:30px; height:30px; border:0; border-radius:6px; background:transparent; color:var(--muted); cursor:pointer; }
.row-del:hover { background:var(--inset); color:var(--text-strong); }
.builder-actions { display:flex; flex-wrap:wrap; gap:6px; margin:10px 0 14px; }
.event-list { list-style:none; padding:0; margin:10px 0 0; display:flex; flex-direction:column; gap:6px; }
.event-row { display:grid; grid-template-columns:auto minmax(0,1fr); gap:4px 10px; width:100%; padding:9px 11px; border:1px solid var(--border); border-radius:8px; background:transparent; text-align:left; cursor:pointer; }
.event-row:hover { border-color:var(--border-strong); background:var(--inset); }
.event-id { font-size:11px; color:var(--muted); }
.event-who { font-size:12px; color:var(--text-strong); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.event-text { grid-column:1 / -1; font-size:11.5px; color:var(--muted); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
@media (max-width: 940px) { .debug-layout { grid-template-columns:1fr; } }
</style>
