#!/usr/bin/env python3
"""Build the daily leaderboard of the most-starred GitHub repositories by category.

Reads categories.json, writes data/leaderboard.json and README.md.
Uses only the standard library. Set GITHUB_TOKEN to get the higher API limits.
Nothing is written unless every search succeeds, so a bad day keeps the old board.
"""

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "categories.json"
DATA = ROOT / "data" / "leaderboard.json"
README = ROOT / "README.md"

SEARCH_URL = "https://api.github.com/search/repositories"
RAW_URL = "https://raw.githubusercontent.com"
README_NAMES = ("README.md", "readme.md", "README.rst", "README", "Readme.md", ".github/README.md", "docs/README.md")
EXCERPT_LENGTH = 280
MAX_CANDIDATES = 8
SENTENCE_END = re.compile(r"(?<!e\.g)(?<!i\.e)[.!?](?=\s)|[。!?]")
DEFINING_VERBS = "is|are|was|lets|helps|allows|enables|provides|gives|makes|turns|connects|combines"
NOT_ABOUT = re.compile(r"\blicen[sc]ed\b|\balso available\b", re.I)
NOISE = re.compile(
    r"\b(install(ing|ation)?|download|sponsors?|sponsorship|sponsoring|donat\w+|discord|product hunt|licen[sc]ed?|signed|"
    r"live demo|for free|documentation|docs|questions? or|please|see the|from source|this (guide|document|repository))\b", re.I)
ATTEMPTS = 4


# --- GitHub -----------------------------------------------------------------

def search(query):
    """Return the 100 most-starred repositories that match a search query."""
    params = urllib.parse.urlencode({"q": query, "sort": "stars", "order": "desc", "per_page": 100})
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "stars-leaderboard"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(f"{SEARCH_URL}?{params}", headers=headers)

    problem = None
    for attempt in range(ATTEMPTS):
        wait = 5 * (attempt + 1)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                result = json.load(response)
            if not result["incomplete_results"]:
                return result["items"]
            problem = "GitHub returned incomplete results"
        except urllib.error.HTTPError as error:
            problem = f"HTTP {error.code}"
            if error.code in (403, 429):
                wait = rate_limit_wait(error.headers)
            elif error.code < 500:
                break
        except OSError as error:
            problem = str(error)
        if attempt < ATTEMPTS - 1:
            time.sleep(wait)
    raise RuntimeError(f"Search failed for {query!r}: {problem}")


def rate_limit_wait(headers):
    """Seconds until GitHub accepts searches again (its search limit is per minute)."""
    if headers.get("Retry-After"):
        return int(headers["Retry-After"])
    if headers.get("X-RateLimit-Remaining") == "0":
        return min(max(int(headers["X-RateLimit-Reset"]) - time.time(), 0) + 1, 90)
    return 60


def fetch_readme(full_name):
    """Return the README text, or None if there is none or it can't be fetched."""
    names = list(README_NAMES)
    for name in names:
        try:
            with urllib.request.urlopen(f"{RAW_URL}/{full_name}/HEAD/{name}", timeout=30) as response:
                text = response.read().decode("utf-8", errors="replace")
            if name in README_NAMES and re.fullmatch(r"[\w./-]+\.(md|rst)", text.strip()):
                names.insert(names.index(name) + 1, text.strip())  # A symlink arrives as the path it points to.
                continue
            return text
        except urllib.error.HTTPError as error:
            if error.code != 404:
                return None
        except OSError:
            return None
    return None


# --- Ranking ----------------------------------------------------------------

def collect(config):
    """Search every topic, plus the hand-picked repositories. Returns {full_name: repo}."""
    topics = dict.fromkeys(topic for category in config["categories"] for topic in category["topics"])
    pool = {}
    for topic in topics:
        for repo in search(f"topic:{topic}"):
            pool[repo["full_name"]] = repo

    included = [name for category in config["categories"] for name in category["include"]]
    if included:
        for repo in search(" ".join(f"repo:{name}" for name in included)):
            pool[repo["full_name"]] = repo
        found = {name.lower() for name in pool}
        for name in included:
            if name.lower() not in found:
                print(f"warning: {name} was not found; was it renamed?", file=sys.stderr)
    return pool


def choose_category(repo, categories):
    """Pick one category per repository, so that no repository is listed twice.

    A hand-picked category wins. Otherwise it is the one that shares the most topics
    with the repository, and the earlier category wins a tie.
    """
    for category in categories:
        if repo["full_name"].lower() in {name.lower() for name in category["include"]}:
            return category["id"]
    scores = {c["id"]: len(set(c["topics"]) & set(repo["topics"])) for c in categories}
    best = max(scores, key=scores.get)
    return best if scores[best] else None


