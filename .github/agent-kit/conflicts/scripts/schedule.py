"""P3.6 scheduling: hotspots (files that changed often in recent history) and
splitting planned tasks into waves whose file sets don't overlap.

On hotspots agents run one at a time: within one hotspot group (a directory at
`hotspot_group_depth`), at most one active claim may touch a hotspot.
"""
import collections

from common import now_utc, paths_overlap


def hotspots(git, cfg, rev="HEAD", now=None):
    days, minimum = cfg["claims"]["hotspot_days"], cfg["claims"]["hotspot_min_commits"]
    now = now or now_utc()
    # --since stops walking at the first older commit; --since-as-filter checks every commit.
    since = "--since-as-filter=@%d" % int(now.timestamp() - days * 86400)
    raw = git.out("log", rev, "--no-merges", "--format=", "--name-only", since)
    counts = collections.Counter(line for line in raw.splitlines() if line.strip())
    return {path: n for path, n in counts.items() if n >= minimum}


def group_of(cfg, path):
    depth = cfg["claims"]["hotspot_group_depth"]
    parts = path.rstrip("/").split("/")
    return "/".join(parts[:depth]) + "/" if len(parts) > depth else "/"


def hotspot_groups(cfg, paths, hot):
    """Hotspot groups these claim paths touch."""
    groups = set()
    for path in paths:
        for spot in hot:
            if paths_overlap(path, spot):
                groups.add(group_of(cfg, spot))
    return groups


def _overlap(a, b):
    return sorted({x for x in a for y in b if paths_overlap(x, y)})


def plan_waves(cfg, tasks, hot, split=False):
    """tasks: [{"id", "paths"}]. Returns {"waves": [[ids]], "overlaps": [...], "split": {...}}.

    With split, files shared by two tasks move to a new prerequisite task, so no two
    tasks share a file. Waves are filled greedily, hotspot tasks first."""
    tasks = [dict(t, paths=list(t["paths"])) for t in tasks]
    overlaps = []
    for i, a in enumerate(tasks):
        for b in tasks[i + 1:]:
            shared = _overlap(a["paths"], b["paths"])
            if shared:
                overlaps.append({"tasks": [a["id"], b["id"]], "paths": shared})
    created = {}
    if split and overlaps:
        shared_paths = sorted({p for o in overlaps for p in o["paths"]})
        for task in tasks:
            task["paths"] = [p for p in task["paths"]
                             if not any(paths_overlap(p, s) for s in shared_paths)]
        created = {"id": "shared-first", "paths": shared_paths,
                   "why": "files more than one task needs; done first, alone"}
        tasks.insert(0, dict(created, before_all=True))
    for task in tasks:
        task["groups"] = hotspot_groups(cfg, task["paths"], hot)
    waves = []
    if created:
        waves.append([tasks.pop(0)])
    order = sorted(tasks, key=lambda t: (-len(t["groups"]), -len(t["paths"]), str(t["id"])))
    for task in order:
        for wave in waves[1 if created else 0:]:
            if all(not _overlap(task["paths"], other["paths"]) and not (task["groups"] & other["groups"])
                   for other in wave):
                wave.append(task)
                break
        else:
            waves.append([task])
    return {"waves": [[t["id"] for t in wave] for wave in waves], "overlaps": overlaps,
            "split": created or None}
