import { test, expect } from '@playwright/test';

test('Custom Text never uploads the open PDF', async ({ page }) => {
  await page.goto('/');
  await page.waitForFunction(() => typeof state !== 'undefined');
  await page.evaluate(() => {
    state.currentPdfFile = new File(['%PDF-1.4'], 'sample.pdf', { type: 'application/pdf' });
    document.querySelector('[data-tool="translate"]').click();
  });

  const requests = [];
  await page.route(/\/api\/ai\/translate(\/file)?$/, async route => {
    requests.push(route.request());
    await route.fulfill({ json: { segments: [], changed_segments: 0, total_segments: 0, coverage_percent: 0 } });
  });

  const scope = page.locator('input[name="translateScope"][value="selection"]');
  await scope.locator('..').click();
  const run = page.locator('#btnRunTranslation');
  const text = page.locator('#translateCustomText');
  for (const blank of ['', '   \n ']) {
    await text.fill(blank);
    await run.press('Enter');
    await expect(run).toBeEnabled();
    await expect(page.locator('.app-error-summary')).toContainText('Enter custom text');
    expect(requests).toHaveLength(0);
  }

  await text.fill('  Annual report  ');
  await run.click();
  await expect(run).toBeEnabled();
  expect(requests).toHaveLength(1);
  expect(new URL(requests[0].url()).pathname).toBe('/api/ai/translate');
  expect(requests[0].postDataJSON()).toEqual({
    selected_text: 'Annual report',
    scope: 'selection',
    source_language: await page.locator('#translateSourceLang').inputValue(),
    target_language: await page.locator('#translateTargetLang').inputValue(),
    domain: await page.locator('#translateDomain').inputValue(),
    allow_external_ai: false,
  });
});
