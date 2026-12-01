import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Popover, PopoverTrigger, PopoverContent } from '@/components/ui/popover';
import { DisplayOptionsButton } from './DisplayOptionsTrigger';
import {
  setNavPrefs,
  useNavPrefs,
  type DisplayLimit,
  type NavOrderBy,
} from '../utils/navPrefs';

const ORDER_CHOICES: readonly NavOrderBy[] = ['activity', 'name', 'custom'];
const LIMIT_CHOICES: readonly DisplayLimit[] = [5, 10, 'all'];
const THREAD_CHOICES: readonly number[] = [5, 10, 20];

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
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  triggerTestId?: string;
  contentTestId?: string;
  ariaLabel?: string;
}

/**
 * Shared trigger button + popover shell for sidebar section display options.
 */
export function DisplayOptionsPopover({
  children,
  open,
  onOpenChange,
  triggerTestId,
  contentTestId,
  ariaLabel,
}: DisplayOptionsPopoverProps) {
  return (
    <Popover open={open} onOpenChange={onOpenChange}>
      <PopoverTrigger asChild>
        <DisplayOptionsButton triggerTestId={triggerTestId} ariaLabel={ariaLabel} />
      </PopoverTrigger>
      <PopoverContent align="start" sideOffset={6} className="w-56 p-3 space-y-3" data-testid={contentTestId}>
        {children}
      </PopoverContent>
    </Popover>
  );
}

interface ControlledPopoverProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

/**
 * Lazy-loaded popover body for the workspace navigation panel display options.
 */
export function NavDisplayOptionsPopover({ open, onOpenChange }: ControlledPopoverProps) {
  const { t } = useTranslation();
  const { workspaceLimit, threadPageSize, orderBy } = useNavPrefs();

  return (
    <DisplayOptionsPopover open={open} onOpenChange={onOpenChange}>
      <ChoiceGroup
        label={t('nav.orderBy')}
        choices={ORDER_CHOICES}
        value={orderBy}
        format={(c) => (c === 'activity' ? t('workspace.activity') : c === 'name' ? t('common.name') : t('workspace.custom'))}
        onSelect={(c) => setNavPrefs({ orderBy: c })}
      />
      <ChoiceGroup
        label={t('nav.workspacesShown')}
        choices={LIMIT_CHOICES}
        value={workspaceLimit}
        format={(c) => (c === 'all' ? t('nav.all') : String(c))}
        onSelect={(c) => setNavPrefs({ workspaceLimit: c })}
      />
      <ChoiceGroup
        label={t('nav.threadsPerWorkspace')}
        choices={THREAD_CHOICES}
        value={threadPageSize}
        format={(c) => String(c)}
        onSelect={(c) => setNavPrefs({ threadPageSize: c })}
      />
    </DisplayOptionsPopover>
  );
}

interface SectionDisplayOptionsPopoverProps extends ControlledPopoverProps {
  triggerTestId?: string;
  contentTestId?: string;
  ariaLabel?: string;
  orderBy: NavOrderBy;
  limit: DisplayLimit;
  onOrderChange: (orderBy: NavOrderBy) => void;
  onLimitChange: (limit: DisplayLimit) => void;
}

/**
 * Lazy-loaded popover body for sidebar sections with order + item-limit controls.
 */
export function SectionDisplayOptionsPopover({
  open,
  onOpenChange,
  triggerTestId,
  contentTestId,
  ariaLabel,
  orderBy,
  limit,
  onOrderChange,
  onLimitChange,
}: SectionDisplayOptionsPopoverProps) {
  const { t } = useTranslation();
  const formatOrderChoice = (c: NavOrderBy) =>
    c === 'activity' ? t('workspace.activity') : c === 'name' ? t('common.name') : t('workspace.custom');

  return (
    <DisplayOptionsPopover
      open={open}
      onOpenChange={onOpenChange}
      triggerTestId={triggerTestId}
      contentTestId={contentTestId}
      ariaLabel={ariaLabel}
    >
      <ChoiceGroup
        label={t('nav.orderBy')}
        choices={ORDER_CHOICES}
        value={orderBy}
        format={formatOrderChoice}
        onSelect={onOrderChange}
      />
      <ChoiceGroup
        label={t('nav.itemsShown')}
        choices={LIMIT_CHOICES}
        value={limit}
        format={(c) => (c === 'all' ? t('nav.all') : String(c))}
        onSelect={onLimitChange}
      />
    </DisplayOptionsPopover>
  );
}
