package guardpolicy

// DefaultJSON is the exact release policy from guard-policy.json at 34b70c13.
const DefaultJSON = `{
  "schema_version": 1,
  "limits": {
    "max_blob_bytes": 2097152,
    "nested_shell_max_depth": 3
  },
  "paths": {
    "credential_roots": ["~/.ssh", "~/.aws", "~/.netrc"],
    "credential_filenames": ["auth.json", ".netrc"],
    "codex_sensitive_paths": [
      "~/.codex/.env",
      "~/.codex/config.toml",
      "~/.codex/proxy-switcher-backups"
    ],
    "codex_home_sensitive_entries": [
      "auth.json",
      ".env",
      "config.toml",
      "proxy-switcher-backups"
    ],
    "runs_root": "~/.gemini-codex-runs",
    "worker_readonly_roots": ["~/.gemini/antigravity/brain"],
    "non_coordinator_denied_subpaths": [[".system_generated", "logs"]],
    "worker_denied_roots": [
      "~/.agents/skills",
      "~/.codex/auth.json",
      "~/.gemini/antigravity/daemon",
      "~/.gemini/antigravity/persistent_terminals",
      "~/.gemini/antigravity/conversations",
      "~/.gemini/antigravity/plugin_data",
      "~/.gemini/antigravity/sidecar_data",
      "~/.gemini/antigravity/antigravity_state.pbtxt",
      "~/.gemini/antigravity/jetski_state.pbtxt",
      "~/.gemini/antigravity/conversation_summaries.db",
      "~/.gemini/antigravity/conversation_summaries.db-shm",
      "~/.gemini/antigravity/conversation_summaries.db-wal",
      "~/.gemini/antigravity/agyhub_summaries_proto.pb",
      "~/.gemini/antigravity/jetbox_summaries_proto.pb",
      "~/.gemini/antigravity/installation_id",
      "~/.config/bbx-runtime",
      "~/.gemini-codex-runs/logs"
    ]
  },
  "host_confirmation": {
    "ask_bbx": ["update-spec"],
    "force_ask_bbx": ["merge-main"],
    "force_ask_bbx_flags": {"gc": ["--apply"]},
    "release_scripts": ["publish-release.sh", "publish-plugin-release.sh"],
    "host_programs": ["sudo", "su", "launchctl", "security", "osascript"],
    "git_force_ask_subcommands": [
      "merge", "pull", "rebase", "cherry-pick", "reset",
      "update-ref", "read-tree", "am", "filter-branch", "filter-repo", "replace"
    ],
    "release_rule_files": ["GEMINI.md", "WORKFLOWS.md", "REPO_HYGIENE.md"]
  },
  "host_roles": {
    "squad_lead_bbx": [
      "help", "status", "gc", "run", "reverify", "recast",
      "submit", "wait", "abort", "review", "land-batch", "exec", "update-spec",
      "delegate", "merge-branch"
    ],
    "deputy_bbx": ["help", "status", "submit", "wait", "abort", "exec", "delegate"],
    "coordinator_extra_bbx": ["branch", "merge-branch", "lead"],
    "codex_subagent_bbx": ["help", "status"],
    "host_subagent_bbx": ["help", "status", "consult"]
  },
  "sandboxes": {
    "readonly": {
      "root_access": "read",
      "cwd_access": "read",
      "private_tmp": false,
      "network_access": false,
      "env_set": {"GIT_OPTIONAL_LOCKS": "0"}
    },
    "cow": {
      "root_access": "read",
      "cwd_access": "write",
      "private_tmp": true,
      "network_access": false,
      "env_set": {"GIT_OPTIONAL_LOCKS": "0"}
    }
  },
  "rpc_roles": {
    "worker": {
      "sandboxes": {
        "readonly": {
          "git_dir_access": "none",
          "jj_dir_access": "none",
          "allow_git_write": false,
          "allow_jj": false
        }
      }
    },
    "review": {
      "sandboxes": {
        "cow": {
          "git_dir_access": "read",
          "jj_dir_access": "none",
          "allow_git_write": false,
          "allow_jj": false
        }
      }
    },
    "exec": {
      "sandboxes": {
        "readonly": {
          "git_dir_access": "read",
          "jj_dir_access": "read",
          "allow_git_write": false,
          "allow_jj": false
        },
        "cow": {
          "git_dir_access": "write",
          "jj_dir_access": "read",
          "allow_git_write": true,
          "allow_jj": false
        }
      }
    }
  }
}
`
