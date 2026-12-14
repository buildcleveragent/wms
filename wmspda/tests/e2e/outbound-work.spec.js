import { test, expect } from './helpers/browser-test'
import { expectHttpFailure } from '../../../frontend/browser-diagnostics.mjs'

const root = '/api/tasking/tasks/'
const button = (page, text) => page.locator('uni-button').filter({ hasText: text }).last()

async function setup(page, { lostReply = false, denied = false } = {}) {
  const requests = [], entries = []
  const tasks = ['PACK', 'DISPATCH'].map((task_type, index) => ({
    task_type, id: index + 7, task_no: task_type + '-009', ref_no: 'SO-1234',
    owner_name: '样品货主', warehouse_name: '测试仓', is_mine: false, can_claim: true, status: 'RELEASED',
    lines: [{ id: 21, product_code: '0001', product_name: '冷藏商品', location: 'A-01', unit: '件',
      qty_plan: '2.125', qty_done: '0.000' }],
  }))
  await page.route('**/api/**', async route => {
    const req = route.request()
    const { pathname, searchParams } = new URL(req.url())
    if (!pathname.startsWith('/api/')) return route.fallback()
    const reply = json => route.fulfill({ json })
    if (pathname.endsWith('/token/')) return reply({ access: 'test-only', refresh: 'test-only' })
    if (pathname.endsWith('/home-todos/')) return reply({ scope: 'work', items: [] })
    if (pathname.endsWith('/profile/')) return reply({
      user: { id: 2, username: 'operator', roles: ['warehouse_operator'] },
      perms: ['tasking.claim_task_as_wh_operator'],
    })
    requests.push([req.method(), pathname, Object.fromEntries(searchParams)])
    if (pathname === root + 'outbound-work/') {
      if (denied) return route.fulfill({ status: 403, json: { detail: '权限不足' } })
      const task = tasks.find(row => row.task_type === searchParams.get('task_type'))
      const results = task && task.status !== 'COMPLETED' && task.ref_no.includes(searchParams.get('search') || '') ? [task] : []
      return reply({ count: results.length, results, next: null })
    }
    for (const task of tasks) {
      const url = root + task.id + '/'
      if (pathname === url + 'outbound-work/') return reply(task)
      if (req.method() !== 'POST') continue
      if (pathname === url + 'claim/') {
        Object.assign(task, { is_mine: true, can_claim: false, status: 'IN_PROGRESS' })
        return reply(task)
      }
      if (pathname === url + 'scan/') {
        const entry = req.postDataJSON()
        entries.push(entry)
        task.lines[0].qty_done = '2.125'
        if (lostReply && entries.length === 1) return route.fulfill({ status: 503, json: { detail: '响应中断' } })
        return reply({ line_id: 21, qty_done: '2.125' })
      }
      if (pathname === url + 'complete/') {
        task.status = 'COMPLETED'
        return reply(task)
      }
    }
    return route.fulfill({ status: 404, json: { detail: '未预期的请求' } })
  })
  await page.goto('/')
  await page.locator('uni-input input').nth(0).fill('operator')
  await page.locator('uni-input input').nth(1).fill('test-only')
  await button(page, '登录').click()
  await expect(page).toHaveURL(/pages\/index\/index/)
  return { requests, entries }
}

async function enter(page, kind) {
  const label = kind === 'PACK' ? '打包' : '发运'
  await expect(page).toHaveURL(new RegExp('outbound/work/index\\?type=' + kind))
  await expect(page.locator('.task')).toContainText(kind + '-009')
  await page.locator('.task').click()
  await expect(page).toHaveURL(/outbound\/work\/detail/)
  await button(page, '领取并开始' + label).click()
  await expect(page.locator('.manual input')).toBeVisible()
}

async function finish(page, label) {
  await button(page, '完成' + label).click()
  await page.locator('.uni-modal').getByText('确认完成', { exact: true }).click()
  await expect(page.locator('.summary .status')).toHaveText(label + '已完成')
  await expect(page.locator('.manual input')).toHaveCount(0)
}

for (const width of [390, 1366]) {
  test('首页打包、扫码、确认后转发运并手工录入 ' + width, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 })
    const { entries, requests } = await setup(page)
    await page.locator('[data-action="pack"]').click()
    await enter(page, 'PACK')
    await page.locator('.pack-qty input').fill('2.125')
    await page.locator('.barcode input').fill('0002')
    await page.locator('.barcode input').press('Enter')
    await expect(page.locator('.notice')).toContainText('2.125')
    await finish(page, '打包')
    await button(page, '前往发运').click()
    await enter(page, 'DISPATCH')
    expect(requests.some(([, , q]) => q.search === 'SO-1234' && q.task_type === 'DISPATCH')).toBe(true)
    await page.locator('.manual input').fill('3')
    await button(page, '录入').click()
    await expect(page.locator('.warning')).toContainText('超过')
    await page.locator('.manual input').fill('2.125')
    await button(page, '录入').click()
    await expect(page.locator('.notice')).toContainText('2.125')
    await finish(page, '发运')
    await button(page, '返回发运列表').click()
    await expect(page.getByText('暂无待发运任务')).toBeVisible()
    expect(entries).toMatchObject([{ barcode: '0002', qty: '2.125' }, { line_id: 21, qty: '2.125' }])
    expect(entries[0].client_seq).toBeTruthy()
    expect(entries[1].client_seq).not.toBe(entries[0].client_seq)
  })
}

test('首页直接发运，响应丢失后只重放同一笔数量', async ({ page }) => {
  const { entries } = await setup(page, { lostReply: true })
  expectHttpFailure(page, root + '8/scan/', 503)
  await page.locator('[data-action="shipping"]').click()
  await enter(page, 'DISPATCH')
  await page.locator('.manual input').fill('2.125')
  await button(page, '录入').click()
  await expect(page.locator('.warning')).toContainText('响应中断')
  await button(page, '重试本次录入').click()
  await expect(page.locator('.notice')).toContainText('2.125')
  expect(entries).toHaveLength(2)
  expect(entries[1]).toEqual(entries[0])
  await finish(page, '发运')
})

test('仓库权限不足时显示原因，不展示可提交任务', async ({ page }) => {
  await setup(page, { denied: true })
  expectHttpFailure(page, root + 'outbound-work/', 403)
  await page.locator('[data-action="shipping"]').click()
  await expect(page.locator('.warning')).toContainText('没有此仓库的操作权限')
  await expect(page.locator('.task')).toHaveCount(0)
})
