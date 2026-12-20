#!/usr/bin/env node
/**
 * Fail-closed PR Evidence, Diff Hygiene & JSON Test Report Validator for RJ Metabase.
 * Usage:
 *   node scripts/ci/verify-pr-evidence.mjs [--pr-body <file>] [--diff <file>] [--test-report <file>]
 */
import fs from 'node:fs';
import process from 'node:process';

const MASTER_TRACKERS = new Set(['1', '24', '25', '28']);

export function validatePrBody(bodyText) {
  const errors = [];
  if (!bodyText || bodyText.trim().length < 20) {
    errors.push('PR body is missing or empty');
    return errors;
  }

  // (a) Required sections & checked checklist items
  const requiredSections = [
    /##\s*(Test evidence|Acceptance Evidence)/i,
    /##\s*(Before-fix|Negative[- ]case|Failure demonstration|Handoff)/i,
  ];
  for (const rx of requiredSections) {
    if (!rx.test(bodyText)) {
      errors.push(`PR body missing required section matching ${rx}`);
    }
  }
  const unchecked = bodyText.match(/^\s*-\s*\[\s\]\s+.+$/gm) || [];
  if (unchecked.length > 0) {
    errors.push(`PR body contains ${unchecked.length} unchecked checklist item(s)`);
  }

  // (b) Forbidden auto-close keywords on master tracker issues
  const closeMatches = [...bodyText.matchAll(/\b(?:closes|close|closed|fixes|fix|fixed|resolves|resolve|resolved)\s+#(\d+)\b/gi)];
  for (const m of closeMatches) {
    if (MASTER_TRACKERS.has(m[1])) {
      errors.push(`Forbidden auto-close keyword "${m[0]}" targeting master tracker #${m[1]} (use "Part of #${m[1]}")`);
    }
  }

  // (c) Negative-case / before-fix proof
  if (!/(negative|fail-closed|before-fix|401|403|409|429|rejected)/i.test(bodyText)) {
    errors.push('PR body must include negative-case or before-fix verification proof');
  }

  return errors;
}

export function validateDiffText(diffText) {
  const errors = [];
  if (!diffText) {
    return errors;
  }

  let currentFile = '';
  for (const rawLine of diffText.split(/\r?\n/)) {
    if (rawLine.startsWith('+++ b/')) {
      currentFile = rawLine.slice(6).trim();
      continue;
    }
    if (!rawLine.startsWith('+') || rawLine.startsWith('+++')) {
      continue;
    }
    const line = rawLine.slice(1);
    const isTestFile = /(^|\/)(test_|.*\.test\.|.*\.spec\.|tests\/|verify-pr-evidence)/i.test(currentFile);
    const isWorkflow = currentFile.startsWith('.github/workflows/');
    const isDoc = currentFile.startsWith('docs/') || currentFile.endsWith('.md');

    if (isDoc) {
      continue;
    }

    // (d) Hidden test failures/bypasses
    if (!currentFile.includes('verify-pr-evidence')) {
      if (/\b(?:it|test|describe)\.(?:skip|only)\s*\(/.test(line) || /@pytest\.mark\.skip\b/.test(line)) {
        errors.push(`Forbidden skipped/focused test in ${currentFile}: ${line.trim()}`);
      }
      if (isWorkflow && /^\s*continue-on-error\s*:\s*true\b/.test(line)) {
        errors.push(`Forbidden continue-on-error: true in workflow ${currentFile}`);
      }
      if (!isTestFile && /\b(TODO|FIXME)\b/.test(line)) {
        errors.push(`Unresolved TODO/FIXME in added source line (${currentFile}): ${line.trim()}`);
      }
    }

    // (e) Spoofable raw identity/role headers read in API handlers (excluding auth guard & tests)
    const isApiHandler =
      !isTestFile &&
      !currentFile.endsWith('auth_guard.py') &&
      !currentFile.includes('verify-pr-evidence') &&
      /\.(py|ts|tsx|js|mjs|clj)$/.test(currentFile);
    if (
      isApiHandler &&
      /headers(?:\.get)?[\s([{"']+(?:x-actor-roles|x-actor-permissions|x-actor-id)\b/i.test(line)
    ) {
      errors.push(`Spoofable identity/role header trust in ${currentFile}: ${line.trim()}`);
    }

    // (f) Non-cryptographic placeholder hashes for signatures/seals/tokens
    if (
      !isTestFile &&
      !currentFile.includes('verify-pr-evidence') &&
      /\b(fnv1a|2166136261|hashlib\.md5|createHash\(['"]md5['"]\))/i.test(line)
    ) {
      errors.push(`Forbidden non-cryptographic hash in ${currentFile}: ${line.trim()}`);
    }
  }

  return errors;
}

export function validateTestReport(reportObj) {
  const errors = [];
  if (!reportObj || typeof reportObj !== 'object') {
    errors.push('Test report JSON is missing or invalid');
    return errors;
  }

  const total =
    Number(reportObj.numTotalTests ?? reportObj.total ?? reportObj.summary?.total ?? 0);
  const passed =
    Number(reportObj.numPassedTests ?? reportObj.passed ?? reportObj.summary?.passed ?? 0);
  const failed =
    Number(reportObj.numFailedTests ?? reportObj.failed ?? reportObj.summary?.failed ?? 0);
  const skipped =
    Number(reportObj.numPendingTests ?? reportObj.skipped ?? reportObj.summary?.skipped ?? 0);
  const errored =
    Number(reportObj.errors ?? reportObj.summary?.errors ?? 0);

  if (!Number.isFinite(total) || total <= 0) {
    errors.push(`Test report has zero or invalid total tests (${total})`);
  }
  if (failed > 0 || errored > 0) {
    errors.push(`Test report has failing/errored tests (failed=${failed}, errors=${errored})`);
  }
  if (skipped > 0) {
    errors.push(`Test report has skipped tests (skipped=${skipped})`);
  }
  if (total > 0 && passed !== total) {
    errors.push(`Test report passed count (${passed}) does not equal total (${total})`);
  }

  return errors;
}

function parseArgs(argv) {
  const opts = {};
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--pr-body' && argv[i + 1]) {
      opts.prBody = argv[++i];
    } else if (arg === '--diff' && argv[i + 1]) {
      opts.diff = argv[++i];
    } else if (arg === '--test-report' && argv[i + 1]) {
      opts.testReport = argv[++i];
    }
  }
  return opts;
}

if (import.meta.url === `file://${process.argv[1]}`) {
  const opts = parseArgs(process.argv.slice(2));
  if (!opts.prBody && !opts.diff && !opts.testReport) {
    console.error('Usage: node scripts/ci/verify-pr-evidence.mjs [--pr-body <file>] [--diff <file>] [--test-report <file>]');
    process.exit(2);
  }

  const allErrors = [];
  if (opts.prBody) {
    allErrors.push(...validatePrBody(fs.readFileSync(opts.prBody, 'utf8')));
  }
  if (opts.diff) {
    allErrors.push(...validateDiffText(fs.readFileSync(opts.diff, 'utf8')));
  }
  if (opts.testReport) {
    const parsed = JSON.parse(fs.readFileSync(opts.testReport, 'utf8'));
    allErrors.push(...validateTestReport(parsed));
  }

  if (allErrors.length > 0) {
    console.error('PR EVIDENCE GATE FAILED:');
    for (const err of allErrors) {
      console.error(`  - ${err}`);
    }
    process.exit(1);
  }
  console.log('PR EVIDENCE GATE PASSED');
}
