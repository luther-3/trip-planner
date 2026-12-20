import { isolatedOrigin } from './playwright-qa.ts'

// These ports are contracts with backend/tests/*_real_server.py. M4 is a
// download + offline restore; mobile uses a separately prepared throwaway app.
const fixtures = {
  m1: { file: 'mobile-m1-real', port: 8137 },
  m2: { file: 'mobile-m2-real', port: 8137 },
  m3: { file: 'mobile-m3-real', port: 8137 },
  m4: { file: 'mobile-m4-real', port: null },
  m5: { file: 'mobile-m5-real', port: 8140 },
  m6: { file: 'planning-m6-real', port: 8146 },
  // The inbox test writes data. Never send it through the dev server's proxy.
  mobile: { file: 'mobile-real', port: 8139 },
}

export function realFixture(expected?: keyof typeof fixtures, env = process.env) {
  const suite = env.E2E_REAL_SUITE
  if (!suite || !Object.hasOwn(fixtures, suite) || (expected && expected !== suite)) {
    throw new Error('Set E2E_REAL_SUITE to the matching isolated fixture: m1, m2, m3, m4, m5, m6 or mobile.')
  }
  const { file, port } = fixtures[suite as keyof typeof fixtures]
  const baseURL = isolatedOrigin(env.E2E_BASE_URL)
  if (port && baseURL !== `http://127.0.0.1:${port}`) {
    throw new Error(`Fixture ${suite} requires E2E_BASE_URL=http://127.0.0.1:${port}.`)
  }
  const additionalOrigin = port === 8137 ? 'http://127.0.0.1:8138'
    : suite === 'm4' ? isolatedOrigin(env.E2E_RESTORE_BASE_URL ?? baseURL) : undefined
  return { baseURL, additionalOrigin, testMatch: `**/${file}.spec.ts` }
}
