const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')

const {
  DeploymentPathError,
  createPackagedLaunchSpec,
  isWithinPath,
  isStrictlyWithinPath,
  resolvePackagedPaths,
  validatePackagedStaticResources,
  validatePackagedInspection,
  validatePackagedResources,
} = require('../src/deployment-paths')

function makePackagedCase() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'trip-desktop-packaged-paths-'))
  const installRoot = path.join(root, 'portable 行旅计划')
  const resourcesPath = path.join(installRoot, 'resources')
  const backendDir = path.join(resourcesPath, 'backend-runtime')
  const frontendDist = path.join(resourcesPath, 'frontend-dist')
  const userDataPath = path.join(root, 'user data')
  const configDir = path.join(userDataPath, 'config')
  const configPath = path.join(configDir, 'desktop.env')
  const dataDir = path.join(root, 'TripPlanner data')

  fs.mkdirSync(backendDir, { recursive: true })
  fs.mkdirSync(frontendDist, { recursive: true })
  fs.mkdirSync(configDir, { recursive: true })
  fs.mkdirSync(dataDir, { recursive: true })
  fs.writeFileSync(path.join(backendDir, 'trip-backend.exe'), 'fixture runtime')
  fs.writeFileSync(path.join(frontendDist, 'index.html'), '<!doctype html>')
  fs.writeFileSync(configPath, 'APP_DATA_DIR=external\n')
  fs.writeFileSync(path.join(dataDir, 'trip_planner.sqlite3'), 'fixture database')

  return {
    root,
    installRoot,
    resourcesPath,
    frontendDist,
    userDataPath,
    configPath,
    dataDir,
  }
}

function inspectRecord(testCase, overrides = {}) {
  return {
    config_path: testCase.configPath,
    frontend_dist: testCase.frontendDist,
    data_dir: testCase.dataDir,
    ...overrides,
  }
}

test('packaged profile resolves only frozen resources and external default configuration', () => {
  const testCase = makePackagedCase()
  try {
    const profile = resolvePackagedPaths({
      resourcesPath: testCase.resourcesPath,
      userDataPath: testCase.userDataPath,
      argv: [],
    })

    assert.equal(profile.deploymentMode, 'packaged')
    assert.equal(profile.installRoot, testCase.installRoot)
    assert.equal(profile.resourcesPath, testCase.resourcesPath)
    assert.equal(profile.backendExecutable, path.join(testCase.resourcesPath, 'backend-runtime', 'trip-backend.exe'))
    assert.equal(profile.frontendDist, testCase.frontendDist)
    assert.equal(profile.configPath, testCase.configPath)
    assert.equal(Object.hasOwn(profile, 'pythonPath'), false)
    assert.equal(Object.hasOwn(profile, 'projectRoot'), false)
    const validateInspection = () => true
    const launch = createPackagedLaunchSpec(profile, validateInspection)
    assert.equal(launch.commandPath, profile.backendExecutable)
    assert.equal(launch.workingDirectory, testCase.installRoot)
    assert.equal(launch.environmentMode, 'packaged')
    assert.deepEqual(launch.commandPrefixArgs, [])
    assert.equal(launch.validateInspection, validateInspection)
    assert.equal(Object.hasOwn(launch, 'pythonPath'), false)
    assert.equal(Object.hasOwn(launch, 'entryPath'), false)
  } finally {
    fs.rmSync(testCase.root, { recursive: true, force: true })
  }
})

test('packaged profile accepts only one absolute external config override', () => {
  const testCase = makePackagedCase()
  const override = path.join(testCase.root, 'explicit config.env')
  fs.writeFileSync(override, 'APP_DATA_DIR=external\n')
  try {
    const profile = resolvePackagedPaths({
      resourcesPath: testCase.resourcesPath,
      userDataPath: testCase.userDataPath,
      argv: ['--trip-config', override],
    })
    assert.equal(profile.configPath, override)
    assert.throws(
      () => resolvePackagedPaths({
        resourcesPath: testCase.resourcesPath,
        userDataPath: testCase.userDataPath,
        argv: ['--trip-config', 'relative.env'],
      }),
      (error) => error instanceof DeploymentPathError && error.code === 'config_path_invalid',
    )
    assert.throws(
      () => resolvePackagedPaths({
        resourcesPath: testCase.resourcesPath,
        userDataPath: testCase.userDataPath,
        argv: ['--trip-config', override, '--trip-config', override],
      }),
      (error) => error instanceof DeploymentPathError && error.code === 'config_argument_invalid',
    )
  } finally {
    fs.rmSync(testCase.root, { recursive: true, force: true })
  }
})

