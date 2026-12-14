// #ifdef APP-PLUS
import { chooseWithAndroidDocument } from '../../frontend/shared/androidExcelPicker'
// #endif


function normalizeChosenFile(path, file = {}, fallbackName = 'Excel导入.xlsx') {
  const name = file.name || (path || '').split('/').pop() || fallbackName
  return {
    path: path || file.path || '',
    name,
    size: Number(file.size || 0),
  }
}

function chooseWithUniFile(fallbackName) {
  return new Promise((resolve, reject) => {
    uni.chooseFile({
      count: 1,
      extension: ['.xlsx'],
      success: (res) => {
        const path = res?.tempFilePaths?.[0] || res?.tempFiles?.[0]?.path || ''
        if (!path) {
          reject(new Error('没有取得所选文件路径'))
          return
        }
        resolve(normalizeChosenFile(path, res?.tempFiles?.[0] || {}, fallbackName))
      },
      fail: reject,
    })
  })
}

function chooseWithWechat(fallbackName) {
  return new Promise((resolve, reject) => {
    uni.chooseMessageFile({
      count: 1,
      type: 'file',
      extension: ['xlsx'],
      success: (res) => {
        const file = res?.tempFiles?.[0] || {}
        if (!file.path) {
          reject(new Error('没有取得所选文件路径'))
          return
        }
        resolve(normalizeChosenFile(file.path, file, fallbackName))
      },
      fail: reject,
    })
  })
}

export function chooseExcelFile(options = {}) {
  const fallbackName = options.fallbackName || 'Excel导入.xlsx'
  const cachePrefix = options.cachePrefix || 'excel-import'
  // #ifdef APP-PLUS
  return chooseWithAndroidDocument(fallbackName, cachePrefix, options.maxBytes)
  // #endif

  // #ifdef MP-WEIXIN
  return chooseWithWechat(fallbackName)
  // #endif

  // #ifdef H5
  return chooseWithUniFile(fallbackName)
  // #endif

  return Promise.reject(new Error('当前平台暂不支持选择 Excel 文件'))
}
