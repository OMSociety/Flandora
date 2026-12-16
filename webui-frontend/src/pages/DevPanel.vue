<script setup>
import { reactive, ref, onMounted, onBeforeUnmount } from 'vue'
import AppIcon from '../components/AppIcon.vue'
import ActionDebug from '../components/devpanel/ActionDebug.vue'
import SendTest from '../components/devpanel/SendTest.vue'

const TABS = [
  { id: 'debug', label: '动作调试', icon: 'Wrench' },
  { id: 'send', label: '发送测试', icon: 'Send' },
]

const activeTab = ref(TABS[0].id)
// 先只挂当前标签，切过去再挂：没打开的标签不必先拉它的数据。
const visited = reactive({ debug: false, send: false })

function selectTab(id) {
  const tab = TABS.find(t => t.id === id) || TABS[0]
  activeTab.value = tab.id
  visited[tab.id] = true
  const hash = `#/dev?tab=${tab.id}`
  if (location.hash !== hash) history.replaceState(history.state, '', hash)
}

function syncTab() {
  const [path, query] = location.hash.split('?')
  if (path === '#/dev') selectTab(new URLSearchParams(query).get('tab'))
}

onMounted(() => {
  syncTab()
  window.addEventListener('hashchange', syncTab)
})
onBeforeUnmount(() => window.removeEventListener('hashchange', syncTab))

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
  <div class="dev-page">
    <div class="panel-tabs" role="tablist" aria-label="调试面板" @keydown="onTabKey">
      <button
        v-for="tab in TABS" :key="tab.id" :id="`devtab-${tab.id}`" type="button" role="tab"
        :aria-selected="activeTab === tab.id ? 'true' : 'false'"
        :aria-controls="`devpanel-${tab.id}`"
        :class="{ active: activeTab === tab.id }"
        @click="selectTab(tab.id)"
      >
        <AppIcon :name="tab.icon" :size="15" />{{ tab.label }}
      </button>
    </div>
    <div v-if="visited.debug" v-show="activeTab === 'debug'" id="devpanel-debug" role="tabpanel" aria-labelledby="devtab-debug">
      <ActionDebug />
    </div>
    <div v-if="visited.send" v-show="activeTab === 'send'" id="devpanel-send" role="tabpanel" aria-labelledby="devtab-send">
      <SendTest />
    </div>
  </div>
</template>

<style scoped>
.dev-page { display:flex; flex-direction:column; gap:16px; }
.panel-tabs { display:flex; gap:4px; margin:2px 0 2px; padding-bottom:2px; overflow-x:auto; border-bottom:1px solid var(--border); }
.panel-tabs button { display:inline-flex; align-items:center; gap:6px; flex-shrink:0; padding:8px 12px; min-height:34px; border:0; border-bottom:2px solid transparent; background:transparent; color:var(--muted); font-size:12px; font-family:inherit; cursor:pointer; }
.panel-tabs button:hover { color:var(--text-strong); }
.panel-tabs button.active { color:var(--primary-deep); border-bottom-color:var(--primary); }
</style>