def rank(pool, config):
    """Return {category id: its top repositories, most stars first}."""
    excluded_topics = set(config["exclude_topics"])
    excluded_repos = {name.lower() for name in config["exclude_repos"]}
    included = {name.lower() for category in config["categories"] for name in category["include"]}
    ranked = {category["id"]: [] for category in config["categories"]}
    for repo in sorted(pool.values(), key=lambda r: (-r["stargazers_count"], r["full_name"])):
        name = repo["full_name"].lower()
        if name in excluded_repos:
            continue
        if name not in included and excluded_topics & set(repo["topics"]):
            continue
        category = choose_category(repo, config["categories"])
        if category and len(ranked[category]) < config["top_n"]:
            ranked[category].append(repo)
    return ranked


# --- README excerpts --------------------------------------------------------

def excerpt(readme, project):
    """Return the README paragraph that best says what the project is, or "" if none does.

    That is the first paragraph near the top that defines the project by name ("Flutter is ..."),
    or else one from the introduction that is not about installing, sponsoring and the like.
    """
    text = readme.replace("\r\n", "\n")
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    text = re.sub(r"^ {0,3}(```|~~~).*?^ {0,3}\1[^\n]*$", "\n\n", text, flags=re.S | re.M)
    text = re.sub(r"<h2\b.*?</h2\s*>", "\n\n## -\n\n", text, flags=re.S | re.I)
    text = re.sub(r"<(h[1-6]|table|details|picture|sub|sup|pre|svg|ul|ol)\b.*?</\1\s*>", "\n\n", text, flags=re.S | re.I)
    text = re.sub(r"</?(p|div|br|hr|center|img)\b[^>]*>", "\n\n", text, flags=re.I)
    text = re.sub(r"</?[a-zA-Z][^>]*>", "", text)
    text = re.sub(r"!\[[^\]]*\](\([^)]*\)|\[[^\]]*\])", "", text)

    candidates = []
    introduction = []
    in_introduction = True
    for block in re.split(r"\n\s*\n", text):
        if re.search(r"^## ", block, flags=re.M):
            in_introduction = False
        clean = whole_sentences(plain_text(block)) if is_prose(block.strip("\n")) else ""
        if len(clean) >= 60:
            candidates.append(shorten(clean))
            if in_introduction and not NOISE.search(clean):
                introduction.append(shorten(clean))

    letters = r"[\W_]*".join(re.findall(r"[a-z0-9]", project.lower()))
    definition = re.compile(rf"^\W*(the )?\b{letters}\b.{{0,60}}?\b({DEFINING_VERBS})\b", re.I)
    defining = [text for text in candidates[:MAX_CANDIDATES] if definition.search(text) and not NOT_ABOUT.search(text)]
    return (defining or introduction or [""])[0]


def whole_sentences(text):
    """Drop a last sentence that only introduces what follows it, and reject text with no full sentence."""
    if text.endswith((":", ":")):
        text = text[:max((m.end() for m in SENTENCE_END.finditer(text)), default=0)]
    return text if SENTENCE_END.search(text + " ") else ""


def is_prose(block):
    first = block.lstrip()
    if not first or re.match(r"(#|>|\||[-*+•]\s|\d+[.)]\s|\.\. |\[!|\[[^\]]+\]:|---|===|:\w+:)", first):
        return False
    if block.startswith(("    ", "\t")) or re.search(r"^\s*([=\-~^#*`]{3,}|\|.*\|)\s*$", block, flags=re.M):
        return False
    # Rows of links, such as language pickers and menus, are mostly link text.
    link_text = sum(len(label) for label in re.findall(r"\[([^\]]*)\]\(", block))
    return link_text <= len(plain_text(block)) / 2 and block.count("|") + block.count("·") + block.count("•") < 3


def plain_text(block):
    text = re.sub(r"\[([^\]]*)\](\([^)]*\)|\[[^\]]*\])", r"\1", block)
    text = re.sub(r"\[([^\]\[]{2,})\]", r"\1", text)
    text = re.sub(r"`([^`<]+?)\s*<[^`>]*>`__?", r"\1", text)
    text = re.sub(r"<?https?://[^\s>]+>?", "", text)
    text = re.sub(r"\*\*|__|``?|(?<!\w)[*_](?=\S)|(?<=\S)[*_](?!\w)", "", text)
    text = re.sub(r"\\([^\w\s])", r"\1", text)
    return " ".join(html.unescape(text).split())


