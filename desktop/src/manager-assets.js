const path = require('node:path')

function resolveManagerAsset(urlPath, { managerDir, sourceDir }) {
  if (typeof urlPath !== 'string') return null
  const assets = {
    '/': [path.join(managerDir, 'index.html'), 'text/html; charset=utf-8'],
    '/index.html': [path.join(managerDir, 'index.html'), 'text/html; charset=utf-8'],
    '/manager.js': [path.join(managerDir, 'manager.js'), 'text/javascript; charset=utf-8'],
    '/manager.css': [path.join(managerDir, 'manager.css'), 'text/css; charset=utf-8'],
    '/manager-view.js': [path.join(sourceDir, 'manager-view.js'), 'text/javascript; charset=utf-8'],
  }
  const asset = assets[urlPath]
  if (!asset) return null
  return Object.freeze({ filePath: path.resolve(asset[0]), contentType: asset[1] })
}

module.exports = { resolveManagerAsset }
