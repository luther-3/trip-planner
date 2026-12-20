import { expect, test } from '@playwright/test'

const APP_ORIGIN = process.env.E2E_BASE_URL || 'http://127.0.0.1:5182'

function makeUtf8FilesystemFixture() {
  const files = new Map<string, { text: string | null; base64: string | null; size: number }>()
  const directories = new Set<string>()
  let failNextCompletedJournalWrite = false
  const keyFor = (path: string, directory: unknown) => `${String(directory)}:${path}`
  const missing = () => Object.assign(new Error('File does not exist'), { code: 'ENOENT' })
  const addDirectoryTree = (path: string) => {
    const parts = path.split('/')
    let current = parts[0]!
    directories.add(current)
    for (const part of parts.slice(1)) {
      current = `${current}/${part}`
      directories.add(current)
    }
  }

  return {
    filesystem: {
      async stat({ path, directory }: { path: string; directory: unknown }) {
        const key = keyFor(path, directory)
        const file = files.get(key)
        if (file) return { type: 'file', size: file.size }
        if (directories.has(key) || [...files.keys()].some(item => item.startsWith(`${key}/`)) ||
            [...directories].some(item => item.startsWith(`${key}/`))) return { type: 'directory', size: 0 }
        throw missing()
      },
      async mkdir({ path, directory }: { path: string; directory: unknown }) {
        addDirectoryTree(keyFor(path, directory))
      },
      async readdir({ path, directory }: { path: string; directory: unknown }) {
        const parent = keyFor(path, directory)
        if (!directories.has(parent)) throw missing()
        const prefix = `${parent}/`
        const children = new Map<string, string>()
        for (const key of directories) {
          if (!key.startsWith(prefix)) continue
          const remainder = key.slice(prefix.length)
          if (remainder) children.set(remainder.split('/')[0]!, 'directory')
        }
        for (const key of files.keys()) {
          if (!key.startsWith(prefix)) continue
          const remainder = key.slice(prefix.length)
          if (remainder) children.set(remainder.split('/')[0]!, remainder.includes('/') ? 'directory' : 'file')
        }
        return { files: [...children].map(([name, type]) => ({ name, type })) }
      },
      async writeFile(options: { path: string; directory: unknown; data: string; encoding?: string }) {
        const utf8 = String(options.encoding ?? '').toLowerCase().replaceAll('-', '') === 'utf8'
        if (utf8 && failNextCompletedJournalWrite && options.path.includes('/journal/')) {
          let entry: unknown
          try { entry = JSON.parse(options.data) as unknown } catch { entry = null }
          if (entry && typeof entry === 'object' && (entry as { state?: unknown }).state === 'completed') {
            failNextCompletedJournalWrite = false
            throw Object.assign(new Error('Injected interruption after receipt persistence'), { code: 'EIO' })
          }
        }
        const key = keyFor(options.path, options.directory)
        const parent = key.slice(0, key.lastIndexOf('/'))
        addDirectoryTree(parent)
        if (utf8) {
          files.set(key, { text: options.data, base64: null, size: new TextEncoder().encode(options.data).byteLength })
        } else {
          const binary = atob(options.data)
          files.set(key, { text: null, base64: options.data, size: binary.length })
        }
        return { uri: key }
      },
      async readFile(options: { path: string; directory: unknown; encoding?: string }) {
        const file = files.get(keyFor(options.path, options.directory))
        if (!file) throw missing()
        const utf8 = String(options.encoding ?? '').toLowerCase().replaceAll('-', '') === 'utf8'
        if (utf8) {
          if (file.text === null) throw new Error('Cannot decode binary fixture as UTF-8')
          return { data: file.text }
        }
        if (file.base64 === null) throw new Error('Cannot decode UTF-8 fixture as base64')
        return { data: file.base64 }
      },
      async rename({ from, to, directory, toDirectory }: { from: string; to: string; directory: unknown; toDirectory?: unknown }) {
        const source = keyFor(from, directory)
        const target = keyFor(to, toDirectory ?? directory)
        const file = files.get(source)
        if (!file) throw missing()
        if (files.has(target)) throw new Error('Destination already exists')
        addDirectoryTree(target.slice(0, target.lastIndexOf('/')))
        files.set(target, file)
        files.delete(source)
        return { uri: target }
      },
      async deleteFile({ path, directory }: { path: string; directory: unknown }) {
        if (!files.delete(keyFor(path, directory))) throw missing()
      }
    },
    setText(path: string, directory: unknown, text: string) {
      const key = keyFor(path, directory)
      addDirectoryTree(key.slice(0, key.lastIndexOf('/')))
      files.set(key, { text, base64: null, size: new TextEncoder().encode(text).byteLength })
    },
    getText(path: string, directory: unknown): string | null {
      return files.get(keyFor(path, directory))?.text ?? null
    },
    failNextCompletedJournalWrite() {
      failNextCompletedJournalWrite = true
    }
  }
}

