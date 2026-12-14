import { expect, test } from '@playwright/test'
import { expectMobileHealthy, installLoggedInMocks } from './mobile-fixtures'

test('a production date alone does not require an expiry or a lot on mobile', async ({ page }, testInfo) => {
  const created = []
  const received = []
  const barcode = '6921168509256'
  const errors = await installLoggedInMocks(page, {
    '/api/catalog/owners': route => route.fulfill({ json: {
      count: 1, next: null, results: [{ id: 8, name: '测试甲货主', code: 'O8' }],
    } }),
    '/api/inbound/gs1-products/lookup/': route => route.fulfill({ json: {
      source: 'gs1', candidate: { lookup_id: 'test', barcode, found: true, name: '测试饮用水' },
    } }),
    '/api/inbound/gs1-products/options/': route => route.fulfill({ json: {
      categories: [{ id: 1, label: '饮品' }], uoms: [{ id: 2, label: '瓶' }],
    } }),
    '/api/inbound/gs1-products/quick-create/': async route => {
      const payload = route.request().postDataJSON()
      created.push(payload)
      await route.fulfill({ status: 201, json: {
        created: true, product: {
          id: 101, name: '测试饮用水', gtin: barcode, base_unit_name: '瓶',
          unitOptions: [{ key: 'BASE', label: '瓶', multiplier: 1 }], selectedUnitIndex: 0,
        },
        cart_item: { product_id: 101, quantity: '1', mfg_date: payload.mfg_date },
      } })
    },
    '/api/inbound/receive_without_order/': async route => {
      received.push(route.request().postDataJSON())
      await route.fulfill({ status: 201, json: { task_id: 42, task_no: 'QA-IN-42' } })
    },
  })
  await page.goto('/#/pages/inbound/createwithoutorder/selectowner')
  await page.getByTestId('owner-row').click()
  await expect(page).toHaveURL(/pages\/products\/search/)
  await expect(page).toHaveTitle('商品录入')
  await page.getByTestId('product-search-input').locator('input').fill(barcode)
  await page.getByTestId('product-search-submit').click()
  await page.getByTestId('gs1-category-option').click()
  await page.getByTestId('gs1-uom-option').click()
  await page.getByTestId('gs1-mfg-date').tap()
  await page.locator('.uni-picker-toggle .uni-picker-action-confirm').tap()
  await page.getByTestId('gs1-exp-date').tap()
  await page.locator('.uni-picker-toggle .uni-picker-action-confirm').tap()
  await page.getByTestId('gs1-exp-date-clear').tap()
  await expect(page.getByTestId('gs1-exp-date').locator('.date-picker')).toHaveText('选择日期')
  const date = await page.getByTestId('gs1-mfg-date').locator('.date-picker').innerText()
  expect(date).toMatch(/^\d{4}-\d{2}-\d{2}$/)
  await expect(page.getByText('到期日期（选填）')).toBeVisible()
  await expectMobileHealthy(page)
  await page.screenshot({ path: testInfo.outputPath('optional-production.png') })
  await page.getByTestId('gs1-submit').tap()
  await expect(page.getByTestId('gs1-quick-create-modal')).toHaveCount(0)
  expect(created[0]).toMatchObject({
    expiry_control: false, batch_control: false, mfg_date: date, exp_date: null,
  })
  await page.locator('.footer .btn-outline').click()
  const fields = page.locator('.item-card .batch-grid input')
  await expect(fields.nth(1)).toHaveValue(date)
  await fields.nth(1).fill('')
  await page.getByText('确认收货', { exact: true }).click()
  await expect(page.getByText('收货已创建', { exact: true })).toBeVisible()
  expect(received[0].items).toEqual([{ product_id: 101, qty: 1 }])
  expect(errors).toEqual([])
})

