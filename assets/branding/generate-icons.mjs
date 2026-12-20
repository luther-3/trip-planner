import fs from 'node:fs'
import path from 'node:path'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'

const scriptDirectory = path.dirname(fileURLToPath(import.meta.url))
const repositoryRoot = path.resolve(scriptDirectory, '..', '..')
const require = createRequire(import.meta.url)
const { chromium } = require(path.join(repositoryRoot, 'frontend', 'node_modules', 'playwright'))
const sourcePath = path.join(scriptDirectory, 'trip-planner.svg')
const source = fs.readFileSync(sourcePath, 'utf8')
const backgroundRect = '<rect width="512" height="512" rx="112" fill="#3f665a"/>'
const densityIcons = [
  { name: 'mdpi', legacy: 48, foreground: 108 },
  { name: 'hdpi', legacy: 72, foreground: 162 },
  { name: 'xhdpi', legacy: 96, foreground: 216 },
  { name: 'xxhdpi', legacy: 144, foreground: 324 },
  { name: 'xxxhdpi', legacy: 192, foreground: 432 },
]
const icoSizes = [16, 24, 32, 48, 64, 128, 256]
const foregroundScale = 0.74
const foregroundOffset = (512 * (1 - foregroundScale)) / 2

function fail(message) {
  throw new Error(`icon_generation_${message}`)
}

function artworkFromSvg(svg) {
  const openingEnd = svg.indexOf('>')
  const closingStart = svg.lastIndexOf('</svg>')
  if (openingEnd < 0 || closingStart < openingEnd || !svg.includes('viewBox="0 0 512 512"')) {
    fail('source_invalid')
  }
  const body = svg.slice(openingEnd + 1, closingStart)
  if (!body.includes(backgroundRect)) fail('source_background_missing')
  return body.replace(backgroundRect, '')
}

const artwork = artworkFromSvg(source)

function makeSvg({ size = 512, background = 'rounded', scale = 1 } = {}) {
  let backdrop = ''
  if (background === 'rounded') backdrop = backgroundRect
  if (background === 'square') backdrop = '<rect width="512" height="512" fill="#3f665a"/>'
  if (background === 'circle') backdrop = '<circle cx="256" cy="256" r="256" fill="#3f665a"/>'
  if (!['rounded', 'square', 'circle', 'transparent'].includes(background)) fail('background_invalid')
  const offset = (512 * (1 - scale)) / 2
  const art = scale === 1
    ? artwork
    : `<g transform="translate(${offset} ${offset}) scale(${scale})">${artwork}</g>`
  return `<svg xmlns="http://www.w3.org/2000/svg" width="${size}" height="${size}" viewBox="0 0 512 512">${backdrop}${art}</svg>`
}

function pngSize(png) {
  if (png.length < 24 || png.subarray(0, 8).toString('hex') !== '89504e470d0a1a0a') fail('png_invalid')
  return { width: png.readUInt32BE(16), height: png.readUInt32BE(20) }
}

function assertPngSize(png, size) {
  const dimensions = pngSize(png)
  if (dimensions.width !== size || dimensions.height !== size) fail(`png_dimensions_${size}`)
}

function pathDataBefore(svg, marker) {
  const markerIndex = svg.indexOf(marker)
  const pathStart = svg.lastIndexOf('<path ', markerIndex)
  const dataStart = svg.indexOf('d="', pathStart) + 3
  const dataEnd = svg.indexOf('"', dataStart)
  if (markerIndex < 0 || pathStart < 0 || dataStart < 3 || dataEnd < 0) fail('source_geometry_missing')
  return svg.slice(dataStart, dataEnd)
}

function routeGeometryFromSvg(svg) {
  const darkRoute = pathDataBefore(svg, 'stroke="#29483f"')
  const warmRoute = pathDataBefore(svg, 'stroke="#c7774a"')
  if (darkRoute !== warmRoute) fail('route_layers_mismatch')
  return darkRoute
}

