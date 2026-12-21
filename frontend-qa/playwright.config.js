import { defineConfig } from '@playwright/test';

const port = process.env.GITHUB_RUN_ID ? 12000 + Number(process.env.GITHUB_RUN_ID) % 30000 : 8765;

export default defineConfig({
  testDir: '.',
  testMatch: '*.spec.js',
  workers: 1,
  forbidOnly: !!process.env.CI,
  timeout: 45_000,
  reporter: 'list',
  use: { browserName: 'chromium', serviceWorkers: 'block', reducedMotion: 'reduce', screenshot: 'only-on-failure' },
  webServer: {
    command: 'python frontend-qa/server.py',
    cwd: '..',
    env: { ECC_FRONTEND_PORT: String(port) },
    url: `http://127.0.0.1:${port}/docs`,
    timeout: 60_000,
    reuseExistingServer: !process.env.CI,
  },
  projects: [
    [320, 'dark'], [390, 'light'], [768, 'dark'], [1360, 'light'],
  ].map(([width, colorScheme]) => ({
    name: `${width}-${colorScheme}`,
    use: { viewport: {width, height: width < 700 ? 844 : 960}, colorScheme },
  })),
});
