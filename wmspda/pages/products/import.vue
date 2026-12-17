<template>
  <view class="page product-import-page">
    <view v-if="profileReady && !canImport" class="card denied-card">
      <view class="card-title">暂无商品导入权限</view>
      <view class="muted">请联系管理员授予商品新增权限；跨货主导入还需要跨货主管理权限。</view>
    </view>

    <template v-else>
      <view v-if="pendingBatch && canReceive && !uploading" class="card" data-testid="pending-receipt">
        <view class="card-title">上次收货结果待确认</view>
        <view class="muted">仓库 {{ pendingWarehouse }} · 批次 {{ pendingBatch.requestId }}</view>
        <view class="tips">请先查询原收货单。暂未查到时，可选回原文件用同一批次号重试，避免重复收货。</view>
        <button class="primary-btn" :disabled="busy" @click="lookupReceipt">查询收货结果</button>
        <button class="primary-btn outline-btn" :disabled="busy" @click="startNewBatch">已核对，另开新批次</button>
      </view>
      <view v-if="recoveryError" class="card tips">{{ recoveryError }}</view>
      <view class="card">
        <view class="card-title">1. 下载标准模板</view>
        <view class="muted">请使用系统模板填写，只支持 .xlsx，单次最多 1000 条、5 MB。</view>
        <view class="muted">基本单位的类型和小数位数由系统自动识别，无需填写；新单位请先在 admin 的计量单位中创建并启用。</view>
        <button class="primary-btn outline-btn" :disabled="busy" @click="downloadTemplate">
          {{ downloading ? '模板下载中…' : '下载 Excel 模板' }}
        </button>
      </view>

      <view class="card">
        <view class="card-title">2. 选择填写好的文件</view>
        <view class="file-box" :class="{ selected: selectedFile.path }">
          <view class="file-icon">📄</view>
          <view class="file-info">
            <view class="file-name">{{ selectedFile.name || '尚未选择文件' }}</view>
            <view class="muted">{{ selectedFile.path ? formatSize(selectedFile.size) : '仅支持 .xlsx' }}</view>
          </view>
          <text v-if="selectedFile.path && !busy" class="clear-link" @click="resetFile">清除</text>
        </view>
        <button class="primary-btn outline-btn" :disabled="busy || !canImport" @click="selectFile">
          {{ selecting ? '正在打开文件…' : '选择 Excel' }}
        </button>
      </view>

      <view class="card">
        <view class="card-title">3. 选择自动收货仓库（按需）</view>
        <template v-if="canReceive">
          <!-- #ifdef H5 -->
          <button class="picker-box warehouse-trigger" :aria-expanded="warehouseListOpen"
                  :aria-label="'选择自动收货仓库，当前为' + selectedWarehouseLabel"
                  :disabled="busy || !!pendingBatch" @click="warehouseListOpen = !warehouseListOpen">
            {{ selectedWarehouseLabel }}
          </button>
          <view v-if="warehouseListOpen" class="warehouse-options" role="group" aria-label="可选自动收货仓库">
            <button class="warehouse-option" :disabled="busy" :aria-pressed="selectedWarehouseId === null"
                    @click="chooseWarehouse(null)">{{ warehouseLabels[0] }}</button>
            <button v-for="(warehouse, index) in readyWarehouses" :key="warehouse.id"
                    class="warehouse-option" :disabled="busy" :aria-pressed="selectedWarehouseId === warehouse.id"
                    @click="chooseWarehouse(warehouse.id)">{{ warehouseLabels[index + 1] }}</button>
          </view>
          <!-- #endif -->
          <!-- #ifndef H5 -->
          <picker :range="warehouseLabels" :value="warehouseIndex" :disabled="busy || !!pendingBatch" @change="selectWarehouse">
            <view class="picker-box">{{ selectedWarehouseLabel }}</view>
          </picker>
          <!-- #endif -->
          <view class="muted warehouse-help">
            基本单位数量为空或 0 时可不选；填写正数时必须选择已配置默认收货库位的仓库。
          </view>
          <view class="muted">已有商品补填数量后导入会沿用原商品编号和 SKU；同名同规格商品无法唯一匹配时，请填写已有货主商品编码。</view>
          <view v-if="unreadyWarehouseCount" class="muted">
            另有 {{ unreadyWarehouseCount }} 个仓库尚未配置可用的默认收货库位。
          </view>
          <view v-if="selectedWarehouse" class="batch-field">
            <view>到货批次号（选填）</view>
            <input class="batch-input" :value="pendingBatch?.requestId || batchNumber"
                   :disabled="busy || !!pendingBatch" :maxlength="65"
                   placeholder="留空自动生成，重传请用原批次号"
                   @input="batchNumber = $event.detail.value" />
            <view class="muted">同仓同批请用同一编号。留空时，相同内容只返回原单。另一批到货请填新编号。</view>
            <button v-if="!pendingBatch && batchNumber.trim()" class="primary-btn outline-btn"
                    :disabled="busy" @click="lookupReceipt">按批次号查询原收货单</button>
          </view>
        </template>
        <view v-else class="tips">当前账号不能在商品导入时自动收货，请将基本单位数量留空或填 0。</view>
      </view>

      <view
        v-if="result"
        id="product-import-result"
        data-testid="product-import-result"
        class="card result-card"
      >
        <view class="result-head">
          <view class="card-title">{{ result.idempotent ? '原批次导入结果' : '导入结果' }}</view>
          <text class="clear-link" @click="clearResult">清除结果</text>
        </view>
        <view class="summary-grid">
          <view class="summary-item">
            <text class="summary-number">{{ result.total_rows || 0 }}</text>
            <text class="summary-label">总行数</text>
          </view>
          <view class="summary-item success">
            <text class="summary-number">{{ result.created_count || 0 }}</text>
            <text class="summary-label">新增</text>
          </view>
          <view class="summary-item warning">
            <text class="summary-number">{{ result.skipped_count || 0 }}</text>
            <text class="summary-label">跳过</text>
          </view>
          <view class="summary-item danger">
            <text class="summary-number">{{ result.error_count || 0 }}</text>
            <text class="summary-label">错误</text>
          </view>
        </view>

        <view v-if="result.receipts?.length" class="result-section">
          <view class="section-heading success-text">自动收货完成</view>
          <view v-if="result.idempotent" class="tips">
            {{ result.matched_by_content ? '发现同仓相同内容，已取回原单' : '已取回原批次结果' }}，本次未重复入库。
            <text v-if="result.matched_by_content">如确为另一批到货，请填新批次号后导入。</text>
          </view>
          <view v-if="result.request_id" class="muted">批次 {{ result.request_id }}</view>
          <view v-for="receipt in result.receipts" :key="`receipt-${receipt.task_id}`" class="result-line ok-line">
            {{ receipt.owner_code }} · {{ receipt.warehouse_code }} · 收货单 {{ receipt.task_no }} · {{ receipt.item_count }} 个商品
          </view>
        </view>

        <view v-if="result.created?.length" class="result-section">
          <view class="section-heading success-text">新增成功</view>
          <view v-for="item in result.created" :key="`created-${item.row}`" class="result-line ok-line">
            第 {{ item.row }} 行：{{ item.code }} · {{ item.name }}
          </view>
        </view>

        <view v-if="result.reused?.length" class="result-section" data-testid="product-import-reused">
          <view class="section-heading success-text">已有商品入库 {{ result.reused_count }} 条（编号保持不变）</view>
          <view v-for="item in result.reused" :key="`reused-${item.product_id}`" class="result-line ok-line">
            第 {{ item.row }} 行：{{ item.code }} · SKU {{ item.sku }} · {{ item.name }} · 入库 {{ item.received_qty }}
          </view>
        </view>

        <view v-if="result.skipped?.length" class="result-section">
          <view class="section-heading warning-text">已跳过</view>
          <view v-for="item in result.skipped" :key="`skipped-${item.row}`" class="result-line warning-line">
            第 {{ item.row }} 行（{{ item.code || '未识别编码' }}）：{{ item.reason }}
          </view>
        </view>

        <view v-if="result.errors?.length" class="result-section">
          <view class="section-heading danger-text">请修改后重新导入</view>
          <view v-for="(item, index) in result.errors" :key="`error-${item.row}-${index}`" class="result-line error-line">
            第 {{ item.row }} 行 · {{ item.field }}：{{ item.message }}
          </view>
        </view>
      </view>

      <view class="card">
        <view class="card-title">4. 上传并导入</view>
        <view class="tips">
          系统会先校验整份文件。分类和基本单位可按名称填写；任一商品、字典或自动收货发生错误，整批都不会写入。
        </view>
        <button
          class="primary-btn"
          :disabled="!selectedFile.path || busy || !canImport || !canSubmitBatch"
          @click="submitImport"
        >
          {{ uploading ? '正在校验并导入…' : '上传并导入商品' }}
        </button>
      </view>
    </template>
  </view>
