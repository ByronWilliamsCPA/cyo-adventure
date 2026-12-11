import { appendFile, mkdir, readFile } from 'node:fs/promises'
import path from 'node:path'

import type { Page } from '@playwright/test'

import { rateLimitDelayMs } from '../../e2e-support/rate-limit'
import { TOKEN_STORAGE_KEY } from '../../src/auth/tokenStorageKey'

/**
 * Device-grant teardown helpers shared by the tier's two grant-writing specs
 * (kid-library-smoke and moderation-qa-invisibility).
 *
 * Both specs mint exactly one grant and revoke it in a final test, with an
 * `afterAll` backstop for the case where that test never runs. Serial mode
 * makes that case the NORMAL one on failure: a failing test skips the rest of
 * its describe, so the explicit revoke is precisely what does not happen when
 * something goes wrong.
 *
 * #CRITICAL: security: the backstop must not depend on state the failure path
 * destroys. Both specs previously re-read `localStorage['device_grant']` at
 * teardown to find the id, but `useApi.ts`'s response interceptor calls
 * `clearDeviceGrant()` on any device-grant 401, so a grant the backend refuses
 * has already had its client record erased by the time `afterAll` runs. The
 * two conditions therefore coincided exactly: the backstop no-opped in every
 * run where it was the only cleanup left, silently accumulating live 90-day
 * kid-access credentials on shared staging.
 * #VERIFY: capture the id at mint time via `readPersistedGrantId` into the
 * spec's `DeviceGrantMintState` and pass that state to
 * `revokeDeviceGrantBackstop`, which treats a null id, an uncaptured id, and
 * a missing guardian token as reportable outcomes rather than as nothing to do.
 *
 * #CRITICAL: security: a failed revoke used to be observable only through a
 * `console.warn` line. Playwright's serial-block retry spawns a fresh worker
 * process on the first failure, so a failed first attempt leaks its own
 * grant, the retry mints and cleanly revokes a NEW one, and the file reports
 * "flaky" rather than "failed": the job exits 0 and the console line is
 * never read by anything. Every path that leaves a grant live now also
 * appends a machine-readable record to `test-results/leaked-device-grants.jsonl`
 * (see `recordLeakedGrant` below), which `.github/workflows/e2e-staging.yml`
 * reads in a dedicated `if: always()` step and fails the job on.
 * #VERIFY: seed that file locally and confirm the workflow's leak-check step
 * exits non-zero; confirm it exits zero on a run that produced no file.
 *
 * #CRITICAL: security: this ledger is SELF-REPORTED teardown state, so it can
 * only describe runs where teardown actually ran. A worker killed after the
 * mint (OOM, browser crash, "Worker process exited unexpectedly"), an
 * `afterAll` that blows the 30s tier timeout before reaching
 * `recordLeakedGrant`, and the fail-open inside `recordLeakedGrant` itself all
 * leave a live grant and no ledger line.
 * #VERIFY: the ledger is the DIAGNOSTIC (it names which spec leaked, which no
 * external check can tell you) and must never be the only signal. The
 * authoritative backstop is the post-run sweep in
 * `e2e-staging-sweep/device-grant-sweep.spec.ts`, which asks staging itself
 * whether the test family holds any active grant. Keep both.
 */

/** Shape persisted by the frontend under `localStorage['device_grant']`. */
const DEVICE_GRANT_KEY = 'device_grant'

/**
 * Append-only leak ledger, one JSON object per line.
 *
 * #CRITICAL: external resource: this path must land exactly where the CI
 * leak-check step reads it, or a leak is recorded somewhere nothing looks and
 * the gate fails open to "no leaks". Playwright resolves a config's default
 * `outputDir` relative to the CONFIG FILE's directory, NOT to `process.cwd()`;
 * the two only coincide when the tier is launched from `frontend/` (which the
 * workflow does via `working-directory: ./frontend`, and a repo-root
 * invocation does not). Deriving it from this module's own location tracks
 * Playwright's rule instead of the caller's shell: this file lives at
 * `frontend/e2e-staging/support/`, so `../..` is `frontend/`, the directory
 * holding `playwright.e2e-staging.config.ts`.
 * #VERIFY: if the config file or this module ever moves, re-derive the `../..`
 * hops together; `npm run test:e2e:staging` from the repo root must still put
 * the ledger under `frontend/test-results/`.
 */