test('receiving keeps touch controls usable and retries the same valid input after a network failure', async ({ page }, testInfo) => {
  const sent = []
  await installLoggedInMocks(page, {
    '/api/catalog/owners': route => route.fulfill({ json: {
      count: 1, next: null, results: [{ id: 8, name: '测试甲货主', code: 'O8' }],
    } }),
    '/api/catalog/receive_products': route => route.fulfill({ json: {
      count: 1, next: null, results: [{
        id: 101, name: '测试长名称商品——250 毫升十二盒一箱的常温纯牛奶',
        require_batch_traceability: true,
        sku: 'QA-SKU', gtin: 'QA-UNIT', base_unit_name: '盒', spec: '250ml×12',
        packaging: [], unitOptions: [{ key: 'BASE', label: '盒', multiplier: 1, package_id: null }],
        selectedUnitIndex: 0,
      }],
    } }),
    '/api/inbound/receive_without_order/': async route => {
      sent.push(route.request().postDataJSON())
      if (sent.length === 1) return route.abort('connectionreset')
      await route.fulfill({ status: 201, json: { task_id: 42, task_no: 'QA-IN-42' } })
    },
  })
  await page.goto('/#/pages/inbound/createwithoutorder/selectowner')
  await page.getByTestId('owner-row').click()
  await page.getByTestId('product-search-input').locator('input').fill('QA-SKU')
  await page.getByTestId('product-search-submit').click()
  await expect(page.locator('.product-name')).toContainText('测试长名称商品')
  const warning = page.locator('.lot-warning')
  await expect(warning).toContainText('未填批次号的库存不可销售')
  const lot = page.locator('.col-label-batch').first().locator('input')
  await lot.fill('LOT-1')
  await expect(warning).toHaveCount(0)
  await lot.fill('')
  await expect(warning).toBeVisible()
  const controls = page.locator('.bar .btn-outline, .row-actions .btnnew, .picker-button, .pkg-radio-row, .footer .btn-outline')
  await expect(controls).toHaveCount(8)
  for (const control of await controls.all()) {
    const box = await control.boundingBox()
    expect(box.height).toBeGreaterThanOrEqual(48)
    expect(box.width).toBeGreaterThanOrEqual(48)
  }
  await expectMobileHealthy(page)
  await page.screenshot({ path: testInfo.outputPath('receiving-touch-controls.png') })
  await lot.fill('ORIGINAL')
  await page.locator('.date-input-group input').first().fill('2026-02-01')
  await page.locator('.date-input-group input').last().fill('2030-02-01')
  await page.locator('.qty-input-sh input[type=number]').fill('2')
  await page.getByText('添加', { exact: true }).click()
  await page.locator('.footer .btn-outline').click()
  await expect(page.locator('.item-card')).toHaveCount(1)
  const cartWarning = page.locator('.item-card .lot-warning')
  const dates = page.locator('.item-card .batch-grid input')
  await expect(dates.nth(1)).toHaveValue('2026-02-01')
  await expect(dates.nth(2)).toHaveValue('2030-02-01')
  await dates.nth(1).fill('')
  await dates.nth(2).fill('')
  const cartLot = page.locator('.item-card .batch-grid input').first()
  await expect(cartLot).toHaveValue('ORIGINAL')
  await cartLot.fill('')
  await expect(cartWarning).toContainText('未填批次号可收货')
  await cartLot.fill('LOT-CART')
  await expect(cartWarning).toHaveCount(0)
  await cartLot.fill('')
  await expect(cartWarning).toBeVisible()
  await page.getByText('确认收货', { exact: true }).click()
  await expect.poll(() => sent.length).toBe(1)
  await expect(page.getByText('确认收货', { exact: true })).toBeVisible()
  await page.getByText('确认收货', { exact: true }).click()
  await expect(page.getByText('收货已创建', { exact: true })).toBeVisible()
  expect(sent).toHaveLength(2)
  expect(sent[1]).toEqual(sent[0])
  expect(sent[0].items).toEqual([{ product_id: 101, qty: 2 }])
})
