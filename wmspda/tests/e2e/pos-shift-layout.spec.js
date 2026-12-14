import { expect, test } from './helpers/browser-test.js'

const summary = {
  net_amount: '1234.56', received_amount: '1200.00', credit_amount: '34.56',
  repayment_amount: '9.90', completed_count: 23, return_count: 2, voided_count: 1,
  return_amount: '20.00', expected_cash_amount: '509.90',
  payments: [
    { method: 'WECHAT', method_label: '微信支付', expected_amount: '480.00', refund_amount: '20.00' },
    { method: 'ALIPAY', method_label: '支付宝', expected_amount: '220.00', refund_amount: '0.00' },
  ],
}

async function checkLayout(section) {
  const result = await section.evaluate(root => {
    const metrics = root.querySelector('.shift-numbers')
    const controls = [...root.querySelectorAll('.shift-close-panel uni-input, .shift-close-panel uni-button')]
      .map(el => el.getBoundingClientRect())
    const intersects = (a, b) => a.right > b.left && b.right > a.left && a.bottom > b.top && b.bottom > a.top
    const walker = document.createTreeWalker(root.querySelector('.shift-card'), NodeFilter.SHOW_TEXT)
    const problems = []
    let node
    while ((node = walker.nextNode())) {
      if (!node.textContent.trim() || node.parentElement.closest('uni-input, uni-button')) continue
      const range = document.createRange()
      range.selectNodeContents(node)
      for (const rect of range.getClientRects()) {
        if (rect.left < -1 || rect.right > innerWidth + 1 || controls.some(c => intersects(rect, c))) {
          problems.push(node.textContent)
        }
      }
    }
    return {
      problems, containerWidth: metrics.clientWidth,
      overflow: root.scrollWidth - root.clientWidth,
      controls: controls.every(rect => rect.left >= 0 && rect.right <= innerWidth && rect.width > 40),
    }
  })
  expect(result.problems).toEqual([])
  expect(result.containerWidth).toBeGreaterThan(200)
  expect(result.overflow).toBeLessThanOrEqual(1)
  expect(result.controls).toBe(true)
}

for (const width of [360, 390, 768, 1280]) {
  test('班次金额可读、实点与交班控件互不遮挡 ' + width, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 844 })
    const shift = {
      id: 6, shift_no: 'BC-20261213-006', cashier_username: '收银员甲', cashier_id: 37,
      warehouse_id: 1, opened_at: '2026-12-13T08:00:00', status: 'OPEN', summary: {},
    }
    const closes = []
    await page.addInitScript(() => localStorage.setItem('access', 'test-only'))
    await page.route('**/api/**', async route => {
      const path = new URL(route.request().url()).pathname
      if (!path.startsWith('/api/')) return route.continue()
      if (path === '/api/auth/profile/') {
        return route.fulfill({ json: { user: { id: 37, warehouse_id: 1 }, perms: ['pos.add_possale'], capabilities: {} } })
      }
      if (path === '/api/pos/shifts/current/') return route.fulfill({ json: { shift } })
      if (path === '/api/pos/shifts/6/close/') closes.push(route.request().postDataJSON())
      return route.fulfill({ json: { count: 0, results: [], items: [] } })
    })
    await page.goto('/#/pages/pos/index')
    const section = page.locator('.shift-section')
    await expect(section).toContainText(shift.shift_no)
    await expect(section.locator('.shift-cash-input input')).toBeVisible()
    await checkLayout(section)
    shift.summary = summary
    await section.getByText('刷新', { exact: true }).click()
    await expect(section.locator('.shift-numbers')).toContainText('509.90')
    await expect(section.locator('.shift-payment-row')).toHaveCount(2)
    await checkLayout(section)
    const cash = section.locator('.shift-cash-input input')
    const wechat = section.locator('.shift-payment-input input').first()
    await expect(cash).toHaveValue('509.90')
    await expect(wechat).toHaveValue('480.00')
    for (const [input, amount] of [[cash, '508.90'], [wechat, '477.00']]) {
      await input.click()
      await input.press('ControlOrMeta+a')
      await input.press('Backspace')
      await expect(input).toHaveValue('')
      await input.pressSequentially(amount)
      await expect(input).toHaveValue(amount)
    }
    await expect(section.locator('.shift-payment-diff').first()).toContainText('-3.00')
    await checkLayout(section)
    await section.screenshot({ path: testInfo.outputPath('shift-' + width + '.png') })
    await section.getByText('交班', { exact: true }).click()
    await expect(page.locator('.uni-modal')).toContainText('509.90')
    await page.locator('.uni-modal__btn_primary').click()
    await expect(section.getByText('开班', { exact: true })).toBeVisible()
    expect(closes).toEqual([expect.objectContaining({
      actual_cash_amount: '508.90',
      payments: [
        { method: 'WECHAT', actual_amount: '477.00' },
        { method: 'ALIPAY', actual_amount: '220.00' },
      ],
    })])
  })
}
