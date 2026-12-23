#!/usr/bin/env python3
"""Remove old dated container image tags from Docker Hub and GHCR.

Run by .github/workflows/cleanup-registry-tags.yml. Configuration comes from
environment variables. Every registry is listed and planned before anything is
deleted, so an incomplete listing never leads to a deletion.
"""

import base64
import datetime
import heapq
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HUB = "https://hub.docker.com"
API = "https://api.github.com"
GHCR = "https://ghcr.io"

MANIFEST_TYPES = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])

DATE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
MAX_WAIT = 3700  # GitHub rate limits reset within an hour


class CleanupError(Exception):
    pass


# --- Selection -------------------------------------------------------------

def is_protected(tag):
    """Tags that are never deleted, whatever the pattern says."""
    return tag in ("latest", "buildcache") or tag.startswith("v")


def compile_pattern(pattern):
    if not pattern or not pattern.strip():
        raise CleanupError("tag_pattern is empty")
    if not (pattern.startswith("^") and pattern.endswith("$")):
        raise CleanupError("tag_pattern must be anchored with ^ and $")
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise CleanupError(f"tag_pattern is not a valid regex: {exc}") from exc


def tag_date(tag):
    """The last valid YYYY-MM-DD in the tag name, or None."""
    for text in reversed(DATE.findall(tag)):
        try:
            return datetime.date.fromisoformat(text)
        except ValueError:
            continue
    return None


def select_tags(tags, pattern, keep):
    """Split tags into (keep, delete), each {tag: reason} / [tag] newest first."""
    kept, dated = {}, []
    for tag in set(tags):
        if is_protected(tag):
            kept[tag] = "protected"
        elif not pattern.fullmatch(tag):
            kept[tag] = "does not match the pattern"
        elif tag_date(tag) is None:
            kept[tag] = "matches, but has no date"
        else:
            dated.append(tag)
    dated.sort(key=lambda t: (tag_date(t), t), reverse=True)
    for tag in dated[:keep]:
        kept[tag] = "among the newest"
    return kept, dated[keep:]


def closure(start, edges):
    seen, stack = set(), list(start)
    while stack:
        node = stack.pop()
        if node not in seen:
            seen.add(node)
            stack.extend(edges.get(node, ()))
    return seen


def deletion_order(roots, candidates, edges):
    """Sort candidates so that nothing is deleted before what references it.

    roots are oldest first. Each root's manifests, and the leftover indexes that
    share them, stay together, so that an interrupted run leaves little behind.
    Candidates unrelated to any root come last.
    """
    order_key = {}
    for position, root in enumerate(roots):
        group = closure([root], edges)
        sharing = [d for d in candidates.difference(roots)
                   if edges.get(d, set()) & group]
        for digest in closure([root, *sharing], edges):
            order_key.setdefault(digest, position)

    def entry(digest):
        return order_key.get(digest, len(roots)), digest

    parents = dict.fromkeys(candidates, 0)
    for digest in candidates:
        for child in edges.get(digest, set()) & candidates:
            parents[child] += 1
    ready = [entry(d) for d, n in parents.items() if n == 0]
    heapq.heapify(ready)
    ordered = []
    while ready:
        _, digest = heapq.heappop(ready)
        ordered.append(digest)
        for child in edges.get(digest, set()) & candidates:
            parents[child] -= 1
            if parents[child] == 0:
                heapq.heappush(ready, entry(child))
    return ordered


def plan_ghcr(versions, edges, delete_tags, cutoff):
    """Order the package versions to delete.

    versions:    {digest: {"id": int, "tags": [str], "updated": datetime}}
    edges:       {digest: {digests it references}}
    delete_tags: tags selected for deletion, oldest last
    cutoff:      untagged versions newer than this are left alone

    Deleted: versions whose tags are all selected, and untagged leftovers. Kept:
    everything reachable from a kept tag; recent untagged versions, which a
    build may still be about to tag; untagged versions that reference something
    a kept tag reaches; and whatever any of those references.
    """
    selected = set(delete_tags)
    rank = {tag: i for i, tag in enumerate(reversed(delete_tags))}
    roots = {d for d, v in versions.items()
             if v["tags"] and set(v["tags"]) <= selected}
    untagged = {d for d, v in versions.items() if not v["tags"]}
    live = closure(set(versions) - untagged - roots, edges)
    keep = live | {
        d for d in untagged
        if versions[d]["updated"] > cutoff or edges.get(d, set()) & live}
    keep |= set(versions) - untagged - roots
    candidates = set(versions) - closure(keep, edges)
    oldest_first = sorted(roots & candidates,
                          key=lambda d: min(rank[t] for t in versions[d]["tags"]))
    return deletion_order(oldest_first, candidates, edges)