</template>

<script setup>
import { computed, nextTick, reactive, ref } from 'vue'
import { onShow } from '@dcloudio/uni-app'
import { useAuth } from '@/store/auth'
import { api, BASE_URL, createIdempotencyUuid } from '@/utils/request'
import { chooseExcelFile } from '@/utils/excelFilePicker'
import { beginImport, finishImport, pendingImport, productImportScope } from '@/utils/productImportRecovery'

const MAX_FILE_SIZE = 5 * 1024 * 1024
const auth = useAuth()
const downloading = ref(false)
const selecting = ref(false)
const uploading = ref(false)
const checking = ref(false)
const pendingBatch = ref(null)
const batchNumber = ref('')
const recoveryError = ref('')
const scope = computed(() => productImportScope(BASE_URL, auth.profile?.user?.id))
const result = ref(null)
const selectedFile = reactive({ path: '', name: '', size: 0 })
const warehouses = ref([])
const selectedWarehouseId = ref(null)
const warehouseListOpen = ref(false)
let selectionAccount
let optionsRequest = 0
let hasSelectedWarehouse = false

const profileReady = computed(() => auth.profileLoaded)
const canImport = computed(() => auth.canImportProducts)
const canReceive = computed(() => canImport.value &&
  (auth.profile?.capabilities?.can_receive_product_import ?? auth.canReceiveWithoutOrder) === true)
