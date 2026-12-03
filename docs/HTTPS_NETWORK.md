# Durable rootless HTTPS network for the Mini App

This is a prepared migration, not evidence of deployment. Run only through the
existing `secretary-staging` account, pinned SSH host and `rootless` Docker
context. No root, sudo, system Docker socket, new firewall rule or certificate
key transfer is involved. The administrator-owned public443 → localhost8443
forwarder stays as provisioned. Preserve the existing database and certificate
volumes. A deployment and the restart checks briefly interrupt the service.

## Failure and topology

The prior HTTPS override used `network_mode: service:bot`. Docker resolves that
to the bot container's network namespace. A bot restart can leave Caddy sharing
the old namespace while the new bot listens elsewhere. `depends_on.restart`
only helps Compose-orchestrated changes, not an independent runtime restart.
The explicit-operation boundary is documented in
[Compose startup order](https://docs.docker.com/compose/how-tos/startup-order/).

The new override gives both containers their own namespace on the dedicated
`secretary-staging_miniapp_backend` bridge. Caddy connects to the Compose DNS
name `bot:8080`. The bot listens on `0.0.0.0:8080` **inside its container**, with
no published HTTP port. Only Caddy publishes `127.0.0.1:8443`. Thus bot container
identity/address changes do not pin Caddy to an obsolete namespace.
Compose service-name discovery and address changes are described in
[Docker networking](https://docs.docker.com/compose/how-tos/networking/);
the proxy syntax is from [Caddy reverse_proxy](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy).

The bridge is not `internal: true`: both services need outbound access (Telegram,
AI/Google for the bot; ACME for Caddy). No other Compose project is joined.
Caddy retains user10001, dropped capabilities, read-only root filesystem,
resource limits, no admin endpoint and the existing external certificate volume.

The Caddy template allows17MiB multipart envelopes only on POST
`/api/v1/archive/import` (the app independently caps the JSON file at16MiB).
Voice POST stays6MiB, all ordinary requests stay16KiB. It uses the fixed upstream
`bot:8080`, never a URL supplied by a browser.

## Preparation and immutable packaging

1. Complete the normal Windows/Linux checks and container smoke for the exact
   committed release. `scripts/check_container.py --export-dir` produces the
   existing three-file immutable image bundle; do not rebuild it after testing.
   See `ARTIFACT_DELIVERY.md`, including config/OCI identity verification.
2. The current `.github/workflows/checks.yml` only uploads `runtime-image.tar`,
   `compose.staging.yml`, `manifest.json`. It does **not** include the network
   files below. Ship these as an additional explicit archive from the **same
   successful commit**; do not modify the image manifest or pretend the network
   files were already inside the three-file bundle.
3. From the verified checkout, produce the supplemental package without secret
   files. In PowerShell, with `$ReleaseCommit` set to the exact successful SHA:

   ```powershell
   git archive --format=tar --output=secretary-https-network.tar $ReleaseCommit deploy/compose.miniapp-https-bridge.json.template deploy/Caddyfile.bridge.template scripts/prepare_https_bridge.py docs/HTTPS_NETWORK.md
   Get-FileHash -Algorithm SHA256 -LiteralPath secretary-https-network.tar
   ```

   Record the commit and hash with the image artifact/run identity. Transfer to a
   new release directory via the verified non-root SSH connection; verify hash
   before extracting these four known paths. The deployment manifest generated
   below adds hashes of the locally rendered config and previous override.

4. Retrieve or read only the existing **non-expanded JSON HTTPS override**. Do not
   use `docker compose config` output or copy secret files. Preparation runs on
   the server as `secretary-staging`, or locally using this nonsecret input.
   Example on the server after the supplemental package is extracted:

   ```sh
   python3 scripts/prepare_https_bridge.py \
     --current-override /home/secretary-staging/.config/secretary-staging/miniapp-https/compose.miniapp-https.json \
     --output-dir /home/secretary-staging/releases/RELEASE-https-bridge \
     --remote-directory /home/secretary-staging/releases/RELEASE-https-bridge
   ```

   Replace `RELEASE` with the recorded release name. Confirm the source path
   against the active deployment; historical filenames are not proof. The output
   directory must be new and its parent must exist. The tool refuses overwrites,
   mutable image tags, arbitrary publishing, unsafe paths and credential fields.
   It preserves the original Caddy image pin, hostname, certificate volume and
   nonsecret feature settings; it generates a fresh versioned Caddyfile path.

   The result is exactly `Caddyfile`, `compose.miniapp-https.json`,
   `PREPARATION.json`. Review these nonsecret files and hashes before deployment.

Tests need `scripts/prepare_https_bridge.py` and the two `deploy/` templates in
the Docker **test stage** and build-context allowlist. They do not belong in the
runtime image. The runtime app must support `SECRETARY_MINIAPP_BIND=0.0.0.0`
without removing its normal127.0.0.1 default or Telegram owner authentication.

## Preflight and backup

Use the existing deployment lock and existing fresh backup/restore procedure.
Back up/restore-check the SQLite data and retain the old runtime image, old
baseline Compose, old JSON HTTPS override, old Caddyfile and their hashes. Keep
certificate files in their existing volume; do not print/copy their contents.
Do not change `compose.env` flags (voice, Grok, Google, owner tasks) accidentally.

Set these shell variables to independently verified paths/IDs in the same
non-root shell; the values below are placeholders, not discovered live state:

```sh
set -eu
COMPOSE_ENV=/home/secretary-staging/.config/secretary-staging/compose.env
BASE_COMPOSE=/home/secretary-staging/releases/RELEASE/compose.staging.yml
HTTPS_OVERRIDE=/home/secretary-staging/releases/RELEASE-https-bridge/compose.miniapp-https.json
PREVIOUS_COMPOSE=/home/secretary-staging/releases/PREVIOUS/compose.staging.yml
PREVIOUS_HTTPS=/home/secretary-staging/.config/secretary-staging/miniapp-https/compose.miniapp-https.json
PREVIOUS_IMAGE=sha256:PREVIOUS_VERIFIED_IMAGE_DIGEST
SECRETARY_IMAGE=sha256:NEW_VERIFIED_IMAGE_DIGEST
export SECRETARY_IMAGE
dc() {
  docker --context rootless compose --env-file "$COMPOSE_ENV" -p secretary-staging \
    -f "$BASE_COMPOSE" -f "$HTTPS_OVERRIDE" "$@"
}
docker --context rootless info --format '{{json .SecurityOptions}}'
dc config --quiet
```

The Docker result must confirm rootless. Retain any additional existing
**application-only** overrides in the same known order in `dc`; replace the old
HTTPS override rather than stacking it under the new one. Stacking would retain
the old `network_mode`/bot ports through Compose merging and is invalid. Never
use an unreviewed override from another release or a default ambient `.env`.

Validate the versioned Caddyfile with its already loaded immutable Caddy image,
no network and no real certificates mounted (set the two nonsecret variables):

```sh
CADDY_IMAGE=sha256:EXISTING_VERIFIED_CADDY_DIGEST
CADDYFILE=/home/secretary-staging/releases/RELEASE-https-bridge/Caddyfile
docker --context rootless run --rm --network none --user 10001:10001 \
  --read-only --cap-drop ALL --security-opt no-new-privileges \
  --tmpfs /tmp:rw,noexec,nosuid,size=8m \
  --tmpfs /data:rw,noexec,nosuid,size=8m,mode=0700,uid=10001,gid=10001 \
  --tmpfs /config:rw,noexec,nosuid,size=4m,mode=0700,uid=10001,gid=10001 \
  -e XDG_DATA_HOME=/data -e XDG_CONFIG_HOME=/config \
  --mount "type=bind,source=$CADDYFILE,target=/etc/caddy/Caddyfile,readonly" \
  "$CADDY_IMAGE" caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
```

Only validation success establishes compatibility with the actual Caddy binary.
The offline unit tests cannot establish that. Before changing services, verify
the previous active container/image pair and that no other process owns8443.

## Apply and verify

After backup/restore verification and review of this exact prepared pair:

```sh
dc stop miniapp_https
dc rm -f miniapp_https
dc up -d --no-deps --force-recreate bot
dc up -d --no-deps --force-recreate miniapp_https
dc ps
```

Stopping and removing only the Caddy service container first releases its old
namespace dependency; this command does not delete any volume. Bot replacement
releases the old8443 port. Do not use `down`, `--volumes`, volume pruning or
delete the old image/config. Wait for successful polling health before acceptance.
If the HTTPS recreation fails, follow rollback immediately rather than editing
live secrets or granting privileges.

Read only scoped metadata (IDs from `dc ps -q`):

```sh
BOT_CONTAINER=$(dc ps -q bot)
HTTPS_CONTAINER=$(dc ps -q miniapp_https)
docker --context rootless inspect --format '{{.State.Health.Status}} {{.Image}} {{.RestartCount}}' "$BOT_CONTAINER"
docker --context rootless inspect --format '{{.HostConfig.NetworkMode}} {{json .NetworkSettings.Ports}}' "$BOT_CONTAINER" "$HTTPS_CONTAINER"
```

Require: new verified bot image, healthy polling; separate bridge namespaces;
no bot host binding; only Caddy loopback8443. Use the real expected hostname to
check the public HTTPS page without disabling certificate verification:

```sh
MINIAPP_ORIGIN=https://VERIFIED_HOSTNAME
curl --fail --silent --show-error --max-time 20 --output /dev/null "$MINIAPP_ORIGIN/miniapp/"
curl --silent --show-error --max-time 20 --output /dev/null --write-out '%{http_code}\n' \
  -H 'Content-Type: application/json' --data '{"init_data":""}' "$MINIAPP_ORIGIN/api/v1/session"
```

The first must succeed; missing Telegram authentication must still yield401.
Confirm opening from Telegram with the owner. Do not log/initData or cookies.

To verify the repaired failure case, retain `HTTPS_CONTAINER`, restart only the
bot using `docker --context rootless container restart "$BOT_CONTAINER"`, then
wait for health and rerun the public page and negative-auth checks. Confirm
`dc ps -q miniapp_https` is unchanged. Next, within the approved maintenance
window, run `dc up -d --no-deps --force-recreate bot`, wait for health and rerun
the same checks with Caddy unchanged. This second check exercises a genuinely
new bot identity/address. Do not infer restart resilience from static config
or from restarting both services together.

## Rollback

Keep the old config/Caddyfile at their original versioned paths. Verify additive
database compatibility with the previous image before starting it. If not
compatible, stop and use the already verified restore procedure; do not replace
a live database file while any process is writing it.

```sh
dc stop miniapp_https
dc rm -f miniapp_https
SECRETARY_IMAGE="$PREVIOUS_IMAGE"
export SECRETARY_IMAGE
BASE_COMPOSE="$PREVIOUS_COMPOSE"
HTTPS_OVERRIDE="$PREVIOUS_HTTPS"
dc config --quiet
dc up -d --no-deps --force-recreate bot
dc up -d --no-deps --force-recreate miniapp_https
dc ps
```

Recreating both restores the old same-namespace topology against the current
old-image container instead of the orphaned namespace. This is a recovery,
not the durable fix; a later independent bot restart may reproduce the old bug.
Verify polling, public HTTPS and owner authentication again. Preserve both data
volumes and all old/new release evidence for the next attempt.
