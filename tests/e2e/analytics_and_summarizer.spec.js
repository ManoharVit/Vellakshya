const { test, expect } = require('@playwright/test');
const fs = require('fs');

const artifactDir = '/Users/girimanoharv/.gemini/antigravity/brain/0e08655c-3da7-43d3-a0d8-178d85741da0';

test.describe('Milestone 1: Analytics & Summarizer E2E', () => {
  test('should open Document Analytics in Light Theme, analyze custom text and render statistical cards', async ({ page }) => {
    await page.goto('/');
    await page.waitForLoadState('networkidle');

    // Ensure Light theme is active
    const html = page.locator('html');
    const currentTheme = await html.getAttribute('data-theme');
    if (currentTheme !== 'light') {
      await page.click('#btnThemeToggle');
      await expect(html).toHaveAttribute('data-theme', 'light');
    }

    // Click Document Analytics nav item
    const analyticsNav = page.locator('.nav-item[data-tool="analytics"]');
    await expect(analyticsNav).toBeVisible();
    await analyticsNav.click();

    // Verify tool title
    await expect(page.locator('#currentToolTitle')).toContainText('Document Analytics');

    // Enter custom text for analysis
    const sampleText = `
      The board of directors approved the enterprise cybersecurity initiative on 2026-03-15.
      All engineering departments decided to adopt local-first encryption protocols to protect sensitive records.
      The security operations team shall implement multi-factor authentication across all gateways by 2026-06-30.
      Failure to enforce these controls introduces severe regulatory liability and legal penalties under GDPR.
    `;
    await page.fill('#analyticsCustomText', sampleText);

    // Click Compute Document Profile button
    await page.click('#btnRunAnalytics');

    // Wait for results container
    const results = page.locator('#analyticsResultsContainer');
    await expect(results).toBeVisible();
    await expect(results).toContainText('Statistical Overview');
    await expect(results).toContainText('Readability Score');
    await expect(results).toContainText('Top Filtered Keywords');

    // Take screenshot of analytics panel in light mode if local artifact directory exists
    if (fs.existsSync(artifactDir)) {
      await page.screenshot({
        path: `${artifactDir}/analytics_tool_light_e2e.png`,
        fullPage: false,
      });
    }
  });

  test('generates a PDF-only cited report for a selected page', async ({ page }) => {
    await page.goto('/');
    await page.waitForLoadState('networkidle');

    // Ensure Light theme is active
    const html = page.locator('html');
    const currentTheme = await html.getAttribute('data-theme');
    if (currentTheme !== 'light') {
      await page.click('#btnThemeToggle');
      await expect(html).toHaveAttribute('data-theme', 'light');
    }

    // Load sample report PDF
    const btnSampleReport = page.locator('#btnSampleReport');
    if (await btnSampleReport.isVisible()) {
      await btnSampleReport.click();
      await page.waitForTimeout(600);
    }

    // Click Extractive Summary nav item.
    const summarizerNav = page.locator('.nav-item[data-tool="summarizer"]');
    await expect(summarizerNav).toBeVisible();
    await summarizerNav.click();

    // Verify tool title
    await expect(page.locator('#currentToolTitle')).toContainText('Extractive Summary');

    // Verify controls
    await expect(page.locator('#sumLength')).toBeVisible();
    await expect(page.locator('#sumAllowCloudAi')).toHaveCount(0);
    await page.selectOption('#sumLength', 'detailed');
    await page.locator('#sumScope').fill('3');

    // Generate the extractive evidence report.
    await page.click('#btnRunSummarizer');

    // Wait for results
    const results = page.locator('#summarizerResultsContainer');
    await expect(results).toBeVisible();
    await expect(results).toContainText('Document evidence report', { timeout: 15000 });
    await expect(results).toContainText('Reviewed 1 of 3 pages');
    await expect(results.getByRole('button', { name: 'Page 3' }).first()).toBeVisible();
    await expect(results.getByRole('button', { name: 'Page 1' })).toHaveCount(0);
    const downloadEvent = page.waitForEvent('download');
    await results.getByRole('button', { name: 'Download report' }).click();
    const download = await downloadEvent;
    expect(download.suggestedFilename()).toBe('document-evidence-report.txt');
    expect(fs.readFileSync(await download.path(), 'utf8')).toContain('Page 3');

    await results.scrollIntoViewIfNeeded();

    // Take screenshot of summarizer results in light mode if local artifact directory exists
    if (fs.existsSync(artifactDir)) {
      await page.screenshot({
        path: `${artifactDir}/summarizer_results_light_e2e.png`,
        fullPage: false,
      });
    }
  });
});
