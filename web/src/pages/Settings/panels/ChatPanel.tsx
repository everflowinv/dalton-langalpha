import { useTranslation } from 'react-i18next';
import { usePreferences } from '@/hooks/usePreferences';
import { replyScrollPatch, readReplyScroll } from '@/lib/replyScroll';
import { composerTrayPatch, readComposerTray } from '@/lib/composerTray';
import {
  readStreamingMode,
  readToolCallLayout,
  readTurnDisplay,
  streamingModePatch,
  toolCallLayoutPatch,
  turnDisplayPatch,
} from '@/lib/transcriptDisplay';
import { SegmentedRow, SettingsGroup, ToggleRow } from '../components/SettingsLayout';
import { useDaltonSettingsVisibility } from '../components/SettingsRail';
import { useSettingCopy } from '../components/useSettingCopy';
import { SETTINGS } from '../sections';
import { usePreferenceWrite } from './usePreferenceWrite';
import type { Preferences } from './types';
// DALTON-HOOK(settings-reorg): merge Agent, Artifacts, Workspace Sharing, and Team Memory into Chat & Assistant
import { AgentPanel } from './AgentPanel';
import { ArtifactsPanel } from './ArtifactsPanel';
import { DaltonCosSharingCard, isDaltonCosSharingSettingVisible } from './dalton/DaltonCosSharingCard';
import { DaltonHomeTeamMemoryCard, isDaltonHomeTeamMemorySettingVisible } from './dalton/DaltonHomeTeamMemoryCard';

/** Chat: how a reply streams in, what the transcript shows while it runs and
 *  where the view goes meanwhile, and the composer's voice input. */
export function ChatPanel() {
  const { t } = useTranslation();
  const copy = useSettingCopy();
  const { preferences: prefsData } = usePreferences();
  const write = usePreferenceWrite();
  const daltonVisibility = useDaltonSettingsVisibility();

  const turnDisplay = readTurnDisplay(prefsData);
  const streamingMode = readStreamingMode(prefsData);
  const toolCallLayout = readToolCallLayout(prefsData);
  const replyScroll = readReplyScroll(prefsData);
  const composerTray = readComposerTray(prefsData);
  const voiceInput = (prefsData as Preferences | null)?.other_preference?.voice_input_enabled === true;

  return (
    <>
      <SettingsGroup title={t('settings:repliesGroup')}>
        <SegmentedRow
          {...copy(SETTINGS.turnDisplay)}
          value={turnDisplay}
          onChange={(v) => { if (v !== turnDisplay) void write(turnDisplayPatch(v)); }}
          options={[
            { value: 'lean', label: t('settings:turnDisplayLean') },
            { value: 'verbose', label: t('settings:turnDisplayVerbose') },
          ]}
        />
        <SegmentedRow
          {...copy(SETTINGS.streamingMode)}
          value={streamingMode}
          onChange={(v) => { if (v !== streamingMode) void write(streamingModePatch(v)); }}
          options={[
            { value: 'token', label: t('settings:streamingModeToken') },
            { value: 'paragraph', label: t('settings:streamingModeParagraph') },
          ]}
        />
        <SegmentedRow
          {...copy(SETTINGS.toolCallLayout)}
          value={toolCallLayout}
          onChange={(v) => { if (v !== toolCallLayout) void write(toolCallLayoutPatch(v)); }}
          options={[
            { value: 'status', label: t('settings:toolCallLayoutStatus') },
            { value: 'rows', label: t('settings:toolCallLayoutRows') },
          ]}
        />
        <SegmentedRow
          {...copy(SETTINGS.replyScroll)}
          value={replyScroll}
          onChange={(v) => { if (v !== replyScroll) void write(replyScrollPatch(v)); }}
          options={[
            { value: 'stay', label: t('settings:replyScrollStay') },
            { value: 'follow', label: t('settings:replyScrollFollow') },
            { value: 'follow_start', label: t('settings:replyScrollFollowStart') },
          ]}
        />
      </SettingsGroup>

      <SettingsGroup title={t('settings:composerGroup')}>
        <SegmentedRow
          {...copy(SETTINGS.composerTray)}
          value={composerTray}
          onChange={(v) => { if (v !== composerTray) void write(composerTrayPatch(v)); }}
          options={[
            { value: 'above', label: t('settings:composerTrayAbove') },
            { value: 'inside', label: t('settings:composerTrayInside') },
          ]}
        />
        <ToggleRow
          {...copy(SETTINGS.voiceInput)}
          checked={voiceInput}
          onChange={() => { void write({ other_preference: { voice_input_enabled: !voiceInput } }); }}
        />
      </SettingsGroup>

      {/* DALTON-HOOK(settings-reorg): merged Agent, Artifacts, and collaboration controls */}
      <AgentPanel />
      <ArtifactsPanel />
      {isDaltonCosSharingSettingVisible(daltonVisibility) && (
        <DaltonCosSharingCard ctx={daltonVisibility} />
      )}
      {isDaltonHomeTeamMemorySettingVisible(daltonVisibility) && (
        <DaltonHomeTeamMemoryCard ctx={daltonVisibility} />
      )}
    </>
  );
}
