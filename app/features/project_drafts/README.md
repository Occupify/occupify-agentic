# UC5 V2 M3 — checkpoint guided chat non-date

Source nối UC5 V2 tới một understanding Agent (`PromptedOutput`, model đang cấu
hình, không business tools/nested skills). Backend kiểm catalogue/source, áp dụng
batch, commit receipt rồi persist ChatMessages trước khi trả HTTP hoặc SSE delta.
M2 migration prerequisites vẫn giữ nguyên; M3 không thêm bảng/cột/migration.

## Contract hiện tại

- Understanding chỉ có typed facts, một proposal tối đa ba options, advice, mode
  và tối đa hai question-focus fields. Một validation retry, request limit 2.
  Không model-owned actor, acceptance, skip, stage, approval hoặc Core operation.
- Quotes phải xuất hiện duy nhất trong input đã privacy-clean/NFC của lượt; backend
  tính span/source/owner/revision. Free text giữ quote và raw clause; enum dùng
  mapping hữu hạn. Không normalize giá ước lượng thành giá chắc chắn. Exact source
  binding không chứng minh model hiểu đúng ngữ nghĩa hoặc phân field đúng.
- Server tạo suggestion IDs/batch/A-B-C. Chỉ accept bộ PROPOSED ở revision hiện tại,
  có receipt và assistant message owner-bound/hash hợp lệ đã persist. Câu đầu
  “Tôi chọn A, …” xử lý lựa chọn và tail facts trong cùng revision. Grammar có giới
  hạn; câu mơ hồ/quoted/hypothetical cần hỏi rõ. “Không chọn phương án nào” reject
  bộ; không auto-skip. UNKNOWN khác optional explicit skip; required skip bị từ chối.
- Reply chứa trạng thái từ batch đã commit/readback, advice/proposals chưa được
  chấp nhận và thiếu dữ liệu từ State. Advice tự do có guard vocabulary status hữu
  hạn (saved/confirmed/approved/published và một số cụm Việt). Guard không là semantic
  verifier: paraphrase mới có thể lọt, câu phủ định có thể bị chặn nhầm. Không tuyên bố
  mọi false claim đã được phát hiện. Raw model attempts/retries chỉ vào synthetic
  diagnostics nội bộ opt-in hiện có, default trace không ghi nội dung.
- Receipt lưu reply đã chuẩn bị và cleaned input tạm thời để khôi phục khi chat-save
  lỗi; xóa hai payload này sau khi link message/hash thành công. DELIVERED nghĩa là
  response đã persist, sẵn sàng gửi, không chứng minh client đã đọc. Cùng client ID
  và canonical input replay receipt không gọi lại model; khác input conflict. Bound
  V2 không dùng generic ChatMessage thiếu Draft receipt làm kết quả. No-ID request
  không có dedup promise; crash/concurrency trước receipt không bảo đảm exactly-once
  provider. CAS/unique guards vẫn bảo vệ mutation, không tự rebase/repair.
- Commit state, output completion, ChatMessage persistence và receipt linking là các
  bước riêng. Lỗi chat-save trả `UC5_V2_DELIVERY_FAILED`, giữ facts đã commit; retry
  cùng identity khôi phục reply. SSE không phát success delta/done trước các bước này.
- UNMARKED/V1 giữ route/cache cũ; ELIGIBLE giữ strict canonical cache; chỉ UC5 ở
  ELIGIBLE có flag hoặc DRAFT đã bound vào M3. General/UC2/UC4 không tự tạo Draft.
  Tắt enrollment không tắt reader/handler của session đã bound.
- D1 chưa chốt: date giữ raw issue `DATE_POLICY_UNAVAILABLE`, không chọn timezone,
  resolve hay export. M4 description/preview/confirmation/export chưa có. Không Core
  Project/Job, READY/CONFIRMED producer. Attachments/context chưa là nguồn facts của
  understanding M3: manual checkpoint ưu tiên text-only.

## Hướng dẫn manual cho Owner/Lead (chưa thực thi)

Checkpoint đã qua unit/integration cô lập; chưa khởi động ứng dụng, chưa gọi model
thật, chưa kiểm live routing/GLM reliability, chưa eval. Enrollment mặc định **OFF**.
Lead cần phối hợp trước khi bật enrollment, start app hoặc áp migration lên DB.

1. Chọn DB phát triển **tách biệt**, chỉ dữ liệu synthetic. Startup `init_db()` có
   DDL và cleanup busy/running flags; không trỏ vào DB dùng chung/Core/real data.
   DB mới trống có thể tạo metadata; DB Agent cũ cần cả additive migrations
   `uc5_v2_m2.py` và `chat_cache_identity_v1.py` qua operator, theo
   [migration notes](../../db/migrations/README.md). `create_all()` không nâng cấp
   columns cũ. Không có migration M3 hoặc tự backfill marker cho chat cũ.
2. Dùng process manual cô lập với `APP_ENV=test`, `CORE_RPC_MODE=mock`,
   `ML_ENABLED=false`, `PDF_EXTRACTOR=pdfium`, `HF_HUB_OFFLINE=1`,
   `TRANSFORMERS_OFFLINE=1` và `DATABASE_URL` tới DB synthetic đó. `APP_ENV=test`
   tránh background job-index sync ở startup hiện tại và cung cấp fake local ML;
   `APP_ENV=local` vẫn khởi chạy sync task dù ML đã tắt. Đây là cấu hình kiểm thử
   thủ công, không phải production rollout. Provider manual vẫn dùng model/key
   cấu hình của Owner: pytest chặn network, nhưng process manual không có guard ấy.
   Không ghi/chia sẻ key trong hướng dẫn/log/chat.
3. Sau khi Lead/Owner chọn thời điểm, bật `UC5_V2_ENROLLMENT_ENABLED=true` riêng
   process manual rồi khởi động app theo entrypoint hiện có, ví dụ
   `.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8186`.
   Builder chưa thực thi lệnh này. Không thêm public endpoint/form/marker field.
4. Mở `/ui`, điền User synthetic ổn định (hoặc API gửi `X-User-Id` và role
   `USER`/`ROLE_USER`). Tạo **new chat**, không supplied session ID cũ. Gửi yêu cầu
   rõ tạo bản nháp dự án để intent router vào UC5. Không dùng lệnh bootstrap DB
   hay nhờ model retrofit marker trên chat cũ. Lượt đầu có thể có intent call và
   understanding call; mỗi understanding chỉ một retry schema. Owner tự quyết
   định chi phí manual, không phải batch/pilot đã được Builder chạy.
5. Có thể trò chuyện: Overview → nhiều facts; xin advice; xin gợi ý Goal; chọn A
   kèm Audience; xem tiến độ; sửa facts; optional “Bỏ qua đối tượng”. Backend giữ
   bản nháp/chưa xác nhận/chưa tạo Core. Đây là hướng dẫn sử dụng, không eval script
   hay chấm điểm. Không bắt đầu runner/grader/comparison/pilot.

Suggestion JSON có ba optional keys mới; không downgrade binary về M2 trên State
đã có dữ liệu M3 mà chưa review compatibility. Giữ guards/reader và DB; không tự
drop/convert dữ liệu. Auditor/Lead quyết định bước tiếp theo; chưa tự chuyển M4/M5.
