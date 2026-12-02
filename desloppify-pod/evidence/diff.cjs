// Compare two screenshots: write a diff image and print how much changed.
//   node diff.cjs <before.png> <after.png> <diff.png>   ->   {"changed": 123, "total": 456, "sameSize": true}
const fs = require('node:fs')
const { PNG } = require('pngjs')
const pixelmatch = require('pixelmatch')

function padded(png, width, height) {
  if (png.width === width && png.height === height) return png
  const out = new PNG({ width, height })
  out.data.fill(255)
  PNG.bitblt(png, out, 0, 0, png.width, png.height, 0, 0)
  return out
}

const [beforeFile, afterFile, diffFile] = process.argv.slice(2)
const before = PNG.sync.read(fs.readFileSync(beforeFile))
const after = PNG.sync.read(fs.readFileSync(afterFile))
const width = Math.max(before.width, after.width)
const height = Math.max(before.height, after.height)
const diff = new PNG({ width, height })
const changed = pixelmatch(padded(before, width, height).data, padded(after, width, height).data,
                           diff.data, width, height, { threshold: 0.1 })
fs.writeFileSync(diffFile, PNG.sync.write(diff))
console.log(JSON.stringify({ changed, total: width * height,
                             sameSize: before.width === after.width && before.height === after.height }))
