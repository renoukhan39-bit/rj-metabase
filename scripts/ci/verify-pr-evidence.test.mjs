import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import {
  validateDiffText,
  validatePrBody,
  validateTestReport,
} from './verify-pr-evidence.mjs';

describe('verify-pr-evidence fail-closed gate', () => {
  it('accepts valid PR body with Part of #24, checked items, and negative-case proof', () => {
    const body = `
Part of #24 (R37-F01..R37-F05)
## Acceptance Evidence
- [x] Layer 1-4 verified
## Before-fix & Negative-case proof
Verified 401 UNAUTHENTICATED and 403 TENANT_MISMATCH fail-closed rejection.
`;
    assert.deepEqual(validatePrBody(body), []);
  });

  it('rejects Closes #24 on master tracker and unchecked checklist items', () => {
    const body = `
Closes #24
## Test evidence
- [ ] Missing negative case
`;
    const errs = validatePrBody(body);
    assert.ok(errs.some((e) => e.includes('Forbidden auto-close keyword')));
    assert.ok(errs.some((e) => e.includes('unchecked checklist')));
  });

  it('rejects skipped tests, spoofable headers, and non-cryptographic hashes in diffs', () => {
    const badDiff = [
      '+++ b/services/r37-platform/bad_route.py',
      '+roles = request.headers.get("x-actor-roles")',
      '+digest = hashlib.md5(b"secret").hexdigest()',
      '+# TODO: finish later',
      '+++ b/services/r37-platform/test_bad.py',
      '+@pytest.mark.skip(reason="broken")',
      '+++ b/.github/workflows/bad.yml',
      '+  continue-on-error: true',
    ].join('\n');
    const errs = validateDiffText(badDiff);
    assert.ok(errs.some((e) => e.includes('Spoofable identity/role header')));
    assert.ok(errs.some((e) => e.includes('Forbidden non-cryptographic hash')));
    assert.ok(errs.some((e) => e.includes('Unresolved TODO/FIXME')));
    assert.ok(errs.some((e) => e.includes('Forbidden skipped/focused test')));
    assert.ok(errs.some((e) => e.includes('Forbidden continue-on-error')));
  });

  it('accepts clean diff and 100% passing test report, rejects failing/empty/skipped reports', () => {
    const cleanDiff = [
      '+++ b/services/r37-platform/ok.py',
      '+import hashlib',
      '+digest = hashlib.sha256(b"ok").hexdigest()',
    ].join('\n');
    assert.deepEqual(validateDiffText(cleanDiff), []);
    assert.deepEqual(validateTestReport({ total: 12, passed: 12, failed: 0, skipped: 0, errors: 0 }), []);
    assert.ok(validateTestReport({ total: 0, passed: 0, failed: 0, skipped: 0 }).length > 0);
    assert.ok(validateTestReport({ total: 5, passed: 4, failed: 1, skipped: 0 }).length > 0);
    assert.ok(validateTestReport({ total: 5, passed: 4, failed: 0, skipped: 1 }).length > 0);
  });
});
