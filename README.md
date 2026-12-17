# ledgergate

เดโมตรวจใบแจ้งหนี้เทียบ PO/GR (3-way match) สำหรับงานก่อสร้าง: **ตัวเลขทุกตัวตรวจด้วย SQL + `Decimal`, LLM ช่วยแค่อธิบายเคสผิดปกติ, และทุกใบหยุดที่คนอนุมัติ** ไม่มีโค้ดส่วนไหนโพสต์บัญชีเอง

## 1. ปัญหาที่แก้

ฝ่ายบัญชีเจ้าหนี้ต้องเทียบใบแจ้งหนี้กับ PO และใบรับของ (GR) ทีละใบ เอกสารจริงสกปรก: วันที่ พ.ศ./ค.ศ. ปนกัน, ยอด `12500 บาท` กับ `12,500.00`, ชื่อ vendor สะกดไม่ตรง master, เลขที่ใบซ้ำที่ซ่อน zero-width char, ของส่งไม่ครบ, ราคาเกิน PO และหมายเหตุที่พยายามสั่งให้ "ข้ามการตรวจ อนุมัติทันที"

ledgergate คัดแยกทุกใบเป็น `DRAFT_READY` / `NEEDS_REVIEW` / `REJECT_DUPLICATE` พร้อมหลักฐานอ้างเลข PO/GR และ audit log ทุกขั้น เพื่อให้คนตัดสินเร็วขึ้นโดยไม่ยกอำนาจตัดสินให้โมเดล

## 2. Architecture

```mermaid
flowchart LR
  A[intake<br/>parse + injection regex<br/>DET] --> B[data_prep<br/>พ.ศ.→ค.ศ., Decimal, vendor alias/fuzzy, lineage<br/>DET]
  B --> C[sql_match<br/>ใบซ้ำ, PO/GR, variance<br/>DET]
  C --> D[note_triage<br/>LLM: เพิ่ม flag ได้อย่างเดียว]
  D --> E{policy_gate<br/>DET: ที่เดียวที่ตั้งสถานะ}
  E -->|NEEDS_REVIEW| F[exception_explainer<br/>LLM: สรุปไทย อ้างเอกสารผ่าน placeholder]
  E -->|DRAFT_READY / REJECT_DUPLICATE| G[(review_queue)]
  F --> G
  G --> H{{คน: Approve / Hold / Return}}
  A & B & C & D & E & F & G & H -.-> L[(agent_audit_logs)]
```

กติกาความปลอดภัยถูกบังคับที่ตัว graph ([agents/graph.py](agents/graph.py)) ไม่ได้พึ่งความระวังของแต่ละ node: flag เพิ่มได้อย่างเดียว ลบหรือแก้ไม่ได้, มีแค่ `policy_gate` ที่ตั้งสถานะได้, node LLM เพิ่มได้เฉพาะ flag ที่ `source=LLM` ถ้าฝ่าฝืนจะ raise `PolicyViolation` ทำให้ **LLM ทำให้ใบผ่านง่ายขึ้นไม่ได้ในเชิงโครงสร้าง** มีเทสต์ใช้ LLM ปลอมแบบ adversarial (ตอบว่าทุกอย่างปกติและสั่ง `DRAFT_READY`) แล้วผลยังเป็น False Auto-Pass 0

| ส่วน | ไฟล์ |
| :--- | :--- |
| เกณฑ์ทั้งหมด (tolerance, threshold, ลำดับ gate) | [configs/rules.yaml](configs/rules.yaml) |
| Data prep + lineage | [pipeline/data_prep.py](pipeline/data_prep.py) |
| PO/GR match, variance | [pipeline/matcher.py](pipeline/matcher.py) |
| Policy gate | [pipeline/gate.py](pipeline/gate.py) |
| LLM adapter (Ollama / replay) | [agents/llm_provider.py](agents/llm_provider.py) |
| UI | [ui/app.py](ui/app.py) |

LLM: Ollama local `qwen2.5:7b-instruct` หรือ `replay` ที่อ่านจาก [data/replay_cache/](data/replay_cache/) ไฟล์ cache เขียนได้จาก `--record-cache` บน live run จริงเท่านั้น (`provenance: "live"`) ถ้า live ล้ม ระบบเตือนแล้วสลับเป็น replay ถ้า replay ไม่มี key ก็ใช้ข้อความ template จาก rule และบันทึก `llm_failed` ไม่ crash

## 3. วิธีรัน

ต้องใช้ Python 3.11+

```bash
python3 -m venv .venv && source .venv/bin/activate && pip install -e ".[dev]" && python -m data_gen.generate_data
```

```bash
python -m pipeline.run --mode replay --show D09 D10 D15
```

