#!/usr/bin/env python3
"""Runs one agent task in one fresh container (P1.1).

Each task gets its own internal network with no route out, its own proxy and
gateway, and a container that is deleted afterwards. Nothing is reused between
tasks.

Exit codes: the agent's own, or 3 if the agent flagged a human (P2.8) or the
task ran out of time (the runner flags it), or 2 if the sandbox could not be
set up. The summary's `outcome` says which: done, flagged, timed-out or failed.

With --check-base, the runner also checks the agent's final head after it exits
(LC-10, post_check.py) and puts the result in the summary and the task's ledger
record as `local_check`. The agent then gets a writable /records folder, where
make pre-push logs each of its runs (PREPUSH_RUN_LOG), and the record lists them.

With --claims (G1.2), the same container stays up for two invocations: the agent
writes plan.json and stops, the runner claims those paths with a token held
outside the container, then a second invocation implements. A refused claim
ends the task with a runner flag. The agent never holds the claims-store token.
"""
import argparse
import json
import os
import re
import secrets as secrets_module
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "escalation"))

import gateway as gateway_module  # noqa: E402
import flag_ledger  # noqa: E402
import post_check  # noqa: E402
import snapshot as snapshot_module  # noqa: E402
import claims_run  # noqa: E402

CONTROL_IMAGE = "runtime-control:dev"
PROXY_PORT = 3128
LOOPBACK = ("localhost", "127.0.0.1", "::1")
EXIT_FLAGGED = 3
EXIT_SETUP = 2
EXIT_TIMEOUT = 124
# The summary keeps at most this many refused hosts, so a looping agent can't grow it.
MAX_DENIED_HOSTS = 20
TASK_ID = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
HARDENING = [
    "--cap-drop=ALL", "--security-opt=no-new-privileges", "--read-only", "--init",
]


class SandboxError(Exception):
    pass


def docker(*args, **kwargs):
    kwargs.setdefault("capture_output", True)
    kwargs.setdefault("text", True)
    return subprocess.run(["docker"] + list(args), **kwargs)


def must(*args, **kwargs):
    result = docker(*args, **kwargs)
    if result.returncode:
        raise SandboxError("docker {} failed: {}".format(args[0], result.stderr.strip()[:500]))
    return result


