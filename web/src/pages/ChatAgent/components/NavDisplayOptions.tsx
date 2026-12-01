import { lazy, Suspense, useState } from 'react';
import { StaleBuildBoundary } from '@/components/StaleBuildBoundary';
import { DisplayOptionsButton } from './DisplayOptionsTrigger';

const LazyNavDisplayOptionsPopover = lazy(() =>
  import('./DisplayOptionsPopover').then((m) => ({ default: m.NavDisplayOptionsPopover })),
);

/**
 * Display options for the navigation panel — how many workspaces stay visible
 * and the thread page size per workspace. Persisted via navPrefs.
 *
 * Only the trigger button rides first paint; the popover shell and choices
 * load on first click.
 */
export default function NavDisplayOptions() {
  const [mounted, setMounted] = useState(false);
  const [open, setOpen] = useState(false);

  if (!mounted) {
    return (
      <DisplayOptionsButton
        aria-haspopup="dialog"
        aria-expanded={false}
        onClick={() => {
          setMounted(true);
          setOpen(true);
        }}
      />
    );
  }

  return (
    <StaleBuildBoundary variant="toast">
      <Suspense fallback={<DisplayOptionsButton />}>
        <LazyNavDisplayOptionsPopover open={open} onOpenChange={setOpen} />
      </Suspense>
    </StaleBuildBoundary>
  );
}
