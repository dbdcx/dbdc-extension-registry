#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["boto3", "pyarrow", "pyyaml"]
# ///
"""The registry of dbdcx extensions: the builds of extensions/<name>.yaml, published to R2.

    registry.py check [<base>]             checks dbdc-extensions.yaml and extensions/*.yaml, and verifies the builds
                                           that they have and base has not
    registry.py add <name> release <version> [<target>=<url>...]
    registry.py add <name> main [<commit>] [<target>=<url>...]
                                           verifies the files of a build and adds it to extensions/<name>.yaml: those of
                                           the GitHub release v<version>, or the artifacts of the build of main of the
                                           commit, the newest by default, unless URLs are given
    registry.py publish [--local <dir>]    uploads the builds that R2 does not have, then the Parquet files of all

dbdc-extensions.yaml has a row of every extension: its name and the repository that builds it. extensions/<name>.yaml
lists its builds, each of a channel: release, of a tag v<version>, or main, of a commit of the branch main. A build has
its version, its commit and its artifacts: the URL of the file of every target and its SHA-256. A file can be anywhere,
as its digest pins it. GitHub signed it: its attestation, which gh finds by the digest, names the workflow of the SDK
as the signer, and the ref of the channel and the commit as the source.

Publishing verifies the files of every build that the Parquet file of its extension does not have, uploads them and
the images of the logo of their manifest, and then writes dbdcx-extension-versions.parquet of every extension, with
the manifests of the files, and dbdcx-extensions.parquet. It needs:

- gh with GH_TOKEN, which verifies the attestations and downloads artifacts,
- the manifest tool of the SDK in DBDCX_MANIFEST (bazel build //packages/dbdcx-manifest:manifest), which reads the
  manifests of the files,
- and, unless --local writes into a directory instead, R2: R2_ACCOUNT_ID, R2_BUCKET, AWS_ACCESS_KEY_ID and
  AWS_SECRET_ACCESS_KEY.
"""

import base64
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import yaml

REGISTRY = "dbdc-extensions.yaml"
EXTENSIONS = "extensions"
TARGETS = ("wasm32-wasip1", "wasm64-wasip1")  # hosts must know a target before extensions are built for it
# The ref that the attestation of a build of a channel names as its source
CHANNELS = {"release": "refs/tags/v{version}", "main": "refs/heads/main"}
SIGNER = "dbdcx/dbdc-extension-sdk/.github/workflows/extension.yml"
MAX_SIZE = 64 * 1024 * 1024  # of a file of an extension, runtime contract, Artifact
IMMUTABLE = "public, max-age=31536000, immutable"  # the files of a build never change
INDEX = "public, max-age=60"  # the Parquet files change with every build
PARQUET = "application/vnd.apache.parquet"
# The files of a build by their extension: those of the targets, and the images of the logo of the manifest
CONTENT_TYPES = {".wasm": "application/wasm", ".svg": "image/svg+xml", ".png": "image/png"}
# Of the logo: an image for a light theme, and maybe one for a dark theme and a monochrome one, of which hosts use only
# the alpha channel
LOGO_IMAGES = ("light_theme", "dark_theme", "monochrome")
DATA_URL = re.compile(r"data:(image/svg\+xml|image/png);base64,([A-Za-z0-9+/]*={0,2})")

# As the manifest of the SDK has them: a name starts with a letter and does not end with a hyphen
NAME = re.compile(r"[a-z](?:[a-z0-9_-]{0,61}[a-z0-9_])?")
REPOSITORY = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?")
COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")  # SHA-1 or SHA-256 repositories
SHA256 = re.compile(r"[0-9a-f]{64}")
URL = re.compile(r"https://\S+")


class Invalid(Exception):
    pass


@dataclass
class Build:
    channel: str
    version: str
    commit: str
    artifacts: dict[str, dict]  # by target: url and sha256

    def ref(self) -> str:
        return CHANNELS[self.channel].format(version=self.version)

    def prefix(self, name: str) -> str:
        """Where R2 has the files of the build."""
        return f"extensions/{name}/{self.channel}/{self.commit}"

    def digests(self) -> dict[str, str]:
        return {target: artifact["sha256"] for target, artifact in self.artifacts.items()}

    def entry(self) -> str:
        """The build as an item of extensions/<name>.yaml, with every string quoted, as JSON quotes it."""
        text = (f"- channel: {json.dumps(self.channel)}\n  version: {json.dumps(self.version)}\n"
                f"  commit: {json.dumps(self.commit)}\n  artifacts:\n")
        for target, artifact in self.artifacts.items():
            text += (f"    {target}:\n      url: {json.dumps(artifact['url'])}\n"
                     f"      sha256: {json.dumps(artifact['sha256'])}\n")
        return text


