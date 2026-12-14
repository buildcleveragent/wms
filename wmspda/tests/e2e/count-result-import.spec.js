import { test, expect } from '@playwright/test'
import { confirm, countLine, healthy, openCount, openDetail } from './helpers/count-acceptance'

const mimeType = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'

async function selectWorkbook(page, revision) {
  const trigger = page.getByText('导入实盘数', { exact: true })
  // uni-button is a custom element. Wait for the previous edit or upload to unlock it.
  await expect(trigger).not.toHaveAttribute('disabled')
  const chooser = page.waitForEvent('filechooser')
  await trigger.click()
  await (await chooser).setFiles({ name: 'counts.xlsx', mimeType, buffer: Buffer.from(revision) })
}

for (const width of [390, 1280]) {
  test(`实盘表冲突后重传、扫码补盘并提交 · ${width}px`, async ({ page }, info) => {
    await page.setViewportSize({ width, height: 844 })
    const state = await openCount(page, {
      manager: false, task: { can_record: true, has_active_assignment: true },
      lines: [countLine(), countLine({ id: 12, location_code: 'A-02' }),
        countLine({ id: 13, location_code: 'A-03', unit_barcode: '6900000000013' })],
    })
    let previews = 0, confirmations = 0
    await page.route('**/1/result-template/', route => route.fulfill({ contentType: mimeType, body: 'template' }))
    await page.route('**/1/result-preview/', route => {
      const body = route.request().postData()
      expect(body).toContain('filename="counts.xlsx"')
      expect(body).toContain(previews ? 'corrected-counts' : 'first-counts')
      previews++
      return route.fulfill({ json: { pending: previews === 1 ? 2 : 1, same: 0, blank: previews === 1 ? 1 : 2,
        errors: [], preview_token: 'preview-' + previews } })
    })
    await page.route('**/1/result-confirm/', route => {
      confirmations++
      expect(route.request().postData()).toContain('preview-' + previews)
      if (confirmations === 1) {
        state.task.status = 'IN_PROGRESS'
        Object.assign(state.lines[1], { qty_counted: '4', count_status: 'COUNTED' })
        return route.fulfill({ status: 409, json: { pending: 1, same: 0, blank: 1,
          errors: [{ row: 3, message: '与已保存的实盘数不同' }] } })
      }
      Object.assign(state.lines[0], { qty_counted: '0', count_status: 'COUNTED' })
      return route.fulfill({ json: { imported: 1, pending: 1, same: 0, blank: 2, errors: [] } })
    })
    await openDetail(page)
    const download = page.waitForEvent('download')
    await page.getByText('下载实盘表', { exact: true }).click()
    expect((await download).suggestedFilename()).toMatch(/\.xlsx$/)
    const firstInput = page.locator('.count-line-11 .entry input')
    await firstInput.fill('2')
    await expect(page.getByText('导入实盘数', { exact: true })).toHaveAttribute('disabled')
    await firstInput.fill('')

    await selectWorkbook(page, 'first-counts')
    await page.getByText('确认导入 2 行', { exact: true }).click()
    await expect(page.getByText(/第 3 行.*与已保存的实盘数不同/)).toBeVisible()
    await expect(page.getByText(/^确认导入/)).toHaveCount(0)
    await selectWorkbook(page, 'corrected-counts')
    await page.getByText('确认导入 1 行', { exact: true }).click()
    await expect(page.locator('.count-line-11 .result')).toHaveText('已盘：0')
    await expect(page.locator('.count-line-12 .result')).toHaveText('已盘：4')
    await expect(page.getByText('完成并提交', { exact: true })).toHaveAttribute('disabled')
    await healthy(page, state, info)
    const scan = page.locator('.scan input')
    await scan.fill('6900000000013')
    await scan.press('Enter')
    await page.locator('.count-line-13 .entry input').fill('7')
    await page.locator('.count-line-13').getByText('保存', { exact: true }).click()
    expect(state.writes.some(write => write.action === 'submit')).toBe(false)
    await page.getByText('完成并提交', { exact: true }).click()
    await confirm(page)
    await expect(page).toHaveURL(/submitted=AUTO_POSTED_NO_DIFF/)
    expect(state.records[0]).toMatchObject({ line_id: 13, qty_counted: '7', barcode: '6900000000013' })
    expect(confirmations).toBe(2)
  })
}
