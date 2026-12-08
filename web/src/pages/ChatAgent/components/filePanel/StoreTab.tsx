import React, { Suspense, useCallback, useEffect } from 'react';
import type { OpenFileHandler } from '../../utils/fileLocation';
import type { PanelTarget } from './types';
import { withCopy } from '@/i18n';

const MemoryPanel = React.lazy(() => import('../MemoryPanel'));
const StatusPanel = React.lazy(withCopy(() => import('../StatusPanel'), ['automation']));

interface StoreTabProps {
  kind: 'memory' | 'status';
  workspaceId: string;
  /** Read for the entry a memory target names; the body clears it once selected. */
  target: PanelTarget | null;
  onTargetMemoryHandled?: (seq?: number) => void;
  onOpenFile: OpenFileHandler | null;
  // DALTON-HOOK(team-sharing): prevent mounting viewer's personal MemoPanel in colleague mirror mode
  teamReadOnly?: boolean;
}

/**
 * The body of a memory or status tab: the store's own panel, or the chat's
 * thread status. A memory target is not consumed on arrival like a file's:
 * the body selects the entry once the store's list resolves, and says so
 * then, naming the ask it had so a later one is not cleared with it.
 */
<<<<<<< HEAD
// DALTON-HOOK(team-sharing): accept teamReadOnly prop to block personal MemoPanel
export function StoreTab({ kind, workspaceId, target, onTargetMemoryHandled, onTargetMemoHandled, onOpenFile, teamReadOnly = false }: StoreTabProps): React.ReactElement {
=======
export function StoreTab({ kind, workspaceId, target, onTargetMemoryHandled, onOpenFile }: StoreTabProps): React.ReactElement {
>>>>>>> upstream/main
  const onOpen = onOpenFile ?? undefined;
  // Stable per ask: the bodies keep these in effect deps.
  const seq = target?.seq;
  const memoryHandled = useCallback(() => onTargetMemoryHandled?.(seq), [onTargetMemoryHandled, seq]);
<<<<<<< HEAD
  const memoHandled = useCallback(() => onTargetMemoHandled?.(seq), [onTargetMemoHandled, seq]);

  // DALTON-HOOK(team-sharing): clear pending memo target when blocked in colleague mirror mode
  useEffect(() => {
    if (teamReadOnly && kind === 'memo' && target?.kind === 'memo') {
      memoHandled();
    }
  }, [teamReadOnly, kind, target?.kind, memoHandled]);

=======
>>>>>>> upstream/main
  const body = (): React.ReactNode => {
    switch (kind) {
      case 'memory':
        return (
          <MemoryPanel
            workspaceId={workspaceId}
            targetKey={target?.kind === 'memory' ? target.key : null}
            targetTier={target?.kind === 'memory' ? target.tier : null}
            onTargetHandled={memoryHandled}
            onOpenFile={onOpen}
          />
        );
<<<<<<< HEAD
      case 'memo':
        // DALTON-HOOK(team-sharing): do not mount viewer's personal MemoPanel in colleague mirror mode
        if (teamReadOnly) {
          return (
            <p
              data-testid="team-memo-unavailable"
              className="px-6 py-10 text-center text-xs"
              style={{ color: 'var(--color-text-tertiary)' }}
            >
              同事的备忘录不可查看
            </p>
          );
        }
        return (
          <MemoPanel
            targetKey={target?.kind === 'memo' ? target.key : null}
            onTargetHandled={memoHandled}
            onOpenFile={onOpen}
          />
        );
=======
>>>>>>> upstream/main
      case 'status':
        return <StatusPanel />;
      default:
        return kind satisfies never;
    }
  };
  return <Suspense fallback={null}>{body()}</Suspense>;
}
