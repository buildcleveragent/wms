import { expect, test } from '@playwright/test'
import { healthy, openCount } from './helpers/count-acceptance'

test.use({ locale: 'zh-CN', actionTimeout: 10000 })

for (const manager of [true, false]) {
  test(manager ? '仓管查询覆盖率并追溯盘亏单据' : '操作员查询自己经手的盲盘', async ({ page }, testInfo) => {
    await page.setViewportSize(manager ? { width: 1280, height: 800 } : { width: 390, height: 844 })
    const state = await openCount(page, { manager })
    const queries = []
    const head = { id: 7, task_no: 'PD-007', warehouse: '一号仓', owner: '货主甲', posted_at: null, rounds: ['PD-006', 'PD-007'] }
    const row = { product: '商品甲', location: 'A-01', qty: '7', unit: '件', ...(manager ? { book: '8', diff: '-1', carried_from_round: 1 } : {}) }
    await page.route('**/posted-history/**', async route => {
      const url = new URL(route.request().url())
      const json = data => route.fulfill({ json: data })
      if (url.pathname.endsWith('/options/')) return json([{ warehouse_id: 1, warehouse: head.warehouse, owner_id: 1, owner: head.owner }])
      if (url.pathname.endsWith('/7/')) return json({ ...head, count: 1, next: null, results: [row] })
      const params = Object.fromEntries(url.searchParams)
      queries.push(params)
      const header = params.time_status === 'unresolved' ? { ...head, time_status: 'conflict' } : head
      const drill = params.view === 'loss'
      return json({
        manager, count: 1, next: null, results: drill ? [{ ...row, task_no: head.task_no, task_id: head.id }] : [header],
        summary: { tasks: 1, lines: 1, differences: manager ? 1 : null, first_accuracy: '0', accuracy: '0', new: 0 },
        coverage: manager ? { rate: '100', full: 1, partial: 0, missed: 0, skus: 1, units: { 件: { total: '8', covered: '8', rate: '100' } } } : null,
        units: { 件: manager ? { actual: '7', book: '8', gain: 0, gain_rate: 0, loss: 1, loss_rate: '12.50', net: '-1', gross: 1 } : { actual: '7' } },
      })
    })
    await page.getByText('已过账', { exact: true }).click()
    await expect(page.getByText(head.task_no, { exact: true })).toBeVisible()
    expect(queries[0].start).toMatch(/^\d{4}-\d{2}-\d{2}$/)
    expect((Date.parse(queries[0].end) - Date.parse(queries[0].start)) / 86400000).toBe(29)
    await page.locator('.history uni-input input').fill('PD-006')
    await page.getByText('查询', { exact: true }).click()
    await expect.poll(() => queries.at(-1).q).toBe('PD-006')
    if (manager) {
      await expect(page.getByText(/商品种类盘点率 100.00%/)).toBeVisible()
      await page.getByText(/盘亏 1（12.50%）/).click()
      await expect(page.getByText('盘亏明细 · 件', { exact: true })).toBeVisible()
      await page.getByText(head.task_no, { exact: true }).click()
    } else {
      await expect(page.getByText('期初库存覆盖')).toHaveCount(0)
      await expect(page.getByText(/已盘账面/)).toHaveCount(0)
      await page.getByText('查看整单').click()
    }
    await expect(page.getByText(/过账时间未知 · PD-006 → PD-007/)).toBeVisible()
    await expect(page.getByText('实盘 7 件', { exact: true })).toBeVisible()
    await expect(page.getByText('账面 8 · 差异 -1')).toHaveCount(manager ? 1 : 0)
    await expect(page.getByText('沿用第 1 轮', { exact: true })).toHaveCount(manager ? 1 : 0)
    await page.getByText('返回记录').click()
    await expect(page.getByText(manager ? '盘亏明细 · 件' : '已过账记录', { exact: true })).toBeVisible()
    expect(queries.at(-1).q).toBe('PD-006')
    await page.getByText('时间待核', { exact: true }).click()
    await expect(page.getByText('过账时间冲突，待核对', { exact: true })).toBeVisible()
    expect(queries.at(-1)).toMatchObject({ time_status: 'unresolved', q: 'PD-006' })
    expect(queries.at(-1).start).toBeUndefined()
    expect(queries.at(-1).end).toBeUndefined()
    await page.locator('.history uni-input input').fill('PD-007')
    await page.getByText('查询', { exact: true }).click()
    await expect.poll(() => queries.at(-1).q).toBe('PD-007')
    expect(queries.at(-1).time_status).toBe('unresolved')
    await expect(page.getByText('过账时间冲突，待核对', { exact: true })).toBeVisible()
    await expect(page.getByText('登录成功', { exact: true })).toBeHidden()
    await page.screenshot({ path: testInfo.outputPath('history-conflict.png') })
    await page.getByText('不限日期', { exact: true }).click()
    await expect(page.getByText('过账时间未知', { exact: true })).toBeVisible()
    expect(queries.at(-1).time_status).toBeUndefined()
    await healthy(page, state, testInfo)
  })
}
