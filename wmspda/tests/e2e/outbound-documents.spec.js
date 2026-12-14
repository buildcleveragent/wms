import { test, expect } from '@playwright/test'
async function setup(page, { failPost = false, blocked = false, failPrint = false, assisted = false, picking = false, reviewLines } = {}) {
  let posted = false, posts = 0, tickets = 0
  const errors = []
  page.on('pageerror', e => errors.push(e.message))
  if (blocked) await page.addInitScript(() => { window.open = () => null })
  let task = { id: 7, task_no: 'JH-007', ref_no: 'CK-007', status: 'COMPLETED', posting_status: 'NOT_READY', review_status: 'PENDING', owner_name: '测试货主', warehouse_name: '测试仓库', is_warehouse_assisted: assisted, can_self_review: assisted, can_review: true, can_retry_post: false, review_task: { id: 8, task_no: 'FH-008' } }
  if (picking) task.status = 'IN_PROGRESS'
  const lines = reviewLines ?? [{ id: 1, product_id: 2, product_name: '测试商品', order_line_id: 3, base_uom_id: 1, base_uom_name: '件', order_qty: '2', qty_plan: '2', qty_done: '2', picking_details: [] }]
  const order = { id: 3, order_no: 'CK-007', customer_name: '客户甲', owner_name: '测试货主', warehouse_name: '测试仓库' }
  await page.context().route('**/api/**', async route => {
    const url = new URL(route.request().url()), path = url.pathname
    if (!path.startsWith('/api/')) return route.continue()
    const json = data => route.fulfill({ json: data })
    if (path.endsWith('/token/')) return json({ access: 'test-access', refresh: 'test-refresh' })
    if (path.endsWith('/profile/')) return json({ user: { id: 3, username: 'warehouse' }, perms: ['tasking.claim_task_as_wh_operator', 'outbound.process_warehouse_assisted_outbound'], capabilities: { can_process_warehouse_assisted_outbound: true, can_self_review_warehouse_assisted_outbound: true } })
    if (path.endsWith('/home-todos/')) return json({ scope: 'test', items: [] })
    if (path.endsWith('/review-context/')) return json({ task, order, lines, content_error: '', quantity_totals: [{ base_uom_id: 1, base_uom_name: '件', order_qty: '2', qty_plan: '2', qty_done: '2' }] })
    if (path.endsWith('/pick-tasks/7/')) return json(task)
    if (path.endsWith('/pick-tasks/7/lines/')) return json(lines)
    if (path.endsWith('/pick-tasks/')) return json({ results: posted === (url.searchParams.get('stage') === 'completed') ? [{ ...task, order }] : [], count: 1, next: null })
    if (path.endsWith('/history-options/')) return json({ owners: [], operators: [], statuses: [] })
    if (path.endsWith('/history/')) return json({ results: [{ id: 3, order_no: 'CK-007', owner: { name: '测试货主' }, customer: { name: '客户甲' }, task, business_status: 'COMPLETED', business_status_label: '已完成出库', can_reprint: posted, can_print_pick: true }], count: 1, next: null })
    if (path.endsWith('/create-review-task/')) {
      task = { ...task, status: 'COMPLETED' }
      return json({ review_task_id: 8 })
    }
    if (path.endsWith('/post/')) {
      posts++
      if (failPost) return route.fulfill({ status: 500, json: { detail: '测试过账失败' } })
      posted = true; task = { ...task, posting_status: 'POSTED', review_status: 'APPROVED', can_review: false, can_print_delivery: true }
      return json({ posted: true, idempotent: posts > 1 })
    }
    if (path.includes('print-ticket')) { tickets++; return failPrint ? route.fulfill({ status: 500, json: { detail: '打印票据暂不可用' } }) : json({ ticket: 'short-ticket', expires_in: 120 }) }
    if (path.endsWith('/print/')) {
      const title = url.searchParams.get('kind') === 'pick' ? '拣货单' : '送货单'
      return route.fulfill({ contentType: 'text/html; charset=utf-8', body: `<title>${title}预览</title><h1>${title}</h1><p>货主：测试货主 客户：客户甲</p>` })
    }
    return json({ results: [], next: null })
  })
  await page.goto('/')
  await page.locator('uni-input input').nth(0).fill('warehouse')
  await page.locator('uni-input input').nth(1).fill('test-password')
  await page.locator('uni-button').filter({ hasText: '登录' }).click()
  await expect(page).toHaveURL(/pages\/index\/index/)
  await page.goto(`/#/pages/${assisted || picking ? 'picking/task_detail' : 'review/pick_task'}?task_id=7`)
  await expect(page.getByText('JH-007', { exact: false }).first()).toBeVisible()
  return { errors, posts: () => posts, tickets: () => tickets }
}
async function confirm(page) {
  await page.locator('uni-button').filter({ hasText: /^复核通过$/ }).click()
  await page.locator('.uni-modal__btn_primary').click()
}
for (const width of [1280, 1920, 390]) {
  test(`review records align and expand at ${width}px`, async ({ page }, info) => {
    await page.setViewportSize({ width, height: 900 })
    const detail = { location_code: 'A-01', qty: '0.5', lot_no: 'LOT-01', mfg_date: '2026-01-01',
      exp_date: '2027-01-01', container_no: 'BOX-1', serial_no: 'SN-1', operators: ['王明'],
      first_at: '2026-11-27T01:00:00Z', last_at: '2026-11-27T01:05:00Z', record_count: 2 }
    const line = { id: 1, product_id: 2, product_name: '纯牛奶', product_code: 'M01', product_sku: 'MILK-1',
      product_spec: '250ml', from_loc_code: 'A-01', order_line_id: 3, order_line_no: 1, base_uom_id: 1,
      base_uom_name: '件', order_qty: '2', qty_plan: '1', qty_done: '1', qty_difference: '0',
      picking_details: [detail, { ...detail, lot_no: 'LOT-02' }] }
    const state = await setup(page, { reviewLines: [line, { ...line, id: 2, product_name: '长商品名称'.repeat(12) }] })
    const first = page.locator('.review-line').first()
    await first.locator('.toggle-picking').click()
    await expect(first.getByText('LOT-02', { exact: false })).toBeVisible()
    const columns = first.locator('.line-columns')
    if (width >= 1024) {
      for (const row of [columns, first.locator('.picking-record').first()]) {
        const centers = await row.locator(':scope > *').evaluateAll(cells => cells.map(cell => {
          const box = cell.getBoundingClientRect()
          return box.y + box.height / 2
        }))
        expect(Math.max(...centers) - Math.min(...centers)).toBeLessThan(2)
      }
      const offsets = row => row.locator(':scope > *').evaluateAll(cells => cells.map(cell => cell.getBoundingClientRect().x))
      expect(await offsets(columns)).toEqual(await offsets(page.locator('.line-columns.column-head')))
      expect(await offsets(columns)).toEqual(await offsets(page.locator('.review-line').last().locator('.line-columns')))
    } else {
      await expect(first.getByText('计划量：', { exact: true })).toBeVisible()
      await expect(page.locator('.line-columns.column-head')).toBeHidden()
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    await expect(page.getByText('登录成功', { exact: true })).toBeHidden()
    await page.screenshot({ path: info.outputPath('review-layout.png'), fullPage: true })
    await first.locator('.toggle-picking').click()
    await expect(first.locator('.picking-record')).toHaveCount(0)
    expect(state.errors).toEqual([])
  })
}
test('two batch fractions stay exact through scanning, manual picking and reload', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  const lines = ['0.5005', '0.4995'].map((qty_plan, i) => ({
    id: i + 1, product_name: '分批商品', from_loc_code: 'A-01',
    source_inventory: { batch_no: 'LOT-' + (i + 1) }, qty_plan, qty_done: '0.000',
  }))
  const state = await setup(page, { picking: true, reviewLines: lines })
  const sent = []
  await page.route('**/pick-tasks/7/scan/', route => {
    const { qty } = route.request().postDataJSON()
    sent.push(qty)
    lines[0].qty_done = qty
    return route.fulfill({ json: { line_id: 1, qty_done: qty } })
  })
  await page.route('**/pick-tasks/7/adjust-line-qty/', route => {
    const { line_id, final_qty_done } = route.request().postDataJSON()
    sent.push(final_qty_done)
    lines[line_id - 1].qty_done = final_qty_done
    return route.fulfill({ json: { line_id, qty_done: final_qty_done } })
  })
  await expect(page.locator('.qty-row').first()).toContainText('计划：0.5005')
  await expect(page.locator('.qty-row').last()).toContainText('计划：0.4995')
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await page.locator('.scan-bar .flex-input input').fill('SKU-007')
  const scanQty = page.locator('.scan-bar .qty-input input')
  await scanQty.fill('0')
  await page.getByText('录入', { exact: true }).click()
  await expect(page.getByText(/扫码数量须大于零/)).toBeVisible()
  expect(sent).toEqual([])
  await scanQty.fill('0.5005')
  await page.getByText('录入', { exact: true }).click()
  const edited = page.locator('.line-qty-input input')
  await expect(edited.first()).toHaveValue('0.5005')
  await edited.last().fill('0.4995')
  await edited.last().blur()
  await expect(page.locator('.qty-row').last()).toContainText('已拣：0.4995')
  expect(sent).toEqual(['0.5005', '0.4995'])
  await page.reload()
  await expect(edited.first()).toHaveValue('0.5005')
  await expect(edited.last()).toHaveValue('0.4995')
  await page.getByText('完成拣货', { exact: true }).click()
  await expect(page.getByText('拣货已提交，等待复核', { exact: true })).toBeVisible()
  expect(state.errors).toEqual([])
})

