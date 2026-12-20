import { expect, test } from '@playwright/test'

for (const width of [360, 390, 768]) {
  test(`progressive hotel list and shortlist stay usable at ${width}px`, async ({ page }) => {
    await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
    await page.route('**/api/hotel-list-batches/batch-mobile', route => route.fulfill({ json: {
      id: 'batch-mobile', session_id: 'session-mobile', source_platform: 'ctrip', status: 'partial', coverage_digest: 'coverage-digest',
      asset_count: 2, slice_count: 4, failed_slice_count: 1, observation_count: 8,
      issues: [{ id: 'issue-mobile', issue_kind: 'truncated_card', status: 'open', details_json: '{}' }]
    } }))
    await page.route('**/api/hotel-list-batches/batch-mobile/candidates', route => route.fulfill({ json: { items: [
      { id: 'candidate-1', logical_key: 'hotel:1', resolution_status: 'resolved', status: 'usable', data: { hotel_name: '山城酒店', visible_start_price_minor: 68000 } }
    ] } }))
    await page.route('**/api/hotel-list-batches/batch-mobile/shortlists/latest', route => route.fulfill({ json: { id: 'shortlist-mobile', batch_id: 'batch-mobile', candidate_digest: 'digest', kind: 'auto_draft', confirmed: false, entries: [] } }))
    await page.route('**/api/hotel-list-batches/batch-mobile/accept-partial', route => route.fulfill({ json: { status: 'accepted', created: true } }))
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/hotel-list-batches/batch-mobile')
    await expect(page.getByRole('heading', { name: '列表识别与覆盖' })).toBeVisible()
    await expect(page.getByText('列表起价信号 ¥680')).toBeVisible()
    const accept = page.getByRole('button', { name: '接受覆盖风险并继续' })
    expect((await accept.boundingBox())?.height).toBeGreaterThanOrEqual(44)
    await accept.click()
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
  })
}

