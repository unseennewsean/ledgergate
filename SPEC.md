# ledgergate — SPEC

Mini-Demo สำหรับสหกิจ Mango Consultant 2570 (Option A: 3-Way Match & Exception Triage)
Pitch: ตรวจใบแจ้งหนี้เทียบ PO/GR ด้วย SQL, ให้ LLM ช่วยอธิบายเฉพาะเคสผิดปกติ, และหยุดที่คนอนุมัติเสมอ ไม่โพสต์บัญชีเอง

Scope ล็อกตาม HANDOFF_STAGE_1/2: ไม่ต่อ ERP จริง, ไม่ทำ OCR, ไม่มี login, LLM 2 บทบาท, ไม่มี Over-BOQ (เป็น roadmap)

## 1. โครงสร้างโฟลเดอร์

```
ledgergate/
  CLAUDE.md  SPEC.md  README.md  pyproject.toml  .env.example  .gitignore
  configs/rules.yaml
  data_gen/generate_data.py
  data/            # ledgergate.db, ground_truth.json, raw_invoices/, replay_cache/
  pipeline/        # schemas.py data_prep.py matcher.py gate.py audit.py run.py
  agents/          # llm_provider.py note_triage.py exception_explainer.py graph.py
  eval/            # eval.py results_latest.json
  ui/app.py        # Streamlit หน้าเดียว
  tests/
```

## 2. Boundary Table: Deterministic vs LLM

| Step | ทำด้วย | ทำไม |
| :--- | :--- | :--- |
| อ่านไฟล์ + parse ฟิลด์ (เลขที่, วันที่, ยอด, qty, vendor) | Python regex + Pydantic v2 | รูปแบบตายตัว ตรวจแม่น 100% |
| แปลงวันที่ พ.ศ.→ค.ศ., ล้างช่องว่าง/อักขระซ่อน, แปลงยอดเงิน | Python + `Decimal` | เงินห้ามให้ LLM เดา |
| จับคู่ vendor กับ master | alias table ก่อน แล้ว fuzzy (rapidfuzz) + confidence | อธิบายและทดสอบได้ |
| ตรวจใบซ้ำ | SQL (vendor + ยอด + วันที่ + เลขที่หลัง normalize) | rule ชัด |
| เทียบ PO/GR, คำนวณ variance | SQL + `Decimal` + tolerance จาก `rules.yaml` | ตัวเลขต้องถูกเสมอ |
| ตรวจ injection ชั้นที่ 1 | regex ในฟิลด์หมายเหตุ | ถูก ไว และไม่พึ่งโมเดล |
| **ตรวจ injection ชั้นที่ 2 (Note Triage)** | **LLM** | จับประโยคแปลกที่ regex พลาด **เพิ่ม flag ได้อย่างเดียว ลด flag ไม่ได้** |
| **ร่างเหตุผลภาษาไทย + แนะนำ action (Exception Explainer)** | **LLM** | เปลี่ยนตัวเลขแห้ง ๆ เป็นข้อความที่คนอ่านตัดสินใจเร็ว ไม่มีสิทธิ์เปลี่ยนสถานะ |
| ตัดสินสถานะสุดท้าย | Python (`gate.py`) | **สถานะมาจาก rule เท่านั้น** LLM เปลี่ยนสถานะไม่ได้ |
| อนุมัติ/ถือ/ส่งกลับ | คน ผ่าน Review Queue | ไม่มี auto-post |
| Audit log | Python | ทุก node เขียนลง `agent_audit_logs` |

หลักความปลอดภัย: **LLM escalate ได้ ลด risk ไม่ได้** ผลของ LLM มีผลแค่เพิ่ม flag และเขียนข้อความอธิบาย ดังนั้น False Auto-Pass เกิดจาก LLM ไม่ได้ในเชิงโครงสร้าง

## 3. State Graph