test('M4 Filesystem writes a UTF-8 receipt and a cold store instance reads it back', async ({ page }) => {
  await page.addInitScript({ content: `window.__makeM4ReceiptFilesystem = ${makeUtf8FilesystemFixture.toString()}` })
  await page.goto(`${APP_ORIGIN}/mobile`)
  const result = await page.evaluate(async () => {
    const { createFilesystemBackupStore } = await import('/src/mobile/backup-store.ts')
    const fixture = (window as unknown as { __makeM4ReceiptFilesystem: typeof makeUtf8FilesystemFixture }).__makeM4ReceiptFilesystem()
    const root = 'trip-planner/mobile-backups/receipt-cold-read-qa'
    const store = createFilesystemBackupStore(fixture.filesystem as never, { dataRoot: root })
    const backupId = '21f19ff0-e5d0-4492-8f75-5afe812cb0b3'
    const payloadSha = 'a'.repeat(64)
    const receipt = { schema_version: 1 as const, backup_id: backupId, payload_sha256: payloadSha, restored_at: new Date().toISOString(), status: 'restored' as const }
    const bytes = new TextEncoder().encode('{"shape":"filesystem-utf8-receipt"}')
    const digest = await crypto.subtle.digest('SHA-256', bytes)
    const fileSha = Array.from(new Uint8Array(digest), value => value.toString(16).padStart(2, '0')).join('')
    const now = new Date().toISOString()
    await store.stageImport({ backup_id: backupId, payload_sha256: payloadSha, file_sha256: fileSha, file_size: bytes.byteLength, bytes })
    const staged = await store.beginPending({
      schema_version: 1, backup_id: backupId, payload_sha256: payloadSha, file_sha256: fileSha, file_size: bytes.byteLength,
      staged_file_name: `${backupId}-${fileSha}.json`, phase: 'staged', current_target: null,
      snapshot_index: 0, notebook_revision_index: 0, notebook_receipt_index: 0, inbox_draft_index: 0,
      inbox_asset_index: 0, inbox_submission_index: 0, inbox_outcome_index: 0, inbox_receipt_index: 0,
      inbox_status_index: 0, inbox_deletion_index: 0, created_at: now, updated_at: now
    })
    await store.appendPending({ ...staged, phase: 'verify', updated_at: new Date(Date.now() + 1).toISOString() })
    let completionError: string | null = null
    try { await store.completeImport(receipt) }
    catch (error) { completionError = (error as { code?: string }).code ?? String(error) }

    const reopened = createFilesystemBackupStore(fixture.filesystem as never, { dataRoot: root })
    const pending = await reopened.readPending()
    let coldReceipt: unknown = null
    let coldReadError: string | null = null
    try { coldReceipt = await reopened.readReceipt(backupId) }
    catch (error) { coldReadError = (error as { code?: string }).code ?? String(error) }
    return {
      completionError,
      pendingAfterCompletion: pending.pending?.phase ?? null,
      recoveryRequired: pending.recovery_required,
      coldReceipt,
      coldReadError,
      receiptFile: fixture.getText(`${root}/receipts/${backupId}.json`, 'DATA')
    }
  })

  expect(result.completionError).toBeNull()
  expect(result.pendingAfterCompletion).toBeNull()
  expect(result.recoveryRequired).toBe(false)
  expect(result.coldReadError).toBeNull()
  expect(result.coldReceipt).toMatchObject({ schema_version: 1, backup_id: '21f19ff0-e5d0-4492-8f75-5afe812cb0b3', payload_sha256: 'a'.repeat(64), status: 'restored' })
  expect(result.receiptFile).toContain('"storage_schema_version":1')
})

