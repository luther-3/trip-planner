const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')

const { createQaPythonEnvironment, resolveQaPythonRuntime } = require('../scripts/qa-python-runtime')
const { parseQaFixtureResult, requireQaPythonSuccess, runQaPythonProcess } = require('../scripts/qa-python-runner')
const { isWithinPath } = require('../src/deployment-paths')

const repositoryRoot = path.resolve(__dirname, '..', '..')
const desktopRoot = path.join(repositoryRoot, 'desktop')
const backendRoot = path.join(repositoryRoot, 'backend')
const seedScript = path.join(desktopRoot, 'scripts', 'seed-packaged-qa.py')
const backupScript = path.join(backendRoot, 'scripts', 'backup_project.py')
const python = resolveQaPythonRuntime(repositoryRoot)
const expectedJobs = [
  { job_type: 'knowledge_extract', status: 'cancelled', cancel_requested: true, input_type: 'text' },
  { job_type: 'knowledge_ocr', status: 'cancelled', cancel_requested: true, input_type: 'images' },
]

function runPython(testRoot, scriptArgs, { allowFixtureError = false } = {}) {
  const result = runQaPythonProcess(python, scriptArgs, {
    cwd: backendRoot,
    env: createQaPythonEnvironment(repositoryRoot, testRoot),
    timeout: 60000,
  })
  return allowFixtureError ? result : requireQaPythonSuccess(result)
}

function runFixture(testRoot, command, args) {
  return parseQaFixtureResult(runPython(testRoot, [seedScript, command, ...args], { allowFixtureError: true }))
}

function initializeDatabase(testRoot, dataDir) {
  const code = `import sys;sys.path.insert(0,${JSON.stringify(backendRoot)});from pathlib import Path;from app.db import Database;from app.repositories.server_identity_repository import ServerIdentityRepository;db=Database(Path(${JSON.stringify(dataDir)}));db.initialize();ServerIdentityRepository(db).get_or_create()`
  const result = runPython(testRoot, ['-I', '-c', code])
  assert.equal(result.status, 0)
}

function databaseSnapshot(testRoot, dataDir) {
  const databasePath = path.join(dataDir, 'trip_planner.sqlite3')
  const code = `import sqlite3,json,hashlib
from contextlib import closing
from pathlib import Path
db=Path(${JSON.stringify(databasePath)})
with closing(sqlite3.connect(db)) as connection:
    dump=list(connection.iterdump())
    counts={name:connection.execute('SELECT COUNT(*) FROM '+name).fetchone()[0] for name in ('trips','knowledge_items','knowledge_assets','jobs')}
print(json.dumps({'dump_sha256':hashlib.sha256(chr(10).join(dump).encode()).hexdigest(),'counts':counts},sort_keys=True))`
  const result = runPython(testRoot, ['-I', '-c', code])
  assert.equal(result.status, 0)
  return JSON.parse(result.stdout)
}

test('packaged QA fixture seeds, cancels only its own jobs, cold-reads, and survives backup restore', () => {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), 'trip desktop QA fixture -'))
  const testRoot = path.join(base, '隔离 样本 QA')
  const dataDir = path.join(testRoot, '外置资料')
  const busyDataDir = path.join(testRoot, '已有活动队列资料')
  const backupDir = path.join(testRoot, '已校验备份')
  const restoredDataDir = path.join(testRoot, '恢复资料')
  assert.equal(isWithinPath(repositoryRoot, base), false)
  assert.equal(isWithinPath(base, repositoryRoot), false)
  fs.mkdirSync(dataDir, { recursive: true })
  fs.mkdirSync(busyDataDir, { recursive: true })
  try {
    initializeDatabase(testRoot, dataDir)
    const seeded = runFixture(testRoot, 'seed', ['--data-dir', dataDir])
    assert.equal(seeded.integrity, 'ok')
    assert.equal(seeded.foreign_key_violations, 0)
    assert.equal(seeded.active_job_count, 0)
    assert.deepEqual(seeded.jobs, expectedJobs)

    const inspected = runFixture(testRoot, 'inspect', [
      '--data-dir', dataDir,
      '--trip-id', seeded.trip_id,
      '--text-item-id', seeded.text_item_id,
      '--image-item-id', seeded.image_item_id,
      '--image-sha256', seeded.image_sha256,
    ])
    assert.equal(inspected.server_identity, seeded.server_identity)
    assert.equal(inspected.schema_sha256, seeded.schema_sha256)
    assert.equal(inspected.domain_sha256, seeded.domain_sha256)
    assert.equal(inspected.logical_sha256, seeded.logical_sha256)
    assert.equal(inspected.active_job_count, 0)
    assert.deepEqual(inspected.jobs, expectedJobs)

    initializeDatabase(testRoot, busyDataDir)
    const busyDataDirPath = JSON.stringify(busyDataDir)
    const busySetup = `import sys;sys.path.insert(0,${JSON.stringify(backendRoot)});from pathlib import Path;from app.db import Database;from app.repositories.knowledge_item_repository import KnowledgeItemRepository;from app.storage.knowledge_storage import KnowledgeStorage;db=Database(Path(${busyDataDirPath}));storage=KnowledgeStorage(Path(${busyDataDirPath}),max_bytes=10485760,max_count=4,max_pixels=25000000,quota_bytes=2147483648);KnowledgeItemRepository(db,storage).create_text('pre-existing active queue',city_hint='杭州')`
    requireQaPythonSuccess(runPython(testRoot, ['-I', '-c', busySetup]))
    const beforeRejectedSeed = databaseSnapshot(testRoot, busyDataDir)
    assert.throws(
      () => runFixture(testRoot, 'seed', ['--data-dir', busyDataDir]),
      { code: 'qa_fixture_has_active_jobs' },
    )
    const afterRejectedSeed = databaseSnapshot(testRoot, busyDataDir)
    assert.deepEqual(afterRejectedSeed, beforeRejectedSeed)

    const backupArgs = ['--database', path.join(dataDir, 'trip_planner.sqlite3'), '--destination', backupDir]
    requireQaPythonSuccess(runPython(testRoot, [backupScript, 'create', ...backupArgs]))
    requireQaPythonSuccess(runPython(testRoot, [backupScript, 'verify', backupDir]))
    requireQaPythonSuccess(runPython(testRoot, [backupScript, 'restore', backupDir, '--destination', restoredDataDir]))
    requireQaPythonSuccess(runPython(testRoot, [backupScript, 'verify', backupDir]))
    const restored = runFixture(testRoot, 'inspect', [
      '--data-dir', restoredDataDir,
      '--trip-id', seeded.trip_id,
      '--text-item-id', seeded.text_item_id,
      '--image-item-id', seeded.image_item_id,
      '--image-sha256', seeded.image_sha256,
    ])
    assert.equal(restored.integrity, 'ok')
    assert.equal(restored.foreign_key_violations, 0)
    assert.equal(restored.active_job_count, 0)
    assert.equal(restored.logical_sha256, seeded.logical_sha256)
    assert.equal(restored.domain_sha256, seeded.domain_sha256)
    assert.deepEqual(restored.jobs, expectedJobs)
  } finally {
    fs.rmSync(base, { recursive: true, force: true })
  }
})
