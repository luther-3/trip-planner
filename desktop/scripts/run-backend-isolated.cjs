// Keep this launcher out of node --test's test-* auto-discovery.
// Run pytest with an explicit empty profile. Does not start the user's desktop app.
const { spawnSync } = require('node:child_process')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { createQaPythonEnvironment, resolveQaPythonRuntime } = require('./qa-python-runtime')

const repo = path.resolve(__dirname, '../..')
const python = resolveQaPythonRuntime(repo)
if (!fs.existsSync(path.join(repo, 'frontend/dist/index.html'))) {
  throw new Error('Build frontend/dist before running the backend suite.')
}
const scratch = fs.mkdtempSync(path.join(os.tmpdir(), 'trip-backend-qa-'))
const audit = path.join(scratch, 'audit.json')
const program = `
import sys
from pathlib import Path
import pytest
backend = Path(sys.argv[1]) / "backend"
sys.path.insert(0, str(backend))
sys.path.insert(0, str(backend / "tests"))
import hotel_area_qa_guard
raise SystemExit(pytest.main([
    "-q", "-p", "no:cacheprovider", "--hotel-area-audit-report", sys.argv[2],
    "--junitxml", "report.xml", str(backend / "tests")
], plugins=[hotel_area_qa_guard]))
`
console.log('Temporary test results:', scratch)
const result = spawnSync(python, ['-I', '-B', '-X', 'utf8', '-c', program, repo, audit], {
  cwd: scratch, windowsHide: true, stdio: 'inherit',
  env: { ...createQaPythonEnvironment(repo, scratch), NO_PROXY: 'localhost,127.0.0.1,::1' },
})
if (result.error) throw result.error
const counts = JSON.parse(fs.readFileSync(audit, 'utf8'))
console.log('pytest audit:', counts)
process.exitCode = result.status ?? 1
if (counts.formal_file_attempts !== 0 || counts.external_connect_attempts !== 0) process.exitCode = 1
