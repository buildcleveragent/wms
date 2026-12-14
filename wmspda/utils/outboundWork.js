import { formatQuantity } from '../../frontend/shared/quantity.js'

export { formatQuantity }
export const workLabels = { PACK: '打包', DISPATCH: '发运' }

function quantityUnits(value) {
  const text = String(value ?? '').trim()
  if (!/^\d{1,15}(\.\d{1,4})?$/.test(text)) throw new Error('请输入最多四位小数的数量')
  const [integer, fraction = ''] = text.split('.')
  return BigInt(integer + fraction.padEnd(4, '0'))
}

export function remaining(line) {
  const left = quantityUnits(line.qty_plan) - quantityUnits(line.qty_done)
  if (left < 0n) throw new Error('完成数量超出计划，请核对任务')
  return formatQuantity(`${left / 10000n}.${String(left % 10000n).padStart(4, '0')}`)
}

export function workEntry({ line, barcode, qty }) {
  const value = quantityUnits(qty)
  if (!value) throw new Error('本次数量必须大于零')
  const amount = String(qty).trim()
  if (line) {
    if (value > quantityUnits(remaining(line))) throw new Error('本次数量超过待完成数量')
    return { line_id: line.id, qty: amount }
  }
  const code = String(barcode || '').trim()
  if (!code) throw new Error('请先扫描或输入商品条码')
  return { barcode: code, qty: amount }
}

export function workError(error) {
  if (error?.statusCode === 403) return '当前账号没有此仓库的操作权限'
  if (error?.statusCode === 404) return '任务不存在或已由他人领取，请返回列表刷新'
  return error?.message || '请求失败，请重试'
}
