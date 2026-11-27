"""Small field explanations for the existing understanding call and renderer."""

from dataclasses import dataclass

from app.features.project_drafts.schemas import FieldId


@dataclass(frozen=True)
class FieldGuidance:
    explanation: str
    writing_hint: str


FIELD_GUIDANCE = {
    FieldId.TITLE: FieldGuidance(
        "Tên dự án giúp nhận biết ngắn gọn việc bạn muốn làm.",
        "Bạn có thể đặt tên theo sản phẩm và đối tượng; tên chat không tự thành tên dự án.",
    ),
    FieldId.OVERVIEW: FieldGuidance(
        "Tổng quan trả lời dự án gì: bạn muốn xây dựng sản phẩm hoặc dịch vụ nào.",
        "Viết một đến hai câu về sản phẩm, đối tượng và phạm vi chính; có thể nhờ gợi ý bản mẫu để chọn hoặc sửa.",
    ),
    FieldId.GOAL: FieldGuidance(
        "Mục tiêu là kết quả bạn muốn đạt được, khác danh sách trang hoặc tính năng cần làm.",
        "Nêu điều muốn cải thiện, như tăng nhận diện thương hiệu hoặc giúp khách tìm hiểu sản phẩm; chưa rõ có thể xin vài lựa chọn.",
    ),
    FieldId.DELIVERABLES: FieldGuidance(
        "Sản phẩm bàn giao là những sản phẩm, trang hoặc phần việc cụ thể bạn muốn nhận.",
        "Liệt kê phạm vi cần bàn giao và giới hạn đã biết; không cần phân rã thành tài liệu kỹ thuật dài.",
    ),
    FieldId.PERIOD: FieldGuidance(
        "Cách tính giá là hình thức tính phí: trọn gói, theo giờ, ngày, tuần hoặc tháng; khác số tiền của giá khởi điểm.",
        "Chọn hình thức phù hợp: trọn gói (FIXED), theo giờ (HOURLY), theo ngày (DAY), theo tuần (WEEKLY), theo tháng (MONTHLY).",
    ),
    FieldId.START_PRICE: FieldGuidance(
        "Giá khởi điểm là số tiền dự kiến, không bắt buộc và không phải hình thức tính phí.",
        "Nếu đã có số tiền chính xác thì ghi số đó; chưa quyết định có thể để sau, không biến ước lượng thành giá đã chốt.",
    ),
    FieldId.AUDIENCE: FieldGuidance(
        "Đối tượng là nhóm người sẽ dùng hoặc hưởng lợi từ sản phẩm; không bắt buộc.",
        "Có thể nêu nhóm chính và đặc điểm liên quan; giữ các từ như chủ yếu, không tự mở rộng đối tượng.",
    ),
    FieldId.EXCLUSIONS: FieldGuidance(
        "Loại trừ là những gì bạn không muốn đưa vào phạm vi; không bắt buộc.",
        "Nói rõ phần không làm, chẳng hạn không thanh toán; gợi ý phải giữ nguyên giới hạn và phủ định này.",
    ),
    FieldId.EXPERIENCE: FieldGuidance(
        "Mức kinh nghiệm là yêu cầu về năng lực người thực hiện; không bắt buộc.",
        "Nếu cần có thể nêu ENTRY, INTERMEDIATE hoặc EXPERT; chưa rõ có thể bổ sung sau.",
    ),
    FieldId.START_DATE: FieldGuidance(
        "Ngày bắt đầu là mốc dự kiến khởi công theo giờ Việt Nam; không bắt buộc.",
        "Dùng dd/mm/yyyy hoặc ISO, kèm HH:mm nếu đã biết giờ; chỉ ngày sẽ được giữ chờ bổ sung giờ, không tự thêm 00:00.",
    ),
    FieldId.END_DATE: FieldGuidance(
        "Ngày kết thúc là mốc dự kiến hoàn thành giai đoạn làm việc theo giờ Việt Nam; không bắt buộc.",
        "Có thể ghi ngày cùng HH:mm hoặc chỉ phần ngày; kết thúc không trước bắt đầu, không tự chuyển input có offset.",
    ),
    FieldId.DUE_DATE: FieldGuidance(
        "Hạn bàn giao là ngày muốn nhận sản phẩm; không bắt buộc và có thể sau ngày kết thúc.",
        "Dùng dd/mm/yyyy, ISO, hôm nay/ngày mai hoặc N ngày sau ngày kết thúc; hạn mới phải từ hôm nay theo giờ Việt Nam trở đi.",
    ),
}

# A second question is optional and only useful for these adjacent required groups.
RELATED_QUESTION_GROUPS = {
    frozenset((FieldId.TITLE, FieldId.OVERVIEW)),
    frozenset((FieldId.OVERVIEW, FieldId.GOAL)),
    frozenset((FieldId.GOAL, FieldId.DELIVERABLES)),
}


def question_help(field_id: FieldId) -> str:
    guide = FIELD_GUIDANCE[FieldId(field_id)]
    return f"{guide.explanation} {guide.writing_hint}"
