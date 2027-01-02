import { test, expect } from '@playwright/test';
import { PDFDocument } from '@cantoo/pdf-lib';

async function fixture(name) {
  const pdf = await PDFDocument.create();
  pdf.addPage([200, 200]);
  return { name, mimeType: 'application/pdf', buffer: Buffer.from(await pdf.save()) };
}

async function openForms(page) {
  // Isolate synthetic fixture requests; never use a real workspace or external service.
  await page.route('**/*', route => new URL(route.request().url()).hostname === '127.0.0.1' || new URL(route.request().url()).hostname === 'localhost' ? route.continue() : route.abort());
  await page.addInitScript(() => { window.showSaveFilePicker = undefined; });
  await page.route('**/api/**', route => route.fulfill({ status: 503, body: 'Offline fixture' }));
  await page.goto('/');
  await page.locator('[data-tool="forms"]').click();
  await expect(page.locator('#formUploadArea input[type=file]')).toHaveCount(1);
}

test('only the current document owns fields and save/export controls', async ({ page }) => {
  await openForms(page);
  let releaseA;
  const waitA = new Promise(resolve => { releaseA = resolve; });
  let requestA;
  const startedA = new Promise(resolve => { requestA = resolve; });
  let requestB;
  const startedB = new Promise(resolve => { requestB = resolve; });
  let releaseB;
  const waitB = new Promise(resolve => { releaseB = resolve; });
  await page.route('**/api/forms/fields', async route => {
    const body = route.request().postData();
    const isA = body.includes('filename="A.pdf"');
    if (isA) { requestA(); await waitA; }
    else { requestB(); await waitB; }
    await route.fulfill({ json: { fields: [{ name: isA ? 'Field A' : 'Field B', type: 'Text', value: '' }] } });
  });
  const input = page.locator('#formUploadArea input[type=file]');
  const save = page.locator('#btnFillForm');
  const exportJson = page.locator('#btnExportJson');
  await input.setInputFiles(await fixture('A.pdf'));
  await startedA;
  await input.setInputFiles(await fixture('B.pdf'));
  await startedB;
  await expect(save).toBeDisabled();
  await expect(exportJson).toBeDisabled();
  releaseB();
  await expect(page.locator('.form-field-input')).toHaveAttribute('data-name', 'Field B');
  await expect(save).toBeEnabled();
  await expect(exportJson).toBeEnabled();
  const stale = page.waitForResponse(response => response.url().endsWith('/api/forms/fields') && response.request().postData().includes('filename="A.pdf"'));
  releaseA();
  await stale;
  // Wait until response processing has had an opportunity to update the page.
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await expect(page.locator('.form-field-input')).toHaveCount(1);
  await expect(page.locator('.form-field-input')).toHaveAttribute('data-name', 'Field B');
  const exported = page.waitForEvent('download');
  await exportJson.click();
  expect((await exported).suggestedFilename()).toBe('B_form_data.json');
  let submitted;
  const output = await fixture('filled.pdf');
  await page.route('**/api/forms/fill', route => {
    submitted = route.request().postData();
    return route.fulfill({ contentType: 'application/pdf', body: output.buffer });
  });
  await page.locator('.form-field-input').fill('B value');
  const saved = page.waitForEvent('download');
  await save.click();
  expect((await saved).suggestedFilename()).toBe('B_filled.pdf');
  await expect.poll(() => submitted).toContain('filename="B.pdf"');
  expect(submitted).toContain('Field B');
  expect(submitted).not.toContain('Field A');
});

test('failed and empty field requests stay disabled until valid data arrives', async ({ page }) => {
  await openForms(page);
  await page.route('**/api/forms/fields', route => {
    const body = route.request().postData();
    if (body.includes('filename="failure.pdf"')) return route.fulfill({ status: 500, json: { detail: 'fixture failure' } });
    return route.fulfill({ json: { fields: body.includes('filename="empty.pdf"') ? [] : [{ name: 'Valid', type: 'Text', value: '' }] } });
  });
  const input = page.locator('#formUploadArea input[type=file]');
  const save = page.locator('#btnFillForm');
  const exportJson = page.locator('#btnExportJson');
  await input.setInputFiles(await fixture('failure.pdf'));
  await expect(page.locator('#fieldsList')).toContainText(/could not load/i);
  await expect(save).toBeDisabled();
  await expect(exportJson).toBeDisabled();
  await input.setInputFiles(await fixture('empty.pdf'));
  await expect(page.locator('#fieldsList')).toContainText('No AcroForm');
  await expect(save).toBeDisabled();
  await expect(exportJson).toBeDisabled();
  await input.setInputFiles(await fixture('valid.pdf'));
  await expect(page.locator('.form-field-input')).toHaveAttribute('data-name', 'Valid');
  await expect(save).toBeEnabled();
  await expect(exportJson).toBeEnabled();
});


test('loading another document through the workspace also clears old fields', async ({ page }) => {
  await openForms(page);
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  let started;
  const request = new Promise(resolve => { started = resolve; });
  await page.route('**/api/forms/fields', async route => {
    const isB = route.request().postData().includes('filename="B.pdf"');
    if (isB) { started(); await pending; }
    await route.fulfill({ json: { fields: [{ name: isB ? 'Field B' : 'Field A', type: 'Text', value: '' }] } });
  });
  await page.locator('#formUploadArea input[type=file]').setInputFiles(await fixture('A.pdf'));
  await expect(page.locator('.form-field-input')).toHaveAttribute('data-name', 'Field A');
  await page.locator('#centerEmptyFileInput').setInputFiles(await fixture('B.pdf'));
  await request;
  await expect(page.locator('.form-field-input')).toHaveCount(0);
  await expect(page.locator('#btnFillForm')).toBeDisabled();
  await expect(page.locator('#btnExportJson')).toBeDisabled();
  release();
  await expect(page.locator('.form-field-input')).toHaveAttribute('data-name', 'Field B');
  await expect(page.locator('#btnFillForm')).toBeEnabled();
});
