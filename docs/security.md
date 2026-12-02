# Security

What Hoot protects and how. The binding rules for the sign-in are in [specs/sign-in-security.md](specs/sign-in-security.md); this page describes how the code meets them.

## No passwords, no copies of GitHub data

Signing in is delegated to GitHub; Hoot stores no passwords. It also keeps no copy of issues or pull requests: every page asks GitHub with the user's own token, so a user only sees what they can see on GitHub.

## GitHub tokens

- Stored **encrypted** with Fernet (`backend/app/crypto.py`) under `TOKEN_ENCRYPTION_KEY`, which is separate from the JWT key. A copied `hoot.db` alone gives no access to GitHub accounts. Store tokens only through `encrypt_token`.
- **Never leave the backend:** no API response, log line or error message contains one.
- **Least privilege:** the GitHub App only has read-only access to issues, pull requests, checks and commit statuses.
- Expired tokens are refreshed; if that fails or the user revoked Hoot, the stored tokens are deleted and the user has to sign in again.

## Sign-in

- **`state`** against login CSRF and **PKCE** (S256) for the code exchange, both kept in the short-lived signed cookie `hoot_oauth` and used once.
- **No open redirect:** after the sign-in the browser always goes to the fixed `FRONTEND_URL`. Redirect parameters are ignored.
- **No token in a URL:** the session is handed over as an HttpOnly cookie, never as a query parameter.
- Users are identified by GitHub's numeric id, not by login, because logins can be renamed and taken over.

## Session cookie

`hoot_session` holds the JWT (user id, `auth_time`, expiry) and is:

- `HttpOnly`: unreadable for JavaScript, so XSS can't steal it
- `SameSite=Lax`: other sites can't send it along with POST requests
- `Secure` by default (`COOKIE_SECURE`)

Sessions end after `ACCESS_TOKEN_EXPIRE_MINUTES` without requests, and at the latest `SESSION_MAX_DAYS` after signing in. The frontend never stores a token, in `localStorage` or anywhere else.

Logging out ends the session on the server, not only in the browser: it moves the user to the next session generation, so every session token issued before, including a copied cookie and the sessions on other devices, is rejected from then on. It also deletes the user's stored GitHub tokens. A logout with an invalid or already ended session only deletes the cookie, so an old stolen token can't be used to log the user out.

## CORS

Only the origins in `CORS_ORIGINS` may call the API with credentials. The frontend and backend must be the same site (`localhost`, not `127.0.0.1`) for the cookie to be sent.

## Security headers

Caddy (`deploy/Caddyfile`) sends HSTS, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, a `Referrer-Policy` and a Content-Security-Policy with every response. The CSP lets the page load scripts, styles, fonts, images and API calls only from its own origin, and no plugins, frames or foreign form targets. Should an XSS ever slip through Angular's escaping, the injected code can't load more code from elsewhere or send data to another server.

- `script-src 'self'` allows no inline scripts. The production build therefore turns off Angular's critical-CSS inlining (`inlineCritical: false` in `frontend/angular.json`), which would otherwise add an inline script that switches the stylesheet on.
- `style-src` also allows `'unsafe-inline'`, because Angular Material adds `<style>` elements at runtime. Inline styles can't run code.
- Signing in is a link to `/api/auth/github/login`, a navigation that the CSP doesn't restrict, so the redirect to GitHub keeps working.
- The headers also apply to `/api/*`. The backend only answers JSON there, because `API_DOCS=false` turns off FastAPI's API reference, whose pages would need the CDN and inline scripts.

A new external source (a CDN, an analytics script, images from GitHub) is blocked until the CSP allows it, which is intended: see "Privacy" below.

## Rate limits

`rate_limit.py` counts requests per client address in fixed one-minute windows and answers `429` with `Retry-After` beyond the limit, before the body is read or the session checked:

| Routes | Per address and minute | Why |
| --- | --- | --- |
| `/auth/github/*` | 20 | Signing in takes two requests, and every callback makes the backend send a token request to GitHub with Hoot's client secret. Looping the callback could get Hoot's app throttled by GitHub, so nobody could sign in. |
| Everything else | 600 | A page load makes a handful of requests; the limit stops a client from flooding the backend, while a team behind one address stays far below it. |

- **The address** is the visitor's: Caddy replaces `X-Forwarded-For` with the address it sees, and uvicorn (`--proxy-headers`) reads it. Behind a NAT, everyone shares one address and one count.
- **IPv6** addresses count per `/64`, the block one connection usually gets, so a client can't dodge the limit by switching addresses within it. IPv4 addresses written as IPv6 (`::ffff:…`) count as IPv4.
- **In memory:** the counts live in the one backend process and start over on a restart. Only the current window is kept.
- The limits are constants in `rate_limit.py` (`SIGN_IN`, `API`).

## Request size

FastAPI reads a request's whole body before it checks the session, so without a limit a body of any size would end up in memory, even without signing in. The app is created with `max_body_size` (`MAX_BODY_BYTES`, 256 KiB, in `main.py`), Starlette's built-in limit: a larger `Content-Length` is refused with `413` without reading anything, on every route. A body without `Content-Length` (or with a wrong one) is counted while a route reads it and refused once it passes the limit; a route that takes no body never reads it, so nothing is buffered there either. Because FastAPI reads the body before it resolves dependencies, the `413` comes before the session check. These requests still count toward the [rate limits](#rate-limits), which run before the body is read. In the Docker setup Caddy applies the same limit before the request reaches the backend. The largest body the frontend sends, the overview filters at their limits, is about 130 KB.

The `413` for a too large `Content-Length` is plain text without CORS headers, because Starlette answers it outside the app's middleware; a body that only turns out too large while it is read gets FastAPI's JSON error with CORS headers. That difference doesn't reach the frontend: it never sends such bodies, and in production it shares the backend's origin.

## Privacy

- **No third-party requests from the frontend:** fonts (Roboto via `@fontsource`) and icons (Material Symbols as SVG paths in `icons.ts`) are self-hosted. Loading them from Google's CDN would send every visitor's IP address to Google.
- The sidebar shows the login's initial instead of the GitHub avatar, which would load from GitHub's servers.
- FastAPI's API reference (`/docs`) loads its scripts from a CDN and lists every route to anyone. The Docker setup turns it off (`API_DOCS=false`); it is only meant for local development.
- The team view has no metrics per person: [specs/team-view.md](specs/team-view.md).

## Dependencies

Dependabot alerts are on for the repository: GitHub reports known vulnerabilities in the backend's and frontend's dependencies and in the workflows' actions, and Dependabot opens a pull request with the fixed version. It also proposes new versions weekly (`.github/dependabot.yml`, handled as described in [CONTRIBUTING.md](../CONTRIBUTING.md#dependency-updates)). To check by hand, run `pip-audit -r backend/requirements.txt` in the repo root (`pip install pip-audit` first) and `npm audit` in `frontend/`.

## Secrets in the repo

`.env` is gitignored and must never be committed. `.env.example` holds placeholders only. Every secret comes from the environment; nothing is hard-coded.
