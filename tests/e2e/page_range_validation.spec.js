import { test, expect } from '@playwright/test';

function buildMinimalMultiPagePdf(pageCount = 5) {
  const objects = [];
  const pageIds = [];
  // 1: Catalog, 2: Pages, 3..: Page objects
  for (let i = 0; i < pageCount; i += 1) {
    pageIds.push(3 + i);
  }
  objects.push(`1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n`);
  objects.push(
    `2 0 obj\n<< /Type /Pages /Kids [${pageIds.map((id) => `${id} 0 R`).join(' ')}] /Count ${pageCount} >>\nendobj\n`
  );
  for (const id of pageIds) {
    objects.push(
      `${id} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>\nendobj\n`
    );
  }

  let pdf = '%PDF-1.4\n';
  const offsets = [0];
  for (const obj of objects) {
    offsets.push(Buffer.byteLength(pdf, 'utf8'));
    pdf += obj;
  }
  const xrefStart = Buffer.byteLength(pdf, 'utf8');
  pdf += `xref\n0 ${objects.length + 1}\n`;
  pdf += '0000000000 65535 f \n';
  for (let i = 1; i <= objects.length; i += 1) {
    pdf += `${String(offsets[i]).padStart(10, '0')} 00000 n \n`;
  }
  pdf += `trailer\n<< /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${xrefStart}\n%%EOF\n`;
  return Buffer.from(pdf, 'utf8');
}

const FIVE_PAGE_PDF = {
  name: 'five-pages.pdf',
  mimeType: 'application/pdf',
  buffer: buildMinimalMultiPagePdf(5),
};

test.describe('Page range validation for Delete and Extract tools', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/');
    await page.waitForLoadState('networkidle');
  });

  test('Delete Pages rejects malformed ranges with a readable error instead of throwing', async ({ page }) => {
    const pageErrors = [];
    page.on('pageerror', (err) => pageErrors.push(err.message));

    await page.click('.nav-item[data-tool="delete-pages"]');
    await page.locator("#delUploadArea input[type='file']").setInputFiles(FIVE_PAGE_PDF);
    await expect(page.locator('#thumbStripCount')).toHaveText('5', { timeout: 10000 });
    await expect(page.locator('#delPages')).toBeEnabled({ timeout: 5000 });

    for (const badInput of ['1--3', '1--3,5']) {
      await page.fill('#delPages', badInput);
      await page.click('#btnRunDelete');
      const toast = page.locator('#appToastContainer .app-toast.toast-error').last();
      await expect(toast).toBeVisible({ timeout: 3000 });
      await expect(toast).toContainText('Invalid page range');
      await expect(toast).not.toContainText('is not iterable');
    }

    expect(pageErrors).toEqual([]);
  });

  test('Extract Pages rejects malformed ranges with a readable error instead of throwing', async ({ page }) => {
    const pageErrors = [];
    page.on('pageerror', (err) => pageErrors.push(err.message));

    await page.click('.nav-item[data-tool="extract-pages"]');
    await page.locator("#extractUploadArea input[type='file']").setInputFiles(FIVE_PAGE_PDF);
    await expect(page.locator('#thumbStripCount')).toHaveText('5', { timeout: 10000 });
    await expect(page.locator('#extractPages')).toBeVisible({ timeout: 5000 });

    for (const badInput of ['1--3', '1--3,5']) {
      await page.fill('#extractPages', badInput);
      await page.click('#btnRunExtract');
      const summary = page.locator('.app-error-summary');
      await expect(summary).toBeVisible({ timeout: 3000 });
      await expect(summary).toContainText('Invalid page range');
      await expect(summary).not.toContainText("reading 'map'");
    }

    expect(pageErrors).toEqual([]);
  });
});
