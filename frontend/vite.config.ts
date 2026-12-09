import path from 'node:path'
import react from '@vitejs/plugin-react-swc'
import { VitePWA } from 'vite-plugin-pwa'
import { defineConfig } from 'vitest/config'

import { NAVIGATE_FALLBACK_DENYLIST } from './src/pwa/navigateFallbackDenylist'
import { RUNTIME_CACHING } from './src/pwa/runtimeCaching'

// https://vite.dev/config/
export default defineConfig({
  plugins: [
    react(),
    VitePWA({
      registerType: 'autoUpdate',
      manifest: {
        name: 'CYO Adventure',
        short_name: 'Adventure',
        description: 'Choose-your-own-adventure reader for the family library.',
        // W4.3: corrected from a leftover navy/mint pair (#1d3557/#f1faee)
        // that matched neither this app's actual light nor dark palette.
        // background_color is the install/splash-screen background, so it
        // takes the light-mode parchment surface (design-system/src/tokens.css
        // --color-parchment). theme_color is the OS install-time chrome
        // accent (a manifest has no per-color-scheme variant, unlike
        // index.html's <meta name="theme-color"> tags below), so it takes the
        // brand amber accent (--color-amber-deep) rather than the background
        // color again.
        theme_color: '#c17b2a',
        background_color: '#f8f3e8',
        display: 'standalone',
        start_url: '/',
        // Chrome suppresses the install prompt without a 192px and a 512px
        // icon plus a maskable variant, so this array is what makes the PWA
        // actually installable. PNGs live in public/ (generated from the Pip
        // mascot art in src/kid/Mascot.tsx on the design-system parchment).
        icons: [
          { src: '/pwa-icon-192.png', sizes: '192x192', type: 'image/png' },
          { src: '/pwa-icon-512.png', sizes: '512x512', type: 'image/png' },
          {
            src: '/pwa-icon-maskable-512.png',
            sizes: '512x512',
            type: 'image/png',
            purpose: 'maskable',
          },
        ],
      },
      workbox: {
        // #ASSUME: external-resources: Workbox's default globPatterns
        // precache only js/css/html, but the illustrated avatar set (issue
        // #65 phase 1) ships as WebP imports bundled into the app; without
        // webp (plus the usual raster/vector formats) here, profile pickers
        // show broken avatar images offline.
        // #VERIFY: when adding a new bundled asset format, extend this
        // pattern and confirm the asset renders with the network disabled.
        globPatterns: ['**/*.{js,css,html,ico,png,svg,webp}'],
        // Paths the backend renders as real pages on this same origin (the KWS
        // return page, ADR-018 D1) must reach the origin, not the worker. Two
        // independent Workbox mechanisms could answer such a navigation, so
        // two settings keep it out of both:
        //   1. navigateFallbackDenylist: stops the precache NavigationRoute
        //      from serving the SPA shell (index.html) for the navigation.
        //      The reasoning, and the incident, live with the patterns.
        //   2. runtimeCaching matchers that ignore `request.mode ===
        //      'navigate'`: stop the RUNTIME routes (the `/v1` NetworkFirst
        //      rule in particular) from answering the same navigation by URL.
        //      The denylist does not apply to them, so with the denylist alone
        //      the worker still served GET /api/v1/consent/kws/return on
        //      staging. Remove either one and that page breaks again.
        navigateFallbackDenylist: [...NAVIGATE_FALLBACK_DENYLIST],
        // Storybook blobs, personalization values, and the /v1 API. They live
        // in src/pwa/runtimeCaching.ts so the matchers can be unit tested.
        runtimeCaching: RUNTIME_CACHING,
      },
    }),
  ],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
      '@ds': path.resolve(__dirname, './design-system/src'),
    },
    // The @ds alias pulls design-system component source into this app, and
    // those components import React. Vite 8 no longer dedupes these by
    // default, so tests would load a second React copy (from the
    // design-system workspace) and fail with "Invalid hook call". Force a
    // single React instance across the app and the aliased design-system src.
    dedupe: ['react', 'react-dom'],
  },
  server: {
    port: 3000,
    proxy: {
      // Proxy API requests to backend during development
      '/api': {
        target: process.env.VITE_API_URL || 'http://localhost:8000',
        changeOrigin: true,
      },
      '/openapi.json': {
        target: process.env.VITE_API_URL || 'http://localhost:8000',
        changeOrigin: true,
      },
    },
  },
  preview: {
    port: 4173,
    // The real-backend e2e tier serves the built app via `vite preview` and
    // relies on this proxy to reach uvicorn; `server.proxy` alone is not
    // guaranteed to apply to the preview server, so the `/api` route is
    // re-declared here. Only `/api` is mirrored: the e2e-real tier never hits
    // `/openapi.json` (that route exists in `server.proxy` for dev-time client
    // generation, not for the built app).
    proxy: {
      '/api': {
        target: process.env.VITE_API_URL || 'http://localhost:8000',
        changeOrigin: true,
      },
    },
  },
  build: {
    outDir: 'dist',
    // 'hidden' emits source maps for upload to an error tracker but does NOT
    // reference them from the shipped bundle, so production source (including
    // the auth-seam comments) is not exposed to anyone opening devtools
    // (SEC-F4). Use `true` only for local debugging.
    sourcemap: 'hidden',
  },
  test: {
    globals: true,
    environment: 'jsdom',
    setupFiles: './src/test/setup.ts',
    // Unit/component tests live under src; e2e/ is Playwright's.
    include: ['src/**/*.{test,spec}.{ts,tsx}'],
    // In CI, also emit JUnit XML so the run can be uploaded to Codecov Test
    // Analytics (the "Tests" tab). GitHub Actions sets CI=true; locally we keep
    // just the default reporter so no stray junit.xml is written on every run.
    reporters: process.env.CI ? ['default', 'junit'] : ['default'],
    outputFile: { junit: './junit.xml' },
    coverage: {
      provider: 'v8',
      // Scope coverage to app source. Without an explicit include, the v8
      // provider reports every file the run touches (node_modules, dist, e2e
      // specs, design-system, even paths above frontend/), and those unmappable
      // paths made Codecov reject the whole lcov as an "unusable report".
      // Code files only: a bare 'src/**' also feeds non-code files (e.g.
      // src/assets/.gitkeep) into the uncovered-files pass, where the parser
      // fails on them with a noisy (though harmless) PARSE_ERROR.
      include: ['src/**/*.{ts,tsx}'],
      reporter: ['text', 'json', 'html', 'lcov'],
      exclude: [
        'src/test/',
        'src/client/',
        '**/*.d.ts',
        '**/*.config.*',
        '**/*.{test,spec}.{ts,tsx}',
        // Bootstrap entry: only exercised by e2e (Playwright), never imported
        // by a unit/component test.
        'src/main.tsx',
        // Type-only module: no runtime statements to cover.
        'src/player/types.ts',
        // #ASSUME: data-integrity: the `include: ['src/**/*.{ts,tsx}']` glob
        // above is not anchored to the frontend root, so it also matches
        // `design-system/src/**` (reached via the `@ds` alias) even though
        // design-system is a separate npm workspace with its own vitest
        // config, its own coverage run, and its own Codecov `design-system`
        // flag (see .github/workflows/ci.yml `design-system` job). Without
        // this exclude, adding perFile thresholds here would also gate files
        // that are already covered and thresholded by that separate job.
        // #VERIFY: `npm run test:coverage` reports only `src/**` files below.
        '**/design-system/**',
      ],
      thresholds: {
        lines: 70,
        branches: 70,
        functions: 70,
        statements: 70,
        perFile: true,
      },
    },
  },
})
