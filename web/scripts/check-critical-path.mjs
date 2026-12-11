// Asserts what the browser fetches before first paint: which chunks, and how many bytes.
//
// Vite's build summary lists every chunk in one flat table, which reads as though
// they are all lazy. They are not: whatever the entry statically imports gets a
// <link rel="modulepreload"> in index.html and is on the critical path of every
// page load. A chunking change can silently move a 500 kB vendor bundle onto that
// list, and no typecheck or unit test will notice. This did happen — a lazy-vendor
// manualChunks entry pinned the chart bundle to the entry for five months.
//
// Two assertions, because names alone leak: a vendor that is eagerly imported gets
// folded into `index` itself rather than gaining a chunk name, so the name set can
// stay identical while the payload grows. The byte ceiling is the invariant that
// matters; the name set localizes the blame when it trips.
//
// Update either constant deliberately, never to make a red build go green.

import { readFileSync, readdirSync } from 'node:fs'
import { gzipSync } from 'node:zlib'
import { join } from 'node:path'
import { CATALOG_URL } from './locale-preload.ts'

// `rolldown-runtime` is the bundler's shared module runtime (under 1 kB gz).
// Rolldown emits it whenever the build has more than one chunk, and no config
// removes it, so it is eager by construction rather than by an import.
//
// vendor-motion and vendor-dnd load after first paint: the sidebar tree swaps
// them in at idle (navTreeKit), a dialog sheet loads its swipe on first open,
// and each lazy root that animates brings framer with it (lib/lazyWithMotion).
// An eager framer-motion or dnd-kit import puts them back here.
const EXPECTED = ['index', 'rolldown-runtime', 'vendor-react']

// The gzipped first-load payload: the entry and its preloads, index.html, the
// entry stylesheet and the largest locale catalog. Measured against platform
// mode, which is what ships (oss builds land ~60 kB lower), and read against CI's
// gzip, which runs about 1.8 kB above a local build of the same tree. The ceiling
// is a review tripwire, not a target: a build that crosses it fails so the growth
// gets looked at, and the payload is revisited when it reaches the ceiling. Put
// the cause in the commit message of any change that raises it.
// DALTON-HOOK(critical-path-budget): Dalton ships zh-CN as the default locale with its own
// UI strings (the largest catalog, always counted) and Dalton-only entry code; measured
// 511.1 kB gz on the sync5 merge (703606e63) against upstream's 500 (505 in batch 3). Raised to 525 for
// that measured cause, leaving the same thin headroom upstream keeps. The sync6 merge (a955dff59)
// measured 527.2 kB in the production build (zh-CN catalog, Supabase auth); raised to 530.
// Upstream moved its own ceiling 505 -> 533 by sync7 (bf56add19), 538 in sync11 S1 (#848),
// and 543 in sync11 S3 (#861/#862); Dalton keeps the larger ceiling (562) pending production build re-measurement.
// #435 的团队模型判断已移出首屏，回落到 560
// #457 在 zh-CN 文案目录（首屏必载）加了投递状态文案，生产构建实测 560.1 kB，上调到 562
// sync11 (#482) 合并上游后生产构建实测 574.4 kB（2026-11-23 部署时的检查结果），上调到 580
// sync12: upstream dropped to 444 after #863/#865 (lazy copy namespaces + logo split); Dalton measured 475.0 kB, lowered ceiling to 490 (~15 kB headroom).
// D6 (sync14 S1 + calendar / credentials / storage strings): measured 492.0 kB; upstream raised its
// own ceiling to 500 kB in #898. Dalton follows at 500 (~8 kB headroom); trimming the eager zh-CN
// catalog is tracked in FOLLOWUPS.
// sync15 S1 (#894–#912, upstream strings in the eager zh-CN catalog and entry code): production
// build measured 502.5 kB gz on 2026-11-29; raised to 505. Trimming the eager zh-CN catalog
// (PIPELINE P3 首屏体积瘦身) is the way back under 500.
// D10 (sync15b upstream entry code + watchlist batch 3 / credentials 2b-2c / mailbox batch 2):
// production build measured 509.7 kB gz on 2026-11-29 (eager zh-CN catalog +0.5 kB raw, the rest
// entry code); raised to 512. The same P3 trimming item covers the way back.
// sync17 (upstream #934 pack split + #939/#942/#952 entry code): production build measured
// 512.4 kB gz on 2026-12-08; raised to 515. Same P3 trimming item.
const MAX_EAGER_KB = 520

// DALTON-HOOK(frontend-release-dir): fall back to DALTON_VITE_OUT_DIR so shared `pnpm build` checks the staged release dir
const outDir = process.argv[2] || (process.env.DALTON_VITE_OUT_DIR || '').trim() || 'dist'
const indexPath = join(outDir, 'index.html')

