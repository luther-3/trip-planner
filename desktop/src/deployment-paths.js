const fs = require('node:fs')
const path = require('node:path')

const CONFIG_FILE_RELATIVE_PATH = path.join('config', 'desktop.env')
const DATABASE_FILE_NAME = 'trip_planner.sqlite3'

class DeploymentPathError extends Error {
  constructor(code) {
    super(code)
    this.name = 'DeploymentPathError'
    this.code = code
  }
}

function pathApiFor(platform = process.platform) {
  return platform === 'win32' ? path.win32 : path
}

function resolveAbsolutePath(value, code, platform = process.platform) {
  const pathApi = pathApiFor(platform)
  if (typeof value !== 'string' || !pathApi.isAbsolute(value)) {
    throw new DeploymentPathError(code)
  }
  try {
    return pathApi.resolve(value)
  } catch {
    throw new DeploymentPathError(code)
  }
}

function isWithinPath(rootPath, candidatePath, platform = process.platform) {
  const pathApi = pathApiFor(platform)
  let root
  let candidate
  try {
    root = pathApi.resolve(rootPath)
    candidate = pathApi.resolve(candidatePath)
  } catch {
    return false
  }
  if (platform === 'win32') {
    root = root.toLowerCase()
    candidate = candidate.toLowerCase()
  }
  const relative = pathApi.relative(root, candidate)
  return relative === ''
    || (relative !== '..'
      && !relative.startsWith(`..${pathApi.sep}`)
      && !pathApi.isAbsolute(relative))
}

function pathsEqual(left, right, platform = process.platform) {
  return isWithinPath(left, right, platform) && isWithinPath(right, left, platform)
}

function isStrictlyWithinPath(rootPath, candidatePath, platform = process.platform) {
  return isWithinPath(rootPath, candidatePath, platform) && !pathsEqual(rootPath, candidatePath, platform)
}

function realPath(fsApi, value, code) {
  try {
    const realpath = fsApi.realpathSync.native || fsApi.realpathSync
    return path.resolve(realpath(value))
  } catch {
    throw new DeploymentPathError(code)
  }
}

function statPath(fsApi, value, kind, code) {
  let stats
  try {
    stats = fsApi.statSync(value)
  } catch {
    throw new DeploymentPathError(code)
  }
  const valid = kind === 'directory' ? stats.isDirectory() : stats.isFile()
  if (!valid) throw new DeploymentPathError(code)
  return stats
}

function assertExternalToInstall(installRoot, candidate, code, platform = process.platform) {
  if (isWithinPath(installRoot, candidate, platform)) throw new DeploymentPathError(code)
}

function resolvePackagedPaths({ resourcesPath, userDataPath, argv = process.argv } = {}) {
  const resolvedResourcesPath = resolveAbsolutePath(resourcesPath, 'packaged_root_invalid')
  const resolvedUserDataPath = resolveAbsolutePath(userDataPath, 'user_data_path_invalid')
  const installRoot = path.dirname(resolvedResourcesPath)
  let configPath
  try {
    configPath = require('./source-paths').parseConfigArg(
      argv,
      path.resolve(resolvedUserDataPath, CONFIG_FILE_RELATIVE_PATH),
    )
  } catch (error) {
    throw new DeploymentPathError(typeof error?.code === 'string' ? error.code : 'config_path_invalid')
  }

  return Object.freeze({
    deploymentMode: 'packaged',
    installRoot,
    resourcesPath: resolvedResourcesPath,
    backendExecutable: path.resolve(resolvedResourcesPath, 'backend-runtime', 'trip-backend.exe'),
    frontendDist: path.resolve(resolvedResourcesPath, 'frontend-dist'),
    configPath: resolveAbsolutePath(configPath, 'config_path_invalid'),
    userDataPath: resolvedUserDataPath,
    workingDirectory: installRoot,
    inspectArgs: Object.freeze([
      '--frontend-dist', path.resolve(resolvedResourcesPath, 'frontend-dist'),
      '--packaged-root', installRoot,
    ]),
    serveArgs: Object.freeze(['--packaged-root', installRoot]),
    environmentMode: 'packaged',
    commandPrefixArgs: Object.freeze([]),
  })
}

