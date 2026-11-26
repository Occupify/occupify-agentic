# M1 UC5 trace and synthetic evidence contract

Normal requests emit structured JSON through the existing application logger.
Each UC5 turn has a correlation ID equal to its primary run ID. Nested skill runs
have unique run IDs and link to the primary through parent_run_id. Mutation commit,
valid Agent output completion and ChatMessage persistence are separate events.
Turn latency starts at entry to handle(), including initialize/recover; failures
before the model also report elapsed latency. A turn can end with partial_failure
while earlier mutations remain committed and its recovery reply is saved to chat.

The internal synthetic API is a Python context manager, never an HTTP field,
environment flag, employer message, tool argument or model decision:

```python
from app.features.project_requirements.diagnostics import synthetic_evidence

records = []
with synthetic_evidence(
    case_id="UC5_01", case_run_id="execution_02",
    synthetic_data=True, sink=records.append,
):
    # Await the internal ChatService or UC5Orchestrator call using synthetic data.
    ...
```

The caller attests that every input, fixture and result is synthetic. IDs are
opaque fixture labels (1–64 ASCII letters, digits, underscore or hyphen), never
personal/session identifiers. The context populates AgentDeps.case_id/case_run_id,
the JSON trace and Pydantic AI run metadata. Identity and ownership still come from
the authenticated CurrentUser and owned ChatSession. Outside the context these
fields are absent, and the sink receives nothing. The context is task-local and
restored on exit, including exceptional exit.

Application trace remains content-free even in this mode. The separate caller-owned
sink receives version-local diagnostic envelopes containing event, case_id,
case_run_id, correlation_id, run_id, parent_run_id and payload. Tool argument
envelopes retain value/evidence; successful tool and nested skill result envelopes
retain validated business results; output envelopes retain ConsultationReply.
Error envelopes contain types/codes, excluding raw exceptions and error messages.
Credential-like dictionary keys are removed recursively and Bearer/sk-style
credentials in strings are redacted. This is defense in depth, not a detector for
all secrets or personal data: real data must never enter the synthetic context.

The sink owns storage/retention; it does not feed application logging. Sink failures
emit uc5.synthetic_evidence.delivery_failed and do not change business behavior.
An evaluation must check delivery and completeness before claiming success. M1
provides this API and its tests; no evaluation runner or scoring verifier is added.

The M2 presentation revision additionally records `uc5.model_messages` in this same
synthetic-only sink. It contains Pydantic AI's original message history, including
response attempts and retry feedback even when output validation fails. This is
raw model-conversation evidence, not a content-free error envelope; the synthetic
data attestation and retention obligations above apply to the whole history.
Normal application logging still receives no model message content.
