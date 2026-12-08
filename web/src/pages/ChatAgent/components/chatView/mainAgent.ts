<<<<<<< HEAD
import { BRAND_NAME } from '@/config/brand'; // DALTON-HOOK(brand-name)
=======
import { BRAND_NAME } from '@/config/brand';
>>>>>>> upstream/main
import { ZERO_USAGE } from '../../utils/tokenUsage';
import type { AgentInfo } from './types';

// Static main agent object — never changes, so defined once at module level
export const MAIN_AGENT: AgentInfo = {
  id: 'main',
  name: 'Lead Agent',
<<<<<<< HEAD
  displayName: BRAND_NAME, // DALTON-HOOK(brand-name)
=======
  displayName: BRAND_NAME,
>>>>>>> upstream/main
  taskId: '',
  description: '',
  type: 'main',
  status: 'active',
  toolCalls: 0,
  tokenUsage: ZERO_USAGE,
  currentTool: '',
  messages: [],
  isActive: true,
  isMainAgent: true,
};
