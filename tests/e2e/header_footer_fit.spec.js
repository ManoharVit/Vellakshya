import { test, expect } from '@playwright/test';
import { PDFDocument, degrees } from '@cantoo/pdf-lib';

const WIDE = 'W'.repeat(100);
// Width and height as displayed, rotation, and whether the page has a crop box.
const PAGES = [
  [612, 792, 0],
  [792, 612, 0],
  [1191, 842, 0],
  [420, 595, 0],
  [792, 612, 90],
  [612, 792, 180],
  [612, 792, 270],
  [500, 400, 0, true],
  [500, 400, 90, true],
];
const LARGE_PAGES = [[792, 612, 0], [1191, 842, 0], [792, 612, 90]];
const TOO_LONG =
  'The header is too long to stay readable on page 2. Only the first 60 of its 100 characters fit. Shorten it and try again.';

async function openTool(page, pages) {
  const pdf = await PDFDocument.create();
  for (const [shownWidth, shownHeight, rotation, cropped] of pages) {
    const [width, height] = rotation % 180 ? [shownHeight, shownWidth] : [shownWidth, shownHeight];
    const pad = cropped ? 60 : 0;
    const added = pdf.addPage([width + 2 * pad, height + 2 * pad]);
    if (cropped) added.setCropBox(pad, pad, width, height);
    added.setRotation(degrees(rotation));
  }
  await page.goto('/');
  await page.locator('[data-tool="header-footer"]').click();
  await page.locator('#hfUploadArea input[type=file]').setInputFiles({
    name: 'mixed.pdf',
    mimeType: 'application/pdf',
    buffer: Buffer.from(await pdf.save()),
  });
  await expect(page.locator('#hfUploadArea .active-card-filename')).toHaveText('mixed.pdf');
}

async function apply(page, header, footer) {
  await page.locator('#hfHeader').fill(header);
  await page.locator('#hfFooter').fill(footer);
  await page.locator('#btnRunHf').click();
}

// The first API request after a server start can be slow.
function expectApplied(page) {
  return expect(page.getByText(/Header & footer applied/).first()).toBeVisible({ timeout: 15000 });
}

// Reopens the active document with pdf.js and returns each line as displayed.
function displayedLines(page) {
  return page.evaluate(async () => {
    const doc = await pdfjsLib.getDocument({ data: await state.currentPdfFile.arrayBuffer() }).promise;
    const result = [];
    for (let number = 1; number <= doc.numPages; number += 1) {
      const pdfPage = await doc.getPage(number);
      const view = pdfPage.getViewport({ scale: 1 });
      const { items } = await pdfPage.getTextContent();
      result.push({
        width: view.width,
        height: view.height,
        lines: items.filter((item) => item.str.trim()).map((item) => {
          const [a, b, c, d, e, f] = pdfjsLib.Util.transform(view.transform, item.transform);
          return { text: item.str, size: Math.hypot(c, d), x0: e, x1: e + item.width * (a / Math.hypot(a, b)), y: f, tilt: b };
        }),
      });
    }
    return result;
  });
}

for (const engine of ['API', 'browser']) {
  test.describe(`${engine} engine`, () => {
    test.beforeEach(async ({ page }) => {
      if (engine === 'browser') await page.route('**/api/edit/header-footer', (route) => route.abort('failed'));
    });

    for (const [name, pages, text] of [
      ['short', PAGES, 'Draft'],
      ['long', PAGES, 'Quarterly report for the whole department, 2027'],
      ['100 W', LARGE_PAGES, WIDE],
    ]) {
      test(`shows the complete ${name} header and footer on mixed page sizes`, async ({ page }) => {
        await openTool(page, pages);
        const footer = `${text.slice(0, -1)}.`;
        await apply(page, text, footer);
        await expectApplied(page);

        const result = await displayedLines(page);
        expect(result.map(({ width, height }) => [width, height])).toEqual(pages.map(([width, height]) => [width, height]));
        for (const { width, height, lines } of result) {
          expect(lines.map((line) => line.text).sort()).toEqual([text, footer].sort());
          for (const line of lines) {
            expect(line.size).toBeGreaterThanOrEqual(6);
            expect(line.size).toBeLessThanOrEqual(10);
            expect(line.tilt).toBeCloseTo(0);
            expect(line.x0).toBeGreaterThanOrEqual(39.9);
            expect(line.x1).toBeLessThanOrEqual(width - 39.9);
            if (line.text === text) expect(line.y).toBeLessThan(40);
            else expect(line.y).toBeGreaterThan(height - 40);
          }
        }
      });
    }

    test('warns and keeps the document when the text cannot stay readable', async ({ page }) => {
      await openTool(page, [[612, 792, 0], [420, 595, 0]]);
      const before = await page.evaluateHandle(() => state.currentPdfFile);
      await apply(page, WIDE, 'Footer');
      await expect(page.getByRole('alert').filter({ hasText: TOO_LONG })).toBeVisible({ timeout: 15000 });
      expect(await page.evaluate((file) => file === state.currentPdfFile, before)).toBe(true);
      await expect(page.getByText(/Header & footer applied/)).toHaveCount(0);

      // The advice in the warning works.
      await apply(page, WIDE.slice(0, 60), 'Footer');
      await expectApplied(page);
      await expect(page.locator('.app-error-summary')).toHaveCount(0);
    });
  });
}
