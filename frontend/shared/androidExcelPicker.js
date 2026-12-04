const XLSX_MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'

function androidDisplayName(resolver, uri) {
  let cursor = null
  try {
    cursor = plus.android.invoke(resolver, 'query', uri, null, null, null, null)
    if (!cursor || !plus.android.invoke(cursor, 'moveToFirst')) return ''
    const index = plus.android.invoke(cursor, 'getColumnIndex', '_display_name')
    return index >= 0 ? plus.android.invoke(cursor, 'getString', index) || '' : ''
  } catch (error) {
    return ''
  } finally {
    if (cursor) plus.android.invoke(cursor, 'close')
  }
}

function copyAndroidContentUri(activity, uri, fallbackName, cachePrefix, maxBytes) {
  const invoke = plus.android.invoke.bind(plus.android)
  const resolver = invoke(activity, 'getContentResolver')
  const File = plus.android.importClass('java.io.File')
  const FileOutputStream = plus.android.importClass('java.io.FileOutputStream')
  let input, output, target
  try {
    try {
      input = invoke(resolver, 'openInputStream', uri)
      if (!input) throw new Error('无法读取所选文件')
      const prefix = String(cachePrefix || 'excel-import').replace(/[^a-z0-9_-]/gi, '-').padEnd(3, '-')
      target = File.createTempFile(prefix + '-', '.xlsx', invoke(activity, 'getCacheDir'))
      output = new FileOutputStream(target)
      const buffer = plus.android.newObject('byte[]', 8192)
      let size = 0
      let count = invoke(input, 'read', buffer)
      while (count > 0) {
        size += count
        if (size > maxBytes) throw new Error(`Excel 文件不能超过 ${maxBytes / 1048576} MB`)
        invoke(output, 'write', buffer, 0, count)
        count = invoke(input, 'read', buffer)
      }
      invoke(output, 'flush')
      return {
        path: invoke(target, 'getAbsolutePath'), size,
        name: androidDisplayName(resolver, uri) || fallbackName,
        cleanup: () => invoke(target, 'delete'),
      }
    } finally {
      try {
        if (output) invoke(output, 'close')
      } finally {
        if (input) invoke(input, 'close')
      }
    }
  } catch (error) {
    if (target) invoke(target, 'delete')
    throw error
  }
}

let choosing = false

export function chooseWithAndroidDocument(fallbackName, cachePrefix, maxBytes = Infinity) {
  return new Promise((resolve, reject) => {
    if (typeof plus === 'undefined' || !plus.android) {
      reject(new Error('当前设备不支持系统文件选择'))
      return
    }
    if (choosing) {
      reject(new Error('请先完成当前文件选择'))
      return
    }
    choosing = true
    let activity = null
    let previousHandler = null
    try {
      activity = plus.android.runtimeMainActivity()
      previousHandler = activity.onActivityResult
      const Intent = plus.android.importClass('android.content.Intent')
      const intent = new Intent('android.intent.action.OPEN_DOCUMENT')
      intent.addCategory('android.intent.category.OPENABLE')
      intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
      intent.setType(XLSX_MIME)

      const requestCode = 43127
      activity.onActivityResult = (code, resultCode, data) => {
        if (code !== requestCode) {
          if (typeof previousHandler === 'function') previousHandler.call(activity, code, resultCode, data)
          return
        }
        choosing = false
        activity.onActivityResult = previousHandler
        if (resultCode !== -1 || !data) {
          reject(new Error('已取消选择文件'))
          return
        }
        try {
          const uri = plus.android.invoke(data, 'getData')
          resolve(copyAndroidContentUri(activity, uri, fallbackName, cachePrefix, maxBytes))
        } catch (error) {
          reject(error)
        }
      }
      activity.startActivityForResult(intent, requestCode)
    } catch (error) {
      choosing = false
      if (activity) activity.onActivityResult = previousHandler
      reject(error)
    }
  })
}
