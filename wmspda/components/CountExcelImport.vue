<template>
  <view class="import">
    <view class="hint">选择仓库和货主后下载模板，填写货主商品编码即可显示商品名称。库位编码留空时，盘点该货品在所选仓库的全部有记录库位和批次。</view>
    <view class="actions">
      <button size="mini" :disabled="disabled || working || !form.warehouse_id || !form.owner_id" @click="download">下载 Excel 模板</button>
      <button size="mini" :disabled="disabled || working || !form.owner_id" @click="choose">{{ file ? '更换 Excel 文件' : '选择 Excel 文件' }}</button>
      <button size="mini" :disabled="disabled || working || !file || !form.owner_id" @click="preview">{{ working ? '处理中…' : '预览清单' }}</button>
      <text v-if="file">{{ file.name }}</text>
    </view>
    <view v-if="error" class="issue">{{ error }}</view>
    <template v-if="result">
      <view class="summary">有效货品 {{ result.product_count }} 种 · 预计盘点明细 {{ result.line_count }} 条</view>
      <view v-if="result.problem" class="issue">{{ result.problem }}</view>
      <scroll-view scroll-y class="rows">
        <view v-for="row in result.rows" :key="row.row" :class="['row', { issue: ['error','skipped'].includes(row.status) }]">
          <text>第 {{ row.row }} 行</text><text>{{ row.code }} {{ row.name }}</text>
          <text>{{ row.location || '全部库位' }}</text><text>{{ row.message }}</text>
        </view>
      </scroll-view>
      <view v-if="result.skipped && result.preview_token" class="actions">
        <switch :checked="confirmed" :disabled="disabled" @change="confirmed = $event.detail.value"/><text>确认跳过 {{ result.skipped }} 条无可盘明细的记录</text>
      </view>
    </template>
  </view>
</template>
<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { api } from '@/utils/request'
import { chooseExcelFile } from '@/utils/excelFilePicker'
import { countError, countPayload } from '@/utils/counting'

const props = defineProps({ form: { type: Object, required: true }, disabled: Boolean })
const file = ref(null), result = ref(null), confirmed = ref(false)
const working = ref(false), error = ref('')
let version = 0
function invalidate() {
  version++
  working.value = false
  result.value = null
  confirmed.value = false
  error.value = ''
}
watch(() => [props.form.owner_id, props.form.warehouse_id, props.form.exclude_zero_onhand, props.form.max_lines], invalidate, { flush: 'sync' })
onBeforeUnmount(invalidate)

const canSave = computed(() => Boolean(
  file.value && props.form.warehouse_id && props.form.owner_id && !working.value &&
  (!result.value || (result.value.preview_token && (!result.value.skipped || confirmed.value)))
))

async function prepareDraft() {
  if (!canSave.value) return null
  if (!result.value) await preview()
  if (!canSave.value || !result.value?.preview_token) return null
  return { preview_token: result.value.preview_token, confirm_skip: confirmed.value }
}

defineExpose({ canSave, prepareDraft })

async function download() {
  working.value = true
  const seq = version
  try {
    const saved = await api.downloadCountTemplate({ warehouse_id: props.form.warehouse_id, owner_id: props.form.owner_id })
    if (saved.tempFilePath) uni.openDocument({ filePath: saved.tempFilePath, fileType: 'xlsx', showMenu: true })
  } catch (err) { if (version === seq) error.value = countError(err) }
  finally { if (version === seq) working.value = false }
}
async function choose() {
  invalidate()
  file.value = null
  const seq = version
  working.value = true
  try {
    const chosen = await chooseExcelFile({ fallbackName: '盘点货品清单.xlsx', cachePrefix: 'count-import' })
    if (seq !== version) return
    if (!chosen.name.toLowerCase().endsWith('.xlsx') || chosen.size > 5 * 1024 * 1024) throw new Error('请选择不超过 5 MB 的 .xlsx 文件')
    file.value = chosen
  } catch (err) {
    if (seq === version && !/cancel|取消/i.test(err?.errMsg || err?.message || '')) error.value = countError(err)
  } finally { if (seq === version) working.value = false }
}
async function preview() {
  invalidate()
  const seq = version
  working.value = true
  try {
    const data = await api.previewCountExcel(file.value.path, countPayload(props.form))
    if (seq !== version) return
    result.value = data
  } catch (err) { if (seq === version) error.value = countError(err) }
  finally { if (seq === version) working.value = false }
}
</script>
<style scoped>
.import{margin:16px 0}.hint,.actions,.summary,.row{font-size:14px;line-height:1.6}.hint{color:#475569}.actions,.row{display:flex;align-items:center;gap:10px;flex-wrap:wrap}.actions,.summary{margin:12px 0}.actions button{margin:0}.summary{font-weight:600}.rows{max-height:340px}.row{border-bottom:1px solid #e2e8f0;padding:6px 0;overflow-wrap:anywhere}.issue{color:#9a3412}
@media(min-width:900px){.row{display:grid;grid-template-columns:6em minmax(10em,2fr) minmax(8em,1fr) minmax(12em,2fr)}}
</style>
