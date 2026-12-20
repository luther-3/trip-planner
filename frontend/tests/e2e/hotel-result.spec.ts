import { readFile } from 'node:fs/promises'
import { expect, test, type Page, type Route } from '@playwright/test'
import { computeExportContentHeight, computeExportPageSlices } from '../../src/utils/export-pagination.ts'

const jsonRoute = (route: Route, body: unknown, status = 200) =>
  route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })

const missingRuntimeMapConfig = {
  configured: false,
  key: null,
  service_path: '/_AMapService',
}

function controlledAMapScript(callback: string | null): string {
  if (!callback || !/^[A-Za-z_$][A-Za-z0-9_$]*$/.test(callback)) {
    throw new Error('AMap loader callback is not a bounded identifier')
  }
  const callbackLiteral = JSON.stringify(callback)
  return `
    (() => {
      const state = window;
      state.__controlledAMap = state.__controlledAMap || { mapsCreated: 0, mapsDestroyed: 0, scriptLoaded: false, scriptLoads: 0, markerTitles: [] };
      state.__controlledAMap.scriptLoaded = true;
      state.__controlledAMap.scriptLoads += 1;
      class FakeMap {
        constructor() { state.__controlledAMap.mapsCreated += 1; }
        destroy() { state.__controlledAMap.mapsDestroyed += 1; }
        add() {}
        setFitView() {}
      }
      class FakeMarker {
        constructor(options) { state.__controlledAMap.markerTitles.push(options?.title || ''); }
        on() {}
        getPosition() { return [0, 0]; }
      }
      class FakeInfoWindow { open() {} }
      class FakePolyline {}
      class FakePixel { constructor() {} }
      state.AMap = { Map: FakeMap, Marker: FakeMarker, InfoWindow: FakeInfoWindow, Polyline: FakePolyline, Pixel: FakePixel };
      const ready = state[${callbackLiteral}];
      if (typeof ready === 'function') ready();
    })();
  `
}

const tripResponse = (hotelSelection: unknown, mealDescription?: string) => ({
  success: true,
  message: '行程读取成功',
  trip_id: 'ui-hotel',
  data: {
    city: '重庆',
    start_date: '2026-10-01',
    end_date: '2026-10-01',
    weather_info: [],
    overall_suggestions: '按计划出行。',
    days: [{
      date: '2026-10-01',
      day_index: 0,
      description: '市区游览',
      transportation: '公共交通',
      accommodation: '重庆江畔酒店',
      hotel: {
        name: '重庆江畔酒店',
        address: '重庆市渝中区',
        type: '酒店',
        price_range: '',
        rating: 0,
        distance: '',
      },
      attractions: [],
      meals: mealDescription ? [{ type: 'dinner', name: '山城小馆', description: mealDescription }] : [],
    }],
  },
  planning: { status: 'success', legacy: false, sources: [] },
  hotel_selection: hotelSelection,
})

async function openResult(page: Page, hotelSelection: unknown, width: number, mealDescription?: string) {
  await page.route('**/api/auth/session', route => jsonRoute(route, { authenticated: true }))
  await page.route('**/health', route => jsonRoute(route, { status: 'healthy', capabilities: {} }))
  await page.route('**/api/map/runtime-config', route => jsonRoute(route, missingRuntimeMapConfig))
  await page.route('**/api/trips/ui-hotel', route => jsonRoute(route, tripResponse(hotelSelection, mealDescription)))
  await page.setViewportSize({ width, height: 960 })
  await page.goto('/trips/ui-hotel')
  await expect(page.locator('.hotel-card')).toBeVisible()
}

const exportTripResponse = () => {
  const days = Array.from({ length: 3 }, (_, dayIndex) => {
    const day = dayIndex + 1
    return {
      date: `2026-10-0${day}`,
      day_index: dayIndex,
      description: `DAY_${day}_DESCRIPTION`,
      transportation: `DAY_${day}_TRANSPORT`,
      accommodation: `DAY_${day}_ACCOMMODATION`,
      hotel: {
        name: `DAY_${day}_HOTEL`,
        address: `DAY_${day}_HOTEL_ADDRESS`,
        type: '酒店',
        price_range: day === 2 ? '￥388-520/晚' : '未知价格',
        rating: day === 2 ? '4.5' : 0,
        distance: day === 2 ? '2公里' : 'unknown',
      },
      attractions: [{
        name: `DAY_${day}_ATTRACTION`,
        address: `DAY_${day}_ATTRACTION_ADDRESS`,
        location: { longitude: 106.55 + dayIndex * 0.01, latitude: 29.56 },
        visit_duration: 60 + dayIndex * 10,
        description: `DAY_${day}_ATTRACTION_DESCRIPTION <img data-export-attack="${day}">`,
        ticket_price: 0,
        rating: 0,
      }],
      meals: [
        { type: 'breakfast', name: `DAY_${day}_BREAKFAST`, description: '早餐说明', estimated_cost: 0 },
        ...[1, 2, 3].map(candidate => ({
          type: 'lunch',
          name: `DAY_${day}_LUNCH_CANDIDATE_${candidate}`,
          description: candidate === 1
            ? '位置线索需要复核；本餐核验候选不足，跨餐次复用'
            : `DAY_${day}_LUNCH_DESCRIPTION_${candidate}`,
          estimated_cost: 0,
        })),
        ...[1, 2].map(candidate => ({
          type: 'dinner',
          name: `DAY_${day}_DINNER_CANDIDATE_${candidate}`,
          description: `DAY_${day}_DINNER_DESCRIPTION_${candidate}`,
          estimated_cost: 0,
        })),
      ],
    }
  })

  return {
    success: true,
    message: '行程读取成功',
    trip_id: 'ui-export',
    data: {
      city: '重庆',
      start_date: '2026-10-01',
      end_date: '2026-10-03',
      weather_info: [],
      overall_suggestions: '三日完整导出。',
      days,
    },
    planning: { status: 'success', legacy: false, sources: [] },
    hotel_selection: { status: 'user_selected', name: 'DAY_1_HOTEL' },
  }
}

