// Pure, no '@/' imports, so tests/ can load it under plain `node --test`.

export interface DashboardFailure {
  message: string;
  /** True when the reports exist but only a CRM login may read them. */
  crmOnly: boolean;
}

/**
 * A tenant with data-scoped RBAC on answers /metrics/dashboard with 401 unless
 * the request carries a Chatwoot session, so the right numbers reach the right
 * role. The test console never has one, so there the Dashboard tab can only
 * say where the reports are; any other failure keeps its status and body.
 */
export function describeDashboardFailure(status: number, body: string): DashboardFailure {
  if (status === 401) {
    return {
      message:
        'Reports are in the CRM on this tenant: they need a CRM login, so each role ' +
        'sees only its own data. Open the CRM and go to Reports.',
      crmOnly: true,
    };
  }
  return { message: `metrics/dashboard ${status}: ${body}`, crmOnly: false };
}
