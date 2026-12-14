/** Remove decimal padding for display without rounding the supplied quantity. */
export function formatQuantity(value) {
  const text = value == null ? '' : String(value)
  return text.replace(/(\.\d*?[1-9])0+$|\.0+$/, '$1')
}

/** Keep the exact decimal text for both the first request and offline retries. */
export function pickQuantity(value, { allowZero = false } = {}) {
  const text = String(value ?? '').trim().replace(/^\./, '0.')
  if (!/^\d+(?:\.\d{1,4})?$/.test(text)) return null
  const [whole, fraction = ''] = text.split('.')
  const units = whole.replace(/^0+(?=\d)/, '')
  if (units.length > 14) return null
  const quantity = units + '.' + fraction.padEnd(4, '0').replace(/0$/, '')
  return !allowZero && quantity === '0.000' ? null : quantity
}
