// Run Mozilla's web-ext linter on extension/ and fail on any error or
// unexpected warning. Only the three manifest.json warnings inherent to
// shipping one MV3 manifest for Chrome and Firefox 121+ are allowed.

import { spawnSync } from 'node:child_process';
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const WEB_EXT_BIN = path.join(ROOT, 'node_modules', 'web-ext', 'bin', 'web-ext.js');

// Expected warnings for Yume's shared Chrome + Firefox 121+ manifest.json:
// - BACKGROUND_SERVICE_WORKER_IGNORED: Chrome MV3 requires background.service_worker;
//   Firefox ignores it and uses background.scripts.
// - KEY_FIREFOX_UNSUPPORTED_BY_MIN_VERSION / KEY_FIREFOX_ANDROID_UNSUPPORTED_BY_MIN_VERSION:
//   browser_specific_settings.gecko.data_collection_permissions was added in Firefox 140
//   (142 on Android), while strict_min_version stays 121.0 for compatibility.
const ALLOWED_MANIFEST_WARNINGS = new Set([
  'BACKGROUND_SERVICE_WORKER_IGNORED',
  'KEY_FIREFOX_UNSUPPORTED_BY_MIN_VERSION',
  'KEY_FIREFOX_ANDROID_UNSUPPORTED_BY_MIN_VERSION',
]);

const res = spawnSync(
  process.execPath,
  [WEB_EXT_BIN, 'lint', '--source-dir', 'extension', '--self-hosted', '--no-input', '--output=json'],
  { cwd: ROOT, encoding: 'utf8' },
);

if (res.error) {
  console.error('Failed to run web-ext lint:', res.error.message);
  process.exit(1);
}

let report;
try {
  report = JSON.parse(res.stdout);
} catch {
  console.error('web-ext lint did not return valid JSON:\n' + (res.stdout || res.stderr));
  process.exit(res.status || 1);
}

const errors = report.errors || [];
const warnings = report.warnings || [];
const unexpectedWarnings = warnings.filter(
  (w) => !(w.file === 'manifest.json' && ALLOWED_MANIFEST_WARNINGS.has(w.code)),
);
const suppressedCount = warnings.length - unexpectedWarnings.length;

for (const item of errors) {
  console.error(`[error] ${item.code} (${item.file || 'extension'}): ${item.message}`);
}
for (const item of unexpectedWarnings) {
  console.error(`[warning] ${item.code} (${item.file || 'extension'}): ${item.message}`);
}

if (errors.length || unexpectedWarnings.length) {
  process.exit(1);
}

console.log(
  `web-ext lint passed (0 errors, 0 unexpected warnings; ${suppressedCount} expected manifest.json warning(s) suppressed).`,
);