const LEAK_LOG_PATH = path.resolve(
  import.meta.dirname,
  '../../test-results/leaked-device-grants.jsonl'
)

/**
 * Fixed-vocabulary `detail` for the case where a mint happened but its id was
 * never captured. Deliberately actionable: with no id there is nothing to
 * DELETE, so the only remedy is a human (or the post-run sweep) looking at the
 * test family's device-grant list.
 */
const UNCAPTURED_MINT_DETAIL =
  'a device grant was minted but its id was never captured, so teardown had ' +
  'nothing to revoke; sweep the staging test family device-grant list by hand'

/**
 * Where the guardian's Playwright storage state lives on disk (written once by
 * `e2e-staging/auth.setup.ts`, restored into `sharedPage` by both grant-writing
 * specs). A module constant rather than a parameter: the backstop only ever
 * needs the guardian, and the path is derived from this repo's own layout.
 * Spelled out as a literal path from this module's own location, the same
 * shape as LEAK_LOG_PATH above, rather than through `stagingStorageStatePath`:
 * the `security/detect-non-literal-fs-filename` rule only accepts an fs read
 * whose path it can see is not caller input, and a helper call hides that.
 * #VERIFY: this must equal `stagingStorageStatePath('guardian')` in
 * `./auth-storage.ts` (`<frontend>/e2e-staging/.auth/guardian.json`); change
 * both together if that layout ever moves.
 */
const GUARDIAN_STORAGE_STATE_PATH = path.resolve(import.meta.dirname, '../.auth/guardian.json')

/**
 * Pulls the guardian bearer out of a parsed storage-state document, or null.
 * Defensive about shape because the file is an artifact on disk, not a typed
 * API: anything that is not the expected `origins[].localStorage[]` layout
 * yields null rather than throwing.
 */
function extractAuthToken(state: unknown): string | null {
  if (typeof state !== 'object' || state === null) return null
  const origins = (state as { origins?: unknown }).origins
  if (!Array.isArray(origins)) return null
  for (const origin of origins as unknown[]) {
    const entries = (origin as { localStorage?: unknown } | null)?.localStorage
    if (!Array.isArray(entries)) continue
    for (const entry of entries as unknown[]) {
      const item = entry as { name?: unknown; value?: unknown } | null
      if (
        item?.name === TOKEN_STORAGE_KEY &&
        typeof item.value === 'string' &&
        item.value.length > 0
      ) {
        return item.value
      }
    }
  }
  return null
}

/**
 * Reads the guardian bearer from the storage-state file on the Node side, or
 * null when the file is absent, unreadable, or carries no token. Never throws
 * and never logs: the caller treats null as "no fallback available".
 *
 * #CRITICAL: security: this is the backstop's second token source. The first
 * (the page's localStorage `auth_token`) is destroyed by the very failures the
 * backstop exists for: staging run 48890352628 timed out on the console, found
 * NO `auth_token` in the page at teardown, and leaked a live 90-day grant that
 * had a perfectly good guardian token sitting in the storage state the page
 * was restored from. The token is returned to the caller only to be handed to
 * the in-page DELETE; it must never reach a log line, an Error message, the
 * ledger, or a test-results artifact.
 * #ASSUME: external resources: the guardian token in the file is still valid
 * at teardown (a run is minutes long against a token valid for far longer).
 * An expired one yields a 401, reported as `HTTP 401` and ledgered like any
 * other unconfirmed revoke.
 * #VERIFY: `e2e-staging/auth.setup.ts` asserts the file carries an
 * `auth_token` entry when it writes it, so a null here means the file was
 * removed or rewritten mid-run, not that setup produced a tokenless file.
 */
async function readGuardianTokenFromStorageState(): Promise<string | null> {
  try {
    return extractAuthToken(JSON.parse(await readFile(GUARDIAN_STORAGE_STATE_PATH, 'utf8')))
  } catch {
    return null
  }
}

interface LeakedGrantRecord {
  /**
   * The grant's DB row id, or null when a mint happened but the id was never
   * captured. Never a token: only the row id is safe to print into CI logs.
   */
  grantId: string | null
  specLabel: string
  detail: string
  timestamp: string
}

