import { flushPromises, mount } from '@vue/test-utils'
import { reactive } from 'vue'
import { expect, it, vi } from 'vitest'
import { onShow } from '@dcloudio/uni-app'
import { useAuth } from '@/store/auth'
import { api } from '@/utils/request'
import History from '@/pages/inventory/stocktake/history.vue'

vi.mock('@dcloudio/uni-app', () => ({ onShow: vi.fn(), onHide: vi.fn(), onUnload: vi.fn() }))
vi.mock('@/store/auth', () => ({ useAuth: vi.fn() }))
vi.mock('@/utils/request', () => ({
  getToken: () => 'current-session',
  api: { postedCountOptions: vi.fn(), postedCountHistory: vi.fn() },
}))

it('clears manager options and ignores late history after switching accounts', async () => {
  const auth = reactive({ user: { id: 1 }, access: 'manager', canManageCount: true })
  useAuth.mockReturnValue(auth)
  api.postedCountOptions.mockResolvedValueOnce([{ warehouse_id: 1, warehouse: '经理仓', owner_id: 1, owner: '经理货主' }])
    .mockResolvedValueOnce([])
  let resolveManager
  api.postedCountHistory.mockReturnValueOnce(new Promise(resolve => { resolveManager = resolve }))
    .mockResolvedValueOnce({ manager: false, count: 0, summary: { tasks: 0, lines: 0 }, units: {}, results: [] })

  const page = mount(History)
  onShow.mock.calls.at(-1)[0]()
  await flushPromises()
  expect(api.postedCountHistory).toHaveBeenCalledTimes(1)
  auth.user = { id: 2 }
  await flushPromises()
  expect(page.text()).toContain('本人经手的盘点结果')
  resolveManager({ manager: true, count: 0, summary: {}, units: {}, results: [] })
  await flushPromises()
  expect(page.text()).not.toContain('期初库存覆盖')
  expect(page.text()).not.toContain('经理货主')
  expect(page.text()).toContain('本人经手的盘点结果')
  page.unmount()
})

it('keeps unresolved time while searching by task and clears it when a date is selected', async () => {
  useAuth.mockReturnValue(reactive({ user: { id: 1 }, access: 'worker', canManageCount: false }))
  api.postedCountOptions.mockResolvedValue([])
  api.postedCountHistory.mockResolvedValue({
    manager: false, count: 0, summary: { tasks: 0, lines: 0 }, units: {}, results: [],
  })
  const page = mount(History)
  onShow.mock.calls.at(-1)[0]()
  await flushPromises()
  const query = () => api.postedCountHistory.mock.calls.at(-1)[0]
  const click = async label => {
    await page.findAll('.filters button').find(button => button.text() === label).trigger('click')
    await flushPromises()
  }
  await click('时间待核')
  await page.get('.filters input').setValue('PD-007')
  await click('查询')
  expect(query()).toMatchObject({ q: 'PD-007', time_status: 'unresolved', start: '', end: '' })
  page.get('picker').element.dispatchEvent(new CustomEvent('change', { detail: { value: '2026-12-01' } }))
  await click('查询')
  expect(query()).toMatchObject({ q: 'PD-007', start: '2026-12-01' })
  expect(query().time_status).toBeFalsy()
  expect(page.find('.note.pending').exists()).toBe(false)
  page.unmount()
})
