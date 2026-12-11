import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useCapabilities } from '@/hooks/useCapabilities';
import { DaltonCoverageCard } from './DaltonCoverageCard';
import { DaltonMandateCard } from './DaltonMandateCard';
import { DaltonTierPolicyCard } from './DaltonTierPolicyCard';

/** Dedicated Coverage Structure settings panel: personal tier policies and odds hurdles (always) + team coverage units (capability + internal/admin gated). */
export function DaltonCoveragePanel() {
  const { hasCapability } = useCapabilities();
  const { isInternal } = useCallerIdentity();
  const showTeamCoverageUnits = hasCapability('colleague_sharing') && isInternal;

  return (
    <div className="space-y-6">
      <DaltonTierPolicyCard />
      <DaltonMandateCard />
      {showTeamCoverageUnits && <DaltonCoverageCard />}
    </div>
  );
}