/**
 * Per-describe-block record of whether this spec may have left a grant live.
 *
 * Two fields rather than one nullable id, because "no mint happened" and "a
 * mint happened but produced no id" are different outcomes with the same
 * `grantId === null` shape, and only the second is a leak.
 */
export interface DeviceGrantMintState {
  /**
   * Set to true immediately BEFORE the click that mints, and back to false
   * only once the grant is known to be revoked. From the moment it is true a
   * grant may exist server-side, whether or not this process ever learns its
   * id.
   */
  mintAttempted: boolean
  /** The id captured at mint time, or null if none was captured. */
  grantId: string | null
}

/** Builds the initial "nothing minted yet" state for a describe block. */
export function createDeviceGrantMintState(): DeviceGrantMintState {
  return { mintAttempted: false, grantId: null }
}

/**
 * Records a grant this teardown could not confirm as revoked.
 *
 * #CRITICAL: external resource: the write itself must never throw. This
 * function runs inside a teardown path that is already reporting a problem;
 * a filesystem error here must not replace that signal with a new,
 * unrelated one. Both `mkdir` (directory may not exist on a fresh checkout)
 * and `appendFile` are wrapped, and any failure degrades to the existing
 * `console.warn` only, never to a thrown error.
 * #VERIFY: the CI leak-check step (`.github/workflows/e2e-staging.yml`)
 * treats a missing file as "nothing leaked", so a write failure here is
 * fail-open for that check. That fail-open is why the workflow also runs the
 * post-run sweep against staging's own device-grant list, which does not read
 * this file and therefore does not share its failure modes.
 */
async function recordLeakedGrant(record: LeakedGrantRecord): Promise<void> {
  try {
    await mkdir(path.dirname(LEAK_LOG_PATH), { recursive: true })
    await appendFile(LEAK_LOG_PATH, `${JSON.stringify(record)}\n`, 'utf8')
  } catch (err) {
    console.warn(`could not record leaked device grant to ${LEAK_LOG_PATH}: ${String(err)}`)
  }
}

/**
 * Reads the persisted grant id immediately after a mint.
 *
 * Call this from the authorize test, while the record still exists. Returns
 * null when nothing is stored or the payload carries no string id, which the
 * caller should assert on so a shape change fails loudly instead of quietly
 * disarming the backstop.
 */
export async function readPersistedGrantId(page: Page): Promise<string | null> {
  const raw = await page.evaluate((key) => window.localStorage.getItem(key), DEVICE_GRANT_KEY)
  if (raw === null) {
    return null
  }
  try {
    const grant = JSON.parse(raw) as { id?: unknown }
    return typeof grant.id === 'string' && grant.id.length > 0 ? grant.id : null
  } catch {
    return null
  }
}

/**
 * Bounds for the backstop's retry loop.
 *
 * #CRITICAL: security: the backstop is the last chance to revoke a live 90-day
 * kid-access credential, and the failure that most often strands it is the
 * backend's fixed 60 rpm/IP limiter answering the DELETE with 429 (staging run
 * 48814553446 leaked grant 2e61aa7a exactly that way, one request after a
 * test that had already tripped the same limiter). A single DELETE therefore
 * gave up at the moment the limiter was most likely to be active.
 * Retry only TRANSIENT failures (429, 502/503/504, a thrown fetch or a request
 * timeout); a 401/403 or any other 4xx is a real answer that waiting cannot
 * change, and retrying it would only delay the ledger entry.
 *
 * Budget: at most REVOKE_MAX_ATTEMPTS requests, with at most
 * REVOKE_WAIT_BUDGET_MS spent sleeping between them (each wait is the
 * server's Retry-After or an exponential backoff, capped per wait by
 * RETRY_AFTER_CAP_MS in rate-limit.ts), and each request bounded by
 * REVOKE_REQUEST_TIMEOUT_MS. Worst case is 4 x 10s + 45s = 85s, which is why a
 * caller's `afterAll` must call `test.setTimeout(REVOKE_HOOK_TIMEOUT_MS)`:
 * the tier's 30s default would otherwise kill the hook mid-retry, BEFORE
 * `recordLeakedGrant`, which is the silent path the ledger exists to close.
 * #VERIFY: keep REVOKE_HOOK_TIMEOUT_MS above attempts x request timeout +
 * wait budget + the page close that follows; both specs apply it.
 */
