# UC5 V2 M3 — checkpoint guided chat và ngày theo D1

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
- D1 đã chốt 2026-11-28: business day theo `Asia/Ho_Chi_Minh`, clock injectable;
  date grammar/partial precision theo phần dưới. M4 description/preview/confirmation/export chưa có. Không Core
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

## Date policy D1 — giờ Việt Nam, không là deployment timezone Core

Owner chọn Asia/Ho_Chi_Minh trên Lead Item66. `DatePolicy` nhận clock trả aware
instant, tính hôm nay trong zone này. Business day không lấy từ model/user/bot
timezone. Timestamp audit vẫn UTC như trước. Không Core integration/export ở M3.

- `due_date`: ISO yyyy-mm-dd, hôm nay hoặc tương lai khi ghi candidate mới. Đọc/
  replay một deadline đã persist trước đây không tự xóa hoặc lỗi khi ngày trôi qua.
- `start_date`/`end_date`: canonical local `yyyy-mm-ddTHH:mm:ss`, không offset.
  Không buộc future, không buộc có cả cặp. Nếu có cả cặp thì end >= start; ngày
  pending có thể so thứ tự ngày đã biết, không tự suy giờ. Due có thể sau end.
- Grammar hữu hạn: `dd/mm/yyyy` (luôn ngày/tháng/năm bốn chữ số), `yyyy-mm-dd`,
  `hôm nay`, `ngày mai`; local time thêm ` HH:mm[:ss]`, ` lúc HH:mm[:ss]` hoặc
  ISO `THH:mm[:ss]`. Giờ/phút đã cho có thể canonical seconds=00, **không** tự thêm
  giờ 00:00 cho input chỉ ngày. Leap/impossible dates và time được kiểm thực tế.
- Range quote `1/1/2027 - 1/3/2027` hoặc `từ ... đến ...` dùng cùng source cho
  start/end, backend chọn endpoint theo vị trí. Không parser toàn bộ prose. Nếu
  model quote nằm ngoài grammar, giữ raw issue và hướng dẫn format rõ; không đoán.
- Offset/Z/UTC/GMT trong current input phải làm rõ; không strip/convert. Không
  century guessing cho năm hai chữ số, MM/DD guessing, fractional time, approximate
  date, holiday/calendar math hoặc parser ngôn ngữ tổng quát. Cụm condition/choice
  trong turn có thể bị từ chối bảo thủ; không tuyên bố hiểu mọi ngữ nghĩa.
- Source quote vẫn exact/unique trong input cleaned/NFC hiện tại. Model không
  cấp normalized date: backend parse/resolve và đối chiếu nếu model có emit value.
  Normalization giả không SET. Nếu model tự thêm midnight cho một ngày nguyên
  văn hợp lệ, giữ phần ngày pending và issue, không lưu giờ giả. AI date proposals
  chưa hỗ trợ; nhập trực tiếp ngày/giờ thay vì accept suggestion thành date authority.

Hai optional Slot metadata JSON: `pending_date` và `date_relation`, default null.
Không thêm bảng/cột/migration; schema_version vẫn 2. Input date-only start/end giữ
`status=UNSET`, `value=null`, raw/source + `pending_date.day` và reason
DATE_TIME_REQUIRED, **không phải UNKNOWN/SKIPPED hoặc valid LocalDateTime**.
Unknown/skip explicit giữ semantics cũ. Để bổ sung giờ, gửi lại **ngày cùng giờ**
trong input mới, không lấy source quote từ turn trước. Dates vẫn optional: không
hỏi ngày cho mọi Draft chỉ vì field còn UNSET. Metadata này có trong response,
State/history/checkpoint/receipt theo CAS; default trace vẫn không raw/date content.

Relation nhỏ: due quote `N ngày sau ngày kết thúc [dự án]`, N nguyên 0..3650,
backend tính từ end day rõ trong batch hoặc persisted State. End pending ngày vẫn
đủ anchor cho due-date-only; không đủ anchor thì giữ relation/raw ở pending.
Ví dụ range Owner: start day 2027-01-01, end day 2027-03-01, due 2027-03-06; start/
end chưa có giờ nên chưa SET. `date_relation` giữ days_after/anchor/end day, source
vẫn là chỉ dẫn Employer, canonical day do backend tính, không model tự chốt.

