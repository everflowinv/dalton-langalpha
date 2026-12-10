/**
 * Puts the lazily loaded "Add to Radar (N)" entry above the file panel's viewer for a
 * Markdown / HTML file. Any other file, and a file being edited, gets the viewer as is,
 * so the editor keeps its own layout. A published version on screen offers no entry,
 * since its text is not the panel's `body`. A failed chunk load drops only the entry.
 */

import React, { Suspense } from 'react';
import { withCopy } from '@/i18n';
import DocumentErrorBoundary from '@/pages/ChatAgent/components/viewers/DocumentErrorBoundary';
import { viewerFor } from '@/pages/ChatAgent/components/filePanel/fileMeta';
import type { FileViewerProps } from '@/pages/ChatAgent/components/filePanel/FileViewer';

const ReportFileRadarEntry = React.lazy(withCopy(() => import('./ReportFileRadarEntry'), ['automation']));

interface ReportFileRadarSlotProps {
  tabId: string;
  path: string;
  file: Pick<FileViewerProps, 'body' | 'isEditing' | 'htmlArtifact'>;
  children: React.ReactNode;
}

export function ReportFileRadarSlot({ tabId, path, file, children }: ReportFileRadarSlotProps): React.ReactNode {
  const kind = viewerFor(path, file.body?.mime ?? null);
  if ((kind !== 'markdown' && kind !== 'html') || file.isEditing) return children;
  const reportText = (file.htmlArtifact?.versionView.version ?? null) === null ? file.body?.content : null;
  return (
    <div className="flex h-full flex-col">
      {reportText && (
        // Keyed by tab and file, so another file starts with the entry collapsed.
        <DocumentErrorBoundary key={`${tabId}:${path}`} fallback={null}>
          <Suspense fallback={null}>
            <ReportFileRadarEntry content={reportText} />
          </Suspense>
        </DocumentErrorBoundary>
      )}
      <div className="min-h-0 flex-1">{children}</div>
    </div>
  );
}
