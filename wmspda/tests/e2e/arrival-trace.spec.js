import { expect, test } from './helpers/browser-test.js'

test('a strict owner can receive unbatched stock with real production and expiry dates', async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 740 })
  await page.addInitScript(() => localStorage.setItem('access', 'fixture-access'))
  await page.route('**/api/auth/profile/', route => route.fulfill({ json: {
    user: { id: 7, username: 'operator' }, roles: ['warehouse_operator'], perms: [],
    capabilities: {}, warehouse: { id: 1 },
  } }))
  const line = {
    id: 11, product_name: '常温牛奶', product_code: 'MILK', unit: '箱', base_qty: '2',
    qty_ok: '0', qty_reject: '0', qty_damage: '0', pending_qty: '2',
  }
  const row = {
    id: 91, order_line_id: 11, product_name: '常温牛奶', unit: '箱', location_id: 5,
    location_name: 'A01', qty_ok: '2', qty_damage: '0', qty_reject: '0', lot_no: '',
    mfg_date: '', exp_date: '', photos: [],
  }
  const data = {
    id: 4, order_no: 'RCV-4', version: 2, status_label: '验收中', require_batch_traceability: true,
    supplier_name: '供货方', warehouse_name: '一号仓', allowed_actions: [], lines: [line],
    locations: [{ id: 5, code: 'A01' }], events: [],
    batches: [{
      id: 6, version: 3, number: 'B006', stage: 'DRAFT', allowed_actions: ['batch-edit'],
      lines: [row], reason: '', putaway_lines: [],
    }],
  }
  const calls = []
  await page.route('**/api/inbound/orders/4/progress/', route => route.fulfill({ json: data }))
  await page.route('**/api/inbound/orders/4/batches/6/actions/batch-edit/', route => {
    const body = route.request().postDataJSON()
    calls.push(body)
    Object.assign(row, body.lines[0])
    return route.fulfill({ json: data })
  })
  await page.goto('/#/pages/inbound/arrivals?id=4')
  await page.getByText('填写／修改本批验收').click()
  await expect(page.getByText(/缺少批次号可收货，补录后才能销售/)).toBeVisible()
  await page.locator('uni-label').filter({ hasText: '生产日期' }).locator('input').fill('2026-12-01')
  await page.locator('uni-label').filter({ hasText: '到期日期' }).locator('input').fill('2027-05-31')
  await page.getByText('保存本批草稿').click()
  await expect(page.getByText(/生产 2026-12-01 · 到期 2027-05-31/)).toBeVisible()
  expect(calls).toHaveLength(1)
  expect(calls[0].lines[0]).toMatchObject({
    lot_no: '', mfg_date: '2026-12-01', exp_date: '2027-05-31', qty_ok: '2',
  })
})
