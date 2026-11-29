"""Offline tests for the purpose audit (watcher/knowledge/tools/purpose_audit.py).

The audit compares code to the app's purpose and separates production code from test-only
matches. These tests use a tiny fake tree so nothing here depends on brain's real layout.
"""

import importlib.util
from pathlib import Path

import pytest

_MODULE_PATH = Path(__file__).resolve().parents[1] / "watcher" / "knowledge" / "tools" / "purpose_audit.py"


@pytest.fixture(scope="module")
def pa():
    spec = importlib.util.spec_from_file_location("watcher_purpose_audit", _MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tree(tmp_path: Path):
    (tmp_path / "brain").mkdir()
    (tmp_path / "brain" / "real.py").write_text("WORKFLOW_ORDER = ()\n", encoding="utf-8")
    (tmp_path / "brain" / "tests").mkdir()
    (tmp_path / "brain" / "tests" / "test_x.py").write_text("TerminalTool()\n", encoding="utf-8")


def _purpose(tmp_path: Path) -> Path:
    p = tmp_path / "purpose.md"
    p.write_text(
        "# purpose\n\n"
        "Implemented claim\tWORKFLOW_ORDER\tbrain/\n"
        "Test-only claim\tTerminalTool\tbrain/\n"
        "Missing claim\tNoSuchThingAnywhere\tbrain/\n",
        encoding="utf-8",
    )
    return p


def test_parse_claims_reads_tab_separated(pa, tmp_path):
    claims = pa.parse_claims(_purpose(tmp_path))
    assert claims[0] == ("Implemented claim", "WORKFLOW_ORDER", "brain/")
    assert len(claims) == 3


def test_audit_classifies_ok_untested_missing(pa, tmp_path):
    _tree(tmp_path)
    report = pa.audit(tmp_path / "brain", _purpose(tmp_path), tmp_path / "tests")
    by = {r["claim"]: r["status"] for r in report["results"]}
    assert by["Implemented claim"] == "OK"
    assert by["Test-only claim"] == "UNTESTED"
    assert by["Missing claim"] == "MISSING"
    assert report["ok"] == 1


def test_ok_evidence_points_at_production_code(pa, tmp_path):
    _tree(tmp_path)
    report = pa.audit(tmp_path / "brain", _purpose(tmp_path), tmp_path / "tests")
    ok = next(r for r in report["results"] if r["status"] == "OK")
    assert ok["evidence"] and ok["evidence"][0].startswith("brain/real.py:")


def test_render_marks_each_status(pa, tmp_path):
    _tree(tmp_path)
    text = pa.render(pa.audit(tmp_path / "brain", _purpose(tmp_path), tmp_path / "tests"))
    assert "[x] **Implemented claim**" in text
    assert "[~] **Test-only claim**" in text
    assert "[ ] **Missing claim**" in text


def _company_tree(tmp_path: Path, *, loop_roles: int = 1, total: int = 3, deletions: bool = True,
                  general_loop: bool = False, unplanned: bool = False):
    company = tmp_path / "brain" / "company"
    company.mkdir(parents=True)
    roles = "".join(
        f'    SpecialistRole(\n        key="role{n}",\n    ),\n'
        for n in "abcdefghij"[:total]
    )
    (company / "roles.py").write_text(roles, encoding="utf-8")
    branches = "".join(
        f'    if role_key == "role{n}":\n        run_openhands_developer()\n'
        for n in "abcdefghij"[:loop_roles]
    )
    if general_loop:
        branches += '    if role_key != "developer":\n        run_openhands_role()\n'
    (company / "agent_runner.py").write_text(branches + "    await self.provider.complete(s, u)\n", encoding="utf-8")
    dev = "TemporaryDirectory()\n_MAX_FILES = 30\n_MAX_FILE_BYTES = 200000\n"
    if deletions:
        dev += 'raise AgentOutputError("does not support deletions")\n'
    else:
        dev += 'changed.append({"path": relative, "deleted": True})\n'
    if unplanned:
        dev += 'raise AgentOutputError(f"OpenHands created an unplanned file: {relative!r}")\n'
    (company / "openhands_developer.py").write_text(dev, encoding="utf-8")


def test_depth_flags_partial_loop_coverage(pa, tmp_path):
    _company_tree(tmp_path, loop_roles=1, total=9)
    f = next(d for d in pa.depth_findings(tmp_path / "brain") if "loop covers" in d["finding"])
    assert f["status"] == "PARTIAL"
    assert "1 of 9" in f["finding"]


def test_depth_flags_patch_contract(pa, tmp_path):
    _company_tree(tmp_path, unplanned=True)
    f = next(d for d in pa.depth_findings(tmp_path / "brain") if "Patch contract" in d["finding"])
    assert f["status"] == "PARTIAL"
    assert any("deletions forbidden" in e for e in f["evidence"])
    assert any("unplanned new files rejected" in e for e in f["evidence"])


def test_depth_passes_when_contract_allows_deletions_and_new_files(pa, tmp_path):
    _company_tree(tmp_path, deletions=False, unplanned=False)
    f = next(d for d in pa.depth_findings(tmp_path / "brain") if "Patch contract" in d["finding"])
    assert f["status"] == "OK"
    assert any("deletions allowed" in e for e in f["evidence"])
    assert any("unplanned new files allowed" in e for e in f["evidence"])


def test_depth_flags_missing_live_evidence(pa, tmp_path):
    _company_tree(tmp_path)
    f = next(d for d in pa.depth_findings(tmp_path / "brain") if "live issue" in d["finding"])
    assert f["status"] == "MISSING"


def test_depth_passes_when_every_role_loops(pa, tmp_path):
    _company_tree(tmp_path, loop_roles=3, total=3)
    f = next(d for d in pa.depth_findings(tmp_path / "brain") if "loop covers" in d["finding"])
    assert f["status"] == "OK"


def test_depth_counts_all_roles_when_general_loop_is_wired(pa, tmp_path):
    # Only the developer has an explicit branch, but the general loop covers the rest.
    _company_tree(tmp_path, loop_roles=1, total=9, general_loop=True)
    f = next(d for d in pa.depth_findings(tmp_path / "brain") if "loop covers" in d["finding"])
    assert f["status"] == "OK"
    assert "9 of 9" in f["finding"]
    assert "0 run single-shot" in f["finding"]


def test_depth_stays_partial_without_the_general_loop(pa, tmp_path):
    _company_tree(tmp_path, loop_roles=1, total=9, general_loop=False)
    f = next(d for d in pa.depth_findings(tmp_path / "brain") if "loop covers" in d["finding"])
    assert f["status"] == "PARTIAL"
    assert "1 of 9" in f["finding"]


def test_depth_flags_a_role_with_no_skill(pa, tmp_path):
    """Finding a missing skill is the Watcher's job (W7)."""
    _company_tree(tmp_path, total=3)
    f = next(d for d in pa.depth_findings(tmp_path / "brain") if "skill file" in d["finding"])
    assert f["status"] == "PARTIAL"
    assert "0 of 3" in f["finding"]
    assert any("rolea" in e for e in f["evidence"])


def test_depth_passes_when_every_role_has_a_skill(pa, tmp_path):
    _company_tree(tmp_path, total=3)
    skills = tmp_path / "brain" / "company" / "skills"
    skills.mkdir()
    for n in "abc":
        (skills / f"role{n}.md").write_text("# skill", encoding="utf-8")
    f = next(d for d in pa.depth_findings(tmp_path / "brain") if "skill file" in d["finding"])
    assert f["status"] == "OK"
    assert "3 of 3" in f["finding"]


def test_depth_flags_missing_skill_router(pa, tmp_path):
    _company_tree(tmp_path)
    f = next(d for d in pa.depth_findings(tmp_path / "brain") if "skill router" in d["finding"])
    assert f["status"] == "MISSING"


# --- gate: the fit-for-purpose floor (fix #1 of the 2026-11-07 audit) ----------------

def test_every_depth_finding_has_a_stable_id(pa, tmp_path):
    _company_tree(tmp_path)
    ids = [d.get("id") for d in pa.depth_findings(tmp_path / "brain")]
    assert all(ids), "every depth finding needs an id, or the gate cannot track it"
    assert len(ids) == len(set(ids)), "depth finding ids must be unique"


def test_gate_passes_when_nothing_regressed(pa, tmp_path):
    _company_tree(tmp_path)
    report = pa.audit(tmp_path / "brain", _purpose(tmp_path), tmp_path / "tests")
    baseline = pa.baseline_from(report)
    assert pa.gate_findings(report, baseline) == []


def test_gate_fails_on_a_regression(pa, tmp_path):
    _company_tree(tmp_path)
    report = pa.audit(tmp_path / "brain", _purpose(tmp_path), tmp_path / "tests")
    baseline = pa.baseline_from(report)
    baseline["depth"]["patch-contract"] = "OK"  # pretend it used to be OK
    failed = pa.gate_findings(report, baseline)
    assert [f["id"] for f in failed] == ["patch-contract"]
    assert "OK -> PARTIAL" in failed[0]["why"]


def test_gate_treats_new_findings_as_non_regressions(pa, tmp_path):
    _company_tree(tmp_path)
    report = pa.audit(tmp_path / "brain", _purpose(tmp_path), tmp_path / "tests")
    assert pa.gate_findings(report, {"depth": {}}) == []


def test_gate_reports_a_finding_with_no_id(pa):
    report = {"depth": [{"finding": "mystery", "status": "OK"}]}
    failed = pa.gate_findings(report, {"depth": {}})
    assert failed and failed[0]["why"] == "no stable id"


def test_render_gate_says_ok_when_clean(pa):
    assert pa.render_gate([], {"depth": {"a": "OK"}}).startswith("purpose gate: OK")


def test_render_gate_names_each_regression(pa):
    text = pa.render_gate([{"id": "x", "finding": "X broke", "why": "OK -> MISSING"}], {"depth": {}})
    assert "FAIL" in text and "x: X broke (OK -> MISSING)" in text

def _evidence(tmp_path: Path, name: str, body: str) -> None:
    d = tmp_path / "watcher" / "knowledge" / "evidence"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(body, encoding="utf-8")


def _trace_body(issue="issues/1", pull="pull/2", run="actions/runs/3",
                conversation="c0ffee1234abcd56", link="https://app.all-hands.dev/canvas/conversations/c0ffee1234abcd56"):
    return (
        "# Session agent loop\n\nStatus: LIVE — issue carried to a pull request\n\n"
        f"- issue: https://github.com/o/r/{issue}\n"
        f"- pull_request: https://github.com/o/r/{pull}\n"
        f"- run: https://github.com/o/r/{run}\n"
        f"- app_conversation_id: {conversation}\n"
        f"- link: {link}\n"
    )


def _github(states):
    """A fake `fetch` that answers by API path suffix."""
    def fetch(path: str):
        for suffix, payload in states.items():
            if path.endswith(suffix):
                return payload
        raise AssertionError(f"unexpected fetch {path}")
    return fetch


def _recorded_trace(pa, tmp_path, body):
    p = tmp_path / "e.md"
    p.write_text(body, encoding="utf-8")
    return pa.evidence_trace(p)


def _live_states(conversation="c0ffee1234abcd56", pull_created="2026-11-28T14:10:00Z"):
    return {
        "/issues/1": {"number": 1, "created_at": "2026-11-28T14:06:00Z",
                      "body": f"gap, filed by https://app.all-hands.dev/canvas/conversations/{conversation}"},
        "/pulls/2": {"number": 2, "created_at": pull_created,
                     "body": f"closes #1; opened by conversation {conversation}"},
        "/runs/3": {"id": 3, "status": "completed", "created_at": "2026-11-28T14:00:00Z"},
    }


def test_evidence_trace_reads_the_conversation_id(pa, tmp_path):
    trace = _recorded_trace(pa, tmp_path, _trace_body())
    assert trace["conversation"] == "c0ffee1234abcd56"
    assert trace["issue"].endswith("/issues/1")
    assert trace["run"].endswith("/actions/runs/3")


def test_evidence_trace_is_empty_for_a_dry_run(pa, tmp_path):
    p = tmp_path / "e.md"
    p.write_text(
        "# Session agent loop\n\nStatus: DRY RUN — no conversation started\n\n"
        "- app_conversation_id: (none)\n- link: (none)\n",
        encoding="utf-8",
    )
    assert not any(pa.evidence_trace(p).values())


def test_verify_trace_accepts_a_causal_chain(pa, tmp_path):
    trace = _recorded_trace(pa, tmp_path, _trace_body())
    state, why = pa.verify_trace(trace, _github(_live_states()))
    assert state == "verified", why
    assert "c0ffee1234abcd56" in why and "issue #1" in why and "pull request #2" in why


def test_verify_trace_refutes_artifacts_that_do_not_name_the_conversation(pa, tmp_path):
    """The actor who opens the PR is the same user either way; the conversation id is not."""
    trace = _recorded_trace(pa, tmp_path, _trace_body())
    states = _live_states()
    states["/pulls/2"]["body"] = "closes #1"
    state, why = pa.verify_trace(trace, _github(states))
    assert state == "missing" and "does not name conversation c0ffee1234abcd56" in why


def test_verify_trace_refutes_an_artifact_older_than_the_run(pa, tmp_path):
    trace = _recorded_trace(pa, tmp_path, _trace_body())
    states = _live_states(pull_created="2026-11-27T09:00:00Z")
    state, why = pa.verify_trace(trace, _github(states))
    assert state == "missing" and "existed before run 3 started" in why


def test_verify_trace_without_a_conversation_is_missing(pa, tmp_path):
    trace = _recorded_trace(pa, tmp_path, _trace_body(conversation="", link=""))
    state, why = pa.verify_trace(trace, _github(_live_states()))
    assert state == "missing" and "no conversation id" in why


def test_verify_trace_without_github_is_unverified(pa, tmp_path):
    trace = _recorded_trace(pa, tmp_path, _trace_body())
    state, _ = pa.verify_trace(trace, lambda path: None)
    assert state == "unverified"


def test_depth_reports_a_conversation_only_file_as_partial(pa, tmp_path):
    """The 2026-11-08 record proves the loop started; it never names an issue or a pull request."""
    _company_tree(tmp_path)
    _evidence(tmp_path, "session-loop-2.md", _trace_body(issue="pull/2", link=""))
    f = next(d for d in pa.depth_findings(tmp_path / "brain") if "live issue" in d["finding"])
    assert f["status"] == "PARTIAL"
    assert any("c0ffee1234abcd56" in row for row in f["evidence"])


def test_depth_passes_verified_trace_and_keeps_a_refuted_one_visible(pa, tmp_path):
    _company_tree(tmp_path)
    _evidence(tmp_path, "session-loop-live.md", _trace_body())
    _evidence(tmp_path, "session-loop-stale.md", _trace_body(pull="pull/4", conversation="badc0de1234abcd56"))
    states = _live_states()
    states["/pulls/4"] = {"number": 4, "created_at": "2026-11-27T09:00:00Z", "body": "x"}
    f = next(d for d in pa.depth_findings(tmp_path / "brain", _github(states)) if "live issue" in d["finding"])
    assert f["status"] == "OK"
    assert any("session-loop-live.md" in row for row in f["evidence"])
    assert any(row.startswith("refuted: session-loop-stale.md") for row in f["evidence"])


def test_depth_is_partial_when_every_trace_is_refuted(pa, tmp_path):
    _company_tree(tmp_path)
    _evidence(tmp_path, "session-loop-stale.md", _trace_body())
    states = _live_states()
    states["/pulls/2"]["body"] = "closes #1"
    f = next(d for d in pa.depth_findings(tmp_path / "brain", _github(states)) if "live issue" in d["finding"])
    assert f["status"] == "PARTIAL"


ENGINE_BRANCH = "brain/mission-523096880e41"


def _engine_body(branch=ENGINE_BRANCH, issue="issues/8", pull="pull/18", run="actions/runs/9"):
    return (
        "# Engine path\n\nStatus: LIVE — an owner issue carried to a merged pull request\n\n"
        "- repository: o/r\n"
        f"- branch: {branch}\n"
        f"- run: https://github.com/o/r/{run}\n"
        f"- issue: https://github.com/o/r/{issue}\n"
        f"- pull_request: https://github.com/o/r/{pull}\n"
    )


def _engine_states(branch=ENGINE_BRANCH, pull_ref=ENGINE_BRANCH,
                   pull_created="2026-10-11T14:47:27Z", comment_user="Bot",
                   comment_branch=None, comment_pull="https://github.com/o/r/pull/18",
                   comment_run="https://github.com/o/r/actions/runs/9"):
    comment = (f"- Branch: `{comment_branch or branch}`\n- Pull request: {comment_pull}\n"
               f"\nWorkflow run: {comment_run}")
    return {
        "/issues/8": {"number": 8, "created_at": "2026-10-11T12:28:21Z",
                      "body": "/brain simulate"},
        "/pulls/18": {"number": 18, "created_at": pull_created, "head": {"ref": pull_ref},
                      "body": "prepared by Brain's gated specialist workflow"},
        "/runs/9": {"id": 9, "status": "completed", "conclusion": "success",
                    "created_at": "2026-10-11T14:44:35Z"},
        "/issues/8/comments?per_page=100": [
            {"user": {"type": "User"}, "body": "please retry"},
            {"user": {"type": comment_user}, "body": comment},
        ],
    }


def test_evidence_trace_reads_the_runtime_mission_branch(pa, tmp_path):
    trace = _recorded_trace(pa, tmp_path, _engine_body())
    assert trace["branch"] == ENGINE_BRANCH
    assert trace["conversation"] == ""


def test_evidence_trace_ignores_a_branch_the_run_did_not_mint(pa, tmp_path):
    trace = _recorded_trace(pa, tmp_path, _engine_body(branch="main"))
    assert trace["branch"] == ""


def test_verify_trace_accepts_the_engine_path(pa, tmp_path):
    """The issue predates the run: the workflow fires on `issues: edited` too."""
    trace = _recorded_trace(pa, tmp_path, _engine_body())
    state, why = pa.verify_trace(trace, _github(_engine_states()))
    assert state == "verified", why
    assert ENGINE_BRANCH in why and "issue #8" in why and "pull request #18" in why


def test_verify_trace_refutes_a_pull_request_on_another_branch(pa, tmp_path):
    trace = _recorded_trace(pa, tmp_path, _engine_body())
    states = _engine_states(pull_ref="brain/mission-ffffffffffff")
    state, why = pa.verify_trace(trace, _github(states))
    assert state == "missing" and "not the branch brain/mission-523096880e41" in why


def test_verify_trace_refutes_an_engine_trace_a_person_commented(pa, tmp_path):
    trace = _recorded_trace(pa, tmp_path, _engine_body())
    state, why = pa.verify_trace(trace, _github(_engine_states(comment_user="User")))
    assert state == "missing" and "no bot comment" in why


def test_verify_trace_refutes_a_comment_that_omits_the_run(pa, tmp_path):
    trace = _recorded_trace(pa, tmp_path, _engine_body())
    states = _engine_states(comment_run="(not recorded)")
    state, why = pa.verify_trace(trace, _github(states))
    assert state == "missing" and "no bot comment" in why


def test_verify_trace_refutes_a_comment_naming_another_branch(pa, tmp_path):
    trace = _recorded_trace(pa, tmp_path, _engine_body())
    states = _engine_states(comment_branch="brain/mission-ffffffffffff")
    state, why = pa.verify_trace(trace, _github(states))
    assert state == "missing" and "no bot comment" in why


def test_depth_passes_on_a_verified_engine_trace(pa, tmp_path):
    _company_tree(tmp_path)
    _evidence(tmp_path, "engine-run.md", _engine_body())
    f = next(d for d in pa.depth_findings(tmp_path / "brain", _github(_engine_states()))
             if "live issue" in d["finding"])
    assert f["status"] == "OK"
    assert any("engine-run.md" in row for row in f["evidence"])
