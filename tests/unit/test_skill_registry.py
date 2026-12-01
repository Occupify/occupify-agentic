from pathlib import Path

import pytest

from app.agents.skill_registry import (
    SkillRegistry,
    SkillValidationError,
    generate_catalog_markdown,
    validate_skills_directory,
)
from app.skill_schemas.candidate import CandidateProfile


def test_library_is_valid():
    # Validates service-wide skills library
    skills_dir = Path("skills")
    if skills_dir.exists():
        errors = validate_skills_directory(skills_dir)
        assert len(errors) == 0, f"Skills library validation failed: {errors}"


def test_registry_rejects_invalid_skill():
    fixtures_dir = Path("tests/fixtures/skills_invalid")

    # 1. Duplicate name
    with pytest.raises(SkillValidationError) as exc:
        validate_skills_directory(fixtures_dir / "broken_duplicate_name")
    assert "duplicate" in str(exc.value).lower()

    # 2. Unknown output model
    with pytest.raises(SkillValidationError) as exc:
        validate_skills_directory(fixtures_dir / "broken_unknown_output")
    assert "output" in str(exc.value).lower()

    # 3. Missing shared reference
    with pytest.raises(SkillValidationError) as exc:
        validate_skills_directory(fixtures_dir / "broken_missing_shared_ref")
    assert "reference" in str(exc.value).lower() or "missing" in str(exc.value).lower()

    # 4. Tool not allowed
    with pytest.raises(SkillValidationError) as exc:
        validate_skills_directory(fixtures_dir / "broken_tool_not_allowed")
    assert "tool" in str(exc.value).lower()

    # 5. Invalid example
    with pytest.raises(SkillValidationError) as exc:
        validate_skills_directory(fixtures_dir / "broken_invalid_example")
    assert "example" in str(exc.value).lower()


def test_catalog_is_current():
    catalog_file = Path("skills/catalog.md")
    if catalog_file.exists():
        expected_md = generate_catalog_markdown(Path("skills"))
        actual_md = catalog_file.read_text(encoding="utf-8")
        assert actual_md.strip() == expected_md.strip()


def test_output_type_comes_from_frontmatter():
    registry = SkillRegistry()
    registry.scan(Path("skills"))
    meta = registry.get("extract-candidate-profile")
    assert meta is not None
    assert meta.output_type is CandidateProfile


def test_retired_skills_are_absent_and_main_cv_skills_remain():
    registry = SkillRegistry()
    registry.scan(Path("skills"))
    for name in (
        "analyze-project-requirements",
        "design-clarification-questions",
        "build-project-specification",
    ):
        assert registry.get(name) is None
    for name in (
        "apply-cv-revisions",
        "suggest-cv-improvements",
        "extract-candidate-profile",
        "match-skills",
    ):
        assert registry.get(name) is not None


def test_versioned_skill_requires_all_contract_components(tmp_path):
    skill_dir = tmp_path / "incomplete-contract"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: sample-versioned-skill\n"
        "description: Test\n"
        "version: 1.0.0\n"
        "input: app.skill_schemas.candidate.CandidateProfile\n"
        "output: app.skill_schemas.candidate.CandidateProfile\n"
        "shared_references: []\n"
        "tools: []\n"
        "used_by: []\n"
        "---\n"
        "# Metadata\nIncomplete contract.\n",
        encoding="utf-8",
    )

    with pytest.raises(SkillValidationError) as exc:
        validate_skills_directory(tmp_path)
    message = str(exc.value)
    assert "Instructions" in message
    assert "Input Schema" in message
    assert "Output Schema" in message
    assert "Constraints" in message
    assert "Examples" in message
    assert "Final Check" in message
