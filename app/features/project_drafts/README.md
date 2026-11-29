# UC5 V2 — guided chat, ngày D1 và review M4

Source nối UC5 V2 tới một understanding Agent (`PromptedOutput`, model đang cấu
hình, không business tools/nested skills). Backend kiểm catalogue/types/owner/revision, áp dụng
batch, commit receipt rồi persist ChatMessages trước khi trả HTTP hoặc SSE delta.
M2 migration prerequisites vẫn giữ nguyên; M3 không thêm bảng/cột/migration.

## Retirement của UC5 SRS/Specification V1

Owner đã bỏ runtime SRS/Specification cũ. UC5 hiện chỉ dùng Project Draft V2;
không còn legacy Agent/tools/nested skills, Specification builder hay route
`/ai/chat/specifications/approve`. Không tự chuyển JSON/history V1 thành Draft.

Ba ORM models/tables V1 không còn trong Base.metadata; **không DROP/migrate/xóa
dữ liệu bảng cũ**. Resolver chỉ kiểm owner/session metadata bằng SQL read-only sau
owned ChatSession guard, có kiểm table tồn tại để fresh DB không cần bảng V1.
Session V1/mixed/unknown vẫn chặn bootstrap/retrofit; valid historical V1 khi gửi
lượt mới hoặc retry cache trả `UC5_V1_RETIRED` (HTTP410/SSE error), không chạy lại
SRS hay phát success cũ. GET lịch sử chat vẫn owner-bound và nguyên văn. General/
UC2/UC4 UNMARKED cache giữ contract cũ; marker V2 phải do server INSERT.

Synthetic evidence helpers chuyển sang `project_drafts/diagnostics.py`, giữ
case/run correlation và attestation/redaction policy; không bật bằng HTTP/model.
Archived #72 artifacts/runner/tests V1 được giữ như lịch sử, không còn runtime
supported; unit collection loại riêng các module archive, không gọi eval. Rollback
binary phải xét JSON M3/M4 compatibility như phần dưới, không tái bật V1 pipeline.
Patch retirement không stage/commit hoặc finish merge đang thuộc Owner. Producer
integration là bước riêng sau retirement review, được mô tả bên dưới.

## Contract hiện tại

- Understanding contract v3: mode collect/select/clarify/advice/explain/progress/preview,
  typed facts.value + optional debug quote/legacy normalized_value, proposal, advice,
  focus, structured selection, optional_requested/deferred. Một validation retry,
  request limit2; không model-owned owner/stage/final approval/Core operation.
- Bỏ exact/unique quote gate, span/count binding và enum alias equality. Value do LLM
  hiểu ý định, backend kiểm kiểu/business rules. Legacy quote chỉ fallback value khi
  value/normalized_value thiếu, không là authorization. Slot.raw_text giữ full current
  cleaned input do server có, không giả model evidence là nguyên văn. Period canonical
  FIXED/DAY/HOURLY/WEEKLY/MONTHLY qua enum validation; không regex câu trước model.
- Mọi fresh turn qua cùng understanding call với toàn bộ current message, State và
  full owned delivered history; không tách tail bằng regex hoặc special-case A/progress/
  skip trước model. Same-ID durable receipt replay vẫn skip model. Mixed updates và
  choice/tail facts dùng collect/select; view/advice/explain/clarify là read-only dù
  model re-extract facts. Identical update một candidate là no-op, không đổi raw/source;
  nhiều candidate cùng field vẫn qua conflict rule, không lọc mất mâu thuẫn.
- LLM phân loại current direct update vs reference/proposal/quoted/hypothetical/ambiguous.
  Selection có field/batch/labels hoặc all + expected_count; backend chỉ resolve active
  PROPOSED current revision + verified owned DELIVERED/hash. Không tin label history.
  kind=reference và mode select thiếu selection không đi direct Fact. Fact update cùng
  field với selection bị coi ambiguous, không nhận nửa lựa chọn. Tail Audience vẫn batch
  cùng revision. Reject bộ không SKIP field; UNKNOWN/explicit optional SKIPPED vẫn qua
  domain, required skip reject. Generic deferral không massSKIP.