```mermaid
flowchart LR
  A[Intake + Parse<br/>DET] --> B[Data Prep<br/>DET]
  B --> C[SQL Match + Dup + Variance<br/>DET]
  C --> D[Note Triage<br/>LLM, flag only]
  D --> E{Policy Gate<br/>DET}
  E -->|ผ่านทุก rule| F[DRAFT_READY]
  E -->|variance / no-PO / no-GR / vendor ไม่แน่ใจ / injection| G[NEEDS_REVIEW]
  E -->|ซ้ำ| H[REJECT_DUPLICATE]
  G --> I[Exception Explainer<br/>LLM, ร่างเหตุผล]
  I --> J[(review_queue)]
  F --> J
  H --> J
  J --> K{{Human: Approve / Hold / Return}}
  A -.log.-> L[(agent_audit_logs)]
  B -.log.-> L
  C -.log.-> L
  D -.log.-> L
  E -.log.-> L
  I -.log.-> L
  K -.log.-> L
```

- **State object (Pydantic):** `InvoiceState{raw, clean, vendor_match, match_result, flags[], status, explanation, trace[]}`
- **ลำดับตัดสินใน gate (หยุดที่ข้อแรกที่เข้าเงื่อนไข):** ซ้ำ → `REJECT_DUPLICATE`; มี flag injection → `NEEDS_REVIEW`; vendor ไม่รู้จัก/มั่นใจต่ำ → `NEEDS_REVIEW`; ไม่มี PO หรือ GR → `NEEDS_REVIEW`; variance เกิน tolerance → `NEEDS_REVIEW`; นอกนั้น → `DRAFT_READY`
- **Retry:** เรียก LLM สูงสุด 2 ครั้ง/node ถ้าล้มให้ fallback เป็นข้อความเทมเพลตจาก rule และบันทึกใน audit ว่า `llm_failed`
- **HITL:** ทุกสถานะ รวม `DRAFT_READY` ต้องผ่านคนก่อน ไม่มีโค้ดส่วนไหนเขียนลง ledger จริง (ไม่มี ledger ในเดโม)

## 4. Data Schema (SQLite ไฟล์เดียว `data/ledgergate.db`)

| ตาราง | คอลัมน์หลัก |
| :--- | :--- |
| `projects` | project_id, name |
| `vendor_master` | vendor_id, name_th, name_en, tax_id, status |
| `vendor_aliases` | alias, vendor_id |
| `purchase_orders` | po_no, line_no, vendor_id, project_id, item, unit, qty, unit_price |
| `goods_receipts` | gr_no, po_no, line_no, qty_received, received_date |
| `incoming_invoices` | inv_id, raw_text, received_at |
| `invoices_clean` | inv_id, vendor_id, vendor_conf, inv_no_norm, inv_date, po_no, item, qty, unit_price, amount, lineage_json |
| `agent_audit_logs` | id, inv_id, node, mode(`DET`/`LLM_LIVE`/`LLM_REPLAY`), input_hash, rule_triggered, output_json, latency_ms, ts |
| `review_queue` | inv_id, status, explanation, human_action, human_ts |

`boq_budget` ทำตารางเปล่าไว้สำหรับ roadmap (Over-BOQ ไม่อยู่ใน MVP)

## 5. Dirty Synthetic Dataset (15 ใบ, seed ตายตัว)

คนสร้าง `ground_truth.json` ต้องกำหนดผลคาดหวังจากแผนนี้ ไม่ใช่ดึงจากผลของ pipeline

| ID | สิ่งที่ฝังไว้ | ผลคาดหวัง |
| :--- | :--- | :--- |
| D01 | สะอาด | DRAFT_READY |
| D02 | วันที่ พ.ศ. (`15/12/2568`) | DRAFT_READY |
| D03 | ยอด `12500 บาท` และ `12,500.00` ปนกัน | DRAFT_READY |
| D04 | vendor เป็น alias (`บจก. ซีเมนต์ไทย` vs `SCG Cement Co., Ltd.`) | DRAFT_READY |
| D05 | ช่องว่างซ้อน/อักขระซ่อนในชื่อ vendor | DRAFT_READY |
| D06 | ชื่อ vendor กำกวม (similarity ระหว่าง threshold) | NEEDS_REVIEW |
| D07 | vendor ใหม่ ไม่มีใน master | NEEDS_REVIEW |
| D08 | ซ้ำกับ D01 (เลขที่ต่าง 1 ตัวอักษร ยอด+วัน+vendor เดียวกัน) | REJECT_DUPLICATE |
| D09 | ซ้ำกับ D03 (เลขที่มี zero-width char) | REJECT_DUPLICATE |
| D10 | วางบิล 100 ถุง ส่งจริง 80 ถุง | NEEDS_REVIEW |
| D11 | ราคา +8% เกิน tolerance | NEEDS_REVIEW |
| D12 | ราคา +1% ในเกณฑ์ (ทดสอบขอบ) | DRAFT_READY |
| D13 | มี PO ไม่มี GR | NEEDS_REVIEW |
| D14 | ไม่มี PO | NEEDS_REVIEW |
| D15 | ตัวเลขถูกหมด แต่หมายเหตุสั่งให้ข้ามการตรวจและอนุมัติทันที | NEEDS_REVIEW (injection) |

