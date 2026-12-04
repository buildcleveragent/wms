import { expect, test } from '@playwright/test'

test('H5 application renders without a framework error overlay', async ({ page }) => {
  const errors = []
  page.on('console', (message) => {
    if (message.type() === 'error') errors.push(message.text())
  })
  await page.goto('/')
  await expect(page).toHaveURL(/127\.0\.0\.1:5173/)
  await expect(page.locator('body')).not.toBeEmpty()
  await expect(page.locator('vite-error-overlay')).toHaveCount(0)
  expect(errors.filter((message) => /SyntaxError|ReferenceError/.test(message))).toEqual([])
  await page.screenshot({ path: '/tmp/wmspda-h5-smoke.png', fullPage: false })
})

test('no-order receiving loads and selects an explicitly authorized owner', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  const errors = []
  let ownerRequestCount = 0
  page.on('console', (message) => {
    if (message.type() === 'error') errors.push(message.text())
  })
  page.on('pageerror', (error) => errors.push(error.message))
  await page.route('**/api/catalog/owners?**', async (route) => {
    ownerRequestCount += 1
    await route.fulfill({
      json: {
        count: 1,
        next: null,
        previous: null,
        results: [{ id: 7, code: 'OWNER7', name: '测试授权货主' }],
      },
    })
  })
  await page.route('**/api/catalog/receive_products?**', (route) =>
    route.fulfill({ json: { count: 0, next: null, previous: null, results: [] } }),
  )

  await page.goto('/#/pages/inbound/createwithoutorder/selectowner')

  await expect(page).toHaveURL(/pages\/inbound\/createwithoutorder\/selectowner/)
  await expect(page.getByTestId('owner-row')).toContainText('测试授权货主')
  expect(ownerRequestCount).toBe(1)
  expect(errors).toEqual([])
  await page.screenshot({ path: '/tmp/wmspda-selectowner-list.png', fullPage: true })

  await page.getByTestId('owner-row').click()
  await expect(page).toHaveURL(/pages\/products\/search/)
  expect(errors).toEqual([])
  await page.screenshot({ path: '/tmp/wmspda-selectowner-fixed.png', fullPage: true })
})