for (const width of [360, 390, 768]) {
  test(`hotel slice evidence review stays usable and can dismiss at ${width}px`, async ({ page }) => {
    await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
    const sourceSlice = { slice_id: 'slice-evidence', asset_sequence: 0, slice_sequence: 2, y_start: 3200, y_end: 4800, pixel_width: 1080, pixel_height: 1600, candidate_names: ['重庆饭店', '山城酒店'] }
    await page.route('**/api/hotel-list-batches/batch-evidence', route => route.fulfill({ json: {
      id: 'batch-evidence', session_id: 'session-evidence', source_platform: 'ctrip', status: 'review_required', coverage_digest: 'digest',
      asset_count: 1, slice_count: 4, failed_slice_count: 0, observation_count: 3,
      issues: [{ id: 'issue-evidence', issue_kind: 'truncated_card', target_kind: 'slice', target_id: 'slice-evidence', status: 'open', details_json: '{"completeness":"bottom_cut"}', source_slice: sourceSlice }]
    } }))
    await page.route('**/api/hotel-list-batches/batch-evidence/candidates', route => route.fulfill({ json: { items: [] } }))
    await page.route('**/api/hotel-list-batches/batch-evidence/shortlists/latest', route => route.fulfill({ json: {} }))
    await page.route('**/api/hotel-list-batches/batch-evidence/slices/slice-evidence/image', route => route.fulfill({ status: 200, contentType: 'image/png', body: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=', 'base64') }))
    let payload: Record<string, unknown> | undefined
    await page.route('**/api/hotel-list-issues/issue-evidence/resolve', route => { payload = route.request().postDataJSON(); return route.fulfill({ json: { issue_status: 'dismissed' } }) })
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/hotel-list-batches/batch-evidence')
    await expect(page.getByRole('img', { name: '问题来源切片预览' })).toBeVisible()
    await expect(page.getByText('来源图片：第 1 张')).toBeVisible()
    await expect(page.getByText('已识别酒店：重庆饭店、山城酒店')).toBeVisible()
    await page.getByRole('button', { name: '相邻切片已有完整卡，忽略此问题' }).click()
    await expect.poll(() => payload?.dismissed).toBe(true)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
  })
}

test('property match keeps explicit selection and payload on mobile', async ({ page }) => {
  await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
  await page.route('**/api/hotel-list-batches/batch-property', route => route.fulfill({ json: {
    id: 'batch-property', session_id: 'session-property', source_platform: 'ctrip', status: 'review_required', coverage_digest: 'digest', asset_count: 1, slice_count: 1, failed_slice_count: 0, observation_count: 1,
    issues: [{ id: 'issue-property', issue_kind: 'property_match', target_kind: 'candidate', target_id: 'candidate-property', status: 'open', details_json: '{"property_options":[{"id":"property-1","canonical_name":"山城酒店","canonical_address":"重庆市渝中区"}]}' }]
  } }))
  await page.route('**/api/hotel-list-batches/batch-property/candidates', route => route.fulfill({ json: { items: [] } }))
  await page.route('**/api/hotel-list-batches/batch-property/shortlists/latest', route => route.fulfill({ json: {} }))
  let payload: Record<string, unknown> | undefined
  await page.route('**/api/hotel-list-issues/issue-property/resolve', route => { payload = route.request().postDataJSON(); return route.fulfill({ json: { issue_status: 'resolved' } }) })
  await page.setViewportSize({ width: 390, height: 900 })
  await page.goto('/hotel-list-batches/batch-property')
  await page.getByLabel('选择匹配物业').selectOption('property-1')
  await page.getByRole('button', { name: '确认物业匹配' }).click()
  await expect.poll(() => payload?.property_id).toBe('property-1')
  expect(payload?.dismissed).toBe(false)
})

test('shortlist supports confirm replace detail images proposal adoption and decision', async ({ page }) => {
  await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
  const entries = [1,2,3].map(index => ({ id:`entry-${index}`,candidate_id:`candidate-${index}`,property_id:`property-${index}`,candidate_summary:{hotel_name:`酒店${index}`},slot:`core_${index}`,position:index,reason_codes_json:'["commute_core"]',metrics_json:'{}' }))
  await page.route('**/api/hotel-shortlists/shortlist-mobile/progress', route => route.fulfill({ json: { id:'shortlist-mobile',batch_id:'batch-mobile',candidate_digest:'digest',kind:'auto_draft',confirmed:false,entries,session_id:'session-mobile',trip_id:'trip-mobile',completed_import_ids:['i1','i2','i3'],replacement_candidates:[{candidate_id:'candidate-4',property_id:'property-4',hotel_name:'酒店4'}],items:[] } }))
  await page.route('**/api/hotel-shortlists/shortlist-mobile/confirm', route => route.fulfill({ json: { confirmation_id:'confirmation' } }))
  await page.route('**/api/hotel-shortlists/shortlist-mobile/replace', route => route.fulfill({ json: { shortlist_id:'override' } }))
  await page.route('**/api/hotel-shortlists/shortlist-mobile/candidates/candidate-1/detail-imports/images', route => route.fulfill({ status:202,json:{import_id:'detail',status:'received'} }))
  await page.route('**/api/hotel-sessions/session-mobile/decisions', route => route.fulfill({ status:202,json:{decision_id:'decision-mobile',status:'queued',reused:false} }))
  await page.setViewportSize({ width:390,height:900 });await page.goto('/hotel-shortlists/shortlist-mobile')
  await expect(page.getByRole('heading',{name:'酒店1'})).toBeVisible();await page.getByRole('button',{name:'确认这组候选'}).click()
  await page.getByRole('button',{name:'替换并创建新版本'}).click()
  await page.getByLabel('详情截图').setInputFiles({name:'detail.png',mimeType:'image/png',buffer:Buffer.from('image')})
  await page.getByRole('button',{name:'上传最多三张详情截图'}).click()
  await page.getByRole('button',{name:'运行现有正式酒店决策'}).click();await expect(page).toHaveURL(/decision-mobile/)
})

test('proposal requires explicit adoption', async ({ page }) => {
  await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated:true } }))
  await page.route('**/api/hotel-shortlists/proposal/progress', route => route.fulfill({ json:{id:'proposal',batch_id:'batch',candidate_digest:'digest',kind:'proposal',confirmed:false,entries:[],completed_import_ids:[],replacement_candidates:[],items:[]} }))
  let adopted=false;await page.route('**/api/hotel-shortlists/proposal/adopt', route => {adopted=true;return route.fulfill({json:{confirmation_id:'adopted'}})})
  await page.goto('/hotel-shortlists/proposal')
  await page.getByRole('button', { name: '显式采纳建议' }).click()
  await expect.poll(() => adopted).toBe(true)
})