test('M4 resumes a verify-stage import when the UTF-8 receipt exists but completion journal was interrupted', async ({ page }) => {
  await page.addInitScript({ content: `window.__makeM4ReceiptFilesystem = ${makeUtf8FilesystemFixture.toString()}` })
  await page.goto(`${APP_ORIGIN}/mobile`)
  const result = await page.evaluate(async () => {
    const { createFilesystemBackupStore } = await import('/src/mobile/backup-store.ts')
    const fixture = (window as unknown as { __makeM4ReceiptFilesystem: typeof makeUtf8FilesystemFixture }).__makeM4ReceiptFilesystem()
    const root = 'trip-planner/mobile-backups/receipt-resume-qa'
    const store = createFilesystemBackupStore(fixture.filesystem as never, { dataRoot: root })
    const backupId = '31f19ff0-e5d0-4492-8f75-5afe812cb0b3'
    const payloadSha = 'b'.repeat(64)
    const receipt = { schema_version: 1 as const, backup_id: backupId, payload_sha256: payloadSha, restored_at: new Date().toISOString(), status: 'restored' as const }
    const bytes = new TextEncoder().encode('{"shape":"receipt-before-completed-journal"}')
    const digest = await crypto.subtle.digest('SHA-256', bytes)
    const fileSha = Array.from(new Uint8Array(digest), value => value.toString(16).padStart(2, '0')).join('')
    const now = new Date().toISOString()
    await store.stageImport({ backup_id: backupId, payload_sha256: payloadSha, file_sha256: fileSha, file_size: bytes.byteLength, bytes })
    const staged = await store.beginPending({
      schema_version: 1, backup_id: backupId, payload_sha256: payloadSha, file_sha256: fileSha, file_size: bytes.byteLength,
      staged_file_name: `${backupId}-${fileSha}.json`, phase: 'staged', current_target: null,
      snapshot_index: 0, notebook_revision_index: 0, notebook_receipt_index: 0, inbox_draft_index: 0,
      inbox_asset_index: 0, inbox_submission_index: 0, inbox_outcome_index: 0, inbox_receipt_index: 0,
      inbox_status_index: 0, inbox_deletion_index: 0, created_at: now, updated_at: now
    })
    await store.appendPending({ ...staged, phase: 'verify', updated_at: new Date(Date.now() + 1).toISOString() })
    fixture.failNextCompletedJournalWrite()
    let interruptedError: string | null = null
    try { await store.completeImport(receipt) }
    catch (error) { interruptedError = (error as { code?: string }).code ?? String(error) }

    const reopened = createFilesystemBackupStore(fixture.filesystem as never, { dataRoot: root })
    const pendingBeforeResume = await reopened.readPending()
    let savedReceipt: Awaited<ReturnType<typeof reopened.readReceipt>> = null
    let receiptReadError: string | null = null
    try { savedReceipt = await reopened.readReceipt(backupId) }
    catch (error) { receiptReadError = (error as { code?: string }).code ?? String(error) }
    let resumeError: string | null = null
    if (savedReceipt) {
      try { await reopened.completeImport(savedReceipt) }
      catch (error) { resumeError = (error as { code?: string }).code ?? String(error) }
    }
    const finalState = await reopened.readPending()
    const finalReceipt = await reopened.readReceipt(backupId).catch(() => null)
    return {
      interruptedError,
      receiptFilePersisted: fixture.getText(`${root}/receipts/${backupId}.json`, 'DATA') !== null,
      pendingBeforeResume: pendingBeforeResume.pending?.phase ?? null,
      recoveryRequiredBeforeResume: pendingBeforeResume.recovery_required,
      receiptReadError,
      savedReceipt,
      resumeError,
      pendingAfterResume: finalState.pending?.phase ?? null,
      recoveryRequiredAfterResume: finalState.recovery_required,
      finalReceipt
    }
  })

  expect(result.interruptedError).toBe('backup_storage')
  expect(result.receiptFilePersisted).toBe(true)
  expect(result.pendingBeforeResume).toBe('verify')
  expect(result.recoveryRequiredBeforeResume).toBe(false)
  expect(result.receiptReadError).toBeNull()
  expect(result.savedReceipt).toMatchObject({ backup_id: '31f19ff0-e5d0-4492-8f75-5afe812cb0b3', payload_sha256: 'b'.repeat(64), status: 'restored' })
  expect(result.resumeError).toBeNull()
  expect(result.pendingAfterResume).toBeNull()
  expect(result.recoveryRequiredAfterResume).toBe(false)
  expect(result.finalReceipt).toMatchObject({ backup_id: '31f19ff0-e5d0-4492-8f75-5afe812cb0b3', payload_sha256: 'b'.repeat(64), status: 'restored' })
})

