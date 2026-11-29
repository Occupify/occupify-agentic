"""Pure M4 snapshot/serialization rules. No model, DB, network or authority source."""

import base64
import hashlib
import json
import re
import secrets
import unicodedata
from dataclasses import dataclass
from decimal import Decimal

from app.features.project_drafts.schemas import DescriptionCandidate, DraftState, typed_value

CORE_OPTIONAL = {
    "start_price": "startPrice",
    "due_date": "dueDate",
    "experience_level": "experienceLevel",
    "start_date": "startDate",
    "end_date": "endDate",
}


def canonical_json(value):
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("INVALID_PRICE")
        return format(value, "f")
    if isinstance(value, dict):
        return (
            "{"
            + ",".join(
                json.dumps(str(k), ensure_ascii=False) + ":" + canonical_json(v)
                for k, v in sorted(value.items())
            )
            + "}"
        )
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonical_json(v) for v in value) + "]"
    if isinstance(value, float):
        raise ValueError("FLOAT_NOT_ALLOWED")
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def validate_slots(state, policy):
    if state.missing_required:
        raise ValueError("MISSING_REQUIRED")
    for field, slot in state.slots.items():
        if slot.status == "SET":
            typed_value(field, slot.value)
            if field in {"due_date", "start_date", "end_date"}:
                policy.validate(field, slot.value)
    start, end = state.slots["start_date"], state.slots["end_date"]
    if start.status == end.status == "SET" and end.value < start.value:
        raise ValueError("END_BEFORE_START")


def snapshot_content(
    state: DraftState, candidate: DescriptionCandidate, policy, *, render_version=2
):
    validate_slots(state, policy)
    if candidate.input_hash != state.input_hash() or candidate.input_revision > state.revision:
        raise ValueError("STALE_DESCRIPTION")
    body = {
        "title": state.slots["title"].value,
        "period": state.slots["period"].value,
        "description": candidate.text,
    }
    omissions = {}
    for field, key in CORE_OPTIONAL.items():
        slot = state.slots[field]
        if slot.status == "SET":
            body[key] = typed_value(field, slot.value)
        else:
            issue = (
                next((i for i in reversed(state.issues) if i.field_id == field), None)
                if slot.status == "UNSET"
                else None
            )
            omissions[key] = {
                "status": slot.status,
                "raw_text": slot.raw_text,
                "pending_date": slot.pending_date.model_dump(mode="json")
                if slot.pending_date
                else None,
                "rejected_candidate": issue.model_dump(mode="json") if issue else None,
            }
    content = {
        "policy_version": 1,
        "input_hash": state.input_hash(),
        "facts": {k: v.model_dump(mode="json") for k, v in state.slots.items()},
        "description_candidate": candidate.model_dump(mode="json"),
        "body_json": canonical_json(body),
        "omissions": omissions,
    }
    if render_version == 2:
        content["render_version"] = 2
    elif render_version != 1:
        raise ValueError("UNKNOWN_PREVIEW_RENDER_VERSION")
    return content


def new_code():
    return base64.b32encode(secrets.token_bytes(10)).decode()


def confirmation_command(message):
    match = re.fullmatch(
        r"XÁC NHẬN BẢN NHÁP ([A-Z2-7]{16})", unicodedata.normalize("NFC", message).strip()
    )
    return match[1] if match else None


def _render_legacy_preview(content, version, revision, content_hash, code):
    body = json.loads(content["body_json"], parse_float=Decimal)
    lines = [
        f"Preview bản nháp #{version} · revision {revision}",
        f"Hash: {content_hash}",
        f"Tên dự án: {body['title']}",
        f"Cách tính giá: {body['period']}",
        "Mô tả đầy đủ:",
        body["description"],
    ]
    for key in CORE_OPTIONAL.values():
        omission = content["omissions"].get(key)
        pending = omission["pending_date"] if omission else None
        lines.append(
            f"{key}: {body[key]}"
            if key in body
            else f"{key}: không gửi ({ {'UNSET': 'chưa cung cấp', 'UNKNOWN': 'chưa quyết định', 'SKIPPED': 'đã bỏ qua'}[omission['status']] }"
            + (
                "; đã giữ phần ngày "
                + str(pending.get("day") or "chưa có mốc")
                + ", cần làm rõ giờ/mốc ngày"
                if pending
                else ""
            )
            + (
                "; giá trị trước chưa hợp lệ"
                if omission and omission.get("rejected_candidate")
                else ""
            )
            + ")"
        )
    lines.append("Nguồn đã ghi nhận (không bao gồm gợi ý chưa chọn):")
    for field in ("overview", "goal", "deliverables", "audience", "exclusions"):
        slot = content["facts"][field]
        lines.append(
            f"{field}: {slot['value']}" if slot["status"] == "SET" else f"{field}: {slot['status']}"
        )
    raw_sources = list(
        dict.fromkeys(
            slot["raw_text"] for slot in content["facts"].values() if slot.get("raw_text")
        )
    )
    if raw_sources:
        lines.append(
            "Nguyên văn nguồn/giới hạn đã ghi nhận (để đối chiếu, không phải nội dung mới):"
        )
        lines.extend(raw_sources)
    lines += [
        "Chỉ bản nháp trên Agent; chưa tạo Project/Job trên Core.",
        "Nếu duyệt đúng toàn bộ Preview trên, copy và gửi riêng nguyên câu:",
        f"XÁC NHẬN BẢN NHÁP {code}",
        "Có thể yêu cầu sửa/viết lại hoặc chưa đồng ý; optional không bắt buộc.",
    ]
    return "\n".join(lines)