const busy = computed(() => downloading.value || selecting.value || uploading.value || checking.value)
const readyWarehouses = computed(() => warehouses.value.filter((item) => item.receipt_ready))
const warehouseLabels = computed(() => [
  '不选择（仅建档）',
  ...readyWarehouses.value.map((item) => `${item.code} · ${item.name} · ${item.default_receive_location?.code || ''}`),
])
const warehouseIndex = computed(() => readyWarehouses.value.findIndex(item => item.id === selectedWarehouseId.value) + 1)
const selectedWarehouse = computed(() => canReceive.value && readyWarehouses.value[warehouseIndex.value - 1] || null)
const selectedWarehouseLabel = computed(() => warehouseLabels.value[warehouseIndex.value] || warehouseLabels.value[0])
const unreadyWarehouseCount = computed(() => warehouses.value.filter((item) => !item.receipt_ready).length)
const pendingWarehouse = computed(() => warehouses.value.find(w => w.id === pendingBatch.value?.warehouseId)?.name || pendingBatch.value?.warehouseId)
const canSubmitBatch = computed(() => {
  if (pendingBatch.value) return pendingBatch.value.warehouseId === selectedWarehouse.value?.id
  return !selectedWarehouse.value || !recoveryError.value
})

onShow(async () => {
  try {
    await auth.loadProfile({ force: true })
    if (selectionAccount !== auth.profile?.user?.id) {
      selectionAccount = auth.profile?.user?.id
      hasSelectedWarehouse = false
      warehouseListOpen.value = false
      warehouses.value = []
      selectedWarehouseId.value = null
      resetFile()
      clearResult()
      pendingBatch.value = null
      batchNumber.value = ''
      recoveryError.value = ''
    }
    if (canReceive.value) await loadWarehouseOptions()
  } catch (error) {
    console.warn('商品导入权限或仓库资料加载失败', error)
  }
})

