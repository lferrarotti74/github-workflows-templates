"""Tests for scripts/cleanup_registry_tags.py. No network access.

Run: python3 -m unittest discover -s tests
"""

import json
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import cleanup_registry_tags as cleanup  # noqa: E402

PATTERN = r"^ubuntu-update-\d{4}-\d{2}-\d{2}$"
FIXTURE = json.loads((ROOT / "tests/fixtures/ghcr_shared_digests.json").read_text())


def day(n):
    return f"ubuntu-update-2026-01-{n:02d}"


def select(tags, keep=1, pattern=PATTERN):
    return cleanup.select_tags(tags, cleanup.compile_pattern(pattern), keep)


def fixture():
    versions = {v["digest"]: {"id": i, "tags": v["tags"]}
                for i, v in enumerate(FIXTURE["versions"])}
    edges = {}
    for digest, manifest in FIXTURE["manifests"].items():
        for source, target in cleanup.manifest_edges(digest, manifest):
            edges.setdefault(source, set()).add(target)
    return versions, edges


class SelectionTest(unittest.TestCase):
    def test_orders_by_date_in_name(self):
        kept, delete = select([day(2), day(10), day(1), day(3)], keep=2)
        self.assertEqual(delete, [day(2), day(1)])
        self.assertEqual(set(kept), {day(10), day(3)})

    def test_protected_tags_survive_a_match_everything_pattern(self):
        tags = ["latest", "buildcache", "v2026.01.01", "v1-2000-01-01", day(1)]
        kept, delete = select(tags, keep=1, pattern=r"^.*$")
        self.assertEqual(delete, [])
        for tag in tags[:4]:
            self.assertEqual(kept[tag], "protected")

    def test_only_full_matches_with_a_valid_date_are_deleted(self):
        tags = [day(9), "x-" + day(1), day(1) + "-rc", "ubuntu-update-2026-13-99"]
        _, delete = select(tags)
        self.assertEqual(delete, [])

    def test_alternation_cannot_escape_the_anchors(self):
        _, delete = select([day(9), day(1) + "-extra"], pattern=r"^ubuntu-update-.{10}|nope$")
        self.assertEqual(delete, [])

    def test_bad_patterns_fail(self):
        for pattern in ("", "  ", None, "ubuntu.*", "^ubuntu", "^($"):
            with self.subTest(pattern=pattern), self.assertRaises(cleanup.CleanupError):
                cleanup.compile_pattern(pattern)


class GhcrPlanTest(unittest.TestCase):
    def setUp(self):
        self.versions, self.edges = fixture()

    def plan(self, keep):
        tags = [t for v in self.versions.values() for t in v["tags"]]
        _, delete = select(tags, keep=keep)
        return cleanup.plan_ghcr(self.versions, self.edges, delete)

    def test_shared_digests_and_children(self):
        items = self.plan(keep=2)  # keeps 01-04 and 01-03
        self.assertEqual(set(items), {
            "idx-old", "idx-oldest", "amd-old", "att-old", "amd-oldest",
            "att-oldest", "arm-shared-between-old"})

    def test_version_shared_with_latest_is_never_deleted(self):
        items = self.plan(keep=1)
        self.assertNotIn("idx-latest", items)
        self.assertNotIn("amd-latest", items)
        self.assertNotIn("amd-shared-with-release", items)
        self.assertNotIn("unrelated-orphan", items)

    def test_child_shared_with_a_kept_index_is_kept(self):
        items = self.plan(keep=3)  # also keeps 01-02, so only 01-01 goes
        self.assertEqual(set(items), {"idx-oldest", "amd-oldest", "att-oldest"})

    def test_parents_are_deleted_before_what_they_reference(self):
        items = self.plan(keep=2)
        for source, targets in self.edges.items():
            for target in targets:
                if source in items and target in items:
                    self.assertLess(items.index(source), items.index(target))
        # the oldest root's own children go before the next root
        self.assertLess(items.index("amd-oldest"), items.index("idx-old"))

    def test_surviving_referrer_protects_its_subject(self):
        self.versions["sig"] = {"id": 99, "tags": ["sha256-abc"]}
        self.edges["sig"] = {"idx-oldest"}
        self.assertNotIn("idx-oldest", self.plan(keep=3))