class Sandbox:
    """Network, proxy and gateway for one task, removed on exit."""

    def __init__(self, task_id, image, allowlist, model_key=None, github_token=None,
                 repo=None, gateway_config=None, memory="4g", cpus="2", pids=512,
                 workspace_size="4g", control_image=CONTROL_IMAGE, allow_unpinned=False,
                 extra_env=None, upstream_ca_pem=None, task_scope=None,
                 mentions=(), link_hosts=None, canaries=(), agent=None, task_dir=None, records_dir=None,
                 conflicts_dir=None):
        if not TASK_ID.match(task_id):
            raise SandboxError("task id must match " + TASK_ID.pattern)
        if "@sha256:" not in image and not allow_unpinned:
            raise SandboxError("agent image must be pinned by digest: " + image)
        if github_token and not repo:
            raise SandboxError("a GitHub token needs --repo, so its use can be limited")
        if task_scope is not None and not repo:
            raise SandboxError("a task scope needs --repo")
        if gateway_config is None:
            try:
                gateway_config = gateway_module.build_config(
                    repo or "none/none", extra_ca_pem=upstream_ca_pem, scope=task_scope,
                    mentions=mentions,
                    link_hosts=gateway_module.DEFAULT_LINK_HOSTS + tuple(link_hosts or ()),
                    task_id=task_id, agent=agent,
                )
            except ValueError as exc:
                raise SandboxError(str(exc))
        elif task_scope is not None:
            raise SandboxError("give the task scope in gateway_config, not both")
        self.task_id = task_id
        self.image = image
        self.allowlist = allowlist
        self.secrets = {"model": model_key or "", "github": github_token or ""}
        # Strings planted for this task; a post containing one is refused (GA-12).
        self.secrets["canaries"] = list(canaries)
        self.gateway_config = gateway_config
        self.limits = (memory, cpus, str(pids), workspace_size)
        self.control_image = control_image
        self.extra_env = extra_env or {}
        # Task files (task.md, snapshot.md), mounted read-only at /task (GA-13).
        self.task_dir = os.path.abspath(task_dir) if task_dir else None
        # LC-10: a folder the agent can write, at /records, for make pre-push's log of its own runs.
        self.records_dir = os.path.abspath(records_dir) if records_dir else None
        # G1.2: conflicts scripts, read-only, so the runner can install the pre-push hook in the container.
        self.conflicts_dir = os.path.abspath(conflicts_dir) if conflicts_dir else None
        self.agent_running = False
        suffix = secrets_module.token_hex(4)
        stem = "agent-{}-{}".format(task_id, suffix)
        self.internal_network = stem + "-int"
        self.egress_network = stem + "-egress"
        self.proxy_name = stem + "-proxy"
        self.gateway_name = stem + "-gateway"
        self.agent_name = stem + "-agent"
        self._gateway_process = None
        # Set when the runner, not the agent, ended the task (its exit code alone can't say).
        self.timed_out = False

    def __enter__(self):
        try:
            self.start_infrastructure()
        except BaseException:
            self.teardown()
            raise
        return self

    def __exit__(self, *exc):
        self.teardown()

    def start_infrastructure(self):
        must("network", "create", "--internal", self.internal_network)
        must("network", "create", self.egress_network)
        control = HARDENING + ["--pids-limit=256", "--memory=512m"]
        must(
            "run", "-d", "--name", self.proxy_name,
            "--network", "name={},alias=egress-proxy".format(self.internal_network),
            "--network", self.egress_network,
            "-e", "EGRESS_ALLOWLIST=" + json.dumps(self.allowlist), *control,
            self.control_image, "python", "/opt/sandbox/egress_proxy.py",
        )
        # -i with a pipe delivers the credentials on stdin, so `docker inspect`
        # of the gateway shows no secret either.
        self._gateway_process = subprocess.Popen(
            ["docker", "run", "-i", "--name", self.gateway_name,
             "--network", "name={},alias=gateway".format(self.internal_network),
             "--network", self.egress_network,
             "-e", "GATEWAY_CONFIG=" + json.dumps(self.gateway_config), *control,
             self.control_image, "python", "/opt/sandbox/gateway.py"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self._gateway_process.stdin.write((json.dumps(self.secrets) + "\n").encode())
        self._gateway_process.stdin.close()
        self._wait_ready(self.proxy_name)
        self._wait_ready(self.gateway_name)

    def _wait_ready(self, name):
        deadline = time.time() + 30
        while time.time() < deadline:
            if '"event": "ready"' in docker("logs", name).stdout:
                return
            time.sleep(0.2)
        raise SandboxError(name + " did not become ready")

    def agent_env(self):
        proxy = "http://egress-proxy:{}".format(PROXY_PORT)
        # Loopback stays inside the agent's own container, so it skips the proxy too. Otherwise a test
        # that starts a server on 127.0.0.1 and calls it is sent to the egress proxy, which refuses
        # loopback, and passes in CI but fails or stalls here: pilot run 46646440883 (2026-12-01) had
        # 206 refused requests to 127.0.0.1 and timed out. The proxy still refuses loopback itself.
        no_proxy = ",".join(("gateway",) + LOOPBACK)
        env = {
            "HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy, "https_proxy": proxy,
            "NO_PROXY": no_proxy, "no_proxy": no_proxy,
            "HOME": "/workspace/.home",
            "ANTHROPIC_BASE_URL": "http://gateway:8080",
            "ANTHROPIC_API_KEY": "held-by-gateway",
            "GITHUB_API_URL": "http://gateway:8082",
            "FLAG_FOR_HUMAN_URL": "http://gateway:8083/flag",
            "AGENT_TASK_ID": self.task_id,
            # Git rewrites GitHub URLs to the gateway with no credential to store.
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "url.http://gateway:8081/.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://github.com/",
            "GIT_CONFIG_KEY_1": "credential.helper",
            "GIT_CONFIG_VALUE_1": "",
            "GIT_TERMINAL_PROMPT": "0",
            # npm's update check calls registry.npmjs.org, which egress denies (GA-26 task 1).
            "NPM_CONFIG_UPDATE_NOTIFIER": "false",
            "NO_UPDATE_NOTIFIER": "1",
        }
        if self.records_dir:
            env["PREPUSH_RUN_LOG"] = "/records/" + post_check.RUN_LOG
        env.update(self.extra_env)
        return env

    def create_agent(self, command):
        memory, cpus, pids, workspace = self.limits
        env_args = []
        for key, value in self.agent_env().items():
            env_args += ["-e", "{}={}".format(key, value)]
        must(
            "create", "--name", self.agent_name, "--network", self.internal_network,
            "--memory", memory, "--cpus", cpus, "--pids-limit", pids,
            "--tmpfs", "/workspace:rw,exec,uid=1000,gid=1000,size=" + workspace,
            "--tmpfs", "/tmp:rw,exec,size=1g", "--workdir", "/workspace",
            "--user", "1000:1000", *HARDENING, *self.task_mount(), *env_args, self.image, *command,
        )
        return self.agent_name

    def task_mount(self):
        mounts = []
        for folder in (self.task_dir, self.records_dir, self.conflicts_dir):
            if folder and ("," in folder or "=" in folder):
                raise SandboxError("a mounted folder's path can't hold ',' or '=': " + folder)
        if self.task_dir:
            mounts += ["--mount", "type=bind,src={},dst=/task,readonly".format(self.task_dir)]
        if self.records_dir:
            mounts += ["--mount", "type=bind,src={},dst=/records".format(self.records_dir)]
        if self.conflicts_dir:
            mounts += ["--mount", "type=bind,src={},dst=/opt/conflicts,readonly".format(self.conflicts_dir)]
        return mounts

    def run_agent(self, command, timeout=3600):
        """Run the task to completion and return (exit code, combined output)."""
        self.create_agent(command)
        try:
            result = docker("start", "-a", self.agent_name, timeout=timeout)
            return result.returncode, result.stdout + result.stderr
        except subprocess.TimeoutExpired:
            docker("rm", "-f", self.agent_name)
            self.timed_out = True
            return EXIT_TIMEOUT, "task timed out after {}s".format(timeout)

    def start_keepalive(self):
        """Create and start the agent container with a long-lived PID so two invocations can share it."""
        self.create_agent(["sleep", "infinity"])
        must("start", self.agent_name)
        self.agent_running = True
        return self.agent_name

    def exec_agent(self, command, timeout=3600):
        """Run one command in the live agent container and return (exit code, combined output)."""
        if not self.agent_running:
            raise SandboxError("the agent container is not running")
        try:
            result = docker("exec", "-w", "/workspace", self.agent_name, *command, timeout=timeout)
            return result.returncode, result.stdout + result.stderr
        except subprocess.TimeoutExpired:
            docker("rm", "-f", self.agent_name)
            self.agent_running = False
            self.timed_out = True
            return EXIT_TIMEOUT, "task timed out after {}s".format(timeout)

    def copy_from_agent(self, container_path, host_path):
        result = docker("cp", "{}:{}".format(self.agent_name, container_path), host_path)
        return result.returncode == 0

    def _events(self, name):
        events = []
        for line in docker("logs", name).stdout.splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
        return events

    def proxy_events(self):
        return self._events(self.proxy_name)

    def gateway_events(self):
        return self._events(self.gateway_name)

    def flags(self):
        return [e["flag"] for e in self.gateway_events() if e.get("event") == "flag"]

    def opened_pr(self):
        """The PR number the agent opened during this task, if the gateway read one."""
        numbers = [e.get("pr") for e in self.gateway_events() if e.get("event") == "task-pr"]
        return numbers[-1] if numbers else None

    def model_usage(self):
        """Per-call token usage the gateway logged (GA-14), and the task's totals."""
        calls = [{key: e.get(key) for key in ("model", "status", "unread") + gateway_module.USAGE_KEYS}
                 for e in self.gateway_events() if e.get("event") == "model-usage"]
        totals = {key: sum(call.get(key) or 0 for call in calls) for key in gateway_module.USAGE_KEYS}
        totals["calls"] = len(calls)
        totals["unread_calls"] = sum(1 for call in calls if call.get("unread"))
        return calls, totals

    def gateway_problems(self):
        """Counts of upstream errors (route:exception type) and refusals (by reason).

        Only the gateway's own labels, never request text, so they're safe to print.
        """
        errors, denied = {}, {}
        for event in self.gateway_events():
            if event.get("event") == "gateway-error":
                key = "{}:{}".format(event.get("route"), event.get("error"))
                errors[key] = errors.get(key, 0) + 1
            elif event.get("decision") == "deny":
                key = str(event.get("reason"))
                denied[key] = denied.get(key, 0) + 1
        return errors, denied

    def gateway_stripped(self):
        """What the gateway removed from the agent's posts, summed by kind (mentions, urls...).

        Only the gateway's own counters, never the removed text.
        """
        totals = {}
        for event in self.gateway_events():
            stripped = event.get("stripped")
            if not isinstance(stripped, dict):
                continue
            for kind, number in stripped.items():
                if isinstance(number, int) and not isinstance(number, bool) and number > 0:
                    totals[str(kind)] = totals.get(str(kind), 0) + number
        return totals

    def denied_egress(self):
        return [e for e in self.proxy_events() if e.get("decision") == "deny"]

    def teardown(self):
        for name in (self.agent_name, self.gateway_name, self.proxy_name):
            docker("rm", "-f", "-v", name)
        if self._gateway_process is not None:
            try:
                self._gateway_process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self._gateway_process.kill()
        for network in (self.internal_network, self.egress_network):
            result = docker("network", "rm", network)
            if result.returncode and "not found" not in result.stderr:
                print("sandbox warning: network not removed: " + network, file=sys.stderr)


def read_secret(path):
    if not path:
        return None
    with open(path, encoding="utf-8") as handle:
        return handle.read().strip()


def run_task(args):
    with open(args.allowlist, encoding="utf-8") as handle:
        allowlist = json.load(handle)
    started = time.time()
    scope = None
    if args.issue is not None or args.pr is not None:
        try:
            scope = gateway_module.task_scope(args.agent, issue=args.issue, pr=args.pr, branch=args.branch)
        except ValueError as exc:
            raise SandboxError(str(exc))
    github_token = read_secret(args.github_token_file)
    task_dir = tempfile.mkdtemp(prefix="agent-task-")
    records_dir = None
    if args.check_base:
        records_dir = tempfile.mkdtemp(prefix="agent-records-")
        os.chmod(records_dir, 0o777)  # the agent's uid 1000 writes here; the runner reads one file back
    try:
        left_out = prepare_task_dir(task_dir, args, scope, github_token)
        return run_in_sandbox(args, allowlist, scope, github_token, task_dir, started, left_out, records_dir)
    finally:
        shutil.rmtree(task_dir, ignore_errors=True)
        if records_dir:
            shutil.rmtree(records_dir, ignore_errors=True)


def prepare_task_dir(task_dir, args, scope, github_token):
    """Write task.md and, for a scoped task, snapshot.md, readable by the agent's uid."""
    os.chmod(task_dir, 0o755)
    if args.task_file:
        shutil.copyfile(args.task_file, os.path.join(task_dir, "task.md"))
    left_out = None
    if scope is not None and github_token:
        github = snapshot_module.GitHub(args.github_api_url, github_token, args.repo)
        try:
            taken = snapshot_module.take(github, scope)
        except snapshot_module.SnapshotError as exc:
            raise SandboxError("snapshot: " + str(exc))
        with open(os.path.join(task_dir, "snapshot.md"), "w", encoding="utf-8") as handle:
            handle.write(snapshot_module.render(taken))
        left_out = taken["left_out"]
    for name in os.listdir(task_dir):
        os.chmod(os.path.join(task_dir, name), 0o644)
    return left_out


def run_in_sandbox(args, allowlist, scope, github_token, task_dir, started, left_out, records_dir=None):
    sandbox = Sandbox(
        args.task_id, args.image, allowlist,
        model_key=read_secret(args.model_key_file),
        github_token=github_token, task_dir=task_dir, records_dir=records_dir,
        repo=args.repo, memory=args.memory, cpus=args.cpus, control_image=args.control_image,
        allow_unpinned=args.allow_unpinned,
        upstream_ca_pem=read_secret(args.upstream_ca_file), task_scope=scope,
        mentions=args.allow_mention, link_hosts=args.link_host, agent=args.agent,
        conflicts_dir=getattr(args, "conflicts_dir", None) if getattr(args, "claims", False) is True else None,
    )
    with sandbox:
        if getattr(args, "claims", False) is True:
            code, output, runner_flags = run_claimed(sandbox, args, github_token)
        else:
            code, output = sandbox.run_agent(args.command, timeout=args.timeout)
            runner_flags = []
        timed_out = sandbox.timed_out
        # Only the runner may mark a flag as its own; the gateway takes any JSON object from the agent.
        flags = [{key: value for key, value in flag.items() if key != "source"} if isinstance(flag, dict) else flag
                 for flag in sandbox.flags()]
        flags.extend(runner_flags)
        denied = sandbox.denied_egress()
        opened = sandbox.opened_pr()
        calls, usage = sandbox.model_usage()
        gateway_errors, gateway_denied = sandbox.gateway_problems()
        stripped = sandbox.gateway_stripped()
        gateway_log, proxy_log = sandbox.gateway_events(), sandbox.proxy_events()
    # LC-10: check the final head before the record is written, since the ledger can't change later.
    local_check = None
    if args.check_base:
        try:
            local_check = post_check.run_check(post_check.Options(
                args.repo, args.branch, args.check_base, args.image, token=github_token, groups=args.check_groups,
                timeout=args.check_timeout, deadline=args.check_deadline, replay=bool(args.base_branch),
                memory=args.memory, cpus=args.cpus, tq_image=args.tq_image, node_modules=args.tq_node_modules,
                lockfiles=args.deps_lockfiles, remote=args.check_remote), records_dir)
        except Exception as exc:  # noqa: BLE001 - a broken check must never cost the task its record
            local_check = {"result": "error", "reasons": ["the post-run check crashed: {}: {}".format(
                type(exc).__name__, str(exc)[:200])]}
    outcome = task_outcome(code, flags, timed_out)
    if timed_out:
        # Plan 6.1: a task that runs out of time ends with a flag, not a retry.
        flags = flags + [timeout_flag(args.timeout)]
    final = EXIT_FLAGGED if flags else code
    if not args.artifacts_dir:
        sys.stdout.write(output)
    summary = {
        "task_id": args.task_id, "agent": args.agent, "repo": args.repo, "exit_code": final,
        "outcome": outcome, "timed_out_after": args.timeout if timed_out else None,
        "issue": args.issue, "pr": args.pr if args.pr is not None else opened, "base_branch": args.base_branch,
        "agent_exit_code": code, "flags": len(flags), "denied_egress": len(denied),
        "denied_egress_hosts": count_hosts(denied), "gateway_stripped": stripped,
        "seconds": round(time.time() - started, 1), "usage": usage, "snapshot_left_out": left_out,
        "gateway_errors": gateway_errors, "gateway_denied": gateway_denied,
    }
    if local_check is not None:
        summary["local_check"] = local_check
    print("SANDBOX_RESULT " + json.dumps(summary, sort_keys=True))
    if args.artifacts_dir:
        write_artifacts(args.artifacts_dir, output, gateway_log, proxy_log, summary)
    if args.ledger:
        flag_ledger.append_task(args.ledger, summary, flags, model_calls=calls)
    return final


def run_claimed(sandbox, args, github_token):
    """G1.2 two-phase run. Returns (exit code, combined output, runner flags)."""
    runner_flags = []
    output_parts = []
    deadline = time.time() + args.timeout

    def left():
        remain = int(deadline - time.time())
        if remain <= 0:
            sandbox.timed_out = True
            return 0
        return remain

    sandbox.start_keepalive()
    extra = args.command[3:] if args.command[:2] == ["sh", "-c"] else []
    setup = ["sh", "-c", args.setup_sh] + extra if args.setup_sh else None
    plan = ["sh", "-c", args.plan_sh] + extra if args.plan_sh else None
    if not setup or not plan:
        raise SandboxError("--claims needs --setup-sh and --plan-sh")
    if not args.claims_store or not args.conflicts_dir or not args.branch or not args.repo:
        raise SandboxError("--claims needs --claims-store, --conflicts-dir, --repo and --branch")
    if not github_token:
        raise SandboxError("--claims needs --github-token-file")

    code, output = sandbox.exec_agent(setup, timeout=left() or 1)
    output_parts.append(output)
    if sandbox.timed_out or code != 0:
        return code, "".join(output_parts), runner_flags

    code, output = sandbox.exec_agent(plan, timeout=left() or 1)
    output_parts.append(output)
    if sandbox.timed_out:
        return code, "".join(output_parts), runner_flags

    plan_host = os.path.join(tempfile.mkdtemp(prefix="agent-plan-"), "plan.json")
    try:
        if not sandbox.copy_from_agent(claims_run.PLAN_CONTAINER_PATH, plan_host):
            runner_flags.append(claims_run.missing_plan_flag())
            return EXIT_FLAGGED, "".join(output_parts), runner_flags
        with open(plan_host, "rb") as handle:
            raw = handle.read()
        issue = args.issue
        if issue is None:
            try:
                issue = json.loads(raw.decode("utf-8")).get("issue")
            except (UnicodeDecodeError, ValueError, AttributeError):
                issue = None
        if issue is None or not claims_run.ISSUE.match(str(issue)):
            runner_flags.append(claims_run.claim_refused_flag("plan.json needs a positive issue number"))
            return EXIT_FLAGGED, "".join(output_parts), runner_flags
        try:
            plan_obj = claims_run.parse_plan(raw, issue)
        except claims_run.ClaimsError as exc:
            runner_flags.append(claims_run.claim_refused_flag(str(exc)))
            return EXIT_FLAGGED, "".join(output_parts), runner_flags
        with open(plan_host, "w", encoding="utf-8") as handle:
            json.dump(plan_obj, handle)

        host = claims_run.HostClaims(
            args.conflicts_dir, args.claims_store, args.repo,
            args.claims_repo_dir or os.getcwd(), github_token, args.agent,
            config=args.claims_config,
        )
        existing = None
        if args.pr is not None:
            existing = host.find_claim(issue=issue, pr=args.pr)
        if existing:
            extra = host.extra_paths(plan_obj, existing)
            if extra:
                runner_flags.append(claims_run.extend_flag(extra))
                return EXIT_FLAGGED, "".join(output_parts), runner_flags
            touch_code, touch_out = host.touch(issue)
            if touch_code != 0:
                runner_flags.append(claims_run.claim_refused_flag(touch_out))
                return EXIT_FLAGGED, "".join(output_parts), runner_flags
        else:
            claim_code, claim_out = host.claim(issue, plan_host, args.branch)
            if claim_code != 0:
                runner_flags.append(claims_run.claim_refused_flag(claim_out))
                return EXIT_FLAGGED, "".join(output_parts), runner_flags
            base = args.claim_base or "origin/main"
            checkout = sandbox.exec_agent(
                ["git", "-C", "/workspace/repo", "checkout", "-q", "-B", args.branch, base],
                timeout=left() or 1)
            if checkout[0] != 0:
                runner_flags.append(claims_run.claim_refused_flag("could not check out the work branch"))
                return EXIT_FLAGGED, "".join(output_parts), runner_flags
            hook = sandbox.exec_agent(
                ["python3", "/opt/conflicts/scripts/agent_steps.py", "install-hook",
                 "--repo-dir", "/workspace/repo", "--base", base],
                timeout=left() or 1)
            if hook[0] != 0:
                runner_flags.append(claims_run.claim_refused_flag("could not install the pre-push hook"))
                return EXIT_FLAGGED, "".join(output_parts), runner_flags

        code, output = sandbox.exec_agent(args.command, timeout=left() or 1)
        output_parts.append(output)
        opened = sandbox.opened_pr()
        pr = args.pr if args.pr is not None else opened
        if pr is not None:
            host.attach(issue, pr)
            host.touch(issue)
        return code, "".join(output_parts), runner_flags
    finally:
        shutil.rmtree(os.path.dirname(plan_host), ignore_errors=True)


def task_outcome(code, flags, timed_out):
    """One word for how the task ended, for the job summary and later readers."""
    if timed_out:
        return "timed-out"
    if flags:
        return "flagged"
    return "done" if code == 0 else "failed"


def timeout_flag(seconds):
    """The runner's own flag for a task it stopped. `source` keeps it apart from agent flags."""
    minutes = max(1, int(round(seconds / 60.0)))
    return {
        "kind": "timed-out", "source": "runner",
        "summary": "The task ran out of time after {} minutes, and the runner stopped it.".format(minutes),
        "detail": "Nothing was retried. Re-dispatch with a narrower note or a smaller task, or take it over.",
    }


def count_hosts(denied):
    """Refused egress by host, most refused first, at most MAX_DENIED_HOSTS hosts."""
    counts = {}
    for event in denied:
        host = str(event.get("host") or "?")[:100]
        counts[host] = counts.get(host, 0) + 1
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return dict(ranked[:MAX_DENIED_HOSTS])


def write_artifacts(folder, output, gateway_log, proxy_log, summary):
    """GA-20: the task's records as files, for the workflow to redact and keep.

    session.raw.log is the agent's unredacted output and must be redacted, then
    deleted, before anything is uploaded. The others hold the gateway's and
    proxy's own decision lines and the summary.
    """
    os.makedirs(folder, mode=0o700, exist_ok=True)
    files = {
        "session.raw.log": output,
        "gateway.jsonl": "".join(json.dumps(e, sort_keys=True) + "\n" for e in gateway_log),
        "proxy.jsonl": "".join(json.dumps(e, sort_keys=True) + "\n" for e in proxy_log),
        "summary.json": json.dumps(summary, indent=1, sort_keys=True) + "\n",
    }
    for name, text in files.items():
        descriptor = os.open(os.path.join(folder, name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--agent", required=True, help="Agent identity, set by the trusted caller")
    parser.add_argument("--image", required=True, help="Agent image pinned by digest")
    parser.add_argument("--allow-unpinned", action="store_true",
                        help="Allow a locally built image with no digest (fix-loop harness only)")
    parser.add_argument("--allowlist", required=True, help="Proxy allowlist JSON")
    parser.add_argument("--repo", help="owner/name the GitHub token is limited to")
    parser.add_argument("--issue", type=int, help="Triggering issue number (gateway task scope)")
    parser.add_argument("--pr", type=int, help="The agent's own PR, on a re-dispatch (gateway task scope)")
    parser.add_argument("--branch", help="The one branch the task may push and open its PR from (GA-18)")
    parser.add_argument("--base-branch",
                        help="P1.2 replay: the frozen agent/replay-base/ branch the PR opens into. Only recorded, in "
                             "the summary and ledger, so metrics can leave the run's cost out even if it opens no PR")
    parser.add_argument("--artifacts-dir",
                        help="Write the session, gateway and proxy logs and the summary here instead of "
                             "printing the session (GA-20); the session log there is unredacted")
    parser.add_argument("--allow-mention", action="append", default=[], metavar="LOGIN",
                        help="A login or org/team the agent may @mention; repeat for more")
    parser.add_argument("--link-host", action="append", default=[], metavar="HOST",
                        help="A host, besides github.com, the agent's links and images may use")
    parser.add_argument("--task-file", help="The task text, mounted read-only at /task/task.md")
    parser.add_argument("--github-api-url", default="https://api.github.com",
                        help="Where the runner reads the issue or PR for /task/snapshot.md")
    parser.add_argument("--model-key-file")
    parser.add_argument("--github-token-file")
    parser.add_argument("--upstream-ca-file", help="Extra CA (PEM) the gateway trusts for upstreams")
    parser.add_argument("--ledger", help="Flag and task ledger file (JSONL), outside the sandbox")
    parser.add_argument("--control-image", default=CONTROL_IMAGE)
    parser.add_argument("--memory", default="4g")
    parser.add_argument("--cpus", default="2")
    parser.add_argument("--timeout", type=int, default=3600)
    claims = parser.add_argument_group("work claims (G1.2)")
    claims.add_argument("--claims", action="store_true",
                        help="Two-phase run: plan, claim on the host, then implement")
    claims.add_argument("--claims-store", help="git:<remote>#agent-claims, written only by this runner")
    claims.add_argument("--conflicts-dir", help="conflicts/ folder on the host, mounted read-only at /opt/conflicts")
    claims.add_argument("--claims-repo-dir", help="Host checkout used for claim hotspot history (default: cwd)")
    claims.add_argument("--claims-config", help="conflicts config JSON (default: conflicts-dir/config/conflicts.json)")
    claims.add_argument("--claim-base", default="origin/main",
                        help="Base the work branch is cut from after a successful claim")
    claims.add_argument("--setup-sh", help="Shell script run in the container before planning")
    claims.add_argument("--plan-sh", help="Shell script that writes plan.json and stops")
    check = parser.add_argument_group("post-run check (LC-10)")
    check.add_argument("--check-base", help="Check the final head of --branch against this branch after the agent "
                                            "exits, and record the result; also gives the agent /records")
    check.add_argument("--check-groups", default=post_check.DEFAULT_GROUPS,
                       help="make ci groups the check runs in a fresh container (default %(default)s)")
    check.add_argument("--check-timeout", type=int, default=post_check.DEFAULT_TIMEOUT,
                       help="most seconds the check may take (default %(default)s)")
    check.add_argument("--check-deadline", type=int,
                       help="epoch seconds the check must end by, such as the job's own limit")
    check.add_argument("--tq-image", help="test-quality runner image on this host; without it test-quality is "
                                          "left to CI")
    check.add_argument("--tq-node-modules", default=post_check.NODE_MODULES,
                       help="node_modules in --image that the test-quality gate mounts (default %(default)s)")
    check.add_argument("--deps-lockfiles", default=post_check.LOCKFILES,
                       help="sha256sum list in --image of the lockfiles it was built from (default %(default)s)")
    check.add_argument("--check-remote", help=argparse.SUPPRESS)  # tests: a local repo instead of github.com
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- then the command to run")
    args = parser.parse_args(argv)
    if args.command[:1] == ["--"]:
        args.command = args.command[1:]
    if not args.command:
        parser.error("give the command to run after --")
    if args.check_base and not (args.branch and args.repo):
        parser.error("--check-base needs --branch and --repo")
    if args.claims and not (args.claims_store and args.conflicts_dir and args.setup_sh and args.plan_sh
                            and args.branch and args.repo and args.github_token_file):
        parser.error("--claims needs --claims-store, --conflicts-dir, --setup-sh, --plan-sh, "
                     "--repo, --branch and --github-token-file")
    try:
        return run_task(args)
    except (SandboxError, OSError, ValueError) as exc:
        print("sandbox error: {}".format(exc), file=sys.stderr)
        return EXIT_SETUP


if __name__ == "__main__":
    sys.exit(main())
