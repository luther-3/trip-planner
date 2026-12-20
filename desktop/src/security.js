const path = require('node:path')

function normalizeOrigin(value) {
  try {
    const url = new URL(value)
    if (!url.protocol || !url.host || url.username || url.password) return null
    return `${url.protocol}//${url.host}`
  } catch {
    return null
  }
}

function isTrustedManagerIpc(event, { managerContents, managerOrigin, mainFrame }) {
  if (!event || event.sender !== managerContents || !event.senderFrame) return false
  if (event.senderFrame !== mainFrame) return false
  if (event.senderFrame.parent !== null) return false
  return normalizeOrigin(event.senderFrame.url) === managerOrigin
}

function isAllowedNavigation(target, expectedOrigin) {
  const targetOrigin = normalizeOrigin(target)
  return Boolean(targetOrigin && targetOrigin === expectedOrigin)
}

function managerWebPreferences(preloadPath) {
  return {
    preload: path.resolve(preloadPath),
    nodeIntegration: false,
    contextIsolation: true,
    sandbox: true,
    webSecurity: true,
  }
}

function businessWebPreferences() {
  return {
    nodeIntegration: false,
    contextIsolation: true,
    sandbox: true,
    webSecurity: true,
  }
}

function safeProtocolCsp() {
  return [
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self'",
    "img-src 'self' data:",
    "connect-src 'self'",
    "base-uri 'none'",
    "object-src 'none'",
    "frame-ancestors 'none'",
  ].join('; ')
}

module.exports = {
  normalizeOrigin,
  isTrustedManagerIpc,
  isAllowedNavigation,
  managerWebPreferences,
  businessWebPreferences,
  safeProtocolCsp,
}
