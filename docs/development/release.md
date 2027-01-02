# Publish a release

Maintainers use the [Release workflow](../../.github/workflows/release.yml) to publish a source archive URL and SHA-256 and update Homebrew stable. Homebrew compiles the programs, signs the Host and assembles the VM system images on the user's Mac. The workflow doesn't distribute prebuilt `sbx` binaries or bottles.

**The CLI version alone doesn't confirm publication.** This checkout sets [the CLI version](../../cmd/cli/VERSION) to `0.11.1`. The [formula](../../Formula/sbx.rb) pins the stable release separately. Its HEAD source follows the tap's `main`. Check the tag and GitHub Release before treating a version as published.

## Before you release

- Use a public GitHub.com repository with `main` as the release branch. Protect `main`, restrict `v*` tag creation and prevent tag moves and deletions.
- Allow the publish job's token to create a tag and release and push a formula-only fast-forward commit to `main`. Keep `main` unchanged during publication.
- Review the source, formula and pull request checks. [Test the checkout](testing.md), including live behavior and the intended Mac installation. The two Ubuntu release jobs build the [Go release tool](../../scripts/release), not the product, and don't run these tests.

**The tag and GitHub Release become public before the formula push.** A failed run can leave partial changes. [Inspect publication state](#recover-a-failed-release) before retrying.

## Select a version

Use a plain `X.Y.Z` in `cmd/cli/VERSION`, without leading zeroes in multi-digit components. Choose an unused `vX.Y.Z` tag and a version higher than any stable version pinned in the formula. Leave the marked stable section for the tool to update.

| Trigger | What qualifies |
| --- | --- |
| Non-forced push to `main` | Increase the version relative to the commit before the **entire push**. An unchanged version or first introduction of `cmd/cli/VERSION` skips publication. A decrease or unverifiable prior revision fails the check. |
| **Actions → Release → Run workflow** on `main` | Use only for an intentional release of an eligible tip. Manual dispatch skips the before-push comparison, not the stable, tag or source checks. |

## Verify publication

1. Check both jobs. `release check` verifies the source tip and unused tag, hashes the commit archive and supplies the tag and SHA-256. `release publish` checks the selected tag and downloads the archive again. A digest mismatch stops publication.
2. Confirm that the public tag points to the **source commit**, not the formula update. Compare the release notes with the exact commit archive URL and SHA-256. A tag archive isn't the same checksum input.
3. Verify the formula-only commit on `main` pins that URL, version and digest. Check the resulting stable installation separately on a Mac.

## Recover a failed release

Inspect the remote tag, any draft or published GitHub Release and the current formula. If neither tag nor release exists, fix the failure and review the current tip before rerunning. If a tag exists but publication is incomplete, investigate before using a higher version. Don't move or reuse the tag.

### Recover only the formula

If the release is complete but the formula push failed, don't republish. In a clean, trusted checkout of the **tagged source commit**, use Go, Git and curl. Confirm `git rev-parse HEAD` matches the release commit. Replace `OWNER/REPO` with the repository name. This command downloads the public commit archive and prints the proposed formula without publishing it:

```sh
GITHUB_REPOSITORY=OWNER/REPO GITHUB_SHA=$(git rev-parse HEAD) \
  go run -mod=readonly ./scripts/release verify
```

Compare the URL, version and SHA-256 with the release notes and tag. Stop on any mismatch or if `main` already pins this or a newer version. On a new branch from current `main`, apply only the proposed stable section of `Formula/sbx.rb`. Submit it for review and verify the formula after merge.
