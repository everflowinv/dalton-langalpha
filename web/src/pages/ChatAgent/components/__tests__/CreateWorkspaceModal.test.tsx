/**
 * Creating a workspace is instant now: the backend inserts a row on a machine
 * the user already has and returns 201, so there is no provisioning to watch.
 * The 201 body below is the live one from `POST /api/v1/workspaces` on :8060,
 * which came back in 4.5ms already `running` because its computer was up.
 */
import { useState } from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import type { Mock } from 'vitest';
import { act, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Route, Routes, useLocation, useNavigate } from 'react-router';

import { renderWithProviders } from '@/test/utils';
import { runAuthResets } from '@/lib/authResets';
import { queryKeys } from '@/lib/queryKeys';
import { FallbackComputersHost } from '@/components/CreateWorkspaceHost';

// DALTON-HOOK(settings-reorg): toggle isDaltonBuild and spy on openComputersPanel while preserving real store state
const brandMock = vi.hoisted(() => ({ isDaltonBuild: false }));
vi.mock('@/config/brand', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/config/brand')>()),
  get isDaltonBuild() {
    return brandMock.isDaltonBuild;
  },
}));

vi.mock('../../hooks/computerPanelStore', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../hooks/computerPanelStore')>();
  return {
    ...actual,
    openComputersPanel: vi.fn(actual.openComputersPanel),
  };
});

// DALTON-HOOK(settings-reorg): provide full Computers dialog API stubs so real FallbackComputersHost & ComputersDialogHost can render
vi.mock('@/hooks/useUser', () => ({ useUser: () => ({ user: null, isLoading: false, isError: false }) }));

vi.mock('../../utils/api', async () => {
  const { computersApi } = await import('./computersDialogApi');
  return {
    ...(await computersApi()),
    uploadWorkspaceFile: vi.fn(),
    startWorkspace: vi.fn(),
    setComputerSpec: vi.fn(),
  };
});

// DALTON-HOOK(workspace-dedup): mock toast, useCapabilities, and useCallerIdentity gate for coverage registration UX
vi.mock('@/components/ui/use-toast', () => ({
  toast: vi.fn(),
}));
vi.mock('@/hooks/useCapabilities', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/hooks/useCapabilities')>()),
  useCapabilities: vi.fn(),
}));
vi.mock('@/hooks/useCallerIdentity', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/hooks/useCallerIdentity')>()),
  useCallerIdentity: vi.fn(),
}));

import { toast } from '@/components/ui/use-toast';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useCapabilities } from '@/hooks/useCapabilities';
import { getComputerProviders, getComputers, startWorkspace, uploadWorkspaceFile } from '../../utils/api';
import {
  closeComputersPanel,
  computersHostMounted,
  openComputersPanel,
} from '../../hooks/computerPanelStore';
import ComputersDialogHost from '../ComputersDialogHost';
import CreateWorkspaceModal from '../CreateWorkspaceModal';

const mockUpload = uploadWorkspaceFile as Mock;
const mockGetComputers = getComputers as Mock;
const mockProviders = getComputerProviders as Mock;

// POST /api/v1/workspaces, captured verbatim.
const LIVE_CREATED = {
  workspace_id: 'da7f8dc7-509a-4903-be94-13dc509944a1',
  user_id: 'wp13-final-1789525377',
  name: 'WP16 UI probe',
  description: '',
  sandbox_id: '91885905-79ed-48dc-81ac-0a3d2d608458',
  computer_id: '5319ad0e-7835-4ca6-9541-b7c2961a7bf6',
  dir_name: 'wp16-ui-probe-8707',
  status: 'running',
  config: {},
  is_pinned: false,
  sort_order: 0,
  resource_tier: 'standard',
  is_always_on: false,
};

const PRIMARY_ID = LIVE_CREATED.computer_id;
const SECOND_ID = '3b788b47-352e-4cfb-94f0-920b599ea227';

function machine(computer_id: string, name: string, extra: Record<string, unknown> = {}) {
  return {
    computer_id,
    user_id: LIVE_CREATED.user_id,
    kind: 'daytona',
    name,
    status: 'running',
    resource_tier: 'standard',
    is_always_on: false,
    is_primary: false,
    workspace_count: 1,
    root_dir: '/home/workspace',
    ...extra,
  };
}

const PRIMARY = machine(PRIMARY_ID, 'Alpha Research', { is_primary: true });
const SECOND = machine(SECOND_ID, 'Second machine', { status: 'stopped' });

beforeEach(() => {
  vi.clearAllMocks();
  // DALTON-HOOK(settings-reorg): reset brand flag, computer panel store, and outcome watch between tests
  brandMock.isDaltonBuild = false;
  runAuthResets();
  vi.mocked(startWorkspace).mockResolvedValue({ workspace_id: LIVE_CREATED.workspace_id, status: 'running' });
  mockGetComputers.mockResolvedValue({ computers: [PRIMARY], total: 1 });
  mockProviders.mockResolvedValue({ providers: [{ kind: 'daytona', is_default: true, allowed: null }] });
  // DALTON-HOOK(workspace-dedup): default to colleague_sharing capability enabled for an internal member
  vi.mocked(useCapabilities).mockReturnValue({
    hasCapability: (cap: unknown) => cap === 'colleague_sharing',
  } as unknown as ReturnType<typeof useCapabilities>);
  vi.mocked(useCallerIdentity).mockReturnValue({
    isInternal: true,
  } as unknown as ReturnType<typeof useCallerIdentity>);
});

/** The route the page is on, for a way out that leaves it. */
function Path() {
  return <span data-testid="path">{useLocation().pathname}</span>;
}

function setup(
  onCreate: Mock,
  onComplete = vi.fn(),
  onClose = vi.fn(),
  options: { route?: string; withFallbackHost?: boolean } = {},
) {
  const { queryClient } = renderWithProviders(
    <>
      <Path />
      {/* DALTON-HOOK(settings-reorg): render real FallbackComputersHost when exercising Dalton in-place opening */}
      {options.withFallbackHost && <FallbackComputersHost />}
      <CreateWorkspaceModal
        isOpen
        onClose={onClose}
        onCreate={onCreate}
        onComplete={onComplete}
      />
    </>,
    // DALTON-HOOK(settings-reorg): pass initial route to verify in-place dialog does not leave the current page
    options.route ? { route: options.route } : undefined,
  );
  return { onComplete, onClose, queryClient };
}

// A computer whose first sandbox is still being built.
const PREPARING_PRIMARY = { ...PRIMARY, status: 'starting', provider_ref: null };
const NOTICE = "Alpha Research is being prepared. You can create a workspace on it once it's ready.";

