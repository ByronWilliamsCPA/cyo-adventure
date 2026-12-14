import { type Browser, expect, test as base } from '@playwright/test'

import { optionalStagingGateToken, requireStagingBaseUrl } from './staging-env'

/**
 * Drop-in replacement for `test` / `expect` from `@playwright/test` that
 * attaches the Pangolin resource access token headers
 * (`P-Access-Token-Id` and `P-Access-Token`) to browser requests bound for
 * the staging origin, and to nothing else.
 *
 * Why access-token headers and not `Authorization`: the app calls its own
 * same-origin `/api/v1/*` with `Authorization: Bearer <token>`, so any
 * scheme that borrows `Authorization` cannot cover those
 * calls. Pangolin reads its own two headers instead, leaving `Authorization`
 * entirely to the app. This code never reads, modifies or removes an
 * existing `Authorization` header; it only adds the two token headers to the
 * request's existing headers.
 *
 * Why a route and not `extraHTTPHeaders`: `extraHTTPHeaders` would put the
 * gate token on every origin, including the separate Supabase host, which
 * has no business receiving it.
 *
 * Why the `browser` fixture is wrapped: the specs create contexts with
 * `browser.newPage(...)` / `browser.newContext(...)` (for `storageState`),
 * which never touch the `context` fixture. `Browser.newPage` calls
 * `this.newContext`, and so does Playwright's own `context` fixture, so
 * wrapping `newContext` on the worker's browser covers all three paths,
 * including the `staging-auth-setup` project's `page` fixture.
 *
 * With no gate variables set (a local run against an ungated origin) this is
 * a plain pass-through to `@playwright/test`. The token is never logged.
 *
 * #ASSUME: external resources: the header names `P-Access-Token-Id` and
 * `P-Access-Token` are Pangolin's defaults. They were live-verified on
 * 2026-12-13 against cyo-staging for both page loads and an API call that
 * carried its own `Authorization: Bearer` header.
 * #VERIFY: if Pangolin is upgraded or the resource's header names are
 * changed, re-check that `/` and `/api/v1/health/ready` return 200 with the
 * two headers and 401 without them.
 *
 * Service workers (observed, not assumed): a context with this route hides
 * service-worker answers, so `response.fromServiceWorker()` is false for
 * every navigation (CI run 49217239461: the `/privacy` positive control in
 * `kws-public-urls.spec.ts` failed with expected true, got false, and the two
 * serial tests after it were skipped). That spec therefore imports plain
 * `@playwright/test` instead of this module and skips itself when a gate
 * token is configured. Any new spec that must observe real service-worker
 * behaviour has to do the same.
 *
 * CI does not set the token: the self-hosted runner pins the staging hostname
 * to Traefik (homelab-infra `services/cyo-github-runner`), bypassing
 * Cloudflare and Pangolin, so the gate is not on that path. The token is for
 * runs from outside the LAN only.
 */
export { expect }

export const test = base.extend<object, { browser: Browser }>({
  browser: [
    async ({ browser }, use) => {
      const gate = optionalStagingGateToken()
      if (!gate) {
        await use(browser)
        return
      }
      const stagingOrigin = new URL(requireStagingBaseUrl()).origin
      // Patched on this worker's own Browser instance, which dies with the
      // worker, so nothing needs restoring afterwards.
      const originalNewContext = browser.newContext.bind(browser)
      browser.newContext = async (options) => {
        const context = await originalNewContext(options)
        await context.route(
          (url) => url.origin === stagingOrigin,
          async (route) => {
            // allHeaders() (not headers()) so security-related headers such as
            // cookies are carried over: continue({ headers }) replaces the set.
            const headers = await route.request().allHeaders()
            await route.continue({
              headers: {
                ...headers,
                'p-access-token-id': gate.id,
                'p-access-token': gate.token,
              },
            })
          }
        )
        return context
      }
      await use(browser)
    },
    { scope: 'worker' },
  ],
})
