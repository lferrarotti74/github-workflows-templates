# Triggers and Permissions

This document outlines recommended GitHub Actions triggers and minimal permissions for the reusable workflows in this repository. Use these as caller-side guidance when referencing workflows via `uses: lferrarotti74/github-workflows-templates/.github/workflows/<file>@<ref>`.

## Docker Scout

- Recommended triggers:
  - `pull_request` to analyze images and write summary comments directly on PRs.
  - Optional `schedule` (cron) for periodic scans; note scheduled runs do not comment on PRs.
- Minimal permissions:
  - `contents: read`
  - `pull-requests: write` (required to post PR comments)
- Optional permissions:
  - Remove `packages: write` unless also scanning/publishing GHCR.
- Notes:
  - Pass `image_name` (Docker Hub repo, e.g., `lferrarotti74/speedtest-ookla`) and a valid `compare_tag` (e.g., `latest`).
  - If your Dockerfile is in a subfolder, set `dockerfile` (default `Dockerfile`) and, if needed, `build_context` (default `.`). Both are relative to the repository root; `dockerfile` is not resolved against `build_context`. A non-default `dockerfile` that does not exist fails the job. With the default value and no root `Dockerfile`, the remote `<image_name>:<compare_tag>` is analyzed instead.
  - Base image CVEs are excluded by default. With a private or non-official base image Scout can fail with `could not filter by base image CVEs: no base image could be identified`; set `ignore_base: false` (default `true`) in that case. Base image CVEs are then included in the results.
  - Base image recommendations run by default. If they fail with `image has no base image`, set `recommendations: false` (default `true`): the job then runs `cves,compare` on pull requests that build an image, and `cves` otherwise. Such callers usually need `ignore_base: false` too.
  - If using an `.env` file, set `env_file_path` (e.g., `env/.env`) and `version_var_name` (e.g., `SPEEDTEST_VERSION`). The reusable workflow maps that to `ARG VERSION` in your Dockerfile.

Caller skeleton:

```yaml
on:
  pull_request:
    branches: [ main ]
permissions:
  contents: read
  pull-requests: write

jobs:
  scout:
    uses: lferrarotti74/github-workflows-templates/.github/workflows/docker-scout.yml@<commit-sha>
    with:
      image_name: lferrarotti74/speedtest-ookla
      compare_tag: latest
      env_file_path: env/.env
      version_var_name: SPEEDTEST_VERSION
    secrets:
      DOCKERHUB_USERNAME: ${{ secrets.DOCKERHUB_USERNAME }}
      DOCKERHUB_TOKEN: ${{ secrets.DOCKERHUB_TOKEN }}
```

## Sync Main to Dev

- Recommended triggers:
  - `workflow_dispatch` for manual operations.
  - `schedule` (cron) for periodic sync.
  - Optional `push` on `main` for immediate sync after merges.
- Required permissions:
  - `contents: write` (needed to push commits to target branch)
- Repository settings:
  - Enable “Read and write permissions” for `GITHUB_TOKEN` in repo settings, or use a PAT if required.
- Best practice:
  - Use `concurrency` to avoid overlapping sync runs.

Caller skeleton:

```yaml
on:
  workflow_dispatch:
  schedule:
    - cron: '0 3 * * *'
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

## Build Extended (Docker)

- Recommended triggers:
  - `push` to `main` for continuous builds and publishing.
  - `workflow_dispatch` for manual builds.
  - Optional `pull_request` with `enable_push: false` for build validation without publishing.
- Minimal permissions:
  - `contents: read`
  - If `enable_security_scan: true`: also add `security-events: write` to upload SARIF
- Optional permissions:
  - `packages: write` only if pushing to GHCR in addition to Docker Hub.
- Notes:
  - Provide Docker Hub secrets: `DOCKERHUB_USERNAME`, `DOCKERHUB_TOKEN`.
  - Configure `arch_list`, `enable_push`, and optional GHCR settings as needed.
  - To enable security scanning (Trivy + Grype + OSV + SBOM), set `enable_security_scan: true` in the caller `with:` inputs.
  - Security scan artifacts are grouped under `security-reports` and the build summary displays CVE and secret counts.

Caller skeleton:

```yaml
on:
  push:
    branches: [ main ]
  workflow_dispatch:
permissions:
  contents: read

jobs:
  build:
    uses: lferrarotti74/github-workflows-templates/.github/workflows/build-extended.yml@<commit-sha>
    with:
      image_name: lferrarotti74/speedtest-ookla
      arch_list: linux/amd64,linux/arm64
      enable_push: true
      enable_security_scan: true
    secrets:
      DOCKERHUB_USERNAME: ${{ secrets.DOCKERHUB_USERNAME }}
      DOCKERHUB_TOKEN: ${{ secrets.DOCKERHUB_TOKEN }}
