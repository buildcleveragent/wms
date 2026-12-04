import { expect, it, vi } from 'vitest'
import { chooseAndroidExcelFile } from '@/utils/filePicker'

function device({ size = 27, name = '订单.xlsx', readable = true } = {}) {
  const target = { getAbsolutePath: () => '/cache/temp.xlsx', delete: vi.fn() }
  const cursor = { moveToFirst: () => true, getColumnIndex: () => 0, getString: () => name, close: vi.fn() }
  const input = { read: vi.fn().mockReturnValueOnce(size).mockReturnValue(-1), close: vi.fn() }
  const output = { write: vi.fn(), flush: vi.fn(), close: vi.fn() }
  const resolver = { query: () => cursor, openInputStream: () => readable ? input : null }
  const before = vi.fn()
  const activity = {
    getContentResolver: () => resolver, getCacheDir: () => '/cache',
    startActivityForResult: vi.fn(), onActivityResult: before,
  }
  class Intent {
    constructor(action) { this.action = action }
    addCategory() {}
    addFlags() {}
    setType(type) { this.type = type }
  }
  const classes = {
    'android.content.Intent': Intent, 'java.io.File': { createTempFile: () => target },
    'java.io.FileOutputStream': class { constructor() { return output } },
  }
  vi.stubGlobal('plus', { android: {
    runtimeMainActivity: () => activity, importClass: name => classes[name],
    newObject: () => [], invoke: (obj, method, ...args) => obj[method](...args),
  } })
  const finish = (code = -1) => activity.onActivityResult(
    activity.startActivityForResult.mock.calls[0][1], code, { getData: () => 'content://documents/1' },
  )
  return { activity, before, finish, output, input, target }
}

it('使用系统文档选择器并在上传后释放本次缓存', async () => {
  const d = device()
  const pending = chooseAndroidExcelFile()
  expect(d.activity.startActivityForResult.mock.calls[0][0].action).toBe('android.intent.action.OPEN_DOCUMENT')
  d.finish()
  const file = await pending
  expect(file).toMatchObject({ name: '订单.xlsx', path: '/cache/temp.xlsx', size: 27 })
  expect(d.input.close).toHaveBeenCalledOnce()
  expect(d.output.close).toHaveBeenCalledOnce()
  expect(d.target.delete).not.toHaveBeenCalled()
  file.cleanup()
  expect(d.target.delete).toHaveBeenCalledOnce()
})
it('区分系统取消、无读取权限和无效文件，并恢复原回调', async () => {
  const canceled = device()
  const choice = chooseAndroidExcelFile()
  canceled.activity.onActivityResult(12, 0, null)
  expect(canceled.before).toHaveBeenCalledWith(12, 0, null)
  canceled.finish(0)
  await expect(choice).resolves.toBeNull()
  expect(canceled.activity.onActivityResult).toBe(canceled.before)
  for (const [options, reason] of [[{ readable: false }, '无法读取'], [{ name: '订单.xls' }, '.xlsx'],
    [{ size: 5 * 1024 * 1024 + 1 }, '5 MB']]) {
    const d = device(options)
    const selected = chooseAndroidExcelFile()
    d.finish()
    await expect(selected).rejects.toThrow(reason)
    if (options.readable !== false) expect(d.target.delete).toHaveBeenCalledOnce()
    if (options.size) expect(d.output.write).not.toHaveBeenCalled()
  }
})
