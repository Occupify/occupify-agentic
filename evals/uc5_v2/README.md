# UC5 V2 — simple mock evaluation

Chạy từ root repo trong môi trường dependencies hiện có:

```sh
python -m evals.uc5_v2.run_eval
# Tương đương, ghi rõ chế độ:
python -m evals.uc5_v2.run_eval --mock
```

Chỉ có **MOCK_ONLY / MODEL_QUALITY_NOT_EVALUATED**. Không có `--live`, LLM judge,
provider/broker/Core connection hay app server. Không cài dependency mới. SQLite
mỗi case nằm trong temporary directory riêng và được xóa khi suite kết thúc;
không dùng `.env`, DB hoặc Agent đang live. Settings chỉ được inject trong mock
context, không sửa production settings/enrollment/env files.

`test_cases.yaml` chứa đúng 8 case và 76 expected checks cố định. Model JSON và
composition text là fixture; không đo khả năng GLM hiểu ngôn ngữ hoặc giữ ngữ
nghĩa. Những phần chạy code thật: Draft State/domain/repository/validators,
receipts, verified display, immutable Preview, confirmation, export, durable
creation claim và publisher wire encoding. Chỉ model/settings/AMQP transport bị
thay; AMQP transport trả `Basic.Ack` của SDK. `SENT` ở đây không phải Core-created.

Report actual được sinh tại `evals/uc5_v2/report.md`, gồm expected/actual/check
status, runtime errors, base source SHA và hashes của config/runner/metrics/mock
fixtures code. Wall time là thời gian harness offline, không latency/cost model.
Missing output, check sai hoặc exception đều FAIL; suite exit1 khi có FAIL, không
rerun tự động. Input config sai cũng exit1 và ghi setup failure.

```sh
# Output khác để không ghi đè report chính khi kiểm failure:
python -m evals.uc5_v2.run_eval --cases evals/uc5_v2/test_cases.yaml --output /tmp/uc5-mock-report.md
# Grader/runner tests độc lập, không dùng tests/conftest.py của app:
HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 \
  .venv/bin/pytest -p no:cacheprovider -q evals/uc5_v2/tests
```

1. `start`: facts thiếu, không default period/Preview/approval.
2. `choices`: multi facts + proposal chưa chọn + stored selection/AI provenance.
3. `optional`: answer/skip/defer optional, không đổi required hoặc auto Preview.
4. `current_view`: current intent và delivered offer, không carry old view flag.
5. `edit_preview`: sửa đúng field, invalidate old Preview/confirmation/code.
6. `confirm`: exact current owned display/code, generic/quoted/foreign bị chặn.
7. `payload`: chặn trước confirm, exact numeric price/body/omissions/replay.
8. `creation`: separate confirm/offer/CREATE, publisher mock một lần, replay giữ claim.

Không cover trong suite này: NOT_ROUTED/UNKNOWN/transport failures, OCC races,
full date grammar, PostgreSQL, HTTP/SSE/UI/browser hoặc model quality. Những phần
đó có targeted regressions riêng; không cộng vào điểm 8 case. Không PDF/SRS hay
Project thật được tạo. `evals/uc5` legacy và UC2 không được đổi hoặc import.
