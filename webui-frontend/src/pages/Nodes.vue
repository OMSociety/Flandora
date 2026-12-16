<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { get } from '../api'
import { currentStatus, refreshStatus, toast } from '../store'
import { runtimeFacts } from './runtimeFacts'
import AppIcon from '../components/AppIcon.vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import PasswordInput from '../components/PasswordInput.vue'
import ToggleSwitch from '../components/ToggleSwitch.vue'
import NodeDialog from '../components/nodes/NodeDialog.vue'
import { NODE_TYPES, blankNode, nodeTarget, stateInfo, typeMeta, uniqueName } from '../components/nodes/nodeMeta'
import { useSettingsSave } from '../composables/useSettingsSave'
import { useDirtyGuard } from '../composables/useDirtyGuard'

// 没有单独配置入口时，桥接按这几个值造一个 WS 服务端——「通用设置」标签页管的就是它们。
// 附件目录放在这张卡里：它属于本机微信客户端，与入口本身无关。
const GENERAL_KEYS = ['ob_server_host', 'ob_server_port', 'ob_server_token', 'ob_message_format', 'ob_heartbeat_seconds', 'client_attachments']
const DEFAULTS = { ob_server_host: '127.0.0.1', ob_server_port: 7999, ob_server_token: '', ob_message_format: 'array', ob_heartbeat_seconds: 30, client_attachments: '' }

const general = reactive({ ...DEFAULTS })
const draft = ref([])
const baseline = ref({ general: {}, networks: [] })
const activeType = ref('general')
const editing = ref(null)
const editingNode = ref(null)
const dialogDirty = ref(false)
const pendingRemove = ref(null)
const loaded = ref(false)
const loading = ref(false)
const loadError = ref('')
const revision = ref('')
const conflict = ref(null)
const discardOpen = ref(false)
const { saving, saved, save: putSettings } = useSettingsSave()
const { markDirty, clearDirty, beginSave, finishSave } = useDirtyGuard()

const self = computed(() => currentStatus.value?.self || {})
const bridge = computed(() => runtimeFacts(currentStatus.value).bridge)
const initials = computed(() => (self.value.nickname || self.value.wxid || '微').slice(0, 1))
const runtime = computed(() => currentStatus.value?.ob?.nodes)
const stale = computed(() => JSON.stringify(draft.value) !== JSON.stringify(baseline.value.networks))
const dirty = computed(() => loaded.value && (stale.value || GENERAL_KEYS.some((key) => String(general[key] ?? '') !== String(baseline.value.general[key] ?? ''))))
watch(() => dirty.value || dialogDirty.value, (value) => (value ? markDirty() : clearDirty()))
const connections = computed(() => currentStatus.value?.ob?.clients ?? '待确认')
const enabledCount = computed(() => draft.value.filter((node) => node.enabled !== false).length)
const counts = computed(() => Object.fromEntries(NODE_TYPES.map((type) => [type.value, draft.value.filter((node) => node.type === type.value).length])))
const activeMeta = computed(() => typeMeta(activeType.value))
const endpoint = computed(() => {
  const host = general.ob_server_host || '127.0.0.1'
  const port = Number(general.ob_server_port) || 0
  // 与保存同一口径：0 就是没填，不拿默认值假装能用
  return port ? `ws://${host}:${port}` : `ws://${host}:端口未填`
})
// 草稿与已保存的一致时才敢用运行态的行（多一个没保存的入口就会串行）。
const rows = computed(() => {
  const live = !stale.value && Array.isArray(runtime.value) ? runtime.value : []
  return draft.value
    .map((node, index) => ({ node, index }))
    .filter(({ node }) => node.type === activeType.value)
    .map(({ node, index }) => {
      const candidate = live[index]
      const target = nodeTarget(node)
      const match = candidate && candidate.type === node.type && candidate.name === node.name
        && candidate.target === target && candidate.enabled === (node.enabled !== false) ? candidate : null
      const info = match ? stateInfo(match.state, node.enabled) : stateInfo('', node.enabled)
      return {
        node, index, match, target,
        stateLabel: stale.value ? '待保存' : match?.state ? info.label : '待确认',
        tone: stale.value ? 'warn' : info.tone,
        connections: Number.isSafeInteger(match?.connections) && match.connections >= 0 ? match.connections : null,
        error: match && match.error ? match.error : '',
      }
    })
})