let html
try {
  html = readFileSync(indexPath, 'utf8')
} catch {
  console.error(`\n✗ ${indexPath} not found — run \`vite build\` first.\n`)
  process.exit(1)
}

// Both the entry <script> and each <link rel="modulepreload"> are fetched up
// front; a preload the entry did not import would not be emitted here. CSS counts
// too — a stylesheet link is render-blocking.
const assets = [...new Set(
  [...html.matchAll(/(?:src|href)="[^"]*\/assets\/([^"]+?\.(?:js|css))"/g)].map((m) => m[1]),
)]

// Zero matches means the scrape went stale (assetsDir renamed, bundle inlined),
// not that the critical path emptied. Without this it reports as "no longer
// eager", which is the most misleading way to say "I broke".
if (!assets.length) {
  console.error(`\n✗ no /assets/* references found in ${indexPath}`)
  console.error('  The scrape pattern is stale — check build.assetsDir / output options.\n')
  process.exit(1)
}

// --- stale-build recovery contract -------------------------------------------
//
// One build identity is derived twice and the two derivations never meet at
// runtime: the vite plugin picks the entry by `chunk.isEntry` and writes it to
// version.json, while the browser re-reads it off the DOM (staleBuild.tsx
// `currentBuild()`). Every way they can disagree is silent by construction —
// checkForNewBuild returns quietly on a non-OK status, a non-JSON content-type
// and a parse error, because "unknown" must never become "you are behind". So a
// dropped plugin, a renamed assetsDir or a shell served at /version.json costs
// the whole version layer with no console line and no red test. This is the one
// place both halves exist at once, so it is where they get compared.

// Attribute order carries no meaning in HTML, and requiring type before src is
// not merely brittle here — it fails silently in the direction that matters. A
// second entry written `<script src="…" type="module">` would go uncounted, so
// this gate would still see exactly one and pass, while currentBuild(), which
// takes the first module script under the build's asset folder, could read it
// and compare the wrong filename for every visitor.
const moduleScripts = [...html.matchAll(/<script\b([^>]*)>/g)]
  .map(([, attrs]) => attrs)
  .filter((attrs) => /\btype\s*=\s*"module"/.test(attrs))
  .map((attrs) => /\bsrc\s*=\s*"([^"]+)"/.exec(attrs))
  .filter((m) => m !== null)

// currentBuild() takes the first module script among the build's own assets.
// With more than one it may read something that is not the entry, and then
// `build !== mine` is true for every visitor: a permanent "new version" toast.
if (moduleScripts.length !== 1) {
  console.error(`\n✗ expected exactly 1 module <script> in ${indexPath}, found ${moduleScripts.length}`)
  console.error('  staleBuild.tsx currentBuild() reads the first one and assumes it is')
  console.error('  the entry. Another module script in <head> makes every user see a')
  console.error('  permanent "new version" prompt.\n')
  process.exit(1)
}

const entryFile = moduleScripts[0][1].split('/').pop()

let version
try {
  version = JSON.parse(readFileSync(join(outDir, 'version.json'), 'utf8'))
} catch {
  console.error(`\n✗ ${outDir}/version.json missing or unparseable`)
  console.error('  versionManifest (scripts/vite-plugins) did not run. The version poll')
  console.error('  fails closed, so stale-build detection is dead with no signal.\n')
  process.exit(1)
}

// DALTON-HOOK(frontend-release-dir): accept `entry` when version.json's `build` also carries docs/release identity
const manifestEntry = typeof version.entry === 'string' && version.entry ? version.entry : version.build
if (manifestEntry !== entryFile) {
  console.error(`\n✗ version.json disagrees with ${indexPath}`)
  console.error(`  version.json entry: ${manifestEntry}`)
  console.error(`  index.html entry:   ${entryFile}`)
  console.error('  The client compares these two. A mismatch prompts every user to')
  console.error('  reload, forever, and the reload does not clear it.\n')
  process.exit(1)
}

// No lazy import may list the entry among the chunks to preload: it is already
// running, Firefox 146 fails a modulepreload for it, and index.html reads that
// failure as a dead build, so every route chunk that imports shared code raised
// the "new version" toast. skipEntryPreload (scripts/vite-plugins) filters it through
// `resolveDependencies`, which Vite marks experimental, so an upgrade could
// quietly turn the filter into a no-op; this is where that shows.
const entryAsDep = ['"', "'", '`'].map((q) => `${q}assets/${entryFile}${q}`)
const preloadingEntry = readdirSync(join(outDir, 'assets')).filter((f) => {
  if (!f.endsWith('.js')) return false
  const code = readFileSync(join(outDir, 'assets', f), 'utf8')
  return entryAsDep.some((dep) => code.includes(dep))
})
if (preloadingEntry.length) {
  console.error(`\n✗ ${preloadingEntry.length} chunk(s) list the entry ${entryFile} as a preload dep`)
  console.error(`  e.g. ${preloadingEntry.slice(0, 3).join(', ')}`)
  console.error('  Firefox 146 fails that modulepreload and the stale-build listener in')
  console.error('  index.html turns it into a false "new version" toast. Check that')
  console.error('  skipEntryPreload (scripts/vite-plugins) still runs.\n')
  process.exit(1)
}

