import { expect, type Locator, type Page } from '@playwright/test'

import {
  assertPositiveAttempts,
  backoffDelayMs,
  gotoResilient,
  RATE_LIMIT_ALERT,
  rateLimitDelayMs,
  RETRY_AFTER_CAP_MS,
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
 * Budget for the post-click wait on the mint outcome.
 *
 * #ASSUME: timing: a device-grant mint POST (plus the superseded-grant revoke
 * on a re-authorize) round-trips within 15s on the live tiers. It is network
 * bound and runs late in a serial tier that signs in from one runner IP, so it
 * competes with the 60 rpm/IP limiter. Playwright's 5s default covered the
 * whole mint and failed twice on staging run 48748746578
 * (moderation-qa-invisibility) while the identical assertion passed in 2.8s in
 * kid-library-smoke. No trace exists to confirm why (traces are off on
 * purpose, the repo is public), so `awaitDeviceAuthorized` also names the
 * outcome it saw.
 * #VERIFY: if `awaitDeviceAuthorized` reports neither outcome within this
 * budget, the mint is slow, not failed; raise it only after checking mint
 * latency. A failure that names the error banner or the rate-limit advisory is
 * a backend or limiter problem that no timeout can fix.
 */
const DEVICE_MINT_TIMEOUT_MS = 15_000

/** Poll interval for the mint-outcome race; short because each read is a point read. */
const MINT_OUTCOME_POLL_MS = 100

/**
 * The console's inline failure copy for a failed authorize or revoke
 * (ConsolePage.tsx: `deviceStatus === 'error'` renders an ErrorBanner with
 * "That didn't work. Check your connection and try again."). Both device
 * actions share the one banner.
 * #VERIFY: ConsolePage.tsx must keep this copy in step with the pattern.
 */
const DEVICE_ACTION_FAILED = /That didn.t work\. Check your connection/

export interface RemoveDeviceOptions {
  /**
   * Clears the tier's AdultGate / parental-gate challenge if the page landed on
   * it. Called after every reload this helper performs, because a reload can
   * land back on the gate. Passed in for the same reason as
   * `AuthorizeDeviceOptions.unlockGate`: each tier owns its own
   * credentials-aware implementation.
   */
  unlockGate: () => Promise<void>
  /**
   * Total looks for the remove button (first look plus reloads) in one
   * reveal pass before giving up. Defaults to 3.
   */
  maxAttempts?: number
  /**
   * Total remove-and-confirm click attempts when the revoke itself comes back
   * as the console's failure banner (a 429 on the DELETE). Defaults to 3.
   */
  maxClickAttempts?: number
}

/**
 * Per-test timeout every caller of `removeDeviceFromConsole` must set.
 *
 * #CRITICAL: timing: sized from the helper's worst case, not its typical one.
 * Worst case, in seconds, with the caller's own navigation first:
 *   - caller's pace + `gotoResilient` + gate unlock before the call: ~25
 *   - first reveal pass (3 looks x 10s CONSOLE_READY_TIMEOUT_MS, backoffs of
 *     2s + 4s, two `gotoResilient` reloads at ~25s each): ~86
 *   - 3 click attempts, each waiting up to DEVICE_REVOKE_TIMEOUT_MS (15s) for
 *     the outcome, plus 2 waits of RETRY_AFTER_CAP_MS (20s) between them: ~85
 *   - final assertions and the caller's localStorage read: ~5
 * That sums to ~201s; 240s leaves ~39s of margin (about one more reload) for a
 * slow runner. The typical run is a few seconds; a limiter hit on the DELETE
 * costs ~20s per retry. Playwright's tier defaults (30s staging, 45s prod)
 * cannot hold even one backoff.
 * #VERIFY: re-derive this whenever CONSOLE_READY_TIMEOUT_MS,
 * DEVICE_REVOKE_TIMEOUT_MS, RETRY_AFTER_CAP_MS or either attempt default
 * changes, and keep it under the staging job's `timeout-minutes`.
 */