function createPackagedLaunchSpec(profile, validateInspection) {
  if (!profile || profile.deploymentMode !== 'packaged') {
    throw new DeploymentPathError('packaged_profile_invalid')
  }
  if (validateInspection !== undefined && typeof validateInspection !== 'function') {
    throw new DeploymentPathError('packaged_profile_invalid')
  }
  return Object.freeze({
    commandPath: profile.backendExecutable,
    commandPrefixArgs: Object.freeze([]),
    workingDirectory: profile.installRoot,
    environmentMode: 'packaged',
    configPath: profile.configPath,
    inspectArgs: profile.inspectArgs,
    serveArgs: profile.serveArgs,
    validateInspection,
  })
}

function validatePackagedStaticResources(profile, { fsApi = fs } = {}) {
  if (!profile || profile.deploymentMode !== 'packaged') {
    throw new DeploymentPathError('packaged_profile_invalid')
  }
  const installRoot = resolveAbsolutePath(profile.installRoot, 'packaged_root_invalid')
  const resourcesPath = resolveAbsolutePath(profile.resourcesPath, 'packaged_resources_missing')
  if (!pathsEqual(path.dirname(resourcesPath), installRoot)) {
    throw new DeploymentPathError('packaged_root_invalid')
  }

  statPath(fsApi, installRoot, 'directory', 'packaged_root_missing')
  statPath(fsApi, resourcesPath, 'directory', 'packaged_resources_missing')
  const realInstallRoot = realPath(fsApi, installRoot, 'packaged_root_missing')
  const realResourcesPath = realPath(fsApi, resourcesPath, 'packaged_resources_missing')
  if (!pathsEqual(path.dirname(realResourcesPath), realInstallRoot)) {
    throw new DeploymentPathError('packaged_root_invalid')
  }

  const backendExecutable = resolveAbsolutePath(profile.backendExecutable, 'packaged_runtime_missing')
  statPath(fsApi, backendExecutable, 'file', 'packaged_runtime_missing')
  const realBackendExecutable = realPath(fsApi, backendExecutable, 'packaged_runtime_missing')
  if (!isWithinPath(realResourcesPath, realBackendExecutable)) {
    throw new DeploymentPathError('packaged_runtime_invalid')
  }

  const frontendDist = resolveAbsolutePath(profile.frontendDist, 'packaged_frontend_missing')
  statPath(fsApi, frontendDist, 'directory', 'packaged_frontend_missing')
  const realFrontendDist = realPath(fsApi, frontendDist, 'packaged_frontend_missing')
  if (!isWithinPath(realResourcesPath, realFrontendDist)) {
    throw new DeploymentPathError('packaged_frontend_invalid')
  }
  const frontendIndex = path.join(frontendDist, 'index.html')
  statPath(fsApi, frontendIndex, 'file', 'packaged_frontend_missing')
  const realFrontendIndex = realPath(fsApi, frontendIndex, 'packaged_frontend_missing')
  if (!isWithinPath(realFrontendDist, realFrontendIndex)) {
    throw new DeploymentPathError('packaged_frontend_invalid')
  }

  const configPath = resolveAbsolutePath(profile.configPath, 'config_path_invalid')
  assertExternalToInstall(installRoot, configPath, 'config_inside_resources')
  const userDataPath = resolveAbsolutePath(profile.userDataPath, 'user_data_path_invalid')
  assertExternalToInstall(installRoot, userDataPath, 'data_dir_inside_resources')
  const resolvedConfigPath = fsApi.existsSync(configPath)
    ? realPath(fsApi, configPath, 'config_not_found')
    : configPath
  assertExternalToInstall(realInstallRoot, resolvedConfigPath, 'config_inside_resources')
  const resolvedUserDataPath = fsApi.existsSync(userDataPath)
    ? realPath(fsApi, userDataPath, 'user_data_path_invalid')
    : userDataPath
  assertExternalToInstall(realInstallRoot, resolvedUserDataPath, 'data_dir_inside_resources')

  return Object.freeze({
    ...profile,
    installRoot: realInstallRoot,
    resourcesPath: realResourcesPath,
    backendExecutable: realBackendExecutable,
    frontendDist: realFrontendDist,
    configPath: resolvedConfigPath,
    userDataPath: resolvedUserDataPath,
    workingDirectory: realInstallRoot,
  })
}