class FakeRegistries:
    """Stands in for hub.docker.com, api.github.com and ghcr.io."""

    def __init__(self, **faults):
        self.faults = faults
        self.deleted = []
        self.versions, _ = fixture()
        self.tags = [t for v in self.versions.values() for t in v["tags"]]

    def __call__(self, method, url, headers, body):
        def reply(data, status=200, extra=None):
            return status, extra or {}, json.dumps(data).encode()

        if method == "DELETE":
            self.deleted.append(url)
            return reply(None, self.faults.get("delete_status", 204))
        if url.endswith("/v2/auth/token"):
            return reply({"access_token": "jwt"})
        if "hub.docker.com" in url:
            if "page=2" in url:
                if self.faults.get("hub_page_2_error"):
                    return reply({}, 500)
                return reply({"count": len(self.tags), "next": None,
                              "results": [{"name": t} for t in self.tags[3:]]})
            results = self.tags[:3]
            following = None if self.faults.get("hub_truncated") else url + "&page=2"
            return reply({"count": len(self.tags), "next": following,
                          "results": [{"name": t} for t in results]})
        if url.endswith("/users/me"):
            return reply({"type": "User"})
        if "/versions?" in url:
            if self.faults.get("ghcr_list_error"):
                return reply({}, 502)
            items = [{"id": v["id"], "name": d, "metadata": {"container": {"tags": v["tags"]}}}
                     for d, v in self.versions.items()]
            if url.endswith("page=1"):
                return reply(items[:5], extra={"link": '<x>; rel="next"'})
            return reply(items[5:])
        if "/token?" in url:
            return reply({"token": "registry"})
        if "/tags/list" in url:
            return reply({"tags": self.tags + self.faults.get("extra_registry_tags", [])})
        digest = url.rsplit("/", 1)[1]
        if digest == self.faults.get("missing_manifest"):
            return reply({}, 404)
        return reply(FIXTURE["manifests"].get(digest, {}))


def run(fake, **env):
    config = {"IMAGES": "me/app", "TAG_PATTERN": PATTERN, "KEEP": "2",
              "REGISTRIES": "dockerhub,ghcr", "DRY_RUN": "false",
              "DOCKERHUB_USERNAME": "me", "DOCKERHUB_TOKEN": "t", "GITHUB_TOKEN": "g"}
    config.update(env)
    output = []
    http = cleanup.Http(fake, sleep=lambda _: None)
    code = cleanup.run(config, http, output.append)
    return code, "\n".join(output)


class RunTest(unittest.TestCase):
    def test_dry_run_reports_and_deletes_nothing(self):
        for value in ("true", "", "yes"):
            fake = FakeRegistries()
            code, output = run(fake, DRY_RUN=value)
            self.assertEqual((code, fake.deleted), (0, []))
            self.assertIn("Would delete (2)", output)
            self.assertIn("Package versions: would delete | 7", output)

    def test_deletes_only_the_selection(self):
        fake = FakeRegistries()
        code, _ = run(fake)
        self.assertEqual(code, 0)
        hub = [u for u in fake.deleted if "hub.docker.com" in u]
        self.assertEqual([u.split("/")[-2] for u in hub], [day(1), day(2)])
        self.assertEqual(len(fake.deleted) - len(hub), 7)

    def test_incomplete_listing_deletes_nothing(self):
        for fault in ({"hub_page_2_error": True}, {"hub_truncated": True},
                      {"ghcr_list_error": True}, {"extra_registry_tags": ["ghost"]},
                      {"missing_manifest": "idx-new"}):
            with self.subTest(fault=fault):
                fake = FakeRegistries(**fault)
                with self.assertRaises(cleanup.CleanupError):
                    run(fake)
                self.assertEqual(fake.deleted, [])

    def test_empty_pattern_and_bad_keep_delete_nothing(self):
        for env in ({"TAG_PATTERN": ""}, {"KEEP": "0"}, {"KEEP": "-1"}):
            fake = FakeRegistries()
            with self.assertRaises(cleanup.CleanupError):
                run(fake, **env)
            self.assertEqual(fake.deleted, [])

    def test_failed_delete_does_not_delete_what_it_references(self):
        fake = FakeRegistries(delete_status=400)
        code, _ = run(fake, REGISTRIES="ghcr")
        self.assertEqual(code, 1)
        self.assertEqual(len(fake.deleted), 2)  # only the two indexes were tried


class RetryTest(unittest.TestCase):
    def waits(self, status, headers=None, body=b""):
        waited = []
        http = cleanup.Http(lambda *_: (status, headers or {}, body),
                            sleep=waited.append, clock=lambda: 1000)
        http.request("DELETE", "https://api.github.com/x")
        return waited

    def test_server_errors_give_up_quickly(self):
        self.assertEqual(self.waits(500), [1, 2, 4, 8])

    def test_secondary_rate_limit_is_waited_out(self):
        self.assertEqual(sum(self.waits(403, body=b"secondary rate limit")), 3600)

    def test_primary_rate_limit_waits_until_reset(self):
        headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1600"}
        self.assertEqual(self.waits(403, headers)[0], 605)

    def test_permission_error_is_not_retried(self):
        self.assertEqual(self.waits(403), [])


if __name__ == "__main__":
    unittest.main()