- Multi chỉ Deliverables: selected stored values theo thứ tự A/B/C, ghép từng bullet
  `• value`, không summarize/rationale. AI_SUGGESTED + server receipt giữ toàn bộ IDs;
  selected ACCEPTED, unselected REJECTED. Single receipt cũ vẫn đọc được. Không tự chọn
  từ history/stale batch hay chữa literal Deliverables đã có.
- Intent classification của LLM là semantic trust boundary mới theo Owner approval,
  không semantic verifier. Nếu model gán nhầm reference/proposal thành direct update,
  hoặc quoted/hypothetical thành choose có đúng target, type/context guards không tự
  hiểu prose để phát hiện mọi lỗi. Không giấu hạn chế này bằng scripted tests; không
  cài lại quote gate/regex NLP dưới tên khác.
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
- UNMARKED giữ route/cache general cũ; V1 retired không còn Agent/cache execution.
  ELIGIBLE giữ strict canonical cache; chỉ UC5 ở ELIGIBLE có flag hoặc DRAFT đã
  bound vào V2. General/UC2/UC4 không tự tạo Draft.
  Tắt enrollment không tắt reader/handler của session đã bound.
- D1 đã chốt 2026-11-28: business day theo `Asia/Ho_Chi_Minh`, clock injectable;
  date grammar/partial precision theo phần dưới. M4 description/preview/confirmation/export-data có ở phần cuối. Không Core
  Project/Job; READY/CONFIRMED chỉ theo backend M4. Attachments/context chưa là nguồn facts của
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
drop/convert dữ liệu. Auditor/Lead quyết định rollout; không tự chuyển M5/eval.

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
- Date facts.value (hoặc legacy quote) là expression qua DatePolicy, không có exact/unique
  quote gate chung. Model không cấp business clock/anchor: backend parse/resolve và
  đối chiếu legacy normalized_value nếu có.
  Normalization giả không SET. Nếu model tự thêm midnight cho một ngày nguyên
  văn hợp lệ, giữ phần ngày pending và issue, không lưu giờ giả. AI date proposals
  chưa hỗ trợ; nhập trực tiếp ngày/giờ thay vì accept suggestion thành date authority.

Hai optional Slot metadata JSON: `pending_date` và `date_relation`, default null.
Không thêm bảng/cột/migration; schema_version vẫn 2. Input date-only start/end giữ
`status=UNSET`, `value=null`, raw/source + `pending_date.day` và reason
DATE_TIME_REQUIRED, **không phải UNKNOWN/SKIPPED hoặc valid LocalDateTime**.
Unknown/skip explicit giữ semantics cũ. Để bổ sung giờ, gửi lại **ngày cùng giờ**
trong yêu cầu mới để model hiểu cập nhật; không tự promote pending từ lượt trước. Dates vẫn optional: không
buộc điền ngày cho Draft chỉ vì field còn UNSET; câu hỏi optional trong walk có thể bỏ qua. Metadata này có trong response,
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
Ownership/revision/display/receipt và direct user edits giữ domain guards; LLM cần
clarify “được/đồng ý” nếu chưa rõ đích, không xuất choose chỉ từ generic agreement. Raw SDK attempts vẫn synthetic opt-in.

Đây là prompt/context/rendering contract, **không universal semantic guard**: model
vẫn có thể gán nhầm directive thành fact hoặc viết đề xuất trái qualifier/phủ định;
không thêm heuristic classifier/LLM Judge để tuyên bố chặn mọi lỗi. Scripted tests
chứng minh inputs, proposal separation, persisted choice và rendering; chưa chứng
minh GLM thật giữ đúng nghĩa. Intent patch mới xử lý period/selection/feedback theo
contract đã duyệt; money/UI và semantic errors tổng quát không tự được chữa.
Không migration/rollout/restart/eval/live trong patch; Owner tự thử sau review và
restart theo phối hợp Lead, dùng request ID mới để nhận response theo source mới.

## Optional walk và bố cục plaintext

Sau required, hỏi lần lượt start_price → experience_level → start_date → end_date →
due_date → audience → exclusions; mỗi câu rõ không bắt buộc/bỏ qua/bổ sung sau.
Có thể cung cấp nhiều field cùng lượt; field SET/UNKNOWN/SKIPPED hoặc có ngày
pending được giữ và không bị ép điền lại. Sau câu hỏi đã DELIVERED, một user turn
thật có thể trả lời hoặc đi tiếp: field không trả lời vẫn UNSET, chỉ receipt ghi
moved_past, không massSKIPPED/timeout. Advice/clarify/current choices tạm dừng câu
hỏi chung; partial answer + optional_deferred vẫn giữ direct facts của lượt đó.

