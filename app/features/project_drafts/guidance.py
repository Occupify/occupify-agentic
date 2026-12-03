"""Natural Vietnamese field guidance, icons, and tailored questions for UC5 V2."""

from dataclasses import dataclass

from app.features.project_drafts.schemas import REQUIRED, DraftState, FieldId


@dataclass(frozen=True)
class FieldGuidance:
    explanation: str
    writing_hint: str


FIELD_ICONS: dict[FieldId, str] = {
    FieldId.OVERVIEW: "📝",
    FieldId.TITLE: "🏷️",
    FieldId.GOAL: "🎯",
    FieldId.DELIVERABLES: "📦",
    FieldId.PERIOD: "💰",
    FieldId.START_PRICE: "💵",
    FieldId.EXPERIENCE: "🧑‍💻",
    FieldId.START_DATE: "📅",
    FieldId.END_DATE: "🏁",
    FieldId.DUE_DATE: "⏰",
    FieldId.AUDIENCE: "👥",
    FieldId.EXCLUSIONS: "🚫",
}

FIELD_GUIDANCE = {
    FieldId.TITLE: FieldGuidance(
        "Tên ngắn gọn để nhận biết dự án của bạn.",
        "Ví dụ: «Landing page quảng bá thương hiệu thể thao» hoặc nhờ mình gợi ý vài tên.",
    ),
    FieldId.OVERVIEW: FieldGuidance(
        "Mô tả ngắn gọn sản phẩm hoặc dịch vụ bạn muốn xây dựng.",
        "Chỉ cần 1–2 câu về sản phẩm, đối tượng và phạm vi chính.",
    ),
    FieldId.GOAL: FieldGuidance(
        "Kết quả chính bạn mong muốn đạt được từ dự án.",
        "Ví dụ: tăng nhận diện thương hiệu, thu hút khách hàng tiềm năng… hoặc nhờ mình gợi ý.",
    ),
    FieldId.DELIVERABLES: FieldGuidance(
        "Các hạng mục, trang hoặc tính năng cụ thể bạn muốn nhận bàn giao.",
        "Bạn có thể liệt kê trực tiếp hoặc nhờ mình gợi ý A/B/C để chọn.",
    ),
    FieldId.PERIOD: FieldGuidance(
        "Hình thức tính phí cho dự án: trọn gói, theo giờ, theo ngày, theo tuần hoặc theo tháng.",
        "Chọn 1 hình thức: Trọn gói (FIXED), Theo giờ (HOURLY), Theo ngày (DAY), Theo tuần (WEEKLY) hoặc Theo tháng (MONTHLY).",
    ),
    FieldId.START_PRICE: FieldGuidance(
        "Ngân sách hoặc mức giá khởi điểm dự kiến cho dự án.",
        "Nhập số tiền cụ thể nếu đã có (ví dụ: 15.000.000), hoặc nhắn «bỏ qua» nếu chưa chốt.",
    ),
    FieldId.AUDIENCE: FieldGuidance(
        "Nhóm người dùng hoặc khách hàng mục tiêu của sản phẩm.",
        "Nêu ngắn gọn nhóm đối tượng chính, hoặc nhắn «bỏ qua».",
    ),
    FieldId.EXCLUSIONS: FieldGuidance(
        "Những phần việc hoặc tính năng bạn muốn không đưa vào dự án.",
        "Ví dụ: không tích hợp thanh toán online, không làm app mobile… hoặc nhắn «bỏ qua».",
    ),
    FieldId.EXPERIENCE: FieldGuidance(
        "Cấp độ kinh nghiệm mong muốn ở người thực hiện dự án.",
        "Chọn Cơ bản (ENTRY), Trung cấp (INTERMEDIATE) hoặc Chuyên gia (EXPERT), hoặc nhắn «bỏ qua».",
    ),
    FieldId.START_DATE: FieldGuidance(
        "Mốc ngày giờ dự kiến bắt đầu dự án (theo giờ Việt Nam).",
        "Ví dụ: 15/12/2026 09:00, hoặc nhắn «bỏ qua».",
    ),
    FieldId.END_DATE: FieldGuidance(
        "Mốc ngày giờ dự kiến hoàn thành công việc (theo giờ Việt Nam).",
        "Ví dụ: 15/01/2027 18:00 (từ ngày bắt đầu trở đi), hoặc nhắn «bỏ qua».",
    ),
    FieldId.DUE_DATE: FieldGuidance(
        "Ngày muộn nhất bạn muốn nhận bàn giao sản phẩm.",
        "Ví dụ: 20/01/2027 hoặc «5 ngày sau ngày kết thúc», hoặc nhắn «bỏ qua».",
    ),
}

