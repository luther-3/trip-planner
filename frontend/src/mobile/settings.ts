import { normalizeMobileServerOrigin } from './origin'
import { mobilePlatform } from './platform'

export interface MobileConnectionSettings {
  schema_version: 1
  server_origin: string
  server_id: string
  connected_at: string
}

const PREFERENCES_KEY = 'mobile.connection.settings.v1'
const BROWSER_TEST_KEY = 'trip-planner.mobile.connection.settings.v1'

function decodeSettings(raw: string | null | undefined): MobileConnectionSettings | null {
  if (!raw) return null
  try {
    const value: unknown = JSON.parse(raw)
    if (!value || typeof value !== 'object') return null
    const record = value as Record<string, unknown>
    if (
      record.schema_version !== 1 ||
      typeof record.server_origin !== 'string' ||
      typeof record.server_id !== 'string' ||
      !record.server_id ||
      typeof record.connected_at !== 'string' ||
      !Number.isFinite(Date.parse(record.connected_at))
    ) return null

    return {
      schema_version: 1,
      server_origin: normalizeMobileServerOrigin(record.server_origin),
      server_id: record.server_id,
      connected_at: record.connected_at
    }
  } catch {
    return null
  }
}

function encodeSettings(settings: MobileConnectionSettings): string {
  // Deliberately serialize only the allowed durable settings fields.
  return JSON.stringify({
    schema_version: 1,
    server_origin: normalizeMobileServerOrigin(settings.server_origin),
    server_id: settings.server_id,
    connected_at: settings.connected_at
  })
}

export async function readMobileSettings(): Promise<MobileConnectionSettings | null> {
  if (mobilePlatform.isNative()) {
    const { value } = await mobilePlatform.preferences.get({ key: PREFERENCES_KEY })
    return decodeSettings(value)
  }

  // Browser storage is an isolated automation adapter, never the native store.
  return decodeSettings(window.localStorage.getItem(BROWSER_TEST_KEY))
}

export async function writeMobileSettings(settings: MobileConnectionSettings): Promise<void> {
  const value = encodeSettings(settings)
  if (mobilePlatform.isNative()) {
    await mobilePlatform.preferences.set({ key: PREFERENCES_KEY, value })
    return
  }
  window.localStorage.setItem(BROWSER_TEST_KEY, value)
}

export async function forgetMobileSettings(): Promise<void> {
  if (mobilePlatform.isNative()) {
    await mobilePlatform.preferences.remove({ key: PREFERENCES_KEY })
    return
  }
  window.localStorage.removeItem(BROWSER_TEST_KEY)
}