export const REMOVE_DEVICE_TEST_TIMEOUT_MS = 240_000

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
 * #CRITICAL: timing: the remove button must be WAITED for, bounded, and a
 * rate-limited console must be retried rather than clicked blind. The button
 * only renders once the console's mount fetches (`/v1/me` plus the device-grant
 * lookup) succeed; the backend's fixed 60 rpm/IP limiter answers either with a
 * 429 late in a serial tier, and the console then renders the rate-limit
 * advisory in place of the device section. A bare `click()` on the missing
 * button burned the whole 30s test timeout (staging run 48890352628, in both
 * kid-library-smoke and moderation-qa-invisibility) and left the grant to the
 * afterAll backstop. Each pass waits for EITHER the button or the advisory; the
 * button wins. With only the advisory (or nothing) on screen it backs off with
 * the capped `rateLimitDelayMs`, reloads through `gotoResilient` (which also
 * paces the navigation), clears the gate again, and looks again, up to
 * `maxAttempts` passes, then throws an outcome-named error.
 *
 * #CRITICAL: timing: the DELETE behind the confirm click is rate-limited too.
 * Once the button was found, staging run 48900729555 clicked through and the
 * app's own DELETE was answered 429, so the console rendered its failure banner
 * and the helper threw while the grant stayed live. The short console backoffs
 * (2s, 4s) cannot clear a 60s sliding window; the backstop in the same run
 * cleared it with a single RETRY_AFTER_CAP_MS (20s) pause. So a failure banner
 * after the confirm is treated as a retryable limiter outcome: wait
 * RETRY_AFTER_CAP_MS, then repeat the flow (a failed revoke leaves the grant
 * live and the console on its authorized branch, and the revoke is idempotent,
 * so repeating is safe), up to `maxClickAttempts` clicks in total. If the
 * confirm dialog is still open the retry only re-clicks the confirm; otherwise
 * it re-runs the reveal pass above, which reloads and re-unlocks the console
 * when the button is gone. Every attempt failing throws an outcome-only error
 * naming the attempt count.
 * #VERIFY: if all attempts still show the banner, the DELETE failed for a
 * reason a pause cannot fix (a 5xx, or a window saturated end to end); do not
 * raise `maxClickAttempts` before checking the backend. Callers must set
 * `test.setTimeout(REMOVE_DEVICE_TEST_TIMEOUT_MS)`, whose arithmetic assumes
 * the defaults here.
 *
 * @param page - A page already on `/guardian` with the AdultGate cleared.
 * @param options - See `RemoveDeviceOptions`.
 */
export async function removeDeviceFromConsole(
  page: Page,
  options: RemoveDeviceOptions
): Promise<void> {
  const maxClickAttempts = options.maxClickAttempts ?? 3
  assertPositiveAttempts(maxClickAttempts, 'removeDeviceFromConsole')

  const removeButton = page.getByRole('button', { name: 'Remove from this device' })
  const confirm = page.getByRole('dialog', { name: 'Remove this device?' })
  const cta = page.getByRole('button', { name: 'Set up this device for your kids' })
  const revokeFailed = page.getByText(DEVICE_ACTION_FAILED)

  for (let click = 1; click <= maxClickAttempts; click++) {
    // After a failed revoke the dialog may still be open; if so, only the
    // confirm needs repeating. Otherwise (first pass, or the dialog closed)
    // find the button again, reloading if the console lost it.
    if (!(await confirm.isVisible())) {
      await revealRemoveButton(page, removeButton, options)
      await removeButton.click()
      await expect(confirm).toBeVisible()
    }
    await confirm.getByRole('button', { name: 'Remove device', exact: true }).click()

    await expect(cta.or(revokeFailed).first()).toBeVisible({
      timeout: DEVICE_REVOKE_TIMEOUT_MS,
    })
    if (!(await revokeFailed.isVisible())) break

    if (click === maxClickAttempts) {
      throw new Error(
        `the console reported a failed device-grant revoke on all ${maxClickAttempts} ` +
          'attempts; the grant is still live on the backend and the afterAll backstop ' +
          'is now the only thing that will clean it up'
      )
    }
    await page.waitForTimeout(RETRY_AFTER_CAP_MS)
  }

  await expect(
    revokeFailed,
    'the console reported a failed device-grant revoke; the grant is still live ' +
      'on the backend and the afterAll backstop is now the only thing that will ' +
      'clean it up'
  ).not.toBeVisible()
  await expect(cta).toBeVisible()
}

