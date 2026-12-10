import { useEffect, useSyncExternalStore } from 'react';
import { api } from '@/api/client';
import { isDaltonBuild } from '@/config/brand';
import {
  catalogLoad,
  getReportProfileCatalog,
  publishReportProfileCatalog,
  subscribeReportProfileCatalog,
  type ReportProfileCatalog,
} from './reportProfileCatalog';

async function fetchCatalog(): Promise<ReportProfileCatalog> {
  const { data } = await api.get<ReportProfileCatalog>('/api/v1/dalton/report-profiles');
  return {
    profiles: Array.isArray(data?.profiles) ? data.profiles : [],
    radar_skills: Array.isArray(data?.radar_skills) ? data.radar_skills : [],
  };
}

/** Fetches only in a Dalton build; an upstream build keeps the empty catalog. */
export function loadReportProfileCatalog(): Promise<void> {
  if (!isDaltonBuild) return Promise.resolve();
  if (!catalogLoad.pending) {
    catalogLoad.pending = fetchCatalog().then(publishReportProfileCatalog, () => {
      // Static profiles only; a later mount tries again.
      catalogLoad.pending = null;
    });
  }
  return catalogLoad.pending;
}

/** The report-profile catalog, loading it on first use and re-rendering when it arrives. */
export function useReportProfileCatalog(): ReportProfileCatalog {
  useEffect(() => {
    void loadReportProfileCatalog();
  }, []);
  return useSyncExternalStore(
    subscribeReportProfileCatalog,
    getReportProfileCatalog,
    getReportProfileCatalog,
  );
}
