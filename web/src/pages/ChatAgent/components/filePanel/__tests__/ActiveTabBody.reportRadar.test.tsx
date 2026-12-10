import React, { useState } from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import type { ActiveTabBody as ActiveTabBodyType } from '../ActiveTabBody';
import type { FileTab } from '../useFileTabs';

const h = vi.hoisted(() => ({ failLoad: false }));

vi.mock('../FileViewer', () => ({
  FileViewer: ({ path }: { path: string }) => <div data-testid="viewer">{path}</div>,
}));

vi.mock('@/components/dalton/ReportFileRadarEntry', () => {
  if (h.failLoad) throw new Error('chunk gone');
  function Entry({ content }: { content: string }) {
    const [open, setOpen] = useState(false);
    return (
      <button type="button" data-testid="radar-entry" onClick={() => setOpen(true)}>
        {open ? 'open' : 'closed'}:{content}
      </button>
    );
  }
  return { default: Entry, ReportFileRadarEntry: Entry };
});

type Props = Parameters<typeof ActiveTabBodyType>[0];
let ActiveTabBody: typeof ActiveTabBodyType;

function fileTab(id: string, path: string): FileTab {
  return { id, kind: 'file', path, preview: false, location: null, locationSeq: 0 };
}

function props(activeTab: FileTab, file: Partial<Props['file']>): Props {
  return {
    activeTab,
    tabs: {} as Props['tabs'],
    workspaceId: 'ws', apiAdapter: null, target: null, onOpenFile: null, onOpenSubagentTask: null, transcript: null,
    onAddContext: null, onOpenPage: null, onPageCount: () => {},
    canUpload: false, browser: null, browserComputer: null, commentUi: null, active: true,
    file: {
      loading: false, error: null, onRetry: () => {}, onAnchorLink: () => {},
      body: { mode: 'text', mime: null, content: 'Nvidia (NVDA)', buffer: null, truncated: false, from: { kind: 'live' } },
      ...file,
    } as Props['file'],
  };
}

describe('ActiveTabBody report Radar entry', () => {
  beforeEach(async () => {
    h.failLoad = false;
    vi.resetModules();
  });

  async function load() {
    ({ ActiveTabBody } = await import('../ActiveTabBody'));
  }

  it('offers the entry over the live text of a Markdown file', async () => {
    await load();
    render(<ActiveTabBody {...props(fileTab('a', 'report.md'), {})} />);
    expect((await screen.findByTestId('radar-entry')).textContent).toBe('closed:Nvidia (NVDA)');
    expect(screen.getByTestId('viewer')).toBeTruthy();
  });

  it('offers no entry while a published version is on screen', async () => {
    await load();
    const htmlArtifact = { versionView: { version: 2 } } as unknown as Props['file']['htmlArtifact'];
    render(<ActiveTabBody {...props(fileTab('a', 'report.html'), { htmlArtifact })} />);
    await screen.findByTestId('viewer');
    await Promise.resolve();
    expect(screen.queryByTestId('radar-entry')).toBeNull();
  });

  it('keeps the viewer working when the entry chunk fails to load', async () => {
    h.failLoad = true;
    await load();
    const spy = vi.spyOn(console, 'error').mockImplementation(() => {});
    render(<ActiveTabBody {...props(fileTab('a', 'report.md'), {})} />);
    await new Promise((r) => setTimeout(r, 0));
    await screen.findByTestId('viewer');
    expect(screen.queryByTestId('radar-entry')).toBeNull();
    spy.mockRestore();
  });

  it('leaves the editor as the direct child while editing', async () => {
    await load();
    const { container } = render(<ActiveTabBody {...props(fileTab('a', 'report.md'), { isEditing: true })} />);
    expect(container.firstElementChild?.getAttribute('data-testid')).toBe('viewer');
    expect(screen.queryByTestId('radar-entry')).toBeNull();
  });

  it('starts the entry collapsed again on another file tab', async () => {
    await load();
    const { rerender } = render(<ActiveTabBody {...props(fileTab('a', 'a.md'), {})} />);
    fireEvent.click(await screen.findByTestId('radar-entry'));
    expect(screen.getByTestId('radar-entry').textContent).toMatch(/^open:/);
    rerender(<ActiveTabBody {...props(fileTab('b', 'b.md'), {})} />);
    expect(screen.getByTestId('radar-entry').textContent).toMatch(/^closed:/);
  });
});
