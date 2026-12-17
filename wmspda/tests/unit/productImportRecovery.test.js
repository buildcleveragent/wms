import { describe, expect, it, vi } from 'vitest'
import { beginImport, finishImport, pendingImport, productImportScope } from '@/utils/productImportRecovery'

function testStorage() {
  const records = new Map()
  return {
    getStorageSync: key => records.get(key) ?? '',
    getStorageInfoSync: () => ({ keys: Array.from(records.keys()) }),
    setStorageSync: (key, value) => records.set(key, value),
    removeStorageSync: key => records.delete(key),
  }
}

describe('recovering an Excel delivery', () => {
  const scope = productImportScope('test', 7)

  it('keeps the original key until confirmed and never clears a newer delivery', () => {
    const storage = testStorage()
    const makeKey = vi.fn().mockReturnValueOnce('request-a').mockReturnValueOnce('request-b')
    const first = beginImport(scope, 1, makeKey, { storage })
    expect(pendingImport(scope, storage)).toEqual({ warehouseId: 1, requestId: 'request-a', autoBatch: true })
    expect(beginImport(scope, 1, makeKey, { storage })).toEqual(first)
    expect(() => beginImport(scope, 2, makeKey, { storage })).toThrow('原仓库')
    expect(makeKey).toHaveBeenCalledTimes(1)
    finishImport(scope, { ...first, warehouseId: 2 }, storage)
    expect(pendingImport(scope, storage)).toEqual(first)
    finishImport(scope, first, storage)
    const next = beginImport(scope, 1, makeKey, { storage, autoBatch: false })
    finishImport(scope, first, storage)
    expect(pendingImport(scope, storage)).toEqual(next)
    expect(next.requestId).toBe('request-b')
    expect(pendingImport(scope, storage).autoBatch).toBe(false)
  })

  it('scopes pending receipts to server and operator', () => {
    const storage = testStorage()
    beginImport(scope, 1, () => 'request-a', { storage })
    expect(pendingImport(productImportScope('test', 8), storage)).toBeNull()
    expect(pendingImport(productImportScope('another', 7), storage)).toBeNull()
    expect(() => beginImport('', 1, () => 'request-b', { storage })).toThrow('操作员')
  })

  it('stops before submitting if storage is broken or its contents are not usable', () => {
    const storage = testStorage()
    expect(() => beginImport(scope, 1, () => 'a', { storage: { ...storage, setStorageSync() {} } })).toThrow('未提交')
    storage.setStorageSync(scope, { warehouseId: 1 })
    expect(() => beginImport(scope, 1, () => 'a', { storage })).toThrow('不完整')
    storage.setStorageSync(scope, '')
    expect(() => pendingImport(scope, storage)).toThrow('不完整')
  })
})