test('M4 strictly decodes UTF-8 receipts and preserves bad, unknown, and conflicting bytes', async ({ page }) => {
  await page.addInitScript({ content: `window.__makeM4ReceiptFilesystem = ${makeUtf8FilesystemFixture.toString()}` })
  await page.goto(`${APP_ORIGIN}/mobile`)
  const result = await page.evaluate(async () => {
    const { createFilesystemBackupStore } = await import('/src/mobile/backup-store.ts')
    const fixture = (window as unknown as { __makeM4ReceiptFilesystem: typeof makeUtf8FilesystemFixture }).__makeM4ReceiptFilesystem()
    const root = 'trip-planner/mobile-backups/receipt-strict-qa'
    const store = createFilesystemBackupStore(fixture.filesystem as never, { dataRoot: root })
    const path = (backupId: string) => `${root}/receipts/${backupId}.json`
    const raw = (body: Record<string, unknown>) => JSON.stringify({ storage_schema_version: 1, ...body })
    const baseReceipt = (backupId: string, payloadSha = 'c'.repeat(64)) => ({
      schema_version: 1, backup_id: backupId, payload_sha256: payloadSha, restored_at: '2026-10-20T01:02:03.000Z', status: 'restored'
    })
    const readCode = async (backupId: string) => {
      try { await store.readReceipt(backupId); return null }
      catch (error) { return (error as { code?: string }).code ?? String(error) }
    }

    const differentId = '41f19ff0-e5d0-4492-8f75-5afe812cb0b3'
    const differentRaw = raw(baseReceipt(differentId, 'd'.repeat(64)))
    fixture.setText(path(differentId), 'DATA', differentRaw)
    let differentHashError: string | null = null
    try { await store.completeImport({ ...baseReceipt(differentId, 'e'.repeat(64)), status: 'restored' }) }
    catch (error) { differentHashError = (error as { code?: string }).code ?? String(error) }
    const differentHashPreserved = fixture.getText(path(differentId), 'DATA') === differentRaw

    const cases = [
      {
        id: '42f19ff0-e5d0-4492-8f75-5afe812cb0b3',
        text: raw({ ...baseReceipt('42f19ff0-e5d0-4492-8f75-5afe812cb0b3'), storage_schema_version: 2 }),
        expected: 'backup_unsupported'
      },
      {
        id: '43f19ff0-e5d0-4492-8f75-5afe812cb0b3',
        text: JSON.stringify({ storage_schema_version: 1, ...baseReceipt('43f19ff0-e5d0-4492-8f75-5afe812cb0b3', 'f'.repeat(64)), schema_version: 2 }),
        expected: 'backup_unsupported'
      },
      {
        id: '44f19ff0-e5d0-4492-8f75-5afe812cb0b3',
        text: `{"storage_schema_version":2,"storage_schema_version":1,"schema_version":1,"backup_id":"44f19ff0-e5d0-4492-8f75-5afe812cb0b3","payload_sha256":"${'f'.repeat(64)}","restored_at":"2026-10-20T01:02:03.000Z","status":"restored"}`,
        expected: 'backup_invalid'
      },
      {
        id: '45f19ff0-e5d0-4492-8f75-5afe812cb0b3', text: '', expected: 'backup_invalid'
      },
      {
        id: '46f19ff0-e5d0-4492-8f75-5afe812cb0b3', text: '{"storage_schema_version":1,', expected: 'backup_invalid'
      }
    ]
    const statuses: Array<{ expected: string; actual: string | null; preserved: boolean }> = []
    for (const item of cases) {
      fixture.setText(path(item.id), 'DATA', item.text)
      const actual = await readCode(item.id)
      statuses.push({ expected: item.expected, actual, preserved: fixture.getText(path(item.id), 'DATA') === item.text })
    }
    return { differentHashError, differentHashPreserved, statuses }
  })

  expect(result.differentHashError).toBe('backup_conflict')
  expect(result.differentHashPreserved).toBe(true)
  expect(result.statuses).toEqual([
    { expected: 'backup_unsupported', actual: 'backup_unsupported', preserved: true },
    { expected: 'backup_unsupported', actual: 'backup_unsupported', preserved: true },
    { expected: 'backup_invalid', actual: 'backup_invalid', preserved: true },
    { expected: 'backup_invalid', actual: 'backup_invalid', preserved: true },
    { expected: 'backup_invalid', actual: 'backup_invalid', preserved: true }
  ])
})
