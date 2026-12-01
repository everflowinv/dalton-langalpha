import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { SlidersHorizontal } from 'lucide-react';
import { Popover, PopoverTrigger, PopoverContent } from '@/components/ui/popover';

export interface ChoiceGroupProps<T extends string | number> {
  label: string;
  choices: readonly T[];
  value: T;
  format: (choice: T) => string;
  onSelect: (choice: T) => void;
}

export function ChoiceGroup<T extends string | number>({
  label,
  choices,
  value,
  format,
  onSelect,
}: ChoiceGroupProps<T>) {
  return (
    <div>
      <div className="text-xs font-medium mb-1.5" style={{ color: 'var(--color-text-secondary)' }}>
        {label}
      </div>
      <div
        className="flex rounded-lg overflow-hidden"
        style={{ border: '1px solid var(--color-border-muted)' }}
      >
        {choices.map((choice) => (
          <button
            type="button"
            key={String(choice)}
            onClick={() => onSelect(choice)}
            aria-pressed={value === choice}
            className="flex-1 flex items-center justify-center px-2 py-1.5 text-xs font-medium transition-colors"
            style={{
              backgroundColor: value === choice ? 'var(--color-accent-soft)' : 'transparent',
              color: value === choice ? 'var(--color-accent-primary)' : 'var(--color-text-tertiary)',
            }}
          >
            {format(choice)}
          </button>
        ))}
      </div>
    </div>
  );
}

interface DisplayOptionsPopoverProps {
  children: ReactNode;
  triggerTestId?: string;
  contentTestId?: string;
  ariaLabel?: string;
}

/**
 * Shared trigger button + popover shell for sidebar section display options.
 */
export function DisplayOptionsPopover({
  children,
  triggerTestId,
  contentTestId,
  ariaLabel,
}: DisplayOptionsPopoverProps) {
  const { t } = useTranslation();
  const label = ariaLabel ?? t('nav.displayOptions');

  return (
    <Popover>
      <PopoverTrigger asChild>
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
        >
          <SlidersHorizontal className="h-4 w-4" style={{ color: 'var(--color-text-tertiary)' }} />
        </button>
      </PopoverTrigger>
      <PopoverContent align="start" sideOffset={6} className="w-56 p-3 space-y-3" data-testid={contentTestId}>
        {children}
      </PopoverContent>
    </Popover>
  );
}
