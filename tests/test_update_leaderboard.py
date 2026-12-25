import sys
import unittest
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
        "created_at": "2024-03-09T10:00:00Z",
    }


def pool(*repos):
    return {r["full_name"]: r for r in repos}


def names(ranked):
    return {category: [r["full_name"] for r in repos] for category, repos in ranked.items()}


class RankTest(unittest.TestCase):
    def test_orders_by_stars_and_cuts_to_top_n(self):
        ranked = lb.rank(pool(repo("a/a", 1, "ai"), repo("b/b", 3, "ai"), repo("c/c", 2, "ai")), CONFIG)
        self.assertEqual(names(ranked)["ai"], ["b/b", "c/c"])

    def test_lists_a_repository_once_where_most_topics_match(self):
        ranked = lb.rank(pool(repo("a/a", 1, "ai", "react", "css")), CONFIG)
        self.assertEqual(names(ranked), {"ai": [], "web": ["a/a"]})

    def test_include_and_exclusions(self):
        ranked = lb.rank(pool(
            repo("lab/untagged", 1, "awesome-list", "react", "css"),
            repo("spam/repo", 9, "ai"), repo("x/list", 9, "ai", "awesome-list"), repo("x/other", 9),
        ), CONFIG)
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
    def build(self, stars, previous, day):
        ranked = lb.rank(pool(repo("a/a", stars, "ai")), CONFIG)
        with mock.patch.object(lb, "fetch_readme", return_value=None):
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

    def test_escapes_text_from_other_repositories(self):
        self.assertEqual(lb.escape("<img> a|b [x]"), "&lt;img&gt; a\\|b \\[x\\]")


if __name__ == "__main__":
    unittest.main()
