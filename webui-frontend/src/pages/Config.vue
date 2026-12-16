<script setup>
import { computed, ref, reactive, watch, onMounted, onBeforeUnmount } from 'vue'
import { get } from '../api'
import { toast } from '../store'
import { useDirtyGuard } from '../composables/useDirtyGuard'
import { provideSettingsLock } from '../composables/useSettingsSave'
import AppIcon from '../components/AppIcon.vue'
import SettingsNav from '../components/settings/SettingsNav.vue'
import AccessSection from '../components/settings/AccessSection.vue'
import StorageSection from '../components/settings/StorageSection.vue'
import AdvancedSection from '../components/settings/AdvancedSection.vue'
import AboutSection from '../components/settings/AboutSection.vue'

const SECTIONS = [
  { id: 'access', label: '安全与服务', icon: 'ShieldCheck', description: '面板访问、监听与备份' },
  { id: 'storage', label: '存储', icon: 'Database', description: '占用、日志与消息存档' },
  { id: 'advanced', label: '高级', icon: 'Wrench', description: '逐键说明与 JSON 编辑' },
  { id: 'about', label: '关于', icon: 'Info', description: '版本、更新与仓库' },
]
const activeSection = ref('access')

const DEFAULTS = {
  web_port: 4950, web_bind_host: '127.0.0.1', webui_tls: false,
  log_max_mb: 8, log_backup_count: 5,
  webui_password_set: false,
}
const cfg = reactive({})
const baseline = ref({})
const loaded = ref(false)
const loading = ref(false)
const { markDirty, clearDirty, beginSave, finishSave } = useDirtyGuard()
const writing = provideSettingsLock(() => finishSave(false))
watch(writing, value => { if (value) beginSave() }, { flush: 'sync' })
const loadError = ref('')
const advancedDirty = ref(false)
const accessDirty = ref([])
// PUT 只确认写入成功，不返回规范值。核对失败后重试仍须知道哪些字段已提交。
const committed = ref([])
const changed = (key) => !committed.value.includes(key) && cfg[key] !== baseline.value[key]
const listenDirty = computed(() => changed('web_port') || changed('web_bind_host'))
const logDirty = computed(() => changed('log_max_mb') || changed('log_backup_count'))
const pending = computed(() => [
  ...accessDirty.value,
  ...(listenDirty.value ? ['服务监听'] : []),
  ...(logDirty.value ? ['日志策略'] : []),
  ...(advancedDirty.value ? ['高级 JSON'] : []),
])
watch(() => pending.value.length > 0, (dirty) => (dirty ? markDirty() : clearDirty()))

function commit(fields) {
  committed.value = Object.keys(fields)
  load()
}

function applyConfig(obj) {
  // 独立保存的表单只编辑自己的字段；高级 JSON 始终以已保存的快照为底稿。
  const next = { ...DEFAULTS, ...obj }
  for (const key of Object.keys(DEFAULTS)) {
    if (!loaded.value || !changed(key)) cfg[key] = next[key]
  }
  baseline.value = next
  committed.value = []
}

async function load() {
  if (loading.value) return
  loading.value = true
  loadError.value = ''
  const res = await get('/api/config', true)
  loading.value = false
  const verified = res.ok && res.data?.ok !== false && typeof res.data?.webui_password_set === 'boolean'
    && committed.value.every(key => Object.hasOwn(res.data, key))
  if (verified) {
    applyConfig(res.data)
    loaded.value = true
  } else {
    // 读不到就停在错误态：若渲染出只含 DEFAULTS 的空表单，一次保存就会覆盖真实配置。
    loadError.value = res.data?.error || (res.ok ? '返回的配置格式不正确' : res.status ? `HTTP ${res.status}` : '无法连接桥接服务')
    toast('加载配置失败：' + loadError.value, 'error')
  }
  finishSave(verified)
}
function selectSection(id) {
  activeSection.value = id
  history.replaceState(null, '', `#/config?section=${id}`)
}
function sectionFromHash() {
  const raw = new URLSearchParams((window.location.hash.split('?')[1] || '')).get('section')
  return SECTIONS.some((s) => s.id === raw) ? raw : ''
}
function syncSectionFromHash() {
  if (window.location.hash.split('?')[0] !== '#/config') return
  const id = sectionFromHash()
  activeSection.value = id || 'access'
}
onMounted(() => {
  syncSectionFromHash()
  // 面板内的分区切换走自己的 selectSection；但侧栏「查看版本与更新」与手改地址栏只改
  // hash，不监听它就会出现「地址栏指向 about、内容仍停在原来那节」的错位。
  window.addEventListener('hashchange', syncSectionFromHash)
  load()
})
onBeforeUnmount(() => window.removeEventListener('hashchange', syncSectionFromHash))
</script>

<template>
  <div class="settings-page">
    <div v-if="!loaded && !loadError" class="card empty"><AppIcon name="LoaderCircle" :size="25" />正在读取配置…</div>
    <div v-if="loadError" class="card load-error" role="alert">
      <AppIcon name="CircleAlert" :size="26" /><h3>无法读取配置</h3><p>{{ loadError }}</p>
      <p class="hint">{{ loaded ? '当前配置只读，请重新读取后编辑。' : '请确认桥接服务正在运行后重试。' }}</p>
      <button class="btn btn-outline" @click="load"><AppIcon name="RefreshCw" :size="15" />重新读取</button>
    </div>
    <p v-if="loaded && loading" role="status" class="hint">正在核对已保存的配置…</p>
    <p v-if="pending.length" role="status" class="banner">未保存：{{ pending.join('、') }}。请在对应区域分别保存。</p>
    <p v-if="writing" role="status" class="hint">正在保存…</p>
    <div v-if="loaded" class="settings-layout" :inert="writing || loading || !!loadError" :aria-busy="writing || loading">
      <SettingsNav :items="SECTIONS" :active="activeSection" @select="selectSection" />
      <div class="settings-content">
        <AccessSection v-show="activeSection === 'access'" :cfg="cfg" :baseline="baseline" :listen-dirty="listenDirty" :active="activeSection === 'access'" @dirty="accessDirty = $event" @commit="commit" @reload="load" @restore-failed="finishSave(false)" />
        <StorageSection v-show="activeSection === 'storage'" :cfg="cfg" :log-dirty="logDirty" :active="activeSection === 'storage'" @commit="commit" />
        <AdvancedSection v-show="activeSection === 'advanced'" :cfg="baseline" :active="activeSection === 'advanced'" @dirty="advancedDirty = $event" @reload="load" />
        <AboutSection v-show="activeSection === 'about'" :active="activeSection === 'about'" />
      </div>
    </div>
  </div>
</template>

<style scoped>
.settings-page { display:flex; flex-direction:column; gap:16px; }
.settings-layout { display:grid; grid-template-columns:220px minmax(0,1fr); gap:16px; align-items:start; }
@media(max-width:1000px) { .settings-layout { grid-template-columns:185px minmax(0,1fr); } }
@media(max-width:767px) {
  .settings-page { gap:12px; }
  .settings-layout { display:flex; flex-direction:column; align-items:stretch; gap:12px; }
}
.load-error { display:flex; flex-direction:column; align-items:center; gap:9px; padding:48px 24px; text-align:center; box-shadow:none; }
.load-error > .app-icon { color:var(--danger); }
.load-error h3 { font-size:14px; font-weight:600; }
.load-error p { max-width:420px; font-size:12px; color:var(--muted); line-height:1.8; }
.load-error .btn { margin-top:8px; }
</style>