function makeIco(images) {
  const header = Buffer.alloc(6)
  header.writeUInt16LE(1, 2)
  header.writeUInt16LE(images.length, 4)
  let nextOffset = header.length + (images.length * 16)
  const entries = images.map(({ size, png }) => {
    assertPngSize(png, size)
    const entry = Buffer.alloc(16)
    entry.writeUInt8(size === 256 ? 0 : size, 0)
    entry.writeUInt8(size === 256 ? 0 : size, 1)
    entry.writeUInt8(0, 2)
    entry.writeUInt8(0, 3)
    entry.writeUInt16LE(1, 4)
    entry.writeUInt16LE(32, 6)
    entry.writeUInt32LE(png.length, 8)
    entry.writeUInt32LE(nextOffset, 12)
    nextOffset += png.length
    return entry
  })
  return Buffer.concat([header, ...entries, ...images.map(({ png }) => png)])
}

function adaptiveIconXml(withMonochrome = false) {
  const monochromeLayer = withMonochrome
    ? '    <monochrome android:drawable="@drawable/ic_launcher_monochrome" />\n'
    : ''
  return `<?xml version="1.0" encoding="utf-8"?>\n<adaptive-icon xmlns:android="http://schemas.android.com/apk/res/android">\n    <background android:drawable="@color/ic_launcher_background" />\n    <foreground android:drawable="@mipmap/ic_launcher_foreground" />\n${monochromeLayer}</adaptive-icon>\n`
}

function monochromeXml() {
  const mapGroupStart = source.indexOf('<g id="map">')
  const mapPath = source.indexOf('<path ', mapGroupStart)
  const mapDataStart = source.indexOf('d="', mapPath) + 3
  const mapDataEnd = source.indexOf('"', mapDataStart)
  if (mapGroupStart < 0 || mapPath < 0 || mapDataStart < 3 || mapDataEnd < 0) fail('source_map_missing')
  const map = source.slice(mapDataStart, mapDataEnd)
  const folds = pathDataBefore(source, 'stroke="#d8cbb8"')
  const route = routeGeometryFromSvg(source)
  return `<?xml version="1.0" encoding="utf-8"?>
<vector xmlns:android="http://schemas.android.com/apk/res/android"
    android:width="108dp"
    android:height="108dp"
    android:viewportWidth="512"
    android:viewportHeight="512">
    <group
        android:scaleX="0.74"
        android:scaleY="0.74"
        android:translateX="66.56"
        android:translateY="66.56">
        <path
            android:fillColor="#00000000"
            android:pathData="${map}"
            android:strokeColor="#FFFFFFFF"
            android:strokeWidth="10" />
        <path
            android:fillColor="#00000000"
            android:pathData="${folds}"
            android:strokeColor="#FFFFFFFF"
            android:strokeWidth="7" />
        <path
            android:fillColor="#00000000"
            android:pathData="${route}"
            android:strokeColor="#FFFFFFFF"
            android:strokeWidth="20"
            android:strokeLineCap="round"
            android:strokeLineJoin="round" />
        <path
            android:fillColor="#00000000"
            android:pathData="M141,316 A9,9 0,1 0,141,334 A9,9 0,1 0,141,316 Z"
            android:strokeColor="#FFFFFFFF"
            android:strokeWidth="6" />
        <path
            android:fillColor="#00000000"
            android:pathData="M371,168 A22,22 0,1 0,371,212 A22,22 0,1 0,371,168 Z"
            android:strokeColor="#FFFFFFFF"
            android:strokeWidth="9" />
    </group>
</vector>
`
}

