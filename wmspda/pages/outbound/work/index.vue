<template>
  <view class="work-page">
    <view class="work-row search">
      <input v-model="search" placeholder="任务号或出库单号" confirm-type="search" @confirm="load()" />
      <button :disabled="loading" @click="load()">搜索</button>
    </view>
    <view class="work-row heading">
      <text class="strong">待{{ label }} · {{ count }}</text>
      <button class="link" :disabled="loading" @click="load()">刷新</button>
    </view>
    <view v-if="error" class="warning" role="alert">{{ error }}</view>
    <view v-if="rows.length" class="panel">
      <view class="task-row column-head">
        <text>任务号</text><text>出库单号</text><text>货主</text><text>仓库</text><text>进度</text>
      </view>
      <view v-for="row in rows" :key="row.id" class="task-row task"
        role="button" tabindex="0" @click="open(row)" @keydown.enter.prevent="open(row)">
        <text class="strong">{{ row.task_no }}</text>
        <text><text class="mobile">出库单 </text>{{ row.ref_no || '—' }}</text>
        <text class="muted">{{ row.owner_name }}</text>
        <text class="muted">{{ row.warehouse_name }}</text>
        <text class="state">{{ row.can_claim ? '待领取' : row.status === 'RELEASED' ? '已指派' : '我在处理' }} ›</text>
      </view>
    </view>
    <view v-else-if="!loading && !error" class="hint">暂无待{{ label }}任务</view>
    <view v-if="loading" class="hint">正在加载…</view>
    <button v-else-if="hasMore" @click="load(true)">加载更多</button>
  </view>
</template>

<script setup>
import { computed, ref } from 'vue'
import { onLoad, onShow, onUnload, onPullDownRefresh, onReachBottom } from '@dcloudio/uni-app'
import { api } from '@/utils/request'
import { workError, workLabels } from '@/utils/outboundWork'

const kind = ref(''), search = ref(''), rows = ref([]), count = ref(0)
const loading = ref(false), hasMore = ref(false), error = ref('')
const label = computed(() => workLabels[kind.value] || '处理')
let page = 0, keyword = '', sequence = 0

onLoad(options => {
  if (['PACK', 'DISPATCH'].includes(options.type)) kind.value = options.type
  search.value = options.search || ''
  uni.setNavigationBarTitle({ title: label.value + '任务' })
})

async function load(more = false) {
  if (!kind.value) { error.value = '请从首页选择打包或发运'; return }
  if (more && (!hasMore.value || loading.value)) return
  const current = ++sequence
  const next = more ? page + 1 : 1
  if (!more) {
    keyword = search.value.trim()
    rows.value = []
    count.value = 0
    hasMore.value = false
  }
  loading.value = true
  error.value = ''
  try {
    const data = await api.outboundWorkList({ task_type: kind.value, search: keyword, page: next })
    if (current !== sequence) return
    const unique = new Map([...rows.value, ...data.results].map(row => [row.id, row]))
    rows.value = [...unique.values()]
    count.value = data.count
    hasMore.value = Boolean(data.next)
    page = next
  } catch (e) {
    if (current !== sequence) return
    error.value = workError(e)
    if ([401, 403].includes(e.statusCode)) {
      rows.value = []
      count.value = 0
      hasMore.value = false
    }
  } finally {
    if (current === sequence) loading.value = false
  }
}

function open(row) {
  uni.navigateTo({ url: `/pages/outbound/work/detail?id=${row.id}&type=${kind.value}` })
}

onShow(() => load())
onPullDownRefresh(async () => { await load(); uni.stopPullDownRefresh() })
onReachBottom(() => load(true))
onUnload(() => { sequence++ })
</script>

<style scoped src="./work.css"></style>
<style scoped>
.search input { flex:1; min-width:0; }
.task-row { display:grid; align-items:center; gap:6px 12px; padding:16px; }
.task { cursor:pointer; border-bottom:1px solid #e5e7eb; }
.task:last-child { border:0; }
.task:active { background:#f2f6fc; }
.task-row .state { font-weight:600; color:#1764c0; }
@media (max-width:799px) {
  .task-row { grid-template-columns:minmax(0,1fr) auto; }
  .task-row .state { grid-row:1; grid-column:2; }
  .task-row > :nth-child(2) { grid-column:1 / -1; }
}
@media (min-width:800px) {
  .task-row { grid-template-columns:1.3fr 1.2fr 1fr 1fr 90px; }
}
</style>
