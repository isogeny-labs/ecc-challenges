import { test, expect } from '@playwright/test';
import axe from 'axe-core';

const port = process.env.GITHUB_RUN_ID ? 12000 + Number(process.env.GITHUB_RUN_ID) % 30000 : 8765;
const origin = `http://127.0.0.1:${port}`;
const tag = 'https://www.googletagmanager.com/gtm.js?id=GTM-KTWXXVPF';
const paths = ['/', '/install', '/status', '/leaderboard', '/algorithms', '/docs', '/docs/contributing', '/help', '/challenges/eccp-131', '/results/ecc2k-95'];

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
      // A column hidden behind a sideways scroll is a column nobody reads.
      // Every table shows all of itself, at every width, by dropping the
      // columns that do not fit (see .col-l/.col-m/.col-s in base.html).
      clippedTables: [...document.querySelectorAll('.table-wrap')]
        .map(wrap => ({table: wrap.querySelector('table')?.className || 'table',
                       hidden: Math.round(wrap.scrollWidth - wrap.clientWidth)}))
        .filter(entry => entry.hidden > 1),
      analytics: window.dataLayer,
    }));
    expect(snapshot.overflow).toBe(0);
    expect(snapshot.brokenImages).toEqual([]);
    expect(snapshot.duplicateIds).toEqual([]);
    expect(snapshot.clippedTables).toEqual([]);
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

test('the collection filters fixed challenges from the keyboard', async ({page}) => {
  await page.goto(origin + '/');
  const board = page.getByRole('region', {name: /Choose a challenge/});
  const rows = board.locator('a.challenge-card:visible');
  await expect(rows).toHaveCount(14);
  await expect(rows.first()).toContainText('ECC2K-130');
  await expect(rows.first()).toContainText('Accepting work');
  expect(await board.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);

  await page.getByRole('radio', {name: 'Unsolved (14)'}).focus();
  await page.keyboard.press('ArrowRight');
  await expect(rows).toHaveCount(24);
  await expect(board.locator('a.challenge-card[href^="/results/"]:visible')).toHaveCount(10);
  await page.keyboard.press('ArrowRight');
  await expect(rows).toHaveCount(10);
  await expect(board.locator('a.challenge-card[href^="/results/"]:visible')).toHaveCount(10);
  await rows.first().click();
  await expect(page).toHaveURL(/\/results\/ecc2-79$/);
});

test('open challenges show live work and point rate without a featured card', async ({page}) => {
  await page.goto(origin + '/');
  const card = page.locator('a.challenge-card[href="/challenges/ecc2k-130"]');
  await expect(card).toContainText('of expected work');
  await expect(card).toContainText('points/sec');
  await expect(page.locator('.challenge-card.featured')).toHaveCount(0);
  await card.evaluate(el => el.setAttribute('data-before-refresh', 'true'));
  await page.getByRole('button', {name: 'Refresh now'}).click();
  await expect(page.locator('a.challenge-card[href="/challenges/ecc2k-130"]')).not.toHaveAttribute('data-before-refresh', 'true');
});

test('contribution benchmarks cite measured hardware and use the shared accent', async ({page}) => {
  await page.goto(origin + '/');
  const homeAccent = await page.locator('html').evaluate(el => getComputedStyle(el).getPropertyValue('--accent').trim());
  await page.goto(origin + '/install');
  await expect(page.locator('#hardware-benchmarks')).toContainText('Apple M4 Pro');
  await expect(page.locator('#hardware-benchmarks')).toContainText('1,004,386');
  await expect(page.locator('#hardware-benchmarks')).toContainText('Rate pending');
  expect(await page.locator('html').evaluate(el => getComputedStyle(el).getPropertyValue('--accent').trim())).toBe(homeAccent);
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

test('status keeps public progress readable and operator details private', async ({page}) => {
  await page.goto(origin + '/status');
  const table = page.locator('#status-live .board-wrap');
  const first = table.locator('tr.open').first();
  await expect(first.locator('.row-status')).toBeInViewport();
  await expect(first.locator('[data-label="Active 24 h"]')).toBeVisible();
  expect(await table.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  await expect(page.getByText('Verification and queue health')).toHaveCount(0);
  await expect(page.getByText('Failed or quarantined batches')).toHaveCount(0);
  await table.evaluate(el => el.setAttribute('data-before-refresh', 'true'));
  await page.getByRole('button', {name: 'Refresh now'}).click();
  await expect(table).not.toHaveAttribute('data-before-refresh', 'true');
  await expect(first.locator('.row-status')).toBeVisible();
  await expect(first.locator('[data-label="Active 24 h"]')).toBeVisible();
  expect(page.unexpected).toEqual([]);
});

test('rankings keep contributor details and jump links on screen', async ({page}) => {
  await page.goto(origin + '/leaderboard');
  const overall = page.locator('#ranking .board-wrap');
  await expect(overall.locator('a.name').first()).toBeInViewport();
  await expect(overall.locator('.unlisted')).toContainText('1 contributor not listed');
  await page.getByRole('link', {name: /By challenge/}).click();
  await page.locator('.board-index').getByRole('link', {name: 'ECC2K-130'}).click();
  await expect(page).toHaveURL(/#challenge-ecc2k-130$/);
  await expect(page.locator('#challenge-ecc2k-130 .name').first()).toBeInViewport();
  expect(await page.locator('.board-wrap').evaluateAll(
    tables => tables.every(el => el.scrollWidth <= el.clientWidth)
  )).toBe(true);
  expect(page.unexpected).toEqual([]);
});