Receipt JSON optional_walk v2 giữ completed/question/retained_question/deferred,
previous receipt/field và transition. Reader owner/version-bound kiểm assistant
message/session/user/run/hash/status trước dùng; order theo ChatMessage.seq để
receipt cũ vừa recovery delivery không bị xếp sai. Reservation chưa delivery chặn
advance, replay cùng request không thêm model/question/facts/revision. Legacy v1
one-off offer vẫn được đọc như một câu đã giao, không auto-backfill slots/data.

Kết thúc/hoãn walk chỉ mời xem, không composition/Preview. Không hỏi optional và
mời xem đồng thời. User chủ động xin xem sớm được ưu tiên nếu required đủ; optional
omissions không chặn. Pending dates giữ nguyên precision/raw và D1, không gán00:00.
Bố cục Trao đổi / Tiến độ bản nháp / Bước tiếp theo vẫn server-owned sau commit.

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

History là context, không authority/Fact source/acceptance/approval. Choice vẫn thuộc current owned displayed batch; direct updates theo LLM intent +
typed domain, không exact-source gate. Intent fix đã resolve single/multi qua stored
values và period canonical; không sửa money/UI hoặc semantic model errors tổng quát. Một understanding run + validation retry hiện có, không model call phụ.
Typed SDK context-window error trả warning rõ và giữ State/receipt/transcript,
không silent truncate/summary; lỗi provider chưa được SDK phân loại giữ generic
safe failure. Full history có thể vượt context/cost; chưa thêm management platform.

Không table/DDL/State schema/output Understanding schema mới; chỉ receipt metadata
additive. Reader cũ không dùng metadata history vẫn đọc State/receipt như trước;
rollback source không rewrite transcript. Enrollment vẫn default off; patch không
start/restart/migrate app hoặc DB Owner. Owner tự phối hợp Lead restart sau review,
gửi request ID mới để thấy hành vi mới; same-ID replay cố ý giữ text đã persist.


## Intent fix: feedback, schema compatibility và kiểm chứng

Rejected update dùng “Chưa cập nhật …; giá trị đã có vẫn giữ nguyên” khi slot SET;
missing_required chỉ theo State thật. Collect ưu tiên required trừ optional_requested
của current intent; không tự ép ngày optional. Giữ advice, blocks, pending dates,
partial delivery và receipt replay. M4 producer chỉ chạy khi user muốn xem/viết lại;
chưa đủ required thì view trả tiến độ thật, không tạo READY/CONFIRMED.

Không DDL hoặc backfill. AcceptanceReceipt thêm selected_suggestion_ids optional,
unique1..3; resolver multi emit2..3, singular suggestion_id vẫn pointer member đầu.
Invariant multi kiểm tất cả member IDs/field/batch/revision/display/status và exact
bullet composition, unselected REJECTED. New reader đọc single receipt cũ; single
mới không serialize key optional khi None. **Old extra=forbid binary không đọc được
multi key mới**: không downgrade binary trên session đã có multi mà không giữ reader
compatible. Không xóa IDs/downgrade provenance/convert dữ liệu để rollback. Source
rollback cần review compatibility/giữ reader mới, không migrate Owner DB tự động.

Trace mặc định chỉ mode/counts/revisions/IDs/issue codes qua logging hiện có.
Synthetic opt-in evidence API giữ original SDK attempts + structured understanding,
validation changes và authoritative committed readback, cùng run/case. Không raw
chat/value trong default logs; không trace platform hoặc HTTP diagnostic toggle.
Tests FunctionModel/SQLite kiểm plumbing/business guards, không chứng minh GLM thật
hiểu mọi intent, không provider cache/quality/cost measurement. Không eval/live,
restart app hoặc đọc/sửa lại DB manual trong patch.

## M4 — mời xem, description, immutable Preview, xác nhận và payload

Đủ năm required groups chỉ ghi facts rồi hỏi optional theo walk; khi walk xong/
hoãn mới mời nhẹ xem bản nháp tổng hợp. Không tự gọi composition, tạo Preview hay READY. Lời mời giữ metadata receipt theo input
hash, phân biệt pending/delivered/deferred; không tăng fact revision. Same-ID
retry giữ response, không phát lại model; hoãn xem không SKIP optional/đổi facts.
Một hash đã mời không bị hỏi lại mỗi tin; facts thay đổi tạo context mới.