PERIOD_LABELS = {
    "FIXED": "Trọn gói",
    "HOURLY": "Theo giờ",
    "DAY": "Theo ngày",
    "WEEKLY": "Theo tuần",
    "MONTHLY": "Theo tháng",
}
OPTIONAL_LABELS = {
    "startPrice": "Giá khởi điểm",
    "experienceLevel": "Mức kinh nghiệm",
    "startDate": "Ngày bắt đầu",
    "endDate": "Ngày kết thúc",
    "dueDate": "Hạn bàn giao",
}


def render_preview(content, version, revision, content_hash, code):
    render_version = content.get("render_version", 1)
    if render_version == 1:
        return _render_legacy_preview(content, version, revision, content_hash, code)
    if render_version != 2:
        raise ValueError("UNKNOWN_PREVIEW_RENDER_VERSION")
    body = json.loads(content["body_json"], parse_float=Decimal)
    lines = [
        "Bản nháp dự án",
        f"Tên dự án: {body['title']}",
        "",
        "Mô tả đầy đủ:",
        body["description"],
        "",
        f"Cách tính giá: {PERIOD_LABELS[body['period']]}",
    ]
    for key, label in OPTIONAL_LABELS.items():
        if key in body:
            value = body[key]
            if key == "experienceLevel":
                value = {"ENTRY": "Cơ bản", "INTERMEDIATE": "Trung cấp", "EXPERT": "Chuyên gia"}[
                    value
                ]
            lines.append(f"{label}: {value}")
        else:
            omission = content["omissions"][key]
            status = {
                "UNSET": "chưa cung cấp",
                "UNKNOWN": "chưa quyết định",
                "SKIPPED": "đã bỏ qua",
            }[omission["status"]]
            pending = omission.get("pending_date")
            detail = "; đã giữ phần ngày, còn thiếu giờ hoặc mốc rõ ràng" if pending else ""
            if omission.get("rejected_candidate"):
                detail += "; giá trị trước chưa hợp lệ"
            lines.append(f"{label}: {status}{detail}; chưa gửi thông tin này")
    for field, label in [("audience", "Đối tượng"), ("exclusions", "Phần không thực hiện")]:
        slot = content["facts"][field]
        lines.append(
            f"{label}: {slot['value']}"
            if slot["status"] == "SET"
            else f"{label}: chưa cung cấp"
            if slot["status"] == "UNSET"
            else f"{label}: "
            + {"UNKNOWN": "chưa quyết định", "SKIPPED": "đã bỏ qua"}[slot["status"]]
        )
    lines += [
        "",
        "Thông tin bổ sung không bắt buộc; những mục chưa có sẽ không gửi sang Core.",
        "Chỉ bản nháp trên Agent; chưa tạo Project/Job trên Core.",
        "Nếu duyệt đúng toàn bộ bản nháp trên, copy và gửi riêng nguyên câu:",
        f"XÁC NHẬN BẢN NHÁP {code}",
        "Bạn có thể yêu cầu sửa hoặc viết lại trước khi duyệt. Duyệt bản nháp chưa phải xác nhận tạo Project thật.",
    ]
    return "\n".join(lines)


@dataclass(frozen=True)
class CreateProjectExport:
    request_body_json: str
    draft_id: str
    preview_version: int
    content_hash: str

    @property
    def request_body(self):
        return json.loads(self.request_body_json, parse_float=Decimal)
