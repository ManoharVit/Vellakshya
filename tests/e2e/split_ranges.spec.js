import { test, expect } from '@playwright/test';
import { PDFDocument } from '@cantoo/pdf-lib';
import { readFile } from 'node:fs/promises';

test.beforeEach(async ({ page }) => {
  const pdf = await PDFDocument.create();
  for (const label of 'ABC') pdf.addPage().drawText(label);
  await page.addInitScript(() => { window.showSaveFilePicker = undefined; });
  await page.route('**/api/ai/**', route => route.abort());
  await page.goto('/');
  await page.locator('[data-tool="split-pdf"]').click();
  await page.locator('#splitUploadArea input[type=file]').setInputFiles({
    name: 'three.pdf', mimeType: 'application/pdf', buffer: Buffer.from(await pdf.save()),
  });
  await expect(page.locator('#splitUploadArea .active-card-filename')).toHaveText('three.pdf');
});

async function runSplit(page, ranges) {
  await page.locator('#splitRanges').fill(ranges);
  await page.locator('#btnRunSplit').click();
}

test('offline split rejects invalid groups without downloading or advancing', async ({ page }) => {
  await page.route('**/api/organize/split', route => route.abort());
  const downloads = [];
  page.on('download', download => downloads.push(download));
  for (const [ranges, group, token] of [
    ['1-2,9', 2, '9'],
    ['3-1', 1, '3-1'],
    ['1,2-3-4', 2, '2-3-4'],
    ['1-4', 1, '1-4'],
    ['1,,3', 2, 'empty'],
    ['', 1, 'empty'],
  ]) {
    await runSplit(page, ranges);
    const alert = page.locator('.app-error-summary');
    await expect(alert).toContainText(`group ${group} ("${token}")`);
    await expect(alert).toBeFocused();
    await expect(page.locator('.workflow-step[aria-current=step]')).toContainText('Set Ranges');
  }
  expect(downloads).toHaveLength(0);

  const [download] = await Promise.all([page.waitForEvent('download'), runSplit(page, '2 - 3')]);
  const result = await PDFDocument.load(await readFile(await download.path()));
  expect(result.getPageCount()).toBe(2);
  await expect(page.locator('.app-error-summary')).toHaveCount(0);
});

test('a valid multi-group split downloads the server ZIP', async ({ page }) => {
  const [download] = await Promise.all([page.waitForEvent('download'), runSplit(page, '1-2,3')]);
  expect(download.suggestedFilename()).toBe('three_split_pages.zip');
  expect(await download.failure()).toBeNull();
  await expect(page.locator('.workflow-step[aria-current=step]')).toContainText('Download Split');
});

test('a rejected API split never falls back to a local download', async ({ page }) => {
  const downloads = [];
  page.on('download', download => downloads.push(download));
  await page.route('**/api/organize/split', route => route.fulfill({
    status: 400, json: { detail: 'Server rejected group 2' },
  }));
  await runSplit(page, '1-2,3');
  await expect(page.locator('.app-error-summary')).toContainText('Server rejected group 2');
  await expect(page.locator('.workflow-step[aria-current=step]')).toContainText('Set Ranges');
  expect(downloads).toHaveLength(0);
});
