<template>
  <view class="excel-card">
    <view class="actions">
      <button size="mini" :disabled="blocked" @click="download">下载实盘表</button>
      <button size="mini" :disabled="blocked" @click="choose">导入实盘数</button>
    </view>
    <text class="note">只填「实盘数量」列，按表中基本单位填写。留空可稍后补盘，填 0 表示实际库存为零。</text>
    <text v-if="hasUnsaved" class="note">请先保存页面上修改的实盘数量，再导入 Excel。</text>
    <text v-if="fileName" class="note">{{ fileName }}</text>
    <text v-if="working" class="note">处理中…</text>
    <text v-if="error" class="error">{{ error }}</text>
    <template v-if="preview">
      <text class="note">待导入 {{ preview.pending }} 行 · 已录同值 {{ preview.same }} 行 · 留空 {{ preview.blank }} 行 · 错误 {{ preview.errors.length }} 行</text>
      <view v-if="preview.errors.length" class="issues">
        <text v-for="issue in issues" :key="issue.row" class="error">第 {{ issue.row }} 行　{{ issue.message }}</text>
        <view v-if="pages > 1" class="actions">
          <button size="mini" :disabled="page === 1" @click="page--">上一页</button>
          <text>{{ page }} / {{ pages }}</text>
          <button size="mini" :disabled="page === pages" @click="page++">下一页</button>
        </view>
      </view>
      <button v-else-if="preview.preview_token" type="primary" size="mini" :disabled="blocked" @click="confirm">确认导入 {{ preview.pending }} 行</button>
    </template>
  </view>
</template>
<script setup>
import { computed, onBeforeUnmount, ref } from 'vue'
import { api } from '@/utils/request'
import { chooseExcelFile } from '@/utils/excelFilePicker'
import { countError } from '@/utils/counting'

const props = defineProps({ taskId: { type: Number, required: true }, disabled: Boolean, hasUnsaved: Boolean })
const emit = defineEmits(['working', 'imported'])
const working = ref(false), error = ref(''), preview = ref(null), fileName = ref(''), page = ref(1)
const pages = computed(() => Math.ceil((preview.value?.errors.length || 0) / 20))
const issues = computed(() => preview.value?.errors.slice((page.value - 1) * 20, page.value * 20))
const blocked = computed(() => props.disabled || props.hasUnsaved || working.value)
let active = true, selectedFile = null
function releaseFile() {
  selectedFile?.cleanup?.()
  selectedFile = null
}
function setWorking(value) { working.value = value; emit('working', value) }
onBeforeUnmount(() => { active = false; releaseFile(); setWorking(false) })

async function download() {
  if (blocked.value) return
  setWorking(true)
  error.value = ''
  try {
    const saved = await api.downloadCountResultTemplate(props.taskId)
    if (active && saved.tempFilePath) {
      uni.openDocument({
        filePath: saved.tempFilePath, fileType: 'xlsx', showMenu: true,
        fail: () => { if (active) error.value = '无法打开实盘表，请确认设备上已安装能打开 Excel 的应用。' },
      })
    }
  } catch (err) { if (active) error.value = countError(err) }
  finally { if (active) setWorking(false) }
}
async function choose() {
  if (blocked.value) return
  setWorking(true)
  releaseFile()
  preview.value = null; error.value = ''; fileName.value = ''; page.value = 1
  try {
    const file = await chooseExcelFile({ fallbackName: '盘点实盘表.xlsx', cachePrefix: 'count-results', maxBytes: 5 * 1024 * 1024 })
    if (!active) { file.cleanup?.(); return }
    selectedFile = file
    if (!file.name.toLowerCase().endsWith('.xlsx') || file.size > 5 * 1024 * 1024) throw new Error('请选择不超过 5 MB 的 .xlsx 实盘表')
    fileName.value = file.name
    const data = await api.previewCountResults(props.taskId, file.path)
    if (active) preview.value = data
  } catch (err) {
    if (active && !/cancel|取消/i.test(err?.errMsg || err?.message || '')) error.value = countError(err)
  } finally {
    if (!preview.value?.preview_token) releaseFile()
    if (active) setWorking(false)
  }
}
async function confirm() {
  if (blocked.value || !preview.value?.preview_token) return
  setWorking(true)
  error.value = ''
  try {
    const data = await api.confirmCountResults(props.taskId, selectedFile.path, preview.value.preview_token)
    if (!active) return
    preview.value = null; fileName.value = ''
    uni.showToast({ title: `已导入 ${data.imported} 行`, icon: 'none' })
    emit('imported')
  } catch (err) {
    if (!active) return
    if (err.statusCode === 409 && Array.isArray(err.data?.errors)) {
      preview.value = err.data
      error.value = '盘点结果已变化，本次未写入。请核对后重新导入。'
    } else {
      error.value = countError(err)
      if ([400, 401, 403, 404].includes(err.statusCode)) preview.value = null
    }
  } finally {
    if (!preview.value?.preview_token) releaseFile()
    if (active) setWorking(false)
  }
}
</script>
<style scoped>
.excel-card { padding: 16px; margin-bottom: 12px; border-radius: 8px; background: #fff; }
.actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.actions button { margin: 0; }
.note,.error { display: block; margin: 8px 0; overflow-wrap: anywhere; font-size: 14px; }
.error { color: #b91c1c; }
</style>
