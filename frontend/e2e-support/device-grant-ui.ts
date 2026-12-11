import { expect, type Page } from '@playwright/test'

import {
  assertPositiveAttempts,
  backoffDelayMs,
  gotoResilient,
  RATE_LIMIT_ALERT,
  rethrowUnlessTimeout,
} from './rate-limit'

/**
 * Guardian-console device-grant UI interactions shared by every live tier.
 *
 * Lives here rather than in `e2e-staging/support/device-grant.ts` because the
 * prod tier drives the same console with the same copy; that module is scoped
 * to staging-only teardown. Three specs already carried a byte-identical copy
 * of this interaction (kid-library-smoke, moderation-qa-invisibility,
 * e2e-prod/kid-device-grant), and all three were wrong in the same way, which
 * is the argument for one implementation rather than three.
 */

const GUARDIAN_CONSOLE_PATH = '/guardian'

/**
 * Bounded wait for the console to settle into either of its device-section
 * states (a grant CTA, or the rate-limit advisory) before deciding what to do.
 *
 * #ASSUME: timing: the console's mount fetches (`/v1/me` plus the device-grant
 * lookup) resolve within 10s on the live tiers. A 429 on either replaces the
 * data region with an advisory alert, so a wait that outlives this budget with
 * neither a CTA nor an advisory is treated like a rate limit (reload and
 * retry) rather than as a missing button.
 * #VERIFY: a failure naming "never showed" below, with no rate-limit alert in
 * the trace, means this budget is too small for a slow backend, not that the
 * console lost its CTA.
 */
const CONSOLE_READY_TIMEOUT_MS = 10_000

/**
 * Budget for the post-confirm wait on the revoke outcome.
 *
 * #ASSUME: timing: a device-grant revoke round-trips within 15s on the live
 * tiers. Playwright's 5s default is not enough: the wait is network-bound, and
 * this confirm is the LAST action of the last spec in a tier that signs in five
 * times from a single runner IP, so it competes with the 60 rpm/IP limiter.
 * Observed flaking at 5s on staging run 30775018054 and passing on retry.
 * #VERIFY: re-run the staging tier and re-check this budget after any change to
 * the limiter, to revoke latency, or to how many times the tier signs in. Raise
 * it only for a revoke that is SLOW. A revoke that FAILS renders the console's
 * error banner instead, and no timeout can fix that; issue #571 tracks a
 * first-attempt revoke failure that presents exactly that way.
 */
const DEVICE_REVOKE_TIMEOUT_MS = 15_000

/**
 * Removes this device's grant from the guardian console, through the two-step
 * flow the console actually implements.
 *
 * #CRITICAL: security: removal is deliberately guarded by a confirmation
 * dialog (ConsolePage.tsx, `confirmingRemove`), because a misclick locks kids
 * out of reading until a guardian re-authorizes. The danger button only opens
 * that dialog; `removeFromThisDevice()` runs from the dialog's "Remove device"
 * action. Every caller previously clicked the danger button and asserted the
 * first-run CTA immediately, so the dialog sat open, the console kept
 * rendering its authorized branch, and the assertion failed with
 * "element(s) not found" pointing at the CTA rather than at the missing
 * confirm. Assert the dialog, then confirm through it.
 * #VERIFY: ConsolePage.test.tsx "asks for confirmation before removing the
 * device grant" is the unit-level statement of the same contract; if that copy
 * changes, both it and this helper must change together.
 *
 * The confirm click is scoped to the dialog rather than to the page, so it
 * cannot resolve against any "Remove device" control that is outside the
 * confirmation; a regression that rendered the action while the dialog failed
 * to open would then fail at the confirm instead of clicking through. Scoping
 * also subsumes the separate heading assertion it replaces: matching
 * `getByRole('dialog', { name })` proves both that the dialog element rendered
 * and that Dialog.tsx's `aria-labelledby` still resolves to the title heading,
 * where asserting the heading alone proved only that the text exists somewhere
 * on the page. Grafted from the parallel fix in #568, now closed as a
 * duplicate of this PR.
 *
 * The console clears the local grant only after the server DELETE succeeds, so
 * the first-run CTA returning proves the revoke landed on the backend rather
 * than only in the browser. That makes the post-confirm wait network-bound;
 * see DEVICE_REVOKE_TIMEOUT_MS for its budget and the assumption behind it.
 *
 * A failed revoke leaves `deviceStatus === 'error'`, which renders an error
 * banner while the console keeps its authorized branch. Racing the two states
 * rather than waiting only for the CTA means a backend revoke failure is
 * reported as itself instead of as a timeout on an unrelated button.
 *
 * @param page - A page already on `/guardian` with the AdultGate cleared.
 */
