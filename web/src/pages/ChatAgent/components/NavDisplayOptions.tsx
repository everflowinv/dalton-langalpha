import { useTranslation } from 'react-i18next';
import { ChoiceGroup, DisplayOptionsPopover } from './DisplayOptionsPopover';
import { useNavPrefs, setNavPrefs, type NavOrderBy } from '../utils/navPrefs';

const WORKSPACE_CHOICES: readonly (number | 'all')[] = [5, 10, 'all'];
const THREAD_CHOICES: readonly number[] = [5, 10, 20];
const ORDER_CHOICES: readonly NavOrderBy[] = ['activity', 'name', 'custom'];

/**
 * Display options for the navigation panel — how many workspaces stay visible
 * and the thread page size per workspace. Persisted via navPrefs.
 */
export default function NavDisplayOptions() {
  const { t } = useTranslation();
  const { workspaceLimit, threadPageSize, orderBy } = useNavPrefs();

  return (
    <DisplayOptionsPopover>
      <ChoiceGroup
        label={t('nav.orderBy')}
        choices={ORDER_CHOICES}
        value={orderBy}
        format={(c) => (c === 'activity' ? t('workspace.activity') : c === 'name' ? t('common.name') : t('workspace.custom'))}
        onSelect={(c) => setNavPrefs({ orderBy: c })}
      />
      <ChoiceGroup
        label={t('nav.workspacesShown')}
        choices={WORKSPACE_CHOICES}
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
