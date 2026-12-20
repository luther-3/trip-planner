const fs = require('node:fs')
const path = require('node:path')

class SourcePathError extends Error {
  constructor(code) {
    super(code)
    this.name = 'SourcePathError'
    this.code = code
  }
}

function absolutePath(value, code) {
  if (typeof value !== 'string' || !path.isAbsolute(value)) throw new SourcePathError(code)
  return path.resolve(value)
}

function readVenvPython(venvConfigPath) {
  let source
  try {
    source = fs.readFileSync(venvConfigPath, 'utf8')
  } catch {
    throw new SourcePathError('venv_config_missing')
  }
  const match = source.match(/^\s*executable\s*=\s*(.+?)\s*$/mi)
  if (!match) throw new SourcePathError('venv_python_missing')
  const executable = match[1].trim()
  return absolutePath(executable, 'venv_python_invalid')
}

function resolveSourcePaths({ projectRoot, configPath } = {}) {
  const root = absolutePath(projectRoot, 'project_root_invalid')
  const venvRoot = path.join(root, '.venv')
  const venvConfigPath = path.join(venvRoot, 'pyvenv.cfg')
  const pythonPath = readVenvPython(venvConfigPath)
  const pythonPathValue = absolutePath(pythonPath, 'venv_python_invalid')
  const sitePackagesPath = path.resolve(venvRoot, 'Lib', 'site-packages')
  const venvScriptsPath = path.resolve(venvRoot, 'Scripts')
  const backendEntryPath = path.join(root, 'backend', 'desktop_entry.py')
  const resolvedConfigPath = configPath
    ? absolutePath(configPath, 'config_path_invalid')
    : path.resolve(root, 'backend', '.env')

  if (!fs.statSync(pythonPathValue, { throwIfNoEntry: false })?.isFile()) {
    throw new SourcePathError('python_executable_missing')
  }
  if (!fs.statSync(backendEntryPath, { throwIfNoEntry: false })?.isFile()) {
    throw new SourcePathError('backend_entry_missing')
  }
  if (!fs.statSync(sitePackagesPath, { throwIfNoEntry: false })?.isDirectory()) {
    throw new SourcePathError('venv_site_packages_missing')
  }

  return Object.freeze({
    projectRoot: root,
    pythonPath: pythonPathValue,
    entryPath: path.resolve(backendEntryPath),
    configPath: resolvedConfigPath,
    sitePackagesPath,
    venvScriptsPath,
  })
}

function parseConfigArg(argv, defaultConfigPath) {
  let selected = null
  for (let index = 0; index < argv.length; index += 1) {
    if (argv[index] !== '--trip-config') continue
    if (selected !== null || index + 1 >= argv.length) {
      throw new SourcePathError('config_argument_invalid')
    }
    selected = argv[index + 1]
    index += 1
  }
  if (selected === null) return defaultConfigPath
  return absolutePath(selected, 'config_path_invalid')
}

function parseUserDataDirArg(argv) {
  let selected = null
  for (let index = 0; index < argv.length; index += 1) {
    if (argv[index] !== '--trip-user-data-dir') continue
    if (selected !== null || index + 1 >= argv.length) {
      throw new SourcePathError('user_data_argument_invalid')
    }
    selected = absolutePath(argv[index + 1], 'user_data_path_invalid')
    index += 1
  }
  return selected
}

module.exports = {
  SourcePathError,
  readVenvPython,
  resolveSourcePaths,
  parseConfigArg,
  parseUserDataDirArg,
}
