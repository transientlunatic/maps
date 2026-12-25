// Save the Furths map as a PNG (needs Playwright):  node scripts/furths_png.js [in.html] [out.png] [scale]
const path = require('path');
const { chromium } = require('playwright');

(async () => {
  const [src = 'data/furths/furths.html', dst = 'data/furths/furths.png', scale = '2'] = process.argv.slice(2);
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 2000, height: 1320 }, deviceScaleFactor: +scale });
  page.on('pageerror', (e) => { console.error(e.message); process.exitCode = 1; });
  page.on('console', (m) => console.log(m.text()));
  await page.goto('file://' + path.resolve(src));
  await page.waitForSelector('g.row');
  await page.screenshot({ path: dst });
  await browser.close();
  console.log(`Wrote ${dst}`);
})();
