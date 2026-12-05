import { computed, ref, watch } from 'vue'
import { countError, countStatus, hasUnsavedCounts, sameCountQuantity, validCountQuantity } from './lines'

// Keep responses scoped to the current account and visible page, including writes.
export function useCountSession({ api, auth, confirm = async () => true }) {
  const rows = ref([]), task = ref(null), lines = ref([]), error = ref('')
  const loading = ref(false), busy = ref(false), denied = ref(false)
  let version = 0
  const identity = () => String(auth.access || '')
  const manager = computed(() => auth.canManageCount && !denied.value)
  const invalidate = () => { version += 1; loading.value = false }
  const clear = () => { invalidate(); rows.value = []; task.value = null; lines.value = [] }
  const unwatch = watch(identity, clear, { flush: 'sync' })
  const fail = err => {
    error.value = countError(err)
    if ([401, 404].includes(Number(err?.statusCode))) {
      task.value = null; lines.value = []
    }
    if (Number(err?.statusCode) === 403) {
      denied.value = true
      rows.value = []; task.value = null; lines.value = []
      if (auth.profile?.capabilities) auth.profile.capabilities.can_manage_count = false
    }
  }
  async function authorize() {
    await auth.loadProfile({ force: true })
    denied.value = false
  }
  async function load({ stage = 'work', id = null, refreshAuth = false } = {}) {
    const seq = ++version, account = identity()
    loading.value = true; error.value = ''
    try {
      if (refreshAuth) await authorize()
      if (seq !== version || account !== identity()) return
      if (!id && stage !== 'work' && !manager.value) throw new Error('无盘点管理权限')
      const result = id ? await Promise.all([api.countTaskDetail(id), api.countTaskLines(id)]) : await api.countTasks({ stage })
      if (seq !== version || account !== identity()) return
      if (id) {
        task.value = result[0]
        lines.value = (Array.isArray(result[1]) ? result[1] : result[1]?.results || []).map(line => ({ ...line, _qty: line.count_status === 'COUNTED' ? String(line.qty_counted) : '' }))
      } else rows.value = Array.isArray(result) ? result : result?.results || []
    } catch (err) {
      if (seq === version && account === identity()) fail(err)
    } finally {
      // A newer load owns its loading state.
      if (seq === version) loading.value = false
    }
  }
  async function act(action, payload, message, onSuccess) {
    if (busy.value || loading.value || denied.value) return null
    const managed = ['create', 'release', 'cancel', 'approve', 'reject', 'post'].includes(action)
    if (managed && !manager.value) { error.value = '无盘点管理权限'; return null }
    busy.value = true; error.value = ''
    const account = identity(), seq = version, id = task.value?.id
    try {
      if (message && !await confirm(message)) return null
      if (account !== identity() || seq !== version) return null
      if (managed && !manager.value) { error.value = '无盘点管理权限'; return null }
      const methods = { create: 'createCountTask', release: 'releaseCountTask', cancel: 'cancelCountTask', approve: 'approveCountTask', reject: 'rejectCountTask', post: 'postCountTask', claim: 'claimCountTask', submit: 'submitCountTask', record: 'recordCount' }
      const result = action === 'create' ? await api[methods[action]](payload) : await api[methods[action]](id, payload)
      if (account !== identity() || seq !== version) return null
      onSuccess?.(result)
      return result
    } catch (err) {
      if (account !== identity() || seq !== version) return null
      const status = Number(err?.statusCode || 0)
      if (action === 'release' && (!status || status === 408 || status >= 500)) {
        try {
          const latest = await api.countTaskDetail(id)
          if (account !== identity() || seq !== version) return null
          if (['RELEASED', 'IN_PROGRESS', 'COMPLETED'].includes(latest.status)) return latest
          task.value = latest
          error.value = ['DRAFT', 'READY'].includes(latest.status)
            ? `${countError(err)}。任务仍待发布，请重试。`
            : `任务当前状态：${countStatus(latest)}`
        } catch (lookupError) {
          if (account !== identity() || seq !== version) return null
          fail(lookupError)
          error.value = `发布结果尚未确认，请刷新任务状态。${error.value}`
        }
      } else {
        fail(err)
      }
      return null
    } finally { busy.value = false }
  }
  const canRecord = computed(() => Boolean(task.value?.can_record)
    && ['RELEASED', 'IN_PROGRESS'].includes(task.value.status))
  const hasUnsaved = computed(() => hasUnsavedCounts(lines.value))
  const canSubmit = computed(() => canRecord.value && !busy.value && !loading.value
    && !hasUnsaved.value && lines.value.length > 0
    && lines.value.every(line => line.count_status === 'COUNTED'))

  async function saveLine(line, barcode, createId) {
    if (!canRecord.value || busy.value || loading.value) return false
    if (!validCountQuantity(line._qty)) {
      error.value = '实盘数量须在 0～99999999999999.9999 之间，最多四位小数'
      return false
    }
    const quantity = String(line._qty)
    if (line._pendingRecord?.qty_counted !== quantity) {
      line._pendingRecord = {
        line_id: line.id, qty_counted: quantity, client_seq: createId(), barcode,
      }
    }
    const result = await act('record', line._pendingRecord, null, saved => {
      line.qty_counted = saved.qty_counted
      // Keep an equivalent draft intact when the API adds decimal padding.
      if (String(line._qty) === quantity && !sameCountQuantity(quantity, saved.qty_counted)) {
        line._qty = saved.qty_counted
      }
      line.count_status = 'COUNTED'
      if (line.qty_diff !== undefined) line.qty_diff = saved.qty_diff
      line._pendingRecord = null
      task.value.status = 'IN_PROGRESS'
    })
    return Boolean(result)
  }

  async function submit(message) {
    if (!canSubmit.value) return null
    const result = await act('submit', {}, message)
    if (result) clear()
    return result
  }

  return {
    rows, task, lines, error, loading, busy, denied, manager, canRecord, canSubmit, hasUnsaved,
    load, act, saveLine, submit, authorize, invalidate, dispose: () => { clear(); unwatch() },
  }
}
