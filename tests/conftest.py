import json
import tempfile
from pathlib import Path

import pytest

from reddit_rss_miner import Entry, load_terms

TERMS_CFG = {
    "Things": {"aliases": ["things"], "strong_aliases": ["things 3", "things app", "culturedcode.com"], "search": '"things 3"',
               "require": ["app", "task", "tasks", "todo", "mac", "ios", "todoist", "ticktick", "$"],
               "exclude": ["things to\\b", "things (?:i|you|we|they|like|that|are)\\b",
                           "\\b(?:all|many|some|big|first) things", "^things$", "things\\s*!", "(?:^|[.!?]\\s+)things\\s*\\."]},
    "Obsidian": {"aliases": ["obsidian"], "search": '"obsidian"'},
    "Tana": {"aliases": ["tana"], "search": '"tana"'},
    "Craft": {"aliases": ["craft"], "search": '"craft"'},
}


def post(i, title, body=""):
    return Entry(id=f"t3_{i}", title=title, author="a", url=f"https://www.reddit.com/r/x/comments/{i}/x/", updated="", body=body)


def comment(i, body):
    return Entry(id=f"t1_{i}", title="", author="b", url="u", updated="", body=body)


class FakeClient:
    """Scenario: Things blanks on its first search then returns 3 posts; Tana has none; Craft returns
    20 generic posts plus one shared with Obsidian; Obsidian returns 2. Post k2 is a megathread whose
    comments mention Things; post 'shared' is hit by Craft, Obsidian and Things."""

    def __init__(self, fail_url=None):
        self.calls, self.fetched, self.searched, self.fail_url = {}, [], [], fail_url

    def search(self, sub, q, limit=25, sort="relevance", t="all"):
        self.searched.append((sub, q))
        n = self.calls.get(q, 0)
        self.calls[q] = n + 1
        if "things" in q:
            return iter([] if n == 0 else [post("k1", "Things vs Todoist app"), post("k2", "daily thread"),
                                          post("shared", "Obsidian and the Things app")])
        if "tana" in q:
            return iter([])
        if "craft" in q:
            return iter([post(f"p{i}", f"generic post {i}") for i in range(20)] + [post("shared", "Obsidian and the Things app")])
        if "obsidian" in q:
            return iter([post("b1", "Obsidian vault review"), post("shared", "Obsidian and the Things app")])
        return iter([])

    def comments(self, url):
        self.fetched.append(url)
        if self.fail_url and self.fail_url in url:
            import requests
            raise requests.exceptions.ReadTimeout("simulated timeout")
        if "/k2/" in url:
            return None, [comment(1, "I use the Things app for tasks"), comment(2, "things to avoid!")]
        if "/shared/" in url:
            return None, [comment(3, "obsidian is great")]
        return None, [comment(9, "nothing relevant here")]


@pytest.fixture
def terms(tmp_path):
    p = tmp_path / "terms.json"
    p.write_text(json.dumps(TERMS_CFG))
    return load_terms(p)


@pytest.fixture
def fake():
    return FakeClient()


NO_SLEEP = lambda s: None


# --------------------------------------------------------------------------- archive fakes


def rs(i, ts, title, selftext="", sub="x", score=5, **over):
    """A post record in the archive's shape (bare id, numeric created_utc)."""
    rec = {"id": i, "name": f"t3_{i}", "subreddit": sub, "created_utc": ts, "title": title, "selftext": selftext,
           "author": "alice", "score": score, "num_comments": 3, "is_self": True, "url": f"https://www.reddit.com/r/{sub}/comments/{i}/t/",
           "permalink": f"/r/{sub}/comments/{i}/t/", "link_flair_text": None, "author_flair_text": None,
           "retrieved_on": int(ts) + 40 * 3600}
    rec.update(over)
    return rec


def rc(i, ts, link, body, sub="x", parent=None, score=2, **over):
    rec = {"id": i, "name": f"t1_{i}", "subreddit": sub, "created_utc": ts, "link_id": f"t3_{link}",
           "parent_id": parent or f"t3_{link}", "body": body, "author": "bob", "score": score,
           "author_flair_text": None, "retrieved_on": int(ts) + 40 * 3600}
    rec.update(over)
    return rec


class ArchiveResp:
    def __init__(self, status=200, payload=None, headers=None):
        self.status_code, self._payload, self.headers = status, payload, headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeArchive:
    """A requests.Session stand-in that answers like the Arctic Shift API from in-memory records.

    ``inclusive`` switches whether ``after`` includes its own second: the real API's choice is not
    documented, so the client must be right either way. ``fail_after`` makes every call past the
    Nth return HTTP 530, the error the real service gave on the day this was written."""

    def __init__(self, posts=(), comments=(), inclusive=False, fail_after=None, envelope=True):
        self.posts, self.comments = list(posts), list(comments)
        self.inclusive, self.fail_after, self.envelope = inclusive, fail_after, envelope
        self.calls, self.headers = [], {}

    def get(self, url, params=None, timeout=None):
        params = dict(params or {})
        self.calls.append((url, params))
        if self.fail_after is not None and len(self.calls) > self.fail_after:
            return ArchiveResp(530, None)
        path = url.split(".com", 1)[1]
        pool = self.posts if "/posts/" in path else self.comments
        if path.endswith("/ids"):
            wanted = set(params["ids"].split(","))
            data = [r for r in pool if r["id"] in wanted]
        else:
            data = [r for r in pool if self._keep(r, params)]
            data.sort(key=lambda r: (r["created_utc"], r["id"]), reverse=params.get("sort") == "desc")
            data = data[:int(params.get("limit", 25))]
        return ArchiveResp(200, {"data": data} if self.envelope else data)

    def _keep(self, r, p):
        if p.get("subreddit") and r["subreddit"].lower() != p["subreddit"].lower():
            return False
        if p.get("link_id") and r.get("link_id") != f"t3_{p['link_id']}":
            return False
        if p.get("after") is not None and not (r["created_utc"] >= p["after"] if self.inclusive else r["created_utc"] > p["after"]):
            return False
        if p.get("before") is not None and not r["created_utc"] < p["before"]:
            return False
        if p.get("query") and not all(w.lower() in (r.get("title", "") + " " + r.get("selftext", "")).lower() for w in p["query"].split()):
            return False
        return True


def archive_client(fake):
    from reddit_rss_miner import ArchiveTransport, ArcticShiftClient
    return ArcticShiftClient(ArchiveTransport(session=fake, sleep=lambda s: None), clock=lambda: 2_000_000_000)
