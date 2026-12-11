import { runInNewContext } from 'node:vm'

import { describe, expect, it } from 'vitest'

import {
  matchApi,
  matchPersonalizationValues,
  matchStorybookBlobs,
  RUNTIME_CACHING,
  type RouteMatchOptions,
} from './runtimeCaching'

const HOST = 'https://cyo-staging.example.test'

/** A Workbox-shaped match argument: the URL plus a request of the given mode. */
function matchArgs(href: string, mode: RequestMode): RouteMatchOptions {
  return { url: new URL(href), request: { mode } as Request }
}

/**
 * Resolves a request the way Workbox's Router does: routes are consulted in
 * registration order and the FIRST whose matcher returns true answers.
 */
function firstMatchingRoute(href: string, mode: RequestMode) {
  return RUNTIME_CACHING.find((route) => {
    const pattern = route.urlPattern
    if (typeof pattern !== 'function') {
      throw new TypeError('every runtime route must be a function matcher')
    }
    return Boolean(pattern(matchArgs(href, mode) as never))
  })
}

describe('runtime caching routes and top-level navigations', () => {
  it('registers only function matchers, in the documented order', () => {
    expect(RUNTIME_CACHING.map((route) => route.urlPattern)).toEqual([
      matchStorybookBlobs,
      matchPersonalizationValues,
      matchApi,
    ])
    expect(RUNTIME_CACHING.map((route) => route.handler)).toEqual([
      'CacheFirst',
      'NetworkOnly',
      'NetworkFirst',
    ])
  })

  it('lets the origin answer a navigation to the KWS return page', () => {
    // The staging failure: response.fromServiceWorker() was true for this
    // exact navigation because the catch-all /v1 route claimed it.
    const kwsReturn =
      `${HOST}/api/v1/consent/kws/return?status=%7B%22verified%22%3Atrue%7D` +
      '&externalPayload=%7B%22v%22%3A1%7D&signature=9cfe4e8e'

    expect(firstMatchingRoute(`${HOST}/api/v1/consent/kws/return`, 'navigate')).toBeUndefined()
    expect(firstMatchingRoute(kwsReturn, 'navigate')).toBeUndefined()
  })

  it('refuses navigations on every route, whatever the URL shape', () => {
    const urls = [
      `${HOST}/api/v1/consent/kws/return`,
      `${HOST}/v1/me`,
      `${HOST}/api/v1/storybooks/sb-1/versions/3`,
      `${HOST}/api/v1/storybooks/sb-1/personalization-values`,
    ]
    for (const href of urls) {
      for (const matcher of [matchStorybookBlobs, matchPersonalizationValues, matchApi]) {
        expect(matcher(matchArgs(href, 'navigate')), href).toBe(false)
      }
    }
  })

  it('still caches non-navigation API GETs on both URL shapes', () => {
    for (const href of [`${HOST}/api/v1/me`, `${HOST}/v1/me`]) {
      const route = firstMatchingRoute(href, 'cors')
      expect(route?.handler, href).toBe('NetworkFirst')
      expect(route?.options?.cacheName, href).toBe('api-cache')
    }
    // A same-origin fetch() reports 'same-origin' when the caller sets it.
    expect(firstMatchingRoute(`${HOST}/api/v1/me`, 'same-origin')?.handler).toBe('NetworkFirst')
  })

  it('keeps cross-origin matching start-anchored', () => {
    // A backend on another origin (VITE_API_URL) is matched via the full href.
    expect(
      firstMatchingRoute('https://api.example.test/v1/profiles', 'cors')?.options?.cacheName
    ).toBe('api-cache')
    // A '/v1/' that only appears later in the URL must not match.
    expect(firstMatchingRoute(`${HOST}/app/api/v1/me`, 'cors')).toBeUndefined()
    expect(firstMatchingRoute(`${HOST}/?next=https://x.test/v1/me`, 'cors')).toBeUndefined()
    // Non-http(s) schemes are not API traffic.
    expect(firstMatchingRoute('chrome-extension://abc/v1/me', 'cors')).toBeUndefined()
  })

  it('serves personalization values from the network only, ahead of the catch-all', () => {
    for (const href of [
      `${HOST}/api/v1/storybooks/sb-1/personalization-values`,
      `${HOST}/v1/storybooks/sb-1/personalization-values?profile_id=p1`,
    ]) {
      // Both this route and the catch-all match; first match must win.
      expect(matchApi(matchArgs(href, 'cors')), href).toBe(true)
      expect(firstMatchingRoute(href, 'cors')?.handler, href).toBe('NetworkOnly')
    }
  })

  it('serves immutable storybook version blobs cache-first', () => {
    for (const href of [
      `${HOST}/api/v1/storybooks/sb-1/versions/3`,
      `${HOST}/v1/storybooks/sb-1/versions/3/blob`,
    ]) {
      const route = firstMatchingRoute(href, 'cors')
      expect(route?.handler, href).toBe('CacheFirst')
      expect(route?.options?.cacheName, href).toBe('storybook-blobs')
    }
  })
})