@dataclass
class Extension:
    name: str
    repository: str
    builds: list[Build]


def precedence(version: str) -> tuple:
    """The order of SemVer: a pre-release comes before its release, numeric identifiers before others."""
    major, minor, patch, pre_release = VERSION.fullmatch(version).groups()
    identifiers = tuple((0, int(identifier), "") if identifier.isdigit() else (1, 0, identifier)
                        for identifier in pre_release.split(".")) if pre_release else ()
    return int(major), int(minor), int(patch), pre_release is None, identifiers


def keys(where: str, value: object, expected: set[str]) -> dict:
    if not isinstance(value, dict) or value.keys() != expected:
        raise Invalid(f"{where}: has exactly the keys {', '.join(sorted(expected))}")
    return value


def string(where: str, value: object, pattern: re.Pattern) -> str:
    if not isinstance(value, str):
        raise Invalid(f"{where}: {value!r} is no string; YAML reads e.g. 1.10 as a number unless it is quoted")
    if not pattern.fullmatch(value):
        raise Invalid(f"{where}: {value!r} is invalid")
    return value


class Loader(yaml.SafeLoader):
    """YAML that refuses a key twice in a mapping, which PyYAML would take the last of."""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key, _ in node.value:
            if key.value in seen:
                raise yaml.constructor.ConstructorError(None, None, f"{key.value} is there twice", key.start_mark)
            seen.add(key.value)
        return super().construct_mapping(node, deep)


def parse(where: str, path: Path) -> list:
    """The list of a YAML file."""
    try:
        items = yaml.load(path.read_text(), Loader=Loader)
    except (OSError, yaml.YAMLError) as error:
        raise Invalid(f"{where}: {error}") from None
    if not isinstance(items, list) or not items:
        raise Invalid(f"{where}: is a list of one or more items")
    return items


def load(root: Path = Path(".")) -> dict[str, Extension]:
    """The extensions of the registry in root, by name, checked."""
    extensions = {}
    for number, row in enumerate(parse(REGISTRY, root / REGISTRY), 1):
        where = f"{REGISTRY}: extension {number}"
        keys(where, row, {"name", "repository"})
        name = string(where, row["name"], NAME)
        if name in extensions:
            raise Invalid(f"{where}: {name} is there twice")
        extensions[name] = Extension(name, string(where, row["repository"], REPOSITORY), [])
    for path in sorted((root / EXTENSIONS).iterdir()) if (root / EXTENSIONS).exists() else []:
        if path.suffix != ".yaml" or path.stem not in extensions:
            raise Invalid(f"{EXTENSIONS}/{path.name}: is not {EXTENSIONS}/<name>.yaml of an extension of {REGISTRY}")
        builds = extensions[path.stem].builds
        for number, entry in enumerate(parse(f"{EXTENSIONS}/{path.name}", path), 1):
            where = f"{EXTENSIONS}/{path.name}: entry {number}"
            keys(where, entry, {"channel", "version", "commit", "artifacts"})
            if entry["channel"] not in CHANNELS:
                raise Invalid(f"{where}: the channel is one of {', '.join(CHANNELS)}")
            artifacts = entry["artifacts"]
            if not isinstance(artifacts, dict) or not artifacts or not artifacts.keys() <= set(TARGETS):
                raise Invalid(f"{where}: artifacts has one or more of the targets {', '.join(TARGETS)}")
            for target, artifact in artifacts.items():
                keys(f"{where}: {target}", artifact, {"url", "sha256"})
                string(f"{where}: {target}", artifact["url"], URL)
                string(f"{where}: {target}", artifact["sha256"], SHA256)
            build = Build(entry["channel"], string(where, entry["version"], VERSION),
                          string(where, entry["commit"], COMMIT), artifacts)
            if any((known.channel, known.commit) == (build.channel, build.commit) for known in builds):
                raise Invalid(f"{where}: the channel {build.channel} has the commit {build.commit} twice")
            if build.channel == "release" and any((known.channel, known.version) == ("release", build.version)
                                                  for known in builds):
                raise Invalid(f"{where}: {build.version} is released twice")
            builds.append(build)
    return extensions


