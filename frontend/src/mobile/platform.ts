import { Capacitor, CapacitorHttp } from '@capacitor/core'
import type { HttpOptions, HttpResponse } from '@capacitor/core'
import { Filesystem } from '@capacitor/filesystem'
import type { FilesystemPlugin } from '@capacitor/filesystem'
import { Preferences } from '@capacitor/preferences'

/** Small platform seam so the native branch can be exercised without a device. */
export const mobilePlatform = {
  isNative: (): boolean => Capacitor.isNativePlatform(),
  request: (options: HttpOptions): Promise<HttpResponse> => CapacitorHttp.request(options),
  filesystem: Filesystem as FilesystemPlugin,
  preferences: {
    get: (options: { key: string }): Promise<{ value: string | null }> => Preferences.get(options),
    set: (options: { key: string; value: string }): Promise<void> => Preferences.set(options),
    remove: (options: { key: string }): Promise<void> => Preferences.remove(options)
  }
}
