import React from 'react'
import ReactDOM from 'react-dom/client'
import { BrowserRouter } from 'react-router'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { ThemeProvider } from './contexts/ThemeContext'
import { AuthProvider } from './contexts/AuthContext'
import App from './App'
import { getBrandName } from './config/brand' // DALTON-HOOK(brand-name)
// DALTON-HOOK(deployment-credentials): load runtime public-config, sync title, and gate boot on sole-source failure
import {
  loadDaltonPublicConfig,
  renderPublicConfigBootError,
  shouldBlockBootOnPublicConfigFailure,
  syncDocumentTitle,
} from './config/publicConfig'
import { attachCatalogRevisionQueryClient } from './lib/dalton/catalogRevision' // DALTON-HOOK(team-model-catalog)
import { initI18n, setI18nBrandName } from './i18n' // DALTON-HOOK(brand-name)
import './index.css'
// Side-effect import: the modality listeners have to be running before the
// first click, not from whichever overlay happens to load first.
import './lib/inputModality'
import { applyCardStyle, getCardStyle } from './lib/cardStyle'
import { trackVisualViewport } from './lib/visualViewport'
import { Toaster } from './components/ui/toaster'
import { StaleBuildBoundary } from './components/StaleBuildBoundary'
import { captureException, initSentry } from './lib/sentry'
import { isStaleBuildError } from './lib/staleBuild'
import { tolerateTranslatedDom } from './lib/translatedDom'

// Initialize a global QueryClient for data fetching and caching
const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: true, // Auto-refetch when user comes back to the tab
      retry: 1,                   // Retry failed requests once before showing error
      staleTime: 1000 * 60 * 2,   // Data is considered fresh for 2 minutes by default
    },
  },
})
// DALTON-HOOK(team-model-catalog): wire global QueryClient for X-Dalton-Catalog-Revision header invalidation
attachCatalogRevisionQueryClient(queryClient)

syncDocumentTitle(getBrandName(), true) // DALTON-HOOK(brand-name)
tolerateTranslatedDom()
applyCardStyle(getCardStyle())
trackVisualViewport()
// This module is the entry chunk once built, so its URL names the release.
initSentry(import.meta.url, isStaleBuildError)

// Nothing renders until the active locale's catalog is in, or the first paint
// shows raw keys. A catalog that fails leaves #root to index.html's pre-boot
// recovery (reload, then its dead-end notice), handed over explicitly since
// its listeners miss some failures, such as a catalog on another origin.
// Rendering anyway would run markBooted(), which resets that recovery's
// attempt count and turns its bounded reload into a loop.
// A render error a boundary caught never reaches the global handlers, so the
// root hands it to Sentry itself, and still logs it as React would.
// DALTON-HOOK(deployment-credentials): show a minimal boot placeholder in #root while waiting for public-config + i18n
const rootEl = document.getElementById('root')!
let bootPlaceholder: HTMLDivElement | null = null
if (!rootEl.firstChild) {
  bootPlaceholder = document.createElement('div')
  bootPlaceholder.setAttribute('data-boot-placeholder', '')
  bootPlaceholder.setAttribute('role', 'status')
  bootPlaceholder.setAttribute('aria-live', 'polite')
  bootPlaceholder.style.cssText =
    'display:flex;align-items:center;justify-content:center;height:100vh;height:100dvh;font:14px/1.5 system-ui,sans-serif;color:#8a8a8a'
  bootPlaceholder.textContent = (navigator.language || '').startsWith('zh') ? '加载中…' : 'Loading…'
  rootEl.appendChild(bootPlaceholder)
}
void Promise.all([initI18n(), loadDaltonPublicConfig()]).then(() => {
  bootPlaceholder?.remove()
  if (shouldBlockBootOnPublicConfigFailure()) {
    renderPublicConfigBootError(rootEl)
    return
  }
  const brand = getBrandName()
  syncDocumentTitle(brand, true)
  setI18nBrandName(brand)
  return ReactDOM.createRoot(rootEl, {
  onCaughtError: (error, info) => {
    console.error(error, info.componentStack)
    captureException(error)
  },
}).render(
  <QueryClientProvider client={queryClient}>
    <BrowserRouter>
      <ThemeProvider>
        <AuthProvider>
          {/* Wraps App only, deliberately not the providers: Toaster has to stay
              OUTSIDE, or a caught error unmounts the very thing that renders the
              recovery toast and the notice is a silent no-op. */}
          <StaleBuildBoundary>
            <App />
          </StaleBuildBoundary>
          <Toaster />
        </AuthProvider>
      </ThemeProvider>
    </BrowserRouter>
  </QueryClientProvider>,
)
// DALTON-HOOK(deployment-credentials): close public-config + i18n startup block
}, (error: unknown) => {
  bootPlaceholder?.remove()
  console.error(error)
  window.__LA_RECOVER__?.('resource')
})
