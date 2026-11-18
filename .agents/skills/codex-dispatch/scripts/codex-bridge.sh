#!/usr/bin/env sh
# 自动探测 nvm / Homebrew / Volta / fnm / Bun / PATH 下的 codex CLI，并补齐对应 node 的 PATH
# 用途 1 (MCP Server): codex-bridge.sh mcp-server
# 用途 2 (Headless CLI): codex-bridge.sh exec -p headless_worker -C <dir> "<prompt>"

set -eu

export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.volta/bin:$HOME/.bun/bin:$HOME/.local/bin:$HOME/Library/pnpm:$PATH"

find_codex() {
  if [ -n "${CODEX_BIN:-}" ] && [ -x "${CODEX_BIN}" ]; then
    printf '%s\n' "${CODEX_BIN}"
    return 0
  fi

  if command -v codex >/dev/null 2>&1; then
    command -v codex
    return 0
  fi

  # 探测 nvm 安装目录（取最新版本的 node bin）
  NVM_ROOT="${NVM_DIR:-$HOME/.nvm}/versions/node"
  if [ -d "$NVM_ROOT" ]; then
    LATEST_NVM_CODEX=$(ls -1d "$NVM_ROOT"/*/bin/codex 2>/dev/null | sort -V | tail -n 1 || true)
    if [ -n "$LATEST_NVM_CODEX" ] && [ -x "$LATEST_NVM_CODEX" ]; then
      printf '%s\n' "$LATEST_NVM_CODEX"
      return 0
    fi
  fi

  # 探测 fnm 安装目录
  for FNM_ROOT in "$HOME/Library/Application Support/fnm/node-versions" "$HOME/.local/share/fnm/node-versions"; do
    if [ -d "$FNM_ROOT" ]; then
      LATEST_FNM_CODEX=$(ls -1d "$FNM_ROOT"/*/installation/bin/codex 2>/dev/null | sort -V | tail -n 1 || true)
      if [ -n "$LATEST_FNM_CODEX" ] && [ -x "$LATEST_FNM_CODEX" ]; then
        printf '%s\n' "$LATEST_FNM_CODEX"
        return 0
      fi
    fi
  done

  return 1
}

CODEX_EXE=$(find_codex || true)
if [ -z "$CODEX_EXE" ]; then
  echo "Error: 未在 PATH / nvm / Homebrew / Volta / fnm 中找到 codex 可执行文件。请设置环境变量 CODEX_BIN=/abs/path/to/codex。" >&2
  exit 127
fi

# 关键处理：将 codex 所在 bin 目录前置到 PATH，确保 `#!/usr/bin/env node` 能找到同一个 nvm 下的 node
CODEX_DIR=$(dirname "$CODEX_EXE")
export PATH="$CODEX_DIR:$PATH"

exec "$CODEX_EXE" "$@"
