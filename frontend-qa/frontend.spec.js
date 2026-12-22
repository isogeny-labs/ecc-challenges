import { test, expect } from '@playwright/test';
import axe from 'axe-core';

const port = process.env.GITHUB_RUN_ID ? 12000 + Number(process.env.GITHUB_RUN_ID) % 30000 : 8765;
const origin = `http://127.0.0.1:${port}`;
const tag = 'https://www.googletagmanager.com/gtm.js?id=GTM-KTWXXVPF';
const paths = ['/', '/status', '/leaderboard', '/pollard-rho', '/docs', '/docs/contributing', '/help', '/challenges/eccp-131', '/results/ecc2k-95'];

test.beforeEach(async ({page, context}) => {
  const unexpected = [], tags = [];
  page.on('pageerror', error => unexpected.push(error.message));
  page.on('response', response => {
    if (response.status() >= 400 && !response.url().includes('/v1/')) unexpected.push(`${response.status()} ${response.url()}`);
  });
  await context.route('**/*', route => {
    const url = new URL(route.request().url());
    if (url.href === tag) {
      expect(route.request().headers().referer || '').toBe('');
      tags.push(url.href);
      return route.fulfill({contentType: 'application/javascript', body: ''});
    }
    if (url.origin === origin) return route.continue();
    unexpected.push(url.href);
    return route.abort();
  });
  page.unexpected = unexpected;
  page.tags = tags;
});

for (const path of paths) {
  test(`public page ${path}`, async ({page}) => {
    const response = await page.goto(origin + path + '?canary=private#details');
    expect(response.status()).toBe(200);
    await expect(page.getByRole('heading', {level: 1})).toHaveCount(1);
    const snapshot = await page.evaluate(() => ({
      overflow: Math.max(0, document.documentElement.scrollWidth - innerWidth),
      brokenImages: [...document.images].filter(img => img.complete && !img.naturalWidth).map(img => img.src),
      duplicateIds: [...document.querySelectorAll('[id]')].map(el => el.id).filter((id, i, ids) => ids.indexOf(id) !== i),
      analytics: window.dataLayer,
    }));
    expect(snapshot.overflow).toBe(0);
    expect(snapshot.brokenImages).toEqual([]);
    expect(snapshot.duplicateIds).toEqual([]);
    expect(snapshot.analytics[0]).toMatchObject(['consent', 'default', {analytics_storage: 'denied', ad_storage: 'denied', ad_user_data: 'denied', ad_personalization: 'denied'}]);
    expect(snapshot.analytics[1]).toEqual(['set', 'ads_data_redaction', true]);
    expect(snapshot.analytics[2]).toEqual(['set', {page_location: origin + path, page_referrer: ''}]);
    expect(snapshot.analytics[3].event).toBe('gtm.js');
    expect(page.tags).toEqual([tag]);
    expect(JSON.stringify(snapshot.analytics)).not.toContain('canary');
    expect(page.unexpected).toEqual([]);
    if (process.env.UI_SCREENSHOTS) await page.screenshot({path: test.info().outputPath('page.png')});
    await page.evaluate(axe.source);
    const violations = await page.evaluate(async () => (await window.axe.run(document, {
      runOnly: {type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa']},
    })).violations.map(v => ({rule: v.id, nodes: v.nodes.map(n => n.target)})));
    expect(violations).toEqual([]);
  });
}

test('the catalogue opens on readable rows and filters by status from the keyboard', async ({page}) => {
  await page.goto(origin + '/');
  const board = page.getByRole('region', {name: /Certicom elliptic curve challenges/});
  const rows = board.locator('a.name:visible');
  await expect(rows).toHaveCount(24);
  await expect(rows.nth(3)).toBeInViewport({ratio: 1});
  await expect(board.locator('.row-status a').first()).toBeInViewport({ratio: 1});
  expect(await board.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);

  await page.getByRole('radio', {name: 'All (24)'}).focus();
  await page.keyboard.press('ArrowRight');
  await expect(rows).toHaveCount(14);
  await expect(board.locator('a.name[href^="/results/"]:visible')).toHaveCount(0);
  await page.keyboard.press('ArrowRight');
  await expect(rows).toHaveCount(10);
  await expect(board.locator('a.name[href^="/results/"]:visible')).toHaveCount(10);
  await rows.first().click();
  await expect(page).toHaveURL(/\/results\/ecc2-79$/);
});

test('menu and documentation links work with a keyboard', async ({page}) => {
  await page.goto(origin + '/');
  const menu = page.locator('.mobile-nav');
  if (page.viewportSize().width <= 940) {
    await menu.locator('summary').click();
    await expect(menu).toHaveAttribute('open', '');
    await page.keyboard.press('Escape');
    await expect(menu).not.toHaveAttribute('open', '');
    await expect(menu.locator('summary')).toBeFocused();
  }
  await page.goto(origin + '/docs');
  await page.getByRole('link', {name: 'Contributing'}).first().click();
  await expect(page).toHaveURL(/\/docs\/contributing$/);
  expect(page.unexpected).toEqual([]);
});
