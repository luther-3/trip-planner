const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { createHash } = require('node:crypto')
const { spawnSync } = require('node:child_process')
const { PNG } = require('../../frontend/node_modules/pngjs')
const { ICON_SOURCE_FILES } = require('../src/package-policy')

const repositoryRoot = path.resolve(__dirname, '..', '..')
const androidRes = path.join(repositoryRoot, 'frontend', 'android', 'app', 'src', 'main', 'res')
const densityIcons = [
  { name: 'mdpi', legacy: 48, foreground: 108 },
  { name: 'hdpi', legacy: 72, foreground: 162 },
  { name: 'xhdpi', legacy: 96, foreground: 216 },
  { name: 'xxhdpi', legacy: 144, foreground: 324 },
  { name: 'xxxhdpi', legacy: 192, foreground: 432 },
]

function imageStats(image) {
  let minAlpha = 255
  let maxAlpha = 0
  for (let index = 3; index < image.data.length; index += 4) {
    minAlpha = Math.min(minAlpha, image.data[index])
    maxAlpha = Math.max(maxAlpha, image.data[index])
  }
  return { minAlpha, maxAlpha }
}

function readPng(filePath, size) {
  const image = PNG.sync.read(fs.readFileSync(filePath))
  assert.equal(image.width, size, `${path.basename(filePath)} width`)
  assert.equal(image.height, size, `${path.basename(filePath)} height`)
  return image
}

// Git e3b6e06: the reviewed Windows/Android/iOS exports were rasterized by
// an older browser. A different Skia build may change even decoded edge
// pixels. Accept the whole original set, never a mix of individual hashes.
const releasedSet = 'f3befb0fd634d256a778fa3bf26a0c78c914f6067fc653a1221ffa9bfc280b1f'
const iconFiles = [...ICON_SOURCE_FILES, 'desktop/assets/trip-planner.ico'].sort()

function iconSetDigest(read) {
  const entries = iconFiles.map((file) => {
    const bytes = read(file)
    const data = /\.(mjs|xml|svg|json)$/.test(file) ? bytes.toString('utf8').replaceAll('\r\n', '\n') : bytes
    return [file, createHash('sha256').update(data).digest('hex')]
  })
  return createHash('sha256').update(JSON.stringify(entries)).digest('hex')
}

function readAsset(file) {
  return fs.readFileSync(path.join(repositoryRoot, file))
}

test('icon exports reproduce from SVG or match the complete reviewed source and export set', (t) => {
  for (const relativePath of ICON_SOURCE_FILES) {
    assert.equal(fs.existsSync(path.join(repositoryRoot, ...relativePath.split('/'))), true, `missing icon source ${relativePath}`)
  }
  const generator = spawnSync(process.execPath, ['assets/branding/generate-icons.mjs', '--check'], {
    cwd: repositoryRoot,
    encoding: 'utf8',
    windowsHide: true,
    timeout: 60000,
  })
  // A renderer failure, missing file or invalid SVG must still fail the test.
  if (generator.status === 1 && /^icon_generation_outputs_changed:[^\r\n]+$/.test(generator.stderr.trim())) {
    assert.equal(iconSetDigest(readAsset), releasedSet, generator.stderr)
    // The generator checks for obsolete defaults only *after* matching bytes.
    for (const file of ['drawable/ic_launcher_background.xml', 'drawable-v24/ic_launcher_foreground.xml']) {
      assert.equal(fs.existsSync(path.join(androidRes, file)), false, file)
    }
    t.diagnostic('Rasterizer or checkout differs; verified the complete e3b6e06 icon set by SHA-256')
    return
  }
  assert.equal(generator.status, 0, `${generator.stdout}\n${generator.stderr}`)
  assert.match(generator.stdout, /Verified 25 icon resources/)
})

test('the reviewed digest binds the generator, SVG and each exported file, ignoring only text checkout EOLs', () => {
  const original = iconSetDigest(readAsset)
  assert.equal(iconSetDigest((file) => /\.(mjs|xml|svg|json)$/.test(file)
    ? Buffer.from(readAsset(file).toString('utf8').replace(/\r?\n/g, '\r\n'))
    : readAsset(file)), original)
  for (const target of iconFiles) {
    const changed = iconSetDigest((file) => file === target
      ? Buffer.concat([readAsset(file), Buffer.of(0)])
      : readAsset(file))
    assert.notEqual(changed, original, target)
  }
})

test('Windows ICO has every requested PNG image size and a valid directory', () => {
  const ico = fs.readFileSync(path.join(repositoryRoot, 'desktop', 'assets', 'trip-planner.ico'))
  assert.equal(ico.readUInt16LE(0), 0)
  assert.equal(ico.readUInt16LE(2), 1)
  assert.equal(ico.readUInt16LE(4), 7)
  const expectedSizes = [16, 24, 32, 48, 64, 128, 256]
  const minimumImageOffset = 6 + (16 * expectedSizes.length)
  for (let index = 0; index < expectedSizes.length; index += 1) {
    const entryOffset = 6 + (16 * index)
    const entry = ico.subarray(entryOffset, entryOffset + 16)
    const size = entry.readUInt8(0) || 256
    const height = entry.readUInt8(1) || 256
    const imageBytes = entry.readUInt32LE(8)
    const imageOffset = entry.readUInt32LE(12)
    assert.equal(size, expectedSizes[index])
    assert.equal(height, expectedSizes[index])
    assert.ok(imageOffset >= minimumImageOffset)
    assert.ok(imageOffset + imageBytes <= ico.length)
    const embedded = PNG.sync.read(ico.subarray(imageOffset, imageOffset + imageBytes))
    assert.equal(embedded.width, expectedSizes[index])
    assert.equal(embedded.height, expectedSizes[index])
  }
})