def gh_token() -> str:
    return os.environ.get("GH_TOKEN") or subprocess.run(["gh", "auth", "token"], capture_output=True,
                                                        text=True).stdout.strip()


def gh_api(path: str) -> dict:
    response = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    if response.returncode != 0:
        raise Invalid(f"{path}: {response.stderr.strip()}")
    return json.loads(response.stdout)


def download(where: str, source: str, file: Path) -> bytes:
    request = urllib.request.Request(source)
    if source.startswith("https://api.github.com/"):
        # Artifacts need a token, which must not go to where GitHub redirects
        request.add_unredirected_header("Authorization", f"Bearer {gh_token()}")
    with urllib.request.urlopen(request) as response:
        data = response.read(MAX_SIZE + 1)
    if len(data) > MAX_SIZE:
        raise Invalid(f"{where}: {source} is larger than {MAX_SIZE} bytes")
    file.write_bytes(data)
    return data


def verify(where: str, extension: Extension, file: Path, ref: str, commit: str | None) -> str:
    """The commit that built the file, after verifying its attestation: the workflow of the SDK signed it, in a run of
    the ref, and of the commit if given, in the repository of the extension, on a runner of GitHub."""
    verification = subprocess.run(
        ["gh", "attestation", "verify", str(file), "--repo", extension.repository, "--signer-workflow", SIGNER,
         "--source-ref", ref, *(["--source-digest", commit] if commit else []), "--deny-self-hosted-runners",
         "--format", "json"],
        capture_output=True, text=True,
    )
    if verification.returncode != 0:
        raise Invalid(f"{where}: the attestation does not verify\n{verification.stderr}")
    commits = {result["verificationResult"]["signature"]["certificate"]["sourceRepositoryDigest"]
               for result in json.loads(verification.stdout)}
    if len(commits) != 1:
        raise Invalid(f"{where}: attestations of the commits {', '.join(sorted(commits))}")
    return commits.pop()


def read_manifest(where: str, file: Path) -> dict:
    """The manifest of the file, with the version of its contract, as the manifest tool of the SDK prints it."""
    printed = subprocess.run([os.environ["DBDCX_MANIFEST"], "print", str(file)], capture_output=True, text=True)
    if printed.returncode != 0:
        raise Invalid(f"{where}: has no manifest\n{printed.stderr}")
    return json.loads(printed.stdout)


def release(extension: Extension, build: Build, directory: Path) -> tuple[dict, dict[str, Path]]:
    """The row of a build in the Parquet file of the extension and its files by key, after verifying them: their
    digests, their attestations, and that they have one manifest, of the extension and the version, of a released
    contract."""
    files, sizes, manifests = {}, {}, []
    for target, artifact in build.artifacts.items():
        where = f"{extension.name} {build.channel} {build.version}: {target}"
        file = directory / f"{extension.name}-{target}.wasm"
        data, digest = download(where, artifact["url"], file), artifact["sha256"]
        if hashlib.sha256(data).hexdigest() != digest:
            raise Invalid(f"{where}: the file has the digest {hashlib.sha256(data).hexdigest()}, not {digest}")
        verify(where, extension, file, build.ref(), build.commit)
        manifest = read_manifest(where, file)
        if (manifest["name"], manifest["version"]) != (extension.name, build.version):
            raise Invalid(f"{where}: the manifest is of {manifest['name']} {manifest['version']}")
        if not VERSION.fullmatch(manifest["contract"]) or not precedence(manifest["contract"])[3]:
            raise Invalid(f"{where}: the contract {manifest['contract']} is not released")
        manifests.append(manifest)
        files[f"{build.prefix(extension.name)}/{file.name}"] = file
        sizes[target] = len(data)
    if any(manifest != manifests[0] for manifest in manifests):
        raise Invalid(f"{extension.name} {build.channel} {build.version}: the files have different manifests")
    manifest = manifests[0]
    logo = logos(f"{extension.name} {build.channel} {build.version}", manifest.get("logo", {}))
    for name, data in logo.values():
        file = directory / f"{extension.name}-{name}"
        file.write_bytes(data)
        files[f"{build.prefix(extension.name)}/{name}"] = file
    row = {
        "name": extension.name,
        "channel": build.channel,
        "version": build.version,
        "repository": extension.repository,
        "commit": build.commit,
        "contract": manifest["contract"],
        "title": manifest["title"],
        "description": manifest["description"],
        "published": datetime.datetime.now(datetime.UTC).replace(microsecond=0),
    }
    row |= {field: json.dumps(manifest.get(field, []), ensure_ascii=False)
            for field in ("settings", "functions", "examples")}
    row |= {f"logo_{image}": f"{build.prefix(extension.name)}/{logo[image][0]}" if image in logo else None
            for image in LOGO_IMAGES}
    for target in TARGETS:
        prefix, artifact = target.replace("-", "_"), build.artifacts.get(target, {})
        file = f"{build.prefix(extension.name)}/{extension.name}-{target}.wasm" if artifact else None
        row |= {f"{prefix}_file": file,
                f"{prefix}_sha256": artifact.get("sha256"), f"{prefix}_size": sizes.get(target),
                f"{prefix}_source": artifact.get("url")}
    return row, files


