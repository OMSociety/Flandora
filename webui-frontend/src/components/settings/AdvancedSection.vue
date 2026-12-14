<script setup>
import { computed, ref, watch } from 'vue'
import AppIcon from '../AppIcon.vue'
import SectionFoot from './SectionFoot.vue'
import { useSettingsSave } from '../../composables/useSettingsSave'
import ConfirmDialog from '../ConfirmDialog.vue'
import { get } from '../../api'

const props = defineProps({
  cfg: { type: Object, required: true },
  active: { type: Boolean, default: false },
})
const emit = defineEmits(['reload', 'dirty'])

const jsonText = ref('')
const parsed = computed(() => {
  try {
    const data = JSON.parse(jsonText.value)
    return data && typeof data === 'object' && !Array.isArray(data) ? data : null
  } catch { return null }
})
const { saving, saved, save } = useSettingsSave()

// 每次打开面板或配置重载后，都从当前配置重新生成文本。
// 未保存的编辑（`edited`）不被覆盖：切走再切回来该看到自己写的内容，
// 而不是被悄悄换回保存过的值。
const baseline = ref('')
const edited = computed(() => jsonText.value !== baseline.value)
const staleBase = ref(false)
const discardDialog = ref(false)
watch(edited, (value) => emit('dirty', value))

function resync() {
  jsonText.value = JSON.stringify(props.cfg, null, 2)
  baseline.value = jsonText.value
  staleBase.value = false
  discardDialog.value = false
}
watch(() => props.cfg, () => {
  // 底稿变过（别处保存过配置）：不覆盖手上的编辑，只标出它基于改动前的值。
  if (edited.value) { staleBase.value = JSON.stringify(props.cfg, null, 2) !== baseline.value; return }
  if (props.active) resync()
})

// 右栏说明来自后端的字段表（fields.FIELDS）：文案只有一份来源，前端不抄。
// 说明不随配置值变化，切到这个分区时取一次即可；失败则下次进入重试。
const schema = ref([])
const schemaError = ref('')
let schemaLoaded = false
async function loadSchema() {
  schemaError.value = ''
  const res = await get('/api/config/schema', true)
  if (res.ok && res.data && Array.isArray(res.data.fields)) {
    schema.value = res.data.fields
    schemaLoaded = true
  } else {
    schemaError.value = res.data?.error || `HTTP ${res.status}`
  }
}

watch(() => props.active, (on) => {
  if (!on) return
  // 切走再切回来只同步底稿：没保存的编辑留着，否则看起来像被自动保存了。
  if (!edited.value) resync()
  if (!schemaLoaded) loadSchema()
}, { immediate: true })

function formatDefault(value) {
  return value === undefined ? '' : JSON.stringify(value)
}

async function apply() {
  if (!parsed.value || !edited.value || staleBase.value) return
  const ok = await save(parsed.value)
  if (ok) {
    // 存下去了：编辑框就是新底稿。先认下来（否则重载回来会被当成未保存编辑而卡住），
    // 随后 reload 回来的配置会再按服务端归一化后的值刷一遍。
    baseline.value = jsonText.value
    staleBase.value = false
    emit('reload')
  }
}
</script>

