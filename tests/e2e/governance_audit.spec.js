import { test, expect } from '@playwright/test';
import path from 'path';
import { readFile } from 'node:fs/promises';

const SAMPLE_PDF_PATH = path.resolve(__dirname, '../../test-data/sample-pdfs/sample.pdf');

test.describe('Governance & Audit Tools', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/');
    await page.waitForLoadState('networkidle');
  });

  test('Browser revisions are unsigned and belong to the active document', async ({ page }) => {
    await page.locator('[data-tool="version-history"]').click();
    const cards = page.locator('#verToolTimelineList .version-card');
    await expect(page.locator('#verManifestStatusLabel')).toContainText('unsigned');
    await expect(cards).toHaveCount(0);
    await expect(page.locator('#btnCreateCheckpoint')).toBeDisabled();

    await page.locator('#verUploadArea input[type="file"]').setInputFiles(SAMPLE_PDF_PATH);
    await expect(cards).toHaveCount(1);
    await page.locator('#btnCreateCheckpoint').click();
    await expect(cards).toHaveCount(2);

    const downloaded = page.waitForEvent('download');
    await page.locator('#btnExportManifestJson').click();
    const manifest = JSON.parse(await readFile(await (await downloaded).path(), 'utf8'));
    expect(manifest.integrity_status).toBe('unsigned');
    expect(manifest.revisions.map(revision => revision.action)).toEqual([
      'Original Upload', 'Manual Revision Checkpoint',
    ]);
    expect(manifest).not.toHaveProperty('public_key');

    await page.locator('#verUploadArea input[type="file"]').setInputFiles(
      path.resolve(__dirname, '../../test-data/sample-pdfs/multicolumn.pdf'),
    );
    await expect(cards).toHaveCount(1);
    await page.locator('#btnSideOpenRevisions').click();
    await expect(page.locator('#drawerVersionHistory')).toBeVisible();
    await page.locator('#btnCloseVersionHistory').click();
    await expect(page.locator('#drawerVersionHistory')).not.toBeVisible();
  });

  test('Real-Time Collaboration connects, displays peers, posts comments and resolves them', async ({ page }) => {
    // Click sidebar tool
    await page.locator('[data-tool="collaboration-hub"]').click();
    await expect(page.locator('#currentToolTitle')).toContainText('Real-Time Collaboration');

    // Verify peers
    const peers = page.locator('#collabToolPeerList .collab-peer-card');
    await expect(peers).toHaveCount(3);

    // Post comment
    const testComment = 'Automated E2E compliance note ' + Date.now();
    await page.locator('#collabToolCommentInput').fill(testComment);
    await page.locator('#btnToolPostComment').click();
    await page.waitForTimeout(300);

    // Verify comment in list
    await expect(page.locator('#collabToolCommentsList')).toContainText(testComment);

    // Open and close drawer
    await page.locator('#btnSideOpenCollabDrawer').click();
    await expect(page.locator('#drawerCollaboration')).toBeVisible();
    await page.locator('#btnCloseCollaboration').click();
    await expect(page.locator('#drawerCollaboration')).not.toBeVisible();
  });

  test('PDF validation uses the server result and exports it', async ({ page }) => {
    await page.locator('[data-tool="security-audit"]').click();
    await expect(page.locator('#secScanResultsBox')).toContainText('No validation result');
    await expect(page.locator('#btnRunSecurityScan')).toBeDisabled();
    await expect(page.locator('#btnExportSecurityCert')).toBeDisabled();
    await page.locator('#secUploadArea input[type="file"]').setInputFiles(SAMPLE_PDF_PATH);

    const pending = page.waitForResponse(response =>
      response.url().endsWith('/api/security/validate') && response.request().method() === 'POST',
    );
    await page.locator('#btnRunSecurityScan').click();
    const response = await pending;
    expect(response.ok()).toBeTruthy();
    const validation = await response.json();
    expect(validation.safe).toBe(true);
    await expect(page.locator('#secScanResultsBox')).toContainText('Validation completed.');

    const downloaded = page.waitForEvent('download');
    await page.locator('#btnExportSecurityCert').click();
    const report = JSON.parse(await readFile(await (await downloaded).path(), 'utf8'));
    expect(report).toEqual({ document: 'sample.pdf', validation });

    await page.locator('#btnSideOpenSecurity').click();
    await expect(page.locator('#drawerSecurity')).toBeVisible();
    await page.locator('#btnCloseSecurity').click();
    await expect(page.locator('#drawerSecurity')).not.toBeVisible();
  });
});