test('packaged resources require runtime, frontend, and an external existing config', () => {
  const testCase = makePackagedCase()
  const profile = resolvePackagedPaths({
    resourcesPath: testCase.resourcesPath,
    userDataPath: testCase.userDataPath,
    argv: [],
  })
  try {
    assert.equal(validatePackagedResources(profile).configPath, fs.realpathSync.native(testCase.configPath))
    fs.rmSync(testCase.configPath)
    assert.throws(
      () => validatePackagedResources(profile),
      (error) => error instanceof DeploymentPathError && error.code === 'config_not_found',
    )
    assert.equal(validatePackagedStaticResources(profile).configPath, testCase.configPath)
    assert.equal(fs.existsSync(path.join(testCase.dataDir, 'trip_planner.sqlite3')), true)
  } finally {
    fs.rmSync(testCase.root, { recursive: true, force: true })
  }
})

test('packaged resource validation refuses config inside replaceable installation tree', () => {
  const testCase = makePackagedCase()
  const inInstallConfig = path.join(testCase.installRoot, 'user-config', 'desktop.env')
  fs.mkdirSync(path.dirname(inInstallConfig), { recursive: true })
  fs.writeFileSync(inInstallConfig, 'APP_DATA_DIR=external\n')
  const profile = resolvePackagedPaths({
    resourcesPath: testCase.resourcesPath,
    userDataPath: testCase.userDataPath,
    argv: ['--trip-config', inInstallConfig],
  })
  try {
    assert.throws(
      () => validatePackagedResources(profile),
      (error) => error instanceof DeploymentPathError && error.code === 'config_inside_resources',
    )
  } finally {
    fs.rmSync(testCase.root, { recursive: true, force: true })
  }
})

test('packaged resource and data guards resolve real Windows directory junctions', { skip: process.platform !== 'win32' }, () => {
  const testCase = makePackagedCase()
  const installConfigDir = path.join(testCase.installRoot, 'junction-config')
  const installDataDir = path.join(testCase.installRoot, 'junction-data')
  const externalConfigAlias = path.join(testCase.root, 'external-config-alias')
  const externalDataAlias = path.join(testCase.root, 'external-data-alias')
  fs.mkdirSync(installConfigDir)
  fs.mkdirSync(installDataDir)
  fs.writeFileSync(path.join(installConfigDir, 'desktop.env'), 'APP_DATA_DIR=external\n')
  fs.writeFileSync(path.join(installDataDir, 'trip_planner.sqlite3'), 'fixture database')
  fs.symlinkSync(installConfigDir, externalConfigAlias, 'junction')
  fs.symlinkSync(installDataDir, externalDataAlias, 'junction')
  try {
    const linkedConfigProfile = resolvePackagedPaths({
      resourcesPath: testCase.resourcesPath,
      userDataPath: testCase.userDataPath,
      argv: ['--trip-config', path.join(externalConfigAlias, 'desktop.env')],
    })
    assert.throws(
      () => validatePackagedResources(linkedConfigProfile),
      (error) => error instanceof DeploymentPathError && error.code === 'config_inside_resources',
    )

    const profile = resolvePackagedPaths({
      resourcesPath: testCase.resourcesPath,
      userDataPath: testCase.userDataPath,
      argv: [],
    })
    validatePackagedResources(profile)
    assert.throws(
      () => validatePackagedInspection(profile, inspectRecord(testCase, { data_dir: externalDataAlias })),
      (error) => error instanceof DeploymentPathError && error.code === 'data_dir_inside_resources',
    )
  } finally {
    fs.rmSync(testCase.root, { recursive: true, force: true })
  }
})

