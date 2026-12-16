import { inject, provide, ref } from 'vue'
import { request } from '../api'
import { toast } from '../store'

const writeLock = Symbol('settings-write')
export function provideSettingsLock(onFailure) {
  const writing = ref(false)
  provide(writeLock, { writing, onFailure })
  return writing
}

export function useSettingsLock() {
  return inject(writeLock).writing
}

// 设置分区的通用保存逻辑：只 PUT 本分区的字段（后端按合并保存处理）。
// 成功后短暂显示「已保存」，并按后端返回提示哪些字段要重启桥接才生效。
export function useSettingsSave() {
  const { writing, onFailure } = inject(writeLock, { writing: ref(false) })
  const saving = ref(false)
  const saved = ref(false)
  let savedTimer = null

  async function save(payload, { revision, onConflict } = {}) {
    if (writing.value) return false
    writing.value = saving.value = true
    saved.value = false
    let res
    try {
      res = await request('/api/config', {
        method: 'PUT', body: payload, silent: true,
        headers: revision ? { 'If-Match': revision } : {},
      })
    } finally {
      writing.value = saving.value = false
    }
    if (res.ok && res.data?.ok === true) {
      saved.value = true
      clearTimeout(savedTimer)
      savedTimer = setTimeout(() => { saved.value = false }, 3000)
      toast('配置已保存', 'success')
      const needRestart = Array.isArray(res.data.restart_required) ? res.data.restart_required : []
      if (needRestart.length) toast('从托盘重启桥接后生效：' + needRestart.join('、'), 'info', 6500)
      const ignored = Array.isArray(res.data.ignored_keys) ? res.data.ignored_keys : []
      if (ignored.length) toast('已忽略未知配置项：' + ignored.join('、'), 'info', 8000)
      return true
    }
    onFailure?.()
    if (res.status === 412) onConflict?.()
    toast('保存失败：' + (res.data?.error || (res.status ? `HTTP ${res.status}` : '请求失败')), 'error')
    return false
  }

  return { saving, saved, save }
}
