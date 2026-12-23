# Releasing PostHog Unreal SDK

Releases publish a single drop-in plugin archive (`posthog-unreal-<version>.zip`) plus `SHA256SUMS` to GitHub Releases. The ZIP contains the `PostHog/` plugin directory with prebuilt `posthog-rs-ffi` static libraries for macOS arm64, Linux x64, and Windows x64, along with `CHANGELOG.md` and third-party and Rust standard-library license notices.

During `0.x` pre-release development, the Release workflow automatically marks `0.x` and prerelease versions as GitHub prereleases (`--prerelease --latest=false`).

Tags match the SDK version **without a `v` prefix**: use `0.0.2`, not `v0.0.2`.

## How it works

| Trigger | Result |
| --- | --- |
| Push a branch or open a pull request | Run CI (verify pinned native libraries, smoke-link all 3 desktop targets + Linux glibc 2.28, run packaging/release tooling tests); no release is published. |
| Merge a releasable `.changeset/*.md` intent into `main` | Prepare and verify an uncommitted version/changelog patch, then request Slack/GitHub approval to commit and publish it. |
| Manually run Release on `main` | Process any pending change intents through the same publishing pipeline; **not a dry run**. |
| Push a version tag | No release workflow; tags are created by the pipeline. |

The [Release workflow](.github/workflows/release.yml) serializes releases (`concurrency.group: release`). Each run prepares its candidate from the commit that triggered it: stale runs skip cleanly when current `main` has no pending change intents, and otherwise fail asking for a fresh dispatch on current `main`. pnpm's ledger (`.changeset/ledger.yaml`) prevents already-consumed intents from being released again.

The job sequence is `prepare-candidate` → `verify` → `notify-approval-needed` → `publish` (with `resume-check` → `resume-publication` for partial publication recovery, and separate `notify-released` / `notify-release-failed` jobs), following the same release architecture used in `PostHog/posthog-php`:

