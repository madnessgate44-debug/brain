"""Tests for scripts/agent_status.py — the W1/W4 check over the three agents."""

import importlib.util
from pathlib import Path

import pytest

_MODULE = Path(__file__).resolve().parents[1] / "scripts" / "agent_status.py"


@pytest.fixture(scope="module")
def status():
    spec = importlib.util.spec_from_file_location("agent_status", _MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _repo(tmp_path: Path) -> Path:
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "watcher-daily.yml").write_text("on:\n  schedule:\n    - cron: '0 6 * * *'\n", encoding="utf-8")
    (wf / "shadow-audit.yml").write_text("on:\n  pull_request:\n", encoding="utf-8")
    return tmp_path


def test_classifies_workflows_by_name(status, tmp_path):
    owned = status.classify_workflows(_repo(tmp_path))
    assert "watcher-daily.yml" in owned["watcher"]
    assert "shadow-audit.yml" in owned["shadow"]
    assert owned["session"] == []


def test_session_workflow_is_assigned_to_session_not_watcher(status, tmp_path):
    repo = _repo(tmp_path)
    # A session workflow that also touches watcher paths must land on the session agent only.
    (repo / ".github" / "workflows" / "session-agent-loop.yml").write_text(
        "on:\n  schedule:\n    - cron: '0 5 * * *'\njobs:\n  x:\n    steps:\n"
        "      - run: python3 scripts/start_session_loop.py\n"
        "      - run: python3 watcher/knowledge/tools/purpose_audit.py\n",
        encoding="utf-8",
    )
    owned = status.classify_workflows(repo)
    assert "session-agent-loop.yml" in owned["session"]
    assert "session-agent-loop.yml" not in owned["watcher"]


def test_scheduled_detects_cron_only(status, tmp_path):
    scheduled = status.scheduled_workflows(_repo(tmp_path))
    assert "watcher-daily.yml" in scheduled
    assert "shadow-audit.yml" not in scheduled


def test_session_loop_passes_when_its_workflow_is_scheduled(status, tmp_path):
    repo = _repo(tmp_path)
    (repo / ".github" / "workflows" / "session-agent-loop.yml").write_text(
        "on:\n  schedule:\n    - cron: '0 5 * * *'\njobs:\n  x:\n    steps:\n"
        "      - run: python3 scripts/start_session_loop.py\n",
        encoding="utf-8",
    )
    report = status.build(repo, commits=0)
    by = {a["agent"]: a for a in report["agents"]}
    assert by["session"]["has_scheduled_loop"] is True
    assert "session" not in report["open_gaps"]


def test_missing_expected_flags_a_scheduled_agent_that_lost_its_loop(status, tmp_path):
    repo = _repo(tmp_path)
    # Shadow's only workflow is unscheduled, so it is expected-scheduled but has no cron.
    report = status.build(repo, commits=0)
    assert "shadow" in report["missing_expected"]


def test_render_names_the_open_gap(status, tmp_path):
    text = status.render(status.build(_repo(tmp_path), commits=0))
    assert "session" in text
    assert "W4" in text


def _git_repo(tmp_path: Path, docs_only: int, code: int) -> Path:
    import subprocess

    repo = _repo(tmp_path)
    def git(*a):
        subprocess.run(["git", *a], cwd=repo, capture_output=True, text=True, check=True,
                       env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                            "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin"})
    git("init", "-q")
    for i in range(code):
        (repo / f"c{i}.py").write_text("x=1\n", encoding="utf-8")
        git("add", "-A"); git("commit", "-qm", f"code {i}")
    for i in range(docs_only):
        (repo / f"d{i}.md").write_text("x\n", encoding="utf-8")
        git("add", "-A"); git("commit", "-qm", f"doc {i}")
    return repo


def _git(repo: Path, *args: str) -> None:
    import subprocess

    subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
        env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
             "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin"},
    )


