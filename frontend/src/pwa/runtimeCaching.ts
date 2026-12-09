import type { VitePWAOptions } from 'vite-plugin-pwa'

type RuntimeCaching = NonNullable<NonNullable<VitePWAOptions['workbox']>['runtimeCaching']>[number]

/** What Workbox hands a `urlPattern` function (a subset of RouteMatchCallbackOptions). */
export interface RouteMatchOptions {
  url: URL
  request: Request
}

/**
 * Runtime caching routes for the generated service worker.
 *
 * Two mechanisms keep the worker away from server-rendered pages, and both are
 * needed because they guard different Workbox routes:
 *
 *  1. `navigateFallbackDenylist` (navigateFallbackDenylist.ts) stops the
 *     precache NavigationRoute from answering a top-level navigation with the
 *     SPA shell (`index.html`).
 *  2. Every matcher below refuses `request.mode === 'navigate'`, which stops
 *     the RUNTIME routes from answering that same navigation. Workbox registers
 *     routes in order and the first match wins, and runtime routes registered
 *     from `runtimeCaching` match on the URL alone. A `/api/v1/...` URL is
 *     matched by the `/v1` rule whatever kind of request carries it, so with a
 *     plain RegExp `urlPattern` the NetworkFirst rule claimed a top-level
 *     navigation to `GET /api/v1/consent/kws/return` (ADR-018 D1) and the
 *     worker, not the origin, answered the server-rendered page
 *     (`response.fromServiceWorker() === true` in
 *     e2e-staging/kws-public-urls.spec.ts), even though the denylist was
 *     present in the emitted sw.js. The denylist alone cannot fix that: it is
 *     only consulted by the NavigationRoute.
 *
 * A navigation never carries a client's `fetch()` of API JSON, so skipping
 * navigations loses no caching the app relies on. When no route matches,
 * Workbox does not call `respondWith`, and the browser sends the request to
 * the network as if no worker existed.
 *
 * #CRITICAL: external-resources: every `urlPattern` here is serialised into
 * `sw.js` with `Function.prototype.toString` and evaluated in the worker, away
 * from this module. A matcher therefore MUST be self-contained: no reference to
 * a module-level constant, helper, or import, or the worker throws a
 * ReferenceError on the first request it routes. That is why each regex is a
 * literal inside its own function and the navigation check is repeated rather
 * than shared.
 * #VERIFY: runtimeCaching.test.ts rebuilds each matcher from its source text in
 * an empty scope, and `npm run build` (the postbuild check) reads the routes
 * back out of dist/sw.js.
 *
 * Start-anchored matching is preserved from the former RegExp patterns:
 * Workbox applies a RegExp route to a cross-origin request only when the match
 * starts at the beginning of the URL, so a path-only pattern such as the
 * former /\/api\/v1\/.*\/ silently never matched (no SW caching at all) once
 * VITE_API_URL pointed the client at another origin. Each regex below is `^`
 * anchored against `url.href` (the full URL, as Workbox tests a RegExp), which
 * keeps that behaviour. The optional 'api/' segment accepts both the
 * same-origin proxy shape ('/api/v1/...') and a cross-origin backend serving
 * '/v1/...'.
 */

/** Immutable story version blobs. */
export function matchStorybookBlobs({ url, request }: RouteMatchOptions): boolean {
  if (request.mode === 'navigate') return false
  return /^https?:\/\/[^/]+\/(?:api\/)?v1\/storybooks\/.*\/versions\/.*/.test(url.href)
}

/**
 * Personalization values.
 *
 * #ASSUME: security: safe-regex flags the regex on STAR HEIGHT alone (the `.*`
 * inside an optional group), without checking whether any branch is ambiguous.
 * None is: `[^/]+` cannot consume the `/` that must follow it, and `(?:\?.*)?`
 * is anchored by `$` after a literal `?` that appears at most once, so the
 * engine never holds two live branches over the same input. Measured
 * 2026-08-24 on Node against `'a'.repeat(n)` in the host segment: n=1000
 * 0.035ms, n=4000 0.010ms, n=16000 0.034ms, n=32000 0.062ms, and a
 * 50k-character query tail 0.032ms. Linear, so a 32x input costs under 2x time.
 * #VERIFY: re-measure if a segment class stops being disjoint from the literal
 * that follows it (for example `[^/]+` widened to `.+`), which is what would
 * make a branch ambiguous.
 *
 * The regex sits in a `const` rather than inline in the `return` because
 * Prettier wraps a long literal onto its own line, which moves it off the line
 * an inline `eslint-disable-next-line` would target.
 */
