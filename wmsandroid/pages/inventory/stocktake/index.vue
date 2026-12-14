<template>
  <view class="page">
    <view v-if="submissionResult" class="card submission-result">{{ submissionResult }}</view>
    <view class="tabs">
      <button :class="['tab', { active: mode === 'work' }]" @click="setMode('work')">盘点任务</button>
      <button :class="['tab', { active: mode === 'review' }]" @click="setMode('review')">待审核</button>
    </view>
    <view v-if="loading" class="empty">加载中...</view>
    <view v-else-if="error" class="empty failed">
      <text>{{ error }}</text>
      <button class="retry" size="mini" @click="load">重试</button>
    </view>
    <view v-else-if="!rows.length" class="empty">{{ mode === 'review' ? '暂无待审核任务' : '暂无盘点任务' }}</view>
    <view v-else class="list">
      <view v-for="task in rows" :key="task.id" class="card" @click="openTask(task)">
        <view class="title-row">
          <text class="task-no">{{ task.task_no }}</text>
          <text class="status">{{ countStatus(task) }}</text>
        </view>
        <view class="meta">{{ task.owner_name }} · {{ task.warehouse_name }}</view>
        <view class="meta">第 {{ task.round_no || 1 }} 轮 · {{ task.blind ? '盲盘' : '明盘' }}</view>
      </view>
    </view>
  </view>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import { onHide, onLoad, onShow, onUnload } from '@dcloudio/uni-app'
import { api } from '@/utils/request'

import { countStatus, countSubmitMessages } from '../../../../frontend/shared/counting/lines'

const submissionResult = ref('')
const rows = ref<any[]>([])
const loading = ref(false)
const error = ref('')
const mode = ref<'work' | 'review'>('work')
let sequence = 0

async function load() {
  const id = ++sequence
  const selected = mode.value
  loading.value = true
  error.value = ''
  rows.value = []
  try {
    const params = selected === 'review' ? { status: 'COMPLETED' } : {}
    const result: any = await api.countTasks(params)
    if (id !== sequence) return
    const list = Array.isArray(result) ? result : result?.results
    if (!Array.isArray(list)) throw new Error('盘点任务列表不完整，请重试')
    rows.value = selected === 'review'
      ? list.filter((item: any) => item.review_status === 'PENDING')
      : list.filter((item: any) => ['RELEASED', 'IN_PROGRESS'].includes(item.status))
  } catch (cause: any) {
    if (id === sequence) error.value = cause?.message || '加载盘点任务失败，请重试'
  } finally {
    if (id === sequence) loading.value = false
  }
}

function invalidate() {
  ++sequence
  rows.value = []
  error.value = ''
  loading.value = false
}

function setMode(value: 'work' | 'review') {
  mode.value = value
  load()
}

function openTask(task: any) {
  uni.navigateTo({ url: `/pages/inventory/stocktake/detail?task_id=${task.id}` })
}

onLoad((query: any) => {
  submissionResult.value = countSubmitMessages[query?.submitted] || ''
  if (query?.mode === 'review') mode.value = 'review'
})
onShow(load)
onHide(invalidate)
onUnload(invalidate)
</script>

<style scoped>
.page { padding: 24rpx; background: #f5f7fa; min-height: 100vh; }
.tabs { display: flex; gap: 16rpx; margin-bottom: 24rpx; }
.tab { flex: 1; font-size: 28rpx; background: #fff; }
.tab.active { color: #fff; background: #2563eb; }
.list { display: flex; flex-direction: column; gap: 18rpx; }
.card { padding: 24rpx; border-radius: 16rpx; background: #fff; box-shadow: 0 2rpx 8rpx rgba(15,23,42,.08); }
.title-row { display: flex; justify-content: space-between; margin-bottom: 12rpx; }
.task-no { font-weight: 700; }
.status { color: #2563eb; }
.meta { color: #64748b; font-size: 24rpx; margin-top: 6rpx; }
.empty { padding: 80rpx 0; text-align: center; color: #94a3b8; }
.failed { color: #92400e; overflow-wrap: anywhere; }
.retry { display: block; margin: 24rpx auto; width: 180rpx; background: #2563eb; color: #fff; }
</style>
