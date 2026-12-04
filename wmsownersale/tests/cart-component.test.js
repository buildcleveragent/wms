import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  onLoad: null,
  auth: { user: { id: 1, owner_id: 2 }, ensureAuth: vi.fn() },
}))

vi.mock('@dcloudio/uni-app', () => ({
  onLoad: callback => { mocks.onLoad = callback },
  onShow: vi.fn(), onHide: vi.fn(), onUnload: vi.fn(),
}))
vi.mock('@/store/auth', () => ({ useAuth: () => mocks.auth }))
vi.mock('@/utils/request', () => ({ api: {} }))

import CartPage from '@/pages/orders/cart.vue'
import { useCart } from '@/store/cart'

function render() {
  return mount(CartPage, {
    global: {
      config: {
        compilerOptions: {
          isCustomElement: tag => ['view', 'text', 'scroll-view', 'image'].includes(tag),
        },
      },
    },
  })
}

describe('购物车页面数量与纠错', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.stubGlobal('uni', {
      showToast: vi.fn(),
      showModal: vi.fn(),
      redirectTo: vi.fn(),
      navigateTo: vi.fn(),
      switchTab: vi.fn(),
    })
  })

  function preparedCart() {
    const cart = useCart()
    cart.beginOrder({ user_id: 1, owner_id: 2, warehouse: { id: 3, name: '仓库' } })
    cart.setCustomer({ id: 4, code: 'NORMAL', name: '客户' })
    cart.addItem({
      id: 5,
      name: '商品',
      qty: 1,
      price: 2,
      available: 2,
      base_unit_name: '件',
    })
    return cart
  }

  for (const [name, user, owner] of [['更换账号', 12, 2], ['更换货主', 1, 22]]) {
    it(name + '后打开旧购物车将清空并返回选仓', () => {
      const cart = preparedCart()
      mocks.auth.user.id = user
      mocks.auth.user.owner_id = owner
      const wrapper = render()
      mocks.onLoad()
      expect(cart.items).toHaveLength(0)
      expect(cart.warehouse_id).toBeNull()
      expect(uni.redirectTo).toHaveBeenCalledWith({ url: '/pages/warehouses/select' })
      wrapper.unmount()
      mocks.auth.user.id = 1
      mocks.auth.user.owner_id = 2
    })
  }

  it('零数量显示行内错误并禁用提交', async () => {
    preparedCart()
    const wrapper = render()
    mocks.onLoad()
    const quantityInput = wrapper.findAll('.cart-item .field-input')[1]
    await quantityInput.trigger('input', { detail: { value: '0' } })

    expect(wrapper.text()).toContain('基本数量不能小于 0.001')
    expect(wrapper.find('.primary-button').attributes('disabled')).toBeDefined()
  })

  it('同名商品按商品 ID 分开并显示各自品牌型号', () => {
    const cart = preparedCart()
    cart.items = []
    for (const [id, model] of [[5, '橙诺橙味'], [6, '嘉宾原味']]) {
      cart.addItem({ id, name: '汽水', display_name: `汽水 · 大窑·${model}`,
        brand_model: `大窑·${model}`, qty: 1, price: 2, available: 2, base_unit_name: '瓶' })
    }
    const wrapper = render()
    mocks.onLoad()
    expect(cart.items).toHaveLength(2)
    expect(wrapper.text()).toContain('汽水 · 大窑·橙诺橙味')
    expect(wrapper.text()).toContain('汽水 · 大窑·嘉宾原味')
  })

  it('超过库存时保留输入，要求用户主动调整', async () => {
    const cart = preparedCart()
    const wrapper = render()
    mocks.onLoad()
    const quantityInput = wrapper.findAll('.cart-item .field-input')[1]
    await quantityInput.trigger('input', { detail: { value: '3' } })
    await quantityInput.trigger('blur')

    expect(cart.items[0].qty).toBe(3)
    expect(quantityInput.element.value).toBe('3')
    expect(wrapper.text()).toContain('基本数量不能超过可用库存 2')
    expect(wrapper.find('.primary-button').attributes('disabled')).toBeDefined()
  })

  it('删除操作移除商品，继续选品使用 redirectTo', async () => {
    const cart = preparedCart()
    const wrapper = render()
    mocks.onLoad()
    await wrapper.find('.remove-button').trigger('click')
    expect(cart.items).toEqual([])

    await wrapper.find('.secondary-button').trigger('click')
    expect(uni.redirectTo).toHaveBeenCalledWith({ url: '/pages/products/search' })
  })
})
