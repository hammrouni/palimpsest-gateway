"""VOS-412 QA: polish deliverable verifiable from files on disk.

Covers the VOS-43 acceptance items that had no automated coverage:
description one-liner, topics, README provider completeness and
base-URL docs, and version/email alignment after fix round 2.
Pure file checks - no network, no secrets.
"""
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
USER_GUIDE = (ROOT / "docs" / "USER_GUIDE.md").read_text(encoding="utf-8")
PYPROJECT_TEXT = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
PYPROJECT = tomllib.loads(PYPROJECT_TEXT)

PROVIDERS = ["openai", "anthropic", "google", "openrouter", "mistral", "groq", "custom"]


def test_description_is_clean_one_liner_under_100_chars():
    desc = PYPROJECT["project"]["description"]
    assert desc == desc.strip()
    assert "\n" not in desc
    assert 0 < len(desc) < 100, len(desc)
    assert not desc.endswith("...")
    # old truncated text must be gone
    assert "...with failover and session continu..." not in desc


def test_topics_cover_required_set():
    kw = set(PYPROJECT["project"].get("keywords", []))
    for t in ["llm", "api-gateway", "openai-compatible", "failover", "fastapi", "self-hosted"]:
        assert t in kw, t


def test_readme_banner_lists_all_7_providers():
    # banner line at top (line 9)
    lines = README.splitlines()
    assert "Mistral" in lines[8] and "Groq" in lines[8] and "custom" in lines[8].lower(), lines[8]


def test_readme_provider_table_and_config_row_list_all_7():
    for p in PROVIDERS:
        assert f"`{p}`" in README, p
    # the settings reference lives in the user guide, not the README
    assert "PALIMPSEST_PROVIDER_NAME" in USER_GUIDE
    # config row explicitly names all 7
    m = re.search(r"PALIMPSEST_PROVIDER_NAME.*?mistral.*?groq.*?custom", USER_GUIDE, re.DOTALL)
    assert m, "config row missing mistral/groq/custom"


def test_readme_documents_base_url_overrides():
    assert "PALIMPSEST_MISTRAL_BASE_URL" in README
    assert "PALIMPSEST_GROQ_BASE_URL" in README
    assert "PALIMPSEST_CUSTOM_BASE_URL" in README


def test_readme_has_badges_quickstart_config_security_and_provider_example():
    assert README.count("![") >= 5  # badges
    assert "## Quick start" in README
    assert "## Configuration reference" in USER_GUIDE
    assert "## Security notes" in README
    # one provider example (openai client snippet)
    assert 'client = OpenAI(' in README or 'OpenAI(base_url' in README


def test_no_launch_plan_at_root_and_changelog_present():
    assert not (ROOT / "LAUNCH_MARKETING_PLAN.md").exists()
    assert (ROOT / "CHANGELOG.md").exists()
    assert (ROOT / ".env.example").exists()
