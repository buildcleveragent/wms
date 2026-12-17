import { expect, test } from '@playwright/test'

for (const width of [390, 1280]) {
  test(`Excel receipt can be recovered after reload at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 844 })
    const errors = []
    const requests = []
    const modes = []
    const lookups = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('console', message => {
      if (['error', 'warning'].includes(message.type())) errors.push(message.text())
    })
    const result = requestId => ({
      total_rows: 1, created_count: 1, error_count: 0, idempotent: true, request_id: requestId,
      receipts: [{ task_id: 12, task_no: 'RK-012', owner_code: 'OWNER', warehouse_code: 'WH', item_count: 1 }],
    })
    await page.route('**/api/**', route => {
      const req = route.request()
      const { pathname, searchParams } = new URL(req.url())
      if (!pathname.startsWith('/api/')) return route.continue()
      if (pathname.endsWith('/token/')) return route.fulfill({ json: { access: 'test', refresh: 'refresh' } })
      if (pathname.endsWith('/profile/')) return route.fulfill({ json: {
        user: { id: 3, username: 'import-user' }, perms: [],
        capabilities: { can_import_products: true, can_receive_product_import: true },
      } })
      if (pathname.endsWith('/home-todos/')) return route.fulfill({ json: { items: [] } })
      if (pathname.endsWith('/import-warehouses/')) return route.fulfill({ json: { results: [
        { id: 1, code: 'WH', name: '测试仓库', receipt_ready: true, default_receive_location: { code: 'REC' } },
      ] } })
      if (pathname.endsWith('/import-excel/')) {
        if (req.method() === 'GET') {
          lookups.push({ warehouse: searchParams.get('warehouse_id'), id: searchParams.get('request_id') })
          return route.fulfill({ json: result(lookups.at(-1).id) })
        }
        const id = req.postData().match(/name="request_id"\r?\n\r?\n([^\r\n]+)/)?.[1]
        const mode = req.postData().match(/name="auto_batch"\r?\n\r?\n([01])/)?.[1]
        modes.push(mode)
        requests.push(id)
        // The upload committed, then the response was truncated.
        if (requests.length === 1 || id === 'LOST-003') {
          return route.fulfill({ status: 200, body: '{"created_' })
        }
        if (id !== requests[0] && mode === '1') return route.fulfill({ json: {
          ...result(requests[0]), matched_by_content: true, submitted_request_id: id,
        } })
        return route.fulfill({ json: result(id) })
      }
      errors.push(pathname)
      return route.fulfill({ status: 404 })
    })
    await page.goto('/')
    await page.locator('uni-input input').nth(0).fill('import-user')
    await page.locator('uni-input input').nth(1).fill('test-password')
    await page.locator('uni-button').filter({ hasText: '登录' }).click()
    await page.locator('[data-action="product-import"]').click()
    await expect(page).toHaveURL(/pages\/products\/import/)
    await expect(page).toHaveTitle('商品批量导入')
    await page.locator('.warehouse-trigger').click()
    await page.locator('.warehouse-option').filter({ hasText: '测试仓库' }).click()
    const upload = async () => {
      const choosing = page.waitForEvent('filechooser')
      await page.getByText('选择 Excel', { exact: true }).click()
      await (await choosing).setFiles({
        name: 'arrival.xlsx', mimeType: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        buffer: Buffer.from('test receipt'),
      })
      await page.getByText('上传并导入商品', { exact: true }).click()
    }
    await upload()
    const pending = page.getByTestId('pending-receipt')
    await expect(pending).toBeVisible()
    await expect(page.getByText('收货结果待确认，请先查询原单', { exact: true })).toBeVisible()
    expect(requests[0]).toMatch(/^[a-f0-9-]{36}$/)
    await page.reload()
    await expect(pending).toContainText(requests[0])
    await expect(pending).toContainText('测试仓库')
    await expect(page.locator('.warehouse-trigger')).toContainText('测试仓库')
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
    await page.screenshot({ path: testInfo.outputPath('pending.png') })
    if (width === 390) {
      await page.getByText('查询收货结果', { exact: true }).click()
    } else {
      await upload()
    }
    const receipt = page.getByTestId('product-import-result')
    await expect(receipt).toContainText('本次未重复入库')
    await expect(receipt).toContainText('RK-012')
    await expect(pending).toHaveCount(0)
    expect(lookups).toEqual(width === 390 ? [{ warehouse: '1', id: requests[0] }] : [])
    expect(requests).toEqual(width === 390 ? [requests[0]] : [requests[0], requests[0]])
    await expect(page.locator('vite-error-overlay')).toHaveCount(0)
    await receipt.scrollIntoViewIfNeeded()
    await page.screenshot({ path: testInfo.outputPath('recovered.png') })
    await page.reload()
    await expect(page.locator('.warehouse-trigger')).toBeVisible()
    await expect(pending).toHaveCount(0)
    await page.locator('.warehouse-trigger').click()
    await page.locator('.warehouse-option').filter({ hasText: '测试仓库' }).click()
    const key = page.locator('.batch-input input')
    await key.fill(requests[0])
    await page.getByText('按批次号查询原收货单', { exact: true }).click()
    await expect(receipt).toContainText('RK-012')
    expect(lookups.at(-1)).toEqual({ warehouse: '1', id: requests[0] })
    await upload()
    await expect(receipt).toContainText('发现同仓相同内容')
    await expect(receipt).toContainText(requests[0])
    expect(requests.at(-1)).not.toBe(requests[0])
    expect(modes.every(mode => mode === '1')).toBe(true)
    await key.fill('DELIVERY-002')
    await upload()
    await expect(receipt).toContainText('DELIVERY-002')
    expect(requests.at(-1)).toBe('DELIVERY-002')
    expect(modes.at(-1)).toBe('0')
    await key.fill('LOST-003')
    await upload()
    await expect(pending).toContainText('LOST-003')
    const newBatch = page.getByText('已核对，另开新批次', { exact: true })
    await newBatch.click()
    await page.locator('.uni-modal__btn_default').click()
    await expect(pending).toContainText('LOST-003')
    await newBatch.click()
    await page.locator('.uni-modal__btn_primary').click()
    await expect(pending).toHaveCount(0)
    await expect(key).toHaveValue(/^[a-f0-9-]{36}$/)
    const confirmed = await key.inputValue()
    await upload()
    await expect(receipt).toContainText(confirmed)
    expect(requests.at(-1)).toBe(confirmed)
    expect(modes.at(-1)).toBe('0')
    expect(errors).toEqual([])
  })
}