test('ordinary replacement error does not trigger protected retry', async ({ page }) => {
  await page.route('**/api/auth/session', route => route.fulfill({json:{authenticated:true}}));const entry={id:'e1',candidate_id:'c1',property_id:'p1',candidate_summary:{hotel_name:'酒店1'},slot:'core_1',position:1,reason_codes_json:'["commute_core"]',metrics_json:'{}'};
  await page.route('**/api/hotel-shortlists/error/progress',route=>route.fulfill({json:{id:'error',batch_id:'b',candidate_digest:'digest',kind:'auto_draft',confirmed:true,entries:[entry],completed_import_ids:[],replacement_candidates:[{candidate_id:'c2',property_id:'p2',hotel_name:'酒店2'}],items:[]}}));let calls=0,dialogs=0;page.on('dialog',async d=>{dialogs++;await d.dismiss()});await page.route('**/api/hotel-shortlists/error/replace',route=>{calls++;return route.fulfill({status:409,json:{detail:{error_code:'hotel_shortlist_conflict'}}})});await page.goto('/hotel-shortlists/error');await page.getByRole('button',{name:'替换并创建新版本'}).click();await page.waitForTimeout(200);expect(calls).toBe(1);expect(dialogs).toBe(0)
})

test('saved trip exposes partial trusted planning sources on mobile', async ({ page }) => {
  let photoCalls = 0
  await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
  await page.route('**/api/trips/trusted-trip', route => route.fulfill({ json: {
    success: true,
    trip_id: 'trusted-trip',
    data: {
      city: '重庆', start_date: '2026-09-01', end_date: '2026-09-01', weather_info: [], overall_suggestions: '测试',
      days: [{
        date: '2026-09-01', day_index: 0, description: '可信景点', transportation: '轨道交通', accommodation: '待选', meals: [],
        attractions: [{ name: '解放碑', address: '重庆市渝中区', location: { longitude: 106.57, latitude: 29.56 }, visit_duration: 90, description: '测试' }],
      }],
    },
    planning: {
      run_id: 'planning-run', status: 'partial', legacy: false, call_budget: 2, calls_used: 2,
      sources: [
        { provider: 'amap', purpose: 'attractions', status: 'success', source_ref: 'amap:poi-search:重庆', captured_at: '2026-09-09T00:00:00+00:00', call_budget: { limit: 2, used: 1, remaining: 1 }, missing: [] },
        { provider: 'amap', purpose: 'weather', status: 'partial', source_ref: null, captured_at: null, call_budget: { limit: 2, used: 2, remaining: 0 }, error_code: 'amap_weather_partial', missing: ['2026-09-01'] },
      ],
    },
  } }))
  await page.route('**/api/poi/photo**', route => { photoCalls += 1; return route.abort() })
  await page.setViewportSize({ width: 390, height: 900 })
  await page.goto('/trips/trusted-trip')
  await page.getByTestId('planning-detail').locator('summary').click()
  await expect(page.locator('#planning-sources')).toContainText('本次生成来源')
  await expect(page.getByText('本次行程已生成，但部分动态来源不可用；缺失信息保持为未知。')).toBeVisible()
  await expect(page.getByText('外部调用：2/2')).toBeVisible()
  await page.getByText('查看来源状态').click()
  await expect(page.getByText('amap_weather_partial')).toBeVisible()
  expect(photoCalls).toBe(0)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
})

