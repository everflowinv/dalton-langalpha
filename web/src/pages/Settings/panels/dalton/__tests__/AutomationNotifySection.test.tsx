import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import i18n from '@/i18n';
import { renderWithProviders } from '@/test/utils';
import {
  AutomationNotifySection,
  formatReportProfileLabel,
  type NotifySectionTask,
} from '@/components/dalton/AutomationNotifySection';
import type { CapabilityId } from '@/hooks/useCapabilities';
import { setReportProfileCatalog } from '@/lib/dalton/reportProfileCatalog';
import { EVERFLOW_REPORT_PROFILE_CATALOG } from '@/lib/dalton/__tests__/reportProfileCatalogFixture';

const h = vi.hoisted(() => ({
  capabilities: new Set<CapabilityId>(['channel_gateway', 'channel_feishu', 'channel_discord']),
  isAdmin: false,
  preferences: {
    model_preference: {} as Record<string, unknown>,
    other_preference: {} as Record<string, unknown>,
  },
  isLoading: false,
  isLoaded: true,
  groups: [] as Array<{ chat_id: string; name: string }>,
  bindings: { weixin_account: null } as Record<string, unknown>,
  listeners: new Set<() => void>(),
  mutateAsync: vi.fn(async (patch: Record<string, unknown>) => {
    const mp = (patch.model_preference ?? {}) as Record<string, unknown>;
    const prevMp = h.preferences.model_preference;
    h.preferences = {
      ...h.preferences,
      model_preference: {
        ...prevMp,
        ...mp,
        ...(mp.dalton_notify_overrides
          ? {
              dalton_notify_overrides: {
                ...((prevMp.dalton_notify_overrides as Record<string, unknown>) ?? {}),
                ...(mp.dalton_notify_overrides as Record<string, unknown>),
              },
            }
          : {}),
        ...(mp.dalton_notify_routes
          ? {
              dalton_notify_routes: {
                ...((prevMp.dalton_notify_routes as Record<string, unknown>) ?? {}),
                ...(mp.dalton_notify_routes as Record<string, unknown>),
              },
            }
          : {}),
      },
    };
    for (const cb of h.listeners) cb();
    return h.preferences;
  }),
  updateCompanyNotify: vi.fn(
    async (
      automationId: string,
      payload: { notify_enabled?: boolean; notify_routes?: string[]; expected_config_version?: number },
    ) => ({
      ok: true,
      automation_id: automationId,
      dalton_notify_effective: payload.notify_enabled ?? true,
      dalton_notify_route_targets: payload.notify_routes ?? [],
      config_version: (payload.expected_config_version ?? 1) + 1,
    }),
  ),
}));

vi.mock('@/hooks/useCapabilities', () => ({
  useCapabilities: () => ({
    capabilities: h.capabilities,
    hasCapability: (req: CapabilityId | readonly CapabilityId[] | null | undefined) => {
      if (!req) return true;
      if (typeof req === 'string') return h.capabilities.has(req);
      return req.some((cap) => h.capabilities.has(cap));
    },
  }),
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => ({
    isAdmin: h.isAdmin,
    isInternal: true,
    isExternal: false,
    tier: h.isAdmin ? 'admin' : 'internal',
    status: 'ready',
  }),
}));

vi.mock('@/hooks/usePreferences', () => ({
  usePreferences: () => {
    const [, bump] = React.useState(0);
    React.useEffect(() => {
      const cb = () => bump((n) => n + 1);
      h.listeners.add(cb);
      return () => {
        h.listeners.delete(cb);
      };
    }, []);
    return {
      preferences: h.preferences,
      isLoading: h.isLoading,
      isLoaded: h.isLoaded,
    };
  },
}));

vi.mock('@/hooks/useUpdatePreferences', () => ({
  useUpdatePreferences: () => ({
    mutate: vi.fn(),
    mutateAsync: h.mutateAsync,
  }),
}));

vi.mock('@/pages/Settings/utils/daltonApi', () => ({
  fetchDaltonFeishuGroups: async () => ({ ok: true, groups: h.groups }),
  fetchDaltonChannelBindings: async () => h.bindings,
  updateCompanyAutomationNotify: (
    automationId: string,
    payload: { notify_enabled?: boolean; notify_routes?: string[]; expected_config_version?: number },
  ) => h.updateCompanyNotify(automationId, payload),
}));