async function openExportResult(page: Page, width: number) {
  const pageErrors: string[] = []
  let amapRequests = 0
  page.on('pageerror', error => pageErrors.push(error.message))
  await page.route(/https?:\/\/webapi\.amap\.com\//, route => {
    amapRequests += 1
    return route.abort('blockedbyclient')
  })
  await page.route('**/api/auth/session', route => jsonRoute(route, { authenticated: true }))
  await page.route('**/health', route => jsonRoute(route, { status: 'healthy', capabilities: {} }))
  await page.route('**/api/map/runtime-config', route => jsonRoute(route, missingRuntimeMapConfig))
  await page.route('**/api/trips/ui-export', route => jsonRoute(route, exportTripResponse()))
  await page.addInitScript(() => {
    type ExportSnapshot = {
      text: string
      activePanelCount: number
      activePanelText: string
      hasInjectedImage: boolean
      hasSourceMapCanvas: boolean
      sourceMapDataUrl: string | null
      hasExportMapContainer: boolean
      hasExportMapImage: boolean
      exportMapImageDataUrl: string | null
      exportMapImageSize: { width: number; height: number } | null
    }
    const target = window as Window & { __tripExportSnapshots?: ExportSnapshot[] }
    target.__tripExportSnapshots = []
    const observer = new MutationObserver(records => {
      for (const record of records) {
        for (const added of record.addedNodes) {
          if (!(added instanceof HTMLElement)) continue
          const candidates = [added, ...Array.from(added.querySelectorAll<HTMLElement>('*'))]
          const container = candidates.find(node => node.matches('[data-testid="trip-export-container"]'))
          if (!container) continue
          const activePanels = Array.from(document.querySelectorAll<HTMLElement>('.days-card .ant-collapse-item-active'))
          const sourceMapCanvas = document.querySelector<HTMLCanvasElement>('.main-content #amap-container canvas')
          const exportMapContainer = container.querySelector('#amap-container')
          const exportMapImage = container.querySelector<HTMLImageElement>('#amap-container img')
          const exportMapImageRect = exportMapImage?.getBoundingClientRect()
          target.__tripExportSnapshots?.push({
            text: container.textContent || '',
            activePanelCount: activePanels.length,
            activePanelText: activePanels[0]?.textContent || '',
            hasInjectedImage: container.querySelector('[data-export-attack]') !== null,
            hasSourceMapCanvas: sourceMapCanvas !== null,
            sourceMapDataUrl: sourceMapCanvas?.toDataURL('image/png') || null,
            hasExportMapContainer: exportMapContainer !== null,
            hasExportMapImage: exportMapImage !== null,
            exportMapImageDataUrl: exportMapImage?.src || null,
            exportMapImageSize: exportMapImageRect
              ? { width: exportMapImageRect.width, height: exportMapImageRect.height }
              : null,
          })
        }
      }
    })
    observer.observe(document, { childList: true, subtree: true })
  })
  await page.setViewportSize({ width, height: 960 })
  await page.goto('/trips/ui-export')
  await expect(page.locator('.days-card .ant-collapse-item-active')).toContainText('第1天')
  return { pageErrors, amapRequestCount: () => amapRequests }
}

test('missing runtime map configuration degrades only the map section', async ({ page }) => {
  let amapRequests = 0
  page.on('request', request => {
    if (/amap\.com/i.test(request.url())) amapRequests += 1
  })
  await openResult(page, { status: 'user_selected', name: '重庆江畔酒店' }, 390, '晚餐候选仍可查看')
  await expect(page.locator('.map-card .map-alert')).toContainText('电脑的“API设置”')
  await expect(page.locator('.hotel-card')).toBeVisible()
  await expect(page.getByTestId('meal-description')).toContainText('晚餐候选仍可查看')
  await expect(page.getByRole('button', { name: /导出行程/ })).toBeEnabled()
  expect(amapRequests).toBe(0)
})

