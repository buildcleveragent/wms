import { describe, expect, it } from 'vitest'
import { remaining, workEntry } from '../../utils/outboundWork'

describe('打包与发运的数量', () => {
  const line = { id: 12, qty_plan: '2.125', qty_done: '1.025' }
  it('保留毫位精度，手工录入限制在剩余数量之内', () => {
    expect(remaining(line)).toBe('1.1')
    expect(remaining({ qty_plan: '90071992547409.991', qty_done: '90071992547409.990' })).toBe('0.001')
    expect(remaining({ qty_plan: '3', qty_done: '3.000' })).toBe('0')
    expect(workEntry({ line, qty: '1.100' })).toEqual({ line_id: 12, qty: '1.100' })
    expect(() => workEntry({ line, qty: '1.101' })).toThrow('超过')
  })
  it('条码保留前导零，扫描数交由服务端做包装换算', () => {
    expect(workEntry({ barcode: ' 0002 ', qty: '2' })).toEqual({ barcode: '0002', qty: '2' })
    expect(() => workEntry({ barcode: ' ', qty: 1 })).toThrow('条码')
  })
  it('分批出库后仍能精确完成每行最后的万分之一', () => {
    const batch = { id: 13, qty_plan: '0.5005', qty_done: '0.5004' }
    expect(remaining(batch)).toBe('0.0001')
    expect(workEntry({ line: batch, qty: '0.0001' })).toEqual({ line_id: 13, qty: '0.0001' })
    expect(() => workEntry({ line: batch, qty: '0.0002' })).toThrow('超过')
    expect(workEntry({ barcode: '0002', qty: '0.4995' })).toEqual({ barcode: '0002', qty: '0.4995' })
  })
  it.each(['', '0', '0.000', '-2', '1.00001', 'NaN', '1e3', '1a'])('拒绝无效录入 %s', qty => {
    expect(() => workEntry({ line, qty })).toThrow()
    expect(() => workEntry({ barcode: '0001', qty })).toThrow()
  })
})
