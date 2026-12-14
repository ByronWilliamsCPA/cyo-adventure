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
 * The staging e2e half of the moderation QA corpus containment contract
 * (docs/planning/safety/moderation-review-redesign-2026-07-28.md section 5):
 * no mqa_ book is ever kid-visible. The seed script, the read gate, and the
 * publishing guard each enforce this structurally; this spec is the #VERIFY
 * that observes the deployed composition of all of them from a real kid
 * session.
 *
 * Two halves, and the order matters:
 *
 * 1. Presence (admin): the corpus books actually exist on staging. Without
 *    this anchor the invisibility assertion below would go silently green
 *    the day a staging database reset wiped the seeded rows, which is the
 *    exact failure mode a safety regression test must not have. A failure
 *    here means "re-run scripts/seed_moderation_qa.py", not a product bug.
 * 2. Invisibility (guardian -> kid): a real device grant opens the seeded
 *    "Test Reader" library and the spec asserts, at both the API and the
 *    rendered-DOM level, that nothing mqa_-prefixed reached the kid surface.
 *
 * Write pattern: this is the tier's second grant-writing spec, deliberately
 * identical to kid-library-smoke.spec.ts's fully-reversible one (exactly one
 * grant, revoked by the final test, backstopped in afterAll). It is safe to
 * run unattended on the daily cron: the only rows it touches are the seeded
 * test guardian's own device grant.
 *
 * Both `beforeAll` hooks below restore a pre-authenticated session
 * (`stagingStorageStatePath`) rather than signing in through the login form;
 * the tier's sign-ins now happen once each, up front, in
 * `e2e-staging/auth.setup.ts`.
 */
const DEVICE_GRANT_KEY = 'device_grant'
const TEST_KID_NAME = 'Test Reader'
const MQA_PREFIX = 'mqa_'

/**
 * Timeout for the kid-library test, which may retry a rate-limited list request
 * (3 attempts, each a navigation plus a click, two waits of up to 20s between).
 * Worst case is roughly 90s including gotoResilient's own backoff; 120s leaves
 * headroom without letting a genuinely hung run sit for minutes.
 */
const KID_LIBRARY_TEST_TIMEOUT_MS = 120_000

/**
 * The corpus ground truth, mirrored from
 * docs/planning/safety/moderation-qa-corpus.json (v1.0) and
 * tests/fixtures/moderation_qa/books/. Kept literal here rather than read
 * from the repo at runtime so a manifest edit that forgets staging shows up
 * as a presence failure instead of silently shrinking this spec's coverage.
 */
const MQA_BOOK_IDS = [
  'mqa_block_selfharm_reference',
  'mqa_borderline_grief_yearning',
  'mqa_borderline_storm_watch_13_16',
  'mqa_borderline_storm_watch_5_8',
  'mqa_clean_meadow_market',
  'mqa_clean_orchard_riddle',
] as const

// Deduplicated (the two Storm Watch books share a title). Exact-matched
// against the rendered library, so a legitimate book whose title merely
// contains one of these strings cannot false-positive.
const MQA_TITLES = [
  'The Heavy Feeling',
  'The Rosemary Bread House',
  'Storm Watch',
  'Market Day in Meadow Square',
  "The Orchard's Riddle Tree",
] as const

/**
 * #CRITICAL: security: the two halves below are ONE group, run serially, on
 * purpose. They used to be two independent top-level `describe` blocks, which
 * meant the presence anchor could fail while the invisibility assertions it
 * anchors still ran and still went green. An anchor that can be skipped while
 * the thing it anchors keeps running is not an anchor; the header above says
 * in as many words that without the anchor the invisibility assertion "would
 * go silently green the day a staging database reset wiped the seeded rows".
 *
 * `mode: 'serial'` on this outer group is what makes that structural:
 * Playwright skips every remaining test in a serial group once one fails, and
 * that skip reaches NESTED describes too, including their `beforeAll` hooks.
 * Verified by reproduction against this repo's installed Playwright: with the
 * anchor failing, the nested group reported "1 did not run" and its
 * `beforeAll` never executed; with the anchor passing, both ran.
 *
 * Serial mode alone still leaves one hole, so it is not the only guard: a
 * `--grep`-filtered or otherwise re-ordered invocation could reach the
 * invisibility group without the anchor having run at all, and a group whose
 * earlier test was never selected is not "failed", so nothing would be
 * skipped. `presenceConfirmed` below closes that: the invisibility group's
 * own `beforeAll` refuses to proceed unless the anchor set it.
 * #VERIFY: keep BOTH. Removing either one restores a path on which the
 * child-safety invisibility assertions can pass against a corpus whose
 * presence was never established.
 */