test('runtime map uses only authenticated public settings and a same-origin serviceHost before loading a controlled SDK stub', async ({ page }) => {
  let configRequests = 0
  const sdkRequests: string[] = []
  const unexpectedAmapRequests: string[] = []
  await page.route('**/api/auth/session', route => jsonRoute(route, { authenticated: true }))
  await page.route('**/health', route => jsonRoute(route, { status: 'healthy', capabilities: {} }))
  await page.route('**/api/map/runtime-config', route => {
    configRequests += 1
    return jsonRoute(route, { configured: true, key: 'controlled-public-key', service_path: '/_AMapService' })
  })
  await page.route('**/api/trips/ui-map', route => jsonRoute(route, tripResponse(null)))
  await page.route(/https:\/\/[^/]*amap\.com\//, async route => {
    const requestUrl = new URL(route.request().url())
    if (requestUrl.hostname === 'webapi.amap.com' && requestUrl.pathname === '/maps') {
      sdkRequests.push(requestUrl.href)
      expect(requestUrl.searchParams.get('key')).toBe('controlled-public-key')
      const config = await page.evaluate(() => (window as Window & {
        _AMapSecurityConfig?: { serviceHost?: string }
      })._AMapSecurityConfig)
      expect(config?.serviceHost).toBe(`${new URL(page.url()).origin}/_AMapService`)
      return route.fulfill({
        status: 200,
        contentType: 'application/javascript; charset=utf-8',
        body: controlledAMapScript(requestUrl.searchParams.get('callback')),
      })
    }
    unexpectedAmapRequests.push(requestUrl.href)
    return route.abort('blockedbyclient')
  })

  await page.setViewportSize({ width: 390, height: 960 })
  await page.goto('/trips/ui-map')
  await page.waitForFunction(() => (window as Window & { __controlledAMap?: { mapsCreated: number } }).__controlledAMap?.mapsCreated === 1)
  await expect(page.locator('.map-card .ant-alert-error')).toHaveCount(0)
  await expect(page.locator('.map-card .map-alert')).toContainText('当前行程没有可定位的景点坐标')
  await expect(page.locator('.hotel-card')).toBeVisible()
  const config = await page.evaluate(() => (window as Window & {
    _AMapSecurityConfig?: { serviceHost?: string; securityJsCode?: string }
  })._AMapSecurityConfig)
  expect(config).toEqual({ serviceHost: `${new URL(page.url()).origin}/_AMapService` })
  expect(config?.securityJsCode).toBeUndefined()
  expect(configRequests).toBe(1)
  expect(sdkRequests).toHaveLength(1)
  expect(unexpectedAmapRequests).toEqual([])
})

test('late controlled SDK response cannot create a map after Result is unmounted', async ({ page }) => {
  let startSdkRequest: () => void = () => {}
  let releaseSdkRequest: () => void = () => {}
  const sdkStarted = new Promise<void>(resolve => { startSdkRequest = resolve })
  const sdkRelease = new Promise<void>(resolve => { releaseSdkRequest = resolve })
  await page.route('**/api/auth/session', route => jsonRoute(route, { authenticated: true }))
  await page.route('**/health', route => jsonRoute(route, { status: 'healthy', capabilities: {} }))
  await page.route('**/api/map/runtime-config', route => jsonRoute(route, {
    configured: true,
    key: 'controlled-public-key',
    service_path: '/_AMapService',
  }))
  await page.route('**/api/trips/ui-map', route => jsonRoute(route, tripResponse(null)))
  await page.route(/https:\/\/webapi\.amap\.com\/maps(?:\?.*)?$/, async route => {
    startSdkRequest()
    await sdkRelease
    const requestUrl = new URL(route.request().url())
    return route.fulfill({
      status: 200,
      contentType: 'application/javascript; charset=utf-8',
      body: controlledAMapScript(requestUrl.searchParams.get('callback')),
    })
  })

  const navigation = page.goto('/trips/ui-map')
  await sdkStarted
  await page.getByRole('button', { name: /返回首页/ }).first().click()
  await expect(page.locator('.home-container')).toBeVisible()
  releaseSdkRequest()
  await navigation
  await page.waitForFunction(() => (window as Window & {
    __controlledAMap?: { scriptLoaded: boolean }
  }).__controlledAMap?.scriptLoaded === true)
  expect(await page.evaluate(() => (window as Window & {
    __controlledAMap?: { mapsCreated: number }
  }).__controlledAMap?.mapsCreated ?? 0)).toBe(0)
})

