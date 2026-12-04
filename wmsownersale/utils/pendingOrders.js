// One entry per logical write so another tab cannot overwrite an unconfirmed order.
const prefix = 'owner-order-pending:v1:'
const scope = (user, owner) => prefix + user + ':' + owner + ':'
const keys = () => uni.getStorageInfoSync?.().keys || []

export function savePendingOrder(state, pending) {
  const key = scope(state.user_id, state.owner_id) + pending.key
  const snapshot = JSON.stringify({ ...state, pending_submission: pending })
  try {
    uni.setStorageSync(key, snapshot)
    if (uni.getStorageSync(key) !== snapshot || !keys().includes(key)) throw new Error()
  } catch {
    throw new Error('无法保存提交确认信息，请检查本机存储后重试')
  }
  return JSON.parse(snapshot).pending_submission
}

export function readPendingOrder(user, owner) {
  if (!user || !owner) return null
  try {
    const key = keys().find(item => item.startsWith(scope(user, owner)))
    if (!key) return null
    const snapshot = JSON.parse(uni.getStorageSync(key))
    const pending = snapshot.pending_submission
    if (String(snapshot.user_id) !== String(user) || String(snapshot.owner_id) !== String(owner)
      || !snapshot.order_header || !Array.isArray(snapshot.items) || !pending?.payload
      || !['create', 'draft', 'resubmit'].includes(pending.kind)
      || !pending.key || key !== scope(user, owner) + pending.key) throw new Error()
    return snapshot
  } catch {
    throw new Error('提交确认信息无法读取，请在访销订单中核对结果')
  }
}

export function removePendingOrder(user, owner, key) {
  uni.removeStorageSync(scope(user, owner) + key)
}

export function clearPendingOrders() {
  for (const key of keys()) {
    if (key.startsWith(prefix)) uni.removeStorageSync(key)
  }
}
