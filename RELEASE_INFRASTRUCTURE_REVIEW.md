# Release infrastructure corrections, 11 October 2026

This document distinguishes implementation and local synthetic evidence from the
still-required exact-commit Linux/container CI and live deployment checks. No
production credentials, polling, server changes or private messages were used.

## Dependencies and image contents — C17, N10, N15

`requirements.txt` holds reviewed exact versions. `requirements.lock` records the
SHA-256 of the non-yanked wheels for those exact versions, including Windows and
Linux wheels. Regenerate deliberately with:

```
python scripts/lock_dependencies.py --generate-hashes
```

The generator reads exact-version public PyPI metadata; it does not resolve or
upgrade versions. Review changes before accepting new hashes. CI and Docker use
`--require-hashes --only-binary=:all:`. A missing platform wheel fails installation
instead of building an unreviewed source distribution.

multidict was updated from 6.8.0 to 6.9.1. The former retained 100 references in
each synthetic items-view union/subtraction test; the latter retains zero.
The [upstream advisory](https://github.com/aio-libs/multidict/security/advisories/GHSA-54p9-h82j-f925)
identifies the affected versions and fix. All 31 final exact pins had no listed
vulnerabilities in PyPI's release metadata at the check time. That source check
is not a claim that no unknown or unlisted vulnerabilities exist.

Docker's Debian packages are resolved from the signed 20261011T000000Z snapshot
in `deploy/debian.sources`, including the security archive. Only the snapshot's
expiry check is disabled; Debian signatures and TLS remain required. Advancing
this timestamp is a reviewed dependency update, not an automatic latest install.

CI installs Grype 0.120.1 from its
[official release](https://github.com/anchore/grype/releases/tag/v0.120.1), verifies
the archive SHA-256 and scans the exact Docker image ID used by smoke tests.
The full CVE list and report hash enter the CI log without requiring paid artifact
storage. A known fixable high/critical match or scanner failure blocks publication;
unfixed and lower-severity matches remain visible for review, not silently ignored.
The signed snapshot is reproducible, not a claim that FFmpeg has zero known CVEs.
Actual Grype/Docker execution must be confirmed by the final CI run.

The exact `a2938a5f17c17fc46fa2c91e6ecfe84a1147ffb0` CI run
`38159784169` completed the offline container tests and runtime checks, then
blocked publication on 24 fixable high/critical package matches. Its success in
functional tests is not a successful release. Python 3.14.7 and preinstalled
OpenSSL, Perl and PCRE2 packages were behind available security fixes; merely
installing FFmpeg did not upgrade those base packages.

The replacement base is the official Python 3.14.8 slim-bookworm index
`sha256:48b13b003dda20b16f9442b8475aa05fe21bf6579a8c881db92ffb4d8fd20f83`.
The linux/amd64 manifest/config digest chain and its `PYTHON_VERSION=3.14.8`
metadata were verified against the registry. The same signed Debian snapshot
contains `libssl3`/`openssl` 3.0.22-1~deb12u1, `perl-base` 5.36.0-7+deb12u4
and `libpcre2-8-0` 10.42-1+deb12u2. Its InRelease signature was independently
checked using the keyring from that pinned official base, and its package-index
SHA-256/size matched the signed metadata. The Docker build now upgrades installed
packages from that snapshot before installing FFmpeg. TLS, signatures, hash pins,
native decoder bounds and the scanner's blocking threshold are unchanged.

Sources checked on 2026-10-11: [Python 3.14.8 security release](https://www.python.org/downloads/release/python-3148/),
[Debian OpenSSL](https://security-tracker.debian.org/tracker/source-package/openssl),
[Debian Perl](https://security-tracker.debian.org/tracker/source-package/perl),
[Debian PCRE2](https://security-tracker.debian.org/tracker/source-package/pcre2).
These checks establish available fixes, not that the rebuilt image passes the
scanner. The new exact image must rerun the full container tests, native decoder
checks and Grype. Other known, unfixed Debian/FFmpeg findings remain a separate
documented risk; a green fixable-CVE gate is not proof of zero vulnerabilities.

## Secret detection — N11, H10

Specific xAI key, Google access token, refresh token and client-secret formats are
covered with fabricated examples. In addition to candidate policy checks, CI scans
working files and fetched history with policy from independently reviewed commit
`22d8c912946c521444a29d356606d3464f838d52`. That scan ignores candidate inline
allow comments and candidate ignore files. A local actual scanner run covered
392 publishable files and 75 fetched commits with no findings.

This is not a protected-branch guarantee. The observed default branch was not
protected; reading protection details returned HTTP 403. A contributor able to
change the workflow/check script can still change its execution. Such changes
need independent review; protection/account settings were not changed. Advance
the policy SHA only after reviewing and committing policy changes separately.

## Google identity configuration — N12

The expected Google account and project are no longer source-code constants:

- `SECRETARY_GOOGLE_EXPECTED_ACCOUNT`: the owner's existing connected email.
- `SECRETARY_GOOGLE_EXPECTED_PROJECT`: the existing Google Cloud project ID.

Missing/malformed configuration fails closed when Google is enabled. Before a
future deployment, copy the already-approved account and project into the private
deployment's nonsecret environment configuration and verify them against its
existing credential bundle. Do not replace the bundle, select a different account,
or silently disable Google. No server configuration was changed by this patch.

## Health and limitations — N13

The managed health command now requires recent polling and a second same-process
marker from the application event loop. Every 30 seconds that monitor commits a
single bounded database row, inspects queues and checks `miniapp_status` when the
Mini App is enabled. A missing DB is not created by the probe. Marker content is
only booleans, process ID and monotonic time; no dialogue IDs, text or credentials.

Business queues must make progress within five minutes after their configured
reply deadline; an intentional owner/burst wait is honoured. Owner tasks must
complete within their provider/delivery limits plus a 60-second grace. An active
summary without a live task is unhealthy. This does not validate every optional
worker or the factual quality of generated answers. A frozen event loop or failed
monitor ages out rather than writing a healthy marker.

Check the independently exposed HTTPS shell from outside the container:

```
python scripts/check_https.py --url https://YOUR_APPROVED_HOST/miniapp/
```

It verifies TLS, a direct HTTP 200 HTML response and the Mini App shell. It sends
no cookies or authentication data and does not prove authenticated API operation.
Caddy was not probed against the user's server during these offline changes.
Docker marks unhealthy containers; its ordinary restart policy does not restart
a live unhealthy process. An operator should inspect the component fault first.

## Reports — N19

`scripts/ci_log_summary.py` preserves plain unittest `OK`, skipped-test summaries
and failures without matching arbitrary occurrences inside a test name. The
external review evidence collector now uses it and records GHCR download proof
only when its commit and image ID match the exact inspected release. Unit-test
fixture publication messages cannot serve as release provenance. Historical
packages and old acceptance claims are not rewritten into new successes.

Local focused verification: 95 tests passed covering these changes and existing
Google/owner/container-export controls. Final totals, platform skips, actual image
scanner findings, stored image digest and deployment state must come from the
final immutable CI run and deployment procedure, not this focused result.
