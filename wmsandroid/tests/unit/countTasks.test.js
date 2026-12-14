import { flushPromises, mount } from '@vue/test-utils'
import { expect, it, vi } from 'vitest'
import { onHide, onShow, onUnload } from '@dcloudio/uni-app'
import { api } from '@/utils/request'
import Tasks from '@/pages/inventory/stocktake/index.vue'

vi.mock('@dcloudio/uni-app', () => ({
  onLoad: vi.fn(), onShow: vi.fn(), onHide: vi.fn(), onUnload: vi.fn(),
}))
vi.mock('@/utils/request', () => ({ api: { countTasks: vi.fn() } }))

const work = { id: 1, task_no: 'COUNT-A', status: 'RELEASED' }
const review = { id: 2, task_no: 'COUNT-B', status: 'COMPLETED', review_status: 'PENDING' }

function start() {
  const requests = []
  api.countTasks.mockImplementation(params => new Promise((resolve, reject) => {
    requests.push({ params, resolve, reject })
  }))
  const page = mount(Tasks)
  onShow.mock.calls.at(-1)[0]()
  const tab = index => page.findAll('.tab')[index].trigger('click')
  return { page, tab, requests }
}

it('keeps the latest work tab when review replies arrive after work', async () => {
  const { page, tab, requests } = start()
  requests[0].resolve([work, review])
  await flushPromises()
  await tab(1)
  await tab(0)
  expect(requests.map(r => r.params)).toEqual([{}, { status: 'COMPLETED' }, {}])
  requests[2].resolve({ results: [work] })
  await flushPromises()
  requests[1].resolve({ results: [review] })
  await flushPromises()
  expect(page.text()).toContain('COUNT-A')
  expect(page.text()).not.toContain('暂无')
  page.unmount()
})

it('a stale error cannot hide loading, replace the active tab or report no tasks', async () => {
  const { page, tab, requests } = start()
  await tab(1)
  await tab(1)
  requests[0].reject(new Error('旧请求失败'))
  await flushPromises()
  expect(page.text()).toContain('加载中')
  requests[2].resolve([review])
  await flushPromises()
  requests[1].reject(new Error('上次查询失败'))
  await flushPromises()
  expect(page.text()).toContain('COUNT-B')
  expect(page.text()).not.toContain('失败')
  page.unmount()
})

it('keeps a current error distinct from an empty list and invalidates requests on hide', async () => {
  const { page, requests } = start()
  requests[0].reject({ message: '网络不可用' })
  await flushPromises()
  expect(page.text()).toContain('网络不可用')
  expect(page.text()).not.toContain('暂无')
  await page.get('.retry').trigger('click')
  onHide.mock.calls.at(-1)[0]()
  onShow.mock.calls.at(-1)[0]()
  requests[2].resolve([])
  await flushPromises()
  requests[1].resolve([work])
  await flushPromises()
  expect(page.text()).toContain('暂无盘点任务')
  expect(page.text()).not.toContain('COUNT-A')
  onUnload.mock.calls.at(-1)[0]()
  page.unmount()
})
