import { saleLineAmount } from '../../frontend/shared/posPricing.js'

export function money(value) {
  return Number(value || 0).toFixed(2)
}

export function price(value) {
  const match = /^(\d+)(?:\.(\d{1,4}))?$/.exec(String(value ?? ''))
  if (!match) return money(value)
  return match[1] + '.' + (match[2] || '').replace(/0+$/, '').padEnd(2, '0')
}

export function itemAmount(item) {
  const amount = item.line_amount
  if (amount !== undefined && amount !== null && amount !== '') return Number(amount)
  return saleLineAmount(item.qty, item.unit_price)
}

export function itemsTotal(items) {
  return items.reduce((cents, item) => cents + Math.round(itemAmount(item) * 100), 0) / 100
}
