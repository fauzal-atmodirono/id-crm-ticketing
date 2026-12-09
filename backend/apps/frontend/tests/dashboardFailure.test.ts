// The Dashboard tab on a tenant with data-scoped RBAC on: the backend refuses
// /metrics/dashboard without a Chatwoot session (401), which the test console
// never has. Show where the reports live instead of the raw backend error.
// Run: node --test tests/ (Node >= 22.6 strips the types).
import assert from 'node:assert/strict'
import { test } from 'node:test'

import { describeDashboardFailure } from '../src/features/dashboard/api/dashboardFailure.ts'

const SCOPED_401 = '{"detail":"Chatwoot session required for data-scoped access"}'

test('a 401 points to the CRM reports and hides the raw backend error', () => {
  const f = describeDashboardFailure(401, SCOPED_401)
  assert.equal(f.crmOnly, true)
  assert.match(f.message, /Reports are in the CRM/)
  assert.doesNotMatch(f.message, /401|detail|Chatwoot session/)
})

test('any other failure keeps the status and body so it can be debugged', () => {
  const f = describeDashboardFailure(500, 'boom')
  assert.equal(f.crmOnly, false)
  assert.equal(f.message, 'metrics/dashboard 500: boom')
})
