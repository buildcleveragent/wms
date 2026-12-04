export function warehouseBrowserOrigin() {
  // #ifdef H5
  const location = globalThis.window?.location
  if (location && ['http:', 'https:'].includes(location.protocol)) return location.origin
  // #endif
  return ''
}