export async function removeDeviceFromConsole(page: Page): Promise<void> {
  await page.getByRole('button', { name: 'Remove from this device' }).click()
  const confirm = page.getByRole('dialog', { name: 'Remove this device?' })
  await expect(confirm).toBeVisible()
  await confirm.getByRole('button', { name: 'Remove device', exact: true }).click()

  const cta = page.getByRole('button', { name: 'Set up this device for your kids' })
  const revokeFailed = page.getByText(/That didn.t work\. Check your connection/)
  await expect(cta.or(revokeFailed).first()).toBeVisible({
    timeout: DEVICE_REVOKE_TIMEOUT_MS,
  })
  await expect(
    revokeFailed,
    'the console reported a failed device-grant revoke; the grant is still live ' +
      'on the backend and the afterAll backstop is now the only thing that will ' +
      'clean it up'
  ).not.toBeVisible()
  await expect(cta).toBeVisible()
}

export interface AuthorizeDeviceOptions {
  /**
   * Clears the tier's AdultGate / parental-gate challenge if the page landed on
   * it. Called after every reload this helper performs, because a reload can
   * land back on the gate. Passed in rather than imported because the staging
   * and prod tiers each own their own credentials-aware implementation.
   */
  unlockGate: () => Promise<void>
  /**
   * Runs immediately BEFORE the click that mints the grant, and only once a
   * grant button is actually present. Specs that track leaked grants use it to
   * arm `DeviceGrantMintState.mintAttempted`: the POST can mint server-side and
   * still leave the spec with no id, so the arming must precede the click and
   * must not fire on a retry that never reached it.
   */
  onBeforeMint?: () => void
  /** Total tries (first load plus reloads) before giving up. Defaults to 3. */
  maxAttempts?: number
}

/**
 * Mints a device grant from the guardian console, whichever CTA it renders.
 *
 * The console shows "Set up this device for your kids" on first run and
 * "Re-authorize this device" when a grant already exists (for example one
 * leaked by an interrupted earlier run); both call the same `authorizeDevice()`
 * and both mint a fresh grant, so the caller does not care which is present.
 *
 * #CRITICAL: timing: the CTA must be WAITED for, not sampled. The previous
 * implementation decided with an immediate `isVisible()` on the first-run
 * button and fell through to a blocking click on "Re-authorize this device"
 * whenever it was false. `isVisible()` does not wait, so on a console that had
 * not rendered its data yet (or that rendered the rate-limit advisory in place
 * of it, which the 60 rpm/IP limiter makes routine at this point in a serial
 * tier) the first-run button read "not visible", the fallback click targeted a
 * button that was never going to exist, and the test hung for its whole
 * timeout on an unrelated name. Observed on staging in
 * kid-library-smoke.spec.ts and moderation-qa-invisibility.spec.ts.
 * #VERIFY: if this still times out, check the trace for a RATE_LIMIT_ALERT
 * that survived `maxAttempts` reloads; that is a saturated limiter window, not
 * a selector problem (see MIN_NAV_GAP_MS in rate-limit.ts).
 *
 * Each pass waits, bounded, for EITHER CTA or the advisory. A CTA wins even if
 * an advisory is also showing. With only the advisory (or nothing) on screen it
 * backs off with `backoffDelayMs`, reloads through `gotoResilient` (which also
 * paces the navigation), clears the gate again, and retries. It does not
 * invent its own pacing.
 *
 * @param page - A page already on `/guardian` with the gate cleared.
 * @param options - See `AuthorizeDeviceOptions`.
 */
export async function authorizeDeviceFromConsole(
  page: Page,
  options: AuthorizeDeviceOptions
): Promise<void> {
  const maxAttempts = options.maxAttempts ?? 3
  assertPositiveAttempts(maxAttempts, 'authorizeDeviceFromConsole')

  const setUp = page.getByRole('button', { name: 'Set up this device for your kids' })
  const reauthorize = page.getByRole('button', { name: 'Re-authorize this device' })
  const cta = setUp.or(reauthorize).first()
  const advisory = page.getByRole('alert').filter({ hasText: RATE_LIMIT_ALERT }).first()

  for (let attempt = 1; attempt <= maxAttempts; attempt++) {
    await cta
      .or(advisory)
      .first()
      .waitFor({ state: 'visible', timeout: CONSOLE_READY_TIMEOUT_MS })
      .catch(rethrowUnlessTimeout)

    if (await cta.isVisible()) {
      options.onBeforeMint?.()
      // Only one of the two buttons can render at a time (ConsolePage.tsx
      // branches on the device status), so this resolves to a single element.
      // `isVisible()` here is a point read made right after the wait above
      // proved a CTA exists, not the unwaited guess it used to be.
      if (await setUp.isVisible()) {
        await setUp.click()
      } else {
        await reauthorize.click()
      }
      return
    }

    if (attempt === maxAttempts) {
      throw new Error(
        `the guardian console never showed a device-grant button after ${maxAttempts} ` +
          'attempts; it was rate-limited or had not rendered its device section. ' +
          'Check the run for unpaced navigations before blaming the console.'
      )
    }
    await page.waitForTimeout(backoffDelayMs(attempt))
    await gotoResilient(page, GUARDIAN_CONSOLE_PATH)
    await options.unlockGate()
  }
}
