# The Registry

The registry of [dbdcx](https://github.com/dbdcx/dbdc-extension-sdk) extensions. This repository lists the extensions
and their builds, and its workflow publishes them to R2: the files of every build, and Parquet files that list them,
which clients read over HTTP.

## Channels

Every build is of a channel, which says what built it:

| Channel | A build of | Its attestation names |
| --- | --- | --- |
| `release` | a tag `v<version>`, the version of its manifest | `refs/tags/v<version>` |
| `main` | a commit of the branch `main` | `refs/heads/main` |

A channel has the builds that pull requests add to it, and a host chooses one: releases, or the newest of main.

## The Lists

`dbdc-extensions.yaml` lists the extensions: the name of each, which is the name in the manifest of its files, and the
repository that builds it.

```yaml
- name: "snowflake"
  repository: "dbdcx/dbdcx-snowflake"
```

`extensions/<name>.yaml` lists the builds of an extension, each with its channel, the version of its manifest, the
commit that built it, and its artifacts: the URL of the file of every target and its SHA-256. The targets are
`wasm32-wasip1` and `wasm64-wasip1`.

```yaml
- channel: "release"
  version: "0.0.1"
  commit: "e4405b0d19266f1ca398172366776b5588e44dd71d9c0fc5dc91152e9dcb09d9"
  artifacts:
    wasm32-wasip1:
      url: "https://github.com/dbdcx/dbdcx-snowflake/releases/download/v0.0.1/snowflake-wasm32-wasip1.wasm"
      sha256: "a57eee1eb9043d4d348c25e03617d326b7bb709de63be18b2354a2acf9786591"
```

Every value is a string. YAML reads some unquoted values as numbers, e.g. `1.10` as 1.1, which the check refuses, so
`registry.py add` quotes them all. A key twice in a mapping is refused too.

A channel has a commit once, and `release` a version once. Builds of `main` keep the version of the manifest, e.g.
`0.0.1` until the next release raises it, and differ by their commits.

The workflow of the SDK builds and signs the files
([publishing](https://github.com/dbdcx/dbdc-extension-sdk/blob/main/docs/design/publishing.md)): those of a tag are
assets `<name>-<target>.wasm` of its release, those of `main` artifacts of the run of the commit, which expire after
90 days and which only a token downloads. But a file can be anywhere: the digest pins it, and `gh` finds its attestation
by the digest. The URL is only where the check and publishing download it from; hosts download from R2.

## Adding Builds

Builds come in pull requests, whose check (`registry.py check <base>`) verifies every build that they add, as
publishing does, and refuses changes to the builds that are there. Removing a build, or an extension with its
`extensions/<name>.yaml`, removes it from the Parquet files and its files from R2. A maintainer merges them; a new
extension is an item of `dbdc-extensions.yaml` first. An extension is not renamed: the files of its builds have the name
in their manifests, so a new name is a new extension, with new builds.

`registry.py add` writes the entry of a build, after verifying it:

```sh
./registry.py add tpch release 0.0.3                    # the files of the release v0.0.3
./registry.py add tpch main                             # the artifacts of the newest build of main
./registry.py add tpch main <commit>                    # the artifacts of the build of main of a commit
./registry.py add tpch release 0.0.3 wasm32-wasip1=<url>   # files from elsewhere, by target
```

## Publishing

On every push to `main`, the workflow `Publish` runs `registry.py publish`:

1. It reads the Parquet file of the builds of every extension from R2. A build is published if it has a row there.
2. For every build that is not, it downloads the files from their URLs and checks their digests, their attestations
   (`gh attestation verify`, with the workflow of the SDK as the signer, the ref of the channel and the commit as the
   source and a runner of GitHub) and their manifests, which the manifest tool of the SDK reads: one manifest for all
   targets, with the name and the version of the entry, of a released contract.
3. It uploads the files, and the images of the logo of the manifest, if it has one.
4. It writes the Parquet files: those of the extensions, with the rows that they had and those of the new builds, with
   their manifests, and then `dbdcx-extensions.parquet`.
5. It deletes the files under `extensions/` that the Parquet files no longer name: those of the builds and extensions
   that left the lists.

The Parquet file of an extension is the record of its builds: R2 has nothing else about them. A build that does not
verify is left out of it and fails the run, which publishes the others. A Parquet file is written after the files of
its builds, so the next run uploads the files of a failed run again, which are the same. A build that leaves the lists
leaves the Parquet files, and then its files leave R2; the files of a build that does not verify are deleted too, the
next run uploads them again. If the Parquet file of an extension cannot be read, or has another schema, the run fails
and writes nothing. Only columns that can be null may be missing, e.g. in a file from before the logo, and are read as
null, so a new column of that kind needs no migration.
Every file has its manifest, and its path the channel and the commit, so the Parquet files can be made again from the
files in R2.

```
dbdcx-extensions.parquet                                      the extensions, cached for a minute
extensions/<name>/dbdcx-extension-versions.parquet            the builds of an extension, cached for a minute
extensions/<name>/<channel>/<commit>/<name>-<target>.wasm     the files, which never change
extensions/<name>/<channel>/<commit>/logo-<image>.<svg|png>   the images of the logo, which never change
```

The logo of a manifest has an image for a light theme, `logo-light-theme.svg` or `.png`, and maybe one for a dark
theme, `logo-dark-theme.svg` or `.png`, for which hosts otherwise take the one for a light theme. From contract
0.3.0 it may also have `logo-monochrome.svg`, for hosts that draw the logo in a color of their own: they use only its
alpha channel, e.g. as a CSS mask. The manifest tool checks them: small, square, and SVGs without scripts. They have the
content type of their format, so a page shows them with `<img src>`. Other images of a logo, of a newer SDK, are ignored.

`dbdcx-extensions.parquet` has a row of every extension that has builds. The title and the description are those of the
latest release, the newest version that is no pre-release, if there is one, or of the build of `main` published last
without a release. The logo is that of the same build, or of the latest build of `main` if the release has none. The
channels, versions and commits are only in the Parquet file of the builds.

| Column | Type | |
| --- | --- | --- |
| `name`, `repository` | string | |
| `title`, `description` | string | |
| `versions_file` | string | the `dbdcx-extension-versions.parquet` of the extension |
| `logo_light_theme`, `logo_dark_theme`, `logo_monochrome` | string | the images of the logo in R2; null without one |
| `published` | timestamp (ms, UTC) | when a build of any channel was last published |

`dbdcx-extension-versions.parquet` has a row of every build of an extension, by channel, the newest first: releases
by version, builds of `main` by when they were published.

| Column | Type | |
| --- | --- | --- |
| `name`, `channel`, `version`, `repository` | string | |
| `commit` | string | that built the files |
| `contract` | string | the version of the contract of the files |
| `title`, `description` | string | |
| `published` | timestamp (ms, UTC) | |
| `settings`, `functions`, `examples` | string | JSON, as in the manifest |
| `logo_light_theme`, `logo_dark_theme`, `logo_monochrome` | string | the images of the logo in R2; null without one |
| `<target>_file` | string | the file in R2, e.g. `wasm32_wasip1_file`; null without a file of the target |
| `<target>_sha256` | string | its digest |
| `<target>_size` | int64 | its size |
| `<target>_source` | string | the URL that it was downloaded from |

Clients use `https://get.dbdcx.dev/` as the base URL for the indexes and artifacts. Paths in the indexes are
relative to that base URL. A host takes the file of its target and checks its digest.

## Running It

`registry.py` runs with [uv](https://docs.astral.sh/uv/), which installs the packages of `registry.py.lock`. Adding,
checking against a base and publishing need `gh`, logged in, and the manifest tool of the SDK:

```sh
(cd ../dbdc-extension-sdk && bazel build -c opt //packages/dbdcx-manifest:manifest)
export DBDCX_MANIFEST=$(realpath ../dbdc-extension-sdk/bazel-bin/packages/dbdcx-manifest/manifest)

./registry.py check                # the YAML files
./registry.py check origin/main    # and verifies the builds that are not in origin/main, as the check of pull requests
./registry.py publish --local r2   # publishes into the directory r2 instead of R2
```

## Setup

- **R2.** A bucket with the public domain `get.dbdcx.dev` and an API token that may write and delete objects in
  it. The environment `r2` of this repository has the secrets `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY` of the
  token, `R2_ACCOUNT_ID` and `R2_BUCKET`. Only `main` may deploy to it.
- **Branch protection of `main`.** Pull requests with a review and the check `Check`, so that a maintainer merges
  every build.
- **CORS of the bucket**, for clients in the browser: `GET` and `HEAD` with the header `Range`, exposing
  `Content-Range`, `Content-Length`, `Accept-Ranges` and `ETag`, from the origins of the clients, which the bucket
  lists: the hub (`https://dbdcx.dev`, `https://hub.dbdcx.dev`, `https://dbdc-extension-hub.pages.dev`), DashQL and
  DBDC Studio, and their dev servers. A new client adds its origin, e.g. with `wrangler r2 bucket cors set`, which
  replaces the whole list.
- **The SDK** of the manifest tool is a commit in `publish.yml` and `check.yml`, which are updated together.
