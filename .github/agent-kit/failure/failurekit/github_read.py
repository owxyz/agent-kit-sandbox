"""Read-only GitHub client and snapshot fetcher for the collector.

Only GET requests exist here, and the code refuses any other method. The token
is sent to api.github.com only; artifact and log downloads redirect to blob
storage, which is fetched without the token. Artifacts are read in memory
with size and member limits and are never extracted to disk.
"""
from __future__ import annotations

import io
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from typing import Any, Callable, Dict, List, Optional, Tuple

API = "https://api.github.com"
Transport = Callable[[str, str, Dict[str, str]], Tuple[int, Dict[str, str], bytes]]
MAX_ZIP_BYTES = 50 * 2 ** 20
MAX_MEMBER_BYTES = 10 * 2 ** 20
MAX_MEMBERS = 200
MAX_LOG_BYTES = 20 * 2 ** 20


class ReadError(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def urllib_transport(method: str, url: str, headers: Dict[str, str]) -> Tuple[int, Dict[str, str], bytes]:
    if method != "GET":
        raise ReadError("read-only client")
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with opener.open(req, timeout=60) as resp:
            return resp.status, dict(resp.headers), resp.read(MAX_ZIP_BYTES + 1)
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read(65536) if exc.fp else b""


class ReadOnlyClient:
    def __init__(self, token: str, repo: str, transport: Transport = urllib_transport, api: str = API):
        if not re.match(r"^[\w.-]+/[\w.-]+$", repo):
            raise ReadError("bad repo name")
        self.token = token
        self.repo = repo
        self.transport = transport
        self.api = api.rstrip("/")

    def _headers(self, url: str) -> Dict[str, str]:
        h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
             "User-Agent": "failure-collector"}
        if urllib.parse.urlsplit(url).netloc == urllib.parse.urlsplit(self.api).netloc:
            h["Authorization"] = "Bearer " + self.token
        return h

    def _get_raw(self, url: str, limit: int = MAX_ZIP_BYTES) -> bytes:
        for _ in range(3):
            status, headers, body = self.transport("GET", url, self._headers(url))
            if status in (301, 302, 303, 307, 308):
                loc = {k.lower(): v for k, v in headers.items()}.get("location")
                if not loc or not loc.startswith("https://"):
                    raise ReadError("bad redirect")
                url = loc
                continue
            if status != 200:
                raise ReadError("GET {} -> {}".format(urllib.parse.urlsplit(url).path, status))
            if len(body) > limit:
                raise ReadError("response too large")
            return body
        raise ReadError("too many redirects")

    def get(self, path: str, **params: Any) -> Any:
        url = "{}/repos/{}/{}".format(self.api, self.repo, path.lstrip("/"))
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return json.loads(self._get_raw(url).decode("utf-8"))

    def paginate(self, path: str, key: Optional[str] = None, max_pages: int = 30, **params: Any) -> List[Any]:
        out: List[Any] = []
        params.setdefault("per_page", 100)
        for page in range(1, max_pages + 1):
            data = self.get(path, page=page, **params)
            items = data.get(key, []) if key else data
            out.extend(items)
            if len(items) < params["per_page"]:
                break
        return out

    def job_log(self, job_id: int) -> Optional[str]:
        try:
            return self._get_raw("{}/repos/{}/actions/jobs/{}/logs".format(self.api, self.repo, int(job_id)),
                                 MAX_LOG_BYTES).decode("utf-8", "replace")
        except ReadError:
            return None

    def artifact_files(self, artifact: Dict[str, Any], wanted: List[str]) -> Dict[str, bytes]:
        return read_zip(self._get_raw(artifact["archive_download_url"]), wanted)


