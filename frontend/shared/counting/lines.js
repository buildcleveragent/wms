export function countStatus(task) {
  if (task.posting_status === 'POSTED') return '已过账'
  if (task.posting_status === 'FAILED') return '过账失败，可重试'
  if (task.review_status === 'APPROVED') return '待过账'
  if (task.review_status === 'PENDING') return '待审核'
  if (task.review_status === 'REJECTED') return '已驳回'
  if (task.status === 'RELEASED' && task.has_active_assignment) return '已认领'
  return { DRAFT: '草稿', READY: '待发布', RELEASED: '待认领', IN_PROGRESS: '盘点中', COMPLETED: '已完成', CANCELLED: '已取消' }[task.status] || task.status
}
export function countError(error) {
  const text = value => Array.isArray(value) ? value.map(text).join('；') : value && typeof value === 'object' ? Object.values(value).map(text).join('；') : String(value || '')
  const detail = error?.data && typeof error.data === 'object' ? text(error.data) : ''
  return detail || error?.message || '操作失败，请重试'
}
export function sameCountQuantity(left, right) {
  const normalized = value => {
    const [whole, fraction = ''] = String(value).split('.')
    return `${whole.replace(/^0+(?=\d)/, '')}.${fraction.replace(/0+$/, '')}`
  }
  return normalized(left) === normalized(right)
}
export function validCountQuantity(value) {
  const text = String(value)
  if (!/^\d+(\.\d{1,4})?$/.test(text)) return false
  // Avoid Number: the largest supported quantity exceeds exact IEEE-754 integers.
  return text.split('.')[0].replace(/^0+/, '').length <= 14
}
export const countSubmitMessages = {
  PENDING_APPROVAL: '盘点已提交，待审核。',
  AUTO_POSTED_NO_DIFF: '盘点无差异，已完成。',
  POSTING_FAILED: '盘点已提交，自动过账失败，需主管处理。',
}
export function hasUnsavedCounts(lines) {
  return lines.some(line => line._pendingRecord || (line.count_status === 'COUNTED'
    ? !validCountQuantity(line._qty) || !sameCountQuantity(line._qty, line.qty_counted)
    : line._qty !== ''))
}
export function countLayerLabel(line) {
  return [
    ['库位', line.location_code], ['批次', line.lot_no], ['有效期至', line.exp_date],
    ['生产日期', line.production_date], ['容器号', line.container_no], ['序列号', line.serial_no],
  ].map(([label, value]) => label + '：' + (value || '未记录')).join('　')
}
