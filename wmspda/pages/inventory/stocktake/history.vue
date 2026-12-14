<template>
  <view class="history">
    <view class="filters panel">
      <picker mode="date" :value="filters.start" @change="filters.start = $event.detail.value"><view>过账起日　{{ filters.start || '不限' }}</view></picker>
      <picker mode="date" :value="filters.end" @change="filters.end = $event.detail.value"><view>过账止日　{{ filters.end || '不限' }}</view></picker>
      <picker :range="warehouses" :value="warehouses.findIndex(item => item.id === filters.warehouse)" range-key="name" @change="pickWarehouse"><view>仓库　{{ selected(warehouses, filters.warehouse) }}</view></picker>
      <picker :range="owners" :value="owners.findIndex(item => item.id === filters.owner)" range-key="name" @change="filters.owner = owners[$event.detail.value].id"><view>货主　{{ selected(owners, filters.owner) }}</view></picker>
      <input v-model="filters.q" placeholder="首盘或复盘任务号" @confirm="search" />
      <view class="buttons">
        <button size="mini" @click="clearDates()">不限日期</button>
        <button size="mini" @click="clearDates('unresolved')">时间待核</button>
        <button size="mini" type="primary" @click="search">查询</button>
      </view>
      <text v-if="applied.time_status" class="note pending">仅显示时间待核的单据。核实前不计入按日期统计的结果。点“不限日期”查看全部。</text>
    </view>
    <view v-if="error" class="panel error">
      <text>{{ error }}</text>
      <button size="mini" @click="load">重试</button>
      <button v-if="detailId" size="mini" @click="back">返回记录</button>
    </view>
    <view v-if="loading" class="panel">查询中…</view>
    <template v-if="report && !detailId">
      <view v-if="report.manager" class="panel">
        <text class="title">期初库存覆盖</text>
        <template v-if="report.coverage">
          <text class="note">以起日前一天的期末库存为基数。商品的全部期初库存层在期内盘过，才计为已盘全。</text>
          <view class="buttons">
            <button size="mini" @click="drill('baseline')">商品种类盘点率 {{ pct(report.coverage.rate) }}（{{ report.coverage.full }}/{{ report.coverage.skus }}）</button>
            <button v-for="item in coverageStates" :key="item.key" size="mini" @click="drill(item.key)">{{ item.name }} {{ report.coverage[item.key] }} 种</button>
          </view>
          <view v-for="(values, unit) in report.coverage.units" :key="unit" class="buttons">
            <button size="mini" @click="drill('covered', unit)">数量盘点率（{{ unit }}） {{ pct(values.rate) }}</button>
            <button size="mini" @click="drill('baseline', unit)">已覆盖 {{ values.covered }} / 期初 {{ values.total }} {{ unit }}</button>
          </view>
          <button size="mini" @click="drill('new')">期初清单外 {{ report.summary.new }} 行</button>
        </template>
        <text v-else class="note">{{ applied.start ? '期初库存缺少完整可信的快照，覆盖率暂无法计算' : '选择开始日期可查询期初覆盖率' }}</text>
      </view>
      <view class="panel">
        <text class="title">{{ report.manager ? '盘点结果' : '本人经手的盘点结果' }}</text>
        <text v-if="report.summary.has_inferred_units" class="note">部分历史盘点行未保存单位，按商品当前基本单位列示。</text>
        <text v-if="report.summary.differences != null" class="note">盘盈率和盘亏率分别以同单位已盘账面数量为分母。总差异为盘盈量与盘亏量之和。</text>
        <text v-if="!report.manager" class="note">账面、差异和准确率仅统计明盘。</text>
        <view class="buttons">
          <button size="mini" @click="drill('tasks')">已过账 {{ report.summary.tasks }} 单</button>
          <button size="mini" @click="drill('lines')">最终明细 {{ report.summary.lines }} 行</button>
          <template v-if="report.summary.differences != null">
            <button size="mini" @click="drill('diff')">差异 {{ report.summary.differences }} 行</button>
            <button size="mini" @click="drill('first_match')">首盘相符率 {{ pct(report.summary.first_accuracy) }}</button>
            <button size="mini" @click="drill('match')">最终相符率 {{ pct(report.summary.accuracy) }}</button>
          </template>
        </view>
        <view v-for="(values, unit) in report.units" :key="unit" class="buttons unit">
          <button size="mini" @click="drill('lines', unit)">实盘 {{ values.actual }} {{ unit }}</button>
          <template v-if="values.book != null">
            <button size="mini" @click="drill('evaluated', unit)">已盘账面 {{ values.book }} {{ unit }}</button>
            <button size="mini" @click="drill('gain', unit)">盘盈 {{ values.gain }}（{{ pct(values.gain_rate) }}）</button>
            <button size="mini" @click="drill('loss', unit)">盘亏 {{ values.loss }}（{{ pct(values.loss_rate) }}）</button>
            <button size="mini" @click="drill('diff', unit)">净差异 {{ values.net }} · 总差异 {{ values.gross }} {{ unit }}</button>
          </template>
        </view>
      </view>
    </template>
    <view v-if="display" class="panel">
      <view class="buttons">
        <text class="title">{{ detailId ? display.task_no : titles[view] }}{{ unitFilter ? ' · ' + unitFilter : '' }}</text>
        <button v-if="detailId" size="mini" @click="back">返回记录</button>
        <button v-else-if="view !== 'tasks'" size="mini" @click="drill('tasks')">返回任务列表</button>
      </view>
      <text v-if="detailId" class="note">{{ display.owner }} · {{ display.warehouse }} · {{ stamp(display) }} · {{ display.rounds.join(' → ') }}</text>
      <view v-for="(row, i) in display.results" :key="i" class="row">
        <template v-if="!detailId && view === 'tasks'">
          <text>{{ row.task_no }}</text><text>{{ row.owner }} · {{ row.warehouse }}</text><text :class="{ pending: !row.posted_at }">{{ stamp(row) }}</text>
          <button size="mini" @click="open(row.id)">查看整单</button>
        </template>
        <template v-else>
          <text>{{ row.product }}</text><text>{{ [row.owner, row.warehouse, row.location, row.batch, row.production_date, row.expiry_date, row.serial, row.container].filter(Boolean).join(' · ') }}</text>
          <view>
            <text>{{ row.covered != null ? '期初' : '实盘' }} {{ row.qty }} {{ row.unit }}{{ row.covered == null ? '' : row.covered ? ' · 已盘' : ' · 未盘' }}</text>
            <text v-if="row.carried_from_round" class="note">沿用第 {{ row.carried_from_round }} 轮</text>
            <text v-if="row.unit_inferred" class="note">历史单位按当前商品资料列示</text>
          </view>
          <text v-if="row.book != null">账面 {{ row.book }} · 差异 {{ row.diff }}</text>
          <button v-if="row.task_id" size="mini" @click="open(row.task_id)">{{ row.task_no }}</button>
        </template>
      </view>
      <text v-if="!display.count" class="note">暂无符合条件的记录</text>
      <view class="buttons pager"><button size="mini" :disabled="page <= 1 || loading" @click="turn(-1)">上一页</button>
        <text>第 {{ page }} 页 · 共 {{ display.count }} 条</text><button size="mini" :disabled="!display.next || loading" @click="turn(1)">下一页</button></view>
    </view>
  </view>