1. In a read-only job, `pnpm` 11.13.1 applies pending change intents locally (`pnpm version -r`), updating `package.json`, `CHANGELOG.md`, and `.changeset/ledger.yaml`. `scripts/bump-version.py` synchronizes `PostHog.uplugin` (including incrementing integer `Version`) and `Source/PostHog/Private/PostHogClient.cpp`. The job uploads `release.patch` and `candidate.json` and records the patch/manifest SHA-256 checksums, source commit, and resulting Git tree SHA. **No version commit or remote change is made.**
2. The reusable [CI workflow](.github/workflows/ci.yml) checks out the source commit and applies the exact patch across Linux, macOS, Windows, and the AlmaLinux 8 (`manylinux_2_28`) Linux glibc 2.28 container. `scripts/release-candidate.py` verifies the source commit, patch checksum, resulting tree, and synchronized versions. CI runs packaging/release unit tests, C11/C++20 header checks, static-library link/execute smoke tests, glibc 2.28 symbol checks, and assembles a candidate drop-in ZIP (`posthog-unreal-plugin`).
3. Slack receives an approval request. Review the `release-candidate-<sha>` patch, `posthog-unreal-plugin` preview ZIP (extracting `PostHog/` into a test Unreal 5.8 C++ project's `Plugins/` directory when verifying UE integration), workflow summary, and CI results, then approve the **single `Release` deployment** in GitHub.
4. Only after approval does `publish` recheck `main` freshness, unused release refs (`scripts/check-release-refs.py`), and candidate digests, then obtain the environment-protected GitHub App token. It calls `scripts/commit-release.py` to create an atomic GitHub-signed version commit on `main`. The expected-parent check rejects concurrent changes to `main`; if the GraphQL request fails ambiguously after GitHub already applied the commit, `scripts/commit-release.py` reconciles the exact landed commit without sending the mutation twice.
5. The same approved job checks out the signed commit, verifies its Git tree matches the tested candidate, runs unit tests, stages all three pinned `posthog-rs-ffi` archives, assembles the final `posthog-unreal-<version>.zip` + `SHA256SUMS`, creates the unprefixed tag at the signed commit, and publishes the GitHub Release (automatically adding `--prerelease --latest=false` for `0.x` or prerelease tags).

No other job can mint App tokens, and there is no second environment or approval. Dedicated `Notify Slack - Released` and `Notify Slack/PostHog - Release Failed` jobs reply in the approval thread for successful publication (🚀) or rejection (🚫). Failures and cancellations are reported by the independent failure notification workflow below. Rejected approvals do not send a PostHog failure event; workflow failures still do.

## One-time repository setup

Configure these before enabling automated releases:

- Create a **`Release` environment** with required reviewers (prevent self-review checked, allow administrators to bypass unchecked) and a selected deployment branch policy allowing only the `main` branch, not tags. Both controls matter: reviewers enforce approval, and the branch policy prevents modified branch workflows from accessing the environment. Do not rely on the workflow's editable `if:` condition alone.
- Install a dedicated private releaser GitHub App (`Releaser (posthog-unreal)`) on `PostHog/posthog-unreal` with **Contents: write** and no private key secret. Store its Client ID as the `GH_APP_POSTHOG_UNREAL_RELEASER_CLIENT_ID` organization variable (scoped to `PostHog/posthog-unreal`), and configure a **Workload federation** OIDC policy restricted to `PostHog/posthog-unreal`, `.github/workflows/release.yml`, branch `main`, trigger events `push` and `workflow_dispatch`, and the `Release` environment's `environment_node_id`.
- Allow that App to bypass the `main` rules requiring a pull request and status checks (including org-wide CodeQL and Security Audit rulesets) for its automated version commit while keeping signed commits required (the GitHub GraphQL `createCommitOnBranch` API signs the App's commits).
- Provide `SLACK_CLIENT_LIBRARIES_BOT_TOKEN` and `POSTHOG_PROJECT_API_KEY` as repository/organization secrets, and `SLACK_APPROVALS_CLIENT_LIBRARIES_CHANNEL_ID` and `GROUP_CLIENT_LIBRARIES_SLACK_GROUP_ID` as repository/organization variables. The Slack bot needs `chat:write` and `reactions:write` scopes.
- Configure a tag ruleset preventing updates/deletion of `[0-9]*.[0-9]*.[0-9]*` tags and enable GitHub release immutability. Allow the releaser App to create tags, never move or reuse one.

The workflow's default token has read-only repository access. Preparation, verification, and resume checks cannot commit or publish and do not have `id-token: write`. Only the approved `publish` and `resume-publication` jobs run in the `Release` environment with `id-token: write` to exchange their GitHub Actions OIDC token for short-lived installation tokens scoped to `PostHog/posthog-unreal` (`contents: read` for identity resolution in `resume-publication`, `contents: write` for version commit and GitHub Release publication). The initial token is revoked immediately before testing, native-library staging, and packaging steps, and a fresh token is minted right before publishing the GitHub Release (and automatically revoked when the job ends).

## Ship a change

Do **not** edit versions or `CHANGELOG.md` manually. Add a change intent in the feature/fix PR under `.changeset/`:

```markdown
---
'posthog-unreal': patch
---

Describe the user-visible change.
```

Use `patch`, `minor`, or `major`; pnpm combines pending intents and applies the highest required bump. With pinned pnpm installed, `pnpm change posthog-unreal --bump patch --summary "Describe the change"` can generate the file. pnpm removes consumed intent files and records them in `.changeset/ledger.yaml`.

If upgrading the underlying `posthog-rs-ffi` release in the same PR, update `Source/ThirdParty/PostHogRust/native-version.json` and refresh `Source/ThirdParty/PostHogRust/include/posthog.h` with `python3 scripts/fetch-native.py --update-header`.

Run the local checks before opening or merging the PR:

```sh
python3 scripts/package-plugin.py check-version
python3 -m unittest discover -s Tests -p 'test_*.py'
node --test scripts/release-failure-notification.test.cjs
```

To process pending intents without a new push:

```sh
gh workflow run release.yml --ref main
```

There is no publishing dry-run dispatch on `release.yml`. To preview a drop-in ZIP locally without committing a bump, tagging, or publishing:

```sh
python3 scripts/package-plugin.py stage --all --output artifacts/native
python3 scripts/package-plugin.py package --native artifacts/native --output artifacts/releases
```

## Inspect assets and recover failures

```sh
gh run list --workflow release.yml --branch main
gh run watch RUN_ID --exit-status
gh run download RUN_ID --name release-assets --dir artifacts/release-review/RUN_ID
```

Before approval, download `release-candidate-<SOURCE_SHA>` to inspect `release.patch` and `posthog-unreal-plugin` to test the candidate ZIP in Unreal Engine 5.8.

### Partial publication

A failed candidate check or rejected approval leaves `main`, versions, and remote intents unchanged. If `main` moves before committing the approved patch, `publish` fails safely without mutating `main`. Dispatch a fresh run on `main` to prepare and verify a new candidate before approving again.

A commit request that fails ambiguously (for example, an HTTP 502 after GitHub already applied the commit) is reconciled in `scripts/commit-release.py` rather than retried: it accepts the new `main` head only if it is a GitHub-verified, single-parent child of the approved source whose tree and message match the candidate exactly.

If publication fails **after the version commit** (even if newer PRs have merged to `main` since), rerunning the failed `publish` job fails its original-source freshness check because `main` has moved past the source commit. Instead, resume the failed run from `main`, then approve the `Release` environment once:

```sh
gh workflow run release.yml --ref main -f resume_run_id=<failed-release-run-id>
```

Before approval, the read-only `resume-check` job verifies that:
- `resume_run_id` is a completed `Release` run of this repository on `main` with a non-expired `release-candidate-<source>` artifact.
- `release.patch` matches `candidate.json`, and `main` still carries that candidate version (so a later release has not superseded it).
- `scripts/find-version-commit.py` locates the unique first-parent child of the approved source on `main`, confirms its tree equals the source plus `release.patch`, and verifies its GitHub signature and GitHub App authorship.
- `scripts/check-release-refs.py` confirms the release does not already exist and any existing tag is a lightweight tag pointing to that signed version commit.

After approval, `resume-publication` fails closed if `main` moved since the resume dispatch, rechecks the candidate digests, signed version commit, release refs, and releaser App authorship, then checks out the verified signed commit, packages the drop-in ZIP + `SHA256SUMS`, creates/verifies the tag, and publishes the GitHub Release. It reuses the original Slack approval thread when the thread artifact is still available.

Inspect any existing tag/release before retrying publication. Never replace a published release, overwrite its assets, move a tag, or disable signing to work around a failure. Candidate patches are retained for five days. If an artifact expires before any commit, dispatch a fresh candidate; if the version commit already exists, ship a new version rather than synthesizing an unverified patch.

### Failed or cancelled release

The independent [release failure notification workflow](.github/workflows/release-failure-notification.yml) checks every completed `main`-branch Release run (both normal and resumed runs). It alerts if a job failed, timed out, or was cancelled, and if publishing never ran in a failed run — covering runner startup failures and runs GitHub Actions ends early. Across partial failed-job reruns, it combines job outcomes back to the most recent root attempt so publication status is preserved when only `Notify Slack - Released` is retried.

It stays quiet when a run succeeded, when an approval was rejected and the in-run rejection reply succeeded, or when a superseded queued run was cancelled before starting jobs. It alerts if the GitHub release was created but `Notify Slack - Released` was skipped or failed.

Run its unit tests locally with:

```sh
node --test scripts/release-failure-notification.test.cjs
```
