const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')

const desktopRoot = path.resolve(__dirname, '..')

function read(relativePath) {
  return fs.readFileSync(path.join(desktopRoot, relativePath), 'utf8')
}

test('manager and business windows use different privileges and business has no preload', () => {
  const main = read('src/main.js')
  const security = read('src/security.js')
  assert.match(main, /managerWebPreferences\(path\.join\(__dirname, 'preload\.js'\)\)/)
  assert.match(main, /webPreferences: businessWebPreferences\(\)/)
  assert.match(main, /requireTrustedManager\(event\)/)
  assert.match(main, /isTrustedManagerIpc\(event/)
  for (const channel of [
    'desktop:configuration-read',
    'desktop:configuration-save',
    'desktop:configuration-setup',
  ]) {
    assert.match(main, new RegExp(`ipcMain\\.handle\\('${channel}'`))
    assert.match(main, new RegExp(`ipcMain\\.handle\\('${channel}', \\(event[\\s\\S]*?requireTrustedManager\\(event\\)`))
  }
  assert.match(main, /configurationManager\.run\(request\)/)
  assert.match(main, /extractConfigurationIpcPayload\('save', args\)/)
  assert.match(main, /extractConfigurationIpcPayload\('setup', args\)/)
  assert.match(main, /validatePackagedStaticResources\(unresolvedProfile\)/)
  assert.match(security, /function businessWebPreferences\(\)/)
  const businessPreferences = security.match(/function businessWebPreferences\(\) \{([\s\S]*?)\n\}/)?.[1]
  assert.ok(businessPreferences)
  assert.doesNotMatch(businessPreferences, /preload/)
  assert.match(businessPreferences, /nodeIntegration: false/)
  assert.match(businessPreferences, /contextIsolation: true/)
  assert.match(businessPreferences, /sandbox: true/)
  assert.match(businessPreferences, /webSecurity: true/)
})

test('preload exposes only narrow manager, configuration, and close-request APIs', () => {
  const preload = read('src/preload.js')
  assert.match(preload, /getStatus: \(\) => ipcRenderer\.invoke\('desktop:get-status'\)/)
  assert.match(preload, /readConfiguration: \(\) => ipcRenderer\.invoke\('desktop:configuration-read'\)/)
  assert.match(preload, /saveConfiguration: \(\.\.\.args\) => ipcRenderer\.invoke\('desktop:configuration-save', \.\.\.args\)/)
  assert.match(preload, /setupProfile: \(\.\.\.args\) => ipcRenderer\.invoke\('desktop:configuration-setup', \.\.\.args\)/)
  assert.match(preload, /openWorkspace: \(\) => ipcRenderer\.invoke\('desktop:open-workspace'\)/)
  assert.match(preload, /exit: \(\) => ipcRenderer\.invoke\('desktop:exit'\)/)
  assert.match(preload, /onStatus:/)
  assert.match(preload, /onCloseRequest:/)
  assert.doesNotMatch(preload, /ipcRenderer\.invoke\([^'\]]/)
  assert.doesNotMatch(preload, /require\(['"]\.\//)
  assert.doesNotMatch(preload, /exposeInMainWorld\([^,]+,\s*ipcRenderer/)
  assert.doesNotMatch(preload, /shell|filesystem|spawn|pid/i)
})

test('menu/app.quit shares the manager dirty-state close handshake before stopping an owned service', () => {
  const main = read('src/main.js')
  const beforeQuit = main.match(/app\.on\('before-quit', \(event\) => \{([\s\S]*?)\n\}\)/)?.[1]
  assert.ok(beforeQuit, 'before-quit must have a guarded host handler')
  assert.match(beforeQuit, /if \(quitAllowed\) return/)
  assert.match(beforeQuit, /event\.preventDefault\(\)/)
  assert.match(beforeQuit, /requestManagerClose\(\)/)
  assert.doesNotMatch(beforeQuit, /requestQuit\(\)/)
  assert.match(main, /function requestManagerClose\(\) \{[\s\S]*?webContents\.send\('desktop:request-close'\)[\s\S]*?requestQuit\(\)/)
})

test('manager page exposes local API setup without logs, tray, backup, or arbitrary network controls', () => {
  const html = read('manager/index.html')
  const renderer = read('manager/manager.js')
  const styles = read('manager/manager.css')
  assert.match(html, /行旅计划/)
  assert.match(html, /打开规划工作台/)
  assert.match(html, /退出并停止服务/)
  assert.match(html, /本机 API 设置/)
  assert.match(html, /规划文本服务/)
  assert.match(html, /OCR/)
  assert.match(html, /高德地图服务/)
  assert.match(html, /电脑连接密码/)
  assert.match(html, /显示本机地址不代表手机网络或防火墙已连通/)
  assert.ok(html.indexOf('id="exit-app"') < html.indexOf('class="configuration-card"'))
  assert.ok(html.indexOf('id="open-workspace"') < html.indexOf('class="configuration-card"'))
  assert.match(html, /id="workspace-message"[^>]*role="status"[^>]*hidden/)
  assert.doesNotMatch(html, /源码模式/)
  assert.ok(html.indexOf('manager-view.js') < html.indexOf('manager.js'))
  assert.match(html, /id="exit-app"[\s\S]*?class="configuration-card"/)
  const configurationActions = styles.match(/\.configuration-actions \{([\s\S]*?)\n\}/)?.[1] || ''
  assert.doesNotMatch(configurationActions, /position:\s*sticky/)
  assert.match(styles, /\.configuration-card \[hidden\] \{\s*display: none !important;\s*\}/)
  assert.match(styles, /button\.small-button \{[^}]*flex:\s*0 0 auto;[^}]*white-space:\s*nowrap;/)
  assert.doesNotMatch(html, /托盘|日志|备份台/)
  assert.match(renderer, /tripDesktop\.openWorkspace\(\)/)
  assert.match(renderer, /tripDesktop\.exit\(\)/)
  assert.match(renderer, /tripDesktop\.saveConfiguration\(/)
  assert.match(renderer, /tripDesktop\.setupProfile\(/)
  assert.match(renderer, /创建本机资料并保存/)
  assert.match(renderer, /tripDesktop\.onCloseRequest\(/)
  assert.doesNotMatch(renderer, /window\.location|fetch\(|XMLHttpRequest/)
})

test('workspace IPC awaits the isolated opener that gates success on loadURL', () => {
  const main = read('src/main.js')
  const workspaceOpener = read('src/workspace-window.js')
  assert.match(main, /const \{ createWorkspaceOpener \} = require\('\.\/workspace-window'\)/)
  assert.match(main, /ipcMain\.handle\('desktop:open-workspace'[\s\S]*?return openWorkspace\(\)/)
  assert.match(main, /function openWorkspace\(\) \{\s*return workspaceOpener\.open\(\)\s*\}/)
  assert.match(workspaceOpener, /window\.loadURL\(origin\)/)
  assert.match(workspaceOpener, /opened: true, reused: false/)
  assert.match(workspaceOpener, /failure\('load_failed'\)/)
})

test('every manager script route resolves to its real allowlisted file', () => {
  const { resolveManagerAsset } = require('../src/manager-assets')
  const managerDir = path.join(desktopRoot, 'manager')
  const sourceDir = path.join(desktopRoot, 'src')
  for (const assetPath of ['/', '/index.html', '/manager.js', '/manager.css', '/manager-view.js']) {
    const asset = resolveManagerAsset(assetPath, { managerDir, sourceDir })
    assert.ok(asset, `missing route ${assetPath}`)
    assert.equal(fs.existsSync(asset.filePath), true, `route ${assetPath} points to a missing file`)
  }
  assert.equal(
    resolveManagerAsset('/manager-view.js', { managerDir, sourceDir }).filePath,
    path.join(sourceDir, 'manager-view.js'),
  )
  assert.equal(resolveManagerAsset('/configuration-manager.js', { managerDir, sourceDir }), null)
  assert.equal(resolveManagerAsset('/../../backend/.env', { managerDir, sourceDir }), null)
  assert.equal(resolveManagerAsset('/favicon.ico', { managerDir, sourceDir }), null)
})

test('packaged startup uses frozen external profiles and never falls back to source paths', () => {
  const main = read('src/main.js')
  assert.ok(main.indexOf('parseUserDataDirArg(process.argv)') < main.indexOf('app.requestSingleInstanceLock()'))
  assert.match(main, /if \(app\.isPackaged\) \{[\s\S]*?resolvePackagedPaths\(/)
  assert.match(main, /validatePackagedStaticResources\(unresolvedProfile\)/)
  assert.match(main, /validatePackagedResources\(packagedUnresolvedProfile\)/)
  assert.match(main, /createPackagedLaunchSpec\(/)
  assert.match(main, /validatePackagedInspection\(packagedProfile, inspection\)/)
  assert.match(main, /resolveSourcePaths\(\{ projectRoot: PROJECT_ROOT \}\)/)
  assert.doesNotMatch(main, /source_mode_only/)
})