def logos(where: str, logo: dict) -> dict[str, tuple[str, bytes]]:
    """The images of the logo of a manifest, which prints them as data URLs, by kind: the name of the file in R2,
    e.g. logo-light-theme.svg, and its bytes. The manifest tool checked them. Images of a newer SDK that this script
    does not know are left out."""
    images = {}
    for image, url in logo.items():
        if image not in LOGO_IMAGES:
            print(f"{where}: ignores the unknown image {image} of the logo", file=sys.stderr)
            continue
        match = DATA_URL.fullmatch(url) if isinstance(url, str) else None
        if not match:
            raise Invalid(f"{where}: the logo has {image} {str(url)[:40]!r}, no SVG or PNG")
        suffix = {"image/svg+xml": "svg", "image/png": "png"}[match[1]]
        images[image] = (f"logo-{image.replace('_', '-')}.{suffix}", base64.b64decode(match[2]))
    return images


def workflow_artifacts(extension: Extension, branch: str, commit: str | None) -> tuple[str, dict[str, str]]:
    """The commit of the newest build of the branch that kept files of the extension as artifacts, of the commit if
    given, and the URLs of the files by target."""
    query = f"branch={branch}&event=push&status=success&per_page=20" + (f"&head_sha={commit}" if commit else "")
    for run in gh_api(f"repos/{extension.repository}/actions/runs?{query}")["workflow_runs"]:
        found = {artifact["name"]: artifact["archive_download_url"] for artifact in
                 gh_api(f"repos/{extension.repository}/actions/runs/{run['id']}/artifacts")["artifacts"]
                 if not artifact["expired"]}
        urls = {target: found[f"{extension.name}-{target}.wasm"] for target in TARGETS
                if f"{extension.name}-{target}.wasm" in found}
        if urls:
            return run["head_sha"], urls
    raise Invalid(f"{extension.repository} has no build of {branch}{f' at {commit}' if commit else ''} with files")


