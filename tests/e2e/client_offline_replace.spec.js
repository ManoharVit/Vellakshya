import { test, expect } from '@playwright/test';
import path from 'path';
import { execFileSync } from 'child_process';
import { existsSync } from 'fs';

const SAMPLE_PDF_PATH = path.resolve(__dirname, '../../test-data/sample-pdfs/sample.pdf');
const CV_PDF_PATH = path.resolve(__dirname, '../../test-data/sample-pdfs/cv_test.pdf');
const ROOT = path.resolve(__dirname, '../..');
const LOCAL_PYTHON = path.join(ROOT, '.venv/bin/python');
const PYTHON = existsSync(LOCAL_PYTHON) ? LOCAL_PYTHON : 'python3';

test('keeps metric-compatible font substitution explicit and off by default', async ({ page }) => {
  await page.goto('/');
  await page.locator('[data-tool="replace-text"]').click();
  const fallback = page.locator('#repAllowMetricFallback');
  await expect(fallback).toBeVisible();
  await expect(fallback).not.toBeChecked();
  await expect(page.getByText('Allow metric-compatible font when exact font is unavailable')).toBeVisible();
});

for (const [file, search, replacement] of [[SAMPLE_PDF_PATH, 'Sample', 'ReplacedWord'], [CV_PDF_PATH, 'Giri', 'Manohar']]) {
  test(`keeps the original document when font-preserving replacement is offline: ${search}`, async ({ page }) => {
    await page.route('**/api/edit/replace-text', (route) => route.abort('failed'));
    await page.goto('/');
    await page.waitForLoadState('networkidle');
    await page.locator('input[type="file"]').first().setInputFiles(file);
    await page.locator('#btnToggleWordFind').click();
    await page.locator('#wfbSearchInput').fill(search);
    await expect(page.locator('#wfbMatchBadge')).toContainText('1 of 1');
    await page.locator('#wfbReplaceInput').fill(replacement);
    await page.locator('#wfbBtnReplace').click();
    await expect(page.getByText(/Keeping the original PDF font requires the server/).first()).toBeVisible({ timeout: 10000 });
    await expect(page.locator('#previewDocName')).not.toHaveAttribute('title', /edit saved/i);
    await expect(page.locator('#wfbMatchBadge')).not.toHaveClass(/not-found/);
  });
}

test('preserves the embedded original font through the replacement UI', async ({ page }) => {
  const source = Buffer.from(execFileSync(PYTHON, ['-c', "import runpy,base64; fixture=runpy.run_path('tests/test_pdf_font_preservation.py'); print(base64.b64encode(fixture['make_pdf']()).decode())"], { cwd: ROOT }).toString().trim(), 'base64');
  await page.goto('/');
  await page.waitForLoadState('networkidle');
  await page.locator('input[type="file"]').first().setInputFiles({ name: 'font-preservation.pdf', mimeType: 'application/pdf', buffer: source });
  await page.locator('#btnToggleWordFind').click();
  await page.locator('#wfbSearchInput').fill('TARGET');
  await expect(page.locator('#wfbMatchBadge')).toContainText('1 of 1');
  await page.locator('#wfbReplaceInput').fill('UPDATE');
  const responsePromise = page.waitForResponse((response) => response.url().includes('/api/edit/replace-text') && response.request().method() === 'POST');
  await page.locator('#wfbBtnReplace').click();
  const response = await responsePromise;
  expect(response.status()).toBe(200);
  await expect(page.locator('#previewDocName')).toHaveAttribute('title', /1 edit saved/i);
  const encoded = await page.evaluate(async () => {
    const bytes = new Uint8Array(await state.currentPdfFile.arrayBuffer());
    let binary = '';
    for (const byte of bytes) binary += String.fromCharCode(byte);
    return btoa(binary);
  });
  const output = Buffer.from(encoded, 'base64');
  expect(output.length).toBeGreaterThan(100);
  const script = "import sys,base64,io,pymupdf; from fontTools.ttLib import TTFont; d=pymupdf.open(stream=base64.b64decode(sys.argv[1]),filetype='pdf'); assert 'UPDATE' in d[0].get_text(); assert 'TARGET' not in d[0].get_text(); r=next(r for r in d[0].get_fonts() if r[4].startswith('VellaOriginal')); f=TTFont(io.BytesIO(d.extract_font(r[0])[3])); print(f['name'].getDebugName(6))";
  const fontName = execFileSync(PYTHON, ['-c', script, output.toString('base64')], { cwd: ROOT }).toString().trim();
  expect(fontName).toBe('VellaFontFixture-Regular');
  await expect(page.locator('#previewDocName')).toHaveAttribute('title', /1 edit saved/i);
});
