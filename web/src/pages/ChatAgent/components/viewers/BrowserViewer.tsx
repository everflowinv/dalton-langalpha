import React, { useRef, useState, useSyncExternalStore } from 'react';
import { useTranslation } from 'react-i18next';
// DALTON-HOOK(mobile-web): Keyboard icon for on-demand touch software keyboard toggle
import { Hand, Keyboard } from 'lucide-react';
import { isPageUnseen, onPageUnseenChange } from '@/lib/pageVisibility';
import { isTransient, startStateOf, type BrowserPhase, type BrowserStartState } from '../filePanel/browserPhase';
import { cardOf } from './browserPhaseCards';
import type { BrowserViewSession } from '../filePanel/browserStream';
import { useBrowserViewState } from '../filePanel/useBrowserView';
import { BrowserNativeStage } from './BrowserNativeStage';
import { BrowserStartPage } from './BrowserStartPage';
import { BrowserStreamStage } from './BrowserStreamStage';
import { StatusCard } from './StatusCard';
import './BrowserViewer.css';

/** The browser's page, streamed or drawn natively by the desktop app, with
 *  the start page or a notice where there is no page to show. */
export function BrowserViewer({
  view,
  computerName,
}: {
  view: BrowserViewSession;
  /** The computer the browser runs on, for the start page; null where not shown. */
  computerName: string | null;
}): React.ReactElement {
  const { t } = useTranslation();
  const { phase, control, pageUrl, visiting, native } = useBrowserViewState(view);
  const pageHidden = useSyncExternalStore(onPageUnseenChange, isPageUnseen);
  // DALTON-HOOK(mobile-web): track hidden keyboard field ref and focus state for on-demand toggle button on touch devices
  const keysRef = useRef<HTMLTextAreaElement>(null);
  const [keyboardOpen, setKeyboardOpen] = useState(false);
  if (control !== 'held' && keyboardOpen) setKeyboardOpen(false);
  const keyboardActive = control === 'held' && keyboardOpen;

  // No page to show: a blank tab, no browser open, or no computer running,
  // which going somewhere opens. The start page stays while a visit is on its
  // way through the phases that open the browser, saying where it set out from.
  const startNow = startStateOf(phase, pageUrl);
  const [setOutFrom, setSetOutFrom] = useState<BrowserStartState | null>(startNow);
  if (startNow !== null && startNow !== setOutFrom) setSetOutFrom(startNow);
  const start = startNow ?? (visiting !== null && isTransient(phase) ? setOutFrom : null);
  const showing = (phase === 'live' || phase === 'reconnecting') && start === null;
  const over = start
    ? <BrowserStartPage view={view} state={start} computerName={computerName} />
    : <BrowserNotice view={view} phase={phase} />;
  return (
    <div className="browser-viewer">
      {control === 'held' && (
        <div className="browser-viewer-strip" role="status">
          <Hand className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <span className="min-w-0 truncate">
            {t('filePanel:browser.heldNote', 'You have the browser. The agent waits until you hand it back.')}
          </span>
          <span className="browser-viewer-strip-keys">{t('filePanel:browser.heldKeys', 'Shift+Esc to hand back')}</span>
          {/* DALTON-HOOK(mobile-web): explicit on-demand software keyboard toggle on touch devices */}
          {!native && (
            <button
              type="button"
              className="browser-viewer-kbd-btn tap-target"
              aria-pressed={keyboardActive}
              aria-label={keyboardActive ? t('filePanel:browser.hideKeyboard') : t('filePanel:browser.showKeyboard')}
              title={keyboardActive ? t('filePanel:browser.hideKeyboard') : t('filePanel:browser.showKeyboard')}
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => {
                if (keyboardActive) keysRef.current?.blur();
                else keysRef.current?.focus({ preventScroll: true });
              }}
            >
              <Keyboard className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{t('filePanel:browser.keyboard')}</span>
            </button>
          )}
        </div>
      )}
      {native
        ? <BrowserNativeStage view={view} native={native} shown={showing && !pageHidden}>{over}</BrowserNativeStage>
        : (
          <BrowserStreamStage
            view={view}
            showing={showing}
            // DALTON-HOOK(mobile-web): share hidden keyboard field ref and focus state with the touch keyboard toggle button
            keysRef={keysRef}
            onKeyboardOpenChange={setKeyboardOpen}
          >
            {over}
          </BrowserStreamStage>
        )}
    </div>
  );
}

function BrowserNotice({ view, phase }: { view: BrowserViewSession; phase: BrowserPhase }): React.ReactElement | null {
  const { t } = useTranslation();
  const card = cardOf(phase);
  if (!card) return null;
  const { action } = card;
  return (
    <StatusCard
      icon={card.icon}
      title={t(card.titleKey)}
      body={card.bodyKey && t(card.bodyKey)}
      action={action && { label: t(action.labelKey), run: { open: () => view.open(), retry: () => view.retry(), chrome: () => view.getChrome() }[action.run] }}
    />
  );
}