Understanding hiện có thêm mode rewrite/reject_preview/export và trường
view_action (none/request_now/accept_offer/defer). Legacy collect+view_requested
không tự cấp current view. accept_offer cần receipt ID đúng lời mời đã delivery,
current hash/revision và last assistant message; request_now là explicit intent
hiện tại do cùng understanding call hiểu, không cần offer trước. LLM hiểu yêu cầu tự nhiên (bản tổng hợp/xem lại dự
án/đồng ý xem sau lời mời), không keyword gate. Progress thông thường trả dữ kiện;
nếu context xin toàn bản nháp thì mode preview hoặc view_action=request_now. Progress có
Preview current có thể hiển thị lại snapshot. Đồng ý XEM không là approval cuối.
Facts+view có thể cùng lượt: commit facts rồi composition trên persisted State.

Description Agent nhỏ dùng cùng configured model/settings, không tools/nested
skills. Input chỉ các SET slots/raw qualifiers/provenance, omission statuses và
style request nếu rewrite, không đưa unaccepted proposals vào facts. Một logical
run tối đa hai SDK model requests (retry1/request_limit2); cùng lượt có thể có
understanding + composition, mỗi run bounded riêng. Progress/advice/replay/confirm/
export current không compose lại. Candidate nonblank <=5000 Java UTF16 units,
source revision/hash/run/included fields. Backend không chứng minh toàn bộ ngữ
nghĩa văn sinh; Employer cần đọc mô tả đầy đủ trước xác nhận. Dữ kiện literal cũ
không được tự chữa; yêu cầu làm rõ nếu nội dung cũ không đúng ý.

Facts commit độc lập trước model. Receipt review_phase=GENERATING được commit
trước call và giải phóng read transaction. Sau crash/failure, retry không tự gọi
provider lại; giữ facts và đề nghị user yêu cầu viết lại. Không hứa distributed
exactly-once provider call; HTTP session lock hiện có + CAS ngăn stale candidate
được gắn vào State đã sửa. Không retry/auto-repair nhiều vòng.

Preview dùng bảng immutable đã có, snapshot đầy đủ body_json, omission map,
accepted facts/provenance/qualifiers, candidate lineage và policy_version1; SHA256
canonical content không gồm bookkeeping stage/confirmation. Preview CAS r→r+1,
confirm r+1→r+2; export so confirmed_at_revision với current r+2. Preview chỉ có
display proof sau ChatMessage complete được save/hash/owner/run kiểm và receipt
link commit; DELIVERED không là browser-read ack. Delivery failure giữ snapshot
nhưng chưa cho confirm; retry khôi phục link, không gọi model lại.

Final approval chỉ bằng nguyên câu `XÁC NHẬN BẢN NHÁP <16 ký tự base32>` do backend
hiện dưới full Preview. Không file/context hoặc quoted/hypothetical/substring,
model boolean/generic đồng ý. Owner/current revision/hash/code/display/clock đều
phải hợp lệ. Edit/rewrite/reject invalidate code/confirmation, snapshots lịch sử
không bị sửa. Retry xác nhận hiện tại idempotent. Replay một M4 response cũ sau
revision mới có nhãn lịch sử + current stage, không rewrite ChatMessage gốc hoặc
resurrect approval; export receipt cũ phải revalidate current confirmation.

`XUẤT PAYLOAD` là đường chat deterministic; natural export đi qua Understanding.
`ProjectDraftService.export_confirmed_payload()` trả data envelope chứa exact
request_body_json và draft/preview/hash metadata riêng. Body allowlist title,
description, period; optional SET-valid startPrice, dueDate, experienceLevel,
startDate, endDate. Không employerId/status/currency/IDs/jobs hoặc internal groups.
Decimal dùng JSON number chính xác, không float/string; LocalDateTime không offset.
UNSET/UNKNOWN/SKIPPED/pending omit và được nêu trong Preview; không ép optional,
không tự 00:00. D1 today recheck ở Preview/confirm/export; deadline quá hạn làm
review hết hiệu lực, không tự sửa ngày hay snapshot. Due được sau end.