describe('CreateWorkspaceModal', () => {
  it('opens the workspace straight away, with no provisioning screen', async () => {
    const user = userEvent.setup();
    const onCreate = vi.fn().mockResolvedValue(LIVE_CREATED);
    const { onComplete, onClose } = setup(onCreate);

    await user.type(screen.getByPlaceholderText(/name/i), 'WP16 UI probe');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    await waitFor(() => expect(onComplete).toHaveBeenCalledWith(LIVE_CREATED));
    expect(onClose).toHaveBeenCalled();
    expect(startWorkspace).not.toHaveBeenCalled();
    // No progress phase at all: nothing was provisioned and nothing uploaded.
    expect(screen.queryByText(/uploading files/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/^ready$/i)).not.toBeInTheDocument();
  });

  it.each([
    ['one computer', [PRIMARY]],
    ['one live computer beside a deleted one', [PRIMARY, { ...SECOND, status: 'deleted' }]],
  ])('offers no computer choice with %s, and names none', async (_case, computers) => {
    const user = userEvent.setup();
    mockGetComputers.mockResolvedValue({ computers, total: computers.length });
    const onCreate = vi.fn().mockResolvedValue(LIVE_CREATED);
    setup(onCreate);

    await waitFor(() => expect(mockGetComputers).toHaveBeenCalled());
    await user.type(screen.getByPlaceholderText(/name/i), 'Only machine');
    expect(screen.queryByRole('combobox', { name: 'Computer' })).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    await waitFor(() => expect(onCreate).toHaveBeenCalledWith({ name: 'Only machine', description: '' }));
  });

  it('lets the user put the workspace on another computer, starting from the primary', async () => {
    const user = userEvent.setup();
    mockGetComputers.mockResolvedValue({ computers: [SECOND, PRIMARY], total: 2 });
    const onCreate = vi.fn().mockResolvedValue({ ...LIVE_CREATED, computer_id: SECOND_ID });
    setup(onCreate);

    const choice = await screen.findByRole('combobox', { name: 'Computer' });
    expect(choice).toHaveValue(PRIMARY_ID);
    expect(screen.getByRole('option', { name: 'Alpha Research (Primary)' })).toBeInTheDocument();

    await user.selectOptions(choice, SECOND_ID);
    await user.type(screen.getByPlaceholderText(/name/i), 'On the second');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    await waitFor(() =>
      expect(onCreate).toHaveBeenCalledWith({ name: 'On the second', description: '', computerId: SECOND_ID }),
    );
  });

  it('names what each computer runs on once the providers differ', async () => {
    mockGetComputers.mockResolvedValue({
      computers: [PRIMARY, machine(SECOND_ID, 'Second machine', { kind: 'e2b' })],
      total: 2,
    });
    mockProviders.mockResolvedValue({
      providers: [
        { kind: 'daytona', is_default: true, allowed: null },
        { kind: 'e2b', is_default: false, allowed: true },
      ],
    });
    setup(vi.fn());

    expect(await screen.findByRole('option', { name: 'Alpha Research · Daytona (Primary)' })).toBeInTheDocument();
    expect(screen.getByRole('option', { name: 'Second machine · E2B' })).toBeInTheDocument();
  });

  it('has no resource-tier picker: the tier belongs to the machine', async () => {
    const onCreate = vi.fn().mockResolvedValue(LIVE_CREATED);
    setup(onCreate);
    expect(screen.queryByRole('radiogroup')).not.toBeInTheDocument();
    expect(screen.queryByRole('radio', { name: /performance/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('radio', { name: /max/i })).not.toBeInTheDocument();
  });

  it('keeps the user on the form and relays the quota service\'s sentence on a 429', async () => {
    const user = userEvent.setup();
    const platformMessage =
      'You have reached your workspace limit. Upgrade your plan to add more.';
    const onCreate = vi.fn().mockRejectedValue(
      Object.assign(new Error('Request failed with status code 429'), {
        status: 429,
        rateLimitInfo: { message: platformMessage, type: 'workspace_limit' },
      }),
    );
    const { onComplete } = setup(onCreate);

    await user.type(screen.getByPlaceholderText(/name/i), 'Denied');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    expect(await screen.findByText(platformMessage)).toBeInTheDocument();
    expect(onComplete).not.toHaveBeenCalled();
    // Still on the form, with the typed name intact.
    expect(screen.getByPlaceholderText(/name/i)).toHaveValue('Denied');
  });

  it('keeps the user on the form and names the workspace already holding the name', async () => {
    const user = userEvent.setup();
    const onCreate = vi.fn().mockRejectedValue(
      Object.assign(new Error('Request failed with status code 409'), {
        response: {
          status: 409,
          data: {
            detail: {
              code: 'workspace_name_taken',
              message: 'A workspace named "Research" already exists.',
              name: 'Research',
              workspace_id: LIVE_CREATED.workspace_id,
            },
          },
        },
      }),
    );
    const { onComplete } = setup(onCreate);

    const field = screen.getByPlaceholderText(/name/i);
    await user.type(field, 'research');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    expect(
      await screen.findByText('A workspace named "Research" already exists. Choose another name.'),
    ).toBeInTheDocument();
    expect(onComplete).not.toHaveBeenCalled();
    expect(field).toHaveValue('research');
  });

  it('caps the name at 80 characters as the server counts them, so an emoji is one', async () => {
    const user = userEvent.setup();
    setup(vi.fn());

    const field = screen.getByPlaceholderText(/name/i) as HTMLInputElement;
    await user.click(field);
    await user.paste('\u{1F4C8}'.repeat(90));

    expect(field.value).toBe('\u{1F4C8}'.repeat(80));
  });

  it('shows the upload run only when files are queued, and never an "initializing" step', async () => {
    const user = userEvent.setup();
    const onCreate = vi.fn().mockResolvedValue(LIVE_CREATED);
    mockUpload.mockResolvedValue({});
    const { onComplete } = setup(onCreate);

    await user.type(screen.getByPlaceholderText(/name/i), 'With files');
    const file = new File(['hello'], 'notes.txt', { type: 'text/plain' });
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    await user.upload(input, file);

    await user.click(screen.getByRole('button', { name: /^create$/i }));

    // The upload track appears; the old "Initializing workspace" step does not.
    expect(await screen.findByText(/uploading files/i)).toBeInTheDocument();
    expect(screen.queryByText(/initializing workspace/i)).not.toBeInTheDocument();
    await waitFor(() =>
      expect(mockUpload).toHaveBeenCalledWith(
        LIVE_CREATED.workspace_id,
        file,
        null,
        expect.any(Function),
      ),
    );
    // The workspace is only handed over when the user asks for it.
    expect(onComplete).not.toHaveBeenCalled();
  });
  it('waits for start before uploading to a stopped computer', async () => {
    const user = userEvent.setup();
    let ready!: (value: { workspace_id: string; status: string }) => void;
    vi.mocked(startWorkspace).mockReturnValueOnce(new Promise((resolve) => { ready = resolve; }));
    mockUpload.mockResolvedValue({});
    setup(vi.fn().mockResolvedValue({ ...LIVE_CREATED, status: 'stopped' }));
    await user.type(screen.getByPlaceholderText(/name/i), 'Stopped upload');
    await user.upload(document.querySelector('input[type="file"]') as HTMLInputElement,
      new File(['hello'], 'notes.txt', { type: 'text/plain' }));
    await user.click(screen.getByRole('button', { name: /^create$/i }));
    await waitFor(() => expect(startWorkspace).toHaveBeenCalledWith(LIVE_CREATED.workspace_id, { reason: 'create' }));
    expect(mockUpload).not.toHaveBeenCalled();
    ready({ workspace_id: LIVE_CREATED.workspace_id, status: 'running' });
    await waitFor(() => expect(mockUpload).toHaveBeenCalledTimes(1));
  });

  it('retries a failed start without recreating the workspace', async () => {
    const user = userEvent.setup();
    vi.mocked(startWorkspace).mockRejectedValueOnce(new Error('Start failed'));
    mockUpload.mockResolvedValue({});
    const create = vi.fn().mockResolvedValue({ ...LIVE_CREATED, status: 'stopped' });
    setup(create);
    await user.type(screen.getByPlaceholderText(/name/i), 'Retry upload');
    await user.upload(document.querySelector('input[type="file"]') as HTMLInputElement,
      new File(['hello'], 'notes.txt', { type: 'text/plain' }));
    await user.click(screen.getByRole('button', { name: /^create$/i }));
    expect(await screen.findByText('Start failed')).toBeInTheDocument();
    expect(mockUpload).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: /retry/i }));
    await waitFor(() => expect(mockUpload).toHaveBeenCalledTimes(1));
    expect(startWorkspace).toHaveBeenCalledTimes(2);
    expect(create).toHaveBeenCalledTimes(1);
  });

});


