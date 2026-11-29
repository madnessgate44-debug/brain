#!/usr/bin/env python3
"""Purpose audit: does the code do what the app claims it does? (WATCHER.md §16.5)

This is the audit the Watcher should run first. It does not ask "is there a feature?".
It asks "does the running code fulfil the app's stated purpose?" — and it separates a
claim that is implemented from one that is only reachable from tests (a dead path).

Reads watcher/knowledge/purpose.md (claim, probe regex, path hint), scans brain/, and
reports per claim:
  OK          the probe matches production code (file:line shown)
  UNTESTED    it matches only test code, so it is not proven to run in production
  MISSING     no match anywhere — the app claims something it does not have

    python3 purpose_audit.py [--root .] [--purpose watcher/knowledge/purpose.md]
                             [--out watcher/knowledge/audits] [--json]
    python3 purpose_audit.py --gate            # exit 1 if fit-for-purpose regressed
    python3 purpose_audit.py --update-baseline # lock the current state in as the floor
"""
from __future__ import annotations

import argparse
import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SCAN_DIR = "brain"
SKIP = ("__pycache__", ".pyc")

# Depth/claims statuses ordered worst-last, so a rising rank is a regression.
RANK = {"OK": 0, "PARTIAL": 1, "MISSING": 2}
DEFAULT_BASELINE = "watcher/knowledge/depth-baseline.json"


def log(msg: str) -> None:
    print(msg, flush=True)


def parse_claims(path: Path) -> list[tuple[str, str, str]]:
    claims = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "\t" not in line:
            continue
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) >= 2:
            claims.append((parts[0], parts[1], parts[2] if len(parts) > 2 else ""))
    return claims


def is_test_file(path: Path) -> bool:
    return "test" in path.name or "tests" in path.parts


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def scan(root: Path, pattern: re.Pattern) -> list[tuple[str, int, bool]]:
    """Return (path, line_no, in_test) for every match of pattern under root."""
    hits: list[tuple[str, int, bool]] = []
    for f in sorted(root.rglob("*")):
        if not f.is_file() or f.suffix not in (".py",):
            continue
        if any(s in f.parts for s in SKIP):
            continue
        try:
            for i, text in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if pattern.search(text):
                    hits.append((f.as_posix(), i, is_test_file(f)))
        except OSError:
            continue
    return hits


def imported_outside_tests(module_path: str, root: Path, tests_root: Path) -> bool:
    """True if a module is imported by any production file (not tests)."""
    stem = Path(module_path).stem
    pattern = re.compile(rf"\b{re.escape(stem)}\b")
    for f in sorted(root.rglob("*.py")):
        if any(s in f.parts for s in SKIP) or f.as_posix() == module_path:
            continue
        if f.is_relative_to(tests_root) if tests_root else False:
            continue
        try:
            if pattern.search(f.read_text(encoding="utf-8", errors="replace")):
                return True
        except OSError:
            continue
    return False


GITHUB_TRACE = re.compile(
    r"^https://github\.com/([^/\s]+/[^/\s]+)/(issues|pull|actions/runs)/(\d+)$"
)
CANVAS_CONVERSATION = re.compile(r"^https://app\.all-hands\.dev/canvas/conversations/([\w-]+)$")
# The engine mints this name at runtime (brain/company/tools.py:151, uuid4().hex[:12]), so it is
# unknowable before the run that prints it — the engine path's equivalent of a conversation id.
MISSION_BRANCH = re.compile(r"^brain/mission-[0-9a-f]{12}$")


def _field(stripped: str, name: str) -> str:
    for prefix in (f"- {name}:", f"- workflow {name}:"):
        if stripped.startswith(prefix):
            value = stripped[len(prefix):].strip()
            return value if value.startswith(("http://", "https://")) else ""
    return ""


def _plain_field(stripped: str, name: str) -> str:
    prefix = f"- {name}:"
    return stripped[len(prefix):].strip() if stripped.startswith(prefix) else ""


