export const WINDOW_MIN = 30;
export const INACTIVE_HIDE_HOURS = 6;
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
    brain: home + '/.gemini/antigravity/brain',
  };
}