def add(name: str, channel: str, argument: str | None, urls: dict[str, str]) -> None:
    """Adds a build of an extension to extensions/<name>.yaml, with the URLs and digests of its files: those of the
    targets of urls, or else those of the release of the version or of the build of the commit of main."""
    extensions = load()
    if name not in extensions:
        raise Invalid(f"{name} is not in {REGISTRY}")
    extension = extensions[name]
    if channel not in CHANNELS:
        raise Invalid(f"the channel is one of {', '.join(CHANNELS)}")
    for target, source in urls.items():
        if target not in TARGETS:
            raise Invalid(f"{target} is none of the targets {', '.join(TARGETS)}")
        string(target, source, URL)
    commit = None
    if channel == "release":
        if not argument:
            raise Invalid("a release needs its version")
        string("the version", argument, VERSION)
        sources = urls or {target: (f"https://github.com/{extension.repository}/releases/download/v{argument}/"
                                    f"{name}-{target}.wasm") for target in TARGETS}
    else:
        if argument:
            string("the commit", argument, COMMIT)
        commit, found = workflow_artifacts(extension, CHANNELS[channel].removeprefix("refs/heads/"), argument)
        sources = urls or found
    artifacts = {}
    with tempfile.TemporaryDirectory() as directory:
        for target, source in sources.items():
            file = Path(directory) / f"{name}-{target}.wasm"
            try:
                data = download(target, source, file)
            except urllib.error.HTTPError as error:
                if error.code == 404 and channel == "release" and not urls:
                    continue  # the release has no file of the target
                raise Invalid(f"{target}: {source}: {error}") from None
            artifacts[target] = {"url": source, "sha256": hashlib.sha256(data).hexdigest()}
        if not artifacts:
            raise Invalid(f"the release v{argument} of {extension.repository} has no file {name}-<target>.wasm")
        file = Path(directory) / f"{name}-{next(iter(artifacts))}.wasm"
        version = read_manifest(name, file)["version"]
        ref = CHANNELS[channel].format(version=version)
        build = Build(channel, version, verify(name, extension, file, ref, commit), artifacts)
        if channel == "release" and version != argument:
            raise Invalid(f"the files are of the version {version}")
        if any((known.channel, known.commit) == (channel, build.commit) for known in extension.builds):
            raise Invalid(f"{name} has the build of {build.commit} in {channel} already")
        if channel == "release" and any((known.channel, known.version) == (channel, version)
                                        for known in extension.builds):
            raise Invalid(f"{name} has the release {version} already")
        release(extension, build, Path(directory))
    path = Path(EXTENSIONS) / f"{name}.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(path.read_text() + "\n" + build.entry() if path.exists() else build.entry())
    print(f"{path}: added {channel} {version} of {build.commit}")


def check(base: str | None) -> list[str]:
    """What is wrong with the builds that the lists have and those of base have not: they must verify. A build of base
    must not change, but can be removed."""
    extensions = load()
    if base is None:
        return []
    with tempfile.TemporaryDirectory() as directory:
        archive = subprocess.run(["git", "archive", "--format=tar", base, REGISTRY, EXTENSIONS],
                                 capture_output=True, check=True).stdout
        Path(directory, "base.tar").write_bytes(archive)
        with tarfile.open(Path(directory, "base.tar")) as tar:
            tar.extractall(Path(directory, "base"), filter="data")
        before = {(name, build.channel, build.commit): build
                  for name, extension in load(Path(directory, "base")).items() for build in extension.builds}
    problems = []
    for extension in extensions.values():
        for build in extension.builds:
            known = before.get((extension.name, build.channel, build.commit))
            if known == build:
                continue
            if known:
                problems.append(f"{extension.name} {build.channel} {build.commit}: a build never changes")
                continue
            with tempfile.TemporaryDirectory() as directory:
                try:
                    release(extension, build, Path(directory))
                    print(f"{extension.name} {build.channel} {build.version} of {build.commit}: verified")
                except Invalid as error:
                    problems.append(str(error))
                except urllib.error.URLError as error:
                    problems.append(f"{extension.name} {build.channel} {build.version}: {error}")
    return problems


class R2:
    def __init__(self):
        import boto3
        from botocore.config import Config
        self.bucket = os.environ["R2_BUCKET"]
        # R2 takes checksums only where S3 requires them
        self.client = boto3.client(
            "s3", endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com", region_name="auto",
            config=Config(request_checksum_calculation="when_required", response_checksum_validation="when_required"),
        )

    def keys(self) -> set[str]:
        pages = self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket)
        return {item["Key"] for page in pages for item in page.get("Contents", [])}

    def get(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def put(self, key: str, data: bytes, content_type: str, cache_control: str) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type,
                               CacheControl=cache_control)

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)


class Local:
    """A directory in place of R2, to try publishing."""

    def __init__(self, root: str):
        self.root = Path(root)

    def keys(self) -> set[str]:
        return {path.relative_to(self.root).as_posix() for path in self.root.rglob("*") if path.is_file()}

    def get(self, key: str) -> bytes:
        return (self.root / key).read_bytes()

    def put(self, key: str, data: bytes, content_type: str, cache_control: str) -> None:
        (self.root / key).parent.mkdir(parents=True, exist_ok=True)
        (self.root / key).write_bytes(data)

    def delete(self, key: str) -> None:
        (self.root / key).unlink()