def _shallow_clone(src: Path, dest: Path) -> Path:
    """A depth-1 clone, which is what `actions/checkout` produces by default."""
    import subprocess

    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", f"file://{src}", str(dest)],
        capture_output=True, text=True, check=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    return dest


def test_report_only_ratio_and_gate(status, tmp_path):
    repo = _git_repo(tmp_path, docs_only=8, code=2)  # 8/10 = 80%
    report = status.build(repo, commits=60)
    assert report["report_only"] == 8 and report["commits_with_files"] == 10
    assert report["report_only_pct"] == 80.0
    assert report["report_only_over_limit"] is True  # 80% > 40% ratchet


def test_gate_passes_below_the_ratchet(status, tmp_path):
    repo = _git_repo(tmp_path, docs_only=1, code=9)  # 10%
    report = status.build(repo, commits=60)
    assert report["report_only_over_limit"] is False


def test_render_shows_the_fail_line(status, tmp_path):
    repo = _git_repo(tmp_path, docs_only=8, code=2)
    text = status.render(status.build(repo, commits=60))
    assert "FAIL" in text and "ratchet" in text


def _false_pass_repo(tmp_path: Path) -> Path:
    """80% report-only (a real FAIL) whose tip commit is code, so a depth-1 sample reads 0%."""
    src = _git_repo(tmp_path / "src", docs_only=8, code=2)
    (src / "c_last.py").write_text("x=1\n", encoding="utf-8")
    _git(src, "add", "-A")
    _git(src, "commit", "-qm", "code last")
    return _shallow_clone(src, tmp_path / "clone")


def test_shallow_history_is_not_reported_as_a_passing_ratio(status, tmp_path):
    clone = _false_pass_repo(tmp_path)
    # The depth-1 sample is the tip alone, so the ratio reads 0/1 — a false pass this fixes.
    assert status.report_only_ratio(clone, 60) == (0, 1)
    report = status.build(clone, commits=60)
    assert report["history_shallow"] is True
    assert report["report_only_measured"] is False
    text = status.render(report)
    assert "NOT MEASURED" in text
    assert "Report-only commits:" not in text


def test_full_history_reports_the_real_ratio(status, tmp_path):
    src = _git_repo(tmp_path / "src", docs_only=8, code=2)
    (src / "c_last.py").write_text("x=1\n", encoding="utf-8")
    _git(src, "add", "-A")
    _git(src, "commit", "-qm", "code last")
    report = status.build(src, commits=60)
    assert report["report_only_measured"] is True
    assert report["report_only"] == 8 and report["commits_with_files"] == 11


def test_main_fails_closed_when_it_cannot_measure(status, tmp_path):
    import subprocess
    import sys

    clone = _false_pass_repo(tmp_path)
    r = subprocess.run(
        [sys.executable, str(_MODULE), "--repo", str(clone), "--commits", "60"],
        capture_output=True, text=True, timeout=60,
    )
    assert r.returncode == 1, r.stdout
    assert "NOT MEASURED" in r.stdout


def test_every_workflow_that_runs_the_ratchet_checks_out_full_history():
    """A depth-1 checkout makes the W1 ratio a sample of one. Every caller must ask for history."""
    workflows = _MODULE.parents[1] / ".github" / "workflows"
    offenders = []
    for path in sorted(workflows.glob("*.yml")):
        lines = path.read_text(encoding="utf-8").splitlines()
        call = next((i for i, line in enumerate(lines) if "scripts/agent_status.py" in line), None)
        if call is None:
            continue
        checkout = next((i for i in range(call, -1, -1) if "actions/checkout" in lines[i]), None)
        block = lines[checkout : checkout + 5] if checkout is not None else []
        if not any("fetch-depth: 0" in line for line in block):
            offenders.append(path.name)
    assert not offenders, (
        "these workflows run agent_status.py without full history, so the W1 ratio is "
        f"computed from one commit: {offenders}"
    )
