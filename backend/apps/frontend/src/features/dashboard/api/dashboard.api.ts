import { API_BASE_URL } from '@/plugins/api';
import type { DashboardMetrics } from '@/features/dashboard/types';
import { describeDashboardFailure } from '@/features/dashboard/api/dashboardFailure';

export class DashboardUnavailableError extends Error {
  constructor(
    message: string,
    readonly crmOnly: boolean,
  ) {
    super(message);
    this.name = 'DashboardUnavailableError';
  }
}

export async function fetchDashboard(): Promise<DashboardMetrics> {
  const res = await fetch(`${API_BASE_URL}/metrics/dashboard`);
  if (!res.ok) {
    const failure = describeDashboardFailure(res.status, await res.text());
    throw new DashboardUnavailableError(failure.message, failure.crmOnly);
  }
  return (await res.json()) as DashboardMetrics;
}
