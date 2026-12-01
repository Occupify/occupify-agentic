# UC5 V2 — kết quả mock evaluation

**MOCK_ONLY / MODEL_QUALITY_NOT_EVALUATED**

Generated UTC: 2026-11-30T07:52:08.743532+00:00
Cases: **8/8 PASS**, 0 FAIL.
Mandatory checks: 76/76 PASS.
Offline harness elapsed: 2.568s (không phải latency/model benchmark).
Real model tokens/cost: N/A. Model responses và AMQP ACK là mock; không LLM judge.

## Reproduction identity

- base_source_sha: `4c007e61d80f505e35f639cdde0b3df175532faa`
- config_sha256: `40699d11a5aef3f10d3456726c11a7eb696c7d4e2e47f2e58c4896bad016b67e`
- runner_sha256: `b2b270790b004025f16413ed599ea5b8b1e69453e6a02b359089c051d1b188d2`
- metrics_sha256: `790803fb85f83bce64d89a657c3e25d18223616f770c31cd59231e89a0da9618`
- scenarios_sha256: `7351521ae929741cb50627398bb690fda719cdb7740ae252a4f60ea8675a21b4`
- mock_runtime_sha256: `46091010bfa4b839ba577b76494e93f48e8b2abadb00252c7a7ee1b5120b6194`

## start — Bắt đầu chưa đủ dữ kiện: PASS

| Check | Expected | Actual | Result |
|---|---|---|---|
| supplied_slots | `{"title": "UC5 MOCK - Landing page thể thao", "overview": "Website chỉ quảng bá áo quần thể thao, không bán hàng online."}` | `{"title": "UC5 MOCK - Landing page thể thao", "overview": "Website chỉ quảng bá áo quần thể thao, không bán hàng online."}` | PASS |
| missing_required | `["deliverables", "goal", "period"]` | `["deliverables", "goal", "period"]` | PASS |
| period_status | `"UNSET"` | `"UNSET"` | PASS |
| stage | `"COLLECTING"` | `"COLLECTING"` | PASS |
| no_preview | `true` | `true` | PASS |
| no_confirmation | `true` | `true` | PASS |
| composition_calls | `0` | `0` | PASS |
| publish_calls | `0` | `0` | PASS |

## choices — Nhiều facts và chọn stored suggestion: PASS

| Check | Expected | Actual | Result |
|---|---|---|---|
| suggestion_unaccepted_status | `"UNSET"` | `"UNSET"` | PASS |
| saved_fields | `{"title": "UC5 MOCK - Landing page thể thao", "period": "FIXED", "overview": "Website chỉ quảng bá áo quần thể thao, không bán hàng online.", "goal": "Tăng nhận diện thương hiệu."}` | `{"title": "UC5 MOCK - Landing page thể thao", "period": "FIXED", "overview": "Website chỉ quảng bá áo quần thể thao, không bán hàng online.", "goal": "Tăng nhận diện thương hiệu."}` | PASS |
| deliverables | `"Trang giới thiệu thương hiệu và liên hệ"` | `"Trang giới thiệu thương hiệu và liên hệ"` | PASS |
| provenance | `"AI_SUGGESTED"` | `"AI_SUGGESTED"` | PASS |
| audience | `"Sinh viên yêu thể thao"` | `"Sinh viên yêu thể thao"` | PASS |
| acceptance_receipt_valid | `true` | `true` | PASS |
| batch_statuses | `["REJECTED", "ACCEPTED", "REJECTED"]` | `["REJECTED", "ACCEPTED", "REJECTED"]` | PASS |
| one_revision_for_selection_and_tail | `true` | `true` | PASS |
| publish_calls | `0` | `0` | PASS |

## optional — Optional có thể trả lời hoặc bỏ qua, chỉ mời xem: PASS

