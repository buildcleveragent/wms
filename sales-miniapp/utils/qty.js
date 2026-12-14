export function qtyText(value) {
  const n = Number(value || 0)
  if (Number.isInteger(n)) return String(n)
  return n.toFixed(3).replace(/0+$/, '').replace(/\.$/, '')
}

export function clampQty(value, min = 0) {
  const n = Number(value)
  return Number.isFinite(n) ? Math.max(n, min) : min
}

const thousandths = value => Math.round(Number(value) * 1000)

export function steppedQty(value, step, min, direction) {
  const next = thousandths(value) + direction * thousandths(step)
  return Math.max(next, thousandths(min)) / 1000
}

export function quantityError(value, rules = {}) {
  const raw = String(value ?? '').trim()
  if (!/^(?:\d+|\d*\.\d{1,3})$/.test(raw) || Number(raw) <= 0) return '购买数量须为正数，最多三位小数'
  const units = thousandths(raw)
  if (rules.whole_packages_only && units % 1000) return '该商品禁止拆箱，请按整箱购买'
  if (rules.serial_control && ((units % 1000) * Number(rules.qty_in_base || 1)) % 1000) {
    return '序列号商品必须按整件购买'
  }
  if (rules.max_order_qty && units > thousandths(rules.max_order_qty)) return '超过商品限购数量'
  if (rules.enabled) {
    const min = thousandths(rules.min_order_qty || 1)
    if (units < min) return '未达到商品起购数量'
    if ((units - min) % thousandths(rules.multiple_qty || 1)) return '请按商品规定的数量递增'
  }
  return ''
}
