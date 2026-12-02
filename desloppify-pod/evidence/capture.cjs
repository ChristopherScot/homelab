// Visit scenarios on a running dev server and record what a reviewer needs:
// a screenshot, the document's status, browser console errors, and requests that failed.
//   node capture.cjs <scenarios.json> <base-url> <out-dir>
// scenarios.json: { "hide": "<css selectors>", "ignore": ["<url regex>"], "scenarios": [{ "name": "tutor-dashboard", "path": "/tutor",
//                   "viewports": [{ "name": "desktop", "width": 1280, "height": 900, "id": "tutor-dashboard-desktop" }] }] }
const fs = require('node:fs')
const path = require('node:path')
const { chromium } = require('playwright')

async function capture(browser, baseUrl, outDir, hide, ignore, scenario, viewport) {
  const noise = url => ignore.some(re => re.test(url))
  const context = await browser.newContext({ viewport: { width: viewport.width, height: viewport.height },
                                             reducedMotion: 'reduce' })
  const page = await context.newPage()
  const consoleErrors = []
  const failedRequests = []
  let recording = true
  page.on('console', m => { if (recording && m.type() === 'error') consoleErrors.push(m.text().slice(0, 300)) })
  page.on('pageerror', e => { if (recording) consoleErrors.push(`uncaught: ${String(e.message).slice(0, 300)}`) })
  page.on('requestfailed', r => {
    const reason = (r.failure() || {}).errorText || 'failed'
    if (recording && !noise(r.url()) && !/ERR_ABORTED/.test(reason)) {
      failedRequests.push(`${reason} ${r.method()} ${r.url().split('?')[0]}`)
    }
  })
  page.on('response', r => {
    if (recording && r.status() >= 400 && !noise(r.url())) {
      failedRequests.push(`${r.status()} ${r.request().method()} ${r.url().split('?')[0]}`)
    }
  })
  const file = `${viewport.id}.png`
  let status = null
  let error = null
  try {
    const response = await page.goto(new URL(scenario.path, baseUrl).toString(), { waitUntil: 'networkidle', timeout: 300000 })
    status = response ? response.status() : null
    if (hide) await page.addStyleTag({ content: `${hide} { display: none !important; }` })
    await page.waitForTimeout(500)
    await page.screenshot({ path: path.join(outDir, file), fullPage: true })
  } catch (e) {
    error = String(e.message || e).slice(0, 300)
  }
  recording = false
  await context.close()
  return { scenario: scenario.name, viewport: viewport.name, id: viewport.id, path: scenario.path, status, error,
           screenshot: error ? null : file, consoleErrors, failedRequests }
}

async function main() {
  const [scenariosFile, baseUrl, outDir] = process.argv.slice(2)
  const { hide, ignore, scenarios } = JSON.parse(fs.readFileSync(scenariosFile, 'utf8'))
  const ignored = (ignore || []).map(pattern => new RegExp(pattern))
  fs.mkdirSync(outDir, { recursive: true })
  const browser = await chromium.launch()
  const results = []
  try {
    for (const scenario of scenarios) {
      for (const viewport of scenario.viewports) {
        results.push(await capture(browser, baseUrl, outDir, hide, ignored, scenario, viewport))
      }
    }
  } finally {
    await browser.close()
  }
  fs.writeFileSync(path.join(outDir, 'capture.json'), JSON.stringify(results, null, 2))
}

main().catch(e => { console.error(e); process.exit(1) })
