import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import { runInNewContext } from 'node:vm'
import { computed, ref } from 'vue'

const page = await readFile(new URL('../pages/product-list/product-list.vue', import.meta.url), 'utf8')
const script = page.split('<script setup>')[1].split('</script>')[0].replace(/^import .*$/gm, '')

function catalog() {
  const calls = []
  const messages = []
  const noop = () => {}
  const state = runInNewContext(`${script}
    ;({ load, search, rows, loading, hasMore, allBrandCount, toggleStock, selectBrand, setOrdering, doSearch, clearSearch })
  `, {
    computed, ref, useCartStore: noop, onLoad: noop, onShow: noop, onUnload: noop,
    onPullDownRefresh: noop, onReachBottom: noop,
    uni: { setStorageSync: noop, showToast: ({ title }) => messages.push(title) },
    productService: {
      list: params => new Promise((resolve, reject) => calls.push({ params, resolve, reject })),
    },
  })
  return { ...state, calls, messages }
}

test('a late milk response cannot overwrite a newer rice search or its pagination', async () => {
  const view = catalog()
  view.search.value = '牛奶'
  const milk = view.load()
  view.search.value = '大米'
  const rice = view.load()
  assert.deepEqual(view.calls.map(c => c.params.search), ['牛奶', '大米'])
  view.calls[1].resolve({ results: ['东北大米'], count: 2, next: 'page2' })
  await rice
  view.calls[0].resolve({ results: ['牛奶'], count: 1, next: null })
  await milk
  assert.equal(view.rows.value.join(), '东北大米')
  assert.equal(view.allBrandCount.value, 2)
  assert.equal(view.hasMore.value, true)
  view.search.value = '尚未提交'
  const next = view.load(false)
  await view.load(false)
  assert.equal(view.calls.length, 3)
  assert.equal(view.calls[2].params.search, '大米')
  assert.equal(view.calls[2].params.page, 2)
  view.calls[2].resolve({ results: ['长粒大米'], next: null })
  await next
  assert.equal(view.rows.value.join(), '东北大米,长粒大米')
})

test('filters supersede a pending page without appending stale items or ending the new load', async () => {
  const view = catalog()
  const first = view.load()
  view.calls[0].resolve({ results: ['牛奶'], next: 'page2' })
  await first
  const second = view.load(false)
  view.toggleStock()
  view.selectBrand(12)
  view.setOrdering('hot')
  assert.equal(view.calls.length, 5)
  assert.equal(view.rows.value.length, 0)
  const current = view.calls[4]
  assert.equal(current.params.only_stock, 1)
  assert.equal(current.params.brand_id, 12)
  assert.equal(current.params.ordering, 'hot')
  assert.equal(current.params.page, 1)
  view.calls[1].resolve({ results: ['旧第二页'], next: null })
  view.calls[2].reject(new Error('旧请求失败'))
  view.calls[3].resolve({ results: ['旧排序'] })
  await second
  await new Promise(setImmediate)
  assert.equal(view.loading.value, true)
  assert.equal(view.rows.value.length, 0)
  assert.deepEqual(view.messages, [])
  current.resolve({ results: ['有货商品'] })
  await new Promise(setImmediate)
  assert.equal(view.rows.value.join(), '有货商品')
  assert.equal(view.loading.value, false)
})

test('clearing a search supersedes it and the latest failure permits retry', async () => {
  const view = catalog()
  view.search.value = '牛奶'
  view.doSearch()
  view.clearSearch()
  assert.equal(view.calls.length, 2)
  assert.equal(view.calls[1].params.search, '')
  view.calls[1].reject(new Error('加载失败'))
  view.calls[0].resolve({ results: ['纯牛奶'] })
  await new Promise(setImmediate)
  assert.equal(view.loading.value, false)
  assert.equal(view.rows.value.length, 0)
  assert.deepEqual(view.messages, ['加载失败'])
  const retry = view.load()
  assert.equal(view.calls[2].params.page, 1)
  view.calls[2].resolve({ results: ['全部商品'] })
  await retry
  assert.equal(view.rows.value.join(), '全部商品')
})
