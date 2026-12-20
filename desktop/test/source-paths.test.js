const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')

const {
  parseConfigArg,
  parseUserDataDirArg,
  readVenvPython,
  resolveSourcePaths,
  SourcePathError,
} = require('../src/source-paths')

test('source profile resolves the real Python executable from pyvenv.cfg without reading config contents', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'trip-desktop-source-'))
  try {
    const pythonPath = path.join(root, 'base python.exe')
    const venv = path.join(root, '.venv')
    fs.mkdirSync(path.join(venv, 'Lib', 'site-packages'), { recursive: true })
    fs.mkdirSync(path.join(venv, 'Scripts'), { recursive: true })
    fs.mkdirSync(path.join(root, 'backend'), { recursive: true })
    fs.writeFileSync(pythonPath, 'test executable')
    fs.writeFileSync(path.join(venv, 'pyvenv.cfg'), `home = ignored\nexecutable = ${pythonPath}\n`)
    fs.writeFileSync(path.join(root, 'backend', 'desktop_entry.py'), '# source entry')
    const configPath = path.join(root, 'backend', '.env')
    fs.writeFileSync(configPath, 'DO_NOT_READ=sample')

    const resolved = resolveSourcePaths({ projectRoot: root })
    assert.equal(resolved.pythonPath, pythonPath)
    assert.equal(resolved.configPath, configPath)
    assert.equal(resolved.sitePackagesPath, path.join(venv, 'Lib', 'site-packages'))
    assert.equal(readVenvPython(path.join(venv, 'pyvenv.cfg')), pythonPath)
  } finally {
    fs.rmSync(root, { recursive: true, force: true })
  }
})

test('source profile refuses launcher fallback, missing executable, and relative config override', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'trip-desktop-source-'))
  try {
    fs.mkdirSync(path.join(root, '.venv'), { recursive: true })
    fs.writeFileSync(path.join(root, '.venv', 'pyvenv.cfg'), 'home = C:\\Python313\nversion = 3.13.5\n')
    assert.throws(
      () => readVenvPython(path.join(root, '.venv', 'pyvenv.cfg')),
      (error) => error instanceof SourcePathError && error.code === 'venv_python_missing',
    )
    assert.throws(
      () => resolveSourcePaths({ projectRoot: root }),
      (error) => error instanceof SourcePathError && error.code === 'venv_python_missing',
    )
    assert.throws(
      () => parseConfigArg(['--trip-config', 'relative.env'], path.join(root, 'default.env')),
      (error) => error instanceof SourcePathError && error.code === 'config_path_invalid',
    )
    assert.throws(
      () => parseConfigArg(['--trip-config', 'a.env', '--trip-config', 'b.env'], path.join(root, 'default.env')),
      (error) => error instanceof SourcePathError && error.code === 'config_argument_invalid',
    )
    assert.equal(parseUserDataDirArg(['.', '--trip-user-data-dir', path.join(root, 'profile')]), path.join(root, 'profile'))
    assert.throws(
      () => parseUserDataDirArg(['--trip-user-data-dir', 'relative-profile']),
      (error) => error instanceof SourcePathError && error.code === 'user_data_path_invalid',
    )
  } finally {
    fs.rmSync(root, { recursive: true, force: true })
  }
})
