import { afterEach, describe, expect, it, vi } from 'vitest'

afterEach(() => {
  vi.resetModules()
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
})

describe('PDA API base URL', () => {
  it('uses an explicit build endpoint', async () => {
    vi.stubEnv('VITE_API_BASE_URL', 'https://wms.example.test/')
    vi.stubGlobal('uni', {})
    const { BASE_URL } = await import('@/utils/request')
    expect(BASE_URL).toBe('https://wms.example.test')
  })

  it('can load the production request chunk before the uni runtime exists', async () => {
    vi.stubEnv('VITE_API_BASE_URL', '')
    vi.stubGlobal('window', { location: new URL('https://warehouse.test/receiving') })
    vi.stubGlobal('uni', undefined)
    const { BASE_URL } = await import('@/utils/request')
    expect(BASE_URL).toBe('https://warehouse.test')
  })

  it('uses the page origin when no build endpoint is supplied', async () => {
    vi.stubEnv('VITE_API_BASE_URL', '')
    vi.stubGlobal('window', { location: new URL('https://warehouse.test/receiving') })
    vi.stubGlobal('uni', {
      getAccountInfoSync: vi.fn(() => ({ miniProgram: { envVersion: 'onsite' } })),
    })

    const { BASE_URL, api, downloadMissingGtinProducts } = await import('@/utils/request')

    expect(BASE_URL).toBe('https://warehouse.test')
    expect(downloadMissingGtinProducts).toBeTypeOf('function')
    expect(api.downloadMissingGtinProducts).toBe(downloadMissingGtinProducts)
  })
})
