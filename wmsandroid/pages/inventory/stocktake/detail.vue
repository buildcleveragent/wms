<template>
  <view class="page">
    <view v-if="error" class="error">{{ error }}</view>
    <view v-if="!task" class="card">
      <text>{{ loading ? '加载中…' : '盘点详情暂不可用' }}</text>
      <button v-if="!loading" @click="reload">重试</button>
    </view>
    <template v-else>
      <view class="header card">
        <view class="task-no">{{ task.task_no }}</view>
        <view class="meta">{{ task.owner_name }} · {{ task.warehouse_name }}</view>
        <view class="meta">{{ countStatus(task) }}</view>
      </view>
      <BarcodeLookup v-if="isWorking" ref="lookup" :lines="lines" @scan="quickScan" />
      <view v-for="line in lines" :key="line.id" :class="['line', 'card', `count-line-${line.id}`]">
        <view class="line-title">{{ line.product_display_name || line.product_name || line.product_sku }}</view>
        <view class="meta">{{ countLayerLabel(line) }}</view>
        <view v-if="line.qty_book !== undefined" class="meta">
          账面：{{ line.qty_book }}　差异：{{ line.qty_diff }}
        </view>
        <view class="entry">
          <input v-model="line._qty" type="digit" placeholder="实盘数量（可为0）"
            :disabled="!canRecord || busy || loading" />
          <button v-if="canRecord" :disabled="busy || loading || line._qty === ''" @click="saveLine(line)">保存</button>
        </view>
        <view :class="['result', { done: line.count_status === 'COUNTED' }]">
          {{ line.count_status === 'COUNTED' ? `已盘：${line.qty_counted}` : '未盘' }}
        </view>
      </view>
      <view v-if="isWorking" class="footer work-actions">
        <view v-if="hasUnsaved" class="meta">请先保存修改后的实盘数量。</view>
        <button v-if="task.can_claim && !canRecord" :disabled="busy || loading" @click="claim">认领任务</button>
        <button class="primary" :disabled="!canSubmit" @click="submit">完成并提交</button>
      </view>
      <view v-else-if="manager && task.review_status === 'PENDING'" class="footer">
        <input v-model="note" placeholder="审核备注；驳回时必填" />
        <button class="danger" :disabled="busy || loading || !note.trim()" @click="manage('reject')">驳回</button>
        <button class="primary" :disabled="busy || loading" @click="manage('approve')">审核通过</button>
      </view>
      <view v-else-if="manager && task.review_status === 'APPROVED' && task.posting_status !== 'POSTED'" class="footer">
        <button class="primary" :disabled="busy || loading" @click="manage('post')">确认盘盈盘亏过账</button>
      </view>
    </template>
  </view>
</template>

<script setup>
import { computed, ref } from 'vue'
import { onHide, onLoad, onShow, onUnload } from '@dcloudio/uni-app'
import { api, createIdempotencyUuid } from '@/utils/request'
import { useAuth } from '@/store/auth'
import { useBarcodeScanner } from '@/utils/useBarcodeScanner'
import BarcodeLookup from '../../../../frontend/shared/counting/BarcodeLookup.vue'
import { countLayerLabel, countStatus } from '../../../../frontend/shared/counting/lines'
import { useCountSession } from '../../../../frontend/shared/counting/session'

const taskId = ref(0)
const lookup = ref(null)
const note = ref('')
const session = useCountSession({ api, auth: useAuth() })
const { task, lines, busy, loading, error, manager, canRecord, canSubmit, hasUnsaved } = session
const isWorking = computed(() => ['RELEASED', 'IN_PROGRESS'].includes(task.value?.status))
const { quickScan } = useBarcodeScanner({ onScan: code => lookup.value?.locate(code) })

function reload() {
  if (taskId.value) return session.load({ id: taskId.value, refreshAuth: true })
}
async function claim() {
  if (await session.act('claim')) await reload()
}
async function saveLine(line) {
  const barcode = lookup.value?.barcodeFor(line) || ''
  if (await session.saveLine(line, barcode, createIdempotencyUuid)
    && barcode && lookup.value?.barcodeFor(line) === barcode) {
    lookup.value?.reset()
  }
}
async function submit() {
  const result = await session.submit()
  if (!result) return
  if (result.outcome === 'RECOUNT_RELEASED' && result.next_task_id) {
    uni.redirectTo({ url: `/pages/inventory/stocktake/detail?task_id=${result.next_task_id}` })
  } else if (!manager.value) {
    uni.redirectTo({ url: `/pages/inventory/stocktake/index?submitted=${encodeURIComponent(result.outcome)}` })
  } else {
    await reload()
  }
}
async function manage(action) {
  if (await session.act(action, { note: note.value.trim() })) await reload()
}

onLoad(query => { taskId.value = Number(query?.task_id || 0) })
onShow(reload)
onHide(session.invalidate)
onUnload(session.dispose)
</script>
<style scoped>
.page { padding: 20rpx; padding-bottom: 160rpx; background: #f5f7fa; min-height: 100vh; }
.card { background: #fff; border-radius: 16rpx; padding: 22rpx; margin-bottom: 16rpx; }
.task-no, .line-title { font-weight: 700; font-size: 30rpx; }
.meta { color: #64748b; font-size: 24rpx; margin-top: 8rpx; }
.scan, .entry, .footer { display: flex; gap: 14rpx; align-items: center; }
.scan input, .entry input, .footer input { flex: 1; border: 1rpx solid #cbd5e1; border-radius: 10rpx; padding: 16rpx; }
.entry input { min-height: 76rpx; box-sizing: border-box; }
.result { margin-top: 10rpx; color: #dc2626; }
.result.done { color: #059669; }
.footer { position: fixed; left: 0; right: 0; bottom: 0; background: #fff; padding: 18rpx 24rpx; box-shadow: 0 -2rpx 12rpx rgba(15,23,42,.12); }
.footer button { flex: 1; }
.primary { background: #2563eb; color: #fff; }
.danger { background: #dc2626; color: #fff; }
.error { color: #b91c1c; padding: 16rpx; }
.work-actions { flex-wrap: wrap; }
.work-actions .meta { flex-basis: 100%; }
.line .meta { overflow-wrap: anywhere; }
</style>
