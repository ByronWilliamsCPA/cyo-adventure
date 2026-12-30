---
title: "Known Vulnerabilities"
schema_type: common
status: published
owner: core-maintainer
purpose: "Tracks CVEs and advisories that cannot be immediately remediated."
tags:
  - security
  - dependencies
  - compliance
---

This document tracks CVEs and security advisories that have been identified but cannot
be immediately remediated.

## Release Gate Policy

Two independent gates govern a release. Either one, on its own, is enough to hold it.

1. **Severity gate, recorded per entry in `Blocking Release`.** This field records one
   thing and one thing only: whether the vulnerability's own severity and reachability
   are judged severe enough to hold a release. `No` means "assessed as not
   release-blocking on the evidence gathered on the Discovered date, or on the date of
   the most recent reassessment." It is a dated verdict with an expiry, not a standing
   exemption.
2. **Process gate, derived per entry from `Reassessment Due`.** Every entry must be
   reassessed within 90 days. Once an entry passes its `Reassessment Due` date it blocks
   releases per the OpenSSF release gate policy, whatever its `Blocking Release` value
   says, because that value has expired and no longer rests on verified evidence.

**Ruling (2026-07-29).** Where the two gates appear to conflict, the process gate
governs. An overdue entry closes the release gate even when it reads
`Blocking Release | No`. The opposite reading, that `Blocking Release | No` exempts an
entry from the deadline, is rejected: it would let any entry opt out of reassessment
permanently and would drain the 90-day rule of any force. This resolves the
contradiction between the former preamble and the two entries that sat overdue and
non-blocking from 2026-07-20 to 2026-07-29.

**Where the dates live (2026-08-17).** Two files carry a date for each acceptance and they
must agree. `.trivyignore.yaml` carries `expired_at`, which is the *operative* date: Trivy stops
honouring a suppression once it passes, so the finding returns to the gate on its own rather than
waiting for anyone to notice. The `Reassessment Due` field in each entry below carries the same
date alongside the assessment that justifies it. `scripts/check_known_vulnerabilities.py` fails the
build if the two ever disagree, because a document describing a suppression that is not the one in
force is worse than no document. The 90-day maximum is shared with the org-wide
`ignore-expiry-horizon-days` default in the reusable container-security workflow, and this
repository pins it explicitly rather than inheriting it.

Python package acceptances live in two other files: `osv-scanner.toml`, where `ignoreUntil` ends
the exception, and `[tool.pip-audit]` in `pyproject.toml`, which has no expiry. The script does not
read either file, so keep `ignoreUntil` equal to `Reassessment Due` by hand.

**Reopening the gate.** Reassess the entry: re-verify fix status, reachability, and
severity against current sources; record what was checked, on what date, and what
evidence would change the verdict; then set a new `Reassessment Due` date within 90 days
of that check. Bumping the date without new evidence is not a reassessment and does not
reopen the gate.