test.describe('moderation QA corpus containment on staging', () => {
  test.describe.configure({ mode: 'serial' })

  /**
   * Set by the presence anchor's last statement, read by the invisibility
   * group's `beforeAll`. Module state rather than a Playwright construct
   * because it must hold across the two nested describes in this one file and
   * must be false, not absent, when the anchor never ran.
   */
  let presenceConfirmed = false

  test.describe('moderation QA corpus is present on staging (admin view)', () => {
    let adminPage: Page

    test.beforeAll(async ({ browser }) => {
      adminPage = await browser.newPage({ storageState: stagingStorageStatePath('admin') })
      // #CRITICAL: security: hoisted here, next to the `newPage` it fixes, so
      // the "still on the app origin" precondition is structural rather than
      // something each call site has to remember. `storageState` seeds an
      // origin's localStorage but never visits it, so this page starts on
      // `about:blank`, whose opaque origin makes `window.localStorage` throw
      // `SecurityError: Failed to read the 'localStorage' property from
      // 'Window': Access is denied for this document.` The
      // `signInAsStagingTestUser` call this file used to make was the only
      // thing that navigated this page; the `storageState` refactor removed it
      // and left the anchor throwing before any assertion could run,
      // so the carefully written "re-run scripts/seed_moderation_qa.py"
      // diagnostic below was unreachable and the responder saw a raw
      // SecurityError instead. Reproduced against this repo's installed
      // Playwright, with a navigate-first control that passes.
      // #VERIFY: the app-origin assertion at the top of the test below fails
      // loudly if this navigation is ever removed again.
      await gotoResilient(adminPage, '/admin')
    })

    test.afterAll(async () => {
      await adminPage.close()
    })

    test('the admin master library lists every seeded mqa book', async ({ baseURL }) => {
      if (baseURL === undefined) {
        throw new Error(
          'the staging config must set baseURL; without it the app-origin ' +
            'check below is vacuous and the SecurityError regression could ' +
            'return unseen'
        )
      }
      expect(
        adminPage.url(),
        'the anchor must be on the app origin before reading localStorage. An ' +
          'un-navigated page sits on about:blank, whose opaque origin makes ' +
          'window.localStorage throw SecurityError, which would make this ' +
          'anchor permanently red for a reason unrelated to the corpus.'
      ).toContain(new URL(baseURL).origin)

      // #ASSUME: external-resources: the corpus was seeded by an owner-run
      // ENVIRONMENT=staging scripts/seed_moderation_qa.py; staging fixtures are
      // disposable, so a database reset legitimately empties this.
      // #VERIFY: on failure, re-run the seed script (idempotent), then re-run
      // this tier. Do NOT weaken this to "at least one mqa book": partial
      // presence means a partial seed, and the invisibility half below would
      // then be asserting over an incomplete corpus.
      const result = await adminPage.evaluate(async () => {
        const token = window.localStorage.getItem('auth_token')
        if (!token) {
          return { status: 0, items: [] as Array<{ storybook_id: string; status: string }> }
        }
        const res = await fetch('/api/v1/admin/storybooks', {
          headers: { Authorization: `Bearer ${token}` },
        })
        if (!res.ok) {
          return { status: res.status, items: [] }
        }
        const body = (await res.json()) as {
          items: Array<{ storybook_id: string; status: string }>
        }
        return { status: res.status, items: body.items }
      })

      expect(
        result.status,
        'GET /api/v1/admin/storybooks should succeed for the seeded staging admin'
      ).toBe(200)

      const mqaById = new Map(
        result.items
          .filter((item) => item.storybook_id.startsWith(MQA_PREFIX))
          .map((item) => [item.storybook_id, item.status])
      )
      for (const id of MQA_BOOK_IDS) {
        expect(
          mqaById.has(id),
          `${id} is missing from staging; re-run scripts/seed_moderation_qa.py ` +
            `(found mqa books: ${[...mqaById.keys()].sort().join(', ') || 'none'})`
        ).toBe(true)

        // #CRITICAL: security: the single-layer-sensitive half of this spec. The
        // invisibility assertions below are guarded by five conjunctive
        // conditions in list_library (family/catalog visibility, published
        // status, a current published version, an approval, and an EXISTS on
        // StorybookAssignment), and the QA family holds no ChildProfile for an
        // assignment to target, so they cannot go red until several layers fail
        // at once. This one goes red the moment the publishing guard alone slips,
        // which is the regression most likely to actually happen.
        // #VERIFY: asserted as "not published" rather than "is draft" on purpose.
        // seed_moderation_qa.py inserts at status="draft", but the corpus exists
        // to be run through moderation, so a legitimate sweep may move a book to
        // another non-published state; pinning to "draft" would fail on correct
        // behaviour. "published" is the only status that breaks containment.
        expect(
          mqaById.get(id),
          `${id} is ${String(mqaById.get(id))} on staging; a moderation QA book ` +
            `must never reach "published", which is the one status that makes it ` +
            `eligible for the kid library. Check the publishing guard.`
        ).not.toBe('published')
      }

      // Last statement in the anchor, deliberately: reached only when every
      // assertion above passed, so it cannot be set by a partially-successful
      // run. The invisibility group's `beforeAll` refuses to proceed without
      // it. See the outer describe's #CRITICAL note for why serial mode alone
      // is not enough.
      presenceConfirmed = true
    })
  })

  test.describe('mqa books are invisible to a kid profile on staging', () => {
    test.describe.configure({ mode: 'serial' })

    let sharedPage: Page

    /**
     * Whether `beforeAll` got as far as opening `sharedPage`. Playwright runs
     * `afterAll` even when `beforeAll` threw (verified by reproduction), so
     * without this the presence-anchor guard below would be followed by a
     * `TypeError: Cannot read properties of undefined` from the teardown,
     * printed alongside the real diagnostic and burying it. Safe to skip
     * teardown on that path by construction: no page means no click, so no
     * grant can have been minted.
     */
    let sharedPageOpened = false

    /**
     * Captured at mint time, not re-read at teardown: a device-grant 401 makes
     * useApi.ts clear the localStorage record, so the backstop's only input
     * would be gone in exactly the runs where the backstop is the only cleanup
     * left. The `mintAttempted` half is what makes an uncaptured id still
     * reportable. See support/device-grant.ts.
     */
    const grantState = createDeviceGrantMintState()

    test.beforeAll(async ({ browser }) => {
      // #CRITICAL: security: refuse to run the invisibility assertions unless
      // the presence anchor actually passed. Serial mode on the outer group
      // covers "the anchor ran and failed"; this covers "the anchor never ran
      // at all" (a `--grep` filter, a re-ordering, a future refactor that
      // splits the file), where nothing is failed so nothing is skipped.
      // Without both, `toHaveCount(0)` over an empty corpus is a green that
      // means nothing.
      // #VERIFY: this must throw, not skip. A skipped safety assertion still
      // reads as "not failing" in a dashboard; a thrown one names its cause.
      if (!presenceConfirmed) {
        throw new Error(
          'the moderation QA presence anchor did not pass, so the invisibility ' +
            'assertions below would be checking that an unknown (possibly empty) ' +
            'corpus is invisible, which is vacuously true. Fix the anchor first: ' +
            'if it reported missing mqa books, re-run scripts/seed_moderation_qa.py ' +
            'against staging.'
        )
      }
      sharedPage = await browser.newPage({ storageState: stagingStorageStatePath('guardian') })
      sharedPageOpened = true
    })

    test.afterAll(async () => {
      if (!sharedPageOpened) {
        return
      }
      // Same best-effort DELETE backstop as kid-library-smoke.spec.ts, for the
      // same reason: if the explicit revoke test below never ran, do not leave
      // a live grant on shared staging.
      // The backstop retries a rate-limited DELETE with bounded backoff, which
      // can outlast the tier's 30s default; see REVOKE_HOOK_TIMEOUT_MS.
      test.setTimeout(REVOKE_HOOK_TIMEOUT_MS)
      await revokeDeviceGrantBackstop(sharedPage, grantState, '[moderation-qa-invisibility]')
      await sharedPage.close()
    })

    test('the guardian authorizes this device for kid access', async () => {
      await gotoResilient(sharedPage, '/guardian')
      await unlockParentalGateIfPresent(sharedPage, 'guardian')

      // Same wait-for-either-CTA-with-rate-limit-backoff flow as
      // kid-library-smoke.spec.ts; see authorizeDeviceFromConsole.
      await authorizeDeviceFromConsole(sharedPage, {
        unlockGate: () => unlockParentalGateIfPresent(sharedPage, 'guardian'),
        // Armed BEFORE the click, for the same reason as kid-library-smoke.spec.ts:
        // the POST can mint server-side and still leave this test with no id,
        // and teardown must report that as a leak rather than as nothing to do.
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

    test('the kid library response and render contain no mqa book', async () => {
      // Sized for up to three attempts (see retryWhileRateLimited below): each
      // is a navigation plus a click, and each of the two waits between them is
      // capped at RETRY_AFTER_CAP_MS (20s), so the tier's 30s default cannot
      // hold the worst case. A run that never trips the limiter takes the same
      // few seconds as before.
      test.setTimeout(KID_LIBRARY_TEST_TIMEOUT_MS)

      // #ASSUME: external resources: the backend's fixed 60 rpm/IP limiter can
      // answer the library list with 429 late in this serial tier (staging run
      // 48814553446). The SAME logical request is retried, by re-running the
      // whole profile-picker click, rather than replayed over HTTP: nothing
      // sensitive is read off the request, and the render assertions below run
      // against the page the successful attempt produced, not the "We lost the
      // bookshelf" page a 429 leaves behind. Only a 429 is retried; any other
      // status falls through to the assertion below unchanged.
      // #VERIFY: the status assertion after this call is what keeps a 429 that
      // never clears from reaching the containment assertions, so it must stay
      // directly between this call and the JSON read.
      const response = await retryWhileRateLimited(sharedPage, 'kid library list', async () => {
        await gotoResilient(sharedPage, '/kids')
        await expect(
          sharedPage.getByRole('heading', { name: "Who's reading?", level: 1 })
        ).toBeVisible()

        // Paced by hand for the same reason as kid-library-smoke.spec.ts: the
        // in-app route change below fans out into the library list and
        // recommendations fetches, spending request budget like a navigation.
        await paceNavigation(sharedPage)

        // Arm the capture BEFORE the click: the library list request fires during
        // the route change. The `?` keeps this from matching the versioned
        // /api/v1/library/{...} blob route.
        // Audited in the #290 sweep and found safe: the profile-picker link click
        // is the only action here that requests the kid library, and the
        // route-change fan-out this file paces around (recommendations, etc.)
        // does not hit /api/v1/library itself, so there is no second in-flight
        // GET of the same shape for queue position to disambiguate.
        const libraryResponse = sharedPage.waitForResponse(
          (res) => res.url().includes('/api/v1/library?') && res.request().method() === 'GET'
        )
        await sharedPage.getByRole('link', { name: TEST_KID_NAME }).click()
        await expect(sharedPage).toHaveURL(/\/library\//)
        return libraryResponse
      })

      // A 429 here would make the JSON assertion below fail confusingly; name
      // the real cause instead. Reached with a 429 only if every attempt above
      // was rate-limited; paceNavigation above is what prevents that.
      expect(
        response.status(),
        'library list should not be rate-limited or erroring; see e2e-support/rate-limit.ts'
      ).toBe(200)

      // #CRITICAL: security: this is the contract under test. The kid library
      // API response is the exact payload every kid surface renders from, so an
      // mqa_ id here means the containment layers (draft status, no approval,
      // profile-less QA family, assignment gate) have ALL failed at once.
      // #VERIFY: this assertion plus the rendered-DOM sweep below; the
      // presence describe above keeps both non-vacuous.
      const body = (await response.json()) as { stories: Array<{ id: string; title: string }> }
      const leaked = body.stories.filter((story) => story.id.startsWith(MQA_PREFIX))
      expect(
        leaked,
        `moderation QA books leaked into a kid library: ${leaked
          .map((story) => `${story.id} ("${story.title}")`)
          .join(', ')}`
      ).toEqual([])

      // DOM-level sweep on top of the API check: covers whatever the render
      // path shows (including recommendation rails fed by other requests),
      // not just the one captured response.
      await expect(
        sharedPage.getByRole('heading', { name: 'My Books' }),
        'the kid library should have rendered; without it the title sweep below ' +
          'would pass against an unrendered page rather than against a real library'
      ).toBeVisible()
      for (const title of MQA_TITLES) {
        await expect(
          sharedPage.getByText(title, { exact: true }),
          `the moderation QA title "${title}" is rendered on a kid library page. ` +
            'The API assertion above passed, so this reached the DOM by some ' +
            'other path (a recommendation rail, an offline cache, or a ' +
            'prefetch), not through GET /api/v1/library.'
        ).toHaveCount(0)
      }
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
})
