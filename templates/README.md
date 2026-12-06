# Workflow Templates: Triggers and Usage

This folder documents how to call the reusable workflows in this repository, including recommended triggers, required permissions, and copy‑paste caller examples.

## Documentation

- Triggers and permissions overview: `docs/TRIGGERS.md`
- Variables and secrets reference: `docs/VARIABLES.md`
- Migration guide to reusable workflows: `docs/MIGRATION_GUIDE.md`
- Create Release workflow usage: `docs/create-release.md`

## Docker Scout (Reusable)

- Recommended trigger: `pull_request` so the job can comment CVEs and recommendations directly on PRs.
- Minimal permissions:
  - `contents: read`
  - `pull-requests: write` (enables commenting)
- Optional:
  - Remove `packages: write` unless you also scan/publish to GHCR.
  - Add a `schedule` (e.g., nightly) if you want periodic scans; scheduled runs won’t write PR comments.

Caller example:

```
name: Security Scan (Docker Scout)

on:
  pull_request:
    branches: [ main ]
    paths-ignore:
      - 'README.md'
      - 'LICENSE'

permissions:
  contents: read
  pull-requests: write

jobs:
  scout:
    uses: lferrarotti74/github-workflows-templates/.github/workflows/docker-scout.yml@<commit-sha>
    with:
      image_name: lferrarotti74/speedtest-ookla
      compare_tag: latest
      dockerfile: docker/Dockerfile     # optional; default: Dockerfile
      build_context: docker             # optional; default: .
      build_args: APT_REFRESH=${{ github.run_id }}  # optional; extra build args, one KEY=VALUE per line
      pull: true                        # optional; default: false (always pull newer base images)
      ignore_base: false                # optional; default: true (see Notes)
      recommendations: false            # optional; default: true (see Notes)
      env_file_path: env/.env           # optional; use if your .env isn’t at repo root
      version_var_name: SPEEDTEST_VERSION  # optional; match your .env key name
    secrets:
      DOCKERHUB_USERNAME: ${{ secrets.DOCKERHUB_USERNAME }}
      DOCKERHUB_TOKEN: ${{ secrets.DOCKERHUB_TOKEN }}
```

Notes:
- Ensure `lferrarotti74/speedtest-ookla:<compare_tag>` exists (e.g., `latest`), or use a tag you publish (like `main` or release tags).
- If your Dockerfile is in a subfolder, set `dockerfile` (default `Dockerfile`) and, if needed, `build_context` (default `.`). Both are relative to the repository root; `dockerfile` is not resolved against `build_context`. A non-default `dockerfile` that does not exist fails the job. With the default value and no root `Dockerfile`, the remote `<image_name>:<compare_tag>` is analyzed instead.
- `build_args` (default empty) adds extra build arguments, one `KEY=VALUE` per line, after `VERSION`; use it e.g. to bust cached layers with `APT_REFRESH=${{ github.run_id }}`. `pull` (default `false`) makes the build always try to pull newer base images. With both left at their defaults the build is unchanged.
- Base image CVEs are excluded by default. With a private or non-official base image Scout can fail with `could not filter by base image CVEs: no base image could be identified`; set `ignore_base: false` (default `true`) in that case. Base image CVEs are then included in the results.
- Base image recommendations run by default. If they fail with `image has no base image`, set `recommendations: false` (default `true`): the job then runs `cves,compare` on pull requests that build an image, and `cves` otherwise. Such callers usually need `ignore_base: false` too.
- The workflow only passes `VERSION` as a build arg when a value is found in `.env` via `version_var_name`. If your Dockerfile requires `ARG VERSION` with no default, ensure `.env` provides it or add a default in the Dockerfile.
- Pin `uses:` to a commit SHA for production pipelines to ensure deterministic and compliant runs. Version tags (e.g., `@vX.Y.Z`) may be acceptable for non‑production/testing, but avoid floating refs like `@main`.

## Sync Main to Dev (Reusable)

- Recommended triggers:
  - `workflow_dispatch` for manual syncs.
  - `schedule` (cron) for automated periodic syncs.
  - Optional: `push` on `main` for immediate sync after merges (use concurrency to avoid overlap).
- Required permissions:
  - `contents: write` (needed to push commits).
- Repository setting:
  - In repo settings → Actions → Workflow permissions, set “Read and write permissions” for `GITHUB_TOKEN` or use a PAT if required.

Caller example (manual + scheduled):

