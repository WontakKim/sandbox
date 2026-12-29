# Publish a release

Use the [Release workflow](../../.github/workflows/release.yml) to publish a source release and update Homebrew stable. Both jobs run on Ubuntu. Homebrew builds `sbx` on the user’s Mac with Swift 6.2 or later from the Command Line Tools or Xcode.

## Before you release

- Use a public repository on GitHub.com with `main` as the default branch. Protect `main`, restrict `v*` tag creation to the workflow, and prevent tag moves and deletions.
- Allow the publish job’s `GITHUB_TOKEN` to create tags and releases and push a formula-only fast-forward commit to `main`. Keep `main` unchanged while the workflow runs.
- Review the pull request results and [run the standard checks on a Mac](testing.md#run-the-standard-checks). The release workflow doesn’t compile the helpers, install the formula, verify Apple Container compatibility or run the tests. To check Homebrew packaging, [build the committed source](../../README.md#installation) and [test the local installation](testing.md#check-a-local-homebrew-build).

**The workflow makes the tag and GitHub Release public before it updates the formula.** A failure can leave some of those changes in place. [Check publication state](#recover-a-failed-release) before retrying.

## Select a version

Choose a plain `X.Y.Z` project version whose `vX.Y.Z` tag is unused. If the formula already has a stable release, the new version must be higher.

| Trigger | What to do |
| --- | --- |
| Push to `main` (excluding force pushes) | Increase `[project].version` in `pyproject.toml`, run `uv lock`, and merge both `pyproject.toml` and `uv.lock` into `main`. Leave the formula’s stable section unchanged. |
| Manual run | If the version on `main` already qualifies, select **Actions → Release → Run workflow** on `main`. |

A push compares the version before and after the entire push. An unchanged version skips publication. A manual run skips that comparison but still checks the stable version, source commit and tag availability.

## Verify publication

1. **Check both jobs.** The check job hashes the source archive for the exact `main` commit. The publish job downloads it again and stops before creating the tag if the SHA-256 digests differ.
2. **Check the tag and GitHub Release.** The tag must point to the source commit, not the later formula update. The release notes identify the commit archive and its SHA-256. Use that URL for checksum verification, not GitHub’s automatically generated tag archive.
3. **Check the formula on `main`.** The formula-only commit must pin the same URL, version and SHA-256 in `Formula/sbx.rb`. To test the published version on a Mac, follow [Install Homebrew stable](../how-tos/install.md#install-homebrew-stable).

## Recover a failed release

Inspect the remote tag, draft or published GitHub Release and current stable formula before choosing a recovery path.

| What exists | Next action |
| --- | --- |
| No tag or release | Fix the failure, review the current `main` tip, and retry manually only if the version still qualifies. |
| Tag exists, but publication is incomplete | Investigate the partial release. Don’t move or reuse the tag. Use a higher version for a new run. |
| Complete release, but the formula push failed | Recover only the formula as described below. Don’t republish or overwrite a newer release. |

### Recover only the formula

1. Use Python 3.11 or later, Git and curl in a clean, trusted checkout of the **tagged source commit**. Confirm `git rev-parse HEAD` matches the GitHub Release tag. Replace `OWNER/REPO` below with the GitHub repository.
2. Download the commit archive and print the proposed formula without modifying the checkout:

   ```sh
   GITHUB_REPOSITORY=OWNER/REPO GITHUB_SHA=$(git rev-parse HEAD) \
     python3 -I scripts/release.py verify
   ```

3. Compare the proposed URL and SHA-256 with the release notes and the version with the tag. Stop on any mismatch or if `main` already pins this or a newer release.
4. On a new branch based on the latest `main`, apply only the generated stable section of `Formula/sbx.rb`. Submit the change through the usual review process and verify the formula on `main` after merge.
