// Only a trusted local engine and an inert option object enter this blank page.
const { chromium } = require('playwright-core')
const { readFileSync } = require('node:fs')

async function render() {
  const input = JSON.parse(readFileSync(0, 'utf8'))
  const browser = await chromium.launch({ headless: true, executablePath: process.env.DARA_CHROMIUM })
  try {
    // DAClaw's DAComp capture geometry. DV replicas retain the reference renderer.
    const report = Boolean(input.pageCSS)
    const page = await browser.newPage({
      viewport: report ? { width: 1100, height: 700 } : { width: 1280, height: 760 },
      deviceScaleFactor: report ? 2 : 1, offline: true, serviceWorkers: 'block',
    })
    await page.route('**/*', route => route.abort())
    if (report) {
      await page.setContent('<div class="wrap"><h1></h1><p class="muted"></p><div class="card"><div id="plot" class="chart"></div></div></div>')
      await page.addStyleTag({ content: input.pageCSS })
    } else {
      await page.setContent('<style>body{margin:28px;font:17px Arial,sans-serif}h1{font-size:24px;text-align:center}#plot{height:625px}</style><h1></h1><div id="plot"></div>')
    }
    await page.addScriptTag({ path: process.argv[2] })
    const stats = await page.evaluate(async ({ title, subtitle, option }) => {
      if (!option.title?.text) document.querySelector('h1').textContent = title
      const caption = document.querySelector('.muted')
      if (caption && subtitle) caption.textContent = subtitle
      else caption?.remove()
      const chart = window.echarts.init(document.getElementById('plot'))
      // As in dacomp_da/run_task.py, wait for progressive series before capture.
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error('Chart did not finish rendering')), 5000)
        chart.on('finished', () => { clearTimeout(timer); resolve() })
        chart.setOption({ ...option, animation: false, tooltip: { show: false } })
      })
      const canvas = chart.renderToCanvas()
      const data = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height).data
      let ink = 0
      for (let i = 3; i < data.length; i += 4) if (data[i] && Math.min(data[i-1], data[i-2], data[i-3]) < 225) ink++
      return { ink, series: chart.getOption().series.map(s => [s.type, s.data.length]) }
    }, input)
    if (stats.ink < 100 || !stats.series.length || stats.series.some(s => !s[1])) throw Error('Empty plot')
    if (report) await page.locator('.wrap').screenshot({ path: process.argv[3] })
    else await page.screenshot({ path: process.argv[3], fullPage: true })
    process.stdout.write(JSON.stringify(stats))
  } finally {
    await browser.close()
  }
}
render().catch(e => { console.error(e.message); process.exitCode = 1 })
