# Publish a release

Use the [Release workflow](../../.github/workflows/release.yml) to publish a Homebrew bottle for Apple Silicon on macOS 26. The workflow tags the tested source commit, creates the GitHub Release, and then pushes a separate formula-only commit to `main`.

## Before you release

- Use a public repository on GitHub.com with `main` as the default branch. Protect `main`, restrict `v*` tag creation to the workflow, and prevent tag moves and deletions.
- Allow the publish job's `GITHUB_TOKEN` to create tags, publish release assets, and push a formula-only fast-forward commit to `main`. Keep `main` unchanged while the workflow runs; it rechecks the remote branch and tag before publishing.
- [Review the test results or run the checks](testing.md#run-the-standard-checks) before releasing. The pull request suite doesn't run on direct pushes or manual releases, and CI doesn't launch guest VMs or build guest images.
- Confirm that the GitHub-hosted `macos-latest` runner still produces an `arm64_tahoe` bottle and that Homebrew still supplies Apple Container 1.8.0.

**The publish job makes the tag and assets public before it updates the formula.** A failed run can leave some of those changes in place, so [check publication state](#recover-a-failed-release) before retrying.

## Select a version

Choose a plain `X.Y.Z` project version whose `vX.Y.Z` tag is unused. If the [formula](../../Formula/sbx.rb) already has a stable release, the new version must be higher—for example, if both are `0.1.2`, a manual run fails even if the tag doesn't exist.

| Trigger | What to do |
| --- | --- |
| Push to `main` (excluding force pushes) | Increase `[project].version` in `pyproject.toml`, run `uv lock`, and merge both `pyproject.toml` and `uv.lock` into `main`. Leave the formula unchanged. |
| Manual run | If the version on `main` already qualifies, select **Actions → Release → Run workflow** on `main`. This also works for a first release with an empty stable section. |

A push trigger compares `[project].version` before and after the **entire push**; an unchanged version skips packaging and publication. A manual run skips that push comparison, but still runs the formula and tag checks.

## Verify publication

1. **Check the Linux version job.** For an eligible release, confirm that it selects the expected tag.
2. **Check the macOS package job.** Confirm that it builds a bottle from the source archive, reinstalls it locally, and verifies that Homebrew installed the expected version from that bottle. Then confirm that `brew test`, the Container version check, and `sbx images` all pass.
3. **Check the Git tag and GitHub Release.** Confirm that the tag points to the tested **source commit** (not the formula update), and that the release contains the bottle, JSON metadata, and `SHA256SUMS`.
4. **Verify asset checksums locally.** Download those three files into an empty directory, then run this command from that directory and confirm both listed files pass:

   ```sh
   shasum -a 256 -c SHA256SUMS
   ```

5. **Check the formula update on `main`.** Confirm that the formula-only commit reached `main` and that `Formula/sbx.rb` points to the released version and assets.

## Recover a failed release

Inspect the remote tag, draft or published releases, uploaded assets, and current formula before choosing a recovery path.

| What exists | Next action |
| --- | --- |
| No tag or release | Fix the failure, review the current `main` tip, and retry manually only if the version still qualifies. |
| Tag exists, but publication is incomplete | Investigate the partial release. Don't move or reuse the tag or overwrite assets; use a higher version for a new run. |
| Complete release, but the formula push failed | Recover only the formula as described below. Don't republish the assets or overwrite a newer release. |

### Recover only the formula

Use Python 3.11 or later in a clean, trusted checkout of the **tagged source commit**. Keep all downloaded files and generated output outside the checkout. In the commands below, replace `OWNER/REPO` with the GitHub repository and `COMMIT` with the full source SHA. Run each step separately and stop if a command fails:

1. **Print the source archive URL**, then download that archive outside the checkout:

   ```sh
   python3 -I scripts/bottle.py OWNER/REPO COMMIT source-url
   ```

2. **Verify the release assets and generate the formula.** Put only the three original release assets in a separate directory. Replace `ARCHIVE` with the downloaded source archive path and `ASSETS` with that directory, and save stdout outside the checkout:

   ```sh
   python3 -I scripts/bottle.py \
     OWNER/REPO COMMIT \
     verify ARCHIVE ASSETS
   ```

3. **Apply only the stable section on a new branch.** Switch from the tagged checkout to a new branch based on the latest `main`, then compare the generated formula with `Formula/sbx.rb`. If `main` already has a newer stable release, stop. Otherwise, apply only the generated stable section.

4. **Submit and verify the update.** Merge the change through the usual review process, then confirm that the update reached `main` and that `Formula/sbx.rb` points to the intended bottle.
