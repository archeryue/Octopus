/// <reference types="vitest/config" />
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import fs from 'node:fs'
import path from 'node:path'
import type { Plugin } from 'vite'

const apiTarget = `http://localhost:${process.env.OCTOPUS_API_PORT || '8000'}`

/**
 * pdf.js, published at `/vendor/pdfjs/` (artifacts-gallery-and-versions.md
 * §5.3): the conversation's artifact card and the bundled Artifacts app both
 * load it from there, so there is one copy, at the version `package.json`
 * pins. The legacy build (it runs on the iOS Safari a phone has), its worker,
 * and what a real PDF needs beside them: CJK character maps, the standard
 * fonts, the image decoders and the ICC profile. Copied into `dist/` by a
 * build, served from `node_modules` by the dev server.
 */
const PDFJS_ROOT = path.resolve(__dirname, 'node_modules/pdfjs-dist')
const PDFJS_FILES: Record<string, string> = {
  'pdf.min.mjs': 'legacy/build/pdf.min.mjs',
  'pdf.worker.min.mjs': 'legacy/build/pdf.worker.min.mjs',
  LICENSE: 'LICENSE',
}
const PDFJS_DIRS = ['cmaps', 'standard_fonts', 'wasm', 'iccs']
const MIME: Record<string, string> = {
  '.mjs': 'text/javascript',
  '.bcmap': 'application/octet-stream',
  '.pfb': 'application/octet-stream',
  '.ttf': 'font/ttf',
  '.wasm': 'application/wasm',
  '.icc': 'application/octet-stream',
}

/** `/vendor/pdfjs/<rel>` → the file in the package, or null. */
function pdfjsSource(rel: string): string | null {
  if (rel in PDFJS_FILES) return path.join(PDFJS_ROOT, PDFJS_FILES[rel])
  const [dir, name, ...rest] = rel.split('/')
  if (!PDFJS_DIRS.includes(dir) || !name || rest.length || name.startsWith('.')) return null
  return path.join(PDFJS_ROOT, dir, name)
}

function pdfjsVendor(): Plugin {
  let outDir = 'dist'
  // Only a real build writes `dist/vendor/pdfjs`: vitest resolves this config
  // too, with an output directory of its own that nothing should be put in.
  let building = false
  return {
    name: 'octopus-pdfjs-vendor',
    configResolved(config) {
      outDir = path.resolve(config.root, config.build.outDir)
      building = config.command === 'build' && !process.env.VITEST
    },
    configureServer(server) {
      server.middlewares.use('/vendor/pdfjs/', (req, res, next) => {
        const rel = decodeURIComponent((req.url || '').split('?')[0].replace(/^\//, ''))
        const file = pdfjsSource(rel)
        if (!file || !fs.existsSync(file)) return next()
        res.setHeader('Content-Type', MIME[path.extname(file)] || 'application/octet-stream')
        fs.createReadStream(file).pipe(res)
      })
    },
    closeBundle() {
      if (!building) return
      const dest = path.join(outDir, 'vendor', 'pdfjs')
      fs.rmSync(dest, { recursive: true, force: true })
      fs.mkdirSync(dest, { recursive: true })
      for (const [name, rel] of Object.entries(PDFJS_FILES)) {
        fs.copyFileSync(path.join(PDFJS_ROOT, rel), path.join(dest, name))
      }
      for (const dir of PDFJS_DIRS) {
        fs.cpSync(path.join(PDFJS_ROOT, dir), path.join(dest, dir), { recursive: true })
      }
    },
  }
}

// https://vite.dev/config/
/**
 * The self-hosted fonts (`@fontsource/*`, imported in main.tsx) list every
 * face as woff2 *and* woff. Every browser Octopus supports takes woff2, so
 * the woff copies are never fetched — but each one is still emitted into the
 * build, and each `url()` makes the stylesheet every page loads longer. Drop
 * the woff fallback from those stylesheets before they are bundled.
 */
function woff2Only(): Plugin {
  const fallback = /,\s*url\([^)]*\.woff\)\s*format\(['"]woff['"]\)/g
  return {
    name: 'octopus-woff2-only',
    enforce: 'pre',
    transform(code, id) {
      if (!id.includes('/@fontsource/') || !id.endsWith('.css')) return null
      return { code: code.replace(fallback, ''), map: null }
    },
  }
}

export default defineConfig({
  plugins: [woff2Only(), react(), tailwindcss(), pdfjsVendor()],
  // Two dev servers run at once during e2e (playwright.config.ts: one proxying
  // to the shared backend, one to the accounts backend). They share this
  // project, so they share `node_modules/.vite` — and each one's dependency
  // pre-bundling invalidates the other's, so both keep re-optimizing and
  // reloading every page they serve. A full `:fast` run took 9.8 minutes that
  // way instead of 45 seconds. A cache dir per server costs nothing and ends
  // it.
  cacheDir: process.env.VITE_CACHE_DIR || undefined,
  server: {
    // `xfwd`: the backend is told the address the browser is on, as it is by a
    // tunnel in front of a real install (server/public_url.py).
    proxy: {
      ...Object.fromEntries(
        [
          '/api',
          // Applications are served by the backend out of their own directories
          // (applications.md §3); the dev server has to forward them or the
          // in-app iframe 404s on :5173/:5174.
          '/apps',
          '/health',
          // Where an outside app signs in and then calls (channels.md §5, §7).
          '/.well-known',
          '/oauth',
          '/channels',
        ].map((path) => [path, { target: apiTarget, xfwd: true }]),
      ),
      '/ws': { target: apiTarget, ws: true },
    },
  },
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: './src/test-setup.ts',
    exclude: ['e2e/**', 'node_modules/**'],
    // CSS is blanked in tests, `?raw` too; the palette's contrast test reads
    // tokens.css itself (src/styles/tokens.test.ts).
    css: { include: [/tokens\.css/] },
  },
})
