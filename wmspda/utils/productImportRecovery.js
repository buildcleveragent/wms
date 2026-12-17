// The H5 compiler imports individual uni methods only for direct calls.
const deviceStorage = {
  getStorageSync: key => uni.getStorageSync(key),
  getStorageInfoSync: () => uni.getStorageInfoSync(),
  setStorageSync: (key, value) => uni.setStorageSync(key, value),
  removeStorageSync: key => uni.removeStorageSync(key),
}

// Store the operation identity only. Files, customer data and tokens stay out of storage.
export function productImportScope(server, userId) {
  if (!server || !userId) return ''
  return `wmspda:product-import:v1:${encodeURIComponent(server)}:${userId}`
}

export function pendingImport(scope, storage = deviceStorage) {
  if (!scope) throw new Error('无法确认当前操作员，请重新登录后核实收货结果。')
  const value = storage.getStorageSync(scope)
  if (!value && !storage.getStorageInfoSync().keys.includes(scope)) return null
  if (!Number.isSafeInteger(value?.warehouseId) || value.warehouseId <= 0 ||
      typeof value.requestId !== 'string' || !/^[a-zA-Z0-9._:-]{1,64}$/.test(value.requestId)) {
    throw new Error('本机收货批次记录不完整，请先核实原收货单。')
  }
  return value
}

export function beginImport(scope, warehouseId, makeKey, { autoBatch = true, storage = deviceStorage } = {}) {
  const prior = pendingImport(scope, storage)
  if (prior) {
    if (prior.warehouseId !== warehouseId) throw new Error('请先核实原仓库的收货结果。')
    return prior
  }
  const batch = { warehouseId, requestId: makeKey(), autoBatch }
  storage.setStorageSync(scope, batch)
  const saved = pendingImport(scope, storage)
  if (saved?.requestId !== batch.requestId || saved?.warehouseId !== warehouseId ||
      saved?.autoBatch !== autoBatch) {
    throw new Error('无法保存批次号，未提交收货。请检查本机存储。')
  }
  return batch
}

export function finishImport(scope, batch, storage = deviceStorage) {
  const pending = pendingImport(scope, storage)
  if (pending?.requestId === batch.requestId && pending?.warehouseId === batch.warehouseId) {
    storage.removeStorageSync(scope)
  }
}
