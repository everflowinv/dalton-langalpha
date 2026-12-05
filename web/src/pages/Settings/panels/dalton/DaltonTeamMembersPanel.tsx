import { useDaltonSettingsVisibility } from '../../components/SettingsRail';
import { DaltonInvitesCard, isDaltonInvitesSettingVisible } from './DaltonInvitesCard';
import { DaltonMembersCard, isDaltonMembersSettingVisible } from './DaltonMembersCard';
import { FeishuReadScopesCard, isDaltonFeishuScopesSettingVisible } from './FeishuReadScopesCard';

/** Team Management -> Members & Access panel (members for admin, invites for internal+, Feishu scopes for admin). */
export function DaltonTeamMembersPanel() {
  const ctx = useDaltonSettingsVisibility();

  return (
    <div className="space-y-8">
      {isDaltonMembersSettingVisible(ctx) && <DaltonMembersCard ctx={ctx} />}
      {isDaltonInvitesSettingVisible(ctx) && <DaltonInvitesCard ctx={ctx} />}
      {isDaltonFeishuScopesSettingVisible(ctx) && <FeishuReadScopesCard ctx={ctx} />}
    </div>
  );
}
