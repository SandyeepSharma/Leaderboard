import io
import sys
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import update_leaderboard as lb

CONFIG = {
    "top_n": 2,
    "exclude_topics": ["awesome-list"],
    "exclude_repos": ["Spam/Repo"],
    "categories": [
        {"id": "ai", "name": "AI", "topics": ["llm", "ai"], "include": ["lab/untagged"]},
        {"id": "web", "name": "Web", "topics": ["react", "css"], "include": []},
    ],
}


def repo(name, stars, *topics):
    return {
        "full_name": name, "stargazers_count": stars, "topics": list(topics),
        "html_url": f"https://github.com/{name}", "language": "Python", "description": "A | B",
        "forks_count": 5, "pushed_at": "2026-01-01T00:00:00Z", "open_issues_count": 3,
        "license": {"spdx_id": "MIT"}, "archived": False, "created_at": "2024-03-09T10:00:00Z",
    }


def pool(*repos):
    return {r["full_name"]: r for r in repos}


def names(ranked):
    return {category: [r["full_name"] for r in repos] for category, repos in ranked.items()}


class RankTest(unittest.TestCase):
    def test_orders_by_stars_and_cuts_to_top_n(self):
        ranked = lb.rank(pool(repo("a/a", 1, "ai"), repo("b/b", 3, "ai"), repo("c/c", 2, "ai")), CONFIG, 2)
        self.assertEqual(names(ranked)["ai"], ["b/b", "c/c"])

    def test_lists_a_repository_once_where_most_topics_match(self):
        ranked = lb.rank(pool(repo("a/a", 1, "ai", "react", "css")), CONFIG, 2)
        self.assertEqual(names(ranked), {"ai": [], "web": ["a/a"]})

    def test_include_and_exclusions(self):
        ranked = lb.rank(pool(
            repo("lab/untagged", 1, "awesome-list", "react", "css"),
            repo("spam/repo", 9, "ai"), repo("x/list", 9, "ai", "awesome-list"), repo("x/other", 9),
        ), CONFIG, 2)
        self.assertEqual(names(ranked), {"ai": ["lab/untagged"], "web": []})


class ExcerptTest(unittest.TestCase):
    def test_skips_badges_headings_and_menus(self):
        readme = """<h1 align="center">Tool</h1>
<p align="center"><img src="x.png"></p>
[![Build](https://b.svg)](https://ci) ![x](y)

# Tool

[Docs](https://d) | [Chat](https://c) | [Blog](https://b)

```sh
This is code. It should never be shown as the summary of the project.
```

**Tool** is a [fast](https://f) search engine that &amp; indexes `files` as you type.
It works offline.
"""
        self.assertEqual(
            lb.excerpt(readme, "tool"),
            "Tool is a fast search engine that & indexes files as you type. It works offline.",
        )

    def test_shortens_to_whole_sentences(self):
        sentence = "This sentence is here to be repeated until the text is far too long. "
        result = lb.excerpt(sentence * 10, "tool")
        self.assertLessEqual(len(result), lb.EXCERPT_LENGTH)
        self.assertTrue(result.endswith("long."))

    def test_prefers_the_paragraph_that_defines_the_project(self):
        readme = """Install the package from the store to always be on the latest version.

We care a lot about speed, and we have been working on it for many years.

My Tool.js is a small library that draws charts in the browser. It supports:
"""
        self.assertEqual(
            lb.excerpt(readme, "my-tool.js"), "My Tool.js is a small library that draws charts in the browser."
        )

    def test_no_prose(self):
        self.assertEqual(lb.excerpt("# Title\n\n- item\n", "tool"), "")


