import { describe, expect, it } from 'vitest'
import { pickQuantity } from '../../../frontend/shared/quantity.js'

describe('picking quantities', () => {
  it('keeps exact batch fractions and legacy three-place requests', () => {
    expect(pickQuantity('0.5005')).toBe('0.5005')
    expect(pickQuantity('.4995')).toBe('0.4995')
    expect(pickQuantity('0.0001')).toBe('0.0001')
    expect(pickQuantity('001.2500')).toBe('1.250')
    expect(pickQuantity(1)).toBe('1.000')
    expect(pickQuantity('99999999999999.9999')).toBe('99999999999999.9999')
  })

  it('allows zero only as a corrected total and never rounds invalid input', () => {
    expect(pickQuantity('0', { allowZero: true })).toBe('0.000')
    for (const input of ['', '0', '-1', '0.00001', '0.50051', '1e3', '100000000000000']) {
      expect(pickQuantity(input)).toBeNull()
    }
  })
})