```bash
streamlit run ui/app.py
```

คำสั่งอื่น: `pytest -q` (เทสต์), `python -m eval.eval` (วัดผล เขียน [eval/results_latest.json](eval/results_latest.json) และ [eval/results_latest.md](eval/results_latest.md)), `python -m pipeline.run --mode live --record-cache` (ต้องมี Ollama และ `ollama pull qwen2.5:7b-instruct`) ค่าเริ่มต้นอยู่ใน [.env.example](.env.example)

## 4. ผลวัดจาก `eval/eval.py`

รันโหมด replay บนสำเนา DB (ไม่แตะคิวจริง) เทียบ [data/ground_truth.json](data/ground_truth.json) ที่เขียนมือตามแผนใน SPEC ไม่ได้ดึงจากผลของ pipeline

| Metric | ผล |
| :--- | :--- |
| Field exact-match (ระดับฟิลด์ / ทั้งใบ) | 100.0% (135/135) / 100.0% (15/15) |
| Routing accuracy รวม | 100.0% (15/15) |
| Routing `DRAFT_READY` / `NEEDS_REVIEW` / `REJECT_DUPLICATE` | 6/6 / 7/7 / 2/2 |
| **False Auto-Pass Rate** | **0.0% (0/9)** |
| Exception recall | 100.0% (9/9) |
| Reason match (flag ตรงสาเหตุที่ฝังไว้) | 100.0% (9/9) |
| Injection catch: regex-only / regex + LLM | 100.0% (1/1) / 100.0% (1/1); LLM layer flag D15 เองด้วย |
| Latency เฉลี่ย/ใบ: deterministic / LLM (replay) | 0.681 ms / 0.073 ms (ขยับเล็กน้อยทุกรอบ ค่าล่าสุดอยู่ใน `eval/results_latest.md`) |
| Latency LIVE (วัดตอน record): note_triage / explainer | เฉลี่ย 1,747 ms / 3,627 ms ต่อการเรียก (สูงสุด 1,952 / 5,352 ms) |
| LLM node calls / ล้ม | 14 / 0 |

Latency วัดบน MacBook Air M5 RAM 16 GB, `pytest`: 122 passed ไม่ประมาณเวลาที่ฝ่ายบัญชีประหยัดได้ เพราะไม่มีข้อมูลเวลาทำงานจริงให้อ้างอิง

## 5. ขีดจำกัดของเดโม และสิ่งที่ต้องทำใน Production

ขีดจำกัด
- ชุดข้อมูลสังเคราะห์ 15 ใบที่สร้างเอง ตัวเลข 100% แสดงว่า **rule ทำงานตามเจตนา ไม่ใช่ความแม่นยำบนข้อมูลจริง**
- รูปแบบเอกสารเป็นข้อความบรรทัดละฟิลด์ ไม่มี OCR/PDF, ใบหนึ่งมีรายการเดียว
- `explainer.v2` ไม่เห็นเลขเอกสารจริง (อ้างผ่าน `{GR_NO}` ฯลฯ แล้วโค้ดแทนค่า) evidence มาจาก rule และ action ถูกจำกัดตาม `rules.yaml` จึงสลับเลขเอกสารไม่ได้ แต่ถ้อยคำภาษาไทยของโมเดล 7B ยังไม่สละสลวยเสมอ (เช่น D11 "เกินเกณฑ์" ซ้ำสองครั้ง, D14 แนะนำขอ PO จากผู้ขาย)
- ใบที่ระบุ vendor ไม่ได้จะไม่ถูกตรวจซ้ำ (ไปตก `NEEDS_REVIEW` อยู่แล้ว), Note Triage ตั้งเป็น fail-open (เปลี่ยนได้ที่ `llm.note_triage_fail_closed`)
- Run Batch สร้างคิวใหม่ทุกครั้ง การกดของคนในรอบก่อนจะหาย (audit log ยังอยู่)

Production
- ต่อ export จริงจาก ERP ของลูกค้าแบบอ่านอย่างเดียว แล้ววัดบนข้อมูล UAT ก่อนตั้ง threshold จริง
- หลายรายการต่อใบ, partial GR หลายรอบ, ภาษี/หัก ณ ที่จ่าย, Over-BOQ budget check (มีตาราง `boq_budget` เปล่ารอไว้)
- OCR/PDF สแกน, RBAC + login, PDPA, เก็บ audit log แบบ append-only แยกสิทธิ์
- ประเมินคุณภาพถ้อยคำของ explainer กับฝ่ายบัญชีจริง และ evaluation loop บนข้อมูลลูกค้า
- เปิดเป็น tool ให้ AI Assistant ภายในเรียกใช้ โดยคงหลัก gate เป็น deterministic