const REVOKE_MAX_ATTEMPTS = 4
const REVOKE_WAIT_BUDGET_MS = 45_000
const REVOKE_REQUEST_TIMEOUT_MS = 10_000

/**
 * Timeout the specs' `afterAll` hooks must set before calling
 * `revokeDeviceGrantBackstop`. Sized above the helper's worst case (85s) with
 * headroom for the ledger write and `page.close()`.
 */
export const REVOKE_HOOK_TIMEOUT_MS = 120_000

/** Result of one DELETE attempt, built inside the page. Never carries a body. */
interface RevokeOutcome {
  ok: boolean
  /** HTTP status, or 0 when no response was received. */
  status: number
  /** Non-empty only when there is no usable HTTP status to report. */
  reason: string
  /** True only for a transient failure worth another attempt. */
  retryable: boolean
  /** Raw `Retry-After` header value, or null; parsed on the Node side. */
  retryAfter: string | null
}

/** Statuses that a later attempt can plausibly turn into success. */
function isTransientStatus(status: number): boolean {
  return status === 429 || status === 502 || status === 503 || status === 504
}

/** Fixed-vocabulary description of an outcome: a reason or a status code. */
function describeOutcome(outcome: RevokeOutcome): string {
  return outcome.reason.length > 0 ? outcome.reason : `HTTP ${outcome.status}`
}

/**
 * One DELETE of the grant through the page's own origin, using the guardian
 * bearer the app keeps under `auth_token`, or `fallbackToken` (read from the
 * storage-state file) when the page no longer holds one. The fetch runs in the
 * page so it shares the app's origin; the retry policy lives on the Node side
 * so the sleeps are Playwright's, not the page's.
 *
 * The page's own token wins when both exist, as the freshest copy. The
 * fallback crosses into the page as an evaluate argument and is never logged
 * or returned: every outcome field below is a status code or a fixed string.
 */
async function attemptRevoke(
  page: Page,
  grantId: string,
  fallbackToken: string | null
): Promise<RevokeOutcome> {
  const result = await page.evaluate(
    async ([id, key, timeoutMs, tokenKey, fallback]) => {
      const token = window.localStorage.getItem(tokenKey) ?? fallback
      if (token === null) {
        return {
          ok: false,
          status: 0,
          reason: 'no guardian auth_token in localStorage or storage state',
          retryable: false,
          retryAfter: null,
        }
      }
      try {
        const res = await fetch(`/api/v1/device-grants/${id}`, {
          method: 'DELETE',
          headers: { Authorization: `Bearer ${token}` },
          signal: AbortSignal.timeout(timeoutMs),
        })
        // 404 means it is already gone, which is the desired end state.
        return {
          ok: res.ok || res.status === 404,
          status: res.status,
          reason: '',
          retryable: false,
          retryAfter: res.headers.get('retry-after'),
        }
      } catch (err) {
        // A thrown fetch (network drop, abort on the request timeout) is
        // transient. The error text is the browser's own and carries no token.
        return {
          ok: false,
          status: 0,
          reason: `DELETE threw: ${String(err)}`,
          retryable: true,
          retryAfter: null,
        }
      } finally {
        window.localStorage.removeItem(key)
      }
    },
    [
      grantId,
      DEVICE_GRANT_KEY,
      REVOKE_REQUEST_TIMEOUT_MS,
      TOKEN_STORAGE_KEY,
      fallbackToken,
    ] as const
  )
  return {
    ...result,
    retryable: result.retryable || (!result.ok && isTransientStatus(result.status)),
  }
}

