# Deliver the image tested by CI

The `checks.yml` workflow tests every candidate, but saves a release image only
for an explicit `workflow_dispatch` or a push to `release/*`. Its container job
waits for the secret scan and every Windows/Linux shard, then checks the image and
persistent storage. Ordinary branch pushes and pull requests do not publish images.

C16: release publication uses the private repository's GHCR package instead of
Actions artifact storage. `scripts/publish_image.py` validates the exact run and
exported hashes, checks repository/package privacy, tags the already tested image
ID, publishes it, pulls its immutable registry digest and requires the downloaded
image ID/platform to match. No rebuild occurs. The only credential is the job's
short-lived `GITHUB_TOKEN` with `packages: write`; it is never sent to the VPS.
A previously public package is rejected before publication. New packages default
to private; privacy is checked again after publication.

The successful run's summary and log contain the commit, run, tested image ID,
registry digest, Compose SHA-256 and download verification. A failed publication or
download is not a saved release, even if tests passed. Actual CI evidence is
required for every final candidate; mocked publication tests do not provide it.
Container registry storage is currently free under GitHub's container-specific
billing policy (verified 2026-10-11). No old Actions artifacts are deleted and no
storage purchase or budget change is made.

Offline test scope: Linux runs the complete suite in one job; Windows runs four
jobs with `scripts/check.py --tests-only --shard-index N --shard-count 4`
(`N` is 1 through 4). Default local invocation still runs the complete suite.
The runner partitions unittest discovery's ordered top-level module suites by
their index modulo four, retaining module fixtures and every imported or
duplicate test occurrence. `test_check_sharding.py` compares the complete case-ID
multiset with the union of all four partitions. All four Windows jobs are
required before the container job; no failed shard is allowed to be ignored.
Frontend checks run on Linux and Windows shard 1. Each test job retains the
25-minute limit. This partitions work after the previous unsharded Windows job
exhausted that limit; it does not establish success until a fresh exact-commit
CI run completes. No application behavior or test assertions are relaxed.

`scripts/check_container.py` keeps its existing behavior when called without arguments. `--export-dir` requires a new directory outside the repository and valid GitHub run metadata matching a clean checkout. Export happens after both smoke phases, inspection and temporary-resource cleanup. A private temporary directory holds incomplete output; the complete bundle appears only after the archive, Compose and manifest are ready. No second image build occurs after checks.

The temporary CI export bundle contains exactly:

- `runtime-image.tar`: `docker image save` of the tested runtime image, selected by immutable image ID. This is not a saved running container, so its test credentials and temporary data are not included.
- `compose.staging.yml`: the exact bytes used by the check.
- `manifest.json`: schema version, repository, commit SHA, event, run ID/attempt, creation time, platform, image ID, archive/Compose sizes and SHA256 hashes.

The registry tag is `COMMIT-RUN_ID-RUN_ATTEMPT`; delivery selects the recorded
`ghcr.io/OWNER/REPOSITORY@sha256:...` digest, never that mutable tag. Registry versions
are not deleted automatically. To prepare offline delivery, an authorized operator
pulls that exact private digest using a dedicated read-only package credential on
a trusted workstation, confirms the image/config chain and saves it with Docker.
Use the Compose bytes from the exact tested commit and verify their recorded hash.
Record the new transport archive SHA-256 before transfer. A transport archive's
hash may differ from CI's temporary tar while its verified image/config digest
remains identical. Do not call an unverified tar a CI artifact.

Before transfer, verify the image digest and transport bundle file sizes/SHA256 hashes using local tools. Transfer only the image archive, tested Compose and provenance/transport manifest over the already verified SSH connection into a new versioned directory owned by `secretary-staging`. Repeat the hash checks on the VPS. Never transfer GitHub access tokens, SSH private keys, dev/prod `.env` files or production data with the bundle. Do not manually unpack `runtime-image.tar`; load it using the rootless daemon:

```sh
docker --context rootless image load --input runtime-image.tar
```

Inspect the loaded image using its full immutable `sha256:...` ID and require `linux/amd64` and user `10001:10001`. With the same image store, its ID must equal the CI manifest's `image_id`. Across image stores, verify the identity chain described below before selecting `SECRETARY_IMAGE`. Use the independently provisioned staging bot's numeric ID as `STAGING_BOT_ID` and the private staging-secret directory as `STAGING_SECRETS_DIR`. Keep `pull_policy: never`; do not rebuild or substitute a mutable tag.

### Classic Docker and containerd identities

The first delivery exposed a real backend difference: classic Docker reported the image configuration digest, whereas Docker29.8 with containerd reported the OCI manifest digest. [Docker29.8 ImageInspect](https://github.com/moby/moby/blob/docker-v29.8.0/daemon/containerd/image_inspect.go#L85-L89) assigns the target digest as its ID. A differing displayed ID is never sufficient evidence to accept a replacement image.

After verifying the original whole-archive SHA256, read OCI metadata without extracting layers. Require a single expected index descriptor, verify the referenced manifest's byte digest and size, verify its config descriptor references the CI-tested config digest, and verify that config's byte digest, platform, user and rootfs diff IDs. Inspect the loaded image by that verified OCI manifest digest and require its RootFS layers to match. Record both digest types with the release. This proves the same tested content without modifying or rebuilding the archive. Refuse an unsupported or ambiguous metadata layout.

For baseline commit `e538bee2b5acb95692395169389798a49a4ce493` from successful run `34635972812` attempt1, the verified CI config digest is `sha256:f214b4d611cf5276e9c0faacf32371e0af0f0bc1373f64d87ff5a232ed5ebde1` and the loaded OCI manifest digest is `sha256:6fdd953cf03bf91c0188baa47a8e3e04a498ad609805de7cd74cfbd376b3ec82`. All10RootFS layers matched; the original archive was unchanged. These are historical baseline pins, not the pins of future changes.

Use the packaged Compose file with the explicit rootless context, stable project name `secretary-staging`, and dedicated nonsecret `--env-file ~/.config/secretary-staging/compose.env`, as shown in `STAGING.md`. Moving between release directories must not create a different data volume or read an unintended `.env`. Validate with `config --quiet` only; do not print expanded configuration. First deployment still requires verified staging-only credentials and explicit initial-owner provisioning as described in `STAGING.md`.

Serialize deployments. Before replacement, record the previous image ID and retain its Compose and image; preserve the existing named volume. After startup verify the running container's image ID matches the selected manifest and its polling/component health becomes healthy. Check the public HTTPS shell separately using `scripts/check_https.py`; see `../RELEASE_INFRASTRUCTURE_REVIEW.md` for coverage and limits. Exercise only the configured staging bot. Rollback selects the previous image ID and Compose without deleting the volume; check database compatibility first. Production deployment remains a separate authorization.

No SSH deploy action, server credential or broad GitHub credential on the VPS is introduced. The publication job alone has `packages: write`. Server installation remains a separate explicitly approved action. See `DEPLOYMENT_AND_ROLLBACK.md` for the required whole-volume backup, verified restore and target-specific rollback preparation.

Sources checked on 2026-10-11:
- [GHCR privacy and workflow authentication](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)
- [Container registry billing exemption](https://docs.github.com/en/billing/concepts/product-billing/github-packages)

The historical baseline completed Actions export/upload/download/rootless import.
That historical evidence is retained above as background; the current GHCR route
still requires its own successful exact-commit publication and target validation.
