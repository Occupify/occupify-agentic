import json
import shutil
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


def test_project_requirement_skills_load_typed_contract_metadata():
    registry = SkillRegistry()
    registry.scan(Path("skills"))

    expected = {
        "analyze-project-requirements": (
            "app.skill_schemas.project_requirements.RequirementAnalysisInput",
            "app.skill_schemas.project_requirements.RequirementAnalysisResult",
        ),
        "design-clarification-questions": (
            "app.skill_schemas.project_requirements.ClarificationInput",
            "app.skill_schemas.project_requirements.ClarificationResult",
        ),
        "build-project-specification": (
            "app.skill_schemas.project_requirements.SpecificationBuilderInput",
            "app.skill_schemas.project_requirements.SpecificationBuilderResult",
        ),
    }
    for name, (input_path, output_path) in expected.items():
        meta = registry.get(name)
        assert meta is not None
        assert meta.input_str == input_path
        assert meta.input_type is not None
        assert meta.output_str == output_path
        assert meta.output_type is not None
        assert meta.version == "1.0.0"
        assert len(meta.skill_version) == 12


def test_versioned_skill_requires_all_contract_components(tmp_path):
    skill_dir = tmp_path / "incomplete-contract"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: analyze-project-requirements\n"
        "description: Test\n"
        "version: 1.0.0\n"
        "input: app.skill_schemas.project_requirements.RequirementAnalysisInput\n"
        "output: app.skill_schemas.project_requirements.RequirementAnalysisResult\n"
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


def test_uc5_skill_validation_rejects_schema_valid_cross_input_mismatch(tmp_path):
    source_dir = Path("skills/project_requirements/analyze-project-requirements")
    skills_dir = tmp_path / "skills"
    skill_dir = skills_dir / "project_requirements" / source_dir.name
    skill_dir.parent.mkdir(parents=True)
    shutil.copytree(source_dir, skill_dir)

    input_path = skill_dir / "examples" / "normal.input.json"
    input_data = json.loads(input_path.read_text(encoding="utf-8"))
    input_data["existing_requirements"][0]["value"] = "Native mobile application"
    input_path.write_text(json.dumps(input_data), encoding="utf-8")

    with pytest.raises(SkillValidationError, match="Example pair normal"):
        validate_skills_directory(skills_dir)


def test_legacy_skill_without_input_and_version_remains_valid():
    registry = SkillRegistry()
    registry.scan(Path("skills"))
    legacy_meta = registry.get("extract-candidate-profile")
    assert legacy_meta is not None
    assert legacy_meta.input_str == ""
    assert legacy_meta.input_type is None
    assert legacy_meta.version == ""

    validate_skills_directory(Path("skills"))


def test_input_model_must_resolve_to_pydantic_base_model(tmp_path):
    skill_dir = tmp_path / "invalid-input-model"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: invalid-input-model\n"
        "description: Test\n"
        "input: app.agents.skill_registry.SkillRegistry\n"
        "output: app.skill_schemas.candidate.CandidateProfile\n"
        "shared_references: []\n"
        "tools: []\n"
        "used_by: []\n"
        "---\n"
        "Legacy contract.\n",
        encoding="utf-8",
    )

    with pytest.raises(SkillValidationError, match="Pydantic BaseModel"):
        validate_skills_directory(tmp_path)


def test_skill_version_stable_and_changes_with_content(tmp_path):
    skill_dir = tmp_path / "test_skill"
    skill_dir.mkdir()
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(
        "---\nname: ver-test\ndescription: Test\noutput: app.skill_schemas.candidate.CandidateProfile\n---\nPrompt v1\n",
        encoding="utf-8",
    )

    reg = SkillRegistry()
    reg.scan(tmp_path)
    v1 = reg.get("ver-test").skill_version
    assert len(v1) == 12

    # Stable on same content
    reg2 = SkillRegistry()
    reg2.scan(tmp_path)
    assert reg2.get("ver-test").skill_version == v1

    # Changes with prompt content
    skill_file.write_text(
        "---\nname: ver-test\ndescription: Test\noutput: app.skill_schemas.candidate.CandidateProfile\n---\nPrompt v2 modified\n",
        encoding="utf-8",
    )
    reg3 = SkillRegistry()
    reg3.scan(tmp_path)
    v2 = reg3.get("ver-test").skill_version
    assert v2 != v1