def parquet(schema, rows: list[dict]) -> bytes:
    import pyarrow as pa
    import pyarrow.parquet as pq
    sink = pa.BufferOutputStream()
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), sink)
    return sink.getvalue().to_pybytes()


def versions_key(name: str) -> str:
    return f"extensions/{name}/dbdcx-extension-versions.parquet"


def versions_schema():
    """Of the Parquet file of the builds of an extension. Settings, functions and examples are JSON, the images of the
    logo are files in R2, null without one. The files are columns of every target, null if the build has no file of the
    target: e.g. wasm32_wasip1_file in R2, its sha256 and size, and the URL that it was downloaded from, its source."""
    import pyarrow as pa
    fields = [pa.field(column, pa.string(), False) for column in ("name", "channel", "version", "repository",
                                                                   "commit", "contract", "title", "description")]
    fields.append(pa.field("published", pa.timestamp("ms", tz="UTC"), False))
    fields += [pa.field(column, pa.string(), False) for column in ("settings", "functions", "examples")]
    fields += [pa.field(f"logo_{image}", pa.string()) for image in LOGO_IMAGES]
    for target in TARGETS:
        prefix = target.replace("-", "_")
        fields += [pa.field(f"{prefix}_file", pa.string()), pa.field(f"{prefix}_sha256", pa.string()),
                   pa.field(f"{prefix}_size", pa.int64()), pa.field(f"{prefix}_source", pa.string())]
    return pa.schema(fields)


