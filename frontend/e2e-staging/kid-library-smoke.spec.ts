import type { Page } from '@playwright/test'
import { expect, test } from './support/gate-fixtures'

import { unlockParentalGateIfPresent } from './support/auth'
import { stagingStorageStatePath } from './support/auth-storage'
import {
  createDeviceGrantMintState,
  readPersistedGrantId,
  REVOKE_HOOK_TIMEOUT_MS,
  revokeDeviceGrantBackstop,
} from './support/device-grant'
import {
  authorizeDeviceFromConsole,
  awaitDeviceAuthorized,
  removeDeviceFromConsole,
  REMOVE_DEVICE_TEST_TIMEOUT_MS,
} from '../e2e-support/device-grant-ui'
import { gotoResilient, paceNavigation, retryWhileRateLimited } from '../e2e-support/rate-limit'

/**
 * A grant-writing staging spec (moderation-qa-invisibility.spec.ts runs the
 * same reversible pattern): mints a device grant (via the real console UI)
 * to reach the seeded "Test Reader" profile's populated library,
 * then revokes it. Mirrors e2e-prod/kid-device-grant.spec.ts's narrow,
 * fully-reversible write pattern (exactly one grant, removed by the final
 * test and, if that never runs, by the afterAll backstop) rather than
 * inventing a new one; unlike prod's seeded kid (who has no assigned
 * stories), staging's "Test Reader" has two published stories, so this also
 * confirms the library renders populated content, not just an empty state.
 *
 * `beforeAll` restores a pre-authenticated guardian session
 * (`stagingStorageStatePath('guardian')`) rather than signing in through the
 * login form; the tier's sign-ins now happen once each, up front, in
 * `e2e-staging/auth.setup.ts`. The device-grant mint and revoke below are
 * unaffected: they are real writes this spec still performs against staging,
 * only the guardian's own authentication is now reused rather than repeated.
 */
const DEVICE_GRANT_KEY = 'device_grant'
const TEST_KID_NAME = 'Test Reader'

