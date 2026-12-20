import AMapLoader from '@amap/amap-jsapi-loader'
import type { RuntimeMapConfig } from '@/services/api'

declare global {
  interface Window {
    _AMapSecurityConfig?: { serviceHost: string }
  }
}

export class RuntimeMapNotConfiguredError extends Error {
  constructor() {
    super('地图尚未配置，请在电脑的“API设置”中填写网页地图 Key 和安全码。行程内容仍可查看。')
    this.name = 'RuntimeMapNotConfiguredError'
  }
}

function validateMapConfig(config: RuntimeMapConfig): { key: string; serviceHost: string } {
  if (!config.configured || typeof config.key !== 'string' || !config.key.trim()) {
    throw new RuntimeMapNotConfiguredError()
  }
  if (config.service_path !== '/_AMapService') {
    throw new Error('地图服务地址无效')
  }

  const serviceUrl = new URL(config.service_path, window.location.origin)
  if (serviceUrl.origin !== window.location.origin || serviceUrl.pathname !== '/_AMapService') {
    throw new Error('地图服务地址无效')
  }
  return {
    key: config.key.trim(),
    serviceHost: `${serviceUrl.origin}${serviceUrl.pathname}`,
  }
}

/** Install the same-origin service proxy before the SDK script is requested. */
export async function loadRuntimeAMap(config: RuntimeMapConfig): Promise<any> {
  const validated = validateMapConfig(config)
  window._AMapSecurityConfig = { serviceHost: validated.serviceHost }
  return AMapLoader.load({
    key: validated.key,
    version: '2.0',
    plugins: ['AMap.Marker', 'AMap.Polyline', 'AMap.InfoWindow'],
  })
}
