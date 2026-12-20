const test = require('node:test')
const assert = require('node:assert/strict')

const {
  isTrustedManagerIpc,
  isAllowedNavigation,
  managerWebPreferences,
  businessWebPreferences,
} = require('../src/security')

test('manager IPC accepts only the exact local manager main frame and webContents', () => {
  const contents = { id: 17 }
  const mainFrame = { url: 'trip-manager://app/', parent: null }
  const context = {
    managerContents: contents,
    managerOrigin: 'trip-manager://app',
    mainFrame,
  }
  assert.equal(isTrustedManagerIpc({ sender: contents, senderFrame: mainFrame }, context), true)
  assert.equal(isTrustedManagerIpc({ sender: { id: 17 }, senderFrame: mainFrame }, context), false)
  assert.equal(isTrustedManagerIpc({ sender: contents, senderFrame: { ...mainFrame, parent: {} } }, context), false)
  assert.equal(isTrustedManagerIpc({ sender: contents, senderFrame: { ...mainFrame, url: 'https://evil.invalid/' } }, context), false)
  assert.equal(isTrustedManagerIpc({ sender: contents, senderFrame: null }, context), false)
})

test('manager and business navigation stay on their exact intended origin', () => {
  assert.equal(isAllowedNavigation('trip-manager://app/', 'trip-manager://app'), true)
  assert.equal(isAllowedNavigation('trip-manager://app/settings', 'trip-manager://app'), true)
  assert.equal(isAllowedNavigation('https://example.com', 'trip-manager://app'), false)
  assert.equal(isAllowedNavigation('http://127.0.0.1:8791/trips', 'http://127.0.0.1:8791'), true)
  assert.equal(isAllowedNavigation('http://127.0.0.1:8000/', 'http://127.0.0.1:8791'), false)
  assert.equal(isAllowedNavigation('javascript:alert(1)', 'trip-manager://app'), false)
})

test('only the local manager receives narrow preload; business page gets no preload', () => {
  const manager = managerWebPreferences('D:\\desktop\\preload.js')
  const business = businessWebPreferences()

  assert.equal(manager.nodeIntegration, false)
  assert.equal(manager.contextIsolation, true)
  assert.equal(manager.sandbox, true)
  assert.equal(manager.webSecurity, true)
  assert.equal(manager.preload, 'D:\\desktop\\preload.js')
  assert.equal(Object.hasOwn(business, 'preload'), false)
  assert.equal(business.nodeIntegration, false)
  assert.equal(business.contextIsolation, true)
  assert.equal(business.sandbox, true)
  assert.equal(business.webSecurity, true)
})