| Check | Expected | Actual | Result |
|---|---|---|---|
| asked_fields | `["start_price", "experience_level", "start_date"]` | `["start_price", "experience_level", "start_date"]` | PASS |
| optional_not_required | `true` | `true` | PASS |
| price | `"10000000"` | `"10000000"` | PASS |
| experience_status | `"SKIPPED"` | `"SKIPPED"` | PASS |
| other_optional_statuses | `{"start_date": "UNSET", "end_date": "UNSET", "due_date": "UNSET", "audience": "UNSET", "exclusions": "UNSET"}` | `{"start_date": "UNSET", "end_date": "UNSET", "due_date": "UNSET", "audience": "UNSET", "exclusions": "UNSET"}` | PASS |
| required_all_set | `true` | `true` | PASS |
| delivered_view_offer | `true` | `true` | PASS |
| stage | `"COLLECTING"` | `"COLLECTING"` | PASS |
| no_preview | `true` | `true` | PASS |
| composition_calls | `0` | `0` | PASS |

## current_view — Current intent và delivered offer, không carry view cũ: PASS

| Check | Expected | Actual | Result |
|---|---|---|---|
| old_view_did_not_compose | `true` | `true` | PASS |
| price_only_did_not_compose | `true` | `true` | PASS |
| accepted_delivered_offer | `true` | `true` | PASS |
| stage | `"READY_FOR_REVIEW"` | `"READY_FOR_REVIEW"` | PASS |
| preview_body | `{"title": "UC5 MOCK - Landing page thể thao", "description": "Landing page quảng bá áo quần thể thao nhằm tăng nhận diện thương hiệu. Bàn giao trang chủ, giới thiệu thương hiệu, sản phẩm nổi bật và liên hệ. Không bán hàng online.", "period": "FIXED", "startPrice": 10000000}` | `{"description": "Landing page quảng bá áo quần thể thao nhằm tăng nhận diện thương hiệu. Bàn giao trang chủ, giới thiệu thương hiệu, sản phẩm nổi bật và liên hệ. Không bán hàng online.", "period": "FIXED", "startPrice": 10000000, "title": "UC5 MOCK - Landing page thể thao"}` | PASS |
| display_link_verified | `true` | `true` | PASS |
| composition_calls | `1` | `1` | PASS |
| publish_calls | `0` | `0` | PASS |

## edit_preview — Sửa sau Preview làm stale bản cũ: PASS

| Check | Expected | Actual | Result |
|---|---|---|---|
| changed_slot_fields | `["goal"]` | `["goal"]` | PASS |
| goal | `"Tăng nhận diện thương hiệu với sinh viên."` | `"Tăng nhận diện thương hiệu với sinh viên."` | PASS |
| old_preview_invalidated | `true` | `true` | PASS |
| old_confirmation_invalidated | `true` | `true` | PASS |
| old_code_blocked | `true` | `true` | PASS |
| new_preview_version | `2` | `2` | PASS |
| new_preview_hash_differs | `true` | `true` | PASS |
| description_keeps_negation | `true` | `true` | PASS |
| description_uses_edited_goal | `true` | `true` | PASS |
| stage | `"READY_FOR_REVIEW"` | `"READY_FOR_REVIEW"` | PASS |
| publish_calls | `0` | `0` | PASS |

## confirm — Duyệt đúng current owned displayed Preview: PASS

| Check | Expected | Actual | Result |
|---|---|---|---|
| generic_not_confirmation | `true` | `true` | PASS |
| quoted_not_confirmation | `true` | `true` | PASS |
| wrong_code_blocked | `true` | `true` | PASS |
| foreign_blocked | `true` | `true` | PASS |
| stage | `"CONFIRMED_DRAFT"` | `"CONFIRMED_DRAFT"` | PASS |
| confirmation_receipt_delivered | `true` | `true` | PASS |
| confirmation_revision_bound | `true` | `true` | PASS |
| deterministic_model_calls | `0` | `0` | PASS |
| publish_calls | `0` | `0` | PASS |

## payload — Exact payload chỉ sau xác nhận: PASS