Khi end **đổi ngày hoặc bị unset/unknown/skip**, due dẫn xuất không được giữ SET
stale: clear value, giữ raw/relation/source, reason DATE_ANCHOR_CHANGED và nói rõ
cần **áp dụng lại quan hệ**. Không tự repair/recompute/publish. Cùng end day chỉ
bổ sung/sửa giờ không đổi phép tính ngày. Due trực tiếp mới hoặc explicit skip thay
relation thì không bị tự kích hoạt lại. End candidate lỗi trong current turn không
cho relation mới lặng dùng anchor cũ như thể edit đã thành công.

Binary mới đọc State cũ thiếu metadata; binary cũ extra=forbid không đọc được State
có hai keys mới (kể cả null), nên giữ version-aware reader; không downgrade binary
hoặc convert dữ liệu bằng việc tắt flag. State/issues trước D1 không được tự promote.
Owner tự restart sau Lead/Auditor review; Builder chưa stop/restart app, bật flag,
đọc/sửa DB/session manual. Sau restart, gửi ngày/range lại bằng **clientMessageId
mới**; retry ID cũ replay kết quả cũ theo idempotency. Không auto-reapply transcript.

## Cách2 — giải thích field và gợi ý theo Draft trong cùng call

`guidance.py` có catalogue explanation/writing_hint theo FieldId và helper thuần
`question_help`. Catalogue được gửi trong payload understanding **hiện có**, cùng
State/raw_text/constraints và business day D1. Bản history tiếp theo đặt catalogue
trong stable instructions thay vì lặp trong dynamic payload. Không thêm Agent/tool/call hoặc schema.
Input tokens có thể tăng vì hướng dẫn; không là lời hứa cost hoặc live quality.

Collect giải thích nhóm trước khi hỏi, ưu tiên một nhóm. Chỉ cho phép câu hỏi thứ
hai với Title–Overview, Overview–Goal hoặc Goal–Deliverables. Khi focus vừa đủ
thông tin/đã hỏi, chọn một required group còn thiếu chưa hỏi; không hỏi lại SET/
SKIPPED. Optional không tự thành required; date pending clarification giữ D1.
Giới hạn câu hỏi không giới hạn extraction: mọi facts rõ trong cùng tin vẫn đi
qua batch/source/domain như trước. Period được giải thích là hình thức tính phí,
khác số tiền start_price optional; không sửa enum aliases hoặc money parser.

Advice/explain có nội dung được trả lời trước status/missing, không chen câu hỏi
collect không liên quan. Nếu advice rỗng nhưng model xác định focus, dùng help của
field đó; nếu chưa biết focus, chỉ mời làm rõ nhóm muốn tìm hiểu. Không đoán câu
hỏi từ prose bằng parser mới hoặc gọi model lại để sinh hướng dẫn.

Khi nhờ viết mẫu, prompt yêu cầu proposal một field/tối đa ba options (một mẫu có
thể là A), không coi directive “hãy viết giúp” là Fact. Renderer giải thích field,
ghi đề xuất/chưa chọn, chỉ mời chọn nhãn thực có, chỉnh sửa hoặc không chọn. State
constraints/raw phủ định được đưa vào request; proposal chưa chọn không SET slot.
Acceptance/source/owner/revision/display/receipt và direct user edits giữ cơ chế
cũ; “được/đồng ý” không tự là acceptance. Raw SDK attempts vẫn synthetic opt-in.

Đây là prompt/context/rendering contract, **không universal semantic guard**: model
vẫn có thể gán nhầm directive thành fact hoặc viết đề xuất trái qualifier/phủ định;
không thêm heuristic classifier/LLM Judge để tuyên bố chặn mọi lỗi. Scripted tests
chứng minh inputs, proposal separation, persisted choice và rendering; chưa chứng
minh GLM thật giữ đúng nghĩa. Các lỗi period/money/UI đã chẩn đoán vẫn chưa sửa.
Không migration/rollout/restart/eval/live trong patch; Owner tự thử sau review và
restart theo phối hợp Lead, dùng request ID mới để nhận response theo source mới.

## Optional invitation và bố cục plaintext

Khi required đã đủ và không có proposal/câu hỏi/pending-date/rejected input cần
xử lý trước, backend có thể mời bổ sung một optional hoặc một cặp liên quan, rõ
không bắt buộc/có thể bỏ qua hoặc để sau. Ưu tiên ngân sách, rồi các nhóm còn UNSET.
Đây là **một generic offer cho Draft**, không chuỗi hỏi mọi optional và không gate
readiness. Specific optional focus/input và advice/explain được xử lý trước.
Không sửa UNSET/UNKNOWN/SKIPPED hoặc tăng fact revision chỉ vì mời.

