import { describe, expect, it } from 'vitest'
import { createPinia } from 'pinia'

import { useCart } from '@/store/cart'
import { gs1TrackingPayload, inferGs1TrackingControls } from '@/utils/gs1QuickCreate'

describe('receiving cart tracking', () => {
  it('preserves dates without a lot and carries the latest owner policy on each matching line', () => {
    const cart = useCart(createPinia())
    const row = { id: 7, mfg_date: '2026-05-01', exp_date: '2027-05-01', qty: 1 }
    cart.addItem(row)
    expect(cart.items[0].require_batch_traceability).toBe(false)
    const strict = { ...row, require_batch_traceability: true }
    cart.addItem({ ...strict, lot_no: '   ' })
    cart.addItem({ ...strict, mfg_date: '2026-04-30' })
    cart.addItem({ ...strict, exp_date: '2027-04-30' })
    expect(cart.items).toMatchObject([
      { lot_no: '', qty: 2, require_batch_traceability: true },
      { lot_no: '', qty: 1, mfg_date: '2026-04-30', require_batch_traceability: true },
      { lot_no: '', qty: 1, exp_date: '2027-04-30', require_batch_traceability: true },
    ])
  })
})

describe('GS1 quick-create tracking inference', () => {
  it('keeps a single known date without sending an inactive policy', () => {
    expect(gs1TrackingPayload({
      expiry_basis: 'MFG', exp_date: '2029-02-01', inbound_valid_days: '20',
    })).toEqual({
      batch_control: false, lot_no: '', expiry_control: false, expiry_basis: null,
      shelf_life_days: null, inbound_valid_days: null, expiry_warning_days: null,
      mfg_date: null, exp_date: '2029-02-01',
    })
  })

  it('keeps batch and expiry management disabled when tracking fields are blank', () => {
    expect(inferGs1TrackingControls({
      lot_no: '   ',
      shelf_life_days: '',
      inbound_valid_days: '',
      expiry_warning_days: '',
      mfg_date: '',
      exp_date: '',
    })).toEqual({ batch_control: false, lot_no: '', expiry_control: false })
  })

  it('enables batch management only when a batch number is entered', () => {
    expect(inferGs1TrackingControls({ lot_no: ' LOT-2026 ' })).toEqual({
      batch_control: true,
      lot_no: 'LOT-2026',
      expiry_control: false,
    })
  })

  it.each([
    { shelf_life_days: '365' },
    { inbound_valid_days: '30' },
    { expiry_warning_days: '15' },
  ])('enables expiry management for a policy setting: %o', (fields) => {
    expect(inferGs1TrackingControls(fields).expiry_control).toBe(true)
  })

  it.each([
    { mfg_date: '2026-08-16' },
    { exp_date: '2027-08-16' },
    { mfg_date: '2026-08-16', exp_date: '2027-08-16' },
    { expiry_basis: 'INBOUND', shelf_life_days: '60', inbound_valid_days: '' },
    { expiry_basis: 'MFG', inbound_valid_days: '30', shelf_life_days: '' },
  ])('does not require a policy for receipt dates or hidden fields: %o', (fields) => {
    expect(inferGs1TrackingControls(fields).expiry_control).toBe(false)
  })
})