function snapshotGeneral() {
  return Object.fromEntries(GENERAL_KEYS.map((key) => [key, general[key]]))
}

// 比较只列出常规字段与入口摘要，不把整份配置放进提示框。
function summary(config, nodes) {
  return [
    `附件目录：${config.client_attachments || '未填写'}`,
    `默认监听：${config.ob_server_host}:${config.ob_server_port}`,
    `消息格式：${config.ob_message_format}，心跳：${config.ob_heartbeat_seconds} 秒`,
    ...nodes.map(node => `${node.name} · ${typeMeta(node.type).tab} · ${nodeTarget(node)} · ${node.enabled === false ? '停用' : '启用'}`),
  ]
}

async function load(discard = false) {
  if (loading.value || saving.value) return false
  loading.value = true
  loadError.value = ''
  const res = await get('/api/config', true)
  loading.value = false
  const data = res.data
  const nodes = data?.ob_networks ?? []
  if (!res.ok || data?.ok === false || typeof data?.webui_password_set !== 'boolean'
      || !Array.isArray(nodes) || nodes.some((node) => !node || typeof node !== 'object' || Array.isArray(node))) {
    loadError.value = data?.error || (res.ok ? '返回的节点配置格式不正确' : res.status ? `HTTP ${res.status}` : '无法连接桥接服务')
    toast('加载节点配置失败：' + loadError.value, 'error')
    return false
  }
  if (!res.etag) {
    loadError.value = '未收到配置修订号，无法安全保存。请重新读取。'
    return false
  }
  // 打开的编辑和删除弹窗按原索引操作，不能在背后替换列表。
  if (!discard && (dirty.value || editing.value !== null || pendingRemove.value !== null)) {
    conflict.value = res.etag !== revision.value ? summary({ ...DEFAULTS, ...data }, nodes) : null
    return !conflict.value
  }
  conflict.value = null
  revision.value = res.etag
  GENERAL_KEYS.forEach((key) => { general[key] = data[key] ?? DEFAULTS[key] })
  draft.value = nodes
  baseline.value = { general: snapshotGeneral(), networks: JSON.parse(JSON.stringify(draft.value)) }
  loaded.value = true
  return true
}

function onVisibilityChange() {
  if (!document.hidden && !discardOpen.value) load()
}
function discardAndReload() {
  discardOpen.value = false
  load(true)
}

async function save() {
  if (!dirty.value || saving.value || loading.value || loadError.value || conflict.value || !revision.value) return
  const port = Number(general.ob_server_port)
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    toast('请在通用设置中填写监听端口，范围为 1–65535', 'error')
    return
  }
  const heartbeat = Number(general.ob_heartbeat_seconds)
  if (general.ob_heartbeat_seconds === '' || !Number.isInteger(heartbeat) || (heartbeat !== 0 && (heartbeat < 5 || heartbeat > 3600))) {
    toast('通用设置中的心跳间隔须为 5–3600 秒，设为 0 可关闭心跳', 'error')
    return
  }
  const payload = {
    ob_server_host: general.ob_server_host,
    ob_server_port: port,
    ob_server_token: general.ob_server_token,
    ob_message_format: general.ob_message_format,
    ob_heartbeat_seconds: heartbeat,
    client_attachments: general.client_attachments,
    ob_networks: draft.value,
  }
  beginSave()
  let verified = false
  try {
    const ok = await putSettings(payload, { revision: revision.value, onConflict: () => load() })
    if (ok) {
      // 写入已确认。若回读失败，锁定表单供重试，不再把已提交的内容称为可放弃的草稿。
      baseline.value = { general: snapshotGeneral(), networks: JSON.parse(JSON.stringify(draft.value)) }
      verified = await load()
      refreshStatus(true)
    }
  } finally {
    finishSave(verified)
  }
}

