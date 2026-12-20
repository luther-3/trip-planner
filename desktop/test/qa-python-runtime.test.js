const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')

const { createQaPythonEnvironment, resolveQaPythonRuntime } = require('../scripts/qa-python-runtime')

const repositoryRoot = path.resolve(__dirname, '..', '..')

test('QA helper selects only the repository virtual-environment interpreter', () => {
  const expected = path.join(repositoryRoot, '.venv', 'Scripts', 'python.exe')
  assert.equal(resolveQaPythonRuntime(repositoryRoot), expected)
  assert.equal(fs.statSync(expected).isFile(), true)
  assert.throws(() => resolveQaPythonRuntime(path.relative(process.cwd(), repositoryRoot)), { code: 'qa_helper_python_missing' })
})

test('QA helper environment is isolated to the created temp root and cannot load the default env file', () => {
  const parent = fs.mkdtempSync(path.join(os.tmpdir(), 'trip QA python -'))
  const testRoot = path.join(parent, '隔离 smoke 根')
  fs.mkdirSync(testRoot)
  try {
    const environment = createQaPythonEnvironment(repositoryRoot, testRoot, {
      source: {
        PATH: 'trusted-path',
        TEMP: 'host-temp',
        TMP: 'host-tmp',
        PYTHONPATH: 'host-pythonpath',
        PYTHONHOME: 'host-pythonhome',
        VIRTUAL_ENV: 'host-venv',
        TRIP_PLANNER_ENV_FILE: 'host-config',
        OPENAI_API_KEY: 'not copied',
        LOCALAPPDATA: 'safe-windows-runtime-path',
      },
    })
    const expectedTempRoot = path.join(testRoot, 'python-temp')
    assert.equal(environment.TEMP, expectedTempRoot)
    assert.equal(environment.TMP, expectedTempRoot)
    assert.equal(environment.TRIP_PLANNER_ENV_FILE, path.join(expectedTempRoot, 'does-not-exist.env'))
    assert.equal(fs.existsSync(environment.TRIP_PLANNER_ENV_FILE), false)
    assert.equal(environment.APP_ENV, 'test')
    assert.equal(environment.APP_DATA_DIR, path.join(expectedTempRoot, 'qa-fallback-data'))
    assert.equal(fs.existsSync(environment.APP_DATA_DIR), false)
    assert.equal(environment.PYTHONNOUSERSITE, '1')
    assert.equal(environment.PYTHONPATH, undefined)
    assert.equal(environment.PYTHONHOME, undefined)
    assert.equal(environment.VIRTUAL_ENV, undefined)
    assert.equal(environment.OPENAI_API_KEY, undefined)
    assert.equal(environment.PATH, 'trusted-path')
    assert.equal(environment.LOCALAPPDATA, 'safe-windows-runtime-path')
    assert.throws(() => createQaPythonEnvironment(repositoryRoot, repositoryRoot), { code: 'qa_fixture_root_invalid' })
  } finally {
    fs.rmSync(parent, { recursive: true, force: true })
  }
})