async function loadWarehouseOptions() {
  const request = ++optionsRequest
  const account = auth.profile?.user?.id
  const data = await api.productImportWarehouses()
  if (request !== optionsRequest || account !== auth.profile?.user?.id || !canReceive.value) return
  warehouses.value = Array.isArray(data?.results) ? data.results : []
  try {
    pendingBatch.value = pendingImport(scope.value) || pendingBatch.value
    recoveryError.value = ''
  } catch (error) {
    recoveryError.value = error.message || '读取收货批次失败，请先核对原收货单。'
  }
  if (pendingBatch.value) {
    warehouseListOpen.value = false
    selectedWarehouseId.value = pendingBatch.value.warehouseId
  } else if (!hasSelectedWarehouse) {
    const preferred = readyWarehouses.value.find(item => (
      item.name === '大仓' && item.default_receive_location?.code === '8-1-1-1'
    ))
    selectedWarehouseId.value = preferred?.id ?? null
  } else if (!selectedWarehouse.value) {
    selectedWarehouseId.value = null
  }
}

function chooseWarehouse(id) {
  if (pendingBatch.value || busy.value) return
  if (selectedWarehouseId.value !== id) batchNumber.value = ''
  hasSelectedWarehouse = true
  selectedWarehouseId.value = id
  warehouseListOpen.value = false
}

function selectWarehouse(event) {
  const index = Number(event.detail.value)
  chooseWarehouse(readyWarehouses.value[index - 1]?.id ?? null)
}

