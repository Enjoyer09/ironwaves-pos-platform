import { test, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { build } from 'esbuild';
import { chromium } from 'playwright';
import { createServer } from 'node:http';
import { readFile, mkdir } from 'node:fs/promises';

let browser, page, server;
before(async () => {
  await mkdir('tests/.build', { recursive: true });
  await build({ entryPoints: ['src/lib/z_report_print.ts'], bundle: true, format: 'esm', platform: 'browser',
    outfile: 'tests/.build/z_report_print.mjs', logLevel: 'silent' });
  const module = await readFile('tests/.build/z_report_print.mjs');
  server = createServer((req, res) => {
    res.setHeader('Content-Type', req.url === '/module.mjs' ? 'application/javascript' : 'text/html');
    res.end(req.url === '/module.mjs' ? module : '<!doctype html><title>Isolated Z print test</title>');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  browser = await chromium.launch({ channel: 'chrome', headless: true });
  page = await browser.newPage();
  await page.route('**/*', route => new URL(route.request().url()).hostname === '127.0.0.1' ? route.continue() : route.abort());
  await page.goto(`http://127.0.0.1:${server.address().port}`);
});
after(async () => { await browser?.close(); await new Promise(resolve => server?.close(resolve)); });

const html = `<html><head><style>BODY{display:block}</style></head><body>
<div class="bold">Gyross Restaurant</div><div>Z-Hesabat</div><hr>
<div class="line"><span>Ümumi Satış</span><span>430.30 ₼</span></div>
<div class="line"><span>Faktiki bağlanış</span><span>48605.55 ₼</span></div>
<div class="section-title">Məhsul Satışları</div>
<div class="line"><span>Çox uzun məhsul adı ilə Gyros <span>(2x)</span></span><span>123456789.99 ₼</span></div>
<table><tr><td>Kassir</td><td>-12.00 ₼</td></tr></table>
<div hidden>DO_NOT_PRINT</div><script>DO_NOT_RUN</script></body></html>`;

for (const width of ['58mm', '80mm']) test(`Z report RAW preserves amounts, nested labels and long lines at ${width}`, async () => {
  const raw = await page.evaluate(async ({ html, width }) => (await import('/module.mjs')).buildZReportEscPos(html, width), { html, width });
  assert.ok(raw.startsWith('\x1b@'));
  assert.ok(raw.endsWith('\x1bd\x05\x1dV\x01'));
  for (const text of ['Gyross Restaurant', 'Z-Hesabat', 'Umumi Satis', '430.30 AZN', '48605.55 AZN', '123456789.99 AZN', '-12.00 AZN', '(2x)']) assert.ok(raw.includes(text), text);
  assert.doesNotMatch(raw, /BODY|DO_NOT|<span|₼/);
  const text = raw.slice('\x1b@\x1bt\x00\x1b!\x00\x1ba\x00'.length, -'\n\x1bd\x05\x1dV\x01'.length);
  assert.ok(text.split('\n').every(line => line.length <= (width === '58mm' ? 32 : 48)));
});
test('Cyrillic and empty reports keep the Unicode HTML path', async () => {
  const results = await page.evaluate(async () => { const m = await import('/module.mjs'); return [m.buildZReportEscPos('<body>Отчёт</body>'), m.buildZReportEscPos('<body><script>1</script></body>')]; });
  assert.deepEqual(results, [undefined, undefined]);
});
test('actual print request uses RAW once and observes the same queued job until submitted', async () => {
  const output = await page.evaluate(async html => {
    const calls = []; let reads = 0;
    window.fetch = async (url, init = {}) => {
      calls.push({ url: String(url), method: init.method || 'GET', body: init.body ? JSON.parse(init.body) : null });
      const jobId = calls.find(c => c.body)?.body.job_id;
      if (String(url).endsWith('/health')) return new Response(JSON.stringify({ capabilities: { print_jobs: true } }));
      const status = init.method === 'POST' ? 'queued' : (++reads === 1 ? 'processing' : 'submitted');
      return new Response(JSON.stringify({ job: { job_id: jobId, status } }), { status: init.method === 'POST' ? 202 : 200 });
    };
    const result = await (await import('/module.mjs')).printZReportReceipt(html, { printerName: 'Synthetic POS', paperWidth: '58mm', useQz: false });
    return { result, calls };
  }, html);
  assert.equal(output.result.success, true); assert.equal(output.result.pending, false);
  const posts = output.calls.filter(c => c.method === 'POST'); assert.equal(posts.length, 1);
  assert.ok(posts[0].url.endsWith('/print-raw')); assert.equal(posts[0].body.printer_name, 'Synthetic POS');
  assert.ok(posts[0].body.raw.includes('48605.55 AZN'));
  assert.equal(output.calls.filter(c => c.url.includes('/jobs/')).length, 2);
});
test('failed and unobservable accepted jobs never report a confirmed print or submit twice', async () => {
  for (const status of ['unknown', 'queued', 'wrong-id', 'network']) {
    const result = await page.evaluate(async status => {
      let calls = 0;
      window.fetch = async () => {
        calls++;
        if (status === 'network') throw new Error('offline');
        return new Response(JSON.stringify({ job: { job_id: status === 'wrong-id' ? 'other' : 'synthetic-job-1234', status } }));
      };
      const result = await (await import('/module.mjs')).waitForZReportPrintJob({ method: 'agent', success: true, pending: true, jobId: 'synthetic-job-1234' }, 20);
      return { result, calls };
    }, status);
    if (status === 'unknown') { assert.equal(result.result.success, false); assert.match(result.result.error, /göndərilə bilmədi/); }
    else assert.equal(result.result.pending, true);
    assert.ok(result.calls > 0);
  }
});
