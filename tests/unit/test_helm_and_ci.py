"""Unit tests validating Helm chart structure, secret hygiene, CI workflow, and install scripts."""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def test_helm_chart_structure_and_no_hardcoded_secrets() -> None:
    """Verify Helm Chart.yaml, values.yaml, and templates exist without hardcoded dev secrets."""
    chart_dir = REPO_ROOT / "deploy" / "helm" / "kubechain"
    assert (chart_dir / "Chart.yaml").is_file()
    assert (chart_dir / "values.yaml").is_file()

    chart = yaml.safe_load((chart_dir / "Chart.yaml").read_text(encoding="utf-8"))
    assert chart["apiVersion"] == "v2"
    assert chart["name"] == "kubechain"

    values_raw = (chart_dir / "values.yaml").read_text(encoding="utf-8")
    assert "kc_dev_secret" not in values_raw
    values = yaml.safe_load(values_raw)
    assert values["gateway"]["auth"]["enabled"] is True
    assert values["gateway"]["auth"]["existingSecret"] == ""

    templates_dir = chart_dir / "templates"
    for tmpl in [
        "_helpers.tpl",
        "rbac.yaml",
        "configmap.yaml",
        "operator.yaml",
        "gateway.yaml",
        "redis.yaml",
        "servicemonitor.yaml",
        "NOTES.txt",
    ]:
        assert (templates_dir / tmpl).is_file(), f"Missing Helm template: {tmpl}"


def test_ci_workflow_has_required_jobs() -> None:
    """Verify GitHub Actions CI workflow defines lint, test, helm/CRD, and container scan jobs."""
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yaml"
    assert ci_path.is_file()
    ci = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    jobs = set(ci["jobs"].keys())
    assert {
        "lint-and-typecheck",
        "test-suites",
        "helm-and-crd-validation",
        "container-build-and-scan",
    }.issubset(jobs)


def test_phase8_docs_and_install_script_exist() -> None:
    """Verify Phase 8 installation script and documentation exist."""
    assert (REPO_ROOT / "scripts" / "install-local.sh").is_file()
    assert (REPO_ROOT / "docs" / "installation.md").is_file()
    assert (REPO_ROOT / "docs" / "troubleshooting.md").is_file()


def test_dockerfiles_include_required_runtime_packages() -> None:
    """Verify Dockerfiles copy all required internal packages for non-root runtime."""
    gw_df = (REPO_ROOT / "gateway" / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY node_manager/" in gw_df
    assert "USER 10001" in gw_df

    op_df = (REPO_ROOT / "operator" / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY operator/" in op_df
    assert "USER 10001" in op_df