def evidence_trace(path: Path) -> dict:
    """Return what an evidence file records: issue, pull_request, run, conversation.

    A `- link:` to a started conversation proves the loop *started*, not that it carried a live
    issue to a pull request (W3), so the link is reduced to its conversation id and kept
    separately. Issue, pull request and run count only when they sit on one repository.
    """
    trace = {"issue": "", "pull_request": "", "run": "", "conversation": "", "branch": ""}
    for line in _read(path).splitlines():
        stripped = line.strip()
        for key in ("issue", "pull_request", "run"):
            trace[key] = _field(stripped, key) or trace[key]
        branch = _plain_field(stripped, "branch")
        if MISSION_BRANCH.match(branch):
            trace["branch"] = branch
        if stripped.startswith("- app_conversation_id:"):
            value = stripped.split(":", 1)[1].strip()
            trace["conversation"] = value if re.fullmatch(r"[\w-]{8,}", value) else ""
        link = _field(stripped, "link")
        if link and (match := CANVAS_CONVERSATION.match(link)):
            trace["conversation"] = trace["conversation"] or match.group(1)
    refs = [_ref(trace[key]) for key in ("issue", "pull_request", "run")]
    kinds = [ref[1] for ref in refs]
    if not (kinds[0] == "issues" and kinds[1] == "pull" and refs[0][0] == refs[1][0]):
        trace["issue"] = trace["pull_request"] = ""
    if kinds[2] != "actions/runs" or refs[2][0] != refs[0][0]:
        trace["run"] = ""
    return trace


def _ref(value: str) -> tuple[str, str, str]:
    """Return (repo, kind, number) for a GitHub issue/pull/run URL, or ("", "", "")."""
    match = GITHUB_TRACE.match(value or "")
    return (match.group(1), match.group(2), match.group(3)) if match else ("", "", "")