</template>
<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { onShow, onHide, onUnload } from '@dcloudio/uni-app'
import { api, getToken } from '@/utils/request'
import { useAuth } from '@/store/auth'
import { countError } from '@/utils/counting'

const auth = useAuth()
function day(offset) {
  const d = new Date()
  d.setDate(d.getDate() + offset)
  return [d.getFullYear(), String(d.getMonth() + 1).padStart(2, '0'), String(d.getDate()).padStart(2, '0')].join('-')
}
const defaults = () => ({ start: day(-29), end: day(0), owner: '', warehouse: '', q: '', time_status: '' })
const filters = reactive(defaults()), applied = ref({ ...filters })
const view = ref('tasks'), unitFilter = ref(''), page = ref(1), detailId = ref(null)
const report = ref(null), detail = ref(null), pairs = ref([]), error = ref(''), loading = ref(false)
const display = computed(() => detailId.value ? detail.value : report.value)
const coverageStates = [{ key: 'full', name: '已盘全' }, { key: 'partial', name: '部分已盘' }, { key: 'missed', name: '未盘' }]
const titles = { tasks: '已过账记录', full: '已盘全商品', partial: '部分已盘商品', missed: '未盘商品', covered: '已覆盖库存层', baseline: '期初清单', new: '期初清单外的实盘明细', lines: '最终盘点明细', evaluated: '参与差异统计的明细', first_match: '首盘相符明细', match: '最终相符明细', diff: '差异明细', gain: '盘盈明细', loss: '盘亏明细' }
const pct = value => value == null ? '—' : Number(value).toFixed(2) + '%'
function stamp(row) {
  if (row.time_status === 'conflict') return '过账时间冲突，待核对'
  return row.posted_at ? row.posted_at.replace('T', ' ').slice(0, 19) : '过账时间未知'
}
function choices(rows, key) {
  const map = new Map(rows.map(row => [row[key + '_id'], row[key]]))
  return [{ id: '', name: '全部' }, ...Array.from(map, ([id, name]) => ({ id, name }))]
}
const warehouses = computed(() => choices(pairs.value, 'warehouse'))
const owners = computed(() => choices(pairs.value.filter(p => !filters.warehouse || p.warehouse_id === filters.warehouse), 'owner'))
const selected = (list, id) => list.find(item => item.id === id)?.name || '全部'
function pickWarehouse(event) {
  filters.warehouse = warehouses.value[event.detail.value].id
  filters.owner = ''
}