FIELD_QUESTIONS: dict[FieldId, str] = {
    FieldId.OVERVIEW: (
        "📝 **Tổng quan dự án:** Bạn có thể chia sẻ ngắn gọn mình đang muốn xây dựng sản phẩm hoặc dịch vụ gì không?"
    ),
    FieldId.TITLE: (
        "🏷️ **Tên dự án:** Bạn muốn đặt tên ngắn gọn cho dự án này là gì? "
        "*(Có thể tự đặt hoặc nhắn «gợi ý» để mình đề xuất vài tên nhé.)*"
    ),
    FieldId.GOAL: (
        "🎯 **Mục tiêu dự án:** Kết quả chính bạn mong muốn đạt được từ dự án này là gì? "
        "*(Ví dụ: tăng nhận diện thương hiệu, thu hút khách đăng ký… hoặc nhờ mình gợi ý nhé.)*"
    ),
    FieldId.DELIVERABLES: (
        "📦 **Sản phẩm bàn giao:** Bạn muốn nhận cụ thể những hạng mục, trang hoặc tính năng nào? "
        "*(Có thể liệt kê trực tiếp hoặc nhờ mình gợi ý A/B/C để chọn.)*"
    ),
    FieldId.PERIOD: (
        "💰 **Cách tính giá:** Bạn muốn tính phí dự án theo hình thức nào?\n"
        "• **Trọn gói** (FIXED)\n"
        "• **Theo giờ** (HOURLY) / **Theo ngày** (DAY)\n"
        "• **Theo tuần** (WEEKLY) / **Theo tháng** (MONTHLY)"
    ),
    FieldId.START_PRICE: (
        "💵 **Giá khởi điểm** *(tùy chọn)*: Bạn có mức ngân sách cụ thể nào dự kiến không? "
        "*(Ví dụ: 15.000.000 — hoặc nhắn «bỏ qua» nếu chưa cần chốt.)*"
    ),
    FieldId.EXPERIENCE: (
        "🧑‍💻 **Mức kinh nghiệm** *(tùy chọn)*: Bạn mong muốn người thực hiện ở cấp độ nào — "
        "**Cơ bản** (Entry), **Trung cấp** (Intermediate) hay **Chuyên gia** (Expert)? *(Hoặc nhắn «bỏ qua».)*"
    ),
    FieldId.START_DATE: (
        "📅 **Ngày bắt đầu** *(tùy chọn)*: Bạn dự kiến bắt đầu vào ngày giờ nào? "
        "*(Ví dụ: 15/12/2026 09:00 — hoặc nhắn «bỏ qua».)*"
    ),
    FieldId.END_DATE: (
        "🏁 **Ngày kết thúc** *(tùy chọn)*: Bạn dự kiến hoàn thành công việc vào ngày giờ nào? "
        "*(Ví dụ: 15/01/2027 18:00 — hoặc nhắn «bỏ qua».)*"
    ),
    FieldId.DUE_DATE: (
        "⏰ **Hạn bàn giao** *(tùy chọn)*: Bạn muốn nhận sản phẩm muộn nhất vào ngày nào? "
        "*(Ví dụ: 20/01/2027 hoặc «5 ngày sau ngày kết thúc» — hoặc nhắn «bỏ qua».)*"
    ),
    FieldId.AUDIENCE: (
        "👥 **Đối tượng sử dụng** *(tùy chọn)*: Sản phẩm này hướng tới nhóm khách hàng hoặc người dùng nào? "
        "*(Hoặc nhắn «bỏ qua».)*"
    ),
    FieldId.EXCLUSIONS: (
        "🚫 **Phạm vi loại trừ** *(tùy chọn)*: Có phần việc hoặc tính năng nào bạn muốn **không** đưa vào dự án không? "
        "*(Ví dụ: không tích hợp thanh toán — hoặc nhắn «bỏ qua».)*"
    ),
}

# Natural consulting order for the 5 required fields (idea -> name -> goal -> scope -> pricing).
REQUIRED_QUESTION_ORDER = (
    FieldId.OVERVIEW,
    FieldId.TITLE,
    FieldId.GOAL,
    FieldId.DELIVERABLES,
    FieldId.PERIOD,
)

# A second question is optional and only useful for these adjacent required groups.
RELATED_QUESTION_GROUPS = {
    frozenset((FieldId.TITLE, FieldId.OVERVIEW)),
    frozenset((FieldId.OVERVIEW, FieldId.GOAL)),
    frozenset((FieldId.GOAL, FieldId.DELIVERABLES)),
}


def question_help(field_id: FieldId) -> str:
    guide = FIELD_GUIDANCE[FieldId(field_id)]
    return f"{guide.explanation} {guide.writing_hint}"


def format_field_question(field_id: FieldId) -> str:
    return FIELD_QUESTIONS[FieldId(field_id)]


OPTIONAL_ORDER = (
    FieldId.START_PRICE,
    FieldId.EXPERIENCE,
    FieldId.START_DATE,
    FieldId.END_DATE,
    FieldId.DUE_DATE,
    FieldId.AUDIENCE,
    FieldId.EXCLUSIONS,
)


OPTIONAL_GROUPS = (
    (FieldId.START_PRICE,),
    (FieldId.START_DATE, FieldId.END_DATE),
    (FieldId.AUDIENCE, FieldId.EXCLUSIONS),
    (FieldId.EXPERIENCE,),
    (FieldId.DUE_DATE,),
)


def optional_offer_fields(
    state: DraftState, changes: list[dict], presentation: dict, status: str
) -> list[FieldId]:
    """One soft offer, without changing business slots or readiness."""
    if (
        status != "none"
        or state.missing_required
        or presentation.get("mode") not in {"collect", "select", "progress"}
        or presentation.get("warning")
    ):
        return []
    if presentation.get("batch_id") or any(
        s.status == "PROPOSED" and s.input_revision == state.revision for s in state.suggestions
    ):
        return []
    if any("issue" in c for c in changes) or any(s.pending_date for s in state.slots.values()):
        return []
    focused = presentation.get("question_focus", [])
    supplied = [e["field_id"] for e in presentation.get("source_evidence", [])]
    changed = [c["field_id"] for c in changes if "field_id" in c]
    if any(f not in REQUIRED for f in [*focused, *supplied, *changed]):
        return []  # Handle a specific optional request before any generic offer.
    for group in OPTIONAL_GROUPS:
        available = [f for f in group if state.slots[f].status == "UNSET"]
        if available:
            return available
    return []