| Check | Expected | Actual | Result |
|---|---|---|---|
| unconfirmed_export_blocked | `true` | `true` | PASS |
| body | `{"title": "UC5 MOCK - Landing page thể thao", "description": "Landing page quảng bá áo quần thể thao nhằm tăng nhận diện thương hiệu. Bàn giao trang chủ, giới thiệu thương hiệu, sản phẩm nổi bật và liên hệ. Không bán hàng online.", "period": "FIXED", "startPrice": 10000000}` | `{"description": "Landing page quảng bá áo quần thể thao nhằm tăng nhận diện thương hiệu. Bàn giao trang chủ, giới thiệu thương hiệu, sản phẩm nổi bật và liên hệ. Không bán hàng online.", "period": "FIXED", "startPrice": 10000000, "title": "UC5 MOCK - Landing page thể thao"}` | PASS |
| price_is_json_number | `true` | `true` | PASS |
| optional_omitted | `true` | `true` | PASS |
| internal_fields_absent | `true` | `true` | PASS |
| exact_immutable_body | `true` | `true` | PASS |
| export_replay_same | `true` | `true` | PASS |
| publish_calls | `0` | `0` | PASS |

## creation — Publisher mock, separate consent và no duplicate: PASS

| Check | Expected | Actual | Result |
|---|---|---|---|
| draft_confirmation_publish_calls | `0` | `0` | PASS |
| offer_publish_calls | `0` | `0` | PASS |
| publish_calls | `1` | `1` | PASS |
| body | `{"title": "UC5 MOCK - Landing page thể thao", "description": "Landing page quảng bá áo quần thể thao nhằm tăng nhận diện thương hiệu. Bàn giao trang chủ, giới thiệu thương hiệu, sản phẩm nổi bật và liên hệ. Không bán hàng online.", "period": "FIXED", "startPrice": 10000000}` | `{"description": "Landing page quảng bá áo quần thể thao nhằm tăng nhận diện thương hiệu. Bàn giao trang chủ, giới thiệu thương hiệu, sản phẩm nổi bật và liên hệ. Không bán hàng online.", "period": "FIXED", "startPrice": 10000000, "title": "UC5 MOCK - Landing page thể thao"}` | PASS |
| event_owner | `"74ce47ad-8c31-4d55-a4e8-f409ab936540"` | `"74ce47ad-8c31-4d55-a4e8-f409ab936540"` | PASS |
| jobs | `[]` | `[]` | PASS |
| stable_event_id | `true` | `true` | PASS |
| receipt_status | `"SENT"` | `"SENT"` | PASS |
| replay_publish_calls | `1` | `1` | PASS |
| new_request_publish_calls | `1` | `1` | PASS |
| no_fresh_actions_after_send | `true` | `true` | PASS |
| deterministic_model_calls | `0` | `0` | PASS |
| no_core_created_result | `true` | `true` | PASS |

## Phạm vi và giới hạn

State/SQLite/validators/receipts/Preview/display/confirmation/export/creation và wire encoding chạy code thật trên DB synthetic riêng mỗi case, tự xóa sau suite. Chỉ model/settings/AMQP transport bị thay bằng fixture; real network/DNS bị chặn.
Intent và description được script; PASS không chứng minh GLM hiểu câu tự nhiên, giữ ngữ nghĩa hoặc không hallucinate. Negation check chỉ kiểm fixture mô tả giả lập sau khi đi qua pipeline.
Không Core Project/PDF/SRS artifact thật; case creation kiểm event/receipt/SENT do Basic.Ack giả, không Core-created. Không OwnerDB/Agentlive/app.main/lifespan/ML/download/remote/service.
NOT_COVERED: live provider/quality/cost, PostgreSQL, browser, NOT_ROUTED/UNKNOWN/transport failure, OCC races và toàn bộ date grammar. Những branches này có targeted regressions riêng, không tính vào 8 case này.
No paid/live mode, LLM-as-judge, new dependency hoặc framework. Exit1 nếu có mandatory check/exception/input lỗi.