const stripHash = (/** @type {string} */ f) => f.replace(/\.(js|css)$/, '').replace(/-[A-Za-z0-9_-]{8}$/, '')

const eager = [...new Set(assets.filter((f) => f.endsWith('.js')).map(stripHash))].sort()
const expected = [...EXPECTED].sort()

// index.html counts too, and it is the one file here with no cache lifetime at
// all: stale-build recovery depends on the document being refetched every load,
// so every byte in it is paid on every visit, forever. Leaving it outside the
// ceiling is how an inline script grows without anything noticing.
const gz = (/** @type {string} */ f) => gzipSync(readFileSync(join(outDir, 'assets', f))).length

// The byte count depends on the zlib this Node links, not only on the files.
// Official Node builds, which CI runs, bundle Chromium's zlib and agree across
// CPUs; a Node linked against the system zlib (Homebrew's on macOS) reads about
// 1.2 kB lower on the same build. Node's default level, memLevel and strategy
// are fixed constants, so pinning them would not close that gap; naming the
// zlib next to the number is what makes two readings comparable.
const zlib = `zlib ${process.versions.zlib}`

// --- locale catalog ----------------------------------------------------------
//
// Each locale's catalog is a chunk of its own, so none of them is a src/href
// above, yet every first visit fetches one: nothing renders until the active
// catalog is in, and the inline preload (scripts/locale-preload.ts) starts it
// alongside the entry. The largest counts, since that is what some visitor
// pays. A build without the preload fails here rather than reading light while
// every visitor waits on a request that only starts once the entry has run.
// The namespace folders (locales/<ns>/) are not counted: they load with the
// lazy chunks that read them, after first paint, and the copyNamespaces build
// plugin fails a bundle whose entry reads one.
const catalogs = [...html.matchAll(CATALOG_URL)]
  .map(([, locale, file]) => ({ locale, bytes: gz(file) }))

if (!catalogs.length) {
  console.error(`\n✗ no locale catalog preload in ${indexPath}`)
  console.error('  scripts/locale-preload.ts did not run, so the catalog request waits')
  console.error('  for the entry to run, and this gate cannot count it.\n')
  process.exit(1)
}

const catalog = catalogs.reduce((a, b) => (b.bytes > a.bytes ? b : a))

const bytes = assets.reduce((n, f) => n + gz(f), gzipSync(html).length + catalog.bytes)
const kb = bytes / 1024

const added = eager.filter((c) => !expected.includes(c))
const removed = expected.filter((c) => !eager.includes(c))
const overBudget = kb > MAX_EAGER_KB

if (added.length || removed.length || overBudget) {
  console.error('\n✗ critical path changed\n')
  console.error(`  chunks:   ${eager.join(', ')} + ${catalog.locale} catalog`)
  console.error(`  expected: ${expected.join(', ')}`)
  console.error(`  payload:  ${kb.toFixed(1)} kB gz, ${zlib} (ceiling ${MAX_EAGER_KB} kB)`)
  if (added.length) {
    console.error(`\n  NEW on the critical path: ${added.join(', ')}`)
    console.error('  Every visitor now downloads these before first paint.')
    console.error('  Usually an eager import reaching a lazy module, or a chunk group')
    console.error('  claiming a vendor that is not actually eager. Trace it with:')
    console.error(`    grep -o 'from"\\./vendor-[^"]*"' ${outDir}/assets/index-*.js`)
  }
  if (removed.length) {
    console.error(`\n  no longer eager: ${removed.join(', ')}`)
    console.error('  Check the payload above before calling this a win — deleting a')
    console.error('  chunk group inlines that vendor into index instead, losing')
    console.error('  the chunk name and its cross-deploy cache key at no byte saving.')
  }
  if (overBudget) {
    console.error(`\n  OVER BUDGET by ${(kb - MAX_EAGER_KB).toFixed(1)} kB.`)
    console.error('  Something eagerly reachable from the entry grew. Trace it with:')
    console.error(`    pnpm exec vite build --sourcemap  # then inspect ${outDir}/assets/index-*.js.map`)
  }
  console.error('')
  process.exit(1)
}

console.log(`✓ critical path: ${eager.join(', ')} + ${catalog.locale} catalog — ${kb.toFixed(1)} kB gz, ${zlib} (ceiling ${MAX_EAGER_KB} kB)`)
