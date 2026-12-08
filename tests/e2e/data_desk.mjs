// The Data screen in a real browser: correct a set-aside row, refuse a bad correction, dismiss a row, upload a file.
import { writeFileSync } from 'node:fs';
import { launch, newTab, q, signIn } from './lib.mjs';

const cfg = JSON.parse(process.argv[2]);
const browser = await launch();
let failed = 0;
const check = (name, ok, extra = '') => { console.log(`${ok ? 'ok ' : 'FAIL'} ${name} ${ok ? '' : extra}`); if (!ok) failed += 1; };
const text = "document.querySelector('#content').innerText";
try {
  const tab = await newTab(browser, '/', cfg);
  await signIn(tab, cfg.owner, cfg);
  await tab.eval("location.hash = '#/data'");
  await tab.waitFor(`${text}.includes('Waiting for a person')`, 'data screen');
  await tab.waitFor(`document.querySelectorAll('[data-q-fix]').length >= 2`, 'set-aside rows');
  check('the data screen lists datasets with their owners', await tab.eval(`${text}.includes('Order lines') && ${text}.includes('Your data')`));
  const row = cfg.rowQuantity, dismiss = cfg.rowDismiss;
  const setQty = (v) => tab.eval(`(() => { const el = document.querySelector('[data-q-field="${row}"][data-col="quantity"]'); el.value = ${q(v)}; })()`);
  await setQty('not a number');
  await tab.eval(`document.querySelector('[data-q-fix="${row}"]').click()`);
  await tab.waitFor(`${text}.includes('still fails a check') || document.body.innerText.includes('still fails a check')`, 'refusal of a bad correction');
  check('a bad correction is refused with the reason', true);
  await tab.waitFor(`document.querySelector('[data-q-field="${row}"][data-col="quantity"]')`, 'row still there');
  await setQty('2');
  await tab.eval(`document.querySelector('[data-q-fix="${row}"]').click()`);
  await tab.waitFor(`!document.querySelector('[data-q-fix="${row}"]')`, 'corrected row leaves the list');
  check('a good correction takes the row off the list', true);
  await tab.eval(`document.querySelector('#qReason${dismiss}').value = 'test order, ignore'`);
  await tab.eval(`document.querySelector('[data-q-dismiss="${dismiss}"]').click()`);
  await tab.waitFor(`!document.querySelector('[data-q-dismiss="${dismiss}"]')`, 'dismissed row leaves the list');
  check('dismissing with a reason takes the row off the list', true);
  const up = await tab.eval(`(async () => {
    const input = document.querySelector('input[data-upload-for="order_lines"]');
    const dt = new DataTransfer();
    dt.items.add(new File([${q(cfg.csv)}], 'new export.csv', { type: 'text/csv' }));
    input.files = dt.files;
    input.dispatchEvent(new Event('change', { bubbles: true }));
    return !!input;
  })()`);
  await tab.waitFor(`document.body.innerText.includes('received')`, 'upload confirmation');
  check('a file can be uploaded from the screen', up);
  if (cfg.shot) {
    const { data } = await tab.send('Page.captureScreenshot', { format: 'png' });
    writeFileSync(cfg.shot, Buffer.from(data, 'base64'));
  }
} catch (e) {
  console.log(`FAIL ${e.message}`);
  failed += 1;
} finally {
  await browser.close();
}
process.exit(failed ? 1 : 0);
