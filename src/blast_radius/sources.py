"""Fetch source archives on the host.

The host only downloads and checksums. It never unpacks or runs anything it
fetched; that happens inside the sandbox.
"""
import gzip
import hashlib
import json
import platform
import re
import shutil
import tarfile
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

UV_VERSION = "0.14.0"
UV_WHEELS = {
    "x86_64": (
        "https://files.pythonhosted.org/packages/82/2e/71128f4d8235d7d82560f0c9ab305f26880a2122e4402f464dff7aae14f1/uv-0.14.0-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.whl",
        "db600d1278ae358b79cad74f956e1e147a9d234303dbf67c2749bb9f0446bb66"),
    "aarch64": (
        "https://files.pythonhosted.org/packages/c3/9c/539451da25a0501c0512317f41678d73a97601e29693ea0737a4b3967c24/uv-0.14.0-py3-none-manylinux2014_aarch64.manylinux_2_17_aarch64.musllinux_1_1_aarch64.whl",
        "8e0f49f43a6b8dffa1101e53543e751f8ef2b89e2554b820dfd556bc4a4ae3c3"),
}


class SourceError(RuntimeError):
    pass


def _open(url):
    request = urllib.request.Request(url, headers={"User-Agent": "package-downloader"})
    try:
        return urllib.request.urlopen(request, timeout=60)
    except OSError as exc:
        raise SourceError(f"could not fetch {url}: {exc}") from exc


def download(url, dest, sha256=None):
    digest = hashlib.sha256()
    with _open(url) as reply, open(dest, "wb") as out:
        while chunk := reply.read(1 << 16):
            digest.update(chunk)
            out.write(chunk)
    if sha256 and digest.hexdigest() != sha256:
        raise SourceError(f"{url} does not match its published checksum")
    return digest.hexdigest()


def pypi_release(name, version):
    with _open(f"https://pypi.org/pypi/{name}/{version}/json") as reply:
        files = json.load(reply)["urls"]
    if not files:
        raise SourceError(f"{name} {version} has no files on PyPI")
    return files


def just_after_releases(name, versions):
    """A cutoff date that admits these releases and nothing published later.

    The old version can be the later one, when it is a backport.
    """
    uploaded = max(datetime.fromisoformat(f["upload_time_iso_8601"])
                   for version in versions for f in pypi_release(name, version))
    return (uploaded + timedelta(seconds=1)).isoformat()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def pack_directory(directory, dest, root):
    """Pack a local directory the same way every time."""
    def clean(info):
        parts = Path(info.name).parts
        if any(p in ("__pycache__", ".git", ".venv") for p in parts):
            return None
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        info.mtime = 0
        return info

    with open(dest, "wb") as raw, gzip.GzipFile("", "wb", fileobj=raw, mtime=0) as zipped, \
            tarfile.open(fileobj=zipped, mode="w") as tar:
        tar.add(directory, arcname=root, filter=clean)


def _local(path, dest_dir, root):
    path = Path(path)
    dest = dest_dir / (f"{root}.tar.gz" if path.is_dir() else path.name)
    if path.is_dir():
        pack_directory(path, dest, root)
    else:
        shutil.copyfile(path, dest)
    return dest.name, hashlib.sha256(dest.read_bytes()).hexdigest()


def fetch_dependent(source, dest_dir):
    """Put the dependent's source archive in dest_dir. Returns (filename, sha256)."""
    if "path" in source:
        return _local(source["path"], dest_dir, "dependent")
    if "github" in source:
        url = f"https://codeload.github.com/{source['github']}/tar.gz/{source['commit']}"
        return "dependent.tar.gz", download(url, dest_dir / "dependent.tar.gz")
    for f in pypi_release(source["pypi"], source["version"]):
        if f["packagetype"] == "sdist":
            filename = "dependent.zip" if f["filename"].endswith(".zip") else "dependent.tar"
            return filename, download(f["url"], dest_dir / filename, f["digests"]["sha256"])
    raise SourceError(f"{source['pypi']} {source['version']} has no source archive on PyPI")


def tagged_commit(links, name, version):
    """The GitHub repository a package names, and the commit it tagged for this version, or None."""
    order = sorted(links, key=lambda label: (not re.search("source|repo|code|github", label, re.IGNORECASE), label))
    for label in order:
        match = re.match(r"https?://(?:www\.)?github\.com/([\w-]+/[\w.-]+)", str(links[label]), re.ASCII)
        if match and not match[1].startswith("sponsors/"):
            break
    else:
        return None
    repository = match[1].removesuffix(".git")
    try:
        # What "git ls-remote" asks for. A line is a length, a commit and a name.
        with _open(f"https://github.com/{repository}/info/refs?service=git-upload-pack") as reply:
            answer = reply.read(32 * 1024 * 1024).decode(errors="replace")
    except (SourceError, OSError):
        return None
    tags = {tag: commit for commit, tag in re.findall(r"([0-9a-f]{40}) refs/tags/(\S+)", answer)}
    for tag in (f"v{version}", version, f"{name}-{version}", f"{name}-v{version}", f"{name}@{version}",
                f"{name}/v{version}", f"{name}=={version}", f"release-{version}", f"release/{version}"):
        if tag in tags:
            return repository, tags.get(tag + "^{}", tags[tag])  # an annotated tag points to its commit
    return None


def library_requirement(name, version, dest_dir):
    """The pin for one side, copying a local build into dest_dir if there is one."""
    if isinstance(version, str):
        return f"{name}=={version}", None
    dest_dir.mkdir()
    dest_dir.chmod(0o755)
    filename, digest = _local(version["path"], dest_dir, "library")
    return f"{name} @ file:///input/{dest_dir.name}/{filename}", digest


def fetch_uv(dest):
    try:
        url, sha256 = UV_WHEELS[platform.machine()]
    except KeyError:
        raise SourceError(f"unsupported machine type {platform.machine()}") from None
    wheel = dest.with_suffix(".whl")
    download(url, wheel, sha256)
    with zipfile.ZipFile(wheel) as z:
        dest.write_bytes(z.read(f"uv-{UV_VERSION}.data/scripts/uv"))
    wheel.unlink()
