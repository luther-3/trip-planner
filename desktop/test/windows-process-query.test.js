const test = require('node:test')
const assert = require('node:assert/strict')
const childProcess = require('node:child_process')
const path = require('node:path')

const { encodePowerShellCommand, parsePowerShellJson } = require('../scripts/windows-process-query')

test('PowerShell emits UTF-8 JSON that preserves Chinese install paths', { skip: process.platform !== 'win32' }, () => {
  const script = '$installPath = "D:\\临时 行旅计划\\程序目录 B"; [ordered]@{path=$installPath; roundtrip=($installPath -eq "D:\\临时 行旅计划\\程序目录 B")} | ConvertTo-Json -Compress'
  const result = childProcess.spawnSync('powershell.exe', [
    '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', encodePowerShellCommand(script),
  ], {
    encoding: 'utf8',
    windowsHide: true,
    timeout: 15000,
    stdio: ['ignore', 'pipe', 'pipe'],
  })
  assert.equal(result.error, undefined)
  assert.equal(result.status, 0, result.stderr)
  assert.doesNotMatch(result.stderr, /CLIXML/i)
  assert.deepEqual(parsePowerShellJson(result.stdout), [{
    path: path.win32.join('D:\\', '临时 行旅计划', '程序目录 B'),
    roundtrip: true,
  }])
})