def shorten(text, limit=EXCERPT_LENGTH):
    if len(text) <= limit:
        return text
    end = max((m.end() for m in SENTENCE_END.finditer(text[:limit + 1])), default=0)
    if end >= 60:
        return text[:end]
    return text[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "…"


# --- Output -----------------------------------------------------------------

def build_board(ranked, config, previous, now):
    """Combine today's ranking with the last snapshot from an earlier day."""
    today = now.strftime("%Y-%m-%d")
    old_repos = {repo["name"]: repo for category in previous.get("categories", []) for repo in category["repos"]}
    if previous.get("date") == today:
        baseline = previous["baseline"]  # A second run today still compares with the earlier day.
    elif previous:
        baseline = {"date": previous["date"], "stars": {name: repo["stars"] for name, repo in old_repos.items()}}
    else:
        baseline = None

    repos = [repo for group in ranked.values() for repo in group]
    with ThreadPoolExecutor(max_workers=8) as executor:
        readmes = dict(zip((r["full_name"] for r in repos), executor.map(fetch_readme, (r["full_name"] for r in repos))))

    def entry(position, repo):
        name = repo["full_name"]
        readme = readmes[name]
        return {
            "rank": position,
            "name": name,
            "url": repo["html_url"],
            "stars": repo["stargazers_count"],
            "created": repo["created_at"][:10],
            "language": repo["language"],
            "description": " ".join((repo["description"] or "").split()),
            "readme_excerpt": old_repos.get(name, {}).get("readme_excerpt", "") if readme is None else excerpt(readme, name.split("/")[1]),
        }

    return {
        "date": today,
        "updated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "baseline": baseline,
        "categories": [
            {
                "id": category["id"],
                "name": category["name"],
                "repos": [entry(i, repo) for i, repo in enumerate(ranked[category["id"]], start=1)],
            }
            for category in config["categories"]
        ],
    }


def escape(text):
    """Make text from other repositories safe to put in a Markdown table cell."""
    return re.sub(r"([\\`*_\[\]|~$#])", r"\\\1", html.escape(text, quote=False))


def change(repo, baseline):
    if repo["name"] not in baseline["stars"]:
        return "new"
    return f"{repo['stars'] - baseline['stars'][repo['name']]:+,}"


def render(board):
    baseline = board["baseline"]
    lines = [
        "# GitHub stars leaderboard",
        "",
        "The most-starred GitHub repositories in each category, updated every day.",
        "",
        f"**Last updated:** {board['updated_at'][:16].replace('T', ' ')} UTC",
        "",
        "| Category | Leader | Stars |",
        "| --- | --- | ---: |",
    ]
    for category in board["categories"]:
        if category["repos"]:
            top = category["repos"][0]
            lines.append(f"| [{category['name']}](#{category['id']}) | [{escape(top['name'])}]({top['url']}) | {top['stars']:,} |")

    for category in board["categories"]:
        lines += ["", f'<a id="{category["id"]}"></a>', "", f"## {category['name']}", ""]
        if baseline:
            lines += [
                f"| # | Repository | Stars | Since {baseline['date']} | Created | What it is |",
                "| ---: | --- | ---: | ---: | --- | --- |",
            ]
        else:
            lines += ["| # | Repository | Stars | Created | What it is |", "| ---: | --- | ---: | --- | --- |"]
        for repo in category["repos"]:
            about = escape(shorten(repo["description"]))
            if repo["readme_excerpt"] and repo["readme_excerpt"] != repo["description"]:
                quote = f"<sub><b>From the README:</b> {escape(repo['readme_excerpt'])}</sub>"
                about = f"{about}<br>{quote}" if about else quote
            language = f"<br><sub>{escape(repo['language'])}</sub>" if repo["language"] else ""
            cells = [str(repo["rank"]), f"[{escape(repo['name'])}]({repo['url']}){language}", f"{repo['stars']:,}"]
            if baseline:
                cells.append(change(repo, baseline))
            created = datetime.fromisoformat(repo["created"]).strftime("%b %Y")
            lines.append("| " + " | ".join(cells + [created, about]) + " |")

    lines += [
        "",
        "## How it works",
        "",
        "A [daily job](.github/workflows/update-leaderboard.yml) runs [one script](scripts/update_leaderboard.py), "
        "which searches GitHub by topic, ranks the results by stars and rewrites this page. "
        "The same data is in [data/leaderboard.json](data/leaderboard.json).",
        "",
        "Each repository appears once, in the category that shares the most topics with it. "
        "Reading lists, courses and interview guides are left out. A repository whose owner set no topics "
        "appears only if it is listed by hand.",
        "",
        "Stars are GitHub's own count. They show attention rather than real use, so check the Created column: "
        "a young repository with many stars has gone viral recently.",
        "",
        "To change what is shown, edit [categories.json](categories.json). For each category, `topics` are the GitHub "
        "topics to search and `include` lists repositories to place there by hand. `exclude_topics` and `exclude_repos` "
        "remove repositories, and `top_n` sets the length of each list. This page is generated, so edits made here are "
        "overwritten.",
        "",
    ]
    return "\n".join(lines)


def main():
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    previous = json.loads(DATA.read_text(encoding="utf-8")) if DATA.exists() else {}
    ranked = rank(collect(config), config)
    board = build_board(ranked, config, previous, datetime.now(timezone.utc))
    DATA.parent.mkdir(exist_ok=True)
    DATA.write_text(json.dumps(board, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    README.write_text(render(board), encoding="utf-8")
    print(f"Updated {sum(len(c['repos']) for c in board['categories'])} repositories in {len(board['categories'])} categories.")


if __name__ == "__main__":
    main()