test('a refreshed plan ignores the previous late map loader and creates one current map', async ({ page }) => {
  const attraction = (name: string, longitude: number) => ({
    name,
    address: '重庆市渝中区',
    location: { longitude, latitude: 29.56 },
    visit_duration: 60,
    description: `${name}介绍`,
    ticket_price: 0,
  })
  const savedTrip = (names: string[]) => ({
    ...tripResponse(null),
    trip_id: 'ui-map-refresh',
    data: {
      ...tripResponse(null).data,
      days: [{
        ...tripResponse(null).data.days[0],
        attractions: names.map((name, index) => attraction(name, 106.55 + index * 0.01)),
      }],
    },
  })
  let startSdkRequest: () => void = () => {}
  let releaseSdkRequest: () => void = () => {}
  let startSecondConfig: () => void = () => {}
  let startThirdConfig: () => void = () => {}
  let configRequests = 0
  let tripGets = 0
  const sdkStarted = new Promise<void>(resolve => { startSdkRequest = resolve })
  const sdkRelease = new Promise<void>(resolve => { releaseSdkRequest = resolve })
  const secondConfigRequested = new Promise<void>(resolve => { startSecondConfig = resolve })
  const thirdConfigRequested = new Promise<void>(resolve => { startThirdConfig = resolve })
  await page.route('**/api/auth/session', route => jsonRoute(route, { authenticated: true }))
  await page.route('**/health', route => jsonRoute(route, { status: 'healthy', capabilities: {} }))
  await page.route('**/api/map/runtime-config', route => {
    configRequests += 1
    if (configRequests === 2) startSecondConfig()
    if (configRequests === 3) startThirdConfig()
    return jsonRoute(route, { configured: true, key: 'controlled-public-key', service_path: '/_AMapService' })
  })
  await page.route('**/api/trips/ui-map-refresh', route => {
    tripGets += 1
    return jsonRoute(route, savedTrip(
      tripGets === 1 ? ['初始景点', '初始码头'] : ['服务器版本景点', '服务器版本码头'],
    ))
  })
  await page.route(/https:\/\/webapi\.amap\.com\/maps(?:\?.*)?$/, async route => {
    startSdkRequest()
    await sdkRelease
    const requestUrl = new URL(route.request().url())
    return route.fulfill({
      status: 200,
      contentType: 'application/javascript; charset=utf-8',
      body: controlledAMapScript(requestUrl.searchParams.get('callback')),
    })
  })

  const navigation = page.goto('/trips/ui-map-refresh')
  await sdkStarted
  await page.getByRole('button', { name: '✏️ 编辑行程' }).click()
  await page.getByRole('button', { name: '↓' }).first().click()
  await page.getByRole('button', { name: /完成临时编辑/ }).click()
  await secondConfigRequested
  expect(configRequests).toBe(2)
  await page.getByTestId('restore-server-trip').click()
  await thirdConfigRequested
  expect(configRequests).toBe(3)
  releaseSdkRequest()
  await navigation
  await page.waitForFunction(() => (window as Window & {
    __controlledAMap?: { mapsCreated: number }
  }).__controlledAMap?.mapsCreated === 1)
  await expect(page.getByTestId('map-container')).toHaveAttribute('data-attraction-count', '2')
  await expect(page.locator('.map-card .ant-alert-error')).toHaveCount(0)
  const mapState = await page.evaluate(() => (window as Window & {
    __controlledAMap?: { mapsCreated: number; markerTitles: string[] }
  }).__controlledAMap)
  expect(configRequests).toBe(3)
  expect(tripGets).toBe(2)
  expect(mapState?.mapsCreated).toBe(1)
  expect(mapState?.markerTitles).toEqual(['服务器版本景点', '服务器版本码头'])
})

async function exportArtifact(page: Page, format: 'image' | 'pdf', outputPath: string) {
  await page.getByRole('button', { name: /导出行程/ }).click()
  const downloadPromise = page.waitForEvent('download')
  await page.getByRole('menuitem', { name: format === 'image' ? /导出为图片/ : /导出为PDF/ }).click()
  const download = await downloadPromise
  await download.saveAs(outputPath)
  return { download, bytes: await readFile(outputPath) }
}

