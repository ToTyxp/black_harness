export const WINDOW_MIN = 30;
export const RETENTION_DAYS = 14;
export const ACTIVE_WINDOW_HOURS = 6;
export { ACTIVE_WINDOW_HOURS as INACTIVE_HIDE_HOURS };

const MiB = 1024 * 1024;
export const LEDGER_CACHE_MAX_BYTES = 32 * MiB;
export const OCC_JSON_CACHE_MAX_BYTES = 32 * MiB;
export const ROLLOUT_INDEX_MAX_BYTES = 16 * MiB;
export const AGY_HEADER_CACHE_MAX_BYTES = 4 * MiB;
export const MAX_JSONL_LINE_BYTES = 4 * MiB;
export const DETAIL_TEXT_BUDGET_BYTES = MiB;
export const VERIFY_TAIL_MAX_BYTES = 8192;
export const SECURITY_DENY_THRESHOLD = 3;
export const POOL_INTERVAL_MS = 2000;
export const REPO_INTERVAL_MS = 8000;

export function runtimeDirs(home, env = process.env) {
  function directory(value, fallback) {
    const path = value?.trim() || fallback;
    if (path === '~') return home;
    return path.startsWith('~/') ? home + path.slice(1) : path;
  }
  return {
    config: directory(env.BBX_CONFIG_DIR, '~/.config/bbx-runtime'),
    cache: directory(env.BBX_CACHE_DIR?.trim() || env.XDG_CACHE_HOME, '~/.cache'),
    logs: directory(env.BBX_LOG_DIR, '~/.gemini-codex-runs/logs'),
    releases: directory(env.BBX_RELEASES_DIR, '~/.gemini-codex-runs/releases'),
    plugins: directory(env.BBX_PLUGINS_DIR, '~/.gemini/config/plugins'),
    brain: home + '/.gemini/antigravity/brain',
  };
}
