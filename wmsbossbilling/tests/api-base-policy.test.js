import { randomBytes } from 'node:crypto'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'

import { validateApiBase, weixinProjectConfig } from '../../frontend/api-base-policy.mjs'

describe('shared API build policy', () => {
  it('uses same-origin only for H5 builds', () => {
    expect(validateApiBase({ value: '', platform: 'h5', mode: 'production' })).toBe('')
    expect(() =>
      validateApiBase({ value: '', platform: 'mp-weixin', mode: 'production' }),
    ).toThrow(/required/)
  })

  it('rejects unsafe URL components and transport', () => {
    expect(() =>
      validateApiBase({
        value: 'https://user:secret@example.com/api',
        platform: 'app',
        mode: 'production',
      }),
    ).toThrow(/credentials/)
    expect(() =>
      validateApiBase({
        value: 'http://api.example.com/api',
        platform: 'app',
        mode: 'production',
      }),
    ).toThrow(/HTTPS/)
  })

  it('rejects private production hosts unless explicitly authorized', () => {
    expect(() =>
      validateApiBase({
        value: 'https://192.168.10.2/api',
        platform: 'app',
        mode: 'production',
      }),
    ).toThrow(/Private API hosts/)
    expect(
      validateApiBase({
        value: 'https://192.168.10.2/api',
        platform: 'app',
        mode: 'production',
        allowPrivate: true,
      }),
    ).toBe('https://192.168.10.2/api')
  })

  it('accepts an HTTPS public API base', () => {
    expect(
      validateApiBase({
        value: 'https://wms.example.com/api/',
        platform: 'mp-weixin',
        mode: 'production',
      }),
    ).toBe('https://wms.example.com/api')
  })
})

describe('WeChat release project', () => {
  it('writes the configured ID, verifies the artifact, and requires URL checking', () => {
    const root = mkdtempSync(join(tmpdir(), 'wms-weixin-'))
    const options = { platform: 'mp-weixin', root }
    const appid = 'wx' + randomBytes(8).toString('hex')
    const manifest = (urlCheck, manifestId = '') => writeFileSync(join(root, 'manifest.json'), JSON.stringify({
      'mp-weixin': { appid: manifestId, setting: { urlCheck } },
    }))
    try {
      manifest(true)
      expect(() => weixinProjectConfig(options)).toThrow(/AppID/)
      const plugin = weixinProjectConfig({ ...options, appid })
      const project = { appid: 'touristappid', setting: { urlCheck: true } }
      const asset = { type: 'asset', source: JSON.stringify(project) }
      plugin.generateBundle.handler({}, { 'project.config.json': asset })
      expect(JSON.parse(asset.source)).toEqual({ ...project, appid })
      writeFileSync(join(root, 'project.config.json'), asset.source)
      plugin.writeBundle({ dir: root })
      writeFileSync(join(root, 'project.config.json'), JSON.stringify(project))
      expect(() => plugin.writeBundle({ dir: root })).toThrow(/approved/)
      manifest(true, appid)
      expect(weixinProjectConfig({ ...options, appid: '' })).toBeTruthy()
      expect(() => weixinProjectConfig({ ...options, appid: 'invalid' })).toThrow(/AppID/)
      manifest(false)
      expect(() => weixinProjectConfig({ ...options, appid })).toThrow(/urlCheck/)
    } finally {
      rmSync(root, { recursive: true, force: true })
    }
  })
})