export function matchPersonalizationValues({ url, request }: RouteMatchOptions): boolean {
  if (request.mode === 'navigate') return false
  const personalizationValuesUrl =
    /^https?:\/\/[^/]+\/(?:api\/)?v1\/storybooks\/[^/]+\/personalization-values(?:\?.*)?$/ // eslint-disable-line security/detect-unsafe-regex -- measured linear above
  return personalizationValuesUrl.test(url.href)
}

/** The catch-all `/v1` API GET route. */
export function matchApi({ url, request }: RouteMatchOptions): boolean {
  if (request.mode === 'navigate') return false
  return /^https?:\/\/[^/]+\/(?:api\/)?v1\/.*/.test(url.href)
}

/**
 * Story version blobs are immutable: cache-first, long-lived.
 * Other API GETs: network-first with a cache fallback, so reads the
 * client has fetched before survive a flaky network. This is a
 * best-effort assist only; Workbox runtime caching handles GETs, and
 * durable offline reading lives in the IndexedDB store (src/offline/).
 *
 * #ASSUME: external-resources: the API is mounted at '/api/v1'
 * (same-origin proxy) or '/v1' (cross-origin host); any other prefix
 * silently disables SW caching for the API again.
 * #VERIFY: after changing VITE_API_URL or the backend route prefix,
 * load a story and confirm 'storybook-blobs' and 'api-cache' populate
 * under DevTools > Application > Cache Storage.
 *
 * ORDER MATTERS: Workbox answers with the first route whose matcher returns
 * true, so the personalization-values route must stay ahead of the catch-all.
 */
export const RUNTIME_CACHING: RuntimeCaching[] = [
  {
    urlPattern: matchStorybookBlobs,
    handler: 'CacheFirst',
    options: {
      cacheName: 'storybook-blobs',
      // Immutable blobs: keep a bounded set for a month.
      expiration: { maxEntries: 50, maxAgeSeconds: 60 * 60 * 24 * 30 },
    },
  },
  {
    // ADR-023 P6: personalization values (a child's real first name at
    // rest) must never be served from a service-worker cache. IndexedDB
    // (src/offline/db.ts `personalization_values`) is the sanctioned
    // offline store for this data, with an explicit reconcile/purge
    // lifecycle; an SW cache layer can only resurrect revoked values:
    // past the api-cache rule's 5s NetworkFirst timeout it would serve
    // a stale cached body, ReaderRoute would treat it as a fresh
    // authoritative answer, and the revoked values would be re-written
    // into IndexedDB. NetworkOnly, registered AHEAD of the catch-all
    // /v1 rule below so it wins Workbox's first-match routing.
    urlPattern: matchPersonalizationValues,
    handler: 'NetworkOnly',
  },
  {
    urlPattern: matchApi,
    handler: 'NetworkFirst',
    options: {
      cacheName: 'api-cache',
      // Fall back to cache quickly on a flaky network, and bound the cache
      // so it cannot grow without limit.
      networkTimeoutSeconds: 5,
      expiration: { maxEntries: 100, maxAgeSeconds: 60 * 60 * 24 * 7 },
      // #CRITICAL: security: these are authenticated GETs (/v1/me,
      // /v1/profiles, /v1/story_requests, /v1/families). Workbox keys
      // its cache by request URL alone, so on a shared or hand-me-down
      // family device the NetworkFirst fallback (offline, or past the
      // 5s timeout) could otherwise serve one child's or family's
      // cached response to whoever asks for the same URL next, even
      // after a sign-out or profile switch on the same device.
      // #VERIFY: cacheKeyWillBeUsed folds a hash of the request's
      // Authorization bearer token into the cache key, so distinct
      // sessions on the same device never share a cache entry for the
      // same URL. Hashed, not stored raw, so the token itself is not
      // duplicated into an inspectable Cache Storage key.
      plugins: [
        {
          cacheKeyWillBeUsed: async ({ request }) => {
            const auth = request.headers.get('Authorization') ?? ''
            const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(auth))
            const authHash = Array.from(new Uint8Array(digest))
              .map((byte) => byte.toString(16).padStart(2, '0'))
              .join('')
            const url = new URL(request.url)
            url.searchParams.set('_auth', authHash)
            return url.toString()
          },
        },
      ],
    },
  },
]
