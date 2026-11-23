# Skills Catalog

Auto-generated catalog of all verified skills in the service.

| Skill Name | Version | Output Model | Tools | Description |
|---|---|---|---|---|
| `analyze-project-requirements` | `de2d5bad4582` | `app.skill_schemas.project_requirements.RequirementAnalysisResult` | none | Extracts employer-stated project requirements and identifies missing, ambiguous, or conflicting details while keeping suggestions separate. |
| `assess-job-fit` | `19220757af3d` | `app.skill_schemas.matching.ProjectAssessment` | none | Assesses candidate fit against specific project job requirements and deliverables without calculating scores. |
| `build-project-specification` | `8a3b5d0ff5f2` | `app.skill_schemas.project_requirements.SpecificationBuilderResult` | none | Organizes collected project requirements into a structured review proposal with scope, deliverables, constraints, roles, and unresolved information. |
| `design-clarification-questions` | `d2fb04163722` | `app.skill_schemas.project_requirements.ClarificationResult` | none | Designs concise, prioritized employer questions for missing, ambiguous, or conflicting project requirements, with optional answers and explicit skip support. |
| `extract-candidate-profile` | `0256e461c9d9` | `app.skill_schemas.candidate.CandidateProfile` | none | Extracts structured candidate profile, technical skills, employment roles, and domain expertise from cleaned CV text. |
| `match-skills` | `c62e3902a6c8` | `app.skill_schemas.matching.SkillMatchResult` | none | Matches candidate profile skills against required project job skills using exact, equivalent, and implied rules. |
| `plan-job-search` | `0b55b9e267ea` | `app.skill_schemas.search.SearchDecision` | search_more | Formulates search strategies and invokes search_more to find additional relevant opportunities when initial candidate fit is low. |
