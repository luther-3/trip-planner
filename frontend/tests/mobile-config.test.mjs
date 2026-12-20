import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

const nativeConfigs = [
  ['Android', new URL('../android/app/src/main/assets/capacitor.config.json', import.meta.url)],
  ['iOS', new URL('../ios/App/App/capacitor.config.json', import.meta.url)]
]

for (const [platform, url] of nativeConfigs) {
  test(`${platform} package uses the app identity and disables Capacitor bridge logs`, async () => {
    const config = JSON.parse(await readFile(url, 'utf8'))
    assert.equal(config.appId, 'com.tripplanner.companion')
    assert.equal(config.appName, '行旅计划')
    assert.equal(config.loggingBehavior, 'none')
    assert.equal(config.server?.url, undefined, 'native app must load its bundled local assets')
  })
}

test('Android permits HTTP origins and iOS declares its local-network exception', async () => {
  const androidManifest = await readFile(new URL('../android/app/src/main/AndroidManifest.xml', import.meta.url), 'utf8')
  const iosInfo = await readFile(new URL('../ios/App/App/Info.plist', import.meta.url), 'utf8')
  assert.match(androidManifest, /android:usesCleartextTraffic="true"/)
  assert.match(iosInfo, /<key>NSAllowsLocalNetworking<\/key>\s*<true\s*\/>/)
  assert.match(iosInfo, /<key>NSLocalNetworkUsageDescription<\/key>/)
})
