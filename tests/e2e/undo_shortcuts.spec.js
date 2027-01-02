import { test, expect } from '@playwright/test';

test('undo and redo stay in the focused editor even after clearing it', async ({ page }) => {
  await page.goto('/');
  await page.evaluate(() => {
    window.historyCalls = [];
    window.performUndo = () => window.historyCalls.push('undo');
    window.performRedo = () => window.historyCalls.push('redo');
  });

  for (const tag of ['input', 'textarea', 'div']) {
    await page.evaluate(tag => {
      const editor = document.createElement(tag);
      if (tag === 'div') editor.contentEditable = 'true';
      editor.id = 'test-editor';
      document.body.append(editor);
      editor.focus();
    }, tag);
    const field = page.locator('#test-editor');
    await page.keyboard.type('sample');
    await page.keyboard.press('ControlOrMeta+a');
    await page.keyboard.press('Backspace');
    await expect(field).toBeEmpty();
    await page.keyboard.press('ControlOrMeta+z');
    if (tag === 'div') await expect(field).toHaveText('sample');
    else await expect(field).toHaveValue('sample');
    await page.keyboard.press('ControlOrMeta+Shift+z');
    await expect(field).toBeEmpty();
    await page.keyboard.press('Control+y');
    expect(await page.evaluate(() => window.historyCalls)).toEqual([]);
    await field.evaluate(el => el.remove());
  }

  await page.keyboard.press('ControlOrMeta+z');
  await page.keyboard.press('ControlOrMeta+Shift+z');
  await page.keyboard.press('Control+y');
  expect(await page.evaluate(() => window.historyCalls)).toEqual(['undo', 'redo', 'redo']);
});