let sequence = 0
let visible = false
let lastPage = 1
let optionsLoaded = false

function invalidate() {
  sequence++
  optionsLoaded = false
  pairs.value = []
  report.value = null
  detail.value = null
  error.value = ''
  loading.value = false
}

async function load() {
  const id = ++sequence
  report.value = null
  detail.value = null
  if (!visible || !getToken()) return
  error.value = ''
  loading.value = true
  const params = { ...applied.value, view: view.value, unit: unitFilter.value, page: page.value }
  try {
    if (!optionsLoaded) {
      const options = await api.postedCountOptions()
      if (id !== sequence) return
      pairs.value = options
      optionsLoaded = true
    }
    const result = detailId.value
      ? await api.postedCountDetail(detailId.value, params)
      : await api.postedCountHistory(params)
    if (id !== sequence) return
    if (detailId.value) detail.value = result
    else report.value = result
  } catch (e) {
    if (id === sequence) error.value = countError(e)
  } finally {
    if (id === sequence) loading.value = false
  }
}

function drill(key, unit = '') {
  detailId.value = null
  view.value = key
  unitFilter.value = unit
  page.value = 1
  load()
}

function search() {
  if (filters.start || filters.end) filters.time_status = ''
  applied.value = { ...filters }
  drill('tasks')
}

function clearDates(timeStatus = '') {
  filters.start = filters.end = ''
  filters.time_status = timeStatus
  search()
}

function open(id) {
  lastPage = page.value
  detailId.value = id
  page.value = 1
  load()
}

function back() {
  detailId.value = null
  page.value = lastPage
  load()
}

function turn(step) {
  page.value += step
  load()
}

watch(() => [auth.user?.id, auth.access, auth.canManageCount], () => {
  invalidate()
  Object.assign(filters, defaults())
  applied.value = { ...filters }
  view.value = 'tasks'
  detailId.value = null
  unitFilter.value = ''
  page.value = 1
  if (visible) load()
}, { flush: 'sync' })

function hide() {
  visible = false
  invalidate()
}

onShow(() => {
  visible = true
  load()
})
onHide(hide)
onUnload(hide)
</script>
<style scoped>
.history{padding:24rpx;background:#f5f7fa;min-height:100vh;color:#22324b}
.panel{background:white;border-radius:16rpx;padding:24rpx;margin-bottom:18rpx}
.filters,.buttons{display:flex;align-items:center;flex-wrap:wrap;gap:12rpx}
.filters picker,.filters input{border:1px solid #cbd5e1;border-radius:8rpx;padding:12rpx}
.title{display:block;font-weight:700;font-size:32rpx}
.note{display:block;color:#52647c;margin:12rpx 0}.error{color:#ad2626}
.pending{color:#954200}
.buttons{margin-top:10rpx}.buttons button,.row button{margin:0}.unit,.row{border-top:1px solid #e0e6ef;margin-top:12rpx;padding-top:12rpx}
.row{display:grid;gap:8rpx;overflow-wrap:anywhere}.pager{justify-content:center}
@media(min-width:900px){.row{grid-template-columns:1.4fr 1.5fr 1.2fr 1.2fr auto;align-items:center}.row button{grid-column:5}.history{padding:20px}}
</style>
