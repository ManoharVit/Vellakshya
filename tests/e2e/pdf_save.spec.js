import { expect, test } from "@playwright/test";
import { readFile } from "node:fs/promises";
import path from "node:path";

const source = path.resolve(__dirname, "../../test-data/sample-pdfs/sample.pdf");

async function exportPdf(page) {
  await page.goto("/");
  await page.locator('input[type="file"]').first().setInputFiles(source);
  await page.locator("#btnHeaderExport").click();
  await page.locator("#menuExportPdf").click();
}

test("saves the PDF through the picker with its original bytes", async ({ page }) => {
  await page.addInitScript(() => {
    window.showSaveFilePicker = async ({ suggestedName }) => ({
      name: suggestedName,
      createWritable: async () => ({
        async write(blob) {
          window.pdfBytes = Array.from(new Uint8Array(await blob.arrayBuffer()));
        },
        async close() {
          window.pdfSaved = true;
        },
      }),
    });
  });

  await exportPdf(page);
  await expect.poll(() => page.evaluate(() => window.pdfSaved)).toBe(true);
  const bytes = await page.evaluate(() => window.pdfBytes);
  expect(Buffer.from(bytes)).toEqual(await readFile(source));
});

test("canceling the picker does not start a browser download", async ({ page }) => {
  await page.addInitScript(() => {
    window.pdfDownloads = 0;
    const click = HTMLAnchorElement.prototype.click;
    HTMLAnchorElement.prototype.click = function () {
      if (this.download) window.pdfDownloads += 1;
      return click.call(this);
    };
    window.showSaveFilePicker = async () => {
      window.pdfPickerOpened = true;
      throw new DOMException("Canceled", "AbortError");
    };
  });

  await exportPdf(page);
  await expect.poll(() => page.evaluate(() => window.pdfPickerOpened)).toBe(true);
  expect(await page.evaluate(() => window.pdfDownloads)).toBe(0);
});

test("offers a fresh Save PDF click after an operation loses user activation", async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "userActivation", { configurable: true, value: { isActive: false } });
    window.showSaveFilePicker = async () => ({
      name: "result.pdf",
      createWritable: async () => ({
        async write() {},
        async close() {
          window.pdfSaved = true;
        },
      }),
    });
  });

  await exportPdf(page);
  const save = page.locator("#workspaceActions").getByRole("button", { name: "Save PDF" });
  await expect(save).toBeVisible();
  await page.evaluate(() => delete navigator.userActivation);
  await save.click();
  await expect.poll(() => page.evaluate(() => window.pdfSaved)).toBe(true);
});

test("downloads the PDF normally on browsers without the picker", async ({ page }) => {
  await page.addInitScript(() => {
    window.showSaveFilePicker = undefined;
  });

  const downloadPromise = page.waitForEvent("download");
  await exportPdf(page);
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toMatch(/\.pdf$/);
  expect(await readFile(await download.path())).toEqual(await readFile(source));
});
