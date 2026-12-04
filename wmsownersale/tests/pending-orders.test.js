import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, expect, it, vi } from 'vitest'
import { useCart } from '@/store/cart'
import { clearPendingOrders } from '@/utils/pendingOrders'

let storage
beforeEach(() => {
  setActivePinia(createPinia())
  storage = new Map()
  vi.stubGlobal('uni', {
    getStorageInfoSync: () => ({ keys: [...storage.keys()] }),
    setStorageSync: (k, v) => storage.set(k, v),
    getStorageSync: k => storage.get(k),
    removeStorageSync: k => storage.delete(k),
  })
})

function startCart() {
  const cart = useCart()
  cart.beginOrder({ user_id: 1, owner_id: 2, warehouse: { id: 3, name: '仓库' } })
  cart.order_header.contact = '收件人'
  return cart
}

it.each(['draft', 'resubmit', 'create'])('刷新后按原始请求与原键确认 %s', kind => {
  const cart = startCart()
  const payload = { items: [{ product_id: 7, qty: '2' }] }
  const pending = { kind, key: cart.idempotency_key, payload, orderId: 23 }
  cart.rememberSubmission(pending)
  payload.items[0].qty = '9'
  expect(cart.pending_submission.payload.items[0].qty).toBe('2')
  setActivePinia(createPinia())
  const restored = useCart()
  expect(restored.restorePending(5, 2)).toBe(false)
  expect(restored.restorePending(1, 5)).toBe(false)
  expect(restored.restorePending(1, 2)).toBe(true)
  expect(restored.order_header.contact).toBe('收件人')
  expect(restored.pending_submission).toEqual({
    ...pending, payload: { items: [{ product_id: 7, qty: '2' }] },
  })
  restored.finishSubmission()
  expect(restored.restorePending(1, 2)).toBe(false)
})

it('存储写入失败或无法回读时阻止提交', () => {
  const cart = startCart()
  uni.setStorageSync = () => {}
  expect(() => cart.rememberSubmission({ kind: 'draft', key: 'test', payload: {} })).toThrow('存储')
  expect(cart.pending_submission).toBeNull()
})

it('退出时清理所有待确认的订单数据', () => {
  const cart = startCart()
  cart.rememberSubmission({ kind: 'create', key: 'test', payload: {} })
  storage.set('theme', 'light')
  clearPendingOrders()
  expect([...storage.keys()]).toEqual(['theme'])
})
