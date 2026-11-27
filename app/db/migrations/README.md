# UC5 V2 M2 — non-date migration và rollout

Contract: `UC5_V2_DESIGN.vi.md` SHA256 `d798e51eaa44363cf14feadcc1cb30529542f5bb34cbecb83ebf6cc6b21237ba`, M1 conditional approval / Builder Item67. M2 chỉ domain, storage và routing skeleton; chưa nối Agent V2, description/preview producer, confirmation hoặc export.

## Schema version và thực thi

`uc5_v2_m2_20261127` trong `uc5_v2_m2.py` là migration versioned, có hàm `await upgrade(conn: AsyncConnection)`. Caller chọn đúng DB và sở hữu transaction (`async with engine.begin() as conn`). Module **không** tự mở connection, đọc credential, chạy khi import/startup hoặc tạo migration framework/version table mới. Cần operator review/record version đã áp dụng theo rollout; không dùng `create_all()` để nâng cấp bảng chat đang tồn tại.

- Thêm nullable `chat_sessions.uc5_generation` (SMALLINT), `uc5_binding` (VARCHAR32); không server/ORM default, không backfill. CHECK cặp marker dùng IS NULL tường minh; chỉ NULL/NULL, 2/NULL, 2/project_draft_v2.
- Tạo bốn bảng `project_drafts`, `project_draft_changes`, `project_draft_previews`, `project_draft_turn_receipts`. Unique Draft/session và receipt/(Draft,request_key), FK + version/revision/status CHECK. Giữ tất cả V1 tables/JSON/history/spec/ChatMessage/IDs/indexes.
- SQLite thêm CHECK trên cột binding (tham chiếu generation), **không rebuild chat_sessions**. SQLite đủ mới để kiểm CHECK khi ADD COLUMN (>=3.37) là prerequisite; tests dùng SQLite của Python hiện có. Nếu marker columns đã có mà thiếu CHECK, dừng để operator review, không drop/rebuild tự động. PG thêm named CHECK qua ALTER. Backend khác bị từ chối.
- Upgrade có thể gọi lại, kiểm columns/constraint và `create_all(checkfirst)` chỉ cho bốn bảng. Nếu gián đoạn trước khi thêm binding thì lần sau tiếp tục; không tạo marker trên row cũ. SQLite DDL/driver transaction behavior cần operator lưu ý: không hứa rollback mọi DDL; idempotent resume và enrollment off giữ fail closed.
- Chỉ chạy migration trên **isolated test DB** trong công việc M2. Không áp dụng lên dev/shared/real/Core DB trong task này.

Test độc lập: `.venv/bin/pytest tests/integration/project_drafts -q`. File SQLite nằm trong tmp_path, FK bật. PostgreSQL chỉ khi đã có `TEST_PG_URL`: test tạo schema UUID riêng và drop đúng schema đó trong finally, không truncate/reset DB hiện hữu. Thiếu URL thì SKIP, chưa chứng minh PG migration/race thực tế. Không tự start PG/RabbitMQ, không network/provider/download.

## Enrollment, bind, routing và rollback

1. Áp additive schema trước deploy; giữ `UC5_V2_ENROLLMENT_ENABLED=false` (mặc định code). Deploy tất cả guards/resolver đồng bộ, drain worker V1 cũ không có guard. Không mixed old writer deployment.
2. Chỉ trusted `ChatService._prepare_turn` → `ChatRepository.create_session` khi request authenticated tạo phiên mới (`sessionId` không có) và role USER/ROLE_USER mới truyền literal generation2 khi flag bật. API thực tế hiện có là `/ai/chat/messages`, thường/SSE; không thêm public marker field/form/endpoint. Supplied ID, content/model/context/rollout enable không retrofit marker. ORM từ chối update generation hoặc binding; bind dùng owned CAS riêng.
3. Marker 2/NULL chỉ eligibility; UC2/UC4/general không tạo Draft/affinity. Bootstrap kiểm owned metadata, CAS parent 2/NULL→bound, recheck V1/Draft, insert Draft/history/checkpoint/receipt một transaction. Unique/CAS loss hoặc SQLite busy rollback rồi fresh owned recovery; chỉ exact committed request mới replay, không auto-rebase/model retry/repair orphan. CHECK marker **không** là cross-table exclusion; mọi trusted writer phải tham gia guard.
4. Resolver kiểm owner trước workflow metadata, rồi phân loại V1 / unmarked / eligible / bound V2. Wrong schema, unknown/orphan/mixed/owner mismatch fail409. Legacy repository initialize chỉ resume row V1 hiện hữu, không còn bootstrap mới; guard áp dụng cả reads, mutations và approve. V1 hợp lệ vẫn giữ domain. Chat kiểm resolver trước history và cached replay; bound V2 không dùng general ChatMessage cache như bằng chứng kết quả Draft.
5. M2 chat chưa gọi bootstrap/model V2, kể cả fixture bật flag. UC5 V2 trả unavailable hữu ích; khi flag off không lặp yêu cầu tạo chat mới. Khi flag on, unmarked UC5 yêu cầu explicit new chat. Existing bound V2 trả unavailable, giữ state; UC2/general vẫn dùng Agent hiện có (UC4 nằm trong route general). Chỉ bật enrollment thực tế sau Auditor và mốc integration được Lead giao, **không bật trong task M2**.
6. Rollback: tắt enrollment/bootstrap mới, giữ columns/tables/version-aware reader/guards và data đã commit. Không quay về binary có thể tạo V1 vào marked session, không drop/backfill/convert dữ liệu. Legacy conversion để việc riêng.

