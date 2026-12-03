# Releasing

When the user asks to commit, push, tag, or deploy a new version, use `local/release.sh`. Do not run the git add / commit / push / tag commands by hand.

```bash
local/release.sh 1.3.2 "Why this change was made"
```

The script lives in `local/`, which is gitignored. It stages the working tree (never `.env`, cookie files, or `.cursor/`), commits with the given message, pushes the current branch, and pushes a `v*` tag. That tag push runs `.github/workflows/docker-publish.yml`, which publishes `ghcr.io/mgpoirot/web2mp3`.

Only do this when the user has asked to commit or release. Propose the exact command, or run it if they asked you to.
