let fallbackCounter = 0

function fillFallbackBytes(bytes: Uint8Array) {
  const timestamp = Date.now()
  fallbackCounter = (fallbackCounter + 1) >>> 0

  for (let index = 0; index < bytes.length; index += 1) {
    const timeByte = (timestamp >>> ((index % 4) * 8)) & 0xff
    const counterByte = (fallbackCounter >>> ((index % 4) * 8)) & 0xff
    bytes[index] = Math.floor(Math.random() * 256) ^ timeByte ^ counterByte
  }
}

/**
 * Generate an RFC 4122 v4-shaped request identifier.
 *
 * `crypto.randomUUID()` is unavailable in several mobile browsers when the app
 * is opened over plain LAN HTTP. `getRandomValues()` is used when possible and
 * the final fallback is sufficient for request idempotency (not for secrets).
 */
export function createRequestId(): string {
  const cryptoApi = globalThis.crypto

  if (typeof cryptoApi?.randomUUID === 'function') {
    return cryptoApi.randomUUID()
  }

  const bytes = new Uint8Array(16)
  if (typeof cryptoApi?.getRandomValues === 'function') {
    cryptoApi.getRandomValues(bytes)
  } else {
    fillFallbackBytes(bytes)
  }

  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80

  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0'))
  return `${hex.slice(0, 4).join('')}-${hex.slice(4, 6).join('')}-${hex.slice(6, 8).join('')}-${hex.slice(8, 10).join('')}-${hex.slice(10).join('')}`
}

export function createIdempotencyKey(prefix: string): string {
  return `${prefix}-${createRequestId()}`
}