it('blocks backdrop, close and cancel while creation is pending', async () => {
  const user = userEvent.setup();
  let finish!: (value: typeof LIVE_CREATED) => void;
  const pending = new Promise<typeof LIVE_CREATED>((resolve) => { finish = resolve; });
  const { onClose, onComplete } = setup(vi.fn(() => pending));
  await user.type(screen.getByPlaceholderText(/name/i), 'Pending');
  await user.click(screen.getByRole('button', { name: /^create$/i }));
  expect(screen.getByRole('button', { name: /cancel/i })).toBeDisabled();
  const close = document.querySelector<HTMLButtonElement>('.cwm-close-btn')!;
  expect(close).toBeDisabled();
  await user.click(document.querySelector<HTMLElement>('.cwm-overlay')!);
  await user.click(close);
  expect(onClose).not.toHaveBeenCalled();
  finish(LIVE_CREATED);
  await waitFor(() => expect(onComplete).toHaveBeenCalledWith(LIVE_CREATED));
  expect(onClose).toHaveBeenCalledOnce();
});

describe('CreateWorkspaceModal, a computer still being prepared', () => {
  it('holds the form while the only computer is prepared, and lets go once it is ready', async () => {
    const user = userEvent.setup();
    mockGetComputers.mockResolvedValue({ computers: [PREPARING_PRIMARY], total: 1 });
    const onCreate = vi.fn().mockResolvedValue(LIVE_CREATED);
    const { queryClient } = setup(onCreate);

    await user.type(screen.getByPlaceholderText(/name/i), 'Too early');
    expect(await screen.findByText(NOTICE)).toBeInTheDocument();
    const create = screen.getByRole('button', { name: /^create$/i });
    expect(create).toBeDisabled();

    // What the status fan-out writes when the stream says running.
    act(() => {
      queryClient.setQueryData(queryKeys.computers.lists(), {
        computers: [{ ...PREPARING_PRIMARY, status: 'running' }],
        total: 1,
      });
    });
    await waitFor(() => expect(screen.queryByText(NOTICE)).not.toBeInTheDocument());
    expect(create).toBeEnabled();
    await user.click(create);
    await waitFor(() => expect(onCreate).toHaveBeenCalledWith({ name: 'Too early', description: '' }));
  });

  it('offers a computer being prepared as a choice it cannot take', async () => {
    const user = userEvent.setup();
    mockGetComputers.mockResolvedValue({ computers: [PREPARING_PRIMARY, SECOND], total: 2 });
    const onCreate = vi.fn().mockResolvedValue({ ...LIVE_CREATED, computer_id: SECOND_ID });
    setup(onCreate);

    const choice = await screen.findByRole('combobox', { name: 'Computer' });
    expect(screen.getByRole('option', { name: 'Alpha Research (Primary, Preparing)' })).toBeDisabled();
    // The primary is still where it starts, so the hold shows until another is picked.
    expect(screen.getByText(NOTICE)).toBeInTheDocument();

    await user.selectOptions(choice, SECOND_ID);
    expect(screen.queryByText(NOTICE)).not.toBeInTheDocument();
    await user.type(screen.getByPlaceholderText(/name/i), 'On the second');
    await user.click(screen.getByRole('button', { name: /^create$/i }));
    await waitFor(() =>
      expect(onCreate).toHaveBeenCalledWith({ name: 'On the second', description: '', computerId: SECOND_ID }),
    );
  });

  it('suffixes a non-primary computer being prepared', async () => {
    mockGetComputers.mockResolvedValue({
      computers: [PRIMARY, { ...SECOND, status: 'creating', provider_ref: null }],
      total: 2,
    });
    setup(vi.fn());
    await screen.findByRole('combobox', { name: 'Computer' });
    expect(screen.getByRole('option', { name: 'Second machine (Preparing)' })).toBeDisabled();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('holds nothing for a user with no computer yet, whose first workspace makes one', async () => {
    const user = userEvent.setup();
    mockGetComputers.mockResolvedValue({ computers: [], total: 0 });
    const onCreate = vi.fn().mockResolvedValue(LIVE_CREATED);
    setup(onCreate);

    await waitFor(() => expect(mockGetComputers).toHaveBeenCalled());
    await user.type(screen.getByPlaceholderText(/name/i), 'First');
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /^create$/i }));
    await waitFor(() => expect(onCreate).toHaveBeenCalled());
  });

  it("words the server's refusal for a computer the list had not yet seen being prepared", async () => {
    const user = userEvent.setup();
    const onCreate = vi.fn().mockRejectedValue(
      Object.assign(new Error('Request failed with status code 409'), {
        response: {
          status: 409,
          data: { detail: { code: 'computer_preparing', message: 'Computer is still being prepared' } },
        },
      }),
    );
    setup(onCreate);

    await user.type(screen.getByPlaceholderText(/name/i), 'Raced');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    expect(
      await screen.findByText("This computer is still being prepared. Try again once it's ready."),
    ).toBeInTheDocument();
    expect(screen.queryByText('Computer is still being prepared')).not.toBeInTheDocument();
  });

  it('offers to add a computer when the user has none and none is built for them', async () => {
    // DALTON-HOOK(settings-reorg): Dalton hides Settings' Computers section, so
    // clicking "Add a computer" mounts the real FallbackComputersHost in place
    // on /dashboard and closing the dialog leaves the user on /dashboard.
    brandMock.isDaltonBuild = true;
    const user = userEvent.setup();
    mockGetComputers.mockResolvedValue({ computers: [], total: 0 });
    const onCreate = vi.fn().mockRejectedValue(
      Object.assign(new Error('Request failed with status code 409'), {
        response: {
          status: 409,
          data: { detail: { code: 'needs_computer', message: 'Add a computer first.' } },
        },
      }),
    );
    const { onClose } = setup(onCreate, vi.fn(), vi.fn(), {
      route: '/dashboard',
      withFallbackHost: true,
    });

    await user.type(screen.getByPlaceholderText(/name/i), 'First');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    const card = await screen.findByRole('alert');
    expect(card).toHaveTextContent("Workspaces live on a computer, and you don't have one yet.");
    expect(screen.queryByText('Add a computer first.')).not.toBeInTheDocument();
    await user.click(within(card).getByRole('button', { name: 'Add a computer' }));
    expect(onClose).toHaveBeenCalled();
    // DALTON-HOOK(settings-reorg): assert real FallbackComputersHost opens and closes in place on /dashboard
    expect(openComputersPanel).toHaveBeenCalledWith({ view: 'create' });
    // The host lazy-loads ComputersDialogHost and its copy; the first load in this
    // file can take over the default 1s when the machine is busy.
    const form = await screen.findByRole('dialog', { name: 'New computer' }, { timeout: 10_000 });
    expect(screen.getByTestId('path')).toHaveTextContent('/dashboard');

    await user.click(within(form).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'New computer' })).not.toBeInTheDocument();
      expect(screen.queryByText('Computers', { selector: 'h3' })).not.toBeInTheDocument();
    });
    expect(screen.getByTestId('path')).toHaveTextContent('/dashboard');
  }, 15_000);

  // DALTON-HOOK(settings-reorg): navigating back from /dashboard to /chat while FallbackComputersHost holds an open dialog must yield to /chat's page host with only one dialog shown
  it('yields FallbackComputersHost to the page host on browser back from dashboard to chat', async () => {
    brandMock.isDaltonBuild = true;
    const user = userEvent.setup();
    mockGetComputers.mockResolvedValue({ computers: [], total: 0 });
    const onCreate = vi.fn().mockRejectedValue(
      Object.assign(new Error('Request failed with status code 409'), {
        response: {
          status: 409,
          data: { detail: { code: 'needs_computer', message: 'Add a computer first.' } },
        },
      }),
    );

    let nav!: ReturnType<typeof useNavigate>;
    function NavCapture() {
      nav = useNavigate();
      return null;
    }
    function DashboardPage() {
      const [open, setOpen] = useState(true);
      return (
        <CreateWorkspaceModal
          isOpen={open}
          onClose={() => setOpen(false)}
          onCreate={onCreate}
          onComplete={vi.fn()}
        />
      );
    }

    renderWithProviders(
      <>
        <NavCapture />
        <Path />
        <Routes>
          <Route path="/chat" element={<ComputersDialogHost />} />
          <Route path="/dashboard" element={<DashboardPage />} />
        </Routes>
        <FallbackComputersHost />
      </>,
      { route: '/chat' },
    );

    expect(screen.getByTestId('path')).toHaveTextContent('/chat');
    act(() => {
      nav('/dashboard');
    });
    expect(screen.getByTestId('path')).toHaveTextContent('/dashboard');

    await user.type(screen.getByPlaceholderText(/name/i), 'First');
    await user.click(screen.getByRole('button', { name: /^create$/i }));
    const card = await screen.findByRole('alert');
    await user.click(within(card).getByRole('button', { name: 'Add a computer' }));

    expect(await screen.findByRole('dialog', { name: 'New computer' })).toBeInTheDocument();
    expect(screen.getByTestId('path')).toHaveTextContent('/dashboard');

    // Simulate browser Back from /dashboard -> /chat: FallbackComputersHost yields to /chat's ComputersDialogHost.
    act(() => {
      nav(-1);
    });
    expect(screen.getByTestId('path')).toHaveTextContent('/chat');
    await waitFor(() => {
      expect(screen.getAllByRole('dialog', { name: 'New computer' })).toHaveLength(1);
      expect(screen.getAllByText('Computers', { selector: 'h3' })).toHaveLength(1);
    });
  });

  // DALTON-HOOK(settings-reorg): keep FallbackComputersHost mounted after closing the dialog until background preparation finishes and announces its toast
  it('keeps FallbackComputersHost mounted on dashboard until background preparation finishes and toasts', async () => {
    brandMock.isDaltonBuild = true;
    const preparing = machine(PRIMARY_ID, 'Alpha Research', {
      status: 'starting',
      provider_ref: null,
      is_primary: true,
    });
    const ready = machine(PRIMARY_ID, 'Alpha Research', {
      status: 'running',
      provider_ref: 'sandbox-ready-1',
      is_primary: true,
    });
    mockGetComputers.mockResolvedValue({ computers: [preparing], total: 1 });

    const { queryClient } = renderWithProviders(
      <>
        <Path />
        <FallbackComputersHost />
      </>,
      { route: '/dashboard' },
    );

    act(() => openComputersPanel({ view: 'list' }));
    const dialog = await screen.findByRole('dialog', { name: 'Computers' });
    expect(dialog).toBeInTheDocument();
    // Wait for the initial computers list to load and ComputersDialogHost's outcome-watch effect
    // to record the preparing machine before closing the dialog.
    expect(await within(dialog).findByText('Alpha Research')).toBeInTheDocument();
    await act(async () => {});

    // Closing the dialog while preparation is still running must keep the fallback host mounted.
    act(() => closeComputersPanel());
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Computers' })).not.toBeInTheDocument();
    });
    expect(computersHostMounted()).toBe(true);

    // Once preparation settles to running, the fallback host announces the toast and then unmounts.
    mockGetComputers.mockResolvedValue({ computers: [ready], total: 1 });
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: queryKeys.computers.lists() });
    });

    await waitFor(() => {
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: expect.stringContaining('Alpha Research'),
        }),
      );
    });
    await waitFor(() => {
      expect(computersHostMounted()).toBe(false);
    });
    expect(screen.getByTestId('path')).toHaveTextContent('/dashboard');
  });

  it("offers the computer whose backup is off when that is why Home can't live anywhere", async () => {
    const user = userEvent.setup();
    mockGetComputers.mockResolvedValue({ computers: [], total: 0 });
    const onCreate = vi.fn().mockRejectedValue(
      Object.assign(new Error('Request failed with status code 409'), {
        response: {
          status: 409,
          data: {
            detail: { code: 'needs_backup', message: 'Turn on backup.', computer_id: SECOND_ID, computer_name: 'Office Mac' },
          },
        },
      }),
    );
    const { onClose } = setup(onCreate);

    await user.type(screen.getByPlaceholderText(/name/i), 'First');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    const card = await screen.findByRole('alert');
    expect(card).toHaveTextContent(
      "Backup is off on Office Mac, so Home can't live there. Turn backup on, and Office Mac can be Home's computer.",
    );
    await user.click(within(card).getByRole('button', { name: 'Open Office Mac' }));
    expect(onClose).toHaveBeenCalled();
    expect(openComputersPanel).toHaveBeenCalledWith({ view: 'details', computerId: SECOND_ID, returnTo: 'settings' });
    expect(screen.getByTestId('path')).toHaveTextContent('/settings');
  });
});

