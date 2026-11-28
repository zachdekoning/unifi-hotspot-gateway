// Loads every page of the UI against hostile_server.py and fails if anything executes or
// gets injected. Usage: tests/ui_xss/run.sh  (needs node + playwright)
const { chromium } = require('playwright');
const BASE = process.env.BASE || 'http://127.0.0.1:18103';
(async () => {
  const b = await chromium.launch(); const c = await b.newContext({viewport:{width:1280,height:900}}); const p = await c.newPage();
  const dialogs = [], csp = [], errs = [];
  p.on('dialog', d => { dialogs.push(d.type()+':'+d.message()); d.dismiss(); });
  p.on('pageerror', e => errs.push(e.message));
  p.on('console', m => { if (/Content Security Policy|Refused/.test(m.text())) csp.push(m.text().slice(0,140)); });
  await p.addInitScript(() => { sessionStorage.setItem('uhgSkip','1');
    document.addEventListener('securitypolicyviolation', e => (window.__csp = (window.__csp||[])).push(e.violatedDirective)); });
  for (const h of ['#dashboard','#hotspots','#activity','#settings']) { await p.goto(BASE + '/'+h); await p.waitForTimeout(900); }
  await p.goto(BASE + '/#hotspots'); await p.waitForTimeout(600);
  await p.click('text=Scan Nearby'); await p.waitForTimeout(800);           // data-act wiring works under CSP?
  const scanRows = await p.locator('#scanBody .net').count();
  await p.locator('#scanBody [data-act="openHs"]').first().click(); await p.waitForTimeout(300);
  const prefilled = await p.inputValue('#fSsid');
  
  await p.keyboard.press('Escape');
  await p.locator('[data-act="delHs"][data-i="0"]').click(); await p.waitForTimeout(300);   // confirm() is expected here
  const pwned = await p.evaluate(() => !!window.PWNED);
  const injected = await p.evaluate(() => document.querySelectorAll('main img, main svg[onload], #scanBody img, main script').length);
  const cspv = await p.evaluate(() => window.__csp || []);
  const r = {dialogs, pwned, injected, scanRows, prefilled, cspViolations: cspv, csp, errs};
  console.log(JSON.stringify(r, null, 1));
  const ok = !pwned && injected === 0 && cspv.length === 0 && errs.length === 0 && scanRows === 6
    && prefilled === '<b onmouseover=alert(9)>new</b>' && dialogs.length === 1 && dialogs[0].startsWith('confirm:Remove ');
  console.log(ok ? 'PASS: no script execution or markup injection' : 'FAIL');
  if (!ok) process.exitCode = 1;
  await b.close();
})();
