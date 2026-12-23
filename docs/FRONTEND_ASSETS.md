# CSS and icon files

JOBFLEX serves its own styling and icon code. No page loads scripts from another website (Stripe is still allowed,
for payments).

| File on the site | What it is | Where it comes from |
|---|---|---|
| `static/css/tailwind.css` | Utility classes used by the pages | Built from `tools/css/` with Tailwind CSS 3.4.17 |
| `static/js/vendor/lucide-0.468.0.min.js` | Icons | Unchanged copy from the npm package `lucide` 0.468.0 (ISC licence) |

## When to rebuild the CSS

Rebuild after you:

- use a Tailwind class in `templates/` or `static/js/` that was not used before, or
- change a colour, font or corner size in `tools/css/tailwind.config.js`.

If a new class seems to do nothing, the CSS was not rebuilt.

## How to rebuild

You need Node.js. From the project folder:

```
cd tools/css
npm ci --ignore-scripts
npm run build
```

Then commit `static/css/tailwind.css`. `npm ci` installs the exact versions in `package-lock.json`.
`tools/` is not sent to Azure, and `node_modules/` is not committed.

Write class names in full. Tailwind reads the files as text, so `'text-' + colour` is not found; use
`ok ? 'text-mint' : 'text-rose'`.

`tailwind.css` must stay the last stylesheet in `templates/base.html`, so its classes win over the other CSS files.

## Updating Lucide

Change the version in `tools/css/package.json`, run `npm install --ignore-scripts`, copy
`tools/css/node_modules/lucide/dist/umd/lucide.min.js` to `static/js/vendor/lucide-<version>.min.js`, delete the old
copy, and update the name in `templates/base.html` and `tests/test_self_hosted_assets.py`.

## Rules for admin pages

Pages under the secret admin address have a stricter policy (`security.py`): code runs only from `static/`, or from a
`<script nonce="{{ csp_nonce() }}">` block. `onclick="..."` and similar attributes are blocked. Use a `data-...`
attribute and handle it in `static/js/`. `tests/test_self_hosted_assets.py` checks this.

Public, employer and seeker pages still use inline scripts and `onclick`, so their policy keeps `'unsafe-inline'`.
