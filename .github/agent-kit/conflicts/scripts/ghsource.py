"""Read-only view of GitHub pull requests. Two sources with one shape:

  RestSource      the REST API with a token (GITHUB_TOKEN); never writes
  FixtureSource   a JSON file, for tests and dry runs

A PR is a dict: number, state ('open' or 'closed'), merged, author, author_is_bot, labels,
updated_at, files (paths, renamed-from paths included), head_ref and head_repo (the head branch and
the repo it lives in, None for a deleted fork), approved (a human approved the head).
Any incomplete answer raises ToolError, so nothing passes on partial data.
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from common import ToolError

PER_PAGE, MAX_PAGES = 100, 30
# GitHub stops listing a PR's files at 3,000.
FILE_LIST_CAP = 3000


def _is_bot(user):
    return (user or {}).get("type") == "Bot" or str((user or {}).get("login", "")).endswith("[bot]")


class FixtureSource:
    def __init__(self, path):
        try:
            with open(path, encoding="utf-8") as handle:
                self.data = json.load(handle)
        except (OSError, ValueError) as error:
            raise ToolError("cannot read GitHub fixture %s: %s" % (path, error))

    def _prs(self, repo):
        repos = self.data.get("repos", {})
        if repo not in repos:
            raise ToolError("fixture has no repo %s" % repo)
        return [self._normal(p) for p in repos[repo].get("prs", [])]

    @staticmethod
    def _normal(pr):
        out = dict(pr)
        out.setdefault("state", "open")
        out.setdefault("merged", False)
        out.setdefault("labels", [])
        out.setdefault("files", [])
        out.setdefault("approved", False)
        out.setdefault("author_is_bot", str(out.get("author", "")).endswith("[bot]"))
        return out

    def open_prs(self, repo):
        return [p for p in self._prs(repo) if p["state"] == "open"]

    def pr(self, repo, number):
        for pr in self._prs(repo):
            if pr["number"] == number:
                return pr
        raise ToolError("PR %s#%d not found" % (repo, number))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # urllib would resend the token to the new host.


class RestSource:
    def __init__(self, token, base_url="https://api.github.com"):
        if not token:
            raise ToolError("no GitHub token (set GITHUB_TOKEN)")
        self.token, self.base = token, base_url.rstrip("/")
        self.opener = urllib.request.build_opener(_NoRedirect)

    def _get(self, path, params=None):
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        request = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json", "Authorization": "Bearer " + self.token,
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "agent-kit-conflicts"})
        try:
            with self.opener.open(request, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, ValueError, OSError) as error:
            raise ToolError("GitHub API %s failed: %s" % (path, error))

    def _pages(self, path, params=None, cap=None):
        items = []
        for page in range(1, MAX_PAGES + 1):
            batch = self._get(path, dict(params or {}, per_page=PER_PAGE, page=page))
            if not isinstance(batch, list):
                raise ToolError("GitHub API %s returned a non-list" % path)
            items.extend(batch)
            if len(batch) < PER_PAGE:
                return items
            if cap and len(items) >= cap:
                raise ToolError("%s has %d+ entries; the list is truncated" % (path, cap))
        raise ToolError("%s has more than %d pages; refusing a partial list" % (path, MAX_PAGES))

    def _files(self, repo, number):
        files = []
        for entry in self._pages("/repos/%s/pulls/%d/files" % (repo, number), cap=FILE_LIST_CAP):
            files.append(entry["filename"])
            if entry.get("previous_filename"):
                files.append(entry["previous_filename"])
        return files

    def _approved(self, repo, raw):
        head = raw["head"]["sha"]
        author = raw["user"]["login"]
        latest = {}
        for review in self._pages("/repos/%s/pulls/%d/reviews" % (repo, raw["number"])):
            user = review.get("user") or {}
            if _is_bot(user) or user.get("login") == author:
                continue
            if review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                latest[user.get("login")] = review
        return any(r["state"] == "APPROVED" and r.get("commit_id") == head for r in latest.values())

    def _shape(self, repo, raw, with_reviews=False):
        return {
            "number": raw["number"], "state": raw["state"], "merged": bool(raw.get("merged_at")),
            "author": raw["user"]["login"], "author_is_bot": _is_bot(raw["user"]),
            "labels": [l["name"] for l in raw.get("labels", [])], "updated_at": raw["updated_at"],
            "files": self._files(repo, raw["number"]),
            "head_ref": raw["head"]["ref"], "head_repo": ((raw["head"].get("repo") or {}).get("full_name")),
            "approved": self._approved(repo, raw) if with_reviews else None,
        }

    def open_prs(self, repo):
        raws = self._pages("/repos/%s/pulls" % repo, {"state": "open"})
        return [self._shape(repo, raw) for raw in raws]

    def pr(self, repo, number):
        return self._shape(repo, self._get("/repos/%s/pulls/%d" % (repo, number)), with_reviews=True)


def make_source(fixture=None):
    fixture = fixture or os.environ.get("CLAIMS_GITHUB_FIXTURE")
    if fixture:
        return FixtureSource(fixture)
    return RestSource(os.environ.get("GITHUB_TOKEN", ""), os.environ.get("GITHUB_API_URL",
                                                                          "https://api.github.com"))
