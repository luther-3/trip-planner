import { resolve, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import vue from '@vitejs/plugin-vue'
import { defineConfig, type Plugin } from 'vite'

const frontendRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const blockedResponse = JSON.stringify({
  detail: {
    error_code: 'qa_request_blocked',
    message: '未模拟的QA请求已阻断',
  },
})

export interface QaRequestLike { url?: string }
export interface QaResponseLike {
  writeHead(statusCode: number, headers: Record<string, string>): void
  end(body?: string): void
}

/** Deterministic fail-closed guard for source QA; it never proxies to a backend. */
export function guardUnmockedApiRequest(
  request: QaRequestLike,
  response: QaResponseLike,
  next: () => void,
): void {
  const pathname = (request.url ?? '').split('?', 1)[0]
  if (
    pathname !== '/health'
    && pathname !== '/api'
    && !pathname.startsWith('/api/')
    && pathname !== '/_AMapService'
    && !pathname.startsWith('/_AMapService/')
  ) {
    next()
    return
  }

  response.writeHead(503, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
  })
  response.end(blockedResponse)
}

export function qaApiGuardPlugin(): Plugin {
  return {
    name: 'planning-request-qa-api-guard',
    configureServer(server) {
      server.middlewares.use((request, response, next) => {
        guardUnmockedApiRequest(request, response, next)
      })
    },
  }
}

export default defineConfig({
  plugins: [vue(), qaApiGuardPlugin()],
  envDir: false,
  resolve: {
    alias: {
      '@': resolve(frontendRoot, 'src'),
    },
  },
  server: {
    host: '127.0.0.1',
    port: 5192,
    strictPort: true,
  },
})
