# Tracine Plugins

Official catalog of [TracineHQ](https://github.com/TracineHQ) Claude Code plugins. Add this marketplace once, install any current or future Tracine plugin.

## Install

Inside Claude Code:

```
/plugin marketplace add TracineHQ/plugins
/plugin install guard@tracine
/plugin install convo@tracine
/plugin install eval-kit@tracine
```

The first command registers the `tracine` marketplace. The rest install individual plugins from it. The convo plugin drives the `convo` CLI, so install that too: `pipx install tracine-convo`. Run `/plugin marketplace update tracine` to pull newer plugin versions later.

Each marketplace entry is pinned to its release tag and commit. The scheduled and release sync tools move these pins when a new release is available.

## Plugins

### guard
Safety hooks for Claude Code. Validates bash commands, enforces git discipline, scopes subagents, and guards protected files. Pure stdlib Python, no third-party dependencies.

Source: [TracineHQ/guard](https://github.com/TracineHQ/guard) · Apache-2.0

### convo
SQLite-backed analytics CLI for Claude Code sessions. Auto-indexes session logs, adds full-text search across transcripts, tool-call analytics, and atomic snapshot/restore. Pure stdlib Python.

Source: [TracineHQ/convo](https://github.com/TracineHQ/convo) · Apache-2.0

### eval-kit
Did the eval get better, or is that noise? A Claude Code skill and CLI that sizes the runs before you test and says "can't tell yet" when the data can't support a call. Zero-dependency JS with a scipy-backed Python twin, cross-validated in CI. Beta.

Source: [TracineHQ/eval-kit](https://github.com/TracineHQ/eval-kit) · Apache-2.0

## Verification

Every pull request and every push to main runs an install check on a fresh `ubuntu-latest` runner, and every push to main also runs it on `macos-latest`. It installs Claude Code from npm, runs the install commands above, and asserts each plugin reports `Status: ✔ enabled`. See [`.github/workflows/ci.yml`](.github/workflows/ci.yml) and [`.github/workflows/macos.yml`](.github/workflows/macos.yml).

## License

Apache-2.0