async function expectExportSnapshot(
  page: Page,
  expectedActiveDay: number,
  previousCount: number,
  pageErrors: string[],
) {
  try {
    await page.waitForFunction(count => {
      const target = window as Window & { __tripExportSnapshots?: unknown[] }
      return (target.__tripExportSnapshots?.length || 0) > count
    }, previousCount, { timeout: 5_000 })
  } catch (error) {
    const currentCount = await page.evaluate(() => {
      const target = window as Window & { __tripExportSnapshots?: unknown[] }
      return target.__tripExportSnapshots?.length || 0
    })
    throw new Error(
      `Export container observer did not record a snapshot (before=${previousCount}, after=${currentCount}); `
      + `pageerrors=${pageErrors.join(' | ') || 'none'}; wait=${String(error)}`,
    )
  }
  expect(pageErrors, `page errors while exporting: ${pageErrors.join(' | ')}`).toEqual([])
  const snapshots = await page.evaluate(() => {
    const target = window as Window & { __tripExportSnapshots?: Array<{
      text: string
      activePanelCount: number
      activePanelText: string
      hasInjectedImage: boolean
      hasSourceMapCanvas: boolean
      sourceMapDataUrl: string | null
      hasExportMapContainer: boolean
      hasExportMapImage: boolean
      exportMapImageDataUrl: string | null
      exportMapImageSize: { width: number; height: number } | null
    }> }
    return target.__tripExportSnapshots || []
  })
  const snapshot = snapshots[snapshots.length - 1]
  expect(snapshot).toBeTruthy()
  for (const day of [1, 2, 3]) {
    expect(snapshot!.text).toContain(`2026-10-0${day}`)
    expect(snapshot!.text).toContain(`DAY_${day}_DESCRIPTION`)
    expect(snapshot!.text).toContain(`DAY_${day}_TRANSPORT`)
    expect(snapshot!.text).toContain(`DAY_${day}_ACCOMMODATION`)
    expect(snapshot!.text).toContain(`DAY_${day}_ATTRACTION`)
    expect(snapshot!.text).toContain(`DAY_${day}_ATTRACTION_ADDRESS`)
    expect(snapshot!.text).toContain(`DAY_${day}_ATTRACTION_DESCRIPTION`)
    expect(snapshot!.text).toContain(`DAY_${day}_HOTEL`)
    expect(snapshot!.text).toContain(`DAY_${day}_HOTEL_ADDRESS`)
    expect(snapshot!.text).toContain(`DAY_${day}_BREAKFAST`)
    expect(snapshot!.text).toContain(`${60 + (day - 1) * 10}分钟`)
    for (const candidate of [1, 2, 3]) {
      expect(snapshot!.text).toContain(`DAY_${day}_LUNCH_CANDIDATE_${candidate}`)
    }
    for (const candidate of [1, 2]) {
      expect(snapshot!.text).toContain(`DAY_${day}_DINNER_CANDIDATE_${candidate}`)
    }
  }
  expect(snapshot!.text).toContain('￥388-520/晚')
  expect(snapshot!.text).toContain('位置线索需要复核')
  expect(snapshot!.text).toContain('DAY_2_ATTRACTION_DESCRIPTION')
  expect(snapshot!.text).not.toContain('本餐核验候选不足')
  expect(snapshot!.text).not.toContain('跨餐次复用')
  expect(snapshot!.text).not.toContain('生成来源与本地知识')
  expect(snapshot!.text).not.toContain('本次生成来源')
  expect(snapshot!.text).not.toContain('未知价格')
  expect(snapshot!.text).not.toContain('unknown')
  expect(snapshot!.text).not.toContain('0元')
  expect(snapshot!.hasInjectedImage).toBe(false)
  expect(snapshot!.activePanelCount).toBe(1)
  expect(snapshot!.activePanelText).toContain(`第${expectedActiveDay}天`)
  expect(snapshot!.hasExportMapContainer).toBe(snapshot!.hasSourceMapCanvas)
  expect(snapshot!.hasExportMapImage).toBe(snapshot!.hasSourceMapCanvas)
  expect(snapshot!.exportMapImageDataUrl).toBe(snapshot!.sourceMapDataUrl)
  if (snapshot!.hasSourceMapCanvas) {
    expect(snapshot!.exportMapImageSize).not.toBeNull()
    expect(snapshot!.exportMapImageSize!.width).toBeGreaterThan(0)
    expect(snapshot!.exportMapImageSize!.height).toBeGreaterThan(0)
  }
  await expect(page.getByTestId('trip-export-container')).toHaveCount(0)
}

test('result hides the internal restaurant allocation rule but keeps useful risks', async ({ page }) => {
  await openResult(
    page,
    null,
    390,
    '位置线索需要复核；该高德POI也以其他名称候选出现，按同一店铺共享全程最多两次的复用上限；步行距离尚未核实',
  )
  const description = page.getByTestId('meal-description')
  await expect(description).toContainText('位置线索需要复核')
  await expect(description).toContainText('步行距离尚未核实')
  await expect(description).not.toContainText('共享全程最多两次')
  await expect(description).not.toContainText('该高德POI也以其他名称候选出现')
})

test('PDF slices prefer safe block boundaries and fall back only for overlong blocks', () => {
  expect(computeExportPageSlices(1000, 300, [140, 290, 540, 800])).toEqual([
    { start: 0, end: 290 },
    { start: 290, end: 540 },
    { start: 540, end: 800 },
    { start: 800, end: 1000 },
  ])
  expect(computeExportPageSlices(900, 300, [250])).toEqual([
    { start: 0, end: 250 },
    { start: 250, end: 550 },
    { start: 550, end: 850 },
    { start: 850, end: 900 },
  ])
  expect(computeExportPageSlices(250, 300, [100, 200])).toEqual([{ start: 0, end: 250 }])
})

test('PDF content height omits only measured outer tail while preserving a short final content block', () => {
  const canvasHeight = 8168
  const pageHeight = 2752
  const contentHeight = computeExportContentHeight(canvasHeight, [2653, 5402, 8089])
  expect(contentHeight).toBe(8089)
  expect(computeExportPageSlices(contentHeight, pageHeight, [2653, 5402, 8089])).toEqual([
    { start: 0, end: 2653 },
    { start: 2653, end: 5402 },
    { start: 5402, end: 8089 },
  ])

  const shortFinalContentHeight = computeExportContentHeight(canvasHeight, [8089, 8168])
  expect(shortFinalContentHeight).toBe(8168)
  expect(computeExportPageSlices(shortFinalContentHeight, pageHeight, [2653, 5402, 8089, 8168])).toEqual([
    { start: 0, end: 2653 },
    { start: 2653, end: 5402 },
    { start: 5402, end: 8089 },
    { start: 8089, end: 8168 },
  ])

  expect(computeExportContentHeight(canvasHeight, [])).toBe(canvasHeight)
  expect(computeExportContentHeight(canvasHeight, [Number.NaN, Number.POSITIVE_INFINITY, 0, -1])).toBe(canvasHeight)
  expect(computeExportContentHeight(canvasHeight, [9000])).toBe(canvasHeight)
})