Receipt metadata `optional_offer_version=1` + `optional_offer_fields` giữ offer.
COMMITTED là pending reservation (không gọi đã hiển thị), tránh phát thêm offer khi
recovery; DELIVERED phải có owned complete ChatMessage/hash proof. Đây chỉ là ready
for delivery, không client-read ack. Check xuyên revisions, không last-N hoặc
asked_fields current-revision; cùng ID retry/replay giữ exact text. Không table/DDL.
Một offer pending chưa retry có thể giữ reservation; không ảnh hưởng business
readiness. Dùng session busy guard hiện có cho API; không thêm offer transaction
engine. Sau verified offer và không active proposal, exact “để sau/bỏ qua phần bổ
sung/chưa cần bổ sung/không cần bổ sung thêm” trả safe acknowledgement không model,
không massSKIP/accept. Các cách nói khác giữ understanding hiện có.

Renderer V2 dùng các block không rỗng: Trao đổi, Tiến độ bản nháp (bullets), Bước
tiếp theo. Dòng trống + divider plaintext, options/labels giữ nguyên. Frontend
textContent/pre-wrap hỗ trợ sẵn; không API/frontend/global CSS change. No JSON hoặc
M3/M4 labels mới cho Employer. State planned chỉ được phát sau existing commit/
readback/chat-save/link, partial failure không leak success delta. Response lịch
sử replay nguyên văn; không reformat/rewrite DB. Multi-select cả3 vẫn chưa sửa;
diagnosis/design riêng, không autorepair literal Deliverables cũ.

## Full owned history và stable prefix

Understanding dùng API chuẩn `message_history` của Pydantic AI 2.61.0, nhận toàn bộ
display transcript đã persist của đúng owned session theo `seq`, không LIMIT,
last-N, token cut hay summary. Repository xác minh owner/version/State trước đọc.
Không dùng `model_messages` (có thể chứa tools/retries/raw exceptions), không đọc
session khác, process memory hoặc attachment bytes. Privacy gate hiện có + NFC áp
trên text gửi model; DB gốc không bị rewrite. Không truyền attachments/secret logs
như history. Current request chưa persist nên không lặp; receipt replay bỏ qua cả
đọc transcript lẫn model call, giữ response lịch sử nguyên văn.

Role user → `ModelRequest/UserPromptPart`; assistant → `ModelResponse/TextPart`.
Complete assistant là persisted ready-for-delivery, không chứng minh client đã đọc.
`interrupted` giữ partial display text đã phát, status explicit ở suffix. User text
vẫn giữ dù assistant failed/pending/unreleased. Assistant failed/pending/unknown
hoặc V2 pair chưa có DELIVERED receipt không được phát lại như một utterance;
blank/technical records được ghi exclusion metadata. Với V2 DELIVERED, kiểm message
ID/run ID/status/hash; inconsistent proof fail closed. `history_status` (seq/role/
status/included), `history_policy_version=1`, `history_used`, count được lưu receipt;
không có user content trong log mặc định. Legacy complete records không có V2
receipt dùng persisted status của protocol cũ; không suy physical delivery.

Thứ tự prepared boundary: fixed instructions + catalogue/version + PromptedOutput
schema; các SDK role messages lịch sử; cuối là JSON State/choices/flags/business
date/history_status và `current_message` là key cuối. Catalogue không còn trong
suffix. Timestamp SDK cho historical messages lấy từ persisted record, không dùng
request UUID/clock mới. FunctionModel tests kiểm instructions/schema và serialized
old SDK messages ổn định giữa hai lượt khi State/date đổi. Chưa đo provider wire,
cache hit/token-cache counters, latency hoặc savings; SDK cache_read_tokens mặc
định 0 không đủ chứng minh provider có báo counter. Không warm cache/paid probe.

History là context, không authority/Fact source/acceptance/approval. Quote mới vẫn
phải xuất hiện trong current input và choice vẫn thuộc current owned displayed
batch. Full history không sửa multi-select cả3, period/money/UI hay semantic model
errors. Một understanding run + validation retry hiện có, không model call phụ.
Typed SDK context-window error trả warning rõ và giữ State/receipt/transcript,
không silent truncate/summary; lỗi provider chưa được SDK phân loại giữ generic
safe failure. Full history có thể vượt context/cost; chưa thêm management platform.

Không table/DDL/State schema/output Understanding schema mới; chỉ receipt metadata
additive. Reader cũ không dùng metadata history vẫn đọc State/receipt như trước;
rollback source không rewrite transcript. Enrollment vẫn default off; patch không
start/restart/migrate app hoặc DB Owner. Owner tự phối hợp Lead restart sau review,
gửi request ID mới để thấy hành vi mới; same-ID replay cố ý giữ text đã persist.