Không DDL/table/migration mới. JSON additive: DescriptionCandidate.included_fields,
PreviewRef.confirmation_code, ConfirmationRef.confirmed_at (optional khi đọc bản
cũ; producer mới luôn ghi). Receipt metadata M4/view offer additive. Reader mới
đọc JSON cũ; binary extra=forbid cũ không đọc các keys mới: **không downgrade binary
trên session M4**. Rollback giữ compatible readers/DB/history và phối hợp Lead,
không xóa/backfill/chuyển dữ liệu Owner để quay version.

Trace local/test tiếp nối run/seq và logical_run=composition/understanding, SDK
attempt timings/official output, description validation, Preview commit/link,
confirmation/invalidation/export và delivery failure. Nội dung chỉ trong owned
detail API; public GET/SSE log feed giữ safe metadata. Detail volatile có retention
32 runs/process, 256 events/256KiB mỗi run; receipts/changes/Preview/ChatMessages
durable, thiếu trace lịch sử không được khôi phục bằng suy đoán. Transport retries
ẩn trong SDK/HTTP chưa tách đo; usage thiếu là unknown, chưa đo cost/live quality.

Owner chỉ tự refresh/restart theo Lead sau Auditor review; patch không thực thi
rollout/enrollment/server/DB migration. Gửi yêu cầu mới/new clientMessageId để xem
hành vi mới; retry ID cũ cố ý là replay. Xem/xuất payload và duyệt Draft không gửi
yêu cầu tạo; chưa eval set/runner/rubric/grader/pilot/live/M5.

## Tạo Project thật: xác nhận riêng và kết quả gửi

Understanding có mode `create_project` để hiểu yêu cầu tạo thật. Mode này chỉ
cấp lời mời xác nhận backend, không phải quyền publish, không thêm Agent/call/tool.
Cần Preview hiện tại đã được duyệt đúng M4 và User UUID từ authenticated context
(local-dev-user không đủ); Core phải có User tương ứng. Backend tạo code riêng và
lưu lời mời trước khi chấp nhận nguyên câu **`TẠO PROJECT THẬT <16base32>`**.
Lệnh phải đứng riêng, không file/context, quote/hypothetical hoặc substring.
Đồng ý xem/duyệt Draft/model boolean không publish. Cả Preview và lời mời tạo phải
có owned ChatMessage complete/run/hash và receipt link được kiểm; không khẳng
định browser đã đọc. Revalidate current revision/hash/confirmation/date tại claim.

Creation record dùng `ProjectDraftTurnReceipt` hiện có, key server-only
`core-create:<preview_version>`; `id` UUID làm eventId ổn định. Metadata version1
gồm bound_revision, core_preview_version/hash/confirmation receipt, owner, code,
origin_run_id và trạng thái `OFFERED → ATTEMPTING → SENT|NOT_ROUTED|UNKNOWN`. Không State JSON
keys/bảng/cột/DDL mới, không tăng fact revision/history stage chỉ để ghi gửi.
Turn receipts giữ raw command + run và liên kết record; lời mời recovery không
gọi model lại. `ATTEMPTING` commit bằng Draft CAS + conditional receipt update
**trước side effect**, không giữ DB transaction qua broker I/O. Chỉ một invocation
publisher cho mỗi immutable Preview; sửa facts/viết lại cần duyệt Preview mới,
không hồi sinh code cũ. Kết quả gửi cũ vẫn được lưu dù facts sửa trong lúc gửi.

Caller dùng `publish_create_project_and_jobs`, `jobs=[]`, exact approved body JSON
trong envelope bytes `application/json`, persistent message, stable message_id và
correlation_id từ run. Decimal vẫn JSON number exact; không float/currency/default
fields/owner từ model. Default dict path của producer cũ không đổi.

