function encodePowerShellCommand(script) {
  if (typeof script !== 'string' || !script) throw new TypeError('A PowerShell script is required')
  const source = [
    '$ProgressPreference = "SilentlyContinue"',
    '[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)',
    '$OutputEncoding = [System.Text.UTF8Encoding]::new($false)',
    script,
  ].join('\n')
  return Buffer.from(source, 'utf16le').toString('base64')
}

function parsePowerShellJson(output) {
  if (typeof output !== 'string') throw new TypeError('PowerShell output must be text')
  const trimmed = output.trim()
  if (!trimmed) return []
  const record = JSON.parse(trimmed)
  return Array.isArray(record) ? record : [record]
}

module.exports = { encodePowerShellCommand, parsePowerShellJson }