function findBrowserExecutable() {
  const programFiles = process.env.ProgramFiles || 'C:\\Program Files'
  const programFilesX86 = process.env['ProgramFiles(x86)'] || 'C:\\Program Files (x86)'
  const localAppData = process.env.LOCALAPPDATA || ''
  const candidates = [
    path.join(programFilesX86, 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
    path.join(programFiles, 'Google', 'Chrome', 'Application', 'chrome.exe'),
    path.join(programFiles, 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
    path.join(localAppData, 'Microsoft', 'Edge', 'Application', 'msedge.exe'),
    path.join(localAppData, 'Google', 'Chrome', 'Application', 'chrome.exe'),
  ]
  const executable = candidates.find((candidate) => candidate && fs.existsSync(candidate))
  if (!executable) fail('renderer_unavailable')
  return executable
}

async function render(browser, svg, size, { transparent = true } = {}) {
  const page = await browser.newPage({ viewport: { width: size, height: size }, deviceScaleFactor: 1 })
  try {
    await page.setContent(`<html><body style="margin:0;background:transparent;line-height:0">${svg}</body></html>`)
    const png = await page.screenshot({ type: 'png', omitBackground: transparent })
    assertPngSize(png, size)
    return png
  } finally {
    await page.close()
  }
}

async function assertOpaquePng(browser, png) {
  const page = await browser.newPage()
  try {
    const alphaExtrema = await page.evaluate(async (dataUrl) => {
      const image = new Image()
      image.src = dataUrl
      await image.decode()
      const canvas = document.createElement('canvas')
      canvas.width = image.width
      canvas.height = image.height
      const context = canvas.getContext('2d')
      context.drawImage(image, 0, 0)
      const pixels = context.getImageData(0, 0, canvas.width, canvas.height).data
      let minAlpha = 255
      let maxAlpha = 0
      for (let index = 3; index < pixels.length; index += 4) {
        minAlpha = Math.min(minAlpha, pixels[index])
        maxAlpha = Math.max(maxAlpha, pixels[index])
      }
      return { minAlpha, maxAlpha }
    }, `data:image/png;base64,${png.toString('base64')}`)
    if (alphaExtrema.minAlpha !== 255 || alphaExtrema.maxAlpha !== 255) fail('ios_icon_not_opaque')
  } finally {
    await page.close()
  }
}

function dataUrl(svg) {
  return `data:image/svg+xml;base64,${Buffer.from(svg).toString('base64')}`
}

async function renderContactSheet(browser) {
  const main = dataUrl(makeSvg())
  const art = artwork
  const html = `<html><head><style>*{box-sizing:border-box}body{margin:0;padding:28px;background:#eee5d8;color:#29483f;font:600 19px Segoe UI,sans-serif;display:flex;gap:28px;align-items:stretch;width:1380px;height:460px}.panel{background:#f6f1e8;border-radius:18px;padding:22px 26px;display:flex;flex-direction:column;gap:22px}.sizes{width:650px}.masks{flex:1}.title{font-size:19px;letter-spacing:.02em}.samples{display:flex;gap:26px;align-items:center;flex:1}.sample{width:180px;display:flex;flex-direction:column;align-items:center;gap:16px}.row{height:120px;display:flex;align-items:center;gap:12px}.native{image-rendering:auto}.zoom{image-rendering:pixelated}.label{font-size:15px;color:#6f766f}.mask-row{display:flex;align-items:center;justify-content:space-around;flex:1}.mask{width:190px;height:190px;overflow:hidden;display:grid;place-items:center;background:#3f665a}.mask svg{width:100%;height:100%}.circle{border-radius:50%}.rounded{border-radius:40px}.mask-label{text-align:center;font-size:15px;color:#6f766f}</style></head><body><section class="panel sizes"><div class="title">Small-size legibility</div><div class="samples">${[16, 32, 48].map((size) => `<div class="sample"><div class="row"><img class="native" src="${main}" width="${size}" height="${size}"><img class="zoom" src="${main}" width="96" height="96"></div><div class="label">${size}px native · ${Math.round(96 / size)}× inspection</div></div>`).join('')}</div></section><section class="panel masks"><div class="title">Android adaptive safe-area · static preview</div><div class="mask-row"><div><div class="mask circle"><svg viewBox="0 0 512 512"><circle cx="256" cy="256" r="256" fill="#3f665a"/><g transform="translate(${foregroundOffset} ${foregroundOffset}) scale(${foregroundScale})">${art}</g></svg></div><div class="mask-label">circle mask</div></div><div><div class="mask rounded"><svg viewBox="0 0 512 512"><rect width="512" height="512" rx="112" fill="#3f665a"/><g transform="translate(${foregroundOffset} ${foregroundOffset}) scale(${foregroundScale})">${art}</g></svg></div><div class="mask-label">rounded-square mask</div></div></div></section></body></html>`
  const page = await browser.newPage({ viewport: { width: 1380, height: 460 }, deviceScaleFactor: 1 })
  try {
    await page.setContent(html)
    return await page.screenshot({ type: 'png' })
  } finally {
    await page.close()
  }
}

async function generate() {
  const browser = await chromium.launch({ headless: true, executablePath: findBrowserExecutable() })
  const outputs = new Map()
  const add = (relativePath, content) => outputs.set(relativePath, content)
  const icoImages = []
  try {
    for (const size of icoSizes) {
      icoImages.push({ size, png: await render(browser, makeSvg({ size }), size) })
    }
    add('desktop/assets/trip-planner.ico', makeIco(icoImages))

    for (const density of densityIcons) {
      const resourceRoot = `frontend/android/app/src/main/res/mipmap-${density.name}`
      add(`${resourceRoot}/ic_launcher.png`, await render(browser, makeSvg({ size: density.legacy }), density.legacy))
      add(`${resourceRoot}/ic_launcher_round.png`, await render(browser, makeSvg({ size: density.legacy, background: 'circle' }), density.legacy))
      add(`${resourceRoot}/ic_launcher_foreground.png`, await render(browser, makeSvg({ size: density.foreground, background: 'transparent', scale: foregroundScale }), density.foreground))
    }

    const iosIcon = await render(browser, makeSvg({ size: 1024, background: 'square' }), 1024, { transparent: false })
    await assertOpaquePng(browser, iosIcon)
    add('frontend/ios/App/App/Assets.xcassets/AppIcon.appiconset/AppIcon-512@2x.png', iosIcon)

    const preview = await render(browser, makeSvg({ size: 1024 }), 1024)
    add('assets/branding/trip-planner-preview.png', preview)
    add('assets/branding/trip-planner-preview-contact.png', await renderContactSheet(browser))

    add('frontend/android/app/src/main/res/mipmap-anydpi-v26/ic_launcher.xml', adaptiveIconXml())
    add('frontend/android/app/src/main/res/mipmap-anydpi-v26/ic_launcher_round.xml', adaptiveIconXml())
    add('frontend/android/app/src/main/res/mipmap-anydpi-v33/ic_launcher.xml', adaptiveIconXml(true))
    add('frontend/android/app/src/main/res/mipmap-anydpi-v33/ic_launcher_round.xml', adaptiveIconXml(true))
    add('frontend/android/app/src/main/res/drawable-v33/ic_launcher_monochrome.xml', monochromeXml())
    add('frontend/android/app/src/main/res/values/ic_launcher_background.xml', `<?xml version="1.0" encoding="utf-8"?>\n<resources>\n    <color name="ic_launcher_background">#3F665A</color>\n</resources>\n`)
  } finally {
    await browser.close()
  }

  const checkOnly = process.argv.includes('--check')
  const mismatches = []
  for (const [relativePath, contents] of outputs) {
    const outputPath = path.join(repositoryRoot, ...relativePath.split('/'))
    if (checkOnly) {
      if (!fs.existsSync(outputPath) || !fs.readFileSync(outputPath).equals(Buffer.isBuffer(contents) ? contents : Buffer.from(contents))) {
        mismatches.push(relativePath)
      }
    } else {
      fs.mkdirSync(path.dirname(outputPath), { recursive: true })
      fs.writeFileSync(outputPath, contents)
    }
  }
  if (mismatches.length) fail(`outputs_changed:${mismatches.join(',')}`)

  for (const removedDefault of [
    'frontend/android/app/src/main/res/drawable/ic_launcher_background.xml',
    'frontend/android/app/src/main/res/drawable-v24/ic_launcher_foreground.xml',
  ]) {
    if (fs.existsSync(path.join(repositoryRoot, ...removedDefault.split('/')))) fail('default_android_icon_remains')
  }
  console.log(`${checkOnly ? 'Verified' : 'Generated'} ${outputs.size} icon resources from assets/branding/trip-planner.svg`)
}

generate().catch((error) => {
  console.error(error instanceof Error ? error.message : 'icon_generation_failed')
  process.exitCode = 1
})
