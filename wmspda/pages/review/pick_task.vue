<template>
  <view class="page review-detail">
    <view class="header">拣货复核</view>
    <view v-if="denied" class="hint warning">当前账号无此仓库的复核权限</view>
    <template v-else-if="task">
      <view v-if="order" class="card order-info">
        <view class="task-no">订单信息：{{ order.order_no }}</view>
        <view>客户：{{ recorded(order.customer_name) }}</view>
        <view>货主：{{ order.owner_name }} · 仓库：{{ order.warehouse_name }}</view>
        <view>业务日期：{{ recorded(order.biz_date) }}</view>
        <view>配送方式：{{ recorded(order.delivery_method) }}</view>
        <view>收货地址：{{ recorded(order.ship_to) }}</view>
        <view>订单备注：{{ recorded(order.memo) }}</view>
      </view>
      <view class="card task-info">
        <view class="task-no">复核任务：{{ task.review_task?.task_no || '关联异常' }}</view>
        <view>来源订单：{{ task.ref_no || '—' }}</view>
        <view>拣货任务：{{ task.task_no }}</view>
        <view>拣货人：{{ task.picked_by_name || '—' }}</view>
        <view>拣货完成时间：{{ displayTime(task.finished_at) }}</view>
        <view>货主：{{ task.owner_name }} · 仓库：{{ task.warehouse_name }}</view>
        <view class="status">{{ task.posting_status === 'POSTED' ? '已完成复核并过账' : task.can_retry_post ? '已复核，待重试过账' : '待复核' }}</view>
        <view v-if="task.blocked_reason" class="warning">{{ task.blocked_reason }}</view>
      </view>
      <view v-if="lines.length" class="line-columns column-head">
        <view v-for="label in lineHeadings" :key="label">{{ label }}</view>
      </view>
      <view v-for="line in lines" :key="line.id" class="card review-line">
        <view class="line-columns">
          <view class="task-no">{{ line.product_display_name || line.product_name }}</view>
          <view><text class="field-label">编码 / SKU：</text>{{ recorded(line.product_code) }} / {{ recorded(line.product_sku) }}</view>
          <view><text class="field-label">规格：</text>{{ recorded(line.product_spec) }}</view>
          <view><text class="field-label">基本单位：</text>{{ recorded(line.base_uom_name) }}</view>
          <view><text class="field-label">来源库位：</text>{{ recorded(line.from_loc_code) }}</view>
          <view><text class="field-label">订单行：</text>{{ recorded(line.order_line_no) }}</view>
          <view><text class="field-label">订单量：</text>{{ quantity(line.order_qty) }}</view>
          <view><text class="field-label">计划量：</text>{{ quantity(line.qty_plan) }}</view>
          <view><text class="field-label">实拣量：</text>{{ quantity(line.qty_done) }}</view>
          <view><text class="field-label">差异：</text>{{ quantity(line.qty_difference) }}</view>
          <button class="toggle-picking" :aria-expanded="!!expanded[line.id]" @click="expanded[line.id] = !expanded[line.id]">{{ expanded[line.id] ? '收起' : '查看' }}拣货记录（{{ line.picking_details.length }}）</button>
        </view>
        <view v-if="Number(line.qty_done) !== Number(line.qty_plan)" class="warning">数量存在差异，请核对实物后确认</view>
        <view v-if="expanded[line.id]" class="picking-records">
          <view v-if="!line.picking_details.length" class="hint">未记录有效的实际拣货记录，请核对后处理</view>
          <view v-else class="record-columns column-head">
            <view v-for="label in recordHeadings" :key="label">{{ label }}</view>
          </view>
          <view v-for="(detail, index) in line.picking_details" :key="index" class="picking-record record-columns">
            <view><text class="field-label">库位：</text>{{ recorded(detail.location_code) }}</view>
            <view><text class="field-label">数量：</text>{{ quantity(detail.qty) }} {{ line.base_uom_name }}</view>
            <view><text class="field-label">批次：</text>{{ recorded(detail.lot_no) }}</view>
            <view><text class="field-label">生产日期：</text>{{ recorded(detail.mfg_date) }}</view>
            <view><text class="field-label">有效期：</text>{{ recorded(detail.exp_date) }}</view>
            <view><text class="field-label">容器：</text>{{ recorded(detail.container_no) }}</view>
            <view><text class="field-label">序列号：</text>{{ recorded(detail.serial_no) }}</view>
            <view><text class="field-label">操作人：</text>{{ detail.operators?.join('、') || '未记录' }}</view>
            <view><text class="field-label">开始：</text>{{ displayTime(detail.first_at) }}</view>
            <view><text class="field-label">最近操作：</text>{{ displayTime(detail.last_at) }}</view>
            <view><text class="field-label">记录数：</text>{{ detail.record_count }}</view>
          </view>
        </view>
      </view>
      <view class="card">
        <template v-if="lines.length && totals.length">
          <view class="task-no">核对汇总 · {{ lines.length }} 条拣货明细</view>
          <view>同一订单行的订单量仅汇总一次。</view>
          <view v-for="total in totals" :key="total.base_uom_id" class="quantity-summary">
            {{ total.base_uom_name }}：订单 {{ quantity(total.order_qty) }} · 计划 {{ quantity(total.qty_plan) }} · 实拣 {{ quantity(total.qty_done) }}
          </view>
        </template>
        <view v-else class="warning">无有效明细，不能复核</view>
        <view v-if="!ready && lines.length" class="warning">当前数据尚未核验成功，请刷新成功后再提交</view>
        <button v-if="task.can_print_delivery" @click="openOutboundPrintPage(task.id)">补打送货单</button>
        <button v-else class="primary submit-review" :disabled="!canSubmit" @click="submit()">{{ busy ? '正在处理…' : task.can_retry_post ? '重试过账' : '复核通过' }}</button>
      </view>
    </template>
    <view v-if="loading" class="hint">加载中…</view>
    <view v-if="error" class="warning">{{ error }}</view>
    <button :disabled="loading || busy" @click="load()">刷新任务</button>
  </view>