class BoardTest(unittest.TestCase):
    def build(self, stars, previous, day, health=None):
        ranked = lb.rank(pool(repo("a/a", stars, "ai")), CONFIG, 2)
        with mock.patch.object(lb, "fetch_readme", return_value=None), \
                mock.patch.object(lb, "fetch_health", return_value=health or {}):
            return lb.build_board(ranked, CONFIG, previous, datetime(2026, 1, day, tzinfo=timezone.utc))

    def test_change_compares_with_the_last_earlier_day(self):
        first = self.build(100, {}, 1)
        self.assertIsNone(first["baseline"])
        second = self.build(110, first, 2)
        rerun = self.build(115, second, 2)
        self.assertEqual(rerun["baseline"], {"date": "2026-01-01", "stars": {"a/a": 100}})
        self.assertIn("| 115 | +15 | Mar 2024 | A \\| B |", lb.render(rerun))

    def test_rerun_on_the_first_day(self):
        self.assertIsNone(self.build(101, self.build(100, {}, 1), 1)["baseline"])

    def test_keeps_the_old_excerpt_when_the_readme_cannot_be_fetched(self):
        previous = self.build(100, {}, 1)
        previous["categories"][0]["repos"][0]["readme_excerpt"] = "Kept."
        self.assertEqual(self.build(100, previous, 2)["categories"][0]["repos"][0]["readme_excerpt"], "Kept.")

    def test_keeps_the_old_health_values_that_cannot_be_read(self):
        first = self.build(100, {}, 1, {"last_release": "2025-12-01", "contributors": 40})
        second = self.build(100, first, 2, {"last_release": None})
        entry = second["categories"][0]["repos"][0]
        self.assertEqual((entry["last_release"], entry["contributors"], entry["license"]), (None, 40, "MIT"))

    def test_repositories_below_the_board_are_only_followed(self):
        tracked = lb.rank(pool(*(repo(f"a/{n}", n, "ai") for n in range(1, 5))), CONFIG, 3)
        with mock.patch.object(lb, "fetch_readme", return_value=""), mock.patch.object(lb, "fetch_health", return_value={}):
            board = lb.build_board(tracked, CONFIG, {}, datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.assertEqual([r["name"] for r in board["categories"][0]["repos"]], ["a/4", "a/3"])
        self.assertEqual([r["name"] for r in board["categories"][0]["followed"]], ["a/2"])

    def test_escapes_text_from_other_repositories(self):
        self.assertEqual(lb.escape("<img> a|b [x]"), "&lt;img&gt; a\\|b \\[x\\]")


class HealthTest(unittest.TestCase):
    def fetch(self, release, link, contributors=b"[{}]"):
        def urlopen(request, timeout):
            if "releases" in request.full_url:
                if isinstance(release, int):
                    raise urllib.error.HTTPError(request.full_url, release, "", {}, None)
                return self.response(release, {})
            if link is None:
                raise urllib.error.HTTPError(request.full_url, 403, "", {}, None)
            return self.response(contributors, {"Link": link})

        with mock.patch.object(lb.urllib.request, "urlopen", urlopen):
            return lb.fetch_health("a/a")

    def response(self, body, headers):
        response = io.BytesIO(body)
        response.headers = headers
        return response

    def test_reads_release_and_contributor_count(self):
        link = '<https://api.github.com/x?per_page=1&anon=true&page=2>; rel="next", ' \
               '<https://api.github.com/x?per_page=1&anon=true&page=345>; rel="last"'
        self.assertEqual(
            self.fetch(b'{"published_at": "2026-02-03T04:05:06Z"}', link), {"last_release": "2026-02-03", "contributors": 345}
        )

    def test_no_releases_and_a_single_contributor(self):
        self.assertEqual(self.fetch(404, ""), {"last_release": None, "contributors": 1})

    def test_leaves_out_what_cannot_be_read(self):
        self.assertEqual(self.fetch(500, None), {})


class HistoryTest(unittest.TestCase):
    def board(self, date, **stars):
        repos = [{"name": name, "stars": count, "forks": 1} for name, count in stars.items()]
        return {"date": date, "categories": [{"repos": repos}]}

    def test_first_run_starts_from_the_previous_board(self):
        old = self.board("2026-01-01", a=10)
        del old["categories"][0]["repos"][0]["forks"]
        history = lb.update_history({}, old, self.board("2026-01-02", a=12), {})
        self.assertEqual(history, {"dates": ["2026-01-01", "2026-01-02"], "repos": {"a": {"stars": [10, 12], "forks": [None, 1]}}})

    def test_repositories_that_join_leave_or_vanish(self):
        first, second = self.board("2026-01-01", a=10, b=9), self.board("2026-01-02", c=20)
        history = lb.update_history({}, {}, first, {})
        history = lb.update_history(history, first, second, pool(repo("a", 11)))
        self.assertEqual({name: r["stars"] for name, r in history["repos"].items()}, {"a": [10, 11], "b": [9, None], "c": [None, 20]})

    def test_second_run_on_a_day_replaces_its_counts(self):
        first = self.board("2026-01-01", a=10)
        history = lb.update_history(lb.update_history({}, {}, first, {}), first, self.board("2026-01-01", a=13), {})
        self.assertEqual((history["dates"], history["repos"]["a"]["stars"]), (["2026-01-01"], [13]))


if __name__ == "__main__":
    unittest.main()