def manifest_edges(digest, manifest):
    """References made by one manifest, as (from, to) pairs."""
    pairs = []
    for child in manifest.get("manifests", []):
        pairs.append((digest, child["digest"]))
        subject = child.get("annotations", {}).get("vnd.docker.reference.digest")
        if subject:
            pairs.append((child["digest"], subject))
    if manifest.get("subject"):
        pairs.append((digest, manifest["subject"]["digest"]))
    return pairs


def parse_time(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


# --- HTTP ------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # never forward credentials to another host


def urllib_transport(method, url, headers, body):
    """Return (status, lower-cased headers, bytes)."""
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=60) as response:
            status, raw, data = response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        status, raw, data = exc.code, exc.headers, exc.read()
    except OSError as exc:
        status, raw, data = 599, {}, str(exc).encode()
    return status, {k.lower(): v for k, v in raw.items()}, data


class Http:
    def __init__(self, transport=urllib_transport, sleep=time.sleep, clock=time.time):
        self.transport, self.sleep, self.clock = transport, sleep, clock

    def request(self, method, url, headers=None, body=None):
        headers = {"User-Agent": "cleanup-registry-tags", **(headers or {})}
        for attempt in range(8):
            status, response, data = self.transport(method, url, headers, body)
            wait = self._retry_wait(status, response, data, attempt)
            # rate limits get longer to clear than server errors
            last = 4 if status >= 500 and status != 429 else 7
            if wait is None or attempt >= last or wait > MAX_WAIT:
                break
            print(f"HTTP {status} from {url}; retrying in {wait:.0f}s", flush=True)
            self.sleep(wait)
        return status, response, data

    def _retry_wait(self, status, headers, data, attempt):
        limited = status == 429 or (status == 403 and (
            "retry-after" in headers
            or headers.get("x-ratelimit-remaining") == "0"
            or b"rate limit" in data.lower()))
        if not limited and status < 500:
            return None
        if "retry-after" in headers:
            return float(headers["retry-after"]) + 1
        if limited and headers.get("x-ratelimit-remaining") == "0":
            return max(float(headers["x-ratelimit-reset"]) - self.clock(), 0) + 5
        # GitHub's secondary limits give no reset time: back off up to an hour
        return min(60.0 * 2 ** attempt, 900) if limited else 2.0 ** attempt

    def json(self, url, headers=None, method="GET", body=None):
        status, response, data = self.request(method, url, headers, body)
        if status != 200:
            raise CleanupError(f"{method} {url} returned HTTP {status}: {data[:200]!r}")
        try:
            return json.loads(data), response
        except ValueError as exc:
            raise CleanupError(f"{method} {url} did not return JSON") from exc


# --- Docker Hub ------------------------------------------------------------

class DockerHub:
    name = "Docker Hub"

    def __init__(self, http, username, secret):
        self.http, self.username, self.secret = http, username, secret
        self.token = None

    def login(self):
        data, _ = self.http.json(
            f"{HUB}/v2/auth/token", {"Content-Type": "application/json"}, "POST",
            json.dumps({"identifier": self.username, "secret": self.secret}).encode())
        self.token = data["access_token"]

    def headers(self):
        if not self.secret:
            return {}  # public repositories can be listed anonymously
        if not self.token:
            self.login()
        return {"Authorization": f"Bearer {self.token}"}

    def list_tags(self, image):
        url = f"{HUB}/v2/namespaces/{image.replace('/', '/repositories/', 1)}/tags?page_size=100"
        names, count = [], None
        while url:
            if not url.startswith(f"{HUB}/"):
                raise CleanupError(f"unexpected pagination URL: {url}")
            status, _, data = self.http.request("GET", url, self.headers())
            if status == 401 and self.token:  # the token is short-lived
                self.token = None
                status, _, data = self.http.request("GET", url, self.headers())
            if status != 200:
                raise CleanupError(f"listing {image} on Docker Hub returned HTTP {status}")
            page = json.loads(data)
            count = page["count"]
            names += [result["name"] for result in page["results"]]
            url = page["next"]
        if len(set(names)) != count:
            raise CleanupError(
                f"Docker Hub listing of {image} is incomplete: "
                f"got {len(set(names))} of {count} tags")
        return names

    def plan(self, image, pattern, keep):
        kept, delete = select_tags(self.list_tags(image), pattern, keep)
        return {"registry": self.name, "image": image, "kept": kept,
                "delete_tags": delete, "items": list(reversed(delete))}

    def delete(self, plan):
        failures = []
        for tag in plan["items"]:
            url = (f"{HUB}/v2/repositories/{plan['image']}/tags/"
                   f"{urllib.parse.quote(tag, safe='')}/")
            status, _, data = self.http.request("DELETE", url, self.headers())
            if status == 401:
                self.token = None
                status, _, data = self.http.request("DELETE", url, self.headers())
            if status in (401, 403):
                failures.append(
                    f"Docker Hub refused to delete {plan['image']}:{tag} (HTTP {status}). "
                    "The token needs the Read, Write, Delete permission.")
                break
            if status not in (200, 202, 204, 404):
                failures.append(f"{plan['image']}:{tag}: HTTP {status} {data[:200]!r}")
        return failures