test.describe('kid library via a real device grant on staging', () => {
  test.describe.configure({ mode: 'serial' })

  let sharedPage: Page

  /**
   * Captured at mint time, not re-read at teardown: a device-grant 401 makes
   * useApi.ts clear the localStorage record, so the backstop's only input
   * would be gone in exactly the runs where the backstop is the only cleanup
   * left. The `mintAttempted` half is what makes an uncaptured id still
   * reportable. See support/device-grant.ts.
   */
  const grantState = createDeviceGrantMintState()

  test.beforeAll(async ({ browser }) => {
    sharedPage = await browser.newPage({ storageState: stagingStorageStatePath('guardian') })
  })

  test.afterAll(async () => {
    // See e2e-prod/kid-device-grant.spec.ts for the rationale: a best-effort
    // DELETE backstop in case the explicit revoke test below didn't run.
    // The backstop retries a rate-limited DELETE with bounded backoff, which can
    // outlast the tier's 30s default; see REVOKE_HOOK_TIMEOUT_MS.
    test.setTimeout(REVOKE_HOOK_TIMEOUT_MS)
    await revokeDeviceGrantBackstop(sharedPage, grantState, '[kid-library-smoke]')
    await sharedPage.close()
  })

  test('the guardian authorizes this device for kid access', async () => {
    await gotoResilient(sharedPage, '/guardian')
    await unlockParentalGateIfPresent(sharedPage, 'guardian')

    // Waits for whichever CTA the console renders (first run or re-authorize),
    // backing off and reloading if the rate limiter replaced it with an
    // advisory. See authorizeDeviceFromConsole for why this is not an
    // immediate isVisible() check.
    await authorizeDeviceFromConsole(sharedPage, {
      unlockGate: () => unlockParentalGateIfPresent(sharedPage, 'guardian'),
      // Armed BEFORE the click, not after the id is read: the POST can mint
      // server-side and still leave this test with no id (the visibility
      // assertion below can time out, or a device-grant 401 can clear the
      // localStorage record first). From here on, teardown must report a leak
      // even with nothing to revoke. The helper calls this only once a grant
      // button is present, immediately before clicking it.
      onBeforeMint: () => {
        grantState.mintAttempted = true
      },
    })

    // authorizeDeviceFromConsole returns once the click is dispatched; the mint POST is
    // still in flight. Wait for its outcome (button, advisory, or failure banner) rather
    // than asserting the button under Playwright's 5s default.
    await awaitDeviceAuthorized(sharedPage)
    grantState.grantId = await readPersistedGrantId(sharedPage)
    expect(
      grantState.grantId,
      'a device grant carrying an id should be persisted after authorize; the ' +
        'afterAll backstop has no other way to revoke it if a later test fails'
    ).not.toBeNull()
  })

  test('the authorized device opens the populated test kid library', async () => {
    // Up to three attempts, each a navigation plus a click, with two waits of
    // up to 20s between: more than the tier's 30s default can hold. A run that
    // never trips the limiter takes the same few seconds as before.
    test.setTimeout(120_000)

    // The backend's fixed 60 rpm/IP limiter can answer the library list with
    // 429 (staging run 48814553446). The whole profile-picker click is retried
    // while that list request is rate-limited; any other status is left for the
    // assertions below, which are unchanged.
    await retryWhileRateLimited(sharedPage, 'kid library list', async () => {
      await gotoResilient(sharedPage, '/kids')
      await expect(
        sharedPage.getByRole('heading', { name: "Who's reading?", level: 1 })
      ).toBeVisible()

      // Paced by hand because this is an in-app route change, not a goto: the
      // library mount fans out into its own list and recommendations fetches, so
      // it spends request budget exactly like a navigation and must advance the
      // same floor.
      await paceNavigation(sharedPage)
      // Armed BEFORE the click, as in moderation-qa-invisibility.spec.ts. The
      // `?` keeps this from matching the versioned /api/v1/library/{...} blob.
      const libraryResponse = sharedPage.waitForResponse(
        (res) => res.url().includes('/api/v1/library?') && res.request().method() === 'GET'
      )
      await sharedPage.getByRole('link', { name: TEST_KID_NAME }).click()
      await expect(sharedPage).toHaveURL(/\/library\//)
      return libraryResponse
    })

    // The seeded Test Reader has two published, assigned stories, so the
    // library renders the populated "My Books" view, not the empty state.
    //
    // A 429 on this route does NOT reach either state: LibraryPage classifies
    // it as transient and, finding no IndexedDB cache in a fresh CI browser,
    // renders "We lost the bookshelf" instead. That copy matches neither this
    // assertion nor RATE_LIMIT_ALERT, so a rate limit here fails the test
    // (correctly) while reporting a missing heading. The paceNavigation call
    // above is what keeps that from happening in the first place.
    await expect(sharedPage.getByRole('heading', { name: 'My Books' })).toBeVisible()
  })

  test('the guardian revokes the device authorization', async () => {
    // Sized for the worst case of the remove flow: a rate-limited console reveal
    // plus up to three confirm clicks with a RETRY_AFTER_CAP_MS pause between each
    // (staging runs 48890352628 and 48900729555). The arithmetic lives on
    // REMOVE_DEVICE_TEST_TIMEOUT_MS. A run that never trips the limiter takes the
    // same few seconds as before.
    test.setTimeout(REMOVE_DEVICE_TEST_TIMEOUT_MS)

    // Paced explicitly, on top of the pace inside gotoResilient: the previous test
    // ends on in-app route changes that already spent request budget, so this
    // spends one extra MIN_NAV_GAP_MS of headroom in the 60 rpm window before
    // the console's mount fetches (/v1/me plus the device-grant lookup).
    await paceNavigation(sharedPage)
    await gotoResilient(sharedPage, '/guardian')
    await unlockParentalGateIfPresent(sharedPage, 'guardian')

    await removeDeviceFromConsole(sharedPage, {
      unlockGate: () => unlockParentalGateIfPresent(sharedPage, 'guardian'),
    })
    const stored = await sharedPage.evaluate(
      (key) => window.localStorage.getItem(key),
      DEVICE_GRANT_KEY
    )
    expect(stored, 'the device grant should be cleared after remove').toBeNull()
    // Revoked explicitly, so the backstop has nothing left to do: clear both
    // halves, or the uncaptured-mint branch would report a phantom leak.
    grantState.grantId = null
    grantState.mintAttempted = false
  })
})
