// Visit scenarios on a running dev server and record what a reviewer needs:
// a screenshot, the browser console errors, and requests that failed.
//   node capture.cjs <scenarios.json> <base-url> <out-dir>
// scenarios.json: [{ "name": "tutor-dashboard", "path": "/tutor",
//                    "viewports": [{ "name": "desktop", "width": 1280, "height": 900 }] }]
const fs = require('node:fs')
const path = require('node:path')
const { chromium } = require('playwright')

const HIDE_DEV_OVERLAYS = 'nextjs-portal, [data-nextjs-toast], [data-next-badge-root] { display: none !important; }'
const DEFAULT_VIEWPORTS = [
  { name: 'desktop', width: 1280, height: 900 },
  { name: 'mobile', width: 390, height: 844 },
]

async function capture(browser, baseUrl, outDir, scenario, viewport) {
  const context = await browser.newContext({ viewport, reducedMotion: 'reduce' })
  const page = await context.newPage()
  const consoleErrors = []
  const failedRequests = []
  page.on('console', m => { if (m.type() === 'error') consoleErrors.push(m.text().slice(0, 300)) })
  page.on('pageerror', e => consoleErrors.push(`uncaught: ${String(e.message).slice(0, 300)}`))
  page.on('requestfailed', r => failedRequests.push(`failed ${r.method()} ${r.url().split('?')[0]}`))
  page.on('response', r => { if (r.status() >= 400) failedRequests.push(`${r.status()} ${r.request().method()} ${r.url().split('?')[0]}`) })
  const file = `${scenario.name}-${viewport.name}.png`
  let status = null
  let error = null
  try {
    const response = await page.goto(new URL(scenario.path, baseUrl).toString(), { waitUntil: 'networkidle', timeout: 300000 })
    status = response ? response.status() : null
    await page.addStyleTag({ content: HIDE_DEV_OVERLAYS })
    await page.waitForTimeout(500)
    await page.screenshot({ path: path.join(outDir, file), fullPage: true })
  } catch (e) {
    error = String(e.message || e).slice(0, 300)
  }
  await context.close()
  return { scenario: scenario.name, viewport: viewport.name, path: scenario.path, status, error,
           screenshot: error ? null : file, consoleErrors, failedRequests }
}

async function main() {
  const [scenariosFile, baseUrl, outDir] = process.argv.slice(2)
  const scenarios = JSON.parse(fs.readFileSync(scenariosFile, 'utf8'))
  fs.mkdirSync(outDir, { recursive: true })
  const browser = await chromium.launch()
  const results = []
  try {
    for (const scenario of scenarios) {
      for (const viewport of scenario.viewports || DEFAULT_VIEWPORTS) {
        results.push(await capture(browser, baseUrl, outDir, scenario, viewport))
      }
    }
  } finally {
    await browser.close()
  }
  fs.writeFileSync(path.join(outDir, 'capture.json'), JSON.stringify(results, null, 2))
}

main().catch(e => { console.error(e); process.exit(1) })