test('Android launcher assets cover every density and remain inside the adaptive safe circle', () => {
  for (const density of densityIcons) {
    const root = path.join(androidRes, `mipmap-${density.name}`)
    const square = readPng(path.join(root, 'ic_launcher.png'), density.legacy)
    const round = readPng(path.join(root, 'ic_launcher_round.png'), density.legacy)
    const foreground = readPng(path.join(root, 'ic_launcher_foreground.png'), density.foreground)
    assert.ok(imageStats(square).minAlpha < 255, `${density.name} square icon should retain its rounded corners`)
    assert.ok(imageStats(round).minAlpha < 255, `${density.name} round icon should retain transparent corners`)
    assert.ok(imageStats(foreground).minAlpha < 255, `${density.name} foreground should be transparent`)

    const safeRadius = 33 * (density.foreground / 108)
    for (let y = 0; y < foreground.height; y += 1) {
      for (let x = 0; x < foreground.width; x += 1) {
        if (foreground.data[((y * foreground.width) + x) * 4 + 3] <= 2) continue
        const distance = Math.hypot(x + 0.5 - (foreground.width / 2), y + 0.5 - (foreground.height / 2))
        assert.ok(distance <= safeRadius + 0.5, `${density.name} foreground pixel outside 33dp safe circle`)
      }
    }
  }

  const v26 = fs.readFileSync(path.join(androidRes, 'mipmap-anydpi-v26', 'ic_launcher.xml'), 'utf8')
  const roundV26 = fs.readFileSync(path.join(androidRes, 'mipmap-anydpi-v26', 'ic_launcher_round.xml'), 'utf8')
  const v33 = fs.readFileSync(path.join(androidRes, 'mipmap-anydpi-v33', 'ic_launcher.xml'), 'utf8')
  const roundV33 = fs.readFileSync(path.join(androidRes, 'mipmap-anydpi-v33', 'ic_launcher_round.xml'), 'utf8')
  assert.doesNotMatch(v26 + roundV26, /monochrome|ic_launcher_monochrome/)
  assert.match(v33 + roundV33, /<monochrome android:drawable="@drawable\/ic_launcher_monochrome" \/>/)
})

test('themed monochrome route path stays identical to the main SVG route', () => {
  const svg = fs.readFileSync(path.join(repositoryRoot, 'assets', 'branding', 'trip-planner.svg'), 'utf8')
  const monochrome = fs.readFileSync(path.join(androidRes, 'drawable-v33', 'ic_launcher_monochrome.xml'), 'utf8')
  const darkRoute = svg.match(/<path d="([^"]+)" fill="none" stroke="#29483f"/)
  const warmRoute = svg.match(/<path d="([^"]+)" fill="none" stroke="#c7774a"/)
  const monochromeRoute = monochrome.match(/android:pathData="([^"]+)"\s+android:strokeColor="#FFFFFFFF"\s+android:strokeWidth="20"/)
  assert.ok(darkRoute)
  assert.ok(warmRoute)
  assert.ok(monochromeRoute)
  assert.equal(darkRoute[1], warmRoute[1])
  assert.equal(monochromeRoute[1], darkRoute[1])
})

test('iOS AppIcon source is opaque and remains 1024 square', () => {
  const iosIcon = readPng(path.join(repositoryRoot, 'frontend', 'ios', 'App', 'App', 'Assets.xcassets', 'AppIcon.appiconset', 'AppIcon-512@2x.png'), 1024)
  assert.deepEqual(imageStats(iosIcon), { minAlpha: 255, maxAlpha: 255 })
})

test('both desktop windows share the standalone ICO and package configuration embeds it', () => {
  const mainSource = fs.readFileSync(path.join(repositoryRoot, 'desktop', 'src', 'main.js'), 'utf8')
  assert.match(mainSource, /const APP_ICON_PATH = path\.join\(__dirname, '\.\.', 'assets', 'trip-planner\.ico'\)/)
  assert.equal(mainSource.match(/icon: APP_ICON_PATH/g)?.length, 2)
  const packagePolicy = require('../src/package-policy')
  const options = packagePolicy.createPortablePackagerOptions({
    desktopRoot: path.join(repositoryRoot, 'desktop'),
    backendRuntimeDir: path.join(repositoryRoot, 'desktop', 'build', 'runtime-test', 'backend-runtime'),
    frontendResourceDir: path.join(repositoryRoot, 'desktop', 'build', 'package-test', 'frontend-dist'),
    outputDir: path.join(repositoryRoot, 'desktop', 'dist', 'portable-test'),
    packagerTempDir: path.join(repositoryRoot, 'desktop', 'build', 'package-test', 'packager-temp'),
    appVersion: '0.1.0',
  })
  assert.equal(options.icon, path.join(repositoryRoot, 'desktop', 'assets', 'trip-planner.ico'))
  assert.equal(packagePolicy.createPackagerIgnore(path.join(repositoryRoot, 'desktop'))('/assets/trip-planner.ico'), false)
})
