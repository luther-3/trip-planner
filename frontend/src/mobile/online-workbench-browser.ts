import { Browser } from '@capacitor/browser'
import { Capacitor } from '@capacitor/core'
import type { PluginListenerHandle } from '@capacitor/core'
import { MobileApiError } from './http'
import { withOnlineWorkbench } from './connection'

/** Narrow seam for the one native system-browser capability used by M5. */
export interface OnlineWorkbenchBrowserAdapter {
  isNative(): boolean
  open(url: string): Promise<void>
  addFinishedListener(listener: () => void): Promise<PluginListenerHandle>
}

export const workbenchBrowser: OnlineWorkbenchBrowserAdapter = {
  isNative: () => Capacitor.isNativePlatform(),
  open: async (url: string) => Browser.open({ url }),
  addFinishedListener: (listener: () => void) => Browser.addListener('browserFinished', listener)
}

export function createOnlineWorkbenchBrowserService(
  withVerifiedSession: typeof withOnlineWorkbench = withOnlineWorkbench,
  browser: OnlineWorkbenchBrowserAdapter = workbenchBrowser
): { openOnlineWorkbench(onFinished?: () => void): Promise<void> } {
  let finishedListener: PluginListenerHandle | null = null

  async function removeFinishedListener(): Promise<void> {
    const previous = finishedListener
    finishedListener = null
    if (!previous) return
    try { await previous.remove() } catch { /* A stale native listener must not lock the offline UI. */ }
  }

  /** Opens only the root URL produced by the generation-fenced M0 connection operation. */
  async function openOnlineWorkbench(onFinished?: () => void): Promise<void> {
    if (!browser.isNative()) {
      throw new MobileApiError('在线工作台只能在手机 App 中打开；请在电脑浏览器继续。', undefined, 'online_workbench_native_required')
    }

    await withVerifiedSession(async (url, assertCurrent) => {
      await removeFinishedListener()
      let currentListener: PluginListenerHandle | null = null
      try {
        currentListener = await browser.addFinishedListener(() => {
          if (!currentListener || finishedListener !== currentListener) return
          finishedListener = null
          void currentListener.remove().catch(() => undefined)
          onFinished?.()
        })
        finishedListener = currentListener
        assertCurrent()
        await browser.open(url)
      } catch (error) {
        if (currentListener && finishedListener === currentListener) {
          finishedListener = null
          try { await currentListener.remove() } catch { /* Preserve a retryable offline UI. */ }
        }
        if (error instanceof MobileApiError && error.code === 'mobile_operation_superseded') throw error
        throw new MobileApiError('系统浏览器未能打开在线工作台，请稍后重试。', undefined, 'online_workbench_open_failed')
      }
    })
  }

  return { openOnlineWorkbench }
}

const onlineWorkbenchBrowserService = createOnlineWorkbenchBrowserService()

export function openOnlineWorkbench(onFinished?: () => void): Promise<void> {
  return onlineWorkbenchBrowserService.openOnlineWorkbench(onFinished)
}
