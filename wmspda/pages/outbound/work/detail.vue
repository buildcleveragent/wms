<template>
  <view class="work-page">
    <view v-if="error" class="warning" role="alert">{{ error }}</view>
    <view v-if="!task" class="hint">
      <text v-if="busy">正在加载任务…</text>
      <button v-else @click="load">重新加载</button>
    </view>
    <template v-else>
      <view class="panel summary">
        <view class="work-row">
          <text class="strong">{{ task.task_no }}</text>
          <text class="status">{{ completed ? label + '已完成' : task.can_claim ? '待领取' : working ? label + '中' : '已指派' }}</text>
        </view>
        <view>出库单 {{ task.ref_no || '—' }}</view>
        <view class="muted">{{ task.owner_name }} · {{ task.warehouse_name }}</view>
      </view>
      <view v-if="working && !ready" class="panel scanner">
        <view class="strong">扫描商品条码</view>
        <view class="work-row">
          <input class="barcode" v-model="barcode" placeholder="扫描或输入条码"
            :disabled="locked" maxlength="128" confirm-type="done" @confirm="submit()" />
          <!-- #ifndef H5 -->
          <button :disabled="locked" @click="openCamera">扫码</button>
          <!-- #endif -->
        </view>
        <view class="work-row">
          <text>扫描数</text>
          <input class="pack-qty" v-model="scanQty" type="digit" :disabled="locked" @confirm="submit()" />
          <button :disabled="locked" @click="submit()">记录扫码</button>
        </view>
        <view class="muted">包装条码按包装规格换算，也可在明细中手工录入。</view>
      </view>
      <view v-if="pending && !busy" class="work-row retry">
        <button class="primary" @click="send(pending)">重试本次录入</button>
        <button @click="load">核对最新进度</button>
      </view>
      <view class="work-row heading">
        <text class="strong">{{ label }}明细 · {{ finished }}/{{ lines.length }} 行</text>
        <button class="link" :disabled="busy" @click="load">刷新</button>
      </view>
      <view class="panel">
        <view class="line column-head">
          <text>商品</text><text>来源库位</text><text>计划</text><text>已{{ label }}</text><text>待完成</text><text>{{ working && !ready ? '手工录入' : '核对状态' }}</text>
        </view>
        <view v-for="line in lines" :key="line.id" class="line">
          <view class="product">
            <view class="strong">{{ line.product_name }}</view>
            <view class="muted">{{ line.product_code }}</view>
          </view>
          <text class="location"><text class="mobile">库位 </text>{{ line.location || '—' }}</text>
          <text><text class="mobile">计划 </text>{{ formatQuantity(line.qty_plan) }} {{ line.unit }}</text>
          <text><text class="mobile">已{{ label }} </text>{{ formatQuantity(line.qty_done) }}</text>
          <text class="left"><text class="mobile">待完成 </text>{{ line.left }}</text>
          <view v-if="working && line.left !== '0'" class="work-row manual">
            <input v-model="amounts[line.id]" :disabled="locked" type="digit" placeholder="本次数量"
              confirm-type="done" @confirm="submit(line)" />
            <text>{{ line.unit }}</text>
            <button :disabled="locked" @click="submit(line)">录入</button>
          </view>
          <text v-else-if="line.left === '0'" class="status">已核对</text>
        </view>
        <view v-if="!lines.length" class="hint">暂无有效明细</view>
      </view>
      <view v-if="notice && !error" class="notice" role="status">{{ notice }}</view>
      <button v-if="!completed && !working" class="primary" :disabled="busy || !lines.length"
        @click="claim">{{ task.can_claim ? '领取并开始' : '开始' }}{{ label }}</button>
      <button v-if="working" class="primary" :disabled="locked || !ready" @click="confirmFinish">完成{{ label }}</button>
      <button v-if="completed && task.task_type === 'PACK'" class="primary" @click="goDispatch">前往发运</button>
      <button v-if="completed" class="link" @click="back">返回{{ label }}列表</button>
    </template>
  </view>
</template>

<script setup>
import { computed, ref } from 'vue'
import { onLoad, onShow, onUnload, onPullDownRefresh } from '@dcloudio/uni-app'
import { api, createIdempotencyUuid } from '@/utils/request'
import { formatQuantity, remaining, workEntry, workError, workLabels } from '@/utils/outboundWork'

let id, kind, alive = true
const task = ref(null), amounts = ref({}), barcode = ref(''), scanQty = ref('1')
const busy = ref(false), pending = ref(null), error = ref(''), notice = ref('')
const locked = computed(() => busy.value || !!pending.value)
const label = computed(() => workLabels[task.value?.task_type])
const working = computed(() => task.value?.status === 'IN_PROGRESS' && task.value.is_mine)
const completed = computed(() => task.value?.status === 'COMPLETED')
const lines = computed(() => task.value?.lines || [])
const finished = computed(() => lines.value.filter(line => line.left === '0').length)
const ready = computed(() => lines.value.length > 0 && lines.value.length === finished.value)