UC5 dùng `return_outcome=True`: `SENT` cần `Basic.Ack` từ SDK, **không phải Core đã
tạo**. `DeliveredMessage(Basic.Return)` là `NOT_ROUTED`, không log published/không
nói đã gửi, giữ safe reason `BASIC_RETURN` và numeric reply code (312/NO_ROUTE).
Không dump returned body/header/reply_text. False/disconnected/exception/SDK None
hoặc crash/result-write-failure sau claim là UNKNOWN/ATTEMPTING chưa rõ; không tự
gửi lại, kể cả NOT_ROUTED hoặc replay/new client ID cùng code. Không đổi global
mandatory/on_return_raises/publisher_confirms. Producer default vẫn trả boolean
cho caller cũ; unconfirmed no-error return giữ bool contract cũ nhưng không log
published. UC5 không coi boolean/truthy result là ACK trong detailed path.
Same-ID retry phục hồi chat/link/status, không thêm model/publish. Nếu claim chưa
commit thì chưa có side effect; cùng-ID replay vẫn không publish, User cần gửi
lệnh mới sau khi kiểm tra trạng thái. Không có auto-retry/timeout-release. Muốn
tạo thêm Project cần Preview/xác nhận tạo mới; không biến unknown thành retry.

Contract đối chiếu Core **local ref** `397cf6a6db4c6bca1155a24a359fff5f4b803756`
(`origin/feat/sync-agentic-created/closed-jobs/projects-event`): event
eventId/userId/userEmail/traceId/project/jobs; routing `agentic.project.create`,
exchange `occupify.core.exchange`. Listener chấp nhận empty jobs, không dedupe
eventId/không trả kết quả. Core main `1272d8f` chưa có listener này. Trước manual
Owner phải bảo đảm runtime có listener tương ứng; patch không sửa/checkout Core,
không publish thật và không giả Core result/Project ID. Broker redelivery vẫn có
thể tạo trùng do consumer không dedupe; không bảo đảm exactly-once end-to-end.

Trace private owner-bound nối authorization/claim/publish/result/receipt; public
feed giữ metadata, API detail thêm creation refs/status, không expose code. Record
durable, trace volatile như trên. Response lịch sử có nhãn + current send status;
Preview footer cũ giữ nguyên để bảo toàn display proof và được gắn nhãn thời điểm
duyệt khi xem lại sau gửi, không coi là trạng thái Core hiện tại.

Không migration cần chạy riêng cho integration. Reader mới đọc receipts cũ; reader
cũ không hiểu send lifecycle và có thể nói thiếu trạng thái: **không downgrade về
binary trước integration khi có creation records**. Rollback cần compatible reader,
giữ receipts/claim và tắt caller mới theo quy trình riêng, không xóa record rồi gửi
lại. Patch đang MERGING: không stage/commit/finish merge; chờ Auditor/Owner.


## Lead96 — current view / period / clean Preview, compatibility

Period không được mặc định FIXED từ loại website hoặc câu xin viết draft. Prompt
chỉ phát update cho Employer choice; kind=inferred/suggestion không đi Fact update,
reference vẫn resolve stored choices. Broad scope User nói cùng lượt xin gợi ý vẫn
có thể là update, chi tiết AI chưa chọn không thành fact. Đây là semantic instruction
và bounded typed guard, không chứng minh model không bao giờ gán nhầm kind/update.
Không exact quote/span/alias gate, không extra classifier/model call hoặc auto repair.

Raw Understanding giữ ở owned trace trước resolve_view. Receipt view_decision v2
lưu interpreted_action/legacyflag/enabled/reason/offer IDs; typed flag không là
proof hiểu tiếng Việt. Metadata trace vẫn safe publicfeed, full content owned detail.

Snapshot mới có content.render_version=2; title/description exact, cách giá tiếng
Việt, optional status/omission và confirm instruction. Không raw source/hash/revision/
provenance mặc định trong Employer Preview. Numeric startPrice không có currency
key/default/conversion. Internal facts/hash/qualifiers/provenance vẫn trong snapshot
và owned trace. Description instructions phân biệt period và thời lượng, không
regex sửa text khi publish; Employer xem chính description sẽ export.

Missing render_version là legacy v1: giữ nguyên old render bytes và recompute hash
bằng v1, display/confirm/export/replay không reformat historical message. Unsupported
render version fail closed. No DDL, không đổi State schema_version=2 hoặc data cũ.
Rollback binary cũ không hiểu render_version2/hash; cần giữ compatible reader hoặc
code mới với rollout disabled, không downgrade rồi sửa/xóa snapshot. Receipt JSON
mới additive, không backfill. Giữ multi-acceptance rollback limitation đã ghi trước.

Chưa có provider/live/GLM semantic/Core-created proof. User tự restart/refresh sau
review; Builder không sửa Owner DB/session cũ, không stage/commit merge hoặc eval.