// DALTON-HOOK(workspace-dedup): duplicate company workspace refusal UX (open readable, ask owner, i18n, name-change reset, create anyway)
describe('CreateWorkspaceModal, duplicate company workspace', () => {
  it('offers "Open this workspace" for readable matches using i18n copy and navigates there on click', async () => {
    const user = userEvent.setup();
    const existingId = '99999999-9999-4999-8999-999999999999';
    const onCreate = vi.fn().mockRejectedValue(
      Object.assign(new Error('Request failed with status code 409'), {
        response: {
          status: 409,
          data: {
            detail: {
              code: 'company_workspace_exists',
              message: '服务端中文提示不应直接展示',
              matches: [
                {
                  workspace_id: existingId,
                  workspace_name: 'ANT',
                  owner_name: 'Richard',
                  lead_analyst_name: 'Richard',
                  ticker: 'ANT',
                  can_read: true,
                },
              ],
            },
          },
        },
      }),
    );
    const { onClose, onComplete } = setup(onCreate);

    await user.type(screen.getByPlaceholderText(/name/i), 'Anthropic');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    const card = await screen.findByRole('alert');
    expect(card).toHaveTextContent('Anthropic already has a workspace "ANT"');
    expect(card).toHaveTextContent('Richard');
    expect(card).not.toHaveTextContent('服务端中文提示不应直接展示');
    expect(onComplete).not.toHaveBeenCalled();

    await user.click(within(card).getByRole('button', { name: 'Open this workspace' }));
    expect(onClose).toHaveBeenCalled();
    expect(screen.getByTestId('path')).toHaveTextContent(`/chat/${existingId}`);
  });

  it('shows share notice for unreadable matches, clears on edit, and resubmits the 409 name on "Create anyway"', async () => {
    const user = userEvent.setup();
    const onCreate = vi
      .fn()
      .mockRejectedValueOnce(
        Object.assign(new Error('Request failed with status code 409'), {
          response: {
            status: 409,
            data: {
              detail: {
                code: 'company_workspace_exists',
                message: '服务端中文提示不应直接展示',
                matches: [
                  {
                    workspace_name: 'Anthropic',
                    owner_name: 'CY',
                    can_read: false,
                  },
                ],
              },
            },
          },
        }),
      )
      .mockResolvedValueOnce(LIVE_CREATED);
    const { onComplete } = setup(onCreate);

    const input = screen.getByPlaceholderText(/name/i);
    await user.type(input, 'Anthropic');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    const card = await screen.findByRole('alert');
    expect(card).toHaveTextContent('Anthropic already has a workspace "Anthropic" (owner: CY)');
    expect(card).toHaveTextContent('Ask the owner to share access');
    expect(card).not.toHaveTextContent('服务端中文提示不应直接展示');
    expect(within(card).queryByRole('button', { name: 'Open this workspace' })).not.toBeInTheDocument();

    await user.click(within(card).getByRole('button', { name: 'Create anyway' }));
    await waitFor(() =>
      expect(onCreate).toHaveBeenLastCalledWith({
        name: 'Anthropic',
        description: '',
        allowDuplicateCompany: true,
      }),
    );
    await waitFor(() => expect(onComplete).toHaveBeenCalledWith(LIVE_CREATED));
  });

  it('clears the duplicate notice when the user edits the name, and ignores stale in-flight 409s', async () => {
    const user = userEvent.setup();
    let rejectFirst!: (err: unknown) => void;
    const firstPending = new Promise<typeof LIVE_CREATED>((_resolve, reject) => {
      rejectFirst = reject;
    });
    const onCreate = vi
      .fn()
      .mockReturnValueOnce(firstPending)
      .mockRejectedValueOnce(
        Object.assign(new Error('Request failed with status code 409'), {
          response: {
            status: 409,
            data: {
              detail: {
                code: 'company_workspace_exists',
                message: 'dup',
                matches: [{ workspace_name: 'NVDA', owner_name: 'Richard', can_read: false }],
              },
            },
          },
        }),
      );
    setup(onCreate);

    const input = screen.getByPlaceholderText(/name/i);
    await user.type(input, 'Anthropic');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    // Edit the name while the "Anthropic" request is still in flight.
    await user.clear(input);
    await user.type(input, 'NVDA');

    await act(async () => {
      rejectFirst(
        Object.assign(new Error('Request failed with status code 409'), {
          response: {
            status: 409,
            data: {
              detail: {
                code: 'company_workspace_exists',
                message: 'stale',
                matches: [{ workspace_name: 'ANT', owner_name: 'Richard', can_read: false }],
              },
            },
          },
        }),
      );
    });

    // Stale 409 for "Anthropic" must not render while input holds "NVDA".
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();

    // Now submit "NVDA" and verify the 409 notice renders, then clears on edit.
    await user.click(screen.getByRole('button', { name: /^create$/i }));
    const card = await screen.findByRole('alert');
    expect(card).toHaveTextContent('NVDA already has a workspace "NVDA"');

    await user.type(input, ' Corp');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('submits coverageKind/ticker/displayName when Company is selected and defaults to Other', async () => {
    const user = userEvent.setup();
    const onCreate = vi.fn().mockResolvedValue(LIVE_CREATED);
    const { onComplete } = setup(onCreate);

    // Default selection is "Other" -> no ticker/displayName fields rendered.
    const otherBtn = screen.getByRole('button', { name: 'Other' });
    expect(otherBtn).toHaveAttribute('aria-pressed', 'true');
    expect(screen.queryByLabelText(/ticker/i)).not.toBeInTheDocument();

    // Select Company, fill ticker and company name, and submit.
    await user.click(screen.getByRole('button', { name: 'Company' }));
    await user.type(screen.getByPlaceholderText(/enter workspace name/i), 'Nvidia');
    await user.type(screen.getByLabelText(/ticker/i), 'NVDA');
    await user.type(screen.getByLabelText(/company name/i), 'NVIDIA Corporation');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    await waitFor(() =>
      expect(onCreate).toHaveBeenCalledWith({
        name: 'Nvidia',
        description: '',
        coverageKind: 'company',
        ticker: 'NVDA',
        displayName: 'NVIDIA Corporation',
      }),
    );
    await waitFor(() => expect(onComplete).toHaveBeenCalledWith(LIVE_CREATED));
  });

  it('prefills Type, Ticker, and Company Name from 409 suggestion and lets user edit before Create anyway', async () => {
    const user = userEvent.setup();
    const onCreate = vi
      .fn()
      .mockRejectedValueOnce(
        Object.assign(new Error('Request failed with status code 409'), {
          response: {
            status: 409,
            data: {
              detail: {
                code: 'company_workspace_exists',
                message: 'dup',
                matches: [{ workspace_name: 'NVDA', owner_name: 'Richard', can_read: true }],
                suggestion: {
                  coverage_kind: 'company',
                  ticker: 'NVDA',
                  display_name: 'NVIDIA Corporation',
                },
              },
            },
          },
        }),
      )
      .mockResolvedValueOnce({
        ...LIVE_CREATED,
        coverage_unit_warning: '股票代码 NVDA.US 已被其他覆盖单元登记，工作区已创建但未自动登记覆盖单元。',
      });
    const { onComplete } = setup(onCreate);

    await user.type(screen.getByPlaceholderText(/enter workspace name/i), 'Nvidia');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    const card = await screen.findByRole('alert');
    expect(screen.getByRole('button', { name: 'Company' })).toHaveAttribute('aria-pressed', 'true');
    const tickerInput = screen.getByLabelText(/ticker/i) as HTMLInputElement;
    const companyInput = screen.getByLabelText(/company name/i) as HTMLInputElement;
    expect(tickerInput.value).toBe('NVDA');
    expect(companyInput.value).toBe('NVIDIA Corporation');

    // User can edit the prefilled ticker before clicking Create anyway.
    await user.clear(tickerInput);
    await user.type(tickerInput, 'NVDA.US');
    await user.click(within(card).getByRole('button', { name: 'Create anyway' }));

    await waitFor(() =>
      expect(onCreate).toHaveBeenLastCalledWith({
        name: 'Nvidia',
        description: '',
        allowDuplicateCompany: true,
        coverageKind: 'company',
        ticker: 'NVDA.US',
        displayName: 'NVIDIA Corporation',
      }),
    );
    await waitFor(() => expect(onComplete).toHaveBeenCalled());
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({
        title: 'Workspace created, coverage unit not registered',
        description: '股票代码 NVDA.US 已被其他覆盖单元登记，工作区已创建但未自动登记覆盖单元。',
      }),
    );
  });

  it('supports Sector type and Chinese i18n labels', async () => {
    const user = userEvent.setup();
    const { default: i18n } = await import('@/i18n');
    await i18n.changeLanguage('zh-CN');
    try {
      const onCreate = vi.fn().mockResolvedValue(LIVE_CREATED);
      setup(onCreate);

      expect(screen.getByRole('button', { name: '其他' })).toHaveAttribute('aria-pressed', 'true');
      await user.click(screen.getByRole('button', { name: '行业' }));
      expect(screen.queryByLabelText(/股票代码/)).not.toBeInTheDocument();
      await user.type(screen.getByPlaceholderText('输入工作区名称'), '半导体');
      await user.type(screen.getByLabelText(/行业名/), '半导体行业');
      await user.click(screen.getByRole('button', { name: '创建' }));

      await waitFor(() =>
        expect(onCreate).toHaveBeenCalledWith({
          name: '半导体',
          description: '',
          coverageKind: 'sector',
          displayName: '半导体行业',
        }),
      );
    } finally {
      await i18n.changeLanguage('en-US');
    }
  });

  // DALTON-HOOK(workspace-dedup): 409 coverage_suggestion confirmation when Type is Other (Register & Create vs Create without registering)
  it('prompts on 409 coverage_suggestion with prefilled fields and supports Register & Create or Create without registering', async () => {
    const user = userEvent.setup();
    const suggestionErr = Object.assign(new Error('Request failed with status code 409'), {
      response: {
        status: 409,
        data: {
          detail: {
            code: 'coverage_suggestion',
            message: '「Nvidia」识别为公司（代码 NVDA）',
            suggestion: {
              coverage_kind: 'company',
              ticker: 'NVDA',
              display_name: 'NVIDIA Corporation',
            },
          },
        },
      },
    });

    // 1. Register & Create path (allows editing prefilled fields before confirming)
    const onCreateRegister = vi
      .fn()
      .mockRejectedValueOnce(suggestionErr)
      .mockResolvedValueOnce(LIVE_CREATED);
    const first = setup(onCreateRegister);

    await user.type(screen.getByPlaceholderText(/enter workspace name/i), 'Nvidia');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    const card = await screen.findByRole('alert');
    expect(card).toHaveTextContent('"Nvidia" looks like a company (NVDA).');
    expect(screen.getByRole('button', { name: 'Company' })).toHaveAttribute('aria-pressed', 'true');
    const tickerInput = screen.getByLabelText(/ticker/i) as HTMLInputElement;
    expect(tickerInput.value).toBe('NVDA');
    await user.clear(tickerInput);
    await user.type(tickerInput, 'NVDA.US');
    await user.click(within(card).getByRole('button', { name: 'Register & Create' }));

    await waitFor(() =>
      expect(onCreateRegister).toHaveBeenLastCalledWith({
        name: 'Nvidia',
        description: '',
        coverageKind: 'company',
        ticker: 'NVDA.US',
        displayName: 'NVIDIA Corporation',
      }),
    );
    await waitFor(() => expect(first.onComplete).toHaveBeenCalledWith(LIVE_CREATED));

    // 2. Create without registering path (submits skipCoverageSuggestion: true and omits coverage fields)
    const { unmount } = renderWithProviders(<></>);
    unmount();
    vi.clearAllMocks();
    mockGetComputers.mockResolvedValue({ computers: [PRIMARY], total: 1 });
    const onCreateSkip = vi
      .fn()
      .mockRejectedValueOnce(suggestionErr)
      .mockResolvedValueOnce(LIVE_CREATED);
    const second = setup(onCreateSkip);

    const nameInputs = screen.getAllByPlaceholderText(/enter workspace name/i);
    await user.type(nameInputs[nameInputs.length - 1], 'Nvidia');
    const createBtns = screen.getAllByRole('button', { name: /^create$/i });
    await user.click(createBtns[createBtns.length - 1]);

    const alerts = await screen.findAllByRole('alert');
    const latestCard = alerts[alerts.length - 1];
    await user.click(within(latestCard).getByRole('button', { name: 'Create without registering' }));

    await waitFor(() =>
      expect(onCreateSkip).toHaveBeenLastCalledWith({
        name: 'Nvidia',
        description: '',
        skipCoverageSuggestion: true,
      }),
    );
    await waitFor(() => expect(second.onComplete).toHaveBeenCalledWith(LIVE_CREATED));
  });

  // DALTON-HOOK(workspace-dedup): length hints on ticker/display_name without blocking submission, and bilingual structured warning rendering
  it('shows length hints without blocking long ticker submit, and renders structured coverage warnings in English and Chinese', async () => {
    const user = userEvent.setup();
    const longTicker = 'A'.repeat(33);
    const onCreateEn = vi.fn().mockResolvedValue({
      ...LIVE_CREATED,
      coverage_unit_warning: '服务端中文文案不应在英文界面显示',
      coverage_unit_warning_detail: {
        code: 'ticker_too_long',
        params: { max_length: 32 },
      },
    });
    setup(onCreateEn);

    await user.click(screen.getByRole('button', { name: 'Company' }));
    expect(screen.getByText('Max 32 characters')).toBeInTheDocument();
    expect(screen.getByText('Max 120 characters')).toBeInTheDocument();

    await user.type(screen.getByPlaceholderText(/enter workspace name/i), 'LongCo');
    await user.type(screen.getByLabelText(/ticker/i), longTicker);
    expect(screen.getByText(/Max 32 characters \(currently 33\)/)).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /^create$/i }));
    await waitFor(() =>
      expect(onCreateEn).toHaveBeenCalledWith({
        name: 'LongCo',
        description: '',
        coverageKind: 'company',
        ticker: longTicker,
      }),
    );
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({
        title: 'Workspace created, coverage unit not registered',
        description:
          'Ticker cannot exceed 32 characters. The workspace was created without auto-registering a coverage unit.',
      }),
    );

    // Chinese locale renders Chinese copy from structured code + params
    const { default: i18n } = await import('@/i18n');
    await i18n.changeLanguage('zh-CN');
    try {
      vi.clearAllMocks();
      mockGetComputers.mockResolvedValue({ computers: [PRIMARY], total: 1 });
      const onCreateZh = vi.fn().mockResolvedValue({
        ...LIVE_CREATED,
        coverage_unit_warning: 'fallback',
        coverage_unit_warning_detail: {
          code: 'ticker_conflict',
          params: { ticker: 'NVDA' },
        },
      });
      setup(onCreateZh);
      const nameInputs = screen.getAllByPlaceholderText('输入工作区名称');
      await user.type(nameInputs[nameInputs.length - 1], 'Nvidia');
      const createBtns = screen.getAllByRole('button', { name: '创建' });
      await user.click(createBtns[createBtns.length - 1]);

      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith(
          expect.objectContaining({
            title: '工作区已创建，覆盖单元未登记',
            description:
              '股票代码 NVDA 已被其他覆盖单元登记，工作区已创建但未自动登记覆盖单元。',
          }),
        ),
      );
    } finally {
      await i18n.changeLanguage('en-US');
    }
  });

  // DALTON-HOOK(workspace-dedup): hides coverage fields when colleague_sharing capability is off
  it('hides coverage unit fields when colleague_sharing capability is off', async () => {
    const user = userEvent.setup();
    vi.mocked(useCapabilities).mockReturnValue({
      hasCapability: () => false,
    } as unknown as ReturnType<typeof useCapabilities>);
    const onCreateDisabled = vi.fn().mockResolvedValue(LIVE_CREATED);
    renderWithProviders(
      <CreateWorkspaceModal isOpen onClose={vi.fn()} onCreate={onCreateDisabled} />,
    );

    expect(screen.queryByRole('button', { name: 'Company' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Sector' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Other' })).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/ticker/i)).not.toBeInTheDocument();
    await user.type(screen.getByPlaceholderText(/enter workspace name/i), 'My Research');
    await user.click(screen.getByRole('button', { name: /^create$/i }));
    await waitFor(() =>
      expect(onCreateDisabled).toHaveBeenCalledWith({
        name: 'My Research',
        description: '',
      }),
    );
  });

  // DALTON-HOOK(coverage-units): hides coverage fields for external members even when colleague_sharing is enabled
  it('hides coverage unit fields for external members even when colleague_sharing is enabled', async () => {
    const user = userEvent.setup();
    vi.mocked(useCapabilities).mockReturnValue({
      hasCapability: (cap: unknown) => cap === 'colleague_sharing',
    } as unknown as ReturnType<typeof useCapabilities>);
    vi.mocked(useCallerIdentity).mockReturnValue({
      isInternal: false,
    } as unknown as ReturnType<typeof useCallerIdentity>);
    const onCreateExternal = vi.fn().mockResolvedValue(LIVE_CREATED);
    renderWithProviders(
      <CreateWorkspaceModal isOpen onClose={vi.fn()} onCreate={onCreateExternal} />,
    );

    expect(screen.queryByRole('button', { name: 'Company' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Sector' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Other' })).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/ticker/i)).not.toBeInTheDocument();
    await user.type(screen.getByPlaceholderText(/enter workspace name/i), 'External Research');
    await user.click(screen.getByRole('button', { name: /^create$/i }));
    await waitFor(() =>
      expect(onCreateExternal).toHaveBeenCalledWith({
        name: 'External Research',
        description: '',
      }),
    );
  });

  // DALTON-HOOK(workspace-dedup): 409 coverage_suggestion when capability is not yet active (shows create without registering, never generic error)
  it('shows coverage suggestion with Create without registering when colleague_sharing is not active', async () => {
    const user = userEvent.setup();
    vi.mocked(useCapabilities).mockReturnValue({
      hasCapability: () => false,
    } as unknown as ReturnType<typeof useCapabilities>);

    const suggestionErr = Object.assign(new Error('Request failed with status code 409'), {
      response: {
        status: 409,
        data: {
          detail: {
            code: 'coverage_suggestion',
            message: '「Nvidia」识别为公司（代码 NVDA）',
            suggestion: {
              coverage_kind: 'company',
              ticker: 'NVDA',
              display_name: 'NVIDIA Corporation',
            },
          },
        },
      },
    });
    const onCreate = vi
      .fn()
      .mockRejectedValueOnce(suggestionErr)
      .mockResolvedValueOnce(LIVE_CREATED);
    const { onComplete } = setup(onCreate);

    expect(screen.queryByRole('button', { name: 'Company' })).not.toBeInTheDocument();

    await user.type(screen.getByPlaceholderText(/enter workspace name/i), 'Nvidia');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    const card = await screen.findByRole('alert');
    expect(card).toHaveTextContent('"Nvidia" looks like a company (NVDA).');
    expect(within(card).queryByRole('button', { name: 'Register & Create' })).not.toBeInTheDocument();
    await user.click(within(card).getByRole('button', { name: 'Create without registering' }));

    await waitFor(() =>
      expect(onCreate).toHaveBeenLastCalledWith({
        name: 'Nvidia',
        description: '',
        skipCoverageSuggestion: true,
      }),
    );
    await waitFor(() => expect(onComplete).toHaveBeenCalledWith(LIVE_CREATED));
  });

  // DALTON-HOOK(workspace-dedup): capabilities query completing after submit starts or after 409 arrives still shows notice and prefills
  it('handles coverage_suggestion when capabilities query finishes after submit starts or after 409 arrives', async () => {
    const user = userEvent.setup();
    const suggestionErr = Object.assign(new Error('Request failed with status code 409'), {
      response: {
        status: 409,
        data: {
          detail: {
            code: 'coverage_suggestion',
            message: '「Nvidia」识别为公司（代码 NVDA）',
            suggestion: {
              coverage_kind: 'company',
              ticker: 'NVDA',
              display_name: 'NVIDIA Corporation',
            },
          },
        },
      },
    });

    // Order A: capabilities still loading when submit starts, resolves colleague_sharing=true while onCreate is in-flight
    let capsState = {
      hasCapability: () => false,
    } as unknown as ReturnType<typeof useCapabilities>;
    vi.mocked(useCapabilities).mockImplementation(() => capsState);

    let rejectFirst!: (err: unknown) => void;
    const pendingCreate = new Promise<typeof LIVE_CREATED>((_resolve, reject) => {
      rejectFirst = reject;
    });
    const onCreateOrderA = vi
      .fn()
      .mockReturnValueOnce(pendingCreate)
      .mockResolvedValueOnce(LIVE_CREATED);
    const onCompleteA = vi.fn();
    const viewA = renderWithProviders(
      <CreateWorkspaceModal isOpen onClose={vi.fn()} onCreate={onCreateOrderA} onComplete={onCompleteA} />,
    );

    await user.type(screen.getByPlaceholderText(/enter workspace name/i), 'Nvidia');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    // DALTON-HOOK(coverage-units): capabilities resolve while submit is still in flight
    capsState = {
      hasCapability: (cap: unknown) => cap === 'colleague_sharing',
    } as unknown as ReturnType<typeof useCapabilities>;
    viewA.rerender(
      <CreateWorkspaceModal isOpen onClose={vi.fn()} onCreate={onCreateOrderA} onComplete={onCompleteA} />,
    );

    await act(async () => {
      rejectFirst(suggestionErr);
    });

    const cardA = await screen.findByRole('alert');
    expect(cardA).toHaveTextContent('"Nvidia" looks like a company (NVDA).');
    expect(screen.getByRole('button', { name: 'Company' })).toHaveAttribute('aria-pressed', 'true');
    expect((screen.getByLabelText(/ticker/i) as HTMLInputElement).value).toBe('NVDA');
    expect((screen.getByLabelText(/company name/i) as HTMLInputElement).value).toBe('NVIDIA Corporation');

    await user.click(within(cardA).getByRole('button', { name: 'Register & Create' }));
    await waitFor(() =>
      expect(onCreateOrderA).toHaveBeenLastCalledWith({
        name: 'Nvidia',
        description: '',
        coverageKind: 'company',
        ticker: 'NVDA',
        displayName: 'NVIDIA Corporation',
      }),
    );
    await waitFor(() => expect(onCompleteA).toHaveBeenCalledWith(LIVE_CREATED));
    viewA.unmount();

    // DALTON-HOOK(coverage-units): Order B — 409 coverage_suggestion arrives BEFORE capabilities finish; capabilities then resolve colleague_sharing=true
    capsState = {
      hasCapability: () => false,
    } as unknown as ReturnType<typeof useCapabilities>;
    const onCreateOrderB = vi
      .fn()
      .mockRejectedValueOnce(suggestionErr)
      .mockResolvedValueOnce(LIVE_CREATED);
    const onCompleteB = vi.fn();
    const viewB = renderWithProviders(
      <CreateWorkspaceModal isOpen onClose={vi.fn()} onCreate={onCreateOrderB} onComplete={onCompleteB} />,
    );

    await user.type(screen.getByPlaceholderText(/enter workspace name/i), 'Nvidia');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    const cardBInitial = await screen.findByRole('alert');
    expect(cardBInitial).toHaveTextContent('"Nvidia" looks like a company (NVDA).');
    expect(within(cardBInitial).getByRole('button', { name: 'Create without registering' })).toBeInTheDocument();
    expect(within(cardBInitial).queryByRole('button', { name: 'Register & Create' })).not.toBeInTheDocument();

    // DALTON-HOOK(coverage-units): capabilities resolve after the 409 response
    capsState = {
      hasCapability: (cap: unknown) => cap === 'colleague_sharing',
    } as unknown as ReturnType<typeof useCapabilities>;
    viewB.rerender(
      <CreateWorkspaceModal isOpen onClose={vi.fn()} onCreate={onCreateOrderB} onComplete={onCompleteB} />,
    );

    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Company' })).toHaveAttribute('aria-pressed', 'true'),
    );
    expect((screen.getByLabelText(/ticker/i) as HTMLInputElement).value).toBe('NVDA');
    expect((screen.getByLabelText(/company name/i) as HTMLInputElement).value).toBe('NVIDIA Corporation');

    const cardBAfter = screen.getByRole('alert');
    await user.click(within(cardBAfter).getByRole('button', { name: 'Register & Create' }));
    await waitFor(() =>
      expect(onCreateOrderB).toHaveBeenLastCalledWith({
        name: 'Nvidia',
        description: '',
        coverageKind: 'company',
        ticker: 'NVDA',
        displayName: 'NVIDIA Corporation',
      }),
    );
    await waitFor(() => expect(onCompleteB).toHaveBeenCalledWith(LIVE_CREATED));
  });

  // DALTON-HOOK(workspace-dedup): preserve skip-registration choice across coverage_suggestion -> company_workspace_exists -> Create anyway, and reset on name edit or modal close
  it('preserves skip-registration choice across coverage_suggestion then company_workspace_exists and resets on name change or close', async () => {
    const user = userEvent.setup();
    const suggestionErr = Object.assign(new Error('Request failed with status code 409'), {
      response: {
        status: 409,
        data: {
          detail: {
            code: 'coverage_suggestion',
            message: '「Nvidia」识别为公司（代码 NVDA）',
            suggestion: {
              coverage_kind: 'company',
              ticker: 'NVDA',
              display_name: 'NVIDIA Corporation',
            },
          },
        },
      },
    });
    const duplicateErr = Object.assign(new Error('Request failed with status code 409'), {
      response: {
        status: 409,
        data: {
          detail: {
            code: 'company_workspace_exists',
            message: 'dup',
            matches: [{ workspace_name: 'NVDA', owner_name: 'Richard', can_read: false }],
            suggestion: {
              coverage_kind: 'company',
              ticker: 'NVDA',
              display_name: 'NVIDIA Corporation',
            },
          },
        },
      },
    });

    // 1. coverage_suggestion -> Create without registering -> company_workspace_exists -> Create anyway
    const onCreate = vi
      .fn()
      .mockRejectedValueOnce(suggestionErr)
      .mockRejectedValueOnce(duplicateErr)
      .mockResolvedValueOnce(LIVE_CREATED);
    const { onComplete } = setup(onCreate);

    await user.type(screen.getByPlaceholderText(/enter workspace name/i), 'Nvidia');
    await user.click(screen.getByRole('button', { name: /^create$/i }));

    const suggestionCard = await screen.findByRole('alert');
    expect(screen.getByRole('button', { name: 'Company' })).toHaveAttribute('aria-pressed', 'true');
    expect((screen.getByLabelText(/ticker/i) as HTMLInputElement).value).toBe('NVDA');

    await user.click(within(suggestionCard).getByRole('button', { name: 'Create without registering' }));

    const duplicateCard = await screen.findByRole('alert');
    expect(duplicateCard).toHaveTextContent('Nvidia already has a workspace "NVDA"');
    expect(screen.getByRole('button', { name: 'Other' })).toHaveAttribute('aria-pressed', 'true');

    await user.click(within(duplicateCard).getByRole('button', { name: 'Create anyway' }));

    await waitFor(() => expect(onCreate).toHaveBeenCalledTimes(3));
    const finalPayload = onCreate.mock.calls[2][0];
    expect(finalPayload).toEqual({
      name: 'Nvidia',
      description: '',
      allowDuplicateCompany: true,
      skipCoverageSuggestion: true,
    });
    expect(finalPayload).not.toHaveProperty('coverageKind');
    expect(finalPayload).not.toHaveProperty('ticker');
    expect(finalPayload).not.toHaveProperty('displayName');
    await waitFor(() => expect(onComplete).toHaveBeenCalledWith(LIVE_CREATED));

    // 2. Editing the name after choosing "Create without registering" resets the skip choice
    const onCreateAfterRename = vi
      .fn()
      .mockRejectedValueOnce(suggestionErr)
      .mockRejectedValueOnce(duplicateErr)
      .mockResolvedValueOnce(LIVE_CREATED);
    const viewRename = renderWithProviders(
      <CreateWorkspaceModal isOpen onClose={vi.fn()} onCreate={onCreateAfterRename} />,
    );
    const renameInput = within(viewRename.container).getByPlaceholderText(/enter workspace name/i);
    await user.type(renameInput, 'Nvidia');
    await user.click(within(viewRename.container).getByRole('button', { name: /^create$/i }));
    const suggestionCard2 = await within(viewRename.container).findByRole('alert');
    await user.click(within(suggestionCard2).getByRole('button', { name: 'Create without registering' }));
    await within(viewRename.container).findByText(/Nvidia already has a workspace/);

    await user.clear(renameInput);
    await user.type(renameInput, 'AMD');
    await user.click(within(viewRename.container).getByRole('button', { name: /^create$/i }));
    await waitFor(() =>
      expect(onCreateAfterRename).toHaveBeenLastCalledWith({
        name: 'AMD',
        description: '',
      }),
    );
    viewRename.unmount();

    // 3. Closing and reopening the modal resets the skip choice
    const onCreateAfterClose = vi
      .fn()
      .mockRejectedValueOnce(suggestionErr)
      .mockRejectedValueOnce(duplicateErr)
      .mockResolvedValueOnce(LIVE_CREATED);
    const onCloseSpy = vi.fn();
    const viewClose = renderWithProviders(
      <CreateWorkspaceModal isOpen onClose={onCloseSpy} onCreate={onCreateAfterClose} />,
    );
    const closeInput = within(viewClose.container).getByPlaceholderText(/enter workspace name/i);
    await user.type(closeInput, 'Nvidia');
    await user.click(within(viewClose.container).getByRole('button', { name: /^create$/i }));
    const suggestionCard3 = await within(viewClose.container).findByRole('alert');
    await user.click(within(suggestionCard3).getByRole('button', { name: 'Create without registering' }));
    await within(viewClose.container).findByText(/Nvidia already has a workspace/);

    await user.click(within(viewClose.container).getByRole('button', { name: /^cancel$/i }));
    expect(onCloseSpy).toHaveBeenCalledOnce();
    viewClose.rerender(
      <CreateWorkspaceModal isOpen={false} onClose={onCloseSpy} onCreate={onCreateAfterClose} />,
    );
    viewClose.rerender(
      <CreateWorkspaceModal isOpen onClose={onCloseSpy} onCreate={onCreateAfterClose} />,
    );

    await user.type(within(viewClose.container).getByPlaceholderText(/enter workspace name/i), 'Nvidia');
    await user.click(within(viewClose.container).getByRole('button', { name: /^create$/i }));
    await waitFor(() =>
      expect(onCreateAfterClose).toHaveBeenLastCalledWith({
        name: 'Nvidia',
        description: '',
      }),
    );
    viewClose.unmount();
  });
});
