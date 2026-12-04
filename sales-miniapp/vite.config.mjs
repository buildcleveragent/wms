import { defineConfig, loadEnv } from 'vite'
import uniPlugin from '@dcloudio/vite-plugin-uni'
import { validateApiBase, weixinProjectConfig } from '../frontend/api-base-policy.mjs'

const uni = uniPlugin.default ?? uniPlugin

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const platform = process.env.UNI_PLATFORM || 'h5'
  validateApiBase({
    value: env.VITE_API_BASE_URL,
    platform,
    mode,
    allowPrivate: env.VITE_ALLOW_PRIVATE_API === 'true',
  })
  const weixin = weixinProjectConfig({ platform, appid: env.WMS_MALL_WEIXIN_APPID })
  return { plugins: [uni(), weixin] }
})
