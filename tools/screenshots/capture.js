// Regenerates docs/images/*.png from the demo server. Usage: tools/screenshots/run.sh
// Needs node + playwright (with chromium).
const { chromium } = require('playwright');
const path = require('path');

const ACTIVE = process.env.ACTIVE_URL || 'http://127.0.0.1:18080';
const STANDBY = process.env.STANDBY_URL || 'http://127.0.0.1:18081';
const OUT = process.env.OUT || path.resolve(__dirname, '../../docs/images');

(async () => {
  const browser = await browser_();
  const desk = { viewport: { width: 1280, height: 800 }, deviceScaleFactor: 2 };
  const shot = async (opts, url, file, prep, full) => {
    const ctx = await browser.newContext(opts);
    const p = await ctx.newPage();
    if (!prep || !prep.setup) await p.addInitScript(() => sessionStorage.setItem('uhgSkip', '1'));
    await p.goto(url); await p.waitForTimeout(900);
    if (prep && prep.fn) { await prep.fn(p); }
    // the "no password" banner is real but distracting in docs; hide it unless it is the subject
    if (!prep || !prep.banner) await p.addStyleTag({ content: '#openBanner{display:none!important}' });
    await p.waitForTimeout(250);
    await p.screenshot({ path: path.join(OUT, file), fullPage: !!full });
    await ctx.close();
    console.log('wrote', file);
  };
  await shot(desk, ACTIVE + '/#dashboard', 'dashboard.png');
  await shot({ ...desk, colorScheme: 'dark' }, STANDBY + '/#dashboard', 'dashboard-dark.png');
  await shot(desk, ACTIVE + '/#hotspots', 'hotspots.png');
  await shot(desk, STANDBY + '/#hotspots', 'scan.png', { fn: async p => {
    await p.click('[data-act="openScan"]'); await p.waitForTimeout(1400); } });
  await shot(desk, STANDBY + '/#hotspots', 'add-hotspot.png', { fn: async p => {
    await p.click('[data-act="openHs"] >> nth=0'); await p.fill('#fSsid', 'Alex’s iPad'); await p.waitForTimeout(200); } });
  await shot(desk, STANDBY + '/#activity', 'activity.png');
  await shot(desk, STANDBY + '/#settings', 'settings.png');
  await shot(desk, STANDBY + '/', 'first-run.png', { setup: true, banner: true });
  await shot({ viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, isMobile: true, hasTouch: true },
    ACTIVE + '/#dashboard', 'mobile.png');
  await browser.close();
})();

function browser_() { return chromium.launch(); }
