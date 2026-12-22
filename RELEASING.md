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

The [Release workflow](.github/workflows/release.yml) serializes releases (`concurrency.group: release`). Queued runs check out the latest `main` and consume only still-pending change intents; runs with none skip publication. pnpm's ledger (`.changeset/ledger.yaml`) prevents already-consumed intents from being released again.

The job sequence is `prepare-candidate` → `verify` → `notify-approval-needed` → `publish`, following the same prepare, verify, approve, then commit/publish flow used in `PostHog/posthog-godot`:

1. In a read-only job, `pnpm` 11.13.1 applies pending change intents locally (`pnpm version -r`), updating `package.json`, `CHANGELOG.md`, and `.changeset/ledger.yaml`. `scripts/bump-version.py` synchronizes `PostHog.uplugin` (including incrementing integer `Version`) and `Source/PostHog/Private/PostHogClient.cpp`. The job uploads `release.patch` and records its SHA-256 checksum, source commit, and resulting Git tree SHA. **No version commit or remote change is made.**
2. The reusable [CI workflow](.github/workflows/ci.yml) checks out the source commit and applies the exact patch across Linux, macOS, Windows, and the AlmaLinux 8 (`manylinux_2_28`) Linux glibc 2.28 container. `scripts/release-candidate.py` verifies the source commit, patch checksum, resulting tree, and synchronized versions. CI runs packaging/release unit tests, C11/C++20 header checks, static-library link/execute smoke tests, glibc 2.28 symbol checks, and assembles a candidate drop-in ZIP (`posthog-unreal-plugin`).
3. Slack receives an approval request. Review the `release-candidate-<sha>` patch, `posthog-unreal-plugin` preview ZIP (extracting `PostHog/` into a test Unreal 5.8 C++ project's `Plugins/` directory when verifying UE integration), workflow summary, and CI results, then approve the **single `Release` deployment** in GitHub.
4. Only after approval does `publish` obtain the environment-protected GitHub App token. It reapplies the verified patch and calls `scripts/commit-release.py` to create a GitHub-signed version commit on `main`. The expected-parent check rejects concurrent changes to `main`. A retry can reuse an already-created signed commit only when its parent, tree, message, and verified signature match this candidate exactly.
5. The same approved job checks out the signed commit, verifies its Git tree matches the tested candidate, runs unit tests, stages all three pinned `posthog-rs-ffi` archives, assembles the final `posthog-unreal-<version>.zip` + `SHA256SUMS`, creates the unprefixed tag at the signed commit, and publishes the GitHub Release (automatically adding `--prerelease --latest=false` for `0.x` or prerelease tags).

No other job has the App credentials, and there is no second environment or approval. The Slack approval thread receives messages and reactions for approval (✅), successful publication (🚀), or rejection (🚫). Failures and cancellations are reported by the failure notification workflow below. Rejected approvals do not send a PostHog failure event; workflow failures still do.

## One-time repository setup

Configure these before enabling automated releases:

- Create a **`Release` environment** with required reviewers and a selected deployment branch policy allowing only the `main` branch, not tags. Both controls matter: reviewers enforce approval, and the branch policy prevents modified branch workflows from accessing the key. Do not rely on the workflow's editable `if:` condition alone.
- Install a dedicated releaser GitHub App on `PostHog/posthog-unreal` with **Contents: write**. Store its client ID as `GH_APP_POSTHOG_UNREAL_RELEASER_APP_ID` and private key as `GH_APP_POSTHOG_UNREAL_RELEASER_PRIVATE_KEY` as **environment secrets only in `Release`**. Do not make these credentials available as repository or organization secrets.
- Allow that App to bypass the `main` rules requiring a pull request and status checks for its automated version commit while keeping signed commits required (the GitHub GraphQL `createCommitOnBranch` API signs the App's commits).
- Provide `SLACK_CLIENT_LIBRARIES_BOT_TOKEN` and `POSTHOG_PROJECT_API_KEY` as repository/organization secrets, and `SLACK_APPROVALS_CLIENT_LIBRARIES_CHANNEL_ID` and `GROUP_CLIENT_LIBRARIES_SLACK_GROUP_ID` as repository/organization variables. The Slack bot needs `chat:write` and `reactions:write` scopes.
- Configure a tag ruleset preventing updates/deletion of `[0-9]*.[0-9]*.[0-9]*` tags and enable GitHub release immutability. Allow the releaser App to create tags, never move or reuse one.

The workflow's default token has read-only repository access. Preparation and verification cannot commit or publish. Only the approved `publish` job obtains a scoped App token.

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

A failed candidate check or rejected approval leaves `main`, versions, and remote intents unchanged. If `main` moves before committing the approved patch, `scripts/commit-release.py` fails safely without mutating `main`. Dispatch a fresh run on `main` to prepare and verify a new candidate before approving again.

If publication fails **after the version commit**, fix the underlying infrastructure issue and **re-run failed jobs in the original run**, preserving the verified patch and metadata. `scripts/commit-release.py` recognizes and reuses its already-created signed commit if it is still the tip of `main` and its parent, tree, message, and verified signature match. It does not create another version commit.

Inspect any existing tag/release before retrying publication. Never replace a published release, overwrite its assets, move a tag, or disable signing to work around a failure. Candidate patches are retained for five days. If an artifact expires before any commit, dispatch a fresh candidate; if the version commit already exists, ship a new version rather than synthesizing an unverified patch.

### Failed or cancelled release

The independent [release failure notification workflow](.github/workflows/release-failure-notification.yml) checks every completed `main`-branch Release run. It alerts if a job failed, timed out, or was cancelled, and if the publish job never ran in a failed run — covering runner startup failures and runs GitHub Actions ends early.

It stays quiet when a run succeeded, when an approval was rejected and the in-run rejection reply succeeded, or when a superseded queued run was cancelled before starting jobs. It alerts if the GitHub release was created but the released Slack reply was skipped.

Run its unit tests locally with:

```sh
node --test scripts/release-failure-notification.test.cjs
```
