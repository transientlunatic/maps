// Print the box labels to PDF, and save each as a PNG (needs Playwright):
//   node scripts/label_pdf.js data/labels/mamores/labels.html
const path = require('path');
const { chromium } = require('playwright');

(async () => {
  const src = path.resolve(process.argv[2] || 'data/labels/mamores/labels.html');
  const dir = path.dirname(src);
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 800, height: 1130 }, deviceScaleFactor: 4 });
  page.on('pageerror', (e) => { console.error(e.message); process.exitCode = 1; });
  await page.goto('file://' + src);
  await page.waitForSelector('body[data-ready]', { timeout: 120000 });
  await page.pdf({ path: path.join(dir, 'labels.pdf'), preferCSSPageSize: true, printBackground: true });
  // Where each label is on the page (an element screenshot of a nested SVG comes out wrong)
  const labels = await page.$$eval('svg.label', (nodes) => nodes.map((n) => {
    const mm = 96 / 25.4, sheet = n.ownerSVGElement.getBoundingClientRect();
    const at = (a) => n[a].baseVal.value * mm;
    return { x: sheet.x + at('x'), y: sheet.y + window.scrollY + at('y'), width: at('width'), height: at('height') };
  }));
  for (const [i, clip] of labels.entries()) {
    await page.screenshot({ path: path.join(dir, `label-${String(i + 1).padStart(2, '0')}.png`), clip, fullPage: true });
  }
  await browser.close();
  console.log(`Wrote ${dir}/labels.pdf and ${labels.length} PNGs`);
})();
