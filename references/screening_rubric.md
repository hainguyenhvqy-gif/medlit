# MedLit Screening & Priority Ranking Rubric (PRISMA 2020)

## 1. Choosing the Right Framing Lens (Do Not Force One Template)

- **Prognostic Factor Studies** *(e.g., PET/CT MTV, TLG, SMI/SMD predicting OS/DFS/PFS)*: Use **CHARMS-PF** (Population, Index prognostic factors, Comparator/adjustment covariates, Outcomes & follow-up horizon, Timing — e.g. pre-treatment baseline).
- **Prediction Models / Radiomics / Medical AI**: Use **TRIPOD+AI** (check development vs external validation, clinical setting, outcome definition).
- **Diagnostic Test Accuracy**: Use **PIRD** (Population, Index test, Reference standard, Target condition).
- **Interventional Studies**: Use **PICO** (Population, Intervention, Comparator, Outcome, Study design).

## 2. Priority Tiers (`P1` – `P4`)

- **`P1` (Bắt buộc phải đọc / Must-Read Core)**:
  - Primary empirical study directly evaluating the exact target population, index factor/intervention, and primary outcome; OR authoritative specialty clinical practice guideline; OR directly matching systematic review/meta-analysis (used to cross-check primary study coverage, never as a substitute for primary extraction).
- **`P2` (Rất quan trọng / High-Importance)**:
  - Primary study on the target disease/factor with broader mixed histology/stage, key methodological comparison (e.g., segmentation threshold comparison), or closely coupled prognostic/biomarker interaction.
- **`P3` (Bổ trợ / Supporting)**:
  - Technical standardization paper, adjacent clinical setting, or secondary endpoint analysis.
- **`P4` (Tham khảo / Background Reference)**:
  - General narrative review, editorial commentary, or background context.

**Strict Rules**:
1. **Never** use citation count as a cutoff (recent 2025–2026 primary cohorts have 0–2 citations!).
2. **Never** lower `P1` to `P2/P3` because full-text PDF is paywalled.
3. Flag any paper with `RETRACTED` in `integrity_flags` as `EXCLUDED` with `exclusion_reason_code: "RETRACTED_WORK"`.

## 3. Decisions JSON Schema for `medlit screen-apply`

Write a JSON list where each item has:

```json
[
  {
    "paper_id": "pap_0123456789",
    "decision": "INCLUDED",
    "priority": "P1",
    "evidence_type": "Retrospective Cohort",
    "rationale": "Nghiên cứu đoàn hệ gốc đánh giá trực tiếp MTV và TLG trên 18F-FDG PET/CT trước điều trị ở bệnh nhân ESCC.",
    "priority_rationale": "Trực tiếp đo HR đa biến của pre-treatment MTV/TLG cho OS/PFS trên quần thể squamous cell carcinoma."
  },
  {
    "paper_id": "pap_9876543210",
    "decision": "EXCLUDED",
    "priority": "P4",
    "exclusion_reason_code": "WRONG_POPULATION",
    "rationale": "Nghiên cứu trên ung thư phổi không tế bào nhỏ (NSCLC), không có bệnh nhân ung thư thực quản."
  }
]
```

Valid `exclusion_reason_code` values:
`WRONG_POPULATION`, `WRONG_INDEX_TEST_OR_EXPOSURE`, `WRONG_COMPARATOR`, `WRONG_OUTCOME`, `WRONG_STUDY_DESIGN`, `REVIEW_OR_EDITORIAL_NO_PRIMARY_DATA`, `CASE_REPORT_OR_TOO_SMALL`, `ANIMAL_OR_IN_VITRO`, `NON_TARGET_HISTOLOGY_OR_SUBTYPE`, `DUPLICATE_COHORT_SUPERSEDED`, `RETRACTED_WORK`, `INSUFFICIENT_DATA_OR_LANGUAGE`, `OTHER`.