test('real PNG and PDF downloads include every day without changing the page accordion', async ({ page }, testInfo) => {
  test.setTimeout(120_000)
  const { pageErrors, amapRequestCount } = await openExportResult(page, 390)

  const exportAndCheck = async (format: 'image' | 'pdf', activeDay: number) => {
    const previousCount = await page.evaluate(() => {
      const target = window as Window & { __tripExportSnapshots?: unknown[] }
      return target.__tripExportSnapshots?.length || 0
    })
    const extension = format === 'image' ? 'png' : 'pdf'
    const width = activeDay === 1 ? 390 : 1280
    const outputPath = testInfo.outputPath(`trip-export-${width}-day${activeDay}.${extension}`)
    const { download, bytes } = await exportArtifact(page, format, outputPath)
    await expectExportSnapshot(page, activeDay, previousCount, pageErrors)

    if (format === 'image') {
      expect(download.suggestedFilename()).toMatch(/\.png$/i)
      expect(bytes.byteLength).toBeGreaterThan(10_000)
      expect([...bytes.subarray(0, 8)]).toEqual([137, 80, 78, 71, 13, 10, 26, 10])
      const width = bytes.readUInt32BE(16)
      const height = bytes.readUInt32BE(20)
      expect(width).toBeGreaterThan(0)
      expect(height).toBeGreaterThan(0)
      const decoded = await page.evaluate(source => new Promise<{ width: number; height: number }>((resolve, reject) => {
        const image = new Image()
        image.onload = () => resolve({ width: image.naturalWidth, height: image.naturalHeight })
        image.onerror = () => reject(new Error('Downloaded PNG could not be decoded'))
        image.src = source
      }), `data:image/png;base64,${bytes.toString('base64')}`)
      expect(decoded).toEqual({ width, height })
      return
    }

    expect(download.suggestedFilename()).toMatch(/\.pdf$/i)
    expect(bytes.byteLength).toBeGreaterThan(10_000)
    // This deterministic three-day fixture should not embed tens of MB of raw canvas data.
    expect(bytes.byteLength).toBeLessThan(10 * 1024 * 1024)
    expect(bytes.subarray(0, 5).toString('ascii')).toBe('%PDF-')
    const pdfPageCount = (bytes.toString('latin1').match(/\/Type\s*\/Page\b/g) || []).length
    expect(pdfPageCount).toBeGreaterThan(1)
    expect(bytes.toString('latin1')).toContain('/Subtype /Image')
  }

  await exportAndCheck('image', 1)
  await exportAndCheck('pdf', 1)

  await page.setViewportSize({ width: 1280, height: 960 })
  await page.locator('.days-card .ant-collapse-header').nth(1).click()
  await expect(page.locator('.days-card .ant-collapse-item-active')).toContainText('第2天')
  await exportAndCheck('image', 2)
  await exportAndCheck('pdf', 2)
  expect(amapRequestCount()).toBe(0)
})

test('a real source map canvas is snapshotted into the clone and PNG download', async ({ page }, testInfo) => {
  test.setTimeout(120_000)
  const { pageErrors, amapRequestCount } = await openExportResult(page, 390)
  await expect(page.locator('.map-card .map-alert')).toBeVisible()
  await expect(page.locator('.main-content #amap-container canvas')).toHaveCount(0)
  const expectedMapDataUrl = await page.evaluate(() => {
    const mapContainer = document.querySelector<HTMLElement>('.main-content #amap-container')
    if (!mapContainer) throw new Error('Source map container is missing')
    const canvas = document.createElement('canvas')
    canvas.width = 32
    canvas.height = 16
    const context = canvas.getContext('2d')
    if (!context) throw new Error('Could not create the controlled map canvas')
    context.fillStyle = '#bf405a'
    context.fillRect(0, 0, canvas.width, canvas.height)
    mapContainer.appendChild(canvas)
    return canvas.toDataURL('image/png')
  })
  const previousCount = await page.evaluate(() => {
    const target = window as Window & { __tripExportSnapshots?: unknown[] }
    return target.__tripExportSnapshots?.length || 0
  })
  const { download, bytes } = await exportArtifact(
    page,
    'image',
    testInfo.outputPath('trip-export-map-canvas.png'),
  )
  await expectExportSnapshot(page, 1, previousCount, pageErrors)
  const snapshot = await page.evaluate(() => {
    const target = window as Window & { __tripExportSnapshots?: Array<{
      sourceMapDataUrl: string | null
      exportMapImageDataUrl: string | null
    }> }
    const snapshots = target.__tripExportSnapshots || []
    return snapshots[snapshots.length - 1]
  })
  expect(snapshot?.sourceMapDataUrl).toBe(expectedMapDataUrl)
  expect(snapshot?.exportMapImageDataUrl).toBe(expectedMapDataUrl)
  expect(download.suggestedFilename()).toMatch(/\.png$/i)
  expect(bytes.byteLength).toBeGreaterThan(10_000)
  expect([...bytes.subarray(0, 8)]).toEqual([137, 80, 78, 71, 13, 10, 26, 10])
  const decoded = await page.evaluate(source => new Promise<{ width: number; height: number }>((resolve, reject) => {
    const image = new Image()
    image.onload = () => resolve({ width: image.naturalWidth, height: image.naturalHeight })
    image.onerror = () => reject(new Error('Downloaded map PNG could not be decoded'))
    image.src = source
  }), `data:image/png;base64,${bytes.toString('base64')}`)
  expect(decoded.width).toBeGreaterThan(0)
  expect(decoded.height).toBeGreaterThan(0)
  expect(amapRequestCount()).toBe(0)
})

