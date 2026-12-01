#!/usr/bin/env python3
"""Mirror a published GitHub release without rebuilding or replacing it."""
import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

import requests

PART_BYTES = 30 * 1024 * 1024
CHUNK = 1024 * 1024
BRANCHES = ("main", "master")
ROOT = Path(__file__).resolve().parent.parent


class MirrorError(RuntimeError):
    pass


class GiteeRequestError(MirrorError):
    def __init__(self, message, retryable):
        super().__init__(message)
        self.retryable = retryable


def transport_error_types(exc):
    """Report safe exception types/errno, not token-bearing request URLs."""
    claims, pending, seen = [], [exc], set()
    while pending and len(seen) < 10:
        current = pending.pop(0)
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        errno = getattr(current, "errno", None)
        claims.append(type(current).__name__ + (f"[errno={errno}]" if type(errno) is int else ""))
        pending.extend((current.__cause__, current.__context__, getattr(current, "reason", None), *current.args))
    return " -> ".join(claims)


def version(tag):
    if not re.fullmatch(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", tag):
        raise MirrorError(f"not a stable release tag: {tag}")
    return tuple(map(int, tag[1:].split(".")))


def git(path, *args, env=None, allowed=(0,)):
    result = subprocess.run(
        ["git", "-C", str(path), *args], env=env, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if result.returncode not in allowed:
        # Git auth is passed through the environment, never in a URL or CLI argument.
        raise MirrorError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip(), result.returncode


def git_output(path, *args, **kwargs):
    return git(path, *args, **kwargs)[0]


def authenticated_git(repo, token):
    env = os.environ.copy()
    count = int(env.get("GIT_CONFIG_COUNT", "0"))
    basic = base64.b64encode(f"oauth2:{token}".encode()).decode()
    env[f"GIT_CONFIG_KEY_{count}"] = f"http.https://gitee.com/{repo}.git.extraHeader"
    env[f"GIT_CONFIG_VALUE_{count}"] = f"Authorization: Basic {basic}"
    env["GIT_CONFIG_COUNT"] = str(count + 1)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def file_digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def prepare_assets(tag, directory, metadata, scratch):
    v = tag[1:]
    installer = f"LiteratureReader-Setup-{v}-x64.exe"
    wayland = f"LiteratureReader-Wayland-{v}-x86_64.tar.gz"
    required = [installer, wayland, "literature-reader-tern-backend-win-x64.zip",
                "literature-reader-tern-layout-win-x64.zip",
                "literature-reader-tern.json", "literature-reader-tern-layout.json"]
    if metadata.get("tag_name") != tag or metadata.get("draft") or metadata.get("prerelease"):
        raise MirrorError("GitHub metadata is not for the requested published stable release")
    published = {asset["name"]: asset for asset in metadata["assets"]}
    verified = {}
    for name in required:
        path = directory / name
        asset = published.get(name, {})
        size = asset.get("size", 0)
        digest = asset.get("digest", "")
        if (not isinstance(size, int) or size <= 0 or not path.is_file()
                or path.stat().st_size != size or f"sha256:{file_digest(path)}" != digest):
            raise MirrorError(f"{name} does not match the published GitHub asset")
        if name != installer and size >= 100_000_000:
            raise MirrorError(f"{name} exceeds the Gitee attachment size limit")
        verified[name] = (path, size, digest)
    source, size, digest = verified.pop(installer)
    parts = []
    with source.open("rb") as handle:
        for index, chunk in enumerate(iter(lambda: handle.read(PART_BYTES), b""), 1):
            name = f"{installer}.part{index}"
            path = scratch / name
            path.write_bytes(chunk)
            parts.append((name, path, len(chunk), "sha256:" + hashlib.sha256(chunk).hexdigest()))
    extra = [(name, *data) for name, data in verified.items()]
    return (installer, size, digest), parts, extra


class Gitee:
    def __init__(self, repo, tag, token):
        self.web = f"https://gitee.com/{repo}"
        self.api = f"https://gitee.com/api/v5/repos/{repo}"
        self.tag = tag
        self.token = token
        self.session = requests.Session()

    def request(self, method, path, expected, **kwargs):
        try:
            response = self.session.request(method, self.api + path,
                                            params={"access_token": self.token}, **kwargs)
        except requests.RequestException as exc:
            # Exception messages can contain the URL, including the access token.
            raise GiteeRequestError(
                f"Gitee API {method} {path}: {transport_error_types(exc)}",
                isinstance(exc, (requests.Timeout, requests.ConnectionError)),
            ) from None
        if response.status_code not in expected:
            msg = response.text[:300].replace(self.token, "[redacted]")
            raise GiteeRequestError(
                f"Gitee API {method} {path}: HTTP {response.status_code}: {msg}",
                response.status_code in (408, 429, 500, 502, 503, 504),
            )
        return response

    def get_or_create_release(self, commit):
        path = f"/releases/tags/{self.tag}"
        response = self.request("GET", path, (200, 404), timeout=60)
        release = None if response.status_code == 404 else response.json()
        if release is None:
            response = self.request(
                "POST", "/releases", (200, 201), timeout=60,
                data={"tag_name": self.tag, "name": self.tag,
                      "body": f"Mirror of the published GitHub release {self.tag}.",
                      "prerelease": "false", "target_commitish": commit},
            )
            release = response.json()
            if release is None:
                for _ in range(3):
                    time.sleep(2)
                    response = self.request("GET", path, (200, 404), timeout=60)
                    release = None if response.status_code == 404 else response.json()
                    if release is not None:
                        break
        if not isinstance(release, dict) or not release.get("id"):
            raise MirrorError("Gitee did not return release metadata for the requested tag")
        if (release.get("tag_name") != self.tag or release.get("prerelease")
                or release.get("target_commitish") not in (self.tag, commit)):
            raise MirrorError("existing Gitee release does not match the expected tag and commit")
        return release

    def asset_url(self, name):
        return f"{self.web}/releases/download/{self.tag}/{name}"

    def ensure_asset(self, release, name, path, size, digest):
        def attachment_present(metadata):
            existing = [item for item in metadata.get("assets", []) if item.get("name") == name]
            if len(existing) > 1:
                raise MirrorError(f"duplicate existing Gitee attachment: {name}")
            return bool(existing)

        url = self.asset_url(name)
        outcome = "verified existing"
        if not attachment_present(release):
            endpoint = f"/releases/{release['id']}/attach_files"
            for attempt in range(1, 4):
                print(f"uploading {name} ({size} bytes), attempt {attempt}/3", flush=True)
                try:
                    with path.open("rb") as handle:
                        self.request("POST", endpoint, (200, 201),
                                     files={"file": (name, handle)}, timeout=(90, 180))
                except GiteeRequestError as exc:
                    if not exc.retryable:
                        raise MirrorError(f"failed to upload {name}: {exc}") from None
                    print(f"uncertain upload {name}: {exc}; checking the release", flush=True)
                    # A lost response does not prove the upload failed. Wait for
                    # Gitee's attachment listing before sending the bytes again.
                    found = False
                    for delay in (2, 5, 10):
                        time.sleep(delay)
                        current = self.request("GET", f"/releases/{release['id']}", (200,), timeout=(15, 30)).json()
                        if not isinstance(current, dict) or current.get("id") != release["id"] or current.get("tag_name") != self.tag:
                            raise MirrorError(f"could not reconcile the upload of {name}")
                        if attachment_present(current):
                            found = True
                            break
                    if found:
                        outcome = "recovered and verified"
                        break
                    if attempt == 3:
                        raise MirrorError(f"failed to upload {name} after {attempt} attempts: {exc}") from None
                else:
                    outcome = "uploaded and verified"
                    break
        check_public_bytes(url, size, digest)
        print(f"{outcome} {name}", flush=True)
        return url



def check_public_bytes(url, size, digest):
    for attempt in range(4):
        try:
            with requests.get(url, stream=True, timeout=(15, 90),
                              headers={"Cache-Control": "no-cache"}) as response:
                response.raise_for_status()
                got_size, sha = 0, hashlib.sha256()
                for chunk in response.iter_content(CHUNK):
                    got_size += len(chunk)
                    if got_size > size:
                        break
                    sha.update(chunk)
                if got_size == size and "sha256:" + sha.hexdigest() == digest:
                    return
        except requests.RequestException:
            pass
        if attempt < 3:
            time.sleep(2 ** attempt)
    raise MirrorError(f"public download did not match its expected size and SHA-256: {url}")


def remote_refs(root, url, env, *refs):
    return {ref: oid for oid, ref in (
        line.split("\t") for line in git_output(root, "ls-remote", url, *refs, env=env).splitlines()
    )}


def push_tag(root, url, env, tag):
    ref = f"refs/tags/{tag}"
    oid = git_output(root, "rev-parse", "--verify", ref)
    remote = remote_refs(root, url, env, ref).get(ref)
    if remote and remote != oid:
        raise MirrorError(f"Gitee {tag} already exists with a different Git object; refusing to overwrite")
    if not remote:
        git(root, "push", url, f"{ref}:{ref}", env=env)
    if remote_refs(root, url, env, ref).get(ref) != oid:
        raise MirrorError(f"could not verify the Gitee tag {tag}")
    return git_output(root, "rev-parse", "--verify", f"{ref}^{{commit}}")


def prepare_branch(root, checkout, url, env, tag):
    git(root, "clone", "--no-checkout", "--no-local", str(root), str(checkout))
    git(checkout, "config", "user.name", "github-actions[bot]")
    git(checkout, "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    refs = [f"refs/heads/{b}" for b in BRANCHES]
    remote = remote_refs(checkout, url, env, *refs)
    for ref in remote:
        git(checkout, "fetch", "--no-tags", url, f"{ref}:refs/remotes/mirror/{ref.split('/')[-1]}", env=env)
    tips = [f"refs/remotes/mirror/{b}" for b in BRANCHES if f"refs/heads/{b}" in remote]
    def ancestor(a, b):
        return git(checkout, "merge-base", "--is-ancestor", a, b, allowed=(0, 1))[1] == 0
    newest = next((tip for tip in tips if all(ancestor(other, tip) for other in tips)), None)
    if tips and newest is None:
        raise MirrorError("Gitee main and master have diverged; refusing to overwrite either")
    source = f"refs/tags/{tag}^{{commit}}"
    git(checkout, "checkout", "--detach", newest or source)
    manifest = checkout / "gitee-update.json"
    if (newest and manifest.exists()
            and version(json.loads(manifest.read_text(encoding="utf-8"))["tag_name"]) > version(tag)):
        raise MirrorError("refusing to replace a newer Gitee update manifest")
    if newest:
        git(checkout, "merge", "--no-edit", source)


def publish_manifests(checkout, url, env, tag, installer, parts, others, downloads):
    name, size, digest = installer
    manifest = {"tag_name": tag, "draft": False, "prerelease": False, "assets": [{
        "name": name, "state": "uploaded", "size": size,
        "browser_download_url": url.removesuffix(".git") + f"/releases/download/{tag}/{name}",
        "digest": digest,
        "parts": [{"name": p, "size": n, "url": downloads[p]} for p, _, n, _ in parts],
    }]}
    files = {"gitee-update.json": manifest}
    for name, _, size, digest in others:
        if name.startswith("literature-reader-tern-") and name.endswith(".zip"):
            stem = name.removeprefix("literature-reader-").removesuffix(".zip")
            files[f"gitee-{stem}.json"] = {"schema": 1, "version": tag[1:],
                "platform": "win32-x64", "url": downloads[name],
                "sha256": digest.removeprefix("sha256:"), "bytes": size}
    for name, payload in files.items():
        (checkout / name).write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    git(checkout, "add", "--", *files)
    if git(checkout, "diff", "--cached", "--quiet", allowed=(0, 1))[1]:
        git(checkout, "commit", "-m", f"Update the Gitee manifests for {tag}")
    git(checkout, "push", url, *(f"HEAD:refs/heads/{b}" for b in BRANCHES), env=env)
    for name in files:
        path = checkout / name
        check_public_bytes(f"{url.removesuffix('.git')}/raw/master/{name}",
                           path.stat().st_size, f"sha256:{file_digest(path)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--assets", required=True, type=Path)
    parser.add_argument("--github-release", required=True, type=Path)
    parser.add_argument("--repo", default="zhhpan/literature-reader")
    args = parser.parse_args()
    token = os.environ.get("GITEE_TOKEN")
    if not token:
        parser.error("the GITEE_TOKEN environment variable is required")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repo):
        parser.error("invalid repository")
    try:
        version(args.tag)
        url = f"https://gitee.com/{args.repo}.git"
        env = authenticated_git(args.repo, token)
        with tempfile.TemporaryDirectory(prefix="lr-gitee-") as temp:
            scratch = Path(temp)
            installer, parts, others = prepare_assets(
                args.tag, args.assets, json.loads(args.github_release.read_text(encoding="utf-8-sig")), scratch,
            )
            checkout = scratch / "checkout"
            prepare_branch(ROOT, checkout, url, env, args.tag)
            commit = push_tag(ROOT, url, env, args.tag)
            print(f"verified Gitee tag {args.tag} at {commit}", flush=True)
            mirror = Gitee(args.repo, args.tag, token)
            release = mirror.get_or_create_release(commit)
            downloads = {name: mirror.ensure_asset(release, name, path, size, digest)
                         for name, path, size, digest in [*parts, *others]}
            publish_manifests(checkout, url, env, args.tag, installer, parts, others, downloads)
    except (MirrorError, OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"mirror failed: {str(exc).replace(token, '[redacted]')}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