test('saved trip exposes expandable local knowledge evidence on mobile', async ({ page }) => {
  await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
  await page.route('**/health', route => route.fulfill({ json: { status: 'healthy', capabilities: { hotel_thin_flow_enabled: false } } }))
  await page.route('**/api/trips/knowledge-trip', route => route.fulfill({ json: {
    success: true,
    trip_id: 'knowledge-trip',
    data: {
      city: '重庆', start_date: '2026-09-01', end_date: '2026-09-01', weather_info: [],
      overall_suggestions: '夜景值得看',
      days: [{
        date: '2026-09-01', day_index: 0, description: '测试', transportation: '轨道交通',
        accommodation: '待选', meals: [],
        attractions: [{ name: '解放碑', address: '重庆市渝中区', location: { longitude: 106.57, latitude: 29.56 }, visit_duration: 90, description: '测试' }],
      }],
    },
    planning: {
      run_id: 'knowledge-run', status: 'success', legacy: false, call_budget: 3, calls_used: 3,
      considered_claim_ids: ['claim-attraction', 'claim-tip'],
      knowledge: {
        city: '重庆', considered_claim_ids: ['claim-attraction', 'claim-tip'], considered_count: 2, used_count: 1,
        used_claim_refs: [{ claim_id: 'claim-attraction', entity_type: 'attraction', entity_id: 'entity-attraction', entity_name: '解放碑', predicate: 'recommendation_reason', evidence_text: '夜景值得看', source_url: 'https://example.com/knowledge', target_pointer: '/days/0/attractions/0', usage: 'used', usage_basis: 'entity_recall' }],
      },
      sources: [],
    },
  } }))
  await page.route('**/api/poi/photo**', route => route.fulfill({ json: { data: { photo_url: null } } }))
  await page.setViewportSize({ width: 390, height: 900 })
  await page.goto('/trips/knowledge-trip')
  await page.getByTestId('planning-detail').locator('summary').click()
  await expect(page.locator('#planning-sources')).toContainText('本地知识')
  await expect(page.getByText('已考虑 2 条，已采用 1 条')).toBeVisible()
  await expect(page.getByText('本地知识召回', { exact: true })).toBeVisible()
  await page.getByText('查看本地知识依据').click()
  await expect(page.getByText('夜景值得看').first()).toBeVisible()
  await expect(page.getByText('仅用于召回景点，原声明内容未作为已核查事实。').first()).toBeVisible()
  await page.getByText('查看已采用的本地知识').click()
  await expect(page.getByText('解放碑').last()).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
})

const hotelTrip = {
  city: '杭州', start_date: '2026-09-01', end_date: '2026-09-03', days: [], overall_suggestions: '测试'
}

async function mockHotelApis(page: import('@playwright/test').Page) {
  await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
  await page.route('**/api/trips/trip-mobile', route => route.fulfill({ json: { data: hotelTrip } }))
  await page.route('**/api/trips/trip-mobile/hotel-sessions', route => route.fulfill({
    status: 202, json: { session_id: 'session-mobile', trip_version_id: 'version-mobile', status: 'queued', reused: false }
  }))
  await page.route('**/api/hotel-sessions/session-mobile', route => route.fulfill({ json: {
    id: 'session-mobile', trip_id: 'trip-mobile', trip_version_id: 'version-mobile', status: 'ready',
    context: { check_in_date: '2026-09-01', check_out_date: '2026-09-03', adults: 2, children: 0, rooms: 1, currency: 'CNY', max_total_price_minor: 200000, transportation: 'public_transit', center_preference: true },
    recommended_areas: [{ id: 'area-1', name: '西湖东侧', center_longitude: 120.1, center_latitude: 30.2, radius_meters: 1500, selection_status: 'proposed', source_kind: 'amap' }],
    discovered_hotels: [{ name: '待查酒店' }], capabilities: { text_import: true, image_import: false }
  } }))
}

for (const width of [360, 390, 768]) {
  test(`hotel workspace is usable without horizontal overflow at ${width}px`, async ({ page }) => {
    await page.addInitScript(() => {
      Object.defineProperty(Crypto.prototype, 'randomUUID', { configurable: true, value: undefined })
    })
    await mockHotelApis(page)
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/trips/trip-mobile/hotels')
    await expect(page.getByRole('heading', { name: '挑选酒店' })).toBeVisible()
    const start = page.getByRole('button', { name: '开始筛选酒店' })
    expect((await start.boundingBox())?.height).toBeGreaterThanOrEqual(44)
    await start.click()
    await expect(page.getByText('西湖东侧')).toBeVisible()
    await expect(page.getByText('当前未启用 OCR，仍可直接粘贴文字。')).toBeVisible()
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
  })
}