test('the temporary export container is removed when PNG canvas capture fails', async ({ page }) => {
  await page.addInitScript(() => {
    const state = window as Window & { __failExportCapture?: boolean }
    state.__failExportCapture = false
    document.addEventListener('click', event => {
      const target = event.target
      if (!(target instanceof Element)) return
      if (target.closest('.ant-dropdown-menu-item')?.textContent?.includes('导出为图片')) {
        state.__failExportCapture = true
      }
    }, true)
    const original = HTMLCanvasElement.prototype.getContext
    HTMLCanvasElement.prototype.getContext = new Proxy(original, {
      apply(target, thisArg, args) {
        if (state.__failExportCapture
          && args[0] === '2d'
          && thisArg instanceof HTMLCanvasElement
          && !thisArg.closest('#amap-container')) {
          throw new Error('forced html2canvas canvas context failure')
        }
        return Reflect.apply(target, thisArg, args)
      },
    })
  })
  const { amapRequestCount } = await openExportResult(page, 390)
  let downloadCount = 0
  page.on('download', () => { downloadCount += 1 })

  await page.getByRole('button', { name: /导出行程/ }).click()
  await page.getByRole('menuitem', { name: /导出为图片/ }).click()
  await expect(page.getByText(/导出图片失败: forced html2canvas canvas context failure/)).toBeVisible()
  await expect(page.getByTestId('trip-export-container')).toHaveCount(0)
  expect(downloadCount).toBe(0)
  expect(amapRequestCount()).toBe(0)
})

for (const width of [390, 1280]) {
  test(`selected hotel status and unknown values are accurate at ${width}px`, async ({ page }) => {
    await openResult(page, { status: 'user_selected', name: '重庆江畔酒店' }, width)

    await expect(page.getByTestId('selected-hotel-note')).toContainText('已按你选择的酒店位置安排本次行程')
    await expect(page.getByTestId('preliminary-hotel-note')).toHaveCount(0)
    const details = page.getByTestId('hotel-details')
    await expect(details).toContainText('地址')
    await expect(details).toContainText('重庆市渝中区')
    await expect(details).toContainText('类型')
    await expect(details).toContainText('酒店')
    await expect(details).not.toContainText('价格范围')
    await expect(details).not.toContainText('评分')
    await expect(details).not.toContainText('距离')
    await expect(page.getByTestId('restaurant-entry')).toBeVisible()
    await expect(page.getByRole('button', { name: '✏️ 编辑行程' })).toBeVisible()
    await expect(page.getByRole('button', { name: /导出行程/ })).toBeVisible()
    await expect(page.getByTestId('hotel-entry')).toBeVisible()
  })

  test(`unmarked hotel remains an explicit preliminary suggestion at ${width}px`, async ({ page }) => {
    await openResult(page, null, width)

    await expect(page.getByTestId('preliminary-hotel-note')).toContainText('原计划中的初步住宿建议，不代表 OTA 核查结果')
    await expect(page.getByTestId('selected-hotel-note')).toHaveCount(0)
    const details = page.getByTestId('hotel-details')
    await expect(details).not.toContainText('价格范围')
    await expect(details).not.toContainText('评分')
    await expect(details).not.toContainText('距离')
  })
}

