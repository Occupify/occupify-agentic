# Skills Catalog

Auto-generated catalog of all verified skills in the service.

| Skill Name | Version | Output Model | Tools | Description |
|---|---|---|---|---|
| `apply-cv-revisions` | `0f62492f3157` | `app.skill_schemas.cv_improvement.ResumeData` | none | Applies approved and user-modified revisions to the CV, producing structured ResumeData for PDF rendering. |
| `assess-job-fit` | `19220757af3d` | `app.skill_schemas.matching.ProjectAssessment` | none | Assesses candidate fit against specific project job requirements and deliverables without calculating scores. |
| `compose-project-description` | `47a6a674b881` | `app.skill_schemas.project_drafts.ProjectDescriptionOutput` | none | Composes a concise, faithful Vietnamese project description strictly from committed Project Draft facts without fabricating scope, budget, or approvals. |
| `extract-candidate-profile` | `0256e461c9d9` | `app.skill_schemas.candidate.CandidateProfile` | none | Extracts structured candidate profile, technical skills, employment roles, and domain expertise from cleaned CV text. |
| `match-skills` | `c62e3902a6c8` | `app.skill_schemas.matching.SkillMatchResult` | none | Matches candidate profile skills against required project job skills using exact, equivalent, and implied rules. |
| `plan-job-search` | `0b55b9e267ea` | `app.skill_schemas.search.SearchDecision` | search_more | Formulates search strategies and invokes search_more to find additional relevant opportunities when initial candidate fit is low. |
| `suggest-cv-improvements` | `8ac8d647efe4` | `app.skill_schemas.cv_improvement.CvImprovementProposal` | none | Evaluates CV against JD, detects weak points (e.g., excessive CRUD cliches, lack of STAR metrics), and proposes concrete, structured improvement suggestions. |
| `understand-project-draft` | `4786c7bdef38` | `app.skill_schemas.project_drafts.DraftTurnUnderstanding` | none | Interprets an employer's Vietnamese/English chat turn into structured Project Draft updates, optional-field skips, option selections, suggestion proposals, preview requests, or Core draft creation consent. |
