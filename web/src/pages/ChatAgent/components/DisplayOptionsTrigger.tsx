import { lazy, Suspense, useState, type ComponentProps } from 'react';
import { useTranslation } from 'react-i18next';
import { SlidersHorizontal } from 'lucide-react';
import { StaleBuildBoundary } from '@/components/StaleBuildBoundary';
import type { DisplayLimit, NavOrderBy } from '../utils/navPrefs';

const LazySectionDisplayOptionsPopover = lazy(() =>
  import('./DisplayOptionsPopover').then((m) => ({ default: m.SectionDisplayOptionsPopover })),
);

export interface DisplayOptionsButtonProps extends Omit<ComponentProps<'button'>, 'type'> {
  triggerTestId?: string;
  ariaLabel?: string;
}

/**
 * Trigger button shared by sidebar section display-options popovers.
 * Kept separate from Radix Popover so first paint ships only the button.
 */
export function DisplayOptionsButton({
  triggerTestId,
  ariaLabel,
  ...rest
}: DisplayOptionsButtonProps) {
  const { t } = useTranslation();
  const label = ariaLabel ?? t('nav.displayOptions');

  return (
    <button
      type="button"
      // DALTON-HOOK(mobile-web): expand display options trigger touch target on coarse pointers
      className="nav-panel-dismiss-btn tap-target"
      style={{
        padding: 4,
        background: 'transparent',
        border: 'none',
        cursor: 'pointer',
        borderRadius: 4,
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
      }}
      title={t('nav.displayOptions')}
      aria-label={label}
      data-testid={triggerTestId}
      {...rest}
    >
      <SlidersHorizontal className="h-4 w-4" style={{ color: 'var(--color-text-tertiary)' }} />
    </button>
  );
}

export interface SectionDisplayOptionsTriggerProps {
  triggerTestId?: string;
  contentTestId?: string;
  ariaLabel?: string;
  orderBy: NavOrderBy;
  limit: DisplayLimit;
  onOrderChange: (orderBy: NavOrderBy) => void;
  onLimitChange: (limit: DisplayLimit) => void;
}

/**
 * Lazy-loading trigger for sidebar sections with order + item-limit options.
 * Renders only the trigger button until clicked, keeping Radix Popover and
 * the choice controls off the critical path.
 */
export function SectionDisplayOptionsTrigger({
  triggerTestId,
  contentTestId,
  ariaLabel,
  orderBy,
  limit,
  onOrderChange,
  onLimitChange,
}: SectionDisplayOptionsTriggerProps) {
  const [mounted, setMounted] = useState(false);
  const [open, setOpen] = useState(false);

  if (!mounted) {
    return (
      <DisplayOptionsButton
        triggerTestId={triggerTestId}
        ariaLabel={ariaLabel}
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
      <Suspense fallback={<DisplayOptionsButton triggerTestId={triggerTestId} ariaLabel={ariaLabel} />}>
        <LazySectionDisplayOptionsPopover
          open={open}
          onOpenChange={setOpen}
          triggerTestId={triggerTestId}
          contentTestId={contentTestId}
          ariaLabel={ariaLabel}
          orderBy={orderBy}
          limit={limit}
          onOrderChange={onOrderChange}
          onLimitChange={onLimitChange}
        />
      </Suspense>
    </StaleBuildBoundary>
  );
}