test('saved-trip edits stay temporary, lock server actions, and restore the latest server version', async ({ page }) => {
  const attraction = (name: string, longitude: number) => ({
    name,
    address: '重庆市渝中区',
    location: { longitude, latitude: 29.56 },
    visit_duration: 60,
    description: `${name}介绍`,
    ticket_price: 0,
  })
  const response = (selection: unknown, names: string[], sourceRef: string) => ({
    success: true,
    message: '行程读取成功',
    trip_id: 'r6-temporary',
    data: {
      city: '重庆',
      start_date: '2026-10-01',
      end_date: '2026-10-01',
      weather_info: [],
      overall_suggestions: `建议：${sourceRef}`,
      days: [{
        date: '2026-10-01',
        day_index: 0,
        description: '市区游览',
        transportation: '公共交通',
        accommodation: '重庆江畔酒店',
        hotel: { name: '重庆江畔酒店', address: '重庆市渝中区', type: '酒店', price_range: '', rating: 0, distance: '' },
        attractions: names.map((name, index) => attraction(name, 106.55 + index * 0.01)),
        meals: [],
      }],
    },
    planning: {
      status: 'success', legacy: false, calls_used: 0, call_budget: 1,
      sources: [{ provider: 'test', purpose: 'route', status: 'success', source_ref: sourceRef, call_budget: { limit: 1, used: 0, remaining: 1 } }],
    },
    hotel_selection: selection,
  })

  await page.route('**/api/auth/session', route => jsonRoute(route, { authenticated: true }))
  await page.route('**/health', route => jsonRoute(route, {
    status: 'healthy',
    capabilities: {
      audit_enabled: true,
      readiness_enabled: true,
      restaurant_enabled: true,
      ticket_enabled: true,
      hotel_thin_flow_enabled: false,
    },
  }))
  await page.route('**/api/map/runtime-config', route => jsonRoute(route, missingRuntimeMapConfig))
  await page.route('**/api/trips/r6-temporary/restaurants/current', route => jsonRoute(route, { detail: '没有已保存的餐厅建议' }, 404))
  let tripGets = 0
  let signalRestoreStarted: () => void = () => {}
  let finishRestore: () => void = () => {}
  const restoreStarted = new Promise<void>(resolve => { signalRestoreStarted = resolve })
  const restoreRelease = new Promise<void>(resolve => { finishRestore = resolve })
  await page.route('**/api/trips/r6-temporary', route => {
    tripGets += 1
    if (tripGets === 2) return jsonRoute(route, { detail: { error_code: 'temporarily_unavailable', message: '服务器暂时不可用' } }, 503)
    if (tripGets === 3) {
      signalRestoreStarted()
      return restoreRelease.then(() => jsonRoute(route, response(null, ['服务器最新景点'], 'server-latest')))
    }
    return jsonRoute(route, response({ status: 'user_selected', name: '重庆江畔酒店' }, ['老街景点', '江景景点'], 'server-original'))
  })
  let writeRequests = 0
  page.on('request', request => {
    if (request.url().includes('/api/') && !['GET', 'HEAD', 'OPTIONS'].includes(request.method())) writeRequests += 1
  })

  await page.setViewportSize({ width: 390, height: 900 })
  await page.goto('/trips/r6-temporary')
  await expect(page.locator('.attraction-card').first()).toContainText('老街景点')
  await expect(page.getByTestId('selected-hotel-note')).toBeVisible()
  await expect(page.getByTestId('map-container')).toHaveAttribute('data-attraction-count', '2')

  await page.getByRole('button', { name: '✏️ 编辑行程' }).click()
  await page.getByRole('button', { name: '↓' }).first().click()
  await page.getByRole('button', { name: /完成临时编辑/ }).click()

  await expect(page.getByTestId('temporary-edit-warning')).toContainText('未保存到服务器')
  await expect(page.locator('.attraction-card').first()).toContainText('江景景点')
  for (const id of ['audit-entry', 'readiness-entry', 'restaurant-entry', 'refresh-meals', 'ticket-entry', 'hotel-entry']) {
    await expect(page.getByTestId(id)).toBeDisabled()
  }
  await expect(page.getByRole('button', { name: /导出行程/ })).toBeEnabled()
  expect(writeRequests).toBe(0)

  await page.getByTestId('restore-server-trip').click()
  await expect(page.getByTestId('temporary-restore-error')).toContainText('服务器暂时不可用')
  await expect(page.getByTestId('temporary-edit-warning')).toBeVisible()
  await expect(page.getByTestId('hotel-entry')).toBeDisabled()

  await page.getByTestId('restore-server-trip').click()
  await restoreStarted
  await expect(page.getByRole('button', { name: /编辑行程/ })).toBeDisabled()
  finishRestore()
  await expect(page.locator('.attraction-card').first()).toContainText('服务器最新景点')
  await expect(page.getByTestId('preliminary-hotel-note')).toBeVisible()
  await expect(page.getByTestId('selected-hotel-note')).toHaveCount(0)
  await page.getByTestId('planning-detail').locator('summary').click()
  await page.getByText('查看来源状态').click()
  await expect(page.getByTestId('planning-detail')).toContainText('server-latest')
  await expect(page.getByTestId('map-container')).toHaveAttribute('data-attraction-count', '1')
  await expect(page.getByTestId('temporary-edit-warning')).toHaveCount(0)
  for (const id of ['audit-entry', 'readiness-entry', 'restaurant-entry', 'refresh-meals', 'ticket-entry', 'hotel-entry']) {
    await expect(page.getByTestId(id)).toBeEnabled()
  }
  expect(tripGets).toBe(3)
  expect(writeRequests).toBe(0)
})