To add new entries, see the [known-vulnerabilities template](https://github.com/ByronWilliamsCPA/cyo-adventure/blob/main/.github/known-vulnerabilities-template.md)
in the `.github/` directory.

## Active Entries

## CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9) | pillow | Medium

| Field | Value |
|-------|-------|
| **CVE ID** | CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9) |
| **Package** | pillow |
| **Affected Version** | 13.0.0, as locked in `uv.lock` (the advisory covers every release up to 13.0.0) |
| **Fixed Version** | None released. The fix is merged upstream (python-pillow/Pillow#10641) and 13.0.0 is still the newest release |
| **Severity** | Medium |
| **CVSS Score** | 5.7 (CVSS 4.0) |
| **Discovered** | 2026-12-30 |
| **Last Reassessed** | 2026-12-30 |
| **Reassessment Due** | 2027-02-28 |
| **Blocking Release** | No |

### Description

`PIL.ImageMath` crashes the Python process when a division or modulo has the
smallest 32-bit integer on the left and -1 on the right. An attacker can supply
that value through a crafted TIFF, but only an application that runs such an
`ImageMath` expression is affected. The effect is a crash; the advisory
reports no data exposure.

### Impact on This Project

Pillow is a production dependency, but the vulnerable module is not used.
Checked on 2026-12-30:

1. **The application never uses `ImageMath`.** Pillow is imported in one source
   file, `src/cyo_adventure/covers/optimize.py`, which opens a cover image,
   converts it to RGB, resizes it and saves it as WebP.
2. **No installed package uses it either.** A search of the full development
   environment found `ImageMath` only in Pillow's own `ImageMath.py`.

### Remediation Plan

- [ ] When a Pillow release newer than 13.0.0 ships with the fix, upgrade and
  delete this entry, the `osv-scanner.toml` block and the ID in
  `[tool.pip-audit]`.
- [ ] Reassess by 2027-02-28: check for a release, and confirm that `ImageMath`
  is still unused.

### Why Not Fixed Yet

There is no release to upgrade to. Building Pillow from an unreleased commit
would replace a signed wheel with a local build of an image-parsing library, a
larger risk than a crash in a module this project does not call.

### References

- [GHSA-rr9w-vmjp-9cg9](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9)
- [Pillow pull request 10641 (the fix)](https://github.com/python-pillow/Pillow/pull/10641)

---

## GHSA-g75f-g53v-794x | bleach | Medium

| Field | Value |
|-------|-------|
| **CVE ID** | None assigned; tracked as GHSA-g75f-g53v-794x |
| **Package** | bleach |
| **Affected Version** | 6.4.0, as locked in `uv.lock` (the advisory covers 6.3.0 to 6.4.0) |
| **Fixed Version** | None released; 6.4.0 is the newest release |
| **Severity** | Medium |
| **CVSS Score** | 4.3 (CVSS 3.1) |
| **Discovered** | 2026-12-30 |
| **Last Reassessed** | 2026-12-30 |
| **Reassessment Due** | 2027-02-28 |
| **Blocking Release** | No |

### Description

`bleach.linkify()` called with `parse_email=True` uses a regular expression that
takes very long on crafted text, so an attacker who controls that text can tie up
a CPU. `bleach.clean()` is not affected.

### Impact on This Project

Not reachable, and not in production. Checked on 2026-12-30:

1. **It is not in the production image.** bleach arrives only through the `dev`
   extra (`jupyter`, through `nbconvert`). The Dockerfile installs with
   `uv sync --frozen --no-dev --extra api`, which does not include it.
2. **The affected function is not called.** Nothing in `src/`, `scripts/` or
   `tests/` imports bleach, and `nbconvert` uses only `bleach.clean()`.

### Remediation Plan

- [ ] When a fixed bleach release ships, upgrade and delete this entry, the
  `osv-scanner.toml` block and the ID in `[tool.pip-audit]`.
- [ ] Reassess by 2027-02-28: check for a release. If there is still none,
  consider removing `jupyter` from the `dev` extra, which removes bleach.

### Why Not Fixed Yet

There is no release to upgrade to. Downgrading below 6.3.0 would avoid this
advisory but hold a sanitizer at an old version for a function nobody calls.

### References

- [GHSA-g75f-g53v-794x](https://github.com/advisories/GHSA-g75f-g53v-794x)

---

## CVE-2026-76642, CVE-2026-78408, CVE-2026-78409, CVE-2026-78410 | libuuid1 | High

| Field | Value |
|-------|-------|
| **CVE ID** | CVE-2026-76642, CVE-2026-78408, CVE-2026-78409, CVE-2026-78410 |
| **Package** | libuuid1 (Debian binary package from the `util-linux` source package) |
| **Affected Version** | 2.41.5-0+deb13u1+dhi3, as shipped by the pinned base image (digest `sha256:d3f085aa`, Debian 13.7) |
| **Fixed Version** | No fix on the trixie track. Debian tags all four `<no-dsa>` (Minor issue); fixed only in forky and sid (2.42.4-1) |
| **Severity** | High (per Trivy/Aqua feed) |
| **CVSS Score** | Not carried in the Trivy/Aqua feed as of 2026-10-31 |
| **Discovered** | 2026-10-31 |
| **Last Reassessed** | 2026-10-31 |
| **Reassessment Due** | 2027-01-29 |
| **Blocking Release** | No |

### Description

Four util-linux defects in the mount and namespace tooling: a failed external
mount helper still runs privileged `X-mount` post-hooks (CVE-2026-76642);
`nsenter --join-cgroup` leaks a root-opened `cgroup.procs` descriptor across
credential changes (CVE-2026-78408); `X-mount.subdir` detached-tree resolution
follows intermediate symlinks (CVE-2026-78409); and restricted bind mounts do
not pin their source before the privileged mount (CVE-2026-78410). Every one
needs `mount`, `nsenter`, or libmount acting on an attacker-influenced path.

Trivy reports them against `libuuid1` because Debian tracks vulnerabilities by
source package, and `libuuid1` is built from `util-linux`. They first appeared
on `main` in the full-scope scan that followed the 2026-10-31 base-image refresh
(#853, [run 41172257642](https://github.com/ByronWilliamsCPA/cyo-adventure/actions/runs/41172257642)).

### Impact on This Project

Not reachable from this image. Checked on 2026-10-31, not inferred:

1. **The vulnerable code is not in the image.** `libuuid1` is the only
   `util-linux` binary package among the image's 41 packages (read from the
   package database in the layers of `sha256:d3f085aa`). There is no `mount`,
   `nsenter`, `libmount1` or `util-linux` package, so the code paths these four
   CVEs describe do not exist here. `libuuid1` itself provides UUID generation
   only.
2. **Nothing could invoke them anyway.** The application never shells out:
   nothing under `src/` imports `subprocess` or calls `os.system`, and the
   runtime image ships no shell. The container runs a single uvicorn process as
   `USER 1000:1000`.

### Remediation Plan

- [ ] Let a trixie-track `util-linux` at 2.42.4 or later flow in through a
  base-image digest refresh, then delete these four entries.
- [ ] Reassess by 2027-01-29: confirm `libuuid1` is still the only `util-linux`
  package in the image and re-read the Debian tracker for a trixie fix.

### Why Not Fixed Yet

Debian has triaged all four as `[trixie] - util-linux <no-dsa> (Minor issue)`,
so no trixie security update is planned; the fixes ship only in forky and sid
(2.42.4-1). The package comes from the hardened base image, which ships no shell
and no package manager, so there is no project-side upgrade path.

### References

- Debian security tracker: [CVE-2026-76642](https://security-tracker.debian.org/tracker/CVE-2026-76642),
  [CVE-2026-78408](https://security-tracker.debian.org/tracker/CVE-2026-78408),
  [CVE-2026-78409](https://security-tracker.debian.org/tracker/CVE-2026-78409),
  [CVE-2026-78410](https://security-tracker.debian.org/tracker/CVE-2026-78410)
- [Debian security tracker: util-linux](https://security-tracker.debian.org/tracker/source-package/util-linux)

---

## CVE-2026-113351, CVE-2026-115506, CVE-2026-117610, CVE-2026-118370 | libexpat1 | High

| Field | Value |
|-------|-------|
| **CVE ID** | CVE-2026-113351, CVE-2026-115506, CVE-2026-117610, CVE-2026-118370 |
| **Package** | libexpat1 (Debian binary package from the `expat` source package) |
| **Affected Version** | 2.9.0-1~deb13u1+dhi0, as shipped by the pinned base image (digest `sha256:d3f085aa`, Debian 13.7) |
| **Fixed Version** | No fix on the trixie track (trixie and trixie-security both `vulnerable` at 2.9.0-1~deb13u1); fixed only in sid (2.10.0-1). Debian tags CVE-2026-113351 and CVE-2026-115506 `<no-dsa>` (Minor issue); the other two are not yet triaged for trixie |
| **Severity** | High (per Trivy/Aqua feed) |
| **CVSS Score** | Not carried in the Trivy/Aqua feed as of 2026-11-07 |
| **Discovered** | 2026-11-04 |
| **Last Reassessed** | 2026-11-07 |
| **Reassessment Due** | 2027-02-05 |
| **Blocking Release** | No |

### Description

Four defects in libexpat through 2.9.0: unbounded memory tracking across
`XML_ParserReset` (CVE-2026-113351, denial of service); billion-laughs entity
amplification detected too late in `accountingDiffTolerated()` (CVE-2026-115506,
denial of service); a NULL dereference in `externalEntityInitProcessor2()` on an
empty non-final first chunk of an external-entity subparser (CVE-2026-117610,
crash); and a signed integer overflow in `storeAtts()` reached by a
multi-gigabyte start tag carrying more than 2^30 attributes (CVE-2026-118370,
crash or heap corruption). All four entered the feed between the 2026-11-01 and
2026-11-04 scans of `main`.

### Impact on This Project

**Reachable, narrowly, through one trusted endpoint.** Checked on 2026-11-07:

1. **There is a runtime XML parser.** `boto3` is a runtime dependency
   (`--extra api`), used by `covers/storage.py` for Cloudflare R2. R2 speaks the
   S3 protocol, and botocore 1.43.56 parses its XML responses with
   `xml.etree.ElementTree.XMLParser` (`botocore/parsers.py`,
   `_parse_xml_string_to_dom`), which is Expat. **This corrects the earlier
   claim, made for CVE-2026-66046 on 2026-10-02, that nothing at runtime parses
   XML.** That claim checked `src/` and the XML libraries in `uv.lock` but
   missed stdlib XML used inside a runtime dependency.
2. **Who controls that input.** Only Cloudflare R2's responses to requests this
   service makes, over TLS to the account's R2 endpoint. No request a user,
   guardian or child sends reaches an XML parser. An attacker would have to
   control Cloudflare's responses or defeat TLS.
3. **Per CVE, through ElementTree:** CVE-2026-113351 needs `XML_ParserReset`,
   which `pyexpat` does not call; CVE-2026-117610 needs an external-entity
   subparser, which ElementTree never creates. Neither is reachable through this
   path. CVE-2026-118370 needs a multi-gigabyte response with more than 2^30
   attributes on one tag. CVE-2026-115506 needs a crafted entity-amplification
   document. Both of those would have to come from R2 itself.
4. **No other runtime XML.** Scanning the 68 packages in the `--extra api`
   runtime set for XML parser imports finds only `networkx` (GEXF/GraphML
   readers, which the application does not call) and Pillow's XMP reader, which
   requires `defusedxml` and refuses to run without it; `defusedxml` is not in
   the runtime set.

**Decision (owner, 2026-11-07):** accept with the R2 path documented. The
suppression is scoped to `libexpat1` by PURL.

### Remediation Plan

- [ ] Let a trixie-track `expat` at 2.10.0 or later flow in through a base-image
  digest refresh, then delete these four entries.
- [ ] Reassess by 2027-02-05: re-read the Debian tracker, and re-check that no
  runtime path other than botocore's R2 responses feeds Expat.

### Why Not Fixed Yet

Debian has shipped no fix for trixie; the fixes are in sid only. The package
comes from the hardened base image, which ships no shell and no package manager,
so there is no project-side upgrade path. Replacing botocore's parser is not a
proportionate alternative for input that only Cloudflare controls.

### References

- Debian security tracker: [CVE-2026-113351](https://security-tracker.debian.org/tracker/CVE-2026-113351),
  [CVE-2026-115506](https://security-tracker.debian.org/tracker/CVE-2026-115506),
  [CVE-2026-117610](https://security-tracker.debian.org/tracker/CVE-2026-117610),
  [CVE-2026-118370](https://security-tracker.debian.org/tracker/CVE-2026-118370)
- First reported by the scheduled Container Security scan of `main` on 2026-11-04

---

## CVE-2026-119373, CVE-2026-119374, CVE-2026-119379 | libsqlite3-0 | High

| Field | Value |
|-------|-------|
| **CVE ID** | CVE-2026-119373, CVE-2026-119374, CVE-2026-119379 |
| **Package** | libsqlite3-0 (Debian binary package from the `sqlite3` source package) |
| **Affected Version** | 3.46.1-7+deb13u2+dhi1, as shipped by the pinned base image (digest `sha256:d3f085aa`, Debian 13.7) |
| **Fixed Version** | No fix on the trixie track. Debian tags all three `<no-dsa>` (Minor issue); fixed only in sid (3.54.1-2) |
| **Severity** | High (per Trivy/Aqua feed) |
| **CVSS Score** | Not carried in the Trivy/Aqua feed as of 2026-11-07 |
| **Discovered** | 2026-11-04 |
| **Last Reassessed** | 2026-11-07 |
| **Reassessment Due** | 2027-02-05 |
| **Blocking Release** | No |

### Description

Heap overflows in SQLite before 3.54.0: two in the FTS5 full-text extension
(`fts5MergeRowidLists()` with `detail=none` prefix doclists, CVE-2026-119373;
`fts5DoSecureDelete()` with crafted footer key offsets, CVE-2026-119374) and one
in the session extension's `sqlite3changeset_apply()` with crafted changesets
(CVE-2026-119379). All need SQLite to open an attacker-supplied database or apply
an attacker-supplied changeset.

### Impact on This Project

Not reachable. Checked on 2026-11-07: nothing under `src/` imports `sqlite3`,
and none of the 68 packages in the `--extra api` runtime set imports it either
(scanned for `import sqlite3` / `from sqlite3`). Persistence is PostgreSQL over
`asyncpg`. CPython's `_sqlite3` module links this library but is never loaded,
so no database or changeset is ever handed to it.

### Remediation Plan

- [ ] Let a trixie-track `sqlite3` at 3.54.0 or later flow in through a
  base-image digest refresh, then delete these three entries.
- [ ] Reassess by 2027-02-05: re-read the Debian tracker and repeat the runtime
  `sqlite3` import scan.

### Why Not Fixed Yet

Debian has triaged all three as `<no-dsa>` (Minor issue) on trixie, so no
security update is planned; the fixes ship in sid only. The package comes from
the hardened base image, which has no package manager.

### References

- Debian security tracker: [CVE-2026-119373](https://security-tracker.debian.org/tracker/CVE-2026-119373),
  [CVE-2026-119374](https://security-tracker.debian.org/tracker/CVE-2026-119374),
  [CVE-2026-119379](https://security-tracker.debian.org/tracker/CVE-2026-119379)

---

## CVE-2025-69720 | ncurses (libncursesw6, libtinfo6, ncurses-base, ncurses-bin) | High

| Field | Value |
|-------|-------|
| **CVE ID** | CVE-2025-69720 |
| **Package** | ncurses family (Debian binary packages from the `ncurses` source package) |
| **Affected Version** | 6.5+20250216-2+dhi4 (all four binary packages), as shipped by the pinned base image (digest `sha256:d3f085aa`, Debian 13.7) |
| **Fixed Version** | No fix on the trixie track. Debian tags it `<no-dsa>` (Minor issue); fixed only in forky and sid (6.6+20260608-2) |
| **Severity** | High (per Trivy/Aqua feed) |
| **CVSS Score** | Not carried in the advisory records consulted |
| **Discovered** | 2026-08-10 |
| **Last Reassessed** | 2026-10-31 |
| **Reassessment Due** | 2027-01-29 |
| **Blocking Release** | No |

### Description

A stack-based buffer overflow in `analyze_string` in `progs/infocmp.c`: the
`infocmp` command-line tool in ncurses before 6.5-20251213 overflows when it
compares or prints a crafted terminal description. Exploitation requires running
`infocmp` against attacker-controlled terminfo data. (Corrected 2026-10-31: this
entry previously described a generic ncurses library overflow reachable from any
ncurses-linked program. The Debian tracker's description scopes it to the
`infocmp` tool, and Debian's bullseye note calls it a "Crash in CLI tool".)

### Impact on This Project

The application never shells out. `grep -rn "subprocess\|os.system" src/`
returns nothing across the whole package, so no runtime code path can invoke
another program at all, let alone one of these. The container runs a single
uvicorn process as `USER 1000:1000`.

Nothing in the image links or calls ncurses at runtime. There is no terminal
user interface: `grep -rn "import curses" src/` returns nothing, and the DHI
hardened runtime image ships **no shell at all**, which is both why the
Dockerfile uses a numeric `USER 1000:1000` and why the compose files must
override the command rather than relying on shell expansion. The container's
only process is uvicorn serving HTTP, with no controlling terminal and no
attacker-influenced `TERM` or `TERMINFO`.

### Remediation Plan

- [ ] Monitor the Debian security tracker for a fixed `ncurses` on the trixie
  track; on arrival, let it flow in via a base-image digest refresh and delete
  the entry.
- [ ] Reassess by 2027-01-29: confirm nothing in the image can execute
  `/usr/bin/infocmp`, and re-read the Debian tracker for a trixie fix.

### Reassessment 2026-10-31

Due 2026-11-08; reassessed against current sources rather than renewed on the old
evidence. Each item below was checked on 2026-10-31.

1. **Fix status, from the Debian security tracker.** `ncurses` on trixie is still
   `vulnerable` at 6.5+20250216-2, now triaged `[trixie] - ncurses <no-dsa>
   (Minor issue)`, so no trixie security update is planned. The fix is in forky
   and sid (6.6+20260608-2) only.
2. **What the pinned image ships.** Read from the package database in the layers
   of the digest on `main` (`sha256:d3f085aa`, Debian 13.7, #853):
   `libncursesw6`, `libtinfo6`, `ncurses-base` and `ncurses-bin`, all at
   `6.5+20250216-2+dhi4`. **The vulnerable tool is present:** `ncurses-bin`'s
   file list includes `/usr/bin/infocmp` (alongside `tic`, `tput`, `toe` and
   friends). The previous text implied nothing ncurses-related was executable; that
   was imprecise, and the verdict now rests on the binary being unreachable rather
   than absent.
3. **Reachability.** Still none. Running `infocmp` needs something to execute
   it: nothing under `src/` imports `subprocess` or calls `os.system`, the runtime
   image ships no shell, and the container's only process is uvicorn as
   `USER 1000:1000` with no controlling terminal and no attacker-influenced
   `TERM` or `TERMINFO`.

**Verdict:** `Blocking Release | No` stands. **Evidence that would change it:** any
runtime path that spawns a subprocess, a shell added to the base image, or a
trixie-track `ncurses` fix (at which point a digest refresh, not a renewal, is the
action). A base image that dropped `ncurses-bin` would also retire this entry.

### Why Not Fixed Yet

Debian records no fixed version on the trixie track for this CVE, which is
recorded `affected`, not `fix_deferred`, so Debian has neither shipped a fix nor
ruled one out. The package is provided by the
hardened base image (`ghcr.io/byronwilliamscpa/dhi-python:3.14-debian13`), not
by this project's dependency set, and the DHI runtime image ships no shell and
no package manager, so it cannot upgrade itself even once a fix exists upstream.

**Provenance of this assessment (updated 2026-09-03).** Fix status was
originally read from Trivy's own Debian advisory records, which is the same data
source the Container Security workflow scans against and therefore not
independent corroboration; the entry recorded that gap honestly and left a
Debian-tracker check outstanding, because that host was unreachable from this
project's cloud sessions (issue #711, item 1).

**That check has now been done.** `security-tracker.debian.org` is reachable
again, and the CVE was fetched on 2026-09-03: `ncurses` is `6.5+20250216-2` and
**vulnerable on the trixie track**, with no fixed version. The Trivy reading was
correct. Trivy 0.70.0 reports the finding four times over, once for each of
`libncursesw6`, `libtinfo6`, `ncurses-base` and `ncurses-bin`, all at
`6.5+20250216-2+dhi4`; the single suppression covers all four because it matches
on CVE id rather than binary package. The outstanding corroboration item is
discharged for this entry.

### References

- [Debian security tracker: ncurses](https://security-tracker.debian.org/tracker/source-package/ncurses)
- Suppressed without documentation in commit `d1907a8`; documented 2026-08-17

## Resolved Entries

| CVE              | Package        | Resolved Date | Resolution                                             |
|------------------|----------------|---------------|--------------------------------------------------------|
| PYSEC-2022-42969 | py             | 2026-07-29    | Withdrawn upstream as disputed. See detail below.      |
| PYSEC-2026-89    | markdown       | 2026-07-29    | Not affected; 3.10.2 carries the 3.8.1 fix. See below. |
| CVE-2026-53399   | linux-libc-dev | 2026-07-30    | Fixed by base 6.12.96-1+dhi0.                          |
| CVE-2026-64600   | linux-libc-dev | 2026-07-30    | Fixed by base 6.12.96-1+dhi0.                          |
| CVE-2026-64530   | linux-libc-dev | 2026-08-02    | Fixed by base 6.12.100-1+dhi0 (DSA-6405-1).            |
| CVE-2026-64531   | linux-libc-dev | 2026-08-02    | Fixed by base 6.12.100-1+dhi0 (DSA-6405-1).            |
| CVE-2025-59375   | libexpat1      | 2026-09-03    | Fixed by base expat 2.8.2-1~deb13u1+dhi0 (DSA-6404-1). |
| CVE-2026-25210   | libexpat1      | 2026-09-03    | Fixed by base expat 2.8.2-1~deb13u1+dhi0 (DSA-6404-1). |
| CVE-2026-45186   | libexpat1      | 2026-09-03    | Fixed by base expat 2.8.2-1~deb13u1+dhi0 (DSA-6404-1). |
| CVE-2026-56131   | libexpat1      | 2026-09-03    | Fixed by base expat 2.8.2-1~deb13u1+dhi0 (DSA-6404-1). |
| CVE-2026-56407   | libexpat1      | 2026-09-03    | Fixed by base expat 2.8.2-1~deb13u1+dhi0 (DSA-6404-1). |
| CVE-2026-56408   | libexpat1      | 2026-09-03    | Fixed by base expat 2.8.2-1~deb13u1+dhi0 (DSA-6404-1). |
| CVE-2026-40467   | gawk           | 2026-09-03    | Not applicable: `gawk` is not in the image.            |
| CVE-2026-40468   | gawk           | 2026-09-03    | Not applicable: `gawk` is not in the image.            |
| CVE-2026-40469   | gawk           | 2026-09-03    | Not applicable: `gawk` is not in the image.            |
| CVE-2026-40553   | gawk           | 2026-09-03    | Not applicable: `gawk` is not in the image.            |
| CVE-2026-8376    | perl-base      | 2026-09-03    | Not applicable: `perl-base` is not in the image.       |
| CVE-2026-42496   | perl-base      | 2026-09-03    | Not applicable: `perl-base` is not in the image.       |
| CVE-2026-42497   | perl-base      | 2026-09-03    | Not applicable: `perl-base` is not in the image.       |
| CVE-2026-48962   | perl-base      | 2026-09-03    | Not applicable: `perl-base` is not in the image.       |
| CVE-2026-9538    | perl-base      | 2026-09-03    | Not applicable: `perl-base` is not in the image.       |
| CVE-2026-53615   | libuuid1       | 2026-09-03    | Fixed by base util-linux 2.41.5-0+deb13u1+dhi2 (#798). |
| 61 kernel CVEs   | linux-libc-dev | 2026-10-02    | Not applicable: package absent from base. See below.   |
| CVE-2026-66046   | libexpat1      | 2026-10-31    | Fixed by base expat 2.9.0-1~deb13u1+dhi0 (DSA-6566-1). |
| CVE-2026-11822   | libsqlite3-0   | 2026-10-31    | Fixed in trixie sqlite3 3.46.1-7+deb13u2, which base ships. |
| CVE-2026-11824   | libsqlite3-0   | 2026-10-31    | Fixed in trixie sqlite3 3.46.1-7+deb13u2, which base ships. |

The four `linux-libc-dev` rows were all cleared by a base-image digest refresh rather than
by a suppression. They are the precedent for the `not input.FixedVersion` guard in
`.trivy/ignore-policy.rego`: each carried a Debian fixed version, so each stayed visible to the
scan until the base moved. The package-scoped acceptance (itself retired on 2026-10-02, detail
below) deliberately did not cover that case. Their original per-CVE entries were consolidated on
2026-08-16 and remain in git history.

Aliases: PYSEC-2022-42969 is CVE-2022-42969 and GHSA-w596-4wvx-j9j6 (duplicate OSV record
PYSEC-2022-43183); PYSEC-2026-89 is CVE-2025-69534 and GHSA-5wmx-573v-2qwq.

### Resolution detail: CVE-2026-11822 and CVE-2026-11824 (`libsqlite3-0`, 2026-10-31)

Both were accepted on 2026-08-10 while Debian recorded the trixie track `affected`, and were due
for reassessment on 2026-11-08. At that reassessment, on 2026-10-31, the Debian security tracker
lists trixie as **fixed in `sqlite3 3.46.1-7+deb13u2`** for both (the FTS5 out-of-bounds read and
heap overflow from SQLite before 3.53.2). The pinned base image (`sha256:d3f085aa`, Debian 13.7)
ships `libsqlite3-0 3.46.1-7+deb13u2+dhi1`, read from the image's package database, which is that
fixed build. Both `.trivyignore.yaml` suppressions are deleted rather than renewed, so the scan
again vouches for the package directly. Reachability was never the basis for keeping them once a
fix shipped; it was also nil (no `sqlite3` import in `src/`).

### Resolution detail: CVE-2026-66046 and the 2026-10-31 base-image refresh

CVE-2026-66046 (Expat through 2.8.3, denial of service) was accepted on 2026-09-02 and
re-accepted on 2026-10-02 while Debian had triaged it `<no-dsa>` on trixie. Debian has since
shipped the fix on trixie-security in `expat 2.9.0-1~deb13u1` (DSA-6566-1), and the 2026-10-31
digest refresh (#853, `sha256:d3f085aa`, Debian 13.7) carries it: the image's package database
records `libexpat1 2.9.0-1~deb13u1+dhi0`. The `.trivyignore.yaml` suppression is deleted rather
than renewed, so the scan, not this document, now vouches for the package.

The same refresh moved OpenSSL to `3.5.7-1~deb13u3+dhi0`, clearing CVE-2026-75804 and
CVE-2026-84782 (DSA-6531-1). Those two were fixable from 2026-09-29 and were never suppressed;
they kept the Container Security scan red until the mirror published a rebuilt image. They are
recorded here, not as entries, because no acceptance was ever written for them.

### Resolution detail: `linux-libc-dev` package-scoped acceptance (2026-10-02)

The package-scoped acceptance for `linux-libc-dev` kernel UAPI headers, consolidated on
2026-08-16 from eight per-CVE entries, is retired because its own removal condition is met:
**the package no longer ships in the runtime base image.** The entry was overdue (due
2026-09-17) when this was found, so the reassessment it asked for was carried out first:

1. **Is the package still present?** No. Read on 2026-10-02 from the package database in the
   layers of the digest on `main` (`ghcr.io/byronwilliamscpa/dhi-python:3.14-debian13@sha256:86330353`,
   Debian 13.7, set by #846 on 2026-10-01): 41 packages, none of them `linux-libc-dev` and no
   `-dev` package at all. The previous digest (`sha256:5bbd41ae`) carried
   `linux-libc-dev 6.12.101-1+dhi0`, so the drop happened in the 2026-09-23 upstream build.
   That is the outcome the entry's remediation plan asked Docker for.
2. **Does the policy still match only what it should?** Moot: with no `linux-libc-dev` in the
   image, the rule has nothing to match. `.trivy/ignore-policy.rego`, its `ignore-policy`
   line in `trivy.yaml`, and `tests/unit/test_trivy_ignore_policy.py` were removed together.
   `scripts/check_known_vulnerabilities.py` already treats an absent policy file as "nothing to
   cross-check", so it needs no change.
3. **Has an accepted CVE acquired a fix while hidden?** Moot for the same reason, and confirmed
   independently: the 2026-10-02 Container Security run
   ([run 36959054734](https://github.com/ByronWilliamsCPA/cyo-adventure/actions/runs/36959054734))
   reports no `linux-libc-dev` finding of any kind.

**If it comes back.** A future base image that reintroduces `linux-libc-dev` will surface its
findings with no suppression in place on full-scope scans (push, schedule and manual runs; read
their workflow logs, since GitHub Advanced Security is not active on this repo and the SARIF
upload does not reach the Security tab). Pull-request and merge-queue scans will not show its unfixed
findings, because `container-security.yml` sets `ignore-unfixed` for those two events; only a
`linux-libc-dev` CVE with a fixed version gates a merge. Restore the policy from git history
(`git log --diff-filter=D -- .trivy/ignore-policy.rego`) only after a fresh assessment, with a
new expiry, rather than re-adding it by reflex.

CVEs absorbed by the acceptance while it was active, kept for the audit trail:

| CVE-2013-7445 | CVE-2019-19449 | CVE-2019-19814 | CVE-2021-3847 | CVE-2021-3864 | CVE-2024-21803 |
| CVE-2024-58015 | CVE-2025-22104 | CVE-2025-38137 | CVE-2025-38187 | CVE-2025-38204 | CVE-2025-38206 |
| CVE-2025-38421 | CVE-2025-38636 | CVE-2025-39859 | CVE-2025-39862 | CVE-2025-39958 | CVE-2025-68174 |
| CVE-2025-68735 | CVE-2026-23102 | CVE-2026-23208 | CVE-2026-23327 | CVE-2026-31493 | CVE-2026-31536 |
| CVE-2026-31568 | CVE-2026-43185 | CVE-2026-43198 | CVE-2026-43263 | CVE-2026-46130 | CVE-2026-46181 |
| CVE-2026-46279 | CVE-2026-52991 | CVE-2026-53000 | CVE-2026-53010 | CVE-2026-53089 | CVE-2026-53091 |
| CVE-2026-53109 | CVE-2026-53118 | CVE-2026-53277 | CVE-2026-53330 | CVE-2026-63879 | CVE-2026-63970 |
| CVE-2026-64017 | CVE-2026-64283 | CVE-2026-64287 | CVE-2026-64364 | CVE-2026-64375 | CVE-2026-64434 |
| CVE-2026-64534 | CVE-2026-64552 | CVE-2026-64558 | CVE-2026-64561 | CVE-2026-68159 | CVE-2026-68166 |
| CVE-2026-68198 | CVE-2026-68264 | CVE-2026-68291 | CVE-2026-68337 | CVE-2026-68409 | CVE-2026-68426 |
| CVE-2026-68480 |  |  |  |  |  |

### Resolution detail: the six Expat CVEs, `gawk` and `perl-base` (2026-09-03)

Fifteen of the twenty per-CVE suppressions in `.trivyignore.yaml` were retired in one
pass on 2026-09-03. None of those fifteen needed a base-image change to retire: **every
one was already dead against the digest this project had pinned since 2026-08-22**.
(A sixteenth, `CVE-2026-53615` on `libuuid1`, was retired in the same pass for the
opposite reason: it was the one entry here that ever carried an upstream fix, and the
digest refresh in PR #798 is what delivered it. Its detail is below.) They were
suppressing findings that no longer existed, which is the failure mode a suppression file
is least able to report on itself, because a suppressed finding and an absent finding look
identical from the outside. The check that separates them has to be run deliberately, and
until 2026-09-03 it could not be: `security-tracker.debian.org` was unreachable from this
project's cloud sessions (issue #711, item 1), and it is reachable again.

**The six Expat CVEs were fixed by a base-image bump nobody noticed.** Debian fixed all
six in `expat 2.8.2-1~deb13u1` on the trixie-security track under DSA-6404-1, and the
pinned base image has shipped `2.8.2-1~deb13u1+dhi0` since before the current pin. The
entry meanwhile still recorded the affected version as `2.7.1-2+dhi5`, the version
observed when the entry was opened on 2026-07-19. The base moved, the document did not,
and the suppressions outlived their subject by weeks.

Verified three ways rather than inferred from the entry's own text:

- **Debian tracker, per CVE.** Each of the six fetched individually on 2026-09-03; all
  six give the trixie fixed version as `2.8.2-1~deb13u1`, DSA-6404-1, with
  trixie-security now at `2.8.3-1~deb13u1`.
- **The image itself.** The GHCR manifest and layers for the pinned digest
  `sha256:5bbd41ae` were fetched and unpacked; `var/lib/dpkg/status.d/libexpat1` reads
  `2.8.2-1~deb13u1+dhi0`.
- **A scan.** Trivy 0.70.0 over that filesystem reports none of the six.

**`gawk` and `perl-base` are not in the image at all.** Nine suppressions (four gawk, five
perl-base) name packages the runtime image does not contain. The DHI hardened base ships
50 packages, enumerated from `var/lib/dpkg/status.d/` across all five of its layers, and
neither package is among them; the runtime stage adds only `/app/.venv` and the repository
source on top, neither of which can introduce a Debian package. Trivy over the same
filesystem reports zero findings for both.

This one is worth reading twice, because the accepted reasoning was not merely stale, it
was never checked. The `perl-base` suppressions entered the tree undocumented in `d1907a8`
(PR #668, a frontend change) and were documented retrospectively on 2026-08-17 with a
careful non-reachability argument: the application never shells out, so it never invokes
perl. That argument is true and it is also beside the point, because there is no perl in
the image to invoke. The `.trivyignore.yaml` comment went further and asserted a positive
fact that is false: "the image ships gawk from the base layer". Nothing verified it. A
reachability argument is only as good as the premise that the vulnerable code is present,
and that premise is the cheapest one to check.

**What this changes about the process, not just the entries.** Every retired suppression
here was retired on evidence read out of the image, not out of a scan report. That
distinction is already written into this document for fix status ("queried directly rather
than inferred from scan absence, which suppression would have masked"); it applies just as
much to whether the package exists. The reason it took until now is that reading the image
was treated as harder than it is: the base image is anonymously pullable from GHCR, and
its package inventory is a `status.d` directory in one layer.

**Expat has not left the image, only these six CVEs have.** Trivy 0.70.0 reports
CVE-2026-66046 (High, no Debian fix) against `libexpat1` and `libexpat1-dev` on the pinned
digest and on the newer one alike, plus CVE-2025-66382, CVE-2026-76956 and CVE-2026-76957
at Medium. CVE-2026-66046 needs its own acceptance entry, and one is already written in
[PR #798](https://github.com/ByronWilliamsCPA/cyo-adventure/pull/798); it is deliberately
not duplicated here. **Merge order matters:** whichever of the two changes lands second
must keep PR #798's `CVE-2026-66046` block in `.trivyignore.yaml`, which this change's
deletion of the surrounding Expat section will otherwise conflict with.

Aliases and scope: these fifteen retirements remove entries and suppressions only. No
`.trivy/ignore-policy.rego` change is involved, and the four remaining suppressions
(`libsqlite3-0` ×2, `ncurses` ×1, `libuuid1` ×1) are unaffected.

### Resolution detail: PYSEC-2022-42969 (`py`)

Reassessed 2026-07-29 (overdue from 2026-07-20). The advisory was retracted by both
sources that carried it:

- **GHSA-w596-4wvx-j9j6 was withdrawn 2025-08-01**, with the stated ground that
  "evidence does not suggest that CVE-2022-42969 is a valid, reproducible
  vulnerability."
- **PYSEC-2022-42969 was withdrawn 2026-06-09**, as was its duplicate record
  PYSEC-2022-43183. Both post-date the 2026-05-21 assessment, which is why the entry
  was opened in good faith at the time.

Confirmed live-finding status rather than relying on the advisory metadata alone:

- An OSV version query for `py` 1.11.0 returns no live advisory.
- `uv run pip-audit` reports "No known vulnerabilities found."
- `osv-scanner scan source -L uv.lock` reports "No issues found." This is not a
  suppression artifact: `osv-scanner.toml` has no active `[[IgnoredVulns]]` entries, and
  neither this advisory nor any alias appears in `.trivyignore`.

Both scans are clean with `py` still pinned at 1.11.0, so the clean result reflects the
retraction, not a version change. The dependency itself is unchanged and still reachable
in the dev tree only: `py` 1.11.0 arrives via `interrogate` 1.7.0, which is still the
latest release (2024-04-07) and still declares `py` in its `requires_dist`. No newer
`interrogate` drops it, so no upgrade path exists, and with the advisory withdrawn none
is needed. Replacing `interrogate` was evaluated and rejected as unjustified: it is
wired into pre-commit at two scopes (`scripts/` at 85 percent, `src/` at 80 percent) and
swapping it would trade a working, pinned quality gate for churn against a
non-vulnerability.

**What would reopen this:** a re-publication of the advisory as non-disputed, or a new
advisory against `py` 1.11.0. The residual concern is maintenance, not security:
`interrogate` has had no release since April 2024 and pins an unmaintained transitive
dependency. That belongs in the debt register, not here.

### Resolution detail: PYSEC-2026-89 (`markdown`)

Reassessed 2026-07-29 (overdue from 2026-07-20). The prior entry recorded that the fix
landed in 3.8.1 but was not carried into the 3.9+ series. That is incorrect as of this
check, and the correction was verified at source rather than taken from advisory
metadata.

Advisory state, from two independent records:

- **GHSA-5wmx-573v-2qwq** (not withdrawn; modified 2026-06-06) gives the affected range
  as `introduced 0` to `fixed 3.8.1`, with no later re-introduction event.
- **PYSEC-2026-89** (not withdrawn; modified 2026-06-10) gives the range as
  `introduced 0` to `last_affected 3.8`, and enumerates 54 affected versions, none of
  them in the 3.9, 3.10, 3.11, or 3.12 series.

Both records were modified after the 2026-05-21 assessment, so an amended affected range
is the likely origin of the earlier reading.

Source-level verification, which is the decisive evidence here: the two guards
introduced in 3.8.1 are present verbatim in the installed 3.10.2
(`markdown/htmlparser.py`):

1. `parse_html_declaration` routes a `<![` prefix that is not `<![CDATA[` to
   `parse_bogus_comment`, with the upstream comment referencing issue 1534 and CPython
   `gh-77057` intact.
2. `parse_starttag` treats `</>` as literal data, paired with the
   `htmlparser.starttagopen` monkeypatch that lets `</>` reach it.

Confirmed by scanners as well: an OSV version query for `markdown` 3.10.2 returns no
advisory; `pip-audit` and `osv-scanner` are both clean with 3.10.2 still pinned. A
dynamic reproduction attempt was run against 3.8 and 3.10.2 on CPython 3.11.15 and did
not discriminate (both parsed the malformed inputs cleanly), which is consistent with the
crash depending on the CPython point release; it is recorded here as inconclusive and
carries no weight in this verdict. The source diff does.

Because 3.10.2 is not affected, the pin-to-3.8.2 option in the prior remediation plan is
moot and was not pursued; downgrading would move the tree onto an affected version.

**What would reopen this:** a new advisory naming a 3.9+ version, or removal of either
guard in a future release.

### Reachability findings common to both (verified 2026-07-29)

Recorded because both entries rested on a dev-only reachability claim, and that claim was
re-verified rather than carried forward:

- **Neither package reaches production.** `uv export --no-dev` resolves neither `py` nor
  `markdown`; both are reachable only through the `dev` extra (`py` via `interrogate`,
  `markdown` via `mkdocs`, `mkdocs-material`, `mkdocstrings`, `pymdown-extensions`, and
  `properdocs`).
- **Neither ships in the container image.** The Dockerfile's runtime stages install with
  `uv sync --frozen --no-dev --extra api`, which excludes the dev extra.
- **No runtime code parses Markdown.** There is no import of the `markdown` package
  anywhere in `src/`. The matches for the string "markdown" are docstrings, prompt text,
  and `measurement/report.py::render_markdown`, which emits Markdown by string
  templating and parses none.
- **No CI workflow renders untrusted Markdown.** No workflow reads
  `github.event.pull_request.body`, `github.event.issue.body`, or
  `github.event.comment.body`. The only Markdown-rendering workflow is `docs.yml`, which
  builds MkDocs over repository-controlled files under `docs/`.

## Review History

| Review Date | Reviewer       | Notes                                                                 |
|-------------|----------------|-----------------------------------------------------------------------|
| 2026-05-21  | Byron Williams | Initial creation (date taken from the first entries' assessment date). |
| 2026-07-08  | Byron Williams | Added CVE-2026-53615 (libuuid1, runtime base image; no upstream fix). |
| 2026-07-14  | Byron Williams | Added gawk CVE-2026-40467/40468/40469/40553 (runtime base image; no upstream fix). |
| 2026-07-19  | Byron Williams | Added libexpat1/libexpat1-dev CVE-2025-59375/2026-25210/45186/56131/56407/56408 (runtime base image; no upstream fix; same mirror regression independently found via PR #296). |
| 2026-07-19  | Byron Williams | Added linux-libc-dev CVE-2026-43185 (Critical) plus 33 further kernel CVEs (runtime base image; kernel UAPI headers only, no running kernel code; no upstream fix). |
| 2026-07-24  | Byron Williams | Added 8 further linux-libc-dev kernel-header CVEs from PR #394 Trivy: 6 no-fix (53089/53109/53118/53330/63970/64017) plus 2 tracked-with-fix in 6.12.96-1 not yet in the dhi-python base (53399/64600). |
| 2026-07-29  | Byron Williams | Reassessed 2 overdue entries; resolved both; added gate ruling.       |
| 2026-07-30  | Byron Williams | Added 7 further linux-libc-dev kernel-header CVEs from the PR #494 Trivy run (64287/64364/64375/64434/64534/64552/64558); all High, none fixed on the trixie track (fix only in sid 7.1.5-1). Tracked in issue #505. Base advanced to 6.12.96-1+dhi0, which clears CVE-2026-53399/64600 from the prior entry. |
| 2026-07-30  | Byron Williams | Suppressed the 7 new CVEs in .trivyignore per that file's stated scope (base-image OS-package CVEs with no upstream fix, each paired with an entry here). Resolved CVE-2026-53399/64600: removed their .trivyignore block, whose own removal condition (base ships 6.12.96-1) is met; verified fixed in trixie-security 6.12.96-1 on the Debian tracker rather than inferred from scan absence, which suppression would have masked. |
| 2026-08-04  | Byron Williams | Added linux-libc-dev CVE-2026-64561 (KVM x86 MMU) from the PR #597 Trivy run; High, empty Fixed Version, base version unchanged at 6.12.100-1+dhi0, so a feed refresh rather than an image change (main's run 3.5h earlier was clean). Verified on the Debian tracker before accepting into .trivyignore: trixie and trixie-security both vulnerable at 6.12.100-1, fix is sid-only (7.1.6-1). Reassessment aligned to 2026-09-30 with CVE-2026-63879. |
| 2026-08-08  | Byron Williams | Added linux-libc-dev CVE-2026-68480 (x86 SRSO Safe-RET) from the PR #644 Trivy run (run 31262431949); High, empty Fixed Version, and the run's only finding. Established it as a feed refresh rather than a PR regression by pinned-digest identity across main and head plus the last executing run (30973596262, 2026-08-05) being clean, since main's own tip shows the job `skipped` and proves nothing either way. Verified on the Debian tracker before accepting into .trivyignore: trixie (6.12.94-1) and trixie-security (6.12.101-1) both vulnerable, fix is sid-only (7.1.7-1). Confirmed the pinned GHCR digest is still the live one, so a base-image re-pin was not an available remedy. Reassessment aligned to 2026-09-30 with CVE-2026-63879 and CVE-2026-64561. |
| 2026-08-14  | Byron Williams | Added linux-libc-dev CVE-2026-64283/68159/68166/68198/68264/68291/68337/68409/68426 from the PR #709 Container Security run (run 31760080363); all High, empty Fixed Version, status `affected`, base advanced to 6.12.101-1+dhi0 at digest `sha256:5bbd41ae...`. Established as a feed refresh rather than a PR regression: no container file in the diff, Dockerfile untouched since `bb89468`, base commit `20e26221` green 2026-08-13T00:05, the scheduled 2026-08-12 run already red on main, and 0 findings across every Python package. Verified on the Debian tracker before accepting into `.trivyignore`, each CVE fetched individually: all nine vulnerable in trixie (6.12.94-1) and trixie-security (6.12.101-1), fix is sid-only (7.1.8-1), which rules out a base-image re-pin as an alternative remedy. Confirmed the pinned GHCR digest still resolves (HTTP 200); the `3.14-debian13` tag did not resolve from that session, noted as unconfirmed rather than assumed. Reassessment aligned to 2026-09-30 with CVE-2026-63879, CVE-2026-64561 and CVE-2026-68480. Closes item 1 of issue #711. |
| 2026-08-16  | Byron Williams | Consolidated all eight `linux-libc-dev` per-CVE entries (61 CVEs) into a single package-scoped acceptance, enforced by `.trivy/ignore-policy.rego` via `trivy.yaml` rather than by 61 `.trivyignore` lines. The policy suppresses only findings with NO fixed version, so the CVE-2026-64530 / CVE-2026-64531 case (cleared by a base-image bump) would still surface today. Reassessment set to 2026-09-17, the earliest date carried by any superseded entry, so consolidation extends no deadline. Removed the duplicate CVE-2026-68480 block introduced on 2026-08-08. Corrected the libuuid1 and gawk entries, which named the 3.12 base image while the project has run 3.14 since #295, and replaced the placeholder creation date (UW-K02). Reassessment dates are now machine-enforced by `scripts/check_known_vulnerabilities.py`; two entries surfaced by the 2026-08-16 scan (CVE-2025-68174, CVE-2025-68735) are covered by the policy without individual entries. Answers item 2 of issue #711: the reusable workflow exposes no `ignore-unfixed` input, and none is needed. |
| 2026-08-17  | Byron Williams | Reassessment window widened from 60 to 90 days, aligning this document with the org-wide `ignore-expiry-horizon-days` default in `ByronWilliamsCPA/.github` PR #293 so the repository and the reusable container-security workflow cannot disagree about how long a suppression may live. Added a `Last Reassessed` field: the window now runs from the last time evidence was gathered, so renewing an entry no longer requires editing `Discovered`. Closed UW-D31 by documenting the eight suppressions that entered the tree undocumented in `d1907a8` (PR #668, a frontend change): perl-base (5, including two Critical), libsqlite3-0 (2, both Medium and therefore inert at the CRITICAL,HIGH scan threshold) and ncurses (1). Fix status read directly from Trivy 0.70.0's Debian advisory records rather than inferred from scan absence; three perl CVEs carry Debian's `fix_deferred` status. Independent Debian-tracker corroboration is still outstanding and is recorded as such in each entry, since that host is unreachable from cloud sessions (#711 item 1). `known-vulnerabilities-baseline.toml` deleted: no grandfathered debt remains. |
| 2026-08-17  | Byron Williams | Migrated `.trivyignore` to `.trivyignore.yaml`, adopting the org revisit-date format from `ByronWilliamsCPA/.github` PR #293 and bumping the reusable workflow pin to v10.1.0 (`07f56c2`). All 19 per-CVE suppressions now carry a `statement` and an `expired_at`; the plain-text format could not express an expiry, so every entry in it was permanent by construction. Verified both directions against Trivy 0.70.0: an unexpired entry suppresses, an expired one lets the finding back into the gate. The org's own `check_trivy_ignore_expiry.py` passes on the new file (19/19 within 90 days), and would have failed the bump had the plain file remained. Adopted `ignore-unfixed` scoped by trigger so only fixable findings gate a merge while push, schedule and manual runs keep the full inventory and the Security tab. Pinned `central-checker-ref` to a SHA rather than the default floating `main`, which would otherwise execute a moving third-party script in this repository's CI. Declined `python-container-revisit.yml`: its per-CVE tracker issue would rebuild the enumeration the 2026-08-16 consolidation removed. |
| 2026-09-03  | Claude Code    | Reassessed all seven active entries against sources that were unreachable when they were written; `security-tracker.debian.org` is available from cloud sessions again, which discharges the standing corroboration caveat on the `libsqlite3-0`, `ncurses` and `perl-base` entries and closes issue #711 item 1. Retired 16 of the 20 per-CVE suppressions. Fifteen were already dead against the pinned digest: the six Expat CVEs (fixed in trixie-security by `expat 2.8.2-1~deb13u1`, DSA-6404-1, and the base has shipped `2.8.2-1~deb13u1+dhi0` for weeks) plus nine naming `gawk` and `perl-base`, neither of which is in the image at all. Evidence read out of the GHCR layers and a Trivy 0.70.0 run over the extracted filesystem, not out of a scan report, since a suppressed finding and an absent one are indistinguishable from the outside. Corrected two claims that had gone stale: `libsqlite3-0` CVE-2026-11822/11824 are now High, not Medium, so the entry's "currently inert" note was wrong and those two suppressions are load-bearing; and CVE-2026-53615 (`libuuid1`) is no longer unfixed, `util-linux 2.41.5-0+deb13u1` is on trixie-security and in the base image's current build. Its `Reassessment Due` was deliberately left at 2026-09-06 rather than extended, because the remedy was the digest refresh then open as PR #798 and a fixable finding should not buy another quarter of silence. PR #798 has since merged, so that sixteenth suppression is retired here and its entry moved to Resolved, discharging the plan it recorded. Re-verified on 2026-09-03 by reading the shipped package version out of the merged digest (`sha256:d66d6403`) rather than from a scan verdict: `libuuid1` is at 2.41.5, and `gawk` and `perl-base` are absent from all 118 packages. The same digest clears 38 fixable HIGH `linux-libc-dev` findings and 6 fixable HIGH findings in `libuuid1` and OpenSSL that no entry covers. CVE-2026-66046 (`libexpat1`) is the one Expat CVE the refresh does NOT clear: the image ships `libexpat1` 2.8.3, inside its affected range, so its suppression is retained. |
| 2026-10-02  | Claude Code    | Reassessed the two entries overdue since 2026-09-17 (release gate closed). CVE-2026-66046: re-accepted to 2026-11-08 on fresh evidence (Debian now `<no-dsa>` Minor on trixie; image ships `libexpat1 2.8.3-1~deb13u1+dhi4`; no runtime XML parsing); `libexpat1-dev` dropped from the entry because the base no longer ships it. `linux-libc-dev`: resolved, package absent from base digest `sha256:86330353`; removed `.trivy/ignore-policy.rego`, its `trivy.yaml` line, and its test. Not covered here: CVE-2026-75804 / CVE-2026-84782 (OpenSSL, fixed in trixie-security `3.5.7-1~deb13u3` by DSA-6531-1) are fixable and await a mirror rebuild plus digest refresh, not a suppression. |
| 2026-10-31  | Claude Code    | Base-image refresh to `sha256:d3f085aa` (#853). Resolved CVE-2026-66046: Debian fixed it on trixie-security in expat 2.9.0-1~deb13u1 (DSA-6566-1) and the image ships that build; suppression deleted. The refresh also cleared the unsuppressed OpenSSL CVE-2026-75804/84782 (DSA-6531-1). Added CVE-2026-76642/78408/78409/78410 (util-linux, reported against `libuuid1`): `<no-dsa>` Minor on trixie, fixed only in forky/sid; not reachable because `libuuid1` is the image's only util-linux package and nothing shells out. |
| 2026-10-31  | Claude Code    | Reassessed the three entries due 2026-11-08. CVE-2026-11822 and CVE-2026-11824 (`libsqlite3-0`): resolved, Debian now lists trixie fixed in sqlite3 3.46.1-7+deb13u2 and the base ships that build; suppressions deleted. CVE-2025-69720 (ncurses): re-accepted to 2027-01-29, Debian `<no-dsa>` Minor on trixie; description corrected to the `infocmp` CLI overflow it actually is, and the entry now records that `/usr/bin/infocmp` is present in the image but unreachable (no shell, no subprocess). |
| 2026-11-07  | Claude Code    | Assessed nine HIGHs that entered the feed between the 2026-11-01 and 2026-11-04 scans of `main`. Accepted CVE-2026-113351/115506/117610/118370 (libexpat1) to 2027-02-05 on an owner decision: reachable only through botocore parsing Cloudflare R2's TLS-verified S3 responses; this corrects the 2026-10-02 claim that nothing at runtime parses XML. Accepted CVE-2026-119373/119374/119379 (libsqlite3-0) to 2027-02-05: no `sqlite3` import in `src/` or in any of the 68 runtime packages. Did NOT accept CVE-2026-85091 or CVE-2026-76844 (zlib1g): Debian fixed both on trixie-security (DSA-6613-1, 1:1.3.dfsg+really1.3.1-1+deb13u1), so per the fixable-findings rule they wait for a base-image refresh; neither the pinned image nor the mirror's current `sha256:f217d02a` carries the fix yet. |
| 2026-12-30  | Claude Code    | Accepted GHSA-g75f-g53v-794x (bleach, development only) and CVE-2026-137940 (pillow, `ImageMath` never used) to 2027-02-28: neither has a fixed release. The npm findings from the same scan (vite, axios, minimatch, parse5, semver) were fixed by upgrading, not accepted. |