```

## Create Release

- Recommended triggers:
  - `workflow_dispatch` to create releases manually.
  - `push` on tags (e.g., `v*`) to automate release creation on version tags.
- Minimal permissions:
  - `contents: write` (required to create releases)
- Notes:
  - Ensure semantic versioning and tag format alignment (e.g., `v1.2.3`).

Caller skeleton:

```yaml
on:
  workflow_dispatch:
  push:
    tags:
      - 'v*'
permissions:
  contents: write

jobs:
  release:
    uses: lferrarotti74/github-workflows-templates/.github/workflows/create-release.yml@<commit-sha>
```

## Docker Hub Description

- Recommended triggers:
  - `push` to `main`, with `paths` limited to the published file and the caller workflow.
  - `workflow_dispatch` for manual syncs.
- Minimal permissions:
  - `contents: read`
- Best practice:
  - Set `concurrency` in the caller, with `github.ref` in the group.
- Notes:
  - Provide Docker Hub secrets: `DOCKERHUB_USERNAME`, `DOCKERHUB_TOKEN`.
  - Only runs on `publish_branch` (default `main`) publish. If you change it, change `on.push.branches` too.
  - Triggers and path filters must be in the caller; `workflow_call` cannot filter by path.

Caller skeleton:

```yaml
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

## Cleanup Registry Tags

**Treat every deletion as permanent.** Run with `dry_run: true` first and read the job summary.

- Recommended triggers:
  - `schedule` (weekly).
  - `workflow_dispatch` with a `dry_run` input.
- Minimal permissions:
  - `contents: read`
  - `packages: write` (the reusable workflow requests it, so the caller must grant it even for Docker Hub only or dry runs)
- Best practice:
  - Give cleanup its own Docker Hub token. A token with delete permission in the build's secret would let every build delete from any of your repositories.
  - Before the first full run, delete a single tag: a dry run does not exercise either delete call.
  - Set `concurrency` in the caller, so two cleanups never run together.
  - Schedule it away from your image builds. If tags change while the run is planning, it stops without deleting.
- What is deleted:
  - Only tags that fully match `tag_pattern` and carry a valid `YYYY-MM-DD` date, beyond the newest `keep` by that date. Never `latest`, `buildcache` or `v*`.
  - GHCR deletes package versions, not tags: a version goes only if all its tags are selected and nothing that survives references it. Its untagged platform and attestation manifests go with it unless something that survives references them.
  - GHCR also deletes leftover untagged versions that no kept tag needs, such as the per-platform indexes left by builds that push by digest and then run `imagetools create`, including those whose tag an earlier run removed. This covers any old untagged version, so **anyone pulling such an image by digest loses it**.
  - An untagged version is kept if it is newer than `untagged_min_age_days` (a build may not have tagged it yet), or if it references anything a kept tag reaches.
- Failure behavior:
  - An incomplete listing, an unreadable manifest, or an empty or unanchored pattern stops the run before anything is deleted, for all registries and images.
  - A failure during deletion does not undo earlier deletions; the run fails and lists what was not deleted.
- Notes:
  - GHCR: the calling repository needs the **Admin** role on the package (Package settings → Manage Actions access). A repository that published the package normally has it.
  - GitHub refuses to delete a public package version with more than 5,000 downloads.
  - A first run with thousands of GHCR versions can take several hours because of GitHub's rate limits; start it when no build is due. If a run stops halfway, a later run removes the untagged manifests left behind.
  - Docker Hub tags are deleted through `DELETE /v2/repositories/<owner>/<name>/tags/<tag>/`, which Docker's `hub-tool` uses but the current API reference does not document. A dry run does not prove that your token may delete.
  - Needs GitHub.com: the workflow loads its script with `job.workflow_sha`, which GitHub Enterprise Server does not provide.

Caller skeleton:

```yaml
on:
  schedule:
    - cron: '17 4 * * 0'
  workflow_dispatch:
    inputs:
      dry_run:
        type: boolean
        default: true
      keep:
        type: number
        default: 30

permissions:
  contents: read
  packages: write

concurrency:
  group: cleanup-registry-tags
  cancel-in-progress: false

jobs:
  cleanup:
    uses: lferrarotti74/github-workflows-templates/.github/workflows/cleanup-registry-tags.yml@<commit-sha>
    with:
      images: lferrarotti74/speedtest-ookla
      tag_pattern: '^ubuntu-update-\d{4}-\d{2}-\d{2}$'
      # fromJSON: a manual number input can arrive as a string
      keep: ${{ fromJSON(inputs.keep || 30) }}
      # manual runs follow the checkbox; scheduled runs stay dry until the
      # repository variable REGISTRY_CLEANUP_ENABLED is 'true'
      dry_run: ${{ github.event_name == 'workflow_dispatch' && inputs.dry_run || github.event_name == 'schedule' && vars.REGISTRY_CLEANUP_ENABLED != 'true' }}
    secrets:
      DOCKERHUB_USERNAME: ${{ secrets.DOCKERHUB_USERNAME }}
      DOCKERHUB_TOKEN: ${{ secrets.DOCKERHUB_CLEANUP_TOKEN }}
```

---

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