def read_zip(blob: bytes, wanted: List[str]) -> Dict[str, bytes]:
    """Only the named members, with limits. Nothing touches the disk."""
    if len(blob) > MAX_ZIP_BYTES:
        raise ReadError("artifact too large")
    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile:
        raise ReadError("not a zip")
    infos = zf.infolist()
    if len(infos) > MAX_MEMBERS:
        raise ReadError("too many members")
    out = {}
    for info in infos:
        if info.filename not in wanted:
            continue
        if info.file_size > MAX_MEMBER_BYTES:
            raise ReadError("member too large")
        with zf.open(info) as fh:
            data = fh.read(MAX_MEMBER_BYTES + 1)
        if len(data) > MAX_MEMBER_BYTES:
            raise ReadError("member too large")
        out[info.filename] = data
    return out


def run_artifacts(client: ReadOnlyClient, run_id: int, wanted: Dict[str, List[str]]) -> Dict[str, Dict[str, bytes]]:
    """Only this run's artifacts, by the API's own run id. A bad zip reads as empty."""
    out: Dict[str, Dict[str, bytes]] = {}
    for a in client.paginate("actions/runs/{}/artifacts".format(int(run_id)), "artifacts"):
        if a.get("name") in wanted and (a.get("workflow_run") or {}).get("id") == run_id and not a.get("expired"):
            try:
                out[a["name"]] = client.artifact_files(a, wanted[a["name"]])
            except ReadError:
                out[a["name"]] = {}
    return out


def fetch_snapshot(client: ReadOnlyClient, run_id: int, cfg: Dict[str, Any], default_branch: str = "main",
                   extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Everything build_evidence needs, by GET only."""
    cc = cfg.get("collector") or {}
    run = client.get("actions/runs/{}".format(int(run_id)))
    attempt = int(run.get("run_attempt", 1))
    jobs = client.paginate("actions/runs/{}/attempts/{}/jobs".format(run["id"], attempt), "jobs")
    failed = [j for j in jobs if j.get("conclusion") in ("failure", "timed_out", "cancelled")]
    logs = {j["id"]: client.job_log(j["id"]) for j in failed}
    wanted: Dict[str, List[str]] = {}
    for specs in (cc.get("reports") or {}).values():
        for s in specs:
            wanted.setdefault(s["artifact"], []).append(s["file"])
    artifacts = run_artifacts(client, run["id"], wanted)
    prior = []
    for n in range(1, attempt):
        prior.append({"attempt": n, "jobs": client.paginate("actions/runs/{}/attempts/{}/jobs".format(run["id"], n), "jobs")})
    check_runs = client.paginate("commits/{}/check-runs".format(run["head_sha"]), "check_runs")
    snap: Dict[str, Any] = {"repo": client.repo, "run": run, "jobs": jobs, "logs": logs, "artifacts": artifacts,
                            "prior_attempts": prior, "check_runs": check_runs}
    prs = run.get("pull_requests") or []
    if prs:
        n = int(prs[0]["number"])
        pr = client.get("pulls/{}".format(n))
        snap["pr"] = pr
        snap["pr_files"] = client.paginate("pulls/{}/files".format(n))
        snap["pr_commits"] = client.paginate("pulls/{}/commits".format(n))
        snap["pr_reviews"] = client.paginate("pulls/{}/reviews".format(n))
        snap["compare"] = client.get("compare/{}...{}".format(
            urllib.parse.quote(pr["base"]["ref"], safe=""), pr["head"]["sha"]))
    runs = client.get("actions/workflows/{}/runs".format(run["workflow_id"]), branch=default_branch,
                      status="completed", per_page=20).get("workflow_runs", [])
    from .collector import latest_main_run
    main = latest_main_run(runs, run["workflow_id"], default_branch)
    if main:
        mjobs = client.paginate("actions/runs/{}/jobs".format(main["id"]), "jobs")
        mfailed = [j for j in mjobs if j.get("conclusion") in ("failure", "timed_out")]
        snap["main"] = {"run": main, "jobs": mjobs, "logs": {j["id"]: client.job_log(j["id"]) for j in mfailed},
                        "artifacts": run_artifacts(client, main["id"], wanted) if mfailed else {}}
    snap.update(extra or {})
    return snap