function validatePackagedResources(profile, { fsApi = fs } = {}) {
  const checkedProfile = validatePackagedStaticResources(profile, { fsApi })
  const configPath = resolveAbsolutePath(checkedProfile.configPath, 'config_path_invalid')
  statPath(fsApi, configPath, 'file', 'config_not_found')
  const realConfigPath = realPath(fsApi, configPath, 'config_not_found')
  assertExternalToInstall(checkedProfile.installRoot, realConfigPath, 'config_inside_resources')
  return Object.freeze({
    ...checkedProfile,
    configPath: realConfigPath,
  })
}

function validatePackagedInspection(profile, inspection, { fsApi = fs } = {}) {
  const checkedProfile = validatePackagedResources(profile, { fsApi })
  if (!inspection || typeof inspection !== 'object') {
    throw new DeploymentPathError('packaged_inspection_invalid')
  }

  let inspectConfigPath
  try {
    inspectConfigPath = realPath(fsApi, resolveAbsolutePath(inspection.config_path, 'config_path_invalid'), 'config_not_found')
  } catch {
    throw new DeploymentPathError('config_path_mismatch')
  }
  if (!pathsEqual(inspectConfigPath, checkedProfile.configPath)) {
    throw new DeploymentPathError('config_path_mismatch')
  }

  let inspectFrontendDist
  try {
    inspectFrontendDist = realPath(fsApi, resolveAbsolutePath(inspection.frontend_dist, 'frontend_path_invalid'), 'frontend_dist_missing')
  } catch {
    throw new DeploymentPathError('frontend_dist_mismatch')
  }
  if (!pathsEqual(inspectFrontendDist, checkedProfile.frontendDist)) {
    throw new DeploymentPathError('frontend_dist_mismatch')
  }

  const dataDir = resolveAbsolutePath(inspection.data_dir, 'app_data_dir_must_be_absolute')
  assertExternalToInstall(checkedProfile.installRoot, dataDir, 'data_dir_inside_resources')
  statPath(fsApi, dataDir, 'directory', 'app_data_dir_missing')
  const realDataDir = realPath(fsApi, dataDir, 'app_data_dir_missing')
  assertExternalToInstall(checkedProfile.installRoot, realDataDir, 'data_dir_inside_resources')

  const databasePath = path.resolve(dataDir, DATABASE_FILE_NAME)
  statPath(fsApi, databasePath, 'file', 'database_missing')
  const realDatabasePath = realPath(fsApi, databasePath, 'database_missing')
  assertExternalToInstall(checkedProfile.installRoot, databasePath, 'database_inside_resources')
  assertExternalToInstall(checkedProfile.installRoot, realDatabasePath, 'database_inside_resources')
  if (!isWithinPath(realDataDir, realDatabasePath)) {
    throw new DeploymentPathError('database_outside_data_dir')
  }

  return Object.freeze({
    ...checkedProfile,
    dataDir: realDataDir,
    databasePath: realDatabasePath,
  })
}

module.exports = {
  CONFIG_FILE_RELATIVE_PATH,
  DATABASE_FILE_NAME,
  DeploymentPathError,
  createPackagedLaunchSpec,
  isWithinPath,
  pathsEqual,
  isStrictlyWithinPath,
  resolvePackagedPaths,
  validatePackagedStaticResources,
  validatePackagedInspection,
  validatePackagedResources,
}
