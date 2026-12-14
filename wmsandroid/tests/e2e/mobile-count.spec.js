import { expect, test } from '@playwright/test'
import { expectMobileHealthy, installLoggedInMocks } from './mobile-fixtures'

test('无批次商品按效期选行，改扫其他商品清除旧候选', async ({ page }, testInfo) => {
  const task = {
    id: 21, task_no: 'PD-QA-021', status: 'IN_PROGRESS', can_record: true, blind: true,
    owner_name: '华东食品', warehouse_name: '一号仓',
  }
  const line = {
    product_code: 'ITEM', product_display_name: '原味牛奶', lot_no: '', location_code: 'A-01',
    count_status: 'NOT_COUNTED', qty_counted: '0',
  }
  const records = []
  const errors = await installLoggedInMocks(page, {
    '/api/pda/count-tasks/21/': route => route.fulfill({ json: task }),
    '/api/pda/count-tasks/21/lines/': route => route.fulfill({ json: [
      { ...line, id: 31, exp_date: '2030-01-02' },
      { ...line, id: 32, exp_date: '2030-02-01' },
      { ...line, id: 33, product_code: 'NEXT', product_display_name: '低脂牛奶' },
    ] }),
    '/api/pda/count-tasks/21/record/': route => {
      const body = route.request().postDataJSON()
      records.push(body)
      return route.fulfill({ json: body })
    },
  })
  await page.goto('/#/pages/inventory/stocktake/detail?task_id=21')
  const scan = page.locator('.scan input')
  await scan.fill('item')
  await scan.press('Enter')
  const choices = page.locator('.count-candidate')
  await expect(choices).toHaveCount(2)
  await expect(choices.nth(1)).toContainText('2030-02-01')
  await expect(scan).toHaveValue('ITEM')
  expect((await scan.boundingBox()).height).toBeGreaterThanOrEqual(16)
  expect((await page.locator('.scan-trigger').boundingBox()).height).toBeGreaterThanOrEqual(44)
  await expectMobileHealthy(page)
  await page.screenshot({ path: testInfo.outputPath('count-by-expiry.png') })
  await scan.fill('next')
  await scan.press('Enter')
  await expect(choices).toHaveCount(0)
  await expect(page.getByText('已定位 低脂牛奶', { exact: true })).toBeVisible()
  expect(records).toEqual([])
  const next = page.locator('.count-line-33')
  await next.locator('.entry input').fill('2')
  await next.getByText('保存', { exact: true }).tap()
  await expect(next.locator('.result')).toHaveText('已盘：2')
  expect(records).toEqual([expect.objectContaining({ line_id: 33, barcode: 'NEXT' })])
  expect(errors).toEqual([])
})

test('待审核的旧响应不能覆盖当前盘点任务', async ({ page }, testInfo) => {
  const work = {
    id: 21, task_no: 'PD-20261213-021', status: 'RELEASED',
    owner_name: '华东食品', warehouse_name: '一号仓', round_no: 1, blind: true,
  }
  const review = {
    ...work, id: 22, task_no: 'PD-20261213-022', status: 'COMPLETED', review_status: 'PENDING',
  }
  let releaseReview
  const delayed = new Promise(resolve => { releaseReview = resolve })
  let waitForReview = true
  let workLoads = 0
  const errors = await installLoggedInMocks(page, {
    '/api/pda/count-tasks/': async (route, url) => {
      if (url.searchParams.get('status') === 'COMPLETED') {
        if (waitForReview) await delayed
        return route.fulfill({ json: { results: [review] } })
      }
      workLoads++
      await route.fulfill({ json: { results: [work, review] } })
    },
  })
  await page.goto('/#/pages/inventory/stocktake/index')
  await expect(page.locator('.task-no')).toHaveText(work.task_no)
  const oldRequest = page.waitForRequest(/count-tasks\/\?status=COMPLETED/)
  await page.locator('.tab').nth(1).tap()
  const request = await oldRequest
  await page.locator('.tab').first().tap()
  await expect.poll(() => workLoads).toBe(2)
  await expect(page.locator('.task-no')).toHaveText(work.task_no)
  waitForReview = false
  releaseReview()
  await (await request.response()).finished()
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
  await expect(page.locator('.tab.active')).toHaveText('盘点任务')
  await expect(page.locator('.task-no')).toHaveText(work.task_no)
  await expect(page.getByText('暂无盘点任务')).toHaveCount(0)
  await expectMobileHealthy(page)
  await page.screenshot({ path: testInfo.outputPath('work-after-late-response.png') })
  await page.locator('.tab').nth(1).tap()
  await expect(page.locator('.task-no')).toHaveText(review.task_no)
  await expectMobileHealthy(page)
  expect(errors).toEqual([])
})
