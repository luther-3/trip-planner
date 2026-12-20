import { sourceQa } from './playwright-qa.ts'

export default sourceQa(
  ['**/session-guard.spec.ts', '**/mobile-m4-journal.spec.ts'],
  Number(process.env.SESSION_GUARD_QA_PORT || 5197),
)