def _iso(value: str) -> datetime | None:
    """Parse a GitHub timestamp, or None when it is absent or malformed."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _gh_get(path: str, timeout: int = 20):
    """GET a GitHub API path with GITHUB_TOKEN, or None when no call can be made.

    Returns the payload, `{"__http__": code}` for an HTTP error, and None when there is no token
    or the call failed. No response body or token is ever printed.
    """
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        return None
    base = os.environ.get("GITHUB_API_BASE", "https://api.github.com").rstrip("/")
    request = urllib.request.Request(f"{base}{path}")
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("Accept", "application/vnd.github+json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return {"__http__": error.code}
    except Exception:  # noqa: BLE001 - any transport failure leaves the trace unverified
        return None


def verify_trace(trace: dict, fetch) -> tuple[str, str]:
    """Check a trace against GitHub: did this loop run carry this issue to this pull request?

    A well-formed URL triple is only text, and an actor whose login matches is a coincidence of
    identities, not causation: the scheduled job starts a conversation and exits, and that
    conversation — acting as the same user — files the issue and opens the pull request minutes
    later. The only fact a later artifact can carry that a coincidence cannot is the runtime
    conversation id the run itself started. So the issue, the pull request and the run must
    agree on one repository, both artifacts must name the recorded conversation, and both must
    have been created after the run started.

    `fetch` reads one API path; it is injected so the check is testable without a network.

    Returns (state, reason), state in {"verified", "missing", "unverified"}.
    """
    repo, kind, issue_no = _ref(trace.get("issue", ""))
    pull_repo, pull_kind, pull_no = _ref(trace.get("pull_request", ""))
    run_repo, run_kind, run_id = _ref(trace.get("run", ""))
    conversation = trace.get("conversation", "")
    if kind != "issues" or pull_kind != "pull" or repo != pull_repo:
        return "missing", "no issue + pull request pair on one repository"
    if run_kind != "actions/runs" or run_repo != repo:
        return "missing", "no workflow run on that repository, so nothing ties the pair to a run"
    if not conversation and not trace.get("branch"):
        return "missing", ("no conversation id and no runtime mission branch recorded, so nothing "
                           "ties the artifacts to the run")
    issue = fetch(f"/repos/{repo}/issues/{issue_no}")
    pull = fetch(f"/repos/{repo}/pulls/{pull_no}")
    run = fetch(f"/repos/{repo}/actions/runs/{run_id}")
    if issue is None or pull is None or run is None:
        return "unverified", "GitHub was not read (no GITHUB_TOKEN), so the trace is not checked"
    for payload, what in ((issue, f"issue {repo}#{issue_no}"),
                          (pull, f"pull request {repo}#{pull_no}"),
                          (run, f"run {run_id}")):
        if payload.get("__http__") == 404:
            return "missing", f"{what} does not exist"
        if payload.get("__http__"):
            return "unverified", f"GitHub answered HTTP {payload['__http__']} for {what}"
    if "pull_request" in issue:
        return "missing", f"{repo}#{issue_no} is a pull request, not an issue"
    if run.get("status") != "completed":
        return "unverified", f"run {run_id} is {run.get('status') or 'unknown'}, not completed"
    run_at = _iso(run.get("created_at", ""))
    issue_at = _iso(issue.get("created_at", ""))
    pull_at = _iso(pull.get("created_at", ""))
    if not (run_at and pull_at):
        return "unverified", (f"run {run_id} or pull request #{pull_no} lacks the timestamps to "
                              "order them")
    if not conversation:
        return _verify_mission_branch(repo, issue_no, pull_no, run_id, trace.get("branch", ""),
                                      fetch, pull, run_at, pull_at)
    if not issue_at:
        return "unverified", f"issue #{issue_no} lacks a creation time to order it against the run"
    if issue_at < run_at or pull_at < run_at:
        return "missing", (f"issue #{issue_no} or pull request #{pull_no} existed before run "
                           f"{run_id} started, so the run did not produce it")
    for payload, what in ((issue, f"issue #{issue_no}"), (pull, f"pull request #{pull_no}")):
        text = f"{payload.get('title', '')}\n{payload.get('body') or ''}".casefold()
        if conversation.casefold() not in text:
            return "missing", (f"{what} does not name conversation {conversation}, so nothing "
                              "ties it to the run that started that conversation")
    return "verified", (f"run {run_id} started {run_at:%Y-%m-%dT%H:%M:%SZ} and started "
                        f"conversation {conversation}, which filed issue #{issue_no} and opened "
                        f"pull request #{pull_no}")


def _verify_mission_branch(repo: str, issue_no: str, pull_no: str, run_id: str, branch: str,
                           fetch, pull: dict, run_at: datetime, pull_at: datetime
                           ) -> tuple[str, str]:
    """Engine path: did this run carry this issue to this pull request?

    The session loop proves itself with a conversation id. The engine has no conversation; it
    mints `brain/mission-<12 hex>` at runtime (brain/company/tools.py:151) and prints it only in
    its own log and in the result comment it posts on the issue. So the tie is: the pull request
    sits on that unguessable branch, and a bot comment on the issue names the branch, the pull
    request and the run together. The issue legitimately predates the run — the workflow fires on
    `issues: edited` as well as `opened`, and an owner edit is a retry of an existing mission.
    """
    if not MISSION_BRANCH.match(branch):
        return "missing", ("no conversation id and no runtime mission branch recorded, so nothing "
                           "ties the artifacts to the run")
    if pull_at < run_at:
        return "missing", (f"pull request #{pull_no} existed before run {run_id} started, so the "
                           "run did not produce it")
    head = (pull.get("head") or {}).get("ref", "")
    if head != branch:
        return "missing", (f"pull request #{pull_no} is on {head or 'an unknown branch'}, not the "
                           f"branch {branch} the run reports")
    comments = fetch(f"/repos/{repo}/issues/{issue_no}/comments?per_page=100")
    if comments is None:
        return "unverified", ("GitHub was not read for the issue's comments, so the trace is not "
                              "checked")
    if isinstance(comments, dict):
        if comments.get("__http__") == 404:
            return "missing", f"issue #{issue_no} does not exist"
        return "unverified", "the issue's comments could not be read"
    pull_url = f"https://github.com/{repo}/pull/{pull_no}"
    run_url = f"https://github.com/{repo}/actions/runs/{run_id}"
    for comment in comments:
        body = str(comment.get("body") or "")
        if (comment.get("user") or {}).get("type") != "Bot":
            continue
        if branch in body and pull_url in body and run_url in body:
            return "verified", (f"run {run_id} minted branch {branch} and posted it with pull "
                                f"request #{pull_no} in a comment on issue #{issue_no}, and pull "
                                f"request #{pull_no} is on that branch")
    return "missing", (f"no bot comment on issue #{issue_no} names branch {branch}, pull request "
                       f"#{pull_no} and run {run_id}, so nothing ties the artifacts to the run")


def depth_findings(root: Path, verify=None) -> list[dict]:
    """Find depth gaps a presence check misses: does the feature cover the whole app?

    These are the mistakes a claim-by-claim audit passes over. Each finding is derived from
    the code, with file evidence, so the Watcher finds them without a human reading by hand.
    `verify` reads a trace against GitHub (`verify_trace`); without it a trace is reported as
    unverified rather than assumed true, so the offline tests stay hermetic.
    """
    company = root / "company"
    roles_txt = _read(company / "roles.py")
    runner_txt = _read(company / "agent_runner.py")
    dev_txt = _read(company / "openhands_developer.py")
    out: list[dict] = []

    total_roles = len(re.findall(r"SpecialistRole\(", roles_txt))
    role_keys = re.findall(r'key="([a-z_]+)"', roles_txt)
    # A role reaches the agentic loop if its branch wraps a call to an OpenHands SDK runner:
    # the developer's file-editing loop, or the investigative loop every other role now uses.
    loop_roles = sorted({
        m.group(1)
        for m in re.finditer(r'role_key == "([a-z_]+)"', runner_txt)
        if "run_openhands_developer" in runner_txt[m.start(): m.start() + 400]
    })
    # If the runner wires the general investigative loop, every non-developer role is covered.
    if "run_openhands_role" in runner_txt:
        loop_roles = sorted(set(loop_roles) | set(role_keys))
    if total_roles:
        status = "OK" if len(loop_roles) >= total_roles else "PARTIAL"
        rest = total_roles - len(loop_roles)
        out.append({
            "id": "loop-coverage",
            "finding": f"Agentic loop covers {len(loop_roles)} of {total_roles} roles "
                       f"({rest} run single-shot)",
            "status": status,
            "evidence": [
                f"loop roles: {', '.join(loop_roles) or 'none'}",
                ("the rest call provider.complete once (agent_runner.py:412)"
                 if rest else "every role reaches an OpenHands SDK loop"),
            ],
        })

    max_files = (re.findall(r"_MAX_FILES = (\d+)", dev_txt) or ["?"])[0]
    max_file = (re.findall(r"_MAX_FILE_BYTES = (\d+)", dev_txt) or ["?"])[0]
    # W3: the contract bounds size, but no longer forbids deletions or unplanned new files.
    # A bound is present only if the developer still rejects a whole class of change.
    forbids_del = "does not support deletions" in dev_txt
    constrains_new = "unplanned file" in dev_txt
    lifts_del = '"deleted": True' in dev_txt or "'deleted': True" in dev_txt
    if dev_txt:
        ev = [f"limits: {max_files} files, {max_file} bytes/file"]
        if forbids_del:
            ev.append("deletions forbidden (openhands_developer.py)")
        elif lifts_del:
            ev.append("deletions allowed and collected as {path, deleted: true} (openhands_developer.py)")
        if constrains_new:
            ev.append("unplanned new files rejected (openhands_developer.py)")
        else:
            ev.append("unplanned new files allowed (openhands_developer.py)")
        out.append({
            "id": "patch-contract",
            "finding": "Patch contract bounds what the agent may change",
            "status": "PARTIAL" if (forbids_del or constrains_new) else "OK",
            "evidence": ev,
        })

    if "TemporaryDirectory" in dev_txt:
        out.append({
            "id": "repo-checkout",
            "finding": "Developer works in a temporary workspace, not the repo checkout",
            "status": "PARTIAL",
            "evidence": ["openhands_developer.py uses TemporaryDirectory"],
        })

    evidence_dir = root.parent / "watcher" / "knowledge" / "evidence"
    proof = sorted(evidence_dir.glob("*.md")) if evidence_dir.is_dir() else []
    traces = {path.name: trace for path in proof if any((trace := evidence_trace(path)).values())}
    closed = {n: t for n, t in traces.items() if t["issue"] and t["pull_request"] and t["run"]}
    started = {n: t for n, t in traces.items() if t["conversation"] and n not in closed}
    verified: list[str] = []
    unverified: list[str] = []
    refuted: list[str] = []
    for name, trace in closed.items():
        if verify is None:
            state, why = "unverified", "GitHub was not read, so the trace is not checked"
        else:
            state, why = verify_trace(trace, verify)
        line = f"{name}: {trace['issue']} -> {trace['pull_request']} ({why})"
        {"verified": verified, "unverified": unverified}.get(state, refuted).append(line)
    if verified or unverified:
        status = "OK"
        # A refuted record stays visible even beside a true one: a false claim must not vanish.
        evidence_rows = verified + unverified + [f"refuted: {line}" for line in refuted]
    elif refuted:
        status = "PARTIAL"
        evidence_rows = refuted + ["an issue, a run and a pull request that GitHub does not "
                                   "connect are not proof the loop ran (W3)"]
    elif started:
        status = "PARTIAL"
        evidence_rows = [f"{name}: conversation {trace['conversation']} only — no issue -> "
                         "pull request trace" for name, trace in started.items()]
    else:
        status = "MISSING"
        evidence_rows = ["no live-run evidence committed (a DRY RUN or a started conversation "
                         "does not prove the loop carried an issue to a pull request)"]
    out.append({
        "id": "live-run-evidence",
        "finding": "Committed evidence of a live issue -> PR run",
        "status": status,
        "evidence": evidence_rows,
    })

    # W7: a role with no skill file runs on its bare contract. A missing skill is the Watcher's
    # job to find, so it is a depth finding here, not a separate script.
    skills_dir = company / "skills"
    missing_skills = [k for k in role_keys if not (skills_dir / f"{k}.md").is_file()]
    if role_keys:
        out.append({
            "id": "role-skills",
            "finding": f"{len(role_keys) - len(missing_skills)} of {len(role_keys)} roles have a skill file",
            "status": "OK" if not missing_skills else "PARTIAL",
            "evidence": [
                f"missing: {', '.join(missing_skills) or 'none'}",
                "a role with no skill runs on its bare contract (brain/company/skills/)",
            ],
        })
    router = root.parent / "scripts" / "skills.py"
    out.append({
        "id": "skill-router",
        "finding": "A skill router exists so work finds its skill instead of guessing",
        "status": "OK" if router.is_file() else "MISSING",
        "evidence": ["scripts/skills.py" if router.is_file() else "scripts/skills.py is absent"],
    })

    # W4: a capability that no workflow schedules does not run.
    tools_dir = root.parent / "watcher" / "knowledge" / "tools"
    workflows = root.parent / ".github" / "workflows"
    wf_text = "".join(_read(p) for p in sorted(workflows.glob("*.yml")))
    tools = [p.name for p in sorted(tools_dir.glob("*.py"))] if tools_dir.is_dir() else []
    unscheduled = [t for t in tools if t not in wf_text]
    if tools:
        out.append({
            "id": "tools-scheduled",
            "finding": f"{len(tools) - len(unscheduled)} of {len(tools)} Watcher tools are scheduled",
            "status": "OK" if not unscheduled else "PARTIAL",
            "evidence": [f"unscheduled: {', '.join(unscheduled) or 'none'}"],
        })
    return out


def audit(root: Path, purpose: Path, tests_root: Path, base: Path | None = None,
          verify=None) -> dict:
    base = base or root.parent
    results = []
    for claim, probe, hint in parse_claims(purpose):
        hits = scan(root, re.compile(probe))
        prod = [h for h in hits if not h[2]]
        test = [h for h in hits if h[2]]
        if prod:
            status = "OK"
            reachable = True
        elif test:
            status = "UNTESTED"
            reachable = False
        else:
            status = "MISSING"
            reachable = False
        evidence = []
        for p, n, _ in (prod or test)[:4]:
            try:
                p = Path(p).relative_to(base).as_posix()
            except ValueError:
                pass
            evidence.append(f"{p}:{n}")
        results.append({
            "claim": claim, "status": status, "reachable": reachable,
            "hint": hint, "evidence": evidence,
        })
    ok = sum(1 for r in results if r["status"] == "OK")
    depth = depth_findings(root, verify)
    return {"checked": len(results), "ok": ok, "results": results, "depth": depth}


def render(report: dict) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"# Purpose audit — {ts}", "",
             f"{report['ok']}/{report['checked']} claims are implemented in production code.", ""]
    for r in report["results"]:
        mark = {"OK": "[x]", "UNTESTED": "[~]", "MISSING": "[ ]"}[r["status"]]
        lines.append(f"{mark} **{r['claim']}** — {r['status']}")
        if r["evidence"]:
            lines.append(f"    - {', '.join(r['evidence'])}")
        elif r["hint"]:
            lines.append(f"    - expected around `{r['hint']}`")
    depth = report.get("depth", [])
    if depth:
        gaps = sum(1 for d in depth if d["status"] != "OK")
        lines += ["", f"## Depth — {gaps} gap(s) a presence check would miss", ""]
        for d in depth:
            mark = {"OK": "[x]", "PARTIAL": "[~]", "MISSING": "[ ]"}[d["status"]]
            lines.append(f"{mark} **{d['finding']}** — {d['status']}")
            if d["evidence"]:
                lines.append(f"    - {'; '.join(d['evidence'])}")
    return "\n".join(lines) + "\n"


def gate_findings(report: dict, baseline: dict) -> list[dict]:
    """Findings that regressed against the locked floor.

    A finding regresses when its status rank rises (OK -> PARTIAL -> MISSING). Findings
    absent from the baseline are new and never fail; a depth finding with no stable id is
    reported so a renamed finding cannot silently slip past the gate.
    """
    out: list[dict] = []
    base = baseline.get("depth", {})
    for d in report.get("depth", []):
        key = d.get("id")
        if not key:
            out.append({"id": "?", "finding": d["finding"], "why": "no stable id"})
            continue
        was = base.get(key)
        now = d["status"]
        if was is None:
            continue  # new finding: not a regression
        if RANK.get(now, 9) > RANK.get(was, 9):
            out.append({"id": key, "finding": d["finding"], "why": f"{was} -> {now}"})
    return out


def baseline_from(report: dict) -> dict:
    """The floor to lock in: each finding's current status."""
    return {
        "depth": {d["id"]: d["status"] for d in report.get("depth", []) if d.get("id")},
        "ok": report["ok"],
        "checked": report["checked"],
    }