/**
 * Waits for the console's remove button, reloading through the rate limiter's
 * advisory. Returns once the button is visible; throws an outcome-only error
 * after `options.maxAttempts` (default 3) looks. See `removeDeviceFromConsole`
 * for the timing rationale.
 */
async function revealRemoveButton(
  page: Page,
  removeButton: Locator,
  options: RemoveDeviceOptions
): Promise<void> {
  const maxAttempts = options.maxAttempts ?? 3
  assertPositiveAttempts(maxAttempts, 'removeDeviceFromConsole')
  const advisory = page.getByRole('alert').filter({ hasText: RATE_LIMIT_ALERT }).first()

  for (let attempt = 1; attempt <= maxAttempts; attempt++) {
    await removeButton
      .or(advisory)
      .first()
      .waitFor({ state: 'visible', timeout: CONSOLE_READY_TIMEOUT_MS })
      .catch(rethrowUnlessTimeout)

    if (await removeButton.isVisible()) return

    if (attempt === maxAttempts) {
      // Outcome vocabulary only: no DOM text, URLs, or tokens.
      const outcome = (await advisory.isVisible())
        ? 'the rate-limit advisory was showing'
        : 'neither the remove button nor the rate-limit advisory rendered'
      throw new Error(
        `the guardian console never showed the remove-device button after ${maxAttempts} ` +
          `attempts (${outcome}); the device grant is still live and the afterAll ` +
          'backstop is now the only cleanup. Check the run for unpaced navigations ' +
          'before blaming the console.'
      )
    }
    await page.waitForTimeout(rateLimitDelayMs(attempt, null))
    await gotoResilient(page, GUARDIAN_CONSOLE_PATH)
    await options.unlockGate()
  }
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

/**
 * Waits for the outcome of the mint that `authorizeDeviceFromConsole` just
 * started, and reports a failed outcome as itself.
 *
 * `authorizeDeviceFromConsole` returns as soon as the CTA click is dispatched,
 * so the mint POST is still in flight. Asserting the "Hand device to a child"
 * button with the 5s default folded the whole network round trip into one
 * opaque timeout. This races three outcomes inside DEVICE_MINT_TIMEOUT_MS:
 * the hand-off button (success), the rate-limit advisory, and the console's
 * authorize-failure banner (`deviceStatus === 'error'`). The two failures
 * throw an Error naming which one occurred, so a public CI log distinguishes a
 * limiter hit from a failed mint from a slow mint without a trace.
 *
 * The error banner is checked first: a failed re-authorize leaves the PREVIOUS
 * grant's button on screen (re-enabled once the status leaves `busy`), so the
 * button alone would read as success. The button must also be ENABLED, because
 * on a re-authorize the stale grant renders it immediately, disabled while the
 * new mint is busy.
 *
 * Messages carry the outcome name only: no tokens, URLs, or DOM text.
 *
 * @param page - The page `authorizeDeviceFromConsole` just clicked on.
 */
export async function awaitDeviceAuthorized(page: Page): Promise<void> {
  const handOff = page.getByRole('button', { name: 'Hand device to a child' })
  const failed = page.getByText(DEVICE_ACTION_FAILED).first()
  const advisory = page.getByRole('alert').filter({ hasText: RATE_LIMIT_ALERT }).first()

  const deadline = Date.now() + DEVICE_MINT_TIMEOUT_MS
  do {
    if (await failed.isVisible()) {
      throw new Error(
        'the device-grant mint failed: the console showed its authorize-failure ' +
          'banner ("That didn\'t work. Check your connection and try again.")'
      )
    }
    if (await advisory.isVisible()) {
      throw new Error(
        'the device-grant mint was rate-limited: the console showed the rate-limit ' +
          'advisory instead of the hand-off button'
      )
    }
    if ((await handOff.isVisible()) && (await handOff.isEnabled())) return
    await page.waitForTimeout(MINT_OUTCOME_POLL_MS)
  } while (Date.now() < deadline)

  throw new Error(
    `neither the hand-off button, the rate-limit advisory, nor the authorize-failure ` +
      `banner showed within ${DEVICE_MINT_TIMEOUT_MS}ms of the grant click; the mint ` +
      'POST is slow or never completed'
  )
}