# --- GHCR ------------------------------------------------------------------

class Ghcr:
    name = "GHCR"

    def __init__(self, http, token, cutoff):
        self.http, self.token, self.cutoff = http, token, cutoff
        self.manifests = {}  # immutable, so safe to cache by (image, digest)

    def api_headers(self):
        return {"Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"}

    def versions_url(self, image):
        owner, package = image.split("/", 1)
        info, _ = self.http.json(f"{API}/users/{owner}", self.api_headers())
        scope = "orgs" if info["type"] == "Organization" else "users"
        return (f"{API}/{scope}/{owner}/packages/container/"
                f"{urllib.parse.quote(package, safe='')}/versions")

    def list_versions(self, url):
        versions, page = {}, 1
        while True:
            batch, headers = self.http.json(
                f"{url}?per_page=100&page={page}", self.api_headers())
            for item in batch:
                versions[item["name"]] = {
                    "id": item["id"], "tags": item["metadata"]["container"]["tags"],
                    "updated": max(parse_time(item["created_at"]),
                                   parse_time(item["updated_at"]))}
            if 'rel="next"' not in headers.get("link", ""):
                return versions
            page += 1

    def registry_headers(self, image):
        basic = base64.b64encode(f"token:{self.token}".encode()).decode()
        data, _ = self.http.json(
            f"{GHCR}/token?scope=repository:{image}:pull",
            {"Authorization": f"Basic {basic}"})
        return {"Authorization": f"Bearer {data['token']}", "Accept": MANIFEST_TYPES}

    def registry_tags(self, image, headers):
        url, tags = f"{GHCR}/v2/{image}/tags/list?n=100", []
        while url:
            data, response = self.http.json(url, headers)
            tags += data["tags"] or []
            match = re.search(r'<([^>]+)>;\s*rel="next"', response.get("link", ""))
            url = urllib.parse.urljoin(url, match.group(1)) if match else None
            if url and not url.startswith(f"{GHCR}/"):
                raise CleanupError(f"unexpected pagination URL: {url}")
        return set(tags)

    def references(self, image, versions):
        headers, edges = None, {}
        for digest in versions:
            if (image, digest) not in self.manifests:
                headers = headers or self.registry_headers(image)
                url = f"{GHCR}/v2/{image}/manifests/{digest}"
                status, _, data = self.http.request("GET", url, headers)
                if status == 401:  # the registry token expired
                    headers = self.registry_headers(image)
                    status, _, data = self.http.request("GET", url, headers)
                if status != 200:
                    raise CleanupError(
                        f"cannot read {image}@{digest} (HTTP {status}), "
                        "so its references are unknown")
                self.manifests[(image, digest)] = json.loads(data)
            for source, target in manifest_edges(digest, self.manifests[(image, digest)]):
                edges.setdefault(source, set()).add(target)
        return edges

    def plan(self, image, pattern, keep):
        url = self.versions_url(image)
        registry_tags = self.registry_tags(image, self.registry_headers(image))
        versions = self.list_versions(url)
        tags = [t for v in versions.values() for t in v["tags"]]
        missing = registry_tags - set(tags)
        if missing:
            raise CleanupError(
                f"GHCR listing of {image} is incomplete: {len(missing)} registry "
                f"tags have no package version, e.g. {sorted(missing)[:3]}")
        kept, delete = select_tags(tags, pattern, keep)
        items = plan_ghcr(versions, self.references(image, versions), delete,
                          self.cutoff)
        removed = {t for d in items for t in versions[d]["tags"]}
        for tag in delete:
            if tag not in removed:
                kept[tag] = "shares a manifest with something that is kept"
        return {"registry": self.name, "image": image, "kept": kept,
                "delete_tags": [t for t in delete if t in removed], "items": items,
                "versions": versions, "url": url}

    def delete(self, plan):
        image, versions = plan["image"], plan["versions"]
        edges = self.references(image, versions)
        failures, blocked = [], set()
        for digest in plan["items"]:
            if digest in blocked:
                continue
            url = f"{plan['url']}/{versions[digest]['id']}"
            status, _, data = self.http.request("DELETE", url, self.api_headers())
            if status not in (204, 404):
                failures.append(f"{image}@{digest}: HTTP {status} {data[:200]!r}")
                blocked |= closure([digest], edges)  # still referenced
                if status in (401, 403):
                    break
                continue
            self.http.sleep(1)  # GitHub asks for a pause between writes
        return failures


# --- Run -------------------------------------------------------------------

def parse_list(text):
    return [item for item in re.split(r"[\s,]+", text or "") if item]


