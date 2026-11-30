# github-actions

Personal reusable GitHub Actions.

## renovate-eval

`renovate-eval` evaluates Renovate pull requests with Claude or Codex and can
post the rendered report plus labels back to the PR.

```yaml
- uses: claytono/github-actions/renovate-eval@main
  with:
    pr_number: ${{ github.event.pull_request.number }}
    mode: post
    provider: claude
    github_token: ${{ secrets.GITHUB_TOKEN }}
    claude_code_oauth_token: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}
```

See [renovate-eval/README.md](renovate-eval/README.md) for inputs, auth, and
local CLI usage.

## pre-commit-cache

`pre-commit-cache` caches `~/.cache/pre-commit` for a job that runs pre-commit
inside `nix develop`. The hook environments are built with the Nix shell's
Python, so the key covers everything that decides it: `.pre-commit-config.yaml`,
`flake.nix`, `flake.lock`, and the runner's OS and CPU. Otherwise a Nix update
leaves cached environments that pre-commit throws away and rebuilds on every
run, and because the key still matches, the fresh ones are never saved. With
them in the key, the first successful run after a change saves a new cache.

Use it after checking out the repository, since the key hashes files in it:

```yaml
- uses: actions/checkout@SHA # v6
- uses: claytono/github-actions/pre-commit-cache@SHA # main
```

Pin it to a commit; Renovate moves the pin.

- `prefix`: the key is `PREFIX-OS-ARCH-HASH`. Defaults to `precommit`. Give jobs
  that cache different hooks different prefixes.
- `restore-keys`: prefixes to fall back to when there is no exact match, one per
  line. Defaults to `PREFIX-OS-ARCH-`.
- Output `cache-hit`: whether the exact key was restored.

## tailscale-ssh

`tailscale-ssh` enables Tailscale SSH access to a running GitHub Actions runner.
It is intended for manual debugging in my own repositories.

```yaml
- uses: claytono/github-actions/tailscale-ssh@main
  with:
    oauth-client-id: ${{ secrets.TAILSCALE_SSH_OAUTH_CLIENT_ID }}
    oauth-secret: ${{ secrets.TAILSCALE_SSH_OAUTH_CLIENT_SECRET }}
    mode: blocking
```

The action supports two modes:

- `blocking`: print SSH connection details and wait until the continue file is
  touched or the timeout expires.
- `background`: print SSH connection details and return immediately. Later
  workflow steps must keep the job alive.

The action prints the exact SSH command and continue command in the workflow
logs. Use the printed absolute continue-file path; do not assume
`GITHUB_WORKSPACE` is set in an interactive SSH session.

For matrix jobs, pass a matrix-specific suffix so parallel jobs get distinct
Tailscale hostnames. `GITHUB_JOB` is the workflow job id, not the rendered
matrix job name.

```yaml
jobs:
  debug:
    runs-on: ${{ matrix.os }}
    strategy:
      matrix:
        include:
          - os: ubuntu-latest
            ssh-hostname: linux-amd64
          - os: macos-15
            ssh-hostname: macos-arm64
    steps:
      - uses: claytono/github-actions/tailscale-ssh@main
        with:
          oauth-client-id: ${{ secrets.TAILSCALE_SSH_OAUTH_CLIENT_ID }}
          oauth-secret: ${{ secrets.TAILSCALE_SSH_OAUTH_CLIENT_SECRET }}
          hostname-suffix: ${{ matrix.ssh-hostname }}
          mode: background
```

### Tailscale Policy

The runner joins the tailnet with `tag:github-actions-ssh`. The tailnet policy
must allow members to SSH to that tag as a non-root user.

```json
{
  "action": "check",
  "src": ["autogroup:member"],
  "dst": ["tag:github-actions-ssh"],
  "users": ["autogroup:nonroot"]
}
```

The runner is ephemeral and disappears when the job ends.