for (const assisted of [false, true]) {
  test(`${assisted ? 'assisted' : 'standard'} picking prints only on request, never on completion`, async ({ page, context }) => {
    const state = await setup(page, { assisted, picking: true })
    await expect(page.getByText('完成拣货', { exact: true })).toBeVisible()
    expect(state.tickets()).toBe(0)
    expect(context.pages()).toHaveLength(1)
    await page.goto('/#/pages/picking/task_list')
    await expect(page.getByText('打印拣货单', { exact: true })).toBeVisible()
    expect(state.tickets()).toBe(0)
    const popup = context.waitForEvent('page')
    await page.getByText('打印拣货单', { exact: true }).click()
    const print = await popup
    await expect(print).toHaveURL(/kind=pick/)
    await expect(print.getByRole('heading', { name: '拣货单' })).toBeVisible()
    await print.close()
    await page.goto('/#/pages/picking/task_detail?task_id=7')
    await page.getByText('完成拣货', { exact: true }).click()
    await expect(page.getByText(assisted ? '复核并确认出库' : '拣货已提交，等待复核', { exact: true })).toBeVisible()
    expect(state.tickets()).toBe(1)
    expect(state.posts()).toBe(0)
    expect(context.pages()).toHaveLength(1)
    await page.reload()
    await expect(page.getByText(assisted ? '复核并确认出库' : '拣货已提交，等待复核', { exact: true })).toBeVisible()
    expect(state.tickets()).toBe(1)
    expect(state.errors).toEqual([])
  })
}
test('automatic delivery, completed search and reprint; reload never prints', async ({ page, context }) => {
  await page.setViewportSize({ width: 1366, height: 900 })
  const state = await setup(page)
  const popup = context.waitForEvent('page')
  await confirm(page)
  const print = await popup
  await expect(print).toHaveURL(/print\/\?kind=delivery/)
  await expect(page.getByText('补打送货单', { exact: true })).toBeVisible()
  await page.reload()
  await expect(page.getByText('补打送货单', { exact: true })).toBeVisible()
  expect(state.posts()).toBe(1); expect(state.tickets()).toBe(1)
  await page.goto('/#/pages/review/pick_task_list')
  await page.getByText('已完成', { exact: true }).click()
  await page.locator('uni-input input').fill('客户甲')
  await page.getByText('搜索', { exact: true }).click()
  await expect(page.getByText('客户：客户甲')).toBeVisible()
  await page.screenshot({ path: '/tmp/wms-doc-completed-desktop.png', fullPage: true })
  await page.getByText('补打送货单', { exact: true }).click()
  await expect.poll(state.tickets).toBe(2)
  expect(state.posts()).toBe(1); expect(state.errors).toEqual([])
})
test('mobile blocked popup leaves manual print button', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  const state = await setup(page, { blocked: true })
  await confirm(page)
  await expect(page.getByText('补打送货单', { exact: true })).toBeVisible()
  await page.evaluate(() => window.scrollTo(0, 0))
  await page.screenshot({ path: '/tmp/wms-doc-blocked-mobile.png', fullPage: true })
  expect(state.posts()).toBe(1); expect(state.errors).toEqual([])
})
test('cancel does not post; failed posting closes reserved window', async ({ page, context }) => {
  const state = await setup(page, { failPost: true })
  await page.getByText('复核通过', { exact: true }).click()
  await page.locator('.uni-modal__btn_default').click()
  expect(state.posts()).toBe(0); expect(context.pages()).toHaveLength(1)
  await confirm(page)
  await expect(page.getByText('测试过账失败', { exact: true }).first()).toBeVisible()
  await expect.poll(() => context.pages().length).toBe(1)
  expect(state.posts()).toBe(1); expect(state.tickets()).toBe(0)
})
test('print failure preserves posted state and permits reprint', async ({ page, context }) => {
  const state = await setup(page, { failPrint: true })
  await confirm(page)
  await expect(page.getByText('补打送货单', { exact: true })).toBeVisible()
  await expect.poll(() => context.pages().length).toBe(1)
  expect(state.posts()).toBe(1)
})

test('assisted self-review prints delivery and history separates picking and delivery', async ({ page, context }) => {
  const state = await setup(page, { assisted: true })
  await page.getByText('复核并确认出库', { exact: true }).click()
  const popup = context.waitForEvent('page')
  await page.locator('.uni-modal__btn_primary').click()
  await expect(await popup).toHaveURL(/kind=delivery/)
  await expect(page.getByText('补打送货单', { exact: true })).toBeVisible()
  await page.reload()
  await expect(page.getByText('本任务已完成复核并过账')).toBeVisible()
  expect(state.posts()).toBe(1); expect(state.tickets()).toBe(1)
  await page.goto('/#/pages/outbound/assisted_history')
  await expect(page.getByText('打印拣货单', { exact: true })).toBeVisible()
  await expect(page.getByText('补打送货单', { exact: true })).toBeVisible()
  const pick = context.waitForEvent('page')
  await page.getByText('打印拣货单', { exact: true }).click()
  await expect(await pick).toHaveURL(/kind=pick/)
  const delivery = context.waitForEvent('page')
  await page.getByText('补打送货单', { exact: true }).click()
  await expect(await delivery).toHaveURL(/kind=delivery/)
  expect(state.posts()).toBe(1); expect(state.errors).toEqual([])
})
