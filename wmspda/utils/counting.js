export { countError, countStatus, countSubmitMessages, hasUnsavedCounts, sameCountQuantity, validCountQuantity } from '../../frontend/shared/counting/lines'
export { useCountSession } from '../../frontend/shared/counting/session'

// Hand the release result to the specific list instance that will resume.
export const publishedCountByListPage = new WeakMap()

export const countStages = [
  { key: 'work', label: '盘点任务' }, { key: 'draft', label: '草稿/待发布' },
  { key: 'review', label: '待审核' }, { key: 'posting', label: '待过账' },
]
export const countScopes = [
  { id: 'ALL', name: '全仓（所选货主）' }, { id: 'ZONE', name: '库区' },
  { id: 'LOC', name: '库位' }, { id: 'SKU', name: '商品' },
  { id: 'EXCEL', name: 'Excel 货品清单' },
]
export function countPayload(form) {
  if (!form.warehouse_id || !form.owner_id) throw new Error('请选择仓库和货主')
  if (form.scope === 'ZONE' && !form.zone_type) throw new Error('请选择库区')
  if (form.scope === 'LOC' && !form.location_id && !form.location_prefix?.trim()) throw new Error('请选择库位或输入库位前缀')
  if (form.scope === 'SKU' && !form.product_id) throw new Error('请选择商品')
  const max = Number(form.max_lines)
  if (!Number.isInteger(max) || max < 1 || max > 10000) throw new Error('最多生成行数须为 1–10000 的整数')
  if (!/^\d+(\.\d{1,4})?$/.test(String(form.recount_threshold)) || Number(form.recount_threshold) >= 10000000000) throw new Error('复盘阈值须为非负数，最多四位小数及十位整数')
  const payload = {
    warehouse_id: form.warehouse_id, owner_id: form.owner_id, scope: form.scope,
    blind: form.blind, exclude_zero_onhand: form.exclude_zero_onhand,
    max_lines: max, recount_threshold: String(form.recount_threshold),
    task_remark: (form.task_remark || '').trim(), batch_no: (form.batch_no || '').trim(),
  }
  if (form.subwarehouse_id) payload.subwarehouse_id = form.subwarehouse_id
  if (form.scope === 'ZONE') payload.zone_type = form.zone_type
  if (form.scope === 'SKU') payload.product_id = form.product_id
  if (form.scope === 'LOC') {
    if (form.location_id) payload.location_id = form.location_id
    else payload.location_prefix = form.location_prefix.trim()
  }
  return payload
}