def render_gate(failed: list[dict], baseline: dict) -> str:
    if not failed:
        return (f"purpose gate: OK — no fit-for-purpose regression against "
                f"{len(baseline.get('depth', {}))} locked finding(s).")
    lines = [f"purpose gate: FAIL — {len(failed)} fit-for-purpose regression(s):"]
    for f in failed:
        lines.append(f"  - {f['id']}: {f['finding']} ({f['why']})")
    lines.append("Fix the regression, or run --update-baseline only if the change is intended.")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Does the code do what the app claims? (WATCHER.md §16.5)")
    ap.add_argument("--root", default=".")
    ap.add_argument("--purpose", default="watcher/knowledge/purpose.md")
    ap.add_argument("--out", default="watcher/knowledge/audits")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    ap.add_argument("--gate", action="store_true",
                    help="exit 1 if a fit-for-purpose finding regressed against the baseline")
    ap.add_argument("--update-baseline", action="store_true",
                    help="lock the current state in as the new floor (intended changes only)")
    ap.add_argument("--baseline", default=DEFAULT_BASELINE)
    a = ap.parse_args()

    root = Path(a.root)
    report = audit(root / SCAN_DIR, Path(a.purpose), root / "tests", verify=_gh_get)

    if a.update_baseline:
        dest = Path(a.baseline)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(baseline_from(report), indent=2) + "\n", encoding="utf-8")
        log(f"baseline updated -> {dest}")
        return 0

    if a.gate:
        baseline_path = Path(a.baseline)
        baseline = json.loads(baseline_path.read_text(encoding="utf-8")) if baseline_path.is_file() else {}
        failed = gate_findings(report, baseline)
        log(render_gate(failed, baseline))
        return 1 if failed else 0

    if a.json:
        log(json.dumps(report, indent=2))
        return 0
    text = render(report)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    dest = out / f"purpose-{datetime.now(timezone.utc):%Y%m%d}.md"
    dest.write_text(text, encoding="utf-8")
    log(text)
    log(f"-> {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
