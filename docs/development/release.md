# Publish a release

Use the [Release workflow](../../.github/workflows/release.yml) to publish a Homebrew bottle for Apple Silicon on macOS 26. The workflow tags the tested source commit, creates the GitHub Release, then pushes a separate formula-only commit to `main`.

## Before you release

- Use a public repository on GitHub.com with `main` as the default branch. Protect `main` and restrict creation of `v*` tags to the workflow. Prevent tag moves and deletions.
- Allow the publish job's `GITHUB_TOKEN` to create tags, publish assets, and push a formula-only fast-forward to `main`. Keep `main` unchanged during the run. The workflow rechecks the remote branch and tag before publishing.
- [Review the test results or run the checks](testing.md#run-the-standard-checks) before releasing. The pull request suite doesn't run on direct pushes or manual releases. CI doesn't launch guest VMs or build guest images.
- Confirm that the GitHub-hosted `macos-latest` runner still produces an `arm64_tahoe` bottle and that Homebrew supplies Apple Container 1.8.0.

**The publish job makes the tag and assets public before it updates the formula.** A failed run can leave some of those changes in place. [Check publication state](#recover-a-failed-release) before retrying.

## Select a version

Choose a plain `X.Y.Z` project version with an unused `vX.Y.Z` tag. If the [formula](../../Formula/sbx.rb) already has a stable release, the project version must be higher. For example, if both versions are `0.1.2`, a manual run fails even if the tag is absent.

| Trigger | What to do |
| --- | --- |
| Push to `main` (excluding force pushes) | Increase `[project].version` in `pyproject.toml`, run `uv lock`, and merge both `pyproject.toml` and `uv.lock` into `main`. Leave the formula alone. |
| Manual run | If the version on `main` already qualifies, select **Actions → Release → Run workflow** on `main`. This also works for a first release with an empty stable section. |

A push compares the project version before and after the **entire push**. An unchanged version skips packaging and publication. A manual run skips that comparison, not the formula or tag checks.

## Verify publication

1. Check the Linux version job. For an eligible release it selects the expected tag.
2. Check the macOS package job. It builds a bottle from the source archive and reinstalls it locally. It verifies that Homebrew installed the expected version from the bottle before running `brew test`, checking Container, and running `sbx images`.
3. Verify that the tag points to the tested **source commit**, not the formula update. Check that the GitHub Release contains the bottle, JSON metadata, and `SHA256SUMS`.
4. Download those three files into an empty directory. From that directory, run `shasum -a 256 -c SHA256SUMS`. Expect both listed files to pass.
5. Confirm that the formula-only commit reached `main` and that `Formula/sbx.rb` points to the released version and assets.

## Recover a failed release

Check the remote tag, drafts, published assets, and current formula before deciding what to do.

| What exists | Next action |
| --- | --- |
| No tag or release | Correct the failure, review the current `main` tip, and retry manually only if the version still qualifies. |
| Tag, but publication is incomplete | Investigate the partial release. Don't move or reuse the tag or overwrite assets. Use a higher version for a new run. |
| Complete release, but the formula push failed | Recover just the formula as described below. Don't publish the assets again or overwrite a newer release. |

### Recover only the formula

Use Python 3.11 or later in a clean, trusted checkout of the **tagged source commit**. Replace `OWNER/REPO` with the GitHub repository and `COMMIT` with the full source SHA. Keep downloaded files and generated output outside the checkout.

1. Run `python3 -I scripts/bottle.py OWNER/REPO COMMIT source-url`. Download the archive at the printed URL.
2. Put only the three original release assets in a separate directory. Run `python3 -I scripts/bottle.py OWNER/REPO COMMIT verify ARCHIVE ASSETS`, replacing `ARCHIVE` with the source archive path and `ASSETS` with that directory. Save stdout outside the checkout. Stop if verification fails.
3. Switch from the tagged checkout to a new branch based on the latest `main`. Compare the generated formula with `Formula/sbx.rb`. If `main` already has a newer stable release, stop. Otherwise, apply only the generated stable section.
4. Submit the change through the usual review process. Confirm the update reached `main` and the formula points to the intended bottle.