/**
 * Best-effort revoke of a grant minted by this spec, for the case where the
 * explicit revoke test was skipped.
 *
 * Never throws: teardown runs after a failure has already been recorded, and
 * masking that failure with a cleanup error would hide the real cause. Every
 * path that leaves a grant live instead warns with what it knows and appends a
 * ledger record, so an operator can finish the job by hand.
 *
 * Callers' `afterAll` MUST first call `test.setTimeout(REVOKE_HOOK_TIMEOUT_MS)`:
 * a rate-limited DELETE is retried with bounded backoff (see REVOKE_MAX_ATTEMPTS),
 * which can outlast the tier's 30s default hook timeout.
 *
 * @param page - The spec's shared page, still on the app origin.
 * @param state - The describe block's mint state (see `DeviceGrantMintState`).
 * @param specLabel - Log prefix identifying the calling spec.
 */
export async function revokeDeviceGrantBackstop(
  page: Page,
  state: DeviceGrantMintState,
  specLabel: string
): Promise<void> {
  if (state.grantId === null) {
    if (!state.mintAttempted) {
      // No mint was ever started (the common case is a beforeAll sign-in
      // failure), so nothing is live and there is nothing to record.
      return
    }
    // #CRITICAL: security: a mint that happened but was never captured. The
    // POST can succeed server-side and still leave `grantId` null here: the
    // visibility assertion after the click can time out, or a device-grant
    // 401 can make useApi.ts's interceptor call `clearDeviceGrant()` before
    // `readPersistedGrantId` runs. This IS a leak and is recorded as one with
    // a null id.
    //
    // It is recorded rather than left to the mint test's own
    // `expect(readPersistedGrantId(...)).not.toBeNull()` assertion, because
    // that assertion does not fail the JOB: a failed attempt that passes on
    // retry is reported "flaky" and the run still exits 0, which is exactly
    // the retry-swallow this ledger exists to close. Relying on it here would
    // have been circular.
    // #VERIFY: the recorded id is null, so nothing can be revoked from the
    // ledger alone; the post-run sweep in `e2e-staging-sweep/` is what
    // actually proves the family is clean. Keep the two coupled.
    console.warn(
      `${specLabel} minted a device grant whose id was never captured. ` +
        `A grant may still be live on staging for the test family; ` +
        `list and revoke it manually.`
    )
    await recordLeakedGrant({
      grantId: null,
      specLabel,
      detail: UNCAPTURED_MINT_DETAIL,
      timestamp: new Date().toISOString(),
    })
    return
  }

  let outcome: RevokeOutcome = {
    ok: false,
    status: 0,
    reason: 'teardown could not run in the page context',
    retryable: false,
    retryAfter: null,
  }
  // Total time spent sleeping between attempts, kept under REVOKE_WAIT_BUDGET_MS.
  let waitedMs = 0
  // Read once, before the first attempt, so a page that lost its `auth_token`
  // still has a credential to revoke with. Null is fine: the in-page check then
  // reports the non-retryable "no token anywhere" outcome.
  const fallbackToken = await readGuardianTokenFromStorageState()
  try {
    for (let attempt = 1; attempt <= REVOKE_MAX_ATTEMPTS; attempt++) {
      outcome = await attemptRevoke(page, state.grantId, fallbackToken)
      if (outcome.ok || !outcome.retryable || attempt === REVOKE_MAX_ATTEMPTS) break
      const delay = Math.min(
        rateLimitDelayMs(attempt, outcome.retryAfter),
        REVOKE_WAIT_BUDGET_MS - waitedMs
      )
      if (delay <= 0) break
      // Outcome names and status codes only: never a header value or body.
      console.warn(
        `${specLabel} backstop device-grant revoke attempt ${attempt}/${REVOKE_MAX_ATTEMPTS} ` +
          `got ${describeOutcome(outcome)}; retrying in ${delay}ms`
      )
      waitedMs += delay
      await page.waitForTimeout(delay)
    }
  } catch {
    /* page already closed / evaluate unavailable: fall through to the warning */
  }

  if (!outcome.ok) {
    const detail = describeOutcome(outcome)
    console.warn(
      `${specLabel} backstop device-grant revoke did not confirm (${detail}). ` +
        `Device grant ${state.grantId} may still be live on staging; revoke it manually.`
    )
    // Keep this never-throwing: recordLeakedGrant already swallows its own
    // errors, so this call cannot itself introduce a new teardown failure.
    await recordLeakedGrant({
      grantId: state.grantId,
      specLabel,
      detail,
      timestamp: new Date().toISOString(),
    })
  }
}