## Domain và authority

Catalogue có title/period và Overview/Goal/Deliverables required; Audience/Exclusions, price, experience và date slots optional. UNSET/UNKNOWN/SET/SKIPPED tách biệt; candidate lỗi hoặc duplicate conflict lưu raw issue, giữ giá trị tốt cũ. Batch valid facts ghi một revision/history/checkpoint/receipt; qualifiers/phủ định giữ raw_text. Decimal exact >0, tối đa 9999999999.99/scale2, không float/round/currency inference; UTF-16 title255/description5000 là UC5 guards từ source compatibility.

`FactCandidate` không có stage/provenance/approval field. Direct fact source/actor/revision/receipt do backend gắn; AI SET cần acceptance binding đúng suggestion/display/source identity trong data contract. M2 chưa tạo/hiển thị/accept suggestions qua model/chat; dữ liệu contract không chứng minh một preview đã được user xem. READY predicate cần required + current description hash; M2 không có producer tạo READY/CONFIRMED. M3/M4 vẫn phải kiểm persisted display/acceptance/confirmation, không tin model echo receipt/hash.

`ProjectDraftService.apply` nhận owner principal, expected_revision, candidates và input_digest SHA256 server tính từ input chuẩn bị. Receipt key phân namespace client/internal; cùng client ID+digest replay committed metadata trước stale revision check, khác digest409; không có ID sinh identity riêng, không dedup arbitrary repeated text. Replayed outcome tách **current state** khỏi **historical committed_revision**, không khẳng định revision cũ vẫn current. Receipt chỉ metadata/digest/revisions/messageID/render hash, không duplicate toàn ChatMessage; M2 chưa có delivery producer. DB facts commit không đồng nghĩa ChatMessage persisted hay delivered. Lỗi M3/M4 sau commit phải giữ dữ liệu và phản hồi partial progress theo receipt.

D1 vẫn PENDING: `DatePolicy` là port/placeholder, chưa có adapter business clock/zone. SET date candidate trả `DATE_POLICY_UNAVAILABLE`, raw/value issue persisted, slot tốt cũ không bị xóa và không tự skip/confirm. Không resolve hôm nay/mai/offset hoặc date export, không mặc định bot timezone/UTC/+07. Timestamps UTC vận hành từ convention cũ chỉ phục vụ audit. Dates vẫn thuộc scope cuối sau quyết định Owner.

Không có universal semantic parser/verifier. M2 kiểm typed candidates và giữ raw qualifiers; M3 còn phải chứng minh extraction/approximate-price/negation/suggestion/advice không over-infer. Description/preview/confirmation refs chỉ là schemas M4, không phải runtime proof đã xác nhận; không endpoint export/Core side effect.

## Legacy test/eval compatibility

Production không có `allow_legacy_bootstrap`. `evals/uc5/legacy_fixture.py` chỉ tạo historical fixture ngoài request path trong DB synthetic isolated, với initialize history/checkpoint tương đương snapshot cũ. Test V1 và runner fixture setup dùng helper này rồi resume qua production guard. Không đổi frozen #72 cases/rubric/artifacts/historical score, không chạy live lại. Current runner fingerprint sẽ thay vì setup bridge/source mới; artifact cũ giữ nguyên source fingerprint lịch sử.

Default logs dùng log_step, chỉ operation/revisions/counts/error codes; không log raw facts/qualifiers/description/confirmation code/secrets. M3 sẽ nối run/case context M1 khi có Agent; M2 không có provider usage/reliability evidence. Independent Auditor do Lead giao sau local commit; không tự chuyển M3.
