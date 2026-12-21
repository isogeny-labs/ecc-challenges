---
name: ecc-public-frontend
description: Review and improve the ECC Challenges public website, including its catalogue, documentation, leaderboard, responsive layout, accessibility, and analytics. Use for changes to public Jinja templates or public browser checks.
---

# ECC Challenges public frontend

Read AGENTS.md and the public page templates before editing. Follow a visitor through the catalogue, status, challenge detail, documentation and leaderboard. Preserve accurate labels for live and unavailable data.

## Change and review

- Make shared layout changes in `src/ecc_challenges/templates/base.html` and route-specific changes in the matching template. Keep user-visible links, headings and anchors functional without JavaScript.
- Check the page at 320, 390, 768 and 1360 px in light and dark themes. Inspect the title, navigation, dense tables, figures, code samples, loading states and footer. Keep focus visible and wide content contained in a scroll region.
- The Google Tag Manager container is in the shared base template. Queue denied storage consent and a page URL without queries or fragments before loading it. Do not send search text or dashboard parameters in analytics. Review all HTML routes, including errors.
- Scope frontend changes to presentation and tests. Review any change to route behavior, authentication, worker code or deployment separately under its own requirements.

## Verify

With Python 3.12 or newer and Node 22 or newer available, run from the repository root:

```sh
python -m pip install '.[test]'
python -m pytest -q tests/test_pages.py
npm ci --prefix frontend-qa --ignore-scripts --no-audit --no-fund
frontend-qa/node_modules/.bin/playwright install --only-shell chromium
UI_SCREENSHOTS=1 npm test --prefix frontend-qa
```

The browser suite serves fixture-backed public pages on loopback and stubs Tag Manager. Inspect screenshots in `frontend-qa/test-results` before rerunning. Add a browser assertion when introducing a new state or interaction. The tag stub checks integration and privacy commands, so verify actual production delivery separately after release.