def read_versions(key: str, data: bytes) -> list[dict]:
    """The rows of the Parquet file of the builds of an extension, which must have the schema of this script. Columns
    that can be null may be missing, as in files written before the script had them, and are null. Unknown columns are an
    error: writing the file again would lose them."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    try:
        table = pq.read_table(pa.BufferReader(data))
    except pa.ArrowException as error:
        raise Invalid(f"{key}: cannot be read, so nothing is published: {error}") from None
    schema = versions_schema()
    missing = [field.name for field in schema if field.name not in table.schema.names]
    present = pa.schema([field for field in schema if field.name not in missing])
    if not table.schema.equals(present) or any(not schema.field(name).nullable for name in missing):
        raise Invalid(f"{key}: has another schema, so nothing is published:\n{table.schema}")
    return [dict.fromkeys(missing) | row for row in table.to_pylist()]


def by_channel(rows: list[dict]) -> dict[str, list[dict]]:
    """The rows of every channel, the newest first: releases by version, other builds by when they were published."""
    def newest(channel: str, rows: list[dict]) -> list[dict]:
        if channel == "release":
            return sorted(rows, key=lambda row: precedence(row["version"]), reverse=True)
        return sorted(rows, key=lambda row: row["published"], reverse=True)
    return {channel: newest(channel, [row for row in rows if row["channel"] == channel]) for channel in CHANNELS}


def versions_parquet(rows: list[dict]) -> bytes:
    """One row of every build of an extension, by channel, the newest first."""
    return parquet(versions_schema(), [row for channel in by_channel(rows).values() for row in channel])


def extensions_parquet(extensions: dict[str, Extension], rows: dict[str, list[dict]]) -> bytes:
    """One row of every extension with a build: its title, description and logo, where the Parquet file of its builds
    is, and when a build was last published. The title and the description are those of the latest release, or of the
    latest build of main without one; so is the logo, but if that release has none, the latest build of main gives it.
    The latest release is the newest that is no pre-release, if the extension has one."""
    import pyarrow as pa
    fields = [pa.field(column, pa.string(), False) for column in ("name", "repository", "title", "description",
                                                                   "versions_file")]
    fields += [pa.field(f"logo_{image}", pa.string()) for image in LOGO_IMAGES]
    fields.append(pa.field("published", pa.timestamp("ms", tz="UTC"), False))
    extension_rows = []
    for name, extension in sorted(extensions.items()):
        if not rows[name]:
            continue
        # The latest build of every channel that has one, the release first
        latest = [next((build for build in builds if precedence(build["version"])[3] or channel != "release"), builds[0])
                  for channel, builds in by_channel(rows[name]).items() if builds]
        logo = next((build for build in latest if build["logo_light_theme"]), latest[0])
        extension_rows.append({
            "name": name,
            "repository": extension.repository,
            "title": latest[0]["title"],
            "description": latest[0]["description"],
            "versions_file": versions_key(name),
            **{f"logo_{image}": logo[f"logo_{image}"] for image in LOGO_IMAGES},
            "published": max(build["published"] for build in rows[name]),
        })
    return parquet(pa.schema(fields), extension_rows)


def publish(storage) -> list[str]:
    """Uploads the files of the builds that the Parquet files of their extensions do not have, then the Parquet files
    with the rows of all builds of the lists. A Parquet file is written after the files of its builds, so a build whose
    upload failed is uploaded again by the next run. A build that does not verify is left out, and is a problem. The
    files of a build or an extension that is no longer in the lists are deleted, after the Parquet files."""
    extensions = load()
    uploaded = storage.keys()
    published = {name: read_versions(versions_key(name), storage.get(versions_key(name)))
                 if versions_key(name) in uploaded else [] for name in extensions}
    problems = []
    rows = {name: [] for name in extensions}
    with tempfile.TemporaryDirectory() as directory:
        for extension in extensions.values():
            known = {(row["channel"], row["commit"]): row for row in published[extension.name]}
            for build in extension.builds:
                where = f"{extension.name} {build.channel} {build.version}"
                try:
                    row = known.get((build.channel, build.commit))
                    if row:
                        # What R2 has stays in the Parquet files, even if the entry changed
                        rows[extension.name].append(row)
                        digests = {target: row[f"{target.replace('-', '_')}_sha256"] for target in TARGETS
                                   if row[f"{target.replace('-', '_')}_sha256"]}
                        if (row["version"], digests) != (build.version, build.digests()):
                            raise Invalid(f"{where}: is not the published build, and a build never changes")
                    else:
                        row, files = release(extension, build, Path(directory))
                        for key, file in files.items():
                            storage.put(key, file.read_bytes(), CONTENT_TYPES[file.suffix], IMMUTABLE)
                        print(f"{where} of {build.commit}: published")
                        rows[extension.name].append(row)
                except Invalid as error:
                    problems.append(str(error))
                except urllib.error.URLError as error:
                    problems.append(f"{where}: {error}")
    for name in extensions:
        if rows[name] or published[name]:
            storage.put(versions_key(name), versions_parquet(rows[name]), PARQUET, INDEX)
    storage.put("dbdcx-extensions.parquet", extensions_parquet(extensions, rows), PARQUET, INDEX)
    print(f"{sum(map(len, rows.values()))} builds of {sum(1 for name in rows if rows[name])} extensions")
    # The files of the builds and extensions that left the lists, after the Parquet files no longer name them
    listed = {versions_key(name) for name in extensions}
    listed |= {row[column] for name in extensions for row in rows[name] for column in
               [f"{target.replace('-', '_')}_file" for target in TARGETS] + [f"logo_{image}" for image in LOGO_IMAGES]
               if row[column]}
    for key in sorted(key for key in uploaded if key.startswith("extensions/") and key not in listed):
        storage.delete(key)
        print(f"{key}: deleted")
    return problems


def main() -> int:
    arguments = sys.argv[1:]
    try:
        match arguments:
            case ["check"] | ["check", _]:
                problems = check(arguments[1] if len(arguments) == 2 else None)
                extensions = load()
                print(f"{sum(len(extension.builds) for extension in extensions.values())} builds of "
                      f"{len(extensions)} extensions")
            case ["add", name, channel, *rest] if sum("=" not in argument for argument in rest) <= 1:
                urls = dict(argument.split("=", 1) for argument in rest if "=" in argument)
                add(name, channel, next((argument for argument in rest if "=" not in argument), None), urls)
                return 0
            case ["publish"]:
                problems = publish(R2())
            case ["publish", "--local", directory]:
                problems = publish(Local(directory))
            case _:
                print(__doc__, file=sys.stderr)
                return 2
    except Invalid as error:
        print(error, file=sys.stderr)
        return 1
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
