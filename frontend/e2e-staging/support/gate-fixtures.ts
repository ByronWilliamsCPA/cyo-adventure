import { type Browser, expect, test as base } from '@playwright/test'

import { optionalStagingGateCredentials, requireStagingBaseUrl } from './staging-env'

/**
 * Drop-in replacement for `test` / `expect` from `@playwright/test` that
 * attaches the Pangolin "Basic Header Auth" credential to browser requests
 * bound for the staging origin, and to nothing else.
 *
 * Why a route and not `httpCredentials` or `extraHTTPHeaders`:
 * - `httpCredentials.send: 'always'` only affects APIRequestContext (the
 *   Playwright type docs say it "does not affect requests sent from the
 *   browser"), and a browser only answers a Basic challenge when the 401
 *   carries `WWW-Authenticate`, which Pangolin's 401 does not.
 * - `extraHTTPHeaders` would put the gate's Authorization header on every
 *   origin, including the separate Supabase host, which authenticates with
 *   its own Bearer token.
 *
 * Why the `browser` fixture is wrapped: the specs create contexts with
 * `browser.newPage(...)` / `browser.newContext(...)` (for `storageState`),
 * which never touch the `context` fixture. `Browser.newPage` calls
 * `this.newContext`, and so does Playwright's own `context` fixture, so
 * wrapping `newContext` on the worker's browser covers all three paths,
 * including the `staging-auth-setup` project's `page` fixture.
 *
 * A request that already carries an Authorization header is passed through
 * untouched. The app calls its own `/api/v1/*` on this same origin with
 * `Authorization: Bearer <token>`, and replacing that with the gate's Basic
 * credential would break the app's own sign-in.
 *
 * With no gate variables set (a local run against an ungated origin) this is
 * a plain pass-through to `@playwright/test`. The credential is never logged.
 *
 * #ASSUME: external resources: `BrowserContext.route` does not see requests
 * that a service worker initiates itself. This suite assumes none go to the
 * gated origin without a page-originated request behind them (the gate
 * covers navigations and page fetches, which are what the specs drive).
 * #VERIFY: if a spec ever depends on a service-worker-initiated fetch to the
 * staging origin (a Workbox precache or runtime route), confirm it succeeds
 * through the gate, or set `serviceWorkers: 'block'` for that project.
 */
export { expect }

export const test = base.extend<object, { browser: Browser }>({
  browser: [
    async ({ browser }, use) => {
      const gate = optionalStagingGateCredentials()
      if (!gate) {
        await use(browser)
        return
      }
      const authorization = `Basic ${Buffer.from(`${gate.username}:${gate.password}`).toString('base64')}`
      const stagingOrigin = new URL(requireStagingBaseUrl()).origin
      // Patched on this worker's own Browser instance, which dies with the
      // worker, so nothing needs restoring afterwards.
      const originalNewContext = browser.newContext.bind(browser)
      browser.newContext = async (options) => {
        const context = await originalNewContext(options)
        await context.route(
          (url) => url.origin === stagingOrigin,
          async (route) => {
            const headers = route.request().headers()
            if (headers.authorization) {
              await route.continue()
              return
            }
            await route.continue({ headers: { ...headers, authorization } })
          }
        )
        return context
      }
      await use(browser)
    },
    { scope: 'worker' },
  ],
})
