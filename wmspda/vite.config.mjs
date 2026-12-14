import localH5Assets from '../frontend/local-h5-assets.mjs'
import { defineConfig, loadEnv } from 'vite'
import { fileURLToPath } from 'node:url'
import uniPlugin from '@dcloudio/vite-plugin-uni'
import { validateWeixinManifest } from '../frontend/api-base-policy.mjs'

const uni = uniPlugin.default ?? uniPlugin

export default defineConfig(({ mode }) => {
  const projectDir = fileURLToPath(new URL('.', import.meta.url))
  const platform = process.env.UNI_PLATFORM || 'h5'
  const appPlatform = process.env.UNI_APP_PLATFORM || 'android'
  const android = platform === 'app-android' ||
    (['app', 'app-plus'].includes(platform) && appPlatform === 'android')
  const apiKey = android ? 'VITE_ANDROID_API_BASE_URL' : 'VITE_API_BASE_URL'
  const env = loadEnv(mode, projectDir, 'VITE_')
  const apiBase = (env[apiKey] || '').trim()
  if (!apiBase && platform !== 'h5') throw new Error(`原生端构建必须配置 ${apiKey}。`)
  if (apiBase) {
    const url = URL.parse(apiBase)
    if (!url || !['http:', 'https:'].includes(url.protocol) || url.username || url.password ||
        /[?#\\\s]/.test(apiBase) || !/^https?:\/\//i.test(apiBase)) {
      throw new Error(`${apiKey} 必须是无凭据、查询参数和片段的 HTTP(S) 地址。`)
    }
  }
  validateWeixinManifest({ platform, root: projectDir })
  return {
    envDir: projectDir,
    define: android ? { 'import.meta.env.VITE_API_BASE_URL': JSON.stringify(apiBase) } : undefined,
    plugins: [uni()],
    css: { postcss: { plugins: platform === 'h5' ? [localH5Assets()] : [] } },
  }
})