function formatSize(size) {
  const bytes = Number(size || 0)
  if (!bytes) return '大小未知'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(2)} MB`
}

function resetFile() {
  selectedFile.path = ''
  selectedFile.name = ''
  selectedFile.size = 0
}

function clearResult() {
  result.value = null
}

async function scrollToResult() {
  await nextTick()
  if (typeof uni.pageScrollTo === 'function') {
    uni.pageScrollTo({ selector: '#product-import-result', duration: 250 })
  }
}

async function downloadTemplate() {
  if (!canImport.value || busy.value) return
  downloading.value = true
  try {
    const downloaded = await api.downloadProductImportTemplate()
    if (downloaded?.tempFilePath && typeof uni.openDocument === 'function') {
      uni.openDocument({
        filePath: downloaded.tempFilePath,
        fileType: 'xlsx',
        showMenu: true,
        fail: () => uni.showToast({ title: '模板已下载，请到下载目录查看', icon: 'none' }),
      })
    } else {
      uni.showToast({ title: '模板下载完成', icon: 'none' })
    }
  } catch (error) {
    console.error('download product template failed', error)
    uni.showToast({ title: error?.message || '模板下载失败', icon: 'none' })
  } finally {
    downloading.value = false
  }
}

async function selectFile() {
  if (busy.value) return
  selecting.value = true
  try {
    const file = await chooseExcelFile()
    const name = file?.name || ''
    if (!name.toLowerCase().endsWith('.xlsx')) {
      uni.showToast({ title: '请选择 .xlsx 文件', icon: 'none' })
      return
    }
    if (file.size && file.size > MAX_FILE_SIZE) {
      uni.showToast({ title: '文件不能超过 5 MB', icon: 'none' })
      return
    }
    selectedFile.path = file.path
    selectedFile.name = name
    selectedFile.size = Number(file.size || 0)
    result.value = null
  } catch (error) {
    const message = String(error?.message || error?.errMsg || '')
    if (!message.includes('取消') && !message.includes('cancel')) {
      uni.showToast({ title: message || '选择文件失败', icon: 'none' })
    }
  } finally {
    selecting.value = false
  }
}

function clearBatch(accountScope, batch) {
  if (!batch) return
  finishImport(accountScope, batch)
  if (scope.value === accountScope && pendingBatch.value?.requestId === batch.requestId &&
      pendingBatch.value.warehouseId === batch.warehouseId) {
    pendingBatch.value = null
    recoveryError.value = ''
  }
}

async function showImportResult(data, accountScope, batch) {
  if (scope.value !== accountScope) return
  const submittedId = data?.submitted_request_id || data?.request_id
  if (!Number.isInteger(data?.created_count) || !Array.isArray(data?.receipts) ||
      (submittedId && submittedId !== batch?.requestId)) {
    throw new Error('收货结果无法确认，请查询原批次。')
  }
  result.value = data
  resetFile()
  batchNumber.value = ''
  clearBatch(accountScope, batch)
  await scrollToResult()
  if (data.idempotent) return
  uni.showToast({
    title: `新增 ${data.created_count} 条，已有商品入库 ${data.reused_count || 0} 条`,
    icon: 'none',
    duration: 2200,
  })
}

function enteredBatchNumber() {
  const number = batchNumber.value.trim()
  if (number && !/^[a-zA-Z0-9._:-]{1,64}$/.test(number)) {
    throw new Error('批次号请填写 1–64 位字母、数字或 . _ : -')
  }
  return number
}

async function lookupReceipt() {
  if (busy.value || !canReceive.value) return
  const accountScope = scope.value
  checking.value = true
  try {
    const batch = pendingBatch.value || {
      warehouseId: selectedWarehouse.value.id, requestId: enteredBatchNumber(),
    }
    const data = await api.productImportResult(batch.warehouseId, batch.requestId)
    await showImportResult(data, accountScope, batch)
  } catch (error) {
    uni.showToast({ title: error?.message || '暂未查到结果，请保留原批次号。', icon: 'none' })
  } finally {
    checking.value = false
  }
}

function startNewBatch() {
  const batch = pendingBatch.value
  const accountScope = scope.value
  if (busy.value || !batch) return
  uni.showModal({
    title: '确认另开新批次？',
    content: '新批次会再次增加库存。请先核实原收货单和实物，确认是另一批到货后再继续。',
    confirmText: '另开批次',
    success: ({ confirm }) => {
      if (!confirm || accountScope !== scope.value || busy.value) return
      // Only an explicit confirmation may bypass automatic matching of identical files.
      const next = createIdempotencyUuid()
      clearBatch(accountScope, batch)
      batchNumber.value = next
      resetFile()
      clearResult()
    },
  })
}

async function submitImport() {
  if (!selectedFile.path || busy.value || !canImport.value || !canSubmitBatch.value) return
  const warehouseId = selectedWarehouse.value?.id || null
  const accountScope = scope.value
  const retry = pendingBatch.value
  let batch
  uploading.value = true
  warehouseListOpen.value = false
  result.value = null
  try {
    if (warehouseId) {
      const key = retry?.requestId || enteredBatchNumber()
      batch = beginImport(accountScope, warehouseId, () => key || createIdempotencyUuid(), {
        autoBatch: retry?.autoBatch ?? !key,
      })
      if (key && batch.requestId !== key) {
        throw new Error('另一页面有待确认的收货，请刷新并核实原收货单。')
      }
      pendingBatch.value = batch
    }
    const data = await api.importProductsExcel(selectedFile.path, warehouseId, batch)
    await showImportResult(data, accountScope, batch)
  } catch (error) {
    if (accountScope !== scope.value || error?.sessionChanged) return
    const rejected = error?.statusCode === 400 && (error?.data?.error_count > 0 || error?.data?.detail)
    if (batch && !retry && rejected) {
      clearBatch(accountScope, batch)
    }
    if (error?.data && Array.isArray(error.data.errors)) {
      result.value = error.data
      await scrollToResult()
    } else if (pendingBatch.value) {
      uni.pageScrollTo?.({ scrollTop: 0, duration: 200 })
    }
    const uncertain = pendingBatch.value &&
      (!error?.statusCode || error.statusCode >= 500 || error.statusCode < 300)
    uni.showToast({
      title: uncertain ? '收货结果待确认，请先查询原单' : (error?.message || '商品导入失败'),
      icon: 'none',
    })
  } finally {
    uploading.value = false
  }
}
</script>

<style scoped>
.product-import-page {
  min-height: 100vh;
  box-sizing: border-box;
  padding: 22rpx;
  background: #f3f4f6;
}
.card {
  margin: 0 0 20rpx;
  padding: 26rpx;
  border: 1rpx solid #e5e7eb;
  border-radius: 18rpx;
  background: #fff;
  box-shadow: 0 4rpx 16rpx rgba(15, 23, 42, .04);
}
.card-title {
  margin-bottom: 14rpx;
  color: #111827;
  font-size: 32rpx;
  font-weight: 700;
}
.muted {
  overflow-wrap: anywhere;
  color: #6b7280;
  font-size: 24rpx;
  line-height: 1.65;
}
.primary-btn {
  height: 82rpx;
  margin-top: 22rpx;
  border: 0;
  border-radius: 12rpx;
  background: #2563eb;
  color: #fff;
  font-size: 28rpx;
  line-height: 82rpx;
}
.primary-btn[disabled] {
  background: #cbd5e1;
  color: #64748b;
}
.outline-btn {
  border: 1rpx solid #2563eb;
  background: #fff;
  color: #2563eb;
}
.file-box {
  display: flex;
  align-items: center;
  min-height: 100rpx;
  margin-top: 18rpx;
  padding: 18rpx;
  border: 2rpx dashed #cbd5e1;
  border-radius: 14rpx;
  background: #f8fafc;
}
.file-box.selected {
  border-style: solid;
  border-color: #93c5fd;
  background: #eff6ff;
}
.file-icon { margin-right: 16rpx; font-size: 42rpx; }
.file-info { min-width: 0; flex: 1; }
.file-name {
  overflow: hidden;
  color: #1f2937;
  font-size: 27rpx;
  font-weight: 600;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.clear-link { padding: 8rpx; color: #2563eb; font-size: 24rpx; }
.tips {
  padding: 16rpx;
  border-radius: 12rpx;
  background: #fffbeb;
  color: #92400e;
  font-size: 24rpx;
  line-height: 1.65;
}
.picker-box {
  min-height: 76rpx;
  padding: 0 18rpx;
  border: 1rpx solid #cbd5e1;
  border-radius: 12rpx;
  background: #fff;
  color: #1f2937;
  font-size: 26rpx;
  line-height: 76rpx;
}
.warehouse-trigger, .warehouse-option {
  width: 100%;
  min-height: 44px;
  margin: 0;
  text-align: left;
  white-space: normal;
  overflow-wrap: anywhere;
}
.warehouse-trigger::after, .warehouse-option::after { border: 0; }
.warehouse-options {
  max-height: 240px;
  overflow-y: auto;
  border: 1px solid #cbd5e1;
  border-radius: 6px;
}
.warehouse-option {
  padding: 8px 12px;
  background: #fff;
  line-height: 1.4;
  font-size: inherit;
}
.warehouse-option[aria-pressed="true"] { background: #eff6ff; }
.warehouse-help { margin-top: 12rpx; }
.batch-field { margin-top: 20rpx; font-size: 26rpx; color: #374151; }
.batch-input {
  box-sizing: border-box;
  height: 82rpx;
  margin: 10rpx 0;
  padding: 0 18rpx;
  border: 1px solid #cbd5e1;
  border-radius: 12rpx;
  font-size: 26rpx;
}
.denied-card { margin-top: 20rpx; border-color: #fecaca; background: #fef2f2; }
.result-head { display: flex; align-items: center; justify-content: space-between; }
.summary-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12rpx; }
.summary-item {
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 18rpx 8rpx;
  border-radius: 12rpx;
  background: #f1f5f9;
}
.summary-item.success { background: #ecfdf5; }
.summary-item.warning { background: #fffbeb; }
.summary-item.danger { background: #fef2f2; }
.summary-number { color: #0f172a; font-size: 34rpx; font-weight: 700; }
.summary-label { margin-top: 4rpx; color: #64748b; font-size: 22rpx; }
.result-section { margin-top: 24rpx; }
.section-heading { margin-bottom: 10rpx; font-size: 27rpx; font-weight: 700; }
.success-text { color: #047857; }
.warning-text { color: #a16207; }
.danger-text { color: #b91c1c; }
.result-line {
  margin-bottom: 10rpx;
  padding: 14rpx;
  border-radius: 10rpx;
  font-size: 24rpx;
  line-height: 1.55;
  word-break: break-all;
}
.ok-line { background: #ecfdf5; color: #065f46; }
.warning-line { background: #fffbeb; color: #92400e; }
.error-line { background: #fef2f2; color: #991b1b; }
</style>
