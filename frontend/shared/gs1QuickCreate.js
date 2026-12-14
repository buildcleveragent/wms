const text = value => String(value ?? '').trim()
const days = value => text(value) ? Number(value) : null

export function inferGs1TrackingControls(form = {}) {
  const lotNo = text(form.lot_no)
  // A date on this delivery does not define a shelf-life policy for the SKU.
  const settings = [form.expiry_warning_days]
  if (form.expiry_basis !== 'INBOUND') settings.push(form.shelf_life_days)
  if (form.expiry_basis !== 'MFG') settings.push(form.inbound_valid_days)
  return {
    batch_control: lotNo !== '',
    lot_no: lotNo,
    expiry_control: settings.some(value => text(value) !== ''),
  }
}

export function gs1TrackingPayload(form) {
  const controls = inferGs1TrackingControls(form)
  const basis = controls.expiry_control ? form.expiry_basis : null
  return {
    ...controls,
    expiry_basis: basis,
    shelf_life_days: basis === 'MFG' ? days(form.shelf_life_days) : null,
    inbound_valid_days: basis === 'INBOUND' ? days(form.inbound_valid_days) : null,
    expiry_warning_days: basis ? days(form.expiry_warning_days) : null,
    mfg_date: text(form.mfg_date) || null,
    exp_date: text(form.exp_date) || null,
  }
}