function baseTask(over: Partial<NotifySectionTask> = {}): NotifySectionTask {
  return {
    automation_id: 'auto-custom-1',
    name: '每日投资组合复盘',
    dalton_notify_category: 'custom',
    dalton_notify_effective: false,
    dalton_notify_source: 'default',
    dalton_notify_route_targets: [],
    deleted_at: null,
    metadata: null,
    scope: 'personal',
    engine_kind: 'agent',
    ...over,
  };
}

beforeEach(() => {
  setReportProfileCatalog(EVERFLOW_REPORT_PROFILE_CATALOG);
});

describe('AutomationNotifySection', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh-CN');
    h.capabilities = new Set<CapabilityId>(['channel_gateway', 'channel_feishu', 'channel_discord']);
    h.isAdmin = false;
    h.isLoading = false;
    h.isLoaded = true;
    h.groups = [
      { chat_id: 'oc_long_group', name: 'TMT 半导体与 AI 产业链核心跟踪研究讨论群' },
      { chat_id: 'oc_morning', name: '投研晨会群' },
    ];
    h.bindings = { weixin_account: null };
    h.preferences = {
      model_preference: {
        dalton_notify_enabled: true,
        dalton_notify_targets: ['feishu:user:ou_me'],
        dalton_notify_target_labels: { 'feishu:user:ou_me': '个人飞书' },
        dalton_notify_overrides: {},
        dalton_notify_routes: {},
      },
      other_preference: {},
    };
    h.mutateAsync.mockClear();
    h.updateCompanyNotify.mockClear();
  });

  it('hides the entire section when no channel capability is enabled', () => {
    h.capabilities = new Set<CapabilityId>();
    const { container } = renderWithProviders(<AutomationNotifySection automation={baseTask()} />);
    expect(container).toBeEmptyDOMElement();
  });

  it('shows personal custom task switch off by default, enables it, and saves selected target route', async () => {
    renderWithProviders(<AutomationNotifySection automation={baseTask()} />);

    const toggle = screen.getByRole('switch');
    expect(toggle).toHaveAttribute('aria-checked', 'false');
    expect(screen.getByTestId('automation-notify-content-desc')).toHaveTextContent(
      '推送内容：结果摘要卡片（标题、结论、分节摘要，附打开完整对话的按钮）',
    );

    fireEvent.click(toggle);
    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({
        model_preference: {
          dalton_notify_overrides: {
            'automation:auto-custom-1': true,
          },
        },
      });
    });

    const pickerBtn = await screen.findByRole('button', { name: /选择目标/ });
    fireEvent.click(pickerBtn);

    const groupOption = await screen.findByRole('checkbox', {
      name: /TMT 半导体与 AI 产业链核心跟踪研究讨论群/,
    });
    // Long names wrap to two lines in the list instead of being cut off.
    const groupName = within(groupOption.closest('label') as HTMLElement).getByText(
      'TMT 半导体与 AI 产业链核心跟踪研究讨论群',
    );
    expect(groupName).toHaveClass('line-clamp-2');
    expect(groupName).not.toHaveClass('truncate');
    fireEvent.click(groupOption);

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({
        model_preference: {
          dalton_notify_routes: {
            'automation:auto-custom-1': ['feishu:chat:oc_long_group'],
          },
        },
      });
    });

    // Long group name chip carries full hover title and remove button
    const removeBtn = await screen.findByRole('button', {
      name: '移除 TMT 半导体与 AI 产业链核心跟踪研究讨论群',
    });
    expect(removeBtn.closest('[title="TMT 半导体与 AI 产业链核心跟踪研究讨论群"]')).toBeInTheDocument();
    expect(removeBtn).toHaveClass('tap-target');

    fireEvent.click(removeBtn);
    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({
        model_preference: {
          dalton_notify_routes: {
            'automation:auto-custom-1': [],
          },
        },
      });
    });
  });

  it('renders report_profile fixed-format description and price_move quiet note', () => {
    expect(formatReportProfileLabel('general-card-report')).toBe('通用卡片报告');
    expect(formatReportProfileLabel('ai-finance-daily')).toBe('AI + 金融日报');
    expect(formatReportProfileLabel('tsla-tracker')).toBe('TSLA 多空跟踪报告');

    const { rerender } = renderWithProviders(
      <AutomationNotifySection
        automation={baseTask({
          metadata: {
            report_profile: {
              profile: 'ai-finance-daily',
              report_targets: ['feishu:chat:oc_morning'],
              failure_targets: [],
            },
          },
        })}
      />,
    );
    expect(screen.getByTestId('automation-notify-content-desc')).toHaveTextContent(
      '推送内容：按《AI + 金融日报》固定格式',
    );
    // The report cards' targets are listed in the same "Send results to" section.
    expect(screen.getByTestId('automation-notify-report-targets')).toHaveTextContent('oc_morning');
    expect(screen.queryByTestId('automation-notify-price-move-note')).not.toBeInTheDocument();

    rerender(
      <AutomationNotifySection
        automation={baseTask({
          name: 'dalton-nvda-move-up',
          dalton_notify_category: 'price_move',
          dalton_notify_effective: true,
        })}
      />,
    );
    expect(screen.getByTestId('automation-notify-price-move-note')).toHaveTextContent(
      '结论出现实质变化或赔率调整时发送，常规波动保持静默。',
    );
  });

  it('explains background patrol tasks without rendering a toggle switch', () => {
    renderWithProviders(
      <AutomationNotifySection
        automation={baseTask({
          name: 'dalton-nvda-watch',
          dalton_notify_category: null,
          dalton_notify_effective: null,
        })}
      />,
    );
    expect(screen.queryByRole('switch')).not.toBeInTheDocument();
    expect(
      screen.getByText('此任务负责后台巡检与数据更新，运行结果直接保存在工作区，供后续研究调用。'),
    ).toBeInTheDocument();
  });

  it('shows master-off and bind-channel reasons with Settings links', async () => {
    h.preferences = {
      model_preference: {
        dalton_notify_enabled: false,
        dalton_notify_targets: [],
      },
      other_preference: {},
    };
    const { rerender } = renderWithProviders(<AutomationNotifySection automation={baseTask()} />);
    expect(screen.getByTestId('automation-notify-master-off-reason')).toHaveTextContent(
      '在「设置 → 通知」开启推送总开关后，即可按任务选择接收账号或群聊。',
    );
    expect(screen.getByRole('link', { name: /前往通知设置/ })).toHaveAttribute(
      'href',
      '/settings?tab=integrations#dalton-notify-targets',
    );

    h.preferences = {
      model_preference: {
        dalton_notify_enabled: true,
        dalton_notify_targets: [],
      },
      other_preference: {},
    };
    h.groups = [];
    rerender(<AutomationNotifySection automation={baseTask({ automation_id: 'auto-custom-2' })} />);
    await waitFor(() => {
      expect(screen.getByTestId('automation-notify-bind-channel-reason')).toHaveTextContent(
        '在「设置 → 通知」绑定飞书、微信或 Discord 后，即可在此选择接收方式。',
      );
    });
    expect(screen.getByRole('link', { name: /去绑定账号/ })).toHaveAttribute(
      'href',
      '/settings?tab=integrations#dalton-channel-bindings',
    );
  });

  it('renders company tasks read-only for members and editable via company notify endpoint for admins', async () => {
    const companyTask = baseTask({
      automation_id: 'company-agent-1',
      name: 'AI 行业日报',
      scope: 'company',
      notify_storage_mode: 'task_row',
      dalton_notify_source: 'task_row',
      dalton_notify_effective: true,
      dalton_notify_route_targets: ['feishu:chat:oc_morning'],
      config_version: 3,
    });

    h.isAdmin = false;
    const { rerender } = renderWithProviders(
      <AutomationNotifySection automation={companyTask} expectedConfigVersion={3} />,
    );
    expect(screen.queryByRole('switch')).not.toBeInTheDocument();
    expect(screen.getByTestId('automation-notify-readonly-status')).toHaveTextContent('已开启');
    expect(screen.getByTestId('automation-notify-readonly-reason')).toHaveTextContent(
      '此为团队共享任务，推送开关与接收群组由管理员统一设置。',
    );
    await waitFor(() => {
      expect(screen.getByTitle('投研晨会群')).toBeInTheDocument();
    });

    h.isAdmin = true;
    rerender(<AutomationNotifySection automation={companyTask} expectedConfigVersion={3} />);
    const adminSwitch = screen.getByRole('switch');
    expect(adminSwitch).toHaveAttribute('aria-checked', 'true');

    fireEvent.click(adminSwitch);
    await waitFor(() => {
      expect(h.updateCompanyNotify).toHaveBeenCalledWith('company-agent-1', {
        notify_enabled: false,
        expected_config_version: 3,
      });
    });
    expect(h.mutateAsync).not.toHaveBeenCalled();
  });

  it('renders company script content description and read-only view for non-admin members', () => {
    h.isAdmin = false;
    renderWithProviders(
      <AutomationNotifySection
        automation={baseTask({
          automation_id: 'data:semi-rescue-alert',
          name: 'data:semi-rescue-alert',
          scope: 'company',
          engine_kind: 'script',
          dalton_notify_category: 'data_task',
          dalton_notify_effective: true,
          dalton_notify_source: 'task_row',
          dalton_notify_route_targets: ['feishu:chat:oc_morning'],
          config_version: 2,
        })}
        expectedConfigVersion={2}
      />,
    );
    expect(screen.queryByRole('switch')).not.toBeInTheDocument();
    expect(screen.getByTestId('automation-notify-content-desc')).toHaveTextContent(
      '推送内容：结果摘要卡片（标题、结论、分节摘要，附打开完整对话的按钮）',
    );
    expect(screen.getByTestId('automation-notify-readonly-reason')).toHaveTextContent(
      '此为团队共享任务，推送开关与接收群组由管理员统一设置。',
    );
  });

  it('allows turning off a default-on personal task when no channel target is bound yet, while disabling turning on', async () => {
    h.preferences = {
      model_preference: {
        dalton_notify_enabled: true,
        dalton_notify_targets: [],
        dalton_notify_overrides: {},
        dalton_notify_routes: {},
      },
      other_preference: {},
    };
    h.groups = [];
    renderWithProviders(
      <AutomationNotifySection
        automation={baseTask({
          automation_id: 'auto-earnings-1',
          name: 'dalton-nvda-earnings',
          dalton_notify_category: 'earnings',
          dalton_notify_effective: true,
        })}
      />,
    );

    const toggle = screen.getByRole('switch');
    expect(toggle).toHaveAttribute('aria-checked', 'true');
    expect(toggle).not.toBeDisabled();

    fireEvent.click(toggle);
    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({
        model_preference: {
          dalton_notify_overrides: {
            'automation:auto-earnings-1': false,
          },
        },
      });
    });

    await waitFor(() => {
      expect(screen.getByRole('switch')).toHaveAttribute('aria-checked', 'false');
      expect(screen.getByRole('switch')).toBeDisabled();
    });
  });

  it('populates company target picker from available Discord channels and account settings so removed targets can be re-selected', async () => {
    h.isAdmin = true;
    h.bindings = {
      weixin_account: null,
      bindings: {
        feishu: { linked: true, platform: 'feishu', platform_user_id: 'ou_admin', platform_username: '管理员飞书', updated_at: null },
        discord: { linked: true, platform: 'discord', platform_user_id: '990011', platform_username: 'AdminDiscord', updated_at: null },
      },
      settings: {
        version: 'v1',
        apps: {
          discord: {
            chats: {
              'discord:123456789012345678': { name: '投研同步频道' },
            },
          },
        },
      },
      chat_bindings: [],
    };
    const companyTask = baseTask({
      automation_id: 'company-agent-2',
      name: '每日早报',
      scope: 'company',
      notify_storage_mode: 'task_row',
      dalton_notify_source: 'task_row',
      dalton_notify_effective: true,
      dalton_notify_route_targets: ['discord:channel:123456789012345678'],
      config_version: 2,
    });
    renderWithProviders(<AutomationNotifySection automation={companyTask} expectedConfigVersion={2} />);

    const pickerBtn = await screen.findByRole('button', { name: /选择目标/ });
    fireEvent.click(pickerBtn);

    const discordOpt = await screen.findByRole('checkbox', { name: /投研同步频道/ });
    expect(discordOpt).toBeChecked();

    // Remove the Discord channel from route — it must remain in candidate list as unchecked
    fireEvent.click(discordOpt);
    await waitFor(() => {
      expect(h.updateCompanyNotify).toHaveBeenCalledWith('company-agent-2', {
        notify_routes: [],
        expected_config_version: 2,
      });
    });
    await waitFor(() => {
      expect(screen.getByRole('checkbox', { name: /投研同步频道/ })).not.toBeChecked();
    });

    // Personal targets from account settings are also available as unchecked candidates
    expect(screen.getByRole('checkbox', { name: /AdminDiscord/ })).not.toBeChecked();
  });

  it('lets an admin pick, remove and read long names for company task targets', async () => {
    h.isAdmin = true;
    const longName = 'TMT 半导体与 AI 产业链核心跟踪研究讨论群';
    const companyTask = baseTask({
      automation_id: 'company-agent-3',
      name: '行业周报',
      scope: 'company',
      notify_storage_mode: 'task_row',
      dalton_notify_source: 'task_row',
      dalton_notify_effective: true,
      dalton_notify_route_targets: ['feishu:chat:oc_long_group'],
      config_version: 5,
    });
    renderWithProviders(<AutomationNotifySection automation={companyTask} expectedConfigVersion={5} />);

    // Chip shows the readable name; its remove button has the enlarged hit area.
    const removeBtn = await screen.findByRole('button', { name: `移除 ${longName}` });
    expect(removeBtn).toHaveClass('tap-target');

    fireEvent.click(screen.getByRole('button', { name: /选择目标/ }));
    const longOpt = await screen.findByRole('checkbox', { name: new RegExp(longName) });
    expect(longOpt).toBeChecked();
    const name = within(longOpt.closest('label') as HTMLElement).getByText(longName);
    expect(name).toHaveClass('line-clamp-2');
    expect(name).not.toHaveClass('truncate');

    fireEvent.click(screen.getByRole('checkbox', { name: /投研晨会群/ }));
    await waitFor(() => {
      expect(h.updateCompanyNotify).toHaveBeenCalledWith('company-agent-3', {
        notify_routes: ['feishu:chat:oc_long_group', 'feishu:chat:oc_morning'],
        expected_config_version: 5,
      });
    });

    await waitFor(() =>
      expect(screen.getByRole('button', { name: `移除 ${longName}` })).not.toBeDisabled(),
    );
    fireEvent.click(screen.getByRole('button', { name: `移除 ${longName}` }));
    await waitFor(() => {
      expect(h.updateCompanyNotify).toHaveBeenLastCalledWith('company-agent-3', {
        notify_routes: ['feishu:chat:oc_morning'],
        expected_config_version: 6,
      });
    });
  });

  it('lists an unnamed group once and keeps other targets when it is removed', async () => {
    h.groups = [
      { chat_id: 'oc_a', name: '' },
      { chat_id: 'oc_b', name: 'B 群' },
    ];
    h.preferences = {
      ...h.preferences,
      model_preference: {
        ...h.preferences.model_preference,
        dalton_notify_targets: [],
        dalton_notify_overrides: { 'automation:auto-custom-1': true },
        dalton_notify_routes: { 'automation:auto-custom-1': ['feishu:chat:oc_a'] },
      },
    };
    renderWithProviders(
      <AutomationNotifySection automation={baseTask({ dalton_notify_route_targets: ['feishu:chat:oc_a'] })} />,
    );

    fireEvent.click(await screen.findByRole('button', { name: /选择目标/ }));
    await screen.findByRole('checkbox', { name: /B 群/ });
    // Still in the group: one row under its fallback name, not a second "left the group" row.
    const aRows = screen.getAllByRole('checkbox', { name: /feishu:chat:oc_a/ });
    expect(aRows).toHaveLength(1);
    expect(aRows[0]).toBeChecked();
    expect(screen.queryByText(/已退群/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('checkbox', { name: /B 群/ }));
    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenLastCalledWith({
        model_preference: {
          dalton_notify_routes: { 'automation:auto-custom-1': ['feishu:chat:oc_a', 'feishu:chat:oc_b'] },
        },
      });
    });
    await waitFor(() =>
      expect(screen.getByRole('checkbox', { name: /feishu:chat:oc_a/ })).not.toBeDisabled(),
    );

    fireEvent.click(screen.getByRole('checkbox', { name: /feishu:chat:oc_a/ }));
    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenLastCalledWith({
        model_preference: {
          dalton_notify_routes: { 'automation:auto-custom-1': ['feishu:chat:oc_b'] },
        },
      });
    });
  });

  it('localizes report profile names in en-US', async () => {
    await i18n.changeLanguage('en-US');
    expect(formatReportProfileLabel('general-card-report')).toBe('General Card Report');
    expect(formatReportProfileLabel('ai-finance-daily')).toBe('AI + Finance Daily');
    expect(formatReportProfileLabel('tsla-tracker')).toBe('TSLA Bull/Bear Tracker Report');

    renderWithProviders(
      <AutomationNotifySection
        automation={baseTask({
          metadata: {
            report_profile: {
              profile: 'ai-finance-daily',
              report_targets: ['feishu:chat:oc_morning'],
              failure_targets: [],
            },
          },
        })}
      />,
    );
    expect(screen.getByTestId('automation-notify-content-desc')).toHaveTextContent(
      'Content: fixed format for "AI + Finance Daily"',
    );
  });
});
