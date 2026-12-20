import { fileURLToPath } from 'node:url'
import { defineConfig } from '@playwright/test'

const frontendRoot = fileURLToPath(new URL('../', import.meta.url))

export function isolatedOrigin(value: string | undefined): string {
  const port = Number(/^http:\/\/127\.0\.0\.1:([1-9]\d{3,4})$/.exec(value ?? '')?.[1])
  if (!Number.isInteger(port) || port < 1024 || port > 65535 || port === 8000) {
    throw new Error('Specify an isolated http://127.0.0.1:<port> origin (1024–65535, never 8000).')
  }
  return `http://127.0.0.1:${port}`
}

export function qaBrowser(baseURL: string, additionalOrigin?: string) {
  // Even a new context or route.continue() must not reach the real SDK, the
  // developer backend or the LAN. Remove Chromium's implicit loopback bypass
  // before allowing just the fixture ports. Page-level SDK stubs still work.
  const allowed = [baseURL, additionalOrigin].filter(Boolean).map(url => new URL(isolatedOrigin(url)).host)
  return {
    baseURL,
    browserName: 'chromium' as const,
    serviceWorkers: 'block' as const,
    launchOptions: {
      executablePath: process.env.E2E_BROWSER || undefined,
      args: [
        '--proxy-server=http://127.0.0.1:1',
        `--proxy-bypass-list=<-loopback>;${allowed.join(';')}`,
        '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
      ],
    },
  }
}

export function sourceQa(testMatch?: string | string[], port = 5192) {
  const origin = isolatedOrigin(`http://127.0.0.1:${port}`)
  // M4 opens independent browser contexts and needs an absolute URL. Do not
  // inherit an unrelated E2E_BASE_URL from a previous real integration run.
  process.env.E2E_BASE_URL = origin
  return defineConfig({
    testDir: fileURLToPath(new URL('./e2e', import.meta.url)),
    testMatch,
    testIgnore: '**/*-real.spec.ts',
    workers: testMatch ? 1 : 2,
    timeout: 30_000,
    reporter: 'line',
    use: qaBrowser(origin),
    webServer: {
      command: `npm run dev -- --config tests/vite-qa.config.ts --host 127.0.0.1 --port ${port} --strictPort`,
      cwd: frontendRoot,
      port,
      reuseExistingServer: false,
      timeout: 30_000,
    },
  })
}