def parse_config(env):
    images = []
    for name in parse_list(env.get("IMAGES")):
        image = re.sub(r"^(docker\.io|ghcr\.io)/", "", name)
        if not re.fullmatch(r"[a-z0-9._-]+(/[a-z0-9._-]+)+", image):
            raise CleanupError(f"invalid image name (expected owner/name): {name}")
        images.append(image)
    registries = parse_list(env.get("REGISTRIES"))
    if not images or not registries:
        raise CleanupError("images and registries must not be empty")
    unknown = set(registries) - {"dockerhub", "ghcr"}
    if unknown:
        raise CleanupError(f"unknown registries: {', '.join(sorted(unknown))}")
    keep = env.get("KEEP", "")
    if not keep.isdigit() or int(keep) < 1:
        raise CleanupError("keep must be a whole number of at least 1")
    # Anything but an explicit "false" is a dry run
    dry_run = env.get("DRY_RUN", "true").lower() != "false"
    return (list(dict.fromkeys(images)), registries,
            compile_pattern(env.get("TAG_PATTERN")), int(keep), dry_run)


def render(plan, dry_run):
    untagged = []
    if "versions" in plan:
        untagged = [d for d in plan["items"] if not plan["versions"][d]["tags"]]
    verb = "Would delete" if dry_run else "Selected for deletion"
    lines = [f"### {plan['registry']}: `{plan['image']}`", "",
             "| | Count |", "|---|---|",
             f"| Tags kept | {len(plan['kept'])} |",
             f"| Tags: {verb.lower()} | {len(plan['delete_tags'])} |"]
    if "versions" in plan:
        lines += [
            f"| Package versions: {verb.lower()} | {len(plan['items'])} |",
            f"| ...of which untagged manifests | {len(untagged)} |"]
    sections = [
        (f"{verb} ({len(plan['delete_tags'])})",
         [f"- `{t}`" for t in plan["delete_tags"]]),
        (f"Kept ({len(plan['kept'])})",
         [f"- `{t}`: {plan['kept'][t]}" for t in sorted(plan["kept"], reverse=True)]),
    ]
    if untagged:
        sections.append((f"Untagged manifests ({len(untagged)})",
                         [f"- `{d}`" for d in untagged]))
    for title, body in sections:
        lines += ["", f"<details><summary>{title}</summary>", "", *body, "", "</details>"]
    return "\n".join(lines) + "\n"


def untagged_cutoff(env):
    days = env.get("UNTAGGED_DAYS", "7")
    if not days.isdigit() or int(days) < 1:
        raise CleanupError("untagged_min_age_days must be a whole number of at least 1")
    now = datetime.datetime.now(datetime.timezone.utc)
    return now - datetime.timedelta(days=int(days))


def build_client(registry, env, http, dry_run):
    if registry == "ghcr":
        if not env.get("GITHUB_TOKEN"):
            raise CleanupError("GITHUB_TOKEN is required for GHCR")
        return Ghcr(http, env["GITHUB_TOKEN"], untagged_cutoff(env))
    user, secret = env.get("DOCKERHUB_USERNAME"), env.get("DOCKERHUB_TOKEN")
    if not dry_run and not (user and secret):
        raise CleanupError("DOCKERHUB_USERNAME and DOCKERHUB_TOKEN are required")
    return DockerHub(http, user, secret if user else None)


def apply_plans(plans, report):
    failures = []
    for client, plan in plans:
        failures += client.delete(plan)
    if failures:
        report("### Failures\n" + "\n".join(f"- {f}" for f in failures))
        return 1
    report("All selected items were deleted.")
    return 0


def run(env, http, report):
    images, registries, pattern, keep, dry_run = parse_config(env)
    clients = [build_client(r, env, http, dry_run) for r in registries]

    def make_plans():
        return [(c, c.plan(image, pattern, keep)) for c in clients for image in images]

    report("## Registry tag cleanup" + (" (dry run, nothing deleted)" if dry_run else ""))
    plans = make_plans()
    for _, plan in plans:
        report(render(plan, dry_run))
    if dry_run:
        return 0

    # A build may have pushed while we were listing: look again before deleting
    fresh = make_plans()
    if [p["items"] for _, p in fresh] != [p["items"] for _, p in plans]:
        raise CleanupError("the registries changed during planning; nothing deleted, run again")
    return apply_plans(fresh, report)


def main():
    def report(text):
        print(text, flush=True)
        path = os.environ.get("GITHUB_STEP_SUMMARY")
        if path:
            with open(path, "a", encoding="utf-8") as summary:
                summary.write(text + "\n")

    try:
        return run(os.environ, Http(), report)
    except (CleanupError, KeyError, ValueError) as exc:
        print(f"::error::{exc!r}" if not isinstance(exc, CleanupError) else f"::error::{exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
