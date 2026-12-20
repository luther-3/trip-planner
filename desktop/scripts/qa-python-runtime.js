const fs = require('node:fs')
const path = require('node:path')
const { isWithinPath } = require('../src/deployment-paths')

const ALLOWED_ENVIRONMENT_KEYS = Object.freeze([
  'APPDATA', 'HOMEDRIVE', 'HOMEPATH', 'LOCALAPPDATA', 'PATH', 'SYSTEMROOT', 'USERPROFILE', 'WINDIR',
])

function resolveQaPythonRuntime(repositoryRoot, { fsApi = fs } = {}) {
  if (typeof repositoryRoot !== 'string' || !path.isAbsolute(repositoryRoot)) {
    throw Object.assign(new Error(), { code: 'qa_helper_python_missing' })
  }
  const executable = path.resolve(repositoryRoot, '.venv', 'Scripts', 'python.exe')
  try {
    if (!fsApi.statSync(executable).isFile()) throw new Error()
  } catch {
    throw Object.assign(new Error(), { code: 'qa_helper_python_missing' })
  }
  return executable
}

function createQaPythonEnvironment(repositoryRoot, testRoot, { source = process.env, fsApi = fs } = {}) {
  if (typeof repositoryRoot !== 'string' || !path.isAbsolute(repositoryRoot)
    || typeof testRoot !== 'string' || !path.isAbsolute(testRoot)
    || isWithinPath(repositoryRoot, testRoot)
    || isWithinPath(testRoot, repositoryRoot)) {
    throw Object.assign(new Error(), { code: 'qa_fixture_root_invalid' })
  }
  try {
    if (!fsApi.statSync(testRoot).isDirectory()) throw new Error()
  } catch {
    throw Object.assign(new Error(), { code: 'qa_fixture_root_invalid' })
  }

  const tempRoot = path.join(path.resolve(testRoot), 'python-temp')
  fsApi.mkdirSync(tempRoot, { recursive: true })
  const envFile = path.join(tempRoot, 'does-not-exist.env')
  if (fsApi.existsSync(envFile)) throw Object.assign(new Error(), { code: 'qa_fixture_env_file_exists' })

  const environment = {}
  for (const key of ALLOWED_ENVIRONMENT_KEYS) {
    if (typeof source[key] === 'string') environment[key] = source[key]
  }
  environment.TEMP = tempRoot
  environment.TMP = tempRoot
  environment.TRIP_PLANNER_ENV_FILE = envFile
  environment.APP_ENV = 'test'
  environment.APP_DATA_DIR = path.join(tempRoot, 'qa-fallback-data')
  environment.PYTHONNOUSERSITE = '1'
  environment.PYTHONUTF8 = '1'
  environment.PYTHONIOENCODING = 'utf-8'
  environment.PYTHONDONTWRITEBYTECODE = '1'
  return Object.freeze(environment)
}

module.exports = { createQaPythonEnvironment, resolveQaPythonRuntime }