```
name: Sync main → dev

on:
  workflow_dispatch:
  schedule:
    - cron: '0 3 * * *'  # daily at 03:00 UTC

permissions:
  contents: write

concurrency:
  group: sync-main-to-dev
  cancel-in-progress: true

jobs:
  sync:
    uses: lferrarotti74/github-workflows-templates/.github/workflows/sync-main-to-dev.yml@<commit-sha>
    with:
      source_branch: main
      target_branch: dev
```

Variant (auto after push to main):

```
on:
  push:
    branches: [ main ]

permissions:
  contents: write

jobs:
  sync:
    uses: lferrarotti74/github-workflows-templates/.github/workflows/sync-main-to-dev.yml@<commit-sha>
    with:
      source_branch: main
      target_branch: dev
```

Operational tips:
- Use `concurrency` to avoid overlapping runs.
- If `dev` is protected, enable “Allow GitHub Actions to push to protected branches” or configure appropriate bypass rules.
- The workflow pushes only when `main` is not already contained in `dev` (idempotent).

## Docker Hub Description (Reusable)

Publishes a Markdown file from your repository as the Docker Hub repository overview. Edits made directly on the Docker Hub website are overwritten.

- Recommended triggers:
  - `push` to the publish branch, filtered by `paths` to the published file and the caller workflow.
  - `workflow_dispatch` for manual syncs.
- Minimal permissions:
  - `contents: read`
- Triggers, path filters and concurrency belong in the caller; `workflow_call` cannot filter by path.

Caller example:

```
name: Sync Docker Hub description

on:
  push:
    branches: [ main ]        # keep in step with publish_branch
    paths:
      - 'DOCKERHUB.md'        # keep in step with readme_filepath
      - '.github/workflows/dockerhub-description.yml'
  workflow_dispatch:

permissions:
  contents: read

concurrency:
  group: dockerhub-description-${{ github.ref }}
  cancel-in-progress: true

jobs:
  sync:
    uses: lferrarotti74/github-workflows-templates/.github/workflows/dockerhub-description.yml@<commit-sha>
    with:
      repository: lferrarotti74/speedtest-ookla
    secrets:
      DOCKERHUB_USERNAME: ${{ secrets.DOCKERHUB_USERNAME }}
      DOCKERHUB_TOKEN: ${{ secrets.DOCKERHUB_TOKEN }}
```

Notes:
- Only runs on `publish_branch` (default `main`) publish; on any other ref the job is skipped.
- The file defaults to `./DOCKERHUB.md` (`readme_filepath`). Docker Hub limits it to 25,000 bytes; longer content is truncated.
- `short_description` is limited to 100 bytes. When empty, it is not sent, so the existing one is kept.
- `enable_url_completion: true` turns relative links and images into absolute GitHub URLs.
- The publishing action asks for a Docker Hub token with `read/write/delete` scope.
- Keep `github.ref` in the concurrency group, so a manual run from another branch cannot cancel a publish in progress.

## Pinning Strategy

- Prefer pinning to a commit SHA (immutable) for production use. Released tags (e.g., `@v0.1.0`) can be used for testing/non‑production. Avoid floating refs like `@main`.

## Finding the Commit SHA

```
Use one of these methods to obtain a commit SHA for pinning:

1) Current repo (your local checkout):
   git rev-parse HEAD

2) Another repo by tag (resolves annotated tags to the commit):
   # Replace <owner>/<repo> and <tag>
   git ls-remote https://github.com/<owner>/<repo>.git <tag>^{}
   # Example:
   git ls-remote https://github.com/lferrarotti74/github-workflows-templates.git v0.1.0^{}

3) Another repo by branch:
   # Replace <owner>/<repo> and <branch>
   git ls-remote --heads https://github.com/<owner>/<repo>.git <branch>
   # Example:
   git ls-remote --heads https://github.com/lferrarotti74/github-workflows-templates.git main

4) GitHub CLI (if you use gh):
   # Branch:
   gh api repos/<owner>/<repo>/git/refs/heads/<branch> --jq .object.sha
   # Tag (handles annotated tags — two-step):
   TAG_OBJ_SHA=$(gh api repos/<owner>/<repo>/git/refs/tags/<tag> --jq .object.sha)
   gh api repos/<owner>/<repo>/git/tags/$TAG_OBJ_SHA --jq .object.sha

Once you have the SHA, pin your reusable workflow:
uses: <owner>/<repo>/.github/workflows/<workflow>@<commit-sha>
```

## Image Naming (Docker Hub)

- Set `image_name` to your Docker Hub repo in `namespace/image` form, e.g., `lferrarotti74/speedtest-ookla`.