test('saved trip uses full-width attraction cards and edit fields at 360px', async ({ page }) => {
  await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
  await page.route('**/api/trips/trip-mobile', route => route.fulfill({ json: { data: {
    ...hotelTrip,
    city: '重庆',
    weather_info: [],
    days: [{
      date: '2026-09-01', day_index: 0, description: '山城步行游览', transportation: '轨道交通', accommodation: '市中心', meals: [],
      attractions: [
        { name: '重庆中国三峡博物馆', address: '重庆市渝中区人民路236号', location: { longitude: 106.55, latitude: 29.56 }, visit_duration: 120, description: '了解重庆历史与三峡文化。' },
        { name: '洪崖洞', address: '重庆市渝中区嘉陵江滨江路88号', location: { longitude: 106.58, latitude: 29.56 }, visit_duration: 90, description: '傍晚观赏山城立体夜景。' }
      ]
    }]
  } } }))
  await page.route('**/api/poi/photo**', route => route.fulfill({ json: { data: { photo_url: null } } }))
  await page.setViewportSize({ width: 360, height: 900 })
  await page.goto('/trips/trip-mobile')
  await expect(page.getByText('重庆中国三峡博物馆', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '✏️ 编辑行程' }).click()

  const cards = page.locator('.attraction-card')
  await expect(cards).toHaveCount(2)
  const firstCard = await cards.first().boundingBox()
  const addressInput = await page.locator('.attraction-edit-form input').first().boundingBox()
  expect(firstCard?.width).toBeGreaterThan(280)
  expect(addressInput?.width).toBeGreaterThan(250)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
})

test('saved trip hotel entry is disabled while editing and legacy hotel is labelled', async ({ page }) => {
  await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
  await page.route('**/api/trips/trip-mobile', route => route.fulfill({ json: { data: {
    ...hotelTrip,
    days: [{ date: '2026-09-01', day_index: 0, description: '测试', transportation: '公交', accommodation: '初步建议', attractions: [], meals: [], hotel: { name: '旧酒店', address: '杭州', type: '经济', price_range: '¥300', rating: 4.5, distance: '近' } }]
  } } }))
  await page.setViewportSize({ width: 390, height: 900 })
  await page.goto('/trips/trip-mobile')
  const hotelButton = page.getByRole('button', { name: '🏨 挑选酒店' })
  await expect(hotelButton).toBeEnabled()
  await page.getByRole('button', { name: '✏️ 编辑行程' }).click()
  await expect(hotelButton).toBeDisabled()
  await expect(page.getByText('原计划中的初步住宿建议，不代表 OTA 核查结果')).toBeVisible()
})

test('hotel import property review closes on mobile and returns for reconfirmation', async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(Crypto.prototype, 'randomUUID', { configurable: true, value: undefined })
  })
  await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
  await page.route('**/api/hotel-imports/import-mobile', route => route.fulfill({ json: {
    id: 'import-mobile', session_id: 'session-mobile', status: 'review_required', source_platform: 'ctrip',
    context: { check_in_date: '2026-09-01', check_out_date: '2026-09-03', adults: 2, children: 0, rooms: 1, currency: 'CNY', max_total_price_minor: 200000, transportation: 'public_transit', center_preference: true },
    extraction_artifact_id: 'artifact-mobile', assets: [], draft_rows: [{ hotel_name: '未映射酒店', address: '杭州', displayed_price_minor: 80000, price_scope: 'stay_total_all_rooms', tax_status: 'included', availability: 'available', source_offer_ref: 'source-mobile' }]
  } }))
  await page.route('**/api/hotel-imports/import-mobile/confirm', route => route.fulfill({ status: 201, json: { snapshot_ids: [], review_required: [0], excluded: [] } }))
  let resolved = false
  await page.route('**/api/hotel-reviews', route => route.fulfill({ json: resolved ? [] : [{ id: 'review-mobile', issue_kind: 'property_match', target_kind: 'hotel_property', target_id: 'property-mobile', details_json: '{"hotel_name":"未映射酒店"}', status: 'open', updated_at: 'version-1' }] }))
  await page.route('**/api/hotel-reviews/review-mobile/resolve', route => { resolved = true; return route.fulfill({ json: { status: 'resolved' } }) })
  await page.setViewportSize({ width: 360, height: 900 })
  await page.goto('/hotel-imports/import-mobile/review')
  await page.getByRole('button', { name: '整批确认' }).click()
  await expect(page).toHaveURL(/\/hotel-reviews/)
  await page.getByLabel('经度').fill('120.1')
  await page.getByLabel('纬度').fill('30.2')
  await page.getByRole('button', { name: '确认物业与坐标' }).click()
  await expect(page.getByText('没有待审核项')).toBeVisible()
  await expect(page.getByText('返回报价重新确认')).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
})