onLoad(options => {
  id = options.id
  kind = options.type
  if (['PACK', 'DISPATCH'].includes(kind)) uni.setNavigationBarTitle({ title: workLabels[kind] + '作业' })
})

function showTask(data) {
  if (String(data.id) !== id || data.task_type !== kind) throw new Error('任务不匹配，请返回列表刷新')
  task.value = { ...data, lines: data.lines.map(line => ({ ...line, left: remaining(line) })) }
  pending.value = null
  amounts.value = {}
  barcode.value = ''
  scanQty.value = '1'
}

async function run(action) {
  if (!alive || busy.value) return
  busy.value = true
  error.value = notice.value = ''
  try {
    await action()
  } catch (e) {
    error.value = workError(e)
    if ([401, 403, 404].includes(e.statusCode)) task.value = null
  } finally {
    busy.value = false
  }
}

function load() {
  return run(async () => {
    if (!/^[1-9]\d*$/.test(id) || !['PACK', 'DISPATCH'].includes(kind)) throw new Error('任务参数无效')
    task.value = null
    showTask(await api.outboundWorkDetail(id))
  })
}

function claim() {
  return run(async () => showTask(await api.claimOutboundWork(id)))
}

function submit(line) {
  if (locked.value || !working.value) return
  try {
    const entry = workEntry({ line, barcode: barcode.value, qty: line ? amounts.value[line.id] : scanQty.value })
    send({ ...entry, client_seq: createIdempotencyUuid() })
  } catch (e) {
    error.value = workError(e)
  }
}

function send(payload) {
  return run(async () => {
    pending.value = payload
    let result
    try {
      result = await api.recordOutboundWork(id, payload)
    } catch (e) {
      if (e.statusCode >= 400 && e.statusCode < 500) pending.value = null
      throw e
    }
    const line = lines.value.find(row => row.id === result.line_id)
    if (!line) throw new Error('任务明细有变化，请刷新核对')
    line.qty_done = result.qty_done
    line.left = remaining(line)
    pending.value = null
    if (payload.line_id) amounts.value[line.id] = ''
    else { barcode.value = ''; scanQty.value = '1' }
    notice.value = line.product_name + ' 已' + label.value + ' ' + formatQuantity(line.qty_done) + ' ' + line.unit
  })
}

// #ifndef H5
function openCamera() {
  uni.scanCode({
    success: res => { barcode.value = res.result; submit() },
    fail: () => { error.value = '未获取条码，可重新扫描或手工录入' },
  })
}
// #endif

function confirmFinish() {
  if (locked.value || !ready.value || !working.value) return
  uni.showModal({
    title: '确认完成' + label.value,
    content: kind === 'PACK' ? '请核对装箱数量，确认后生成发运任务。' : '请确认本任务的货物已全部发运。',
    confirmText: '确认完成',
    success: result => {
      if (!result.confirm || !alive) return
      run(async () => {
        const done = await api.completeOutboundWork(id)
        if (done.status !== 'COMPLETED') throw new Error('请刷新核对任务状态')
        task.value.status = done.status
      })
    },
  })
}

function goDispatch() {
  const search = encodeURIComponent(task.value.ref_no || '')
  uni.redirectTo({ url: '/pages/outbound/work/index?type=DISPATCH&search=' + search })
}

function back() {
  if (getCurrentPages().length > 1) uni.navigateBack()
  else uni.redirectTo({ url: '/pages/outbound/work/index?type=' + kind })
}

onShow(() => { if (!pending.value) load() })
onPullDownRefresh(async () => { await load(); uni.stopPullDownRefresh() })
onUnload(() => { alive = false })
</script>

<style scoped src="./work.css"></style>
<style scoped>
.summary,.scanner { padding:14px; display:grid; gap:8px; }
.summary .work-row { justify-content:space-between; }
.status,.notice { color:#0f766e; font-weight:600; }
.notice,.retry { margin:12px 0; }
.barcode,.manual input { flex:1; min-width:0; }
.pack-qty { flex:1; min-width:0; }
.line { display:grid; align-items:center; padding:14px; gap:10px; font-variant-numeric:tabular-nums; }
.line + .line { border-top:1px solid #e5e7eb; }
.left { color:#185eaf; font-weight:600; }
.manual { flex-wrap:nowrap; }
@media (max-width:799px) {
  .line { grid-template-columns:repeat(3,minmax(0,1fr)); font-size:14px; }
  .manual,.line .status { grid-column:1 / -1; }
  .product { grid-column:span 2; font-size:16px; }
  .location { color:#536478; }
}
@media (min-width:800px) {
  .line { grid-template-columns:1.5fr 1.45fr .95fr .8fr .8fr minmax(210px,1.6fr); }
  .line > * { min-width:0; }
  .scanner { grid-template-columns:1fr 1fr; align-items:center; gap:12px 24px; }
  .scanner .strong,.scanner .muted { grid-column:1 / -1; }
  .work-page > button { width:260px; margin-left:auto; }
}
</style>
