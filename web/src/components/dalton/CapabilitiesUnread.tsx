import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { useCapabilities } from '@/hooks/useCapabilities';
import { DaltonInlineNotice } from './primitives';

/**
 * Shown while the deployment's capabilities could not be read (`failed`, with
 * nothing saved to fall back on): sections that depend on them stay closed
 * until the read succeeds, and "Retry" asks the server again. Renders nothing
 * otherwise. `ns` names the copy namespace the page already loads.
 */
export function CapabilitiesUnread({
  ns,
  className,
}: {
  ns: 'settings' | 'monitors' | 'setup';
  className?: string;
}) {
  const { t } = useTranslation();
  const { status, retry } = useCapabilities();
  if (status !== 'failed') return null;
  return (
    <DaltonInlineNotice
      tone="warning"
      testId="capabilities-unread"
      className={className}
      action={(
        <Button type="button" variant="outline" size="sm" onClick={retry}>
          {t('common.retry')}
        </Button>
      )}
    >
      {t(`${ns}:capabilitiesUnread`)}
    </DaltonInlineNotice>
  );
}