<template>
  <section class="card settings-section" aria-labelledby="advanced-heading">
    <div class="section-head">
      <div>
        <h3 id="advanced-heading" class="card-title">高级</h3>
        <p class="card-description">这里只列配置项；左边改值，右边是每个键的说明与默认值。</p>
      </div>
      <span class="badge" :class="parsed ? 'badge-green' : 'badge-red'">{{ parsed ? '格式有效' : '格式错误' }}</span>
    </div>
    <div class="advanced-grid">
      <textarea v-model="jsonText" class="textarea json-text" aria-label="原始 JSON 配置" :aria-invalid="!parsed" :readonly="saving" spellcheck="false"></textarea>
      <aside class="schema-panel" aria-label="配置项说明">
        <p v-if="schemaError" class="schema-error">读取配置项说明失败：{{ schemaError }}</p>
        <p v-else-if="!schema.length" class="schema-empty">正在读取配置项说明…</p>
        <ul v-else class="schema-list">
          <li v-for="item in schema" :key="item.key" class="schema-item">
            <div class="schema-head">
              <code class="schema-key">{{ item.key }}</code>
              <span v-if="item.restart" class="schema-restart">改后需重启</span>
            </div>
            <p class="schema-desc">{{ item.desc }}</p>
            <p class="schema-default">默认值 <code>{{ formatDefault(item.default) }}</code></p>
          </li>
        </ul>
      </aside>
    </div>
    <p v-if="!parsed" class="schema-error" role="alert">请填写有效的 JSON 对象，最外层用花括号。</p>
    <p v-if="staleBase" class="json-stale" role="alert">
      <AppIcon name="CircleAlert" :size="14" />
      <span>其他区域已更新配置。为避免覆盖新值，请先复制要保留的改动，刷新后再编辑。</span>
      <button type="button" class="json-stale-refresh" @click="discardDialog = true">放弃编辑并刷新</button>
    </p>
    <SectionFoot :saving="saving" :saved="saved && !edited" :disabled="!parsed || !edited || staleBase" label="应用并保存" hint="提交编辑框中的所有配置项，不含其他区域的未保存改动。" @save="apply" />
    <ConfirmDialog :open="discardDialog" title="放弃 JSON 编辑" message="编辑框里的未保存改动将被最新配置替换。" confirm-text="放弃编辑" danger @confirm="resync" @cancel="discardDialog = false" />
  </section>
</template>

<style scoped>
.settings-section { min-height:0; box-shadow:none; padding:20px; }
.section-head .card-description { margin-bottom:0; }
.advanced-grid { display:grid; grid-template-columns:minmax(0,1fr) 300px; gap:14px; align-items:start; margin-top:14px; }
.json-text { min-height:50vh; font-family:var(--mono); font-size:12px; line-height:1.7; tab-size:2; }
.schema-panel { position:sticky; top:12px; align-self:start; max-height:calc(100vh - 170px); overflow-y:auto; padding:12px 14px; border:1px solid var(--border); border-radius:10px; background:var(--inset); }
.schema-list { list-style:none; display:flex; flex-direction:column; gap:12px; }
.schema-item { padding-top:12px; border-top:1px dashed var(--border); }
.schema-item:first-child { padding-top:0; border-top:0; }
.schema-head { display:flex; flex-wrap:wrap; align-items:center; gap:6px; }
.schema-key { font-family:var(--mono); font-size:11px; color:var(--text); }
.schema-restart { padding:1px 6px; border:1px solid var(--border); border-radius:999px; font-size:10px; color:var(--warning); }
.schema-desc { margin-top:5px; font-size:11px; line-height:1.75; color:var(--muted); }
.schema-default { margin-top:5px; font-size:10px; color:var(--faint); }
.schema-default code { font-family:var(--mono); font-size:10px; color:var(--muted); }
.schema-error { font-size:11px; line-height:1.7; color:var(--danger); }
.schema-empty { font-size:11px; color:var(--muted); }
.json-stale { display:flex; flex-wrap:wrap; align-items:center; gap:6px; margin-top:12px; font-size:11px; line-height:1.75; color:var(--warning); }
.json-stale .app-icon { flex:none; }
.json-stale-refresh { padding:0; border:0; background:none; color:var(--primary-deep); font-family:inherit; font-size:11px; text-decoration:underline; cursor:pointer; }
@media(max-width:1199px) {
  .advanced-grid { grid-template-columns:1fr; }
  .schema-panel { position:static; max-height:none; }
}
@media(max-width:767px) { .settings-section { padding:17px; } .json-text { min-height:42vh; } }
</style>
