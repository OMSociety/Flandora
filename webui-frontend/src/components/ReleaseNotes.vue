<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import releases from 'virtual:release-notes'
import { request } from '../api'
import { toast } from '../store'
import { hasOverlay } from '../overlayStack'
import Modal from './Modal.vue'

const props = defineProps({ defer: Boolean })
const endpoint = '/api/update/notes'
const version = releases[0].version
const open = ref(false)
const history = ref(false)
const since = ref('')
const visible = ref(!document.hidden)
const title = computed(() => history.value ? '更新日志' : `Flandora ${version} 更新内容`)
const entries = computed(() => history.value ? releases : releases.filter(item =>
  item.version.localeCompare(since.value, 'en', { numeric: true }) > 0))

let timer
let stopped = false
async function check(attempt = 0) {
  const { ok, data } = await request(endpoint, { silent: true, cache: 'no-store', signal: AbortSignal.timeout(5000) })
  if (stopped || !ok || !data?.ok || data.current !== version) return
  // 新进程可能已能打开面板，但安装脚本仍在观察重启结果。
  if (data.waiting && attempt < 30) timer = setTimeout(() => check(attempt + 1), 1000)
  else if (!data.waiting && data.since) since.value = data.since
}
function visibilityChanged() { visible.value = !document.hidden }
onMounted(() => {
  document.addEventListener('visibilitychange', visibilityChanged)
  check()
})
onBeforeUnmount(() => {
  stopped = true
  clearTimeout(timer)
  document.removeEventListener('visibilitychange', visibilityChanged)
})

watch(() => !!since.value && visible.value && !props.defer && !hasOverlay(), ready => {
  if (ready && !open.value && entries.value.length) open.value = true
}, { flush: 'post' })

function showHistory() {
  history.value = true
  open.value = true
}
defineExpose({ showHistory })

async function close() {
  const unread = since.value
  since.value = ''
  open.value = false
  history.value = false
  if (!unread) return
  const { ok, data } = await request(endpoint, {
    method: 'POST', body: { version }, silent: true, keepalive: true, signal: AbortSignal.timeout(5000),
  })
  if (!ok || !data?.ok) toast('未能保存已读版本，下次打开面板时可能再次显示更新内容。', 'error')
}
</script>

<template>
  <Modal :open="open" :title="title" :width="660" @close="close">
    <div class="notes" role="region" :aria-label="title" tabindex="0">
      <article v-for="entry in entries" :key="entry.version">
        <header>
          <h3 v-if="history || entries.length > 1">{{ entry.version }}</h3>
          <span>{{ entry.date }}</span>
        </header>
        <section v-for="section in entry.sections" :key="section.title">
          <h4>{{ section.title }}</h4>
          <ul>
            <li v-for="(item, index) in section.items" :key="index">
              <template v-for="(part, i) in item.split('`')" :key="i"><code v-if="i % 2">{{ part }}</code><template v-else>{{ part }}</template></template>
            </li>
          </ul>
        </section>
      </article>
    </div>
    <template #footer>
      <footer class="notes-actions">
        <button v-if="!history" class="btn btn-outline" @click="showHistory">查看完整更新日志</button>
        <button class="btn btn-primary" @click="close">{{ history ? '关闭' : '知道了' }}</button>
      </footer>
    </template>
  </Modal>
</template>

<style scoped>
.notes { font-size:13px; line-height:1.7; color:var(--text); overflow-wrap:anywhere; }
article + article { margin-top:24px; padding-top:22px; border-top:1px solid var(--border); }
header { display:flex; align-items:baseline; gap:12px; font-size:12px; color:var(--muted); font-variant-numeric:tabular-nums; }
h3, h4 { font-weight:600; color:var(--text-strong); }
h3 { font-size:17px; }
h4 { margin:14px 0 6px; font-size:14px; }
ul { margin:0; padding-left:1.45em; list-style:disc; }
li + li { margin-top:7px; }
li::marker { color:var(--muted); }
code { font-size:.95em; background:var(--inset); padding:1px 3px; border-radius:4px; }
.notes-actions { display:flex; flex-wrap:wrap; align-items:center; gap:8px; padding:14px 20px; border-top:1px solid var(--border); }
.notes-actions .btn-primary { margin-left:auto; }
@media(max-width:767px) {
  .notes-actions { padding:10px 16px; }
  .notes-actions button { min-height:44px; }
}
</style>