describe('runtime caching matchers are self-contained', () => {
  it.each([
    ['matchStorybookBlobs', matchStorybookBlobs],
    ['matchPersonalizationValues', matchPersonalizationValues],
    ['matchApi', matchApi],
  ])('%s survives being serialised into sw.js and evaluated in a bare scope', (_name, matcher) => {
    // Workbox's generateSW writes a function urlPattern into sw.js via its
    // source text, so any reference to this module's scope would be a
    // ReferenceError in the worker. Evaluate the function's own source in a
    // fresh V8 context that has none of this module's bindings, then run it
    // the way the worker would.
    const rebuilt = runInNewContext(`(${matcher.toString()})`) as typeof matcher
    const blobUrl = `${HOST}/api/v1/storybooks/sb-1/versions/3`

    expect(rebuilt(matchArgs(blobUrl, 'cors'))).toBe(matcher(matchArgs(blobUrl, 'cors')))
    expect(rebuilt(matchArgs(`${HOST}/api/v1/me`, 'navigate'))).toBe(false)
  })
})

describe('api-cache cache key (per-session isolation)', () => {
  /** The api-cache route's single cacheKeyWillBeUsed plugin. */
  function cacheKeyFor(href: string, authorization: string | null): Promise<string> {
    const apiRoute = RUNTIME_CACHING.find((route) => route.urlPattern === matchApi)
    const plugin = apiRoute?.options?.plugins?.[0]
    if (!plugin?.cacheKeyWillBeUsed) {
      throw new TypeError('the api-cache route must carry a cacheKeyWillBeUsed plugin')
    }
    const headers = new Headers()
    if (authorization !== null) {
      headers.set('Authorization', authorization)
    }
    const request = { url: href, headers } as unknown as Request
    return plugin.cacheKeyWillBeUsed({ request } as never) as Promise<string>
  }

  const URL_ME = `${HOST}/api/v1/me`

  it('gives distinct sessions distinct cache entries for the same URL', async () => {
    const guardian = await cacheKeyFor(URL_ME, 'Bearer guardian-token')
    const child = await cacheKeyFor(URL_ME, 'Bearer child-token')
    expect(guardian).not.toBe(child)
  })

  it('is stable for the same session, so a repeat read still hits its own entry', async () => {
    const first = await cacheKeyFor(URL_ME, 'Bearer guardian-token')
    const second = await cacheKeyFor(URL_ME, 'Bearer guardian-token')
    expect(first).toBe(second)
  })

  it('never writes the raw bearer token into the cache key', async () => {
    const key = await cacheKeyFor(URL_ME, 'Bearer super-secret-token')
    expect(key).not.toContain('super-secret-token')
    expect(key).not.toContain('Bearer')
  })

  it('keeps the original URL and appends a 64-hex SHA-256 _auth parameter', async () => {
    const key = new URL(await cacheKeyFor(`${URL_ME}?x=1`, 'Bearer t'))
    expect(`${key.origin}${key.pathname}`).toBe(URL_ME)
    expect(key.searchParams.get('x')).toBe('1')
    expect(key.searchParams.get('_auth')).toMatch(/^[0-9a-f]{64}$/)
  })

  it('treats a request with no Authorization header as its own (anonymous) bucket', async () => {
    const anonymous = await cacheKeyFor(URL_ME, null)
    const signedIn = await cacheKeyFor(URL_ME, 'Bearer t')
    expect(anonymous).not.toBe(signedIn)
    expect(new URL(anonymous).searchParams.get('_auth')).toMatch(/^[0-9a-f]{64}$/)
  })
})