test('packaged inspection requires matching frontend and an existing external database', () => {
  const testCase = makePackagedCase()
  const profile = resolvePackagedPaths({
    resourcesPath: testCase.resourcesPath,
    userDataPath: testCase.userDataPath,
    argv: [],
  })
  try {
    validatePackagedResources(profile)
    const checked = validatePackagedInspection(profile, inspectRecord(testCase))
    assert.equal(checked.dataDir, fs.realpathSync.native(testCase.dataDir))
    assert.equal(checked.databasePath, fs.realpathSync.native(path.join(testCase.dataDir, 'trip_planner.sqlite3')))

    assert.throws(
      () => validatePackagedInspection(profile, inspectRecord(testCase, { frontend_dist: testCase.root })),
      (error) => error instanceof DeploymentPathError && error.code === 'frontend_dist_mismatch',
    )

    fs.rmSync(path.join(testCase.dataDir, 'trip_planner.sqlite3'))
    assert.throws(
      () => validatePackagedInspection(profile, inspectRecord(testCase)),
      (error) => error instanceof DeploymentPathError && error.code === 'database_missing',
    )
  } finally {
    fs.rmSync(testCase.root, { recursive: true, force: true })
  }
})

test('packaged inspection refuses data under installation root and database realpath escape', () => {
  const testCase = makePackagedCase()
  const profile = resolvePackagedPaths({
    resourcesPath: testCase.resourcesPath,
    userDataPath: testCase.userDataPath,
    argv: [],
  })
  const insideDataDir = path.join(testCase.installRoot, 'data')
  fs.mkdirSync(insideDataDir, { recursive: true })
  fs.writeFileSync(path.join(insideDataDir, 'trip_planner.sqlite3'), 'not a real database')
  try {
    validatePackagedResources(profile)
    assert.throws(
      () => validatePackagedInspection(profile, inspectRecord(testCase, { data_dir: insideDataDir })),
      (error) => error instanceof DeploymentPathError && error.code === 'data_dir_inside_resources',
    )

    const databasePath = path.join(testCase.dataDir, 'trip_planner.sqlite3')
    const escapedDatabasePath = path.join(testCase.root, 'escaped.sqlite3')
    fs.writeFileSync(escapedDatabasePath, 'escaped fixture')
    const realpathEscapeFs = Object.create(fs)
    realpathEscapeFs.realpathSync = {
      native(candidate) {
        if (path.resolve(candidate) === path.resolve(databasePath)) return fs.realpathSync.native(escapedDatabasePath)
        return fs.realpathSync.native(candidate)
      },
    }
    assert.throws(
      () => validatePackagedInspection(profile, inspectRecord(testCase), { fsApi: realpathEscapeFs }),
      (error) => error instanceof DeploymentPathError && error.code === 'database_outside_data_dir',
    )
  } finally {
    fs.rmSync(testCase.root, { recursive: true, force: true })
  }
})

test('path containment uses Windows case-insensitive component boundaries', () => {
  assert.equal(isWithinPath('C:\\Apps\\TripPlanner', 'c:\\apps\\tripplanner\\resources', 'win32'), true)
  assert.equal(isWithinPath('C:\\Apps\\TripPlanner', 'C:\\Apps\\TripPlanner-old\\resources', 'win32'), false)
  assert.equal(isWithinPath('C:\\Apps\\TripPlanner', 'D:\\Apps\\TripPlanner\\resources', 'win32'), false)
  assert.equal(isStrictlyWithinPath('C:\\Apps\\TripPlanner', 'C:\\Apps\\TripPlanner\\resources', 'win32'), true)
  assert.equal(isStrictlyWithinPath('C:\\Apps\\TripPlanner', 'C:\\Apps\\TripPlanner', 'win32'), false)
  assert.equal(isStrictlyWithinPath('C:\\Apps\\TripPlanner', 'D:\\Apps\\TripPlanner\\resources', 'win32'), false)
})
