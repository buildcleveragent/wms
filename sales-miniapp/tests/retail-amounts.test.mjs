import assert from 'node:assert/strict'
import test from 'node:test'
import { itemAmount, itemsTotal, money, price } from '../utils/money.js'
import { quantityError, steppedQty } from '../utils/qty.js'

test('the quoted unit price keeps its digits and line amounts round half up', () => {
  const line = qty => itemAmount({ qty, unit_price: '10.0750' })
  assert.equal(price('10.0750'), '10.075')
  assert.equal(price('9.5000'), '9.50')
  assert.equal(price('0.0001'), '0.0001')
  assert.deepEqual([1, 2, 3].map(qty => money(line(qty))), ['10.08', '20.15', '30.23'])
  assert.equal(itemAmount({ qty: '3', unit_price: '10.0750', line_amount: 0 }), 0)
  assert.equal(itemsTotal(Array(10).fill({ qty: '0.500', unit_price: '4.0100' })), 20.1)
})

test('fractional limits use the configured starting quantity as the increment origin', () => {
  const rules = { enabled: true, min_order_qty: '0.5', multiple_qty: '0.1', max_order_qty: '0.7' }
  assert.equal(steppedQty(0.5, 0.1, 0.5, -1), 0.5)
  assert.equal(steppedQty(0.7, 0.1, 0.5, -1), 0.6)
  assert.equal(steppedQty(0.1, 0.2, 0.1, 1), 0.3)
  for (const qty of ['.5', '0.500', '0.6', '0.7']) assert.equal(quantityError(qty, rules), '')
  for (const qty of [0.4, 0.51, 0.8, '', '1e2', '0.5001']) assert.ok(quantityError(qty, rules))
  assert.equal(quantityError('0.5', { enabled: false }), '')
})

test('boxes stay indivisible when catalog increments are disabled', () => {
  const rules = { enabled: false, whole_packages_only: true }
  assert.match(quantityError('1.500', rules), /整箱/)
  assert.equal(quantityError('1.000', rules), '')
  assert.equal(quantityError('1.500', { ...rules, whole_packages_only: false }), '')
})

test('serial sales must resolve to whole base units, including after a unit switch', () => {
  const rules = { enabled: false, serial_control: true }
  assert.match(quantityError('0.5', rules), /序列号/)
  assert.equal(quantityError('2', rules), '')
  assert.equal(quantityError('0.5', { ...rules, qty_in_base: '6.000' }), '')
  assert.match(quantityError('0.5', { ...rules, qty_in_base: '3.000' }), /序列号/)
})