</template>
<script setup>
import { ref } from 'vue'
import { onLoad, onShow, onUnload, onPullDownRefresh } from '@dcloudio/uni-app'
import { api } from '@/utils/request'
import { useAuth } from '@/store/auth'
import { prepareOutboundPrintWindow, closePreparedOutboundPrintWindow, openOutboundPrintPage } from '@/utils/outboundPrint'
import { usePhysicalReview, formatQuantity } from '@/utils/physicalReview'
const id = ref(0)
const expanded = ref({})
const lineHeadings = ['商品', '编码 / SKU', '规格', '基本单位', '来源库位', '订单行', '订单量', '计划量', '实拣量', '差异', '实际拣货记录']
const recordHeadings = ['库位', '数量', '批次', '生产日期', '有效期', '容器', '序列号', '操作人', '开始', '最近操作', '记录数']
const session = usePhysicalReview({
  api, auth: useAuth(), id,
  print: { prepare: prepareOutboundPrintWindow, close: closePreparedOutboundPrintWindow, open: openOutboundPrintPage },
  confirm: (content, reserve) => new Promise(resolve => uni.showModal({ title: '确认复核', content, confirmText: '确定', cancelText: '取消', success: r => { if (r.confirm) reserve(); resolve(Boolean(r.confirm)) }, fail: () => resolve(false) })),
  notify: title => uni.showToast({ title, icon: 'none' }),
})
const { task, order, lines, totals, ready, loading, busy, denied, error, canSubmit, load, submit } = session
const recorded = value => value === null || value === undefined || value === '' ? '未记录' : value
const quantity = value => value === null || value === undefined || value === '' ? '未记录' : formatQuantity(value)
function displayTime(value) {
  if (!value) return '未记录'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return '未记录'
  return date.toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })
}
onLoad(options => { id.value = Number(options.task_id) })
onShow(() => load())
onPullDownRefresh(async () => { await load(); uni.stopPullDownRefresh() })
onUnload(session.dispose)
</script>
<style scoped src="./review.css"></style>