function setEnabled(index, value) {
  draft.value = draft.value.map((node, i) => (i === index ? { ...node, enabled: value } : node))
}
function openEdit(index) {
  editing.value = index
  editingNode.value = JSON.parse(JSON.stringify(draft.value[index]))
}
function applyEdit(node) {
  const index = editing.value
  if (index === draft.value.length) draft.value.push(node)
  else draft.value[index] = node
  editing.value = null
  editingNode.value = null
}
function addNode(type, fromGeneral = false) {
  const node = blankNode(type, draft.value.length)
  node.name = uniqueName(type, draft.value)
  if (fromGeneral) {
    node.host = general.ob_server_host || '127.0.0.1'
    node.port = general.ob_server_port
    node.access_token = general.ob_server_token || ''
  }
  // 新入口先留在弹窗内，确认后才能随整页提交。
  activeType.value = type
  editing.value = draft.value.length
  editingNode.value = node
}
function confirmRemove() {
  draft.value = draft.value.filter((_, i) => i !== pendingRemove.value)
  pendingRemove.value = null
}

onMounted(() => {
  document.addEventListener('visibilitychange', onVisibilityChange)
  load()
})
onBeforeUnmount(() => document.removeEventListener('visibilitychange', onVisibilityChange))

function onTabKey(e) {
  if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return
  const tabs = [...e.currentTarget.querySelectorAll('[role="tab"]')]
  const i = tabs.indexOf(document.activeElement)
  if (i < 0) return
  e.preventDefault()
  const next = tabs[(i + (e.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length]
  next.focus()
  next.click()
}
</script>

<template>
  <div class="nodes-page">
    <div v-if="!loaded && !loadError" class="card empty"><AppIcon name="LoaderCircle" :size="25" />正在读取节点配置…</div>
    <div v-else-if="loadError" class="card load-error" role="alert">
      <AppIcon name="CircleAlert" :size="26" />
      <h3>无法读取节点配置</h3>
      <p>{{ loadError }}</p>
      <p class="hint">暂时无法编辑。请确认桥接服务正在运行后重试。</p>
      <button class="btn btn-outline" @click="load()"><AppIcon name="RefreshCw" :size="15" />重新读取</button>
    </div>

    <div v-else-if="conflict" class="banner conflict" role="alert">
      <p>配置已在其他位置修改。草稿仍在，请比较后重新读取，再手动合并改动。</p>
      <details>
        <summary>比较配置</summary>
        <div class="grid-2">
          <div><strong>本页草稿</strong><p v-for="(line, i) in summary(general, draft)" :key="i">{{ line }}</p></div>
          <div><strong>最新配置</strong><p v-for="(line, i) in conflict" :key="i">{{ line }}</p></div>
        </div>
        <p>仅列出常规字段和入口地址、启用状态。其他设置的变更也会阻止本次保存。</p>
      </details>
      <button class="btn btn-outline" :disabled="loading" @click="discardOpen = true">重新读取</button>
    </div>

    <div v-if="loaded" class="nodes-layout" :inert="saving || loading || !!loadError" :aria-busy="saving || loading">
      <aside class="nodes-side">
        <section class="card account-card" aria-labelledby="account-heading">
          <h3 id="account-heading" class="card-title"><AppIcon name="Activity" :size="17" />本机账号</h3>
          <div class="account-row">
            <span class="avatar">{{ initials }}</span>
            <div class="account-name">
              <strong>{{ self.nickname || '未获取昵称' }}</strong>
              <small class="mono">{{ self.wxid || '—' }}</small>
            </div>
          </div>
          <ul class="account-stats">
            <li><span>桥接</span><strong>{{ bridge }}</strong></li>
            <li><span>入口</span><strong class="mono">{{ draft.length }}</strong></li>
            <li><span>启用</span><strong class="mono">{{ enabledCount }}</strong></li>
            <li><span>在线连接</span><strong class="mono">{{ connections }}</strong></li>
          </ul>
          <div class="field attach-field">
            <label for="attach-dir">客户端附件目录</label>
            <input id="attach-dir" v-model="general.client_attachments" class="input" placeholder="C:/path/to/wechat/attachments" />
            <p class="hint">填写微信附件目录的绝对路径，保存后立即生效。</p>
          </div>
        </section>
      </aside>

      <section class="card nodes-card" aria-labelledby="nodes-heading">
        <header class="nodes-head">
          <h3 id="nodes-heading" class="card-title">OneBot 协议端点</h3>
          <div class="head-actions">
            <span v-if="dirty" class="dirty-flag" role="status">有未保存的改动</span>
            <button v-if="activeType !== 'general'" class="btn btn-outline" @click="addNode(activeType)">
              <AppIcon name="Plus" :size="15" />新建 {{ activeMeta.tab }}
            </button>
            <button class="btn save-btn" :disabled="!dirty || saving || loading || !!conflict || !!loadError" @click="save">
              <AppIcon :name="saving || loading ? 'LoaderCircle' : saved && !dirty ? 'Check' : 'CheckCheck'" :size="16" />
              {{ saving ? '正在保存…' : loading ? '正在核对…' : saved && !dirty ? '已保存' : '保存' }}
            </button>
          </div>
        </header>
        <p v-if="dirty" class="hint hint-below">本次保存包括附件目录、通用设置和全部入口。</p>

        <div class="node-tabs" role="tablist" aria-label="入口类型" @keydown="onTabKey">
          <button type="button" role="tab" :aria-selected="activeType === 'general' ? 'true' : 'false'" :class="{ active: activeType === 'general' }" @click="activeType = 'general'">通用设置</button>
          <button
            v-for="type in NODE_TYPES" :key="type.value" type="button" role="tab"
            :aria-selected="activeType === type.value ? 'true' : 'false'"
            :class="{ active: activeType === type.value }"
            @click="activeType = type.value"
          >
            <AppIcon :name="type.icon" :size="14" />{{ type.tab }}<span class="tab-count mono">{{ counts[type.value] }}</span>
          </button>
        </div>

        <div v-if="activeType === 'general'" class="tab-panel" role="tabpanel">
          <div class="grid-2">
            <div class="field">
              <label for="ob-host">监听地址</label>
              <input id="ob-host" v-model="general.ob_server_host" class="input" placeholder="127.0.0.1" />
              <p class="hint">仅限本机访问时，建议使用 127.0.0.1。</p>
            </div>
            <div class="field">
              <label for="ob-port">监听端口</label>
              <input id="ob-port" v-model.number="general.ob_server_port" class="input" type="number" min="1" max="65535" />
            </div>
            <div class="field">
              <label for="ob-token">访问令牌</label>
              <PasswordInput id="ob-token" v-model="general.ob_server_token" placeholder="与客户端一致，留空不校验" />
            </div>
            <div class="field">
              <label for="ob-format">消息格式</label>
              <select id="ob-format" v-model="general.ob_message_format" class="input">
                <option value="array">消息段数组 · array</option>
                <option value="string">CQ 码字符串 · string</option>
              </select>
              <p class="hint">仅影响上报的 message，raw_message 始终为 CQ 码字符串。发送支持两种格式。</p>
            </div>
            <div class="field">
              <label for="ob-heartbeat">心跳间隔</label>
              <input id="ob-heartbeat" v-model.number="general.ob_heartbeat_seconds" class="input" type="number" min="0" max="3600" />
              <p class="hint">5–3600 秒，设为 0 可关闭心跳。</p>
            </div>
          </div>
          <div class="field">
            <div class="endpoint-preview">
              默认 WebSocket 地址<span class="mono">{{ endpoint }}</span>
            </div>
            <p class="hint">仅在没有独立入口时使用默认地址和令牌。停用全部入口不会启用默认监听。</p>
          </div>
        </div>

        <div v-else class="tab-panel" role="tabpanel">
          <div v-if="activeType === 'ws_server' && !draft.length" class="node-row general-row">
            <div class="node-main">
              <strong>通用设置生成的入口</strong>
              <small class="mono">{{ endpoint }}</small>
            </div>
            <button class="btn btn-outline btn-sm" @click="addNode('ws_server', true)">转为独立入口</button>
          </div>
          <ul v-if="rows.length" class="node-list">
            <li v-for="row in rows" :key="row.index" class="node-row" :class="{ off: row.node.enabled === false }">
              <span class="state-dot" :class="row.tone" :title="row.error || row.stateLabel"></span>
              <div class="node-main">
                <strong>{{ row.node.name }}</strong>
                <small class="mono">{{ row.target }}</small>
              </div>
              <span class="node-state" :class="row.tone">{{ row.stateLabel }}</span>
              <span class="node-conn mono">{{ row.connections === null ? '—' : row.connections + ' 个连接' }}</span>
              <ToggleSwitch :model-value="row.node.enabled !== false" :label="`启用 ${row.node.name}`" @update:model-value="setEnabled(row.index, $event)" />
              <button type="button" class="icon-btn" :aria-label="`编辑 ${row.node.name}`" :title="`编辑 ${row.node.name}`" @click="openEdit(row.index)"><AppIcon name="Pencil" :size="15" /></button>
              <button type="button" class="icon-btn danger" :aria-label="`删除 ${row.node.name}`" :title="`删除 ${row.node.name}`" @click="pendingRemove = row.index"><AppIcon name="Trash2" :size="15" /></button>
            </li>
          </ul>
          <div v-else-if="!(activeType === 'ws_server' && !draft.length)" class="node-empty">
            <AppIcon :name="activeMeta.icon" :size="22" />
            <p>暂无 {{ activeMeta.tab }} 入口</p>
            <button class="btn btn-outline" @click="addNode(activeType)"><AppIcon name="Plus" :size="15" />新建入口</button>
          </div>
        </div>
      </section>
    </div>

    <NodeDialog :open="editing !== null" :node="editingNode" @dirty="dialogDirty = $event" @close="editing = null; editingNode = null" @save="applyEdit" />
    <ConfirmDialog
      :open="discardOpen" title="放弃本页草稿？" message="重新读取会用最新配置替换本页所有改动。请先记下需要保留的值。"
      danger confirm-text="放弃草稿并读取" @cancel="discardOpen = false" @confirm="discardAndReload"
    />
    <ConfirmDialog
      :open="pendingRemove !== null"
      title="删除入口"
      :message="pendingRemove !== null ? `删除「${draft[pendingRemove]?.name}」？${draft.length === 1 ? `这是最后一个独立入口。保存后桥接将按通用设置监听 ${endpoint}。如需停止监听，请停用该入口。` : '在节点配置页保存后生效。'}` : ''"
      confirm-text="删除"
      danger
      @cancel="pendingRemove = null"
      @confirm="confirmRemove"
    />
  </div>
</template>

<style scoped>
.nodes-page { display:flex; flex-direction:column; gap:16px; }
.conflict { flex-direction:column; overflow-wrap:anywhere; }
.conflict details { width:100%; }
.conflict summary { cursor:pointer; font-weight:600; }
.conflict .grid-2 { margin:8px 0; color:var(--text); }
.nodes-layout { display:grid; grid-template-columns:262px minmax(0, 1fr); gap:16px; align-items:start; }
.nodes-side { display:flex; flex-direction:column; gap:16px; position:sticky; top:0; }
.account-card { padding:18px; box-shadow:none; }
.account-card .card-title { margin-bottom:14px; }
.account-row { display:flex; align-items:center; gap:11px; }
.avatar { display:grid; place-items:center; width:42px; height:42px; flex-shrink:0; border-radius:12px; background:var(--primary-soft); color:var(--primary-deep); font-size:16px; font-weight:600; }
.account-name { display:flex; flex-direction:column; gap:3px; min-width:0; flex:1; }
.account-name strong { font-size:13px; color:var(--text-strong); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.account-name small { font-size:10px; color:var(--muted); overflow:hidden; text-overflow:ellipsis; }
.account-stats { display:flex; flex-direction:column; gap:9px; margin-top:16px; padding-top:14px; border-top:1px solid var(--border); }
.account-stats li { display:flex; align-items:center; justify-content:space-between; gap:10px; font-size:11px; color:var(--muted); }
.account-stats strong { font-size:12.5px; color:var(--text-strong); }
.attach-field { margin-top:16px; padding-top:14px; border-top:1px solid var(--border); }
.nodes-card { box-shadow:none; padding:20px; }
.nodes-head { display:flex; align-items:flex-start; justify-content:space-between; gap:14px; flex-wrap:wrap; }
.nodes-head .card-title { margin-bottom:3px; }
.head-actions { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
.dirty-flag { font-size:10.5px; color:var(--warn); }
.save-btn { min-width:104px; }
.node-tabs { display:flex; gap:4px; margin:16px 0 14px; padding-bottom:2px; overflow-x:auto; border-bottom:1px solid var(--border); }
.node-tabs button { display:inline-flex; align-items:center; gap:6px; flex-shrink:0; padding:8px 12px; min-height:34px; border:0; border-bottom:2px solid transparent; background:transparent; color:var(--muted); font-size:12px; font-family:inherit; cursor:pointer; }
.node-tabs button:hover { color:var(--text-strong); }
.node-tabs button.active { color:var(--primary-deep); border-bottom-color:var(--primary); }
.tab-count { display:inline-grid; place-items:center; min-width:18px; height:18px; padding:0 4px; border-radius:9px; background:var(--inset); color:var(--muted); font-size:10px; }
.node-tabs button.active .tab-count { background:var(--primary-soft); color:var(--primary-deep); }
.tab-panel { display:flex; flex-direction:column; gap:14px; }
.node-list { display:flex; flex-direction:column; gap:8px; }
.node-row { display:grid; grid-template-columns:10px minmax(0, 1.6fr) 84px 84px 44px 34px 34px; gap:10px; align-items:center; padding:11px 12px; border:1px solid var(--border); border-radius:10px; background:var(--card); }
.node-row.off { opacity:.62; }
.node-main { display:flex; flex-direction:column; gap:3px; min-width:0; }
.node-main strong { font-size:12.5px; color:var(--text-strong); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.node-main small { font-size:10.5px; color:var(--muted); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.node-state { font-size:10.5px; color:var(--muted); }
.node-state.ok { color:var(--primary-deep); }
.node-state.warn { color:var(--warn); }
.node-state.err { color:var(--danger); }
.node-conn { font-size:10.5px; color:var(--muted); text-align:right; }
.state-dot { width:8px; height:8px; border-radius:50%; background:var(--border); }
.state-dot.ok { background:var(--primary); }
.state-dot.warn { background:var(--warn); }
.state-dot.err { background:var(--danger); }
.icon-btn.danger:hover { color:var(--danger); }
.node-row.general-row { border-style:dashed; display:flex; flex-wrap:wrap; }
.general-row .node-main { flex:1 1 160px; }
.node-empty { display:flex; flex-direction:column; align-items:center; gap:10px; padding:34px 20px; border:1px dashed var(--border); border-radius:10px; color:var(--muted); }
.node-empty p { font-size:12.5px; }
.endpoint-preview { display:flex; align-items:center; gap:8px; padding:13px; border-radius:8px; background:var(--inset); font-size:11px; color:var(--muted); }
.endpoint-preview .mono { margin-left:auto; color:var(--text); overflow-wrap:anywhere; }
.load-error { display:flex; flex-direction:column; align-items:center; gap:9px; padding:48px 24px; text-align:center; box-shadow:none; }
.load-error > .app-icon { color:var(--danger); }
.load-error h3 { font-size:14px; font-weight:600; }
.load-error p { max-width:420px; font-size:12px; color:var(--muted); line-height:1.8; }
.load-error .btn { margin-top:8px; }
@media(max-width:1000px) {
  .nodes-layout { grid-template-columns:minmax(0,1fr); }
  .nodes-side { position:static; }
}
@media(max-width:767px) {
  .nodes-page { gap:12px; }
  .nodes-card { padding:16px; }
  .node-row { grid-template-columns:10px minmax(0,1fr) repeat(3,44px); gap:8px; }
  .node-main { grid-column:2/-1; }
  .node-conn { display:none; }
  .node-state { grid-column:1/3; }
  .head-actions { width:100%; }
  .head-actions .btn { flex:1; }
}
</style>