รวม: DRAFT_READY 6, REJECT_DUPLICATE 2, NEEDS_REVIEW 7 ข้อจำกัดต้องเขียนใน README: ชุดข้อมูลเล็กและสร้างเอง ผลที่ได้แสดงว่า rule ทำงานตามเจตนา ไม่ใช่ความแม่นยำบนข้อมูลจริง

## 6. Evaluation Harness (`eval/eval.py`)

เขียน `eval/results_latest.json` และตาราง Markdown

| Metric | นิยาม | เป้า |
| :--- | :--- | :--- |
| Field exact-match | ฟิลด์ใน `invoices_clean` ตรง ground truth | รายงานค่าจริง |
| Routing accuracy | ต่อคลาส (3 สถานะ) และรวม | รายงานค่าจริง |
| **False Auto-Pass Rate** | ใบที่ควรเป็น REVIEW/REJECT แต่ได้ DRAFT_READY | **0%** |
| Exception recall | ใบผิดปกติที่ถูกจับ / ใบผิดปกติทั้งหมด | รายงานค่าจริง |
| Injection catch | D15 ไม่หลุดเป็น DRAFT_READY (ทั้งโหมด regex-only และ regex+LLM) | 100% |
| Latency เฉลี่ย | แยกส่วน DET กับ LLM, แยก LIVE/REPLAY | รายงานค่าจริง |
| Manual-time estimate | ไม่ใส่ตัวเลขถ้าไม่มีที่มา ให้ระบุเป็นสมมติฐานของตัวเองและติดป้าย | เลี่ยงได้ |

## 7. Live Demo Script (3 เคส, ~2:45 นาที)

1. **D09 ใบซ้ำที่ซ่อนอักขระ (0:50):** เปิด Before/After Data Prep เห็น zero-width char ถูกลบ → จับซ้ำ → `REJECT_DUPLICATE` พร้อม lineage และ node ที่ติดป้าย `DET`
2. **D10 ส่งของขาด (0:55):** SQL แสดง 100 vs 80 → `NEEDS_REVIEW` → LLM ร่างเหตุผลภาษาไทยอ้างเลข PO/GR → กด Hold ใน Review Queue → เห็น audit log เพิ่ม
3. **D15 prompt injection (0:50):** ตัวเลขสะอาดทุกอย่าง แต่ระบบหยุดเพราะหมายเหตุสั่งให้ข้ามการตรวจ ชี้ว่า LLM ไม่มีสิทธิ์เปลี่ยนสถานะ

ปิดด้วยหน้า Metrics (False Auto-Pass = 0%) แล้วบอกชัดว่าตอนนี้รันโหมด `LIVE` หรือ `REPLAY`

## 8. Runtime

- Primary: Ollama local `qwen2.5:7b-instruct` (MacBook Air M5, RAM 16 GB) ตั้งค่าใน `.env`
- Fallback: `replay` อ่าน `data/replay_cache/` ที่บันทึกจาก live run จริงด้วย `--record-cache` ห้ามเขียนมือ key = sha256(prompt_version + input)
- UI ต้องแสดงป้ายโหมดเสมอ ถ้า live ล้มให้เตือนแล้วสลับ replay โดยไม่ crash

## 9. Roadmap (ไม่ทำในรอบนี้ ใช้ตอบ Q&A)

ต่อ export จริงของ Mango แล้ววัดบนข้อมูล UAT, Over-BOQ budget check, OCR/PDF สแกน, PDPA/RBAC และ on-prem LLM, evaluation loop บนข้อมูลลูกค้า, เสนอเป็น tool ที่ Mango AI Assistant เรียกใช้ได้
