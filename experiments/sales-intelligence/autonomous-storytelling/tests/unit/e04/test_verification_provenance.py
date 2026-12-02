"""Kiểm thử đơn vị cho `SnapshotVersions` và `VerificationProvenanceRecord` phục vụ `SHG-12` (`E04-T02`).

1. File này giải quyết vấn đề gì?
   Xác minh cấu trúc truy vết liên kết `candidate_id`, `candidate_content_hash` (SHA-256),
   `tenant/session/epoch/plan/revision/SKU`, `snapshot_versions`, guardrail/P05/pre-commit/dispatch/ACK.
2. Trách nhiệm chính của module là gì?
   Kiểm tra tính một nguồn chân lý của `SnapshotVersions`, từ chối nhảy cóc lifecycle (ví dụ
   có ACK khi thiếu P05 hoặc dispatch), từ chối SHA-256 sai và xác nhận DTO không tự cấp `VERIFIED`.
3. Module này liên kết với các thành phần nào?
   Kiểm thử trực tiếp `p06.schemas.resilience.SnapshotVersions` và `VerificationProvenanceRecord`.
4. Input và output chính là gì?
   Input là bản ghi provenance đầy đủ hoặc một phần theo vòng đời; Output là kết quả pytest tất định.
5. Có những constraints hoặc invariants quan trọng nào?
   Không thực thi kiểm chứng runtime P05 hay `SHG-12` evaluator (thuộc T06/T09).
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from p06.schemas import SnapshotVersions, VerificationProvenanceRecord

_HASH_OK = "c" * 64


def _make_provenance(**overrides: object) -> VerificationProvenanceRecord:
    """Tạo nhanh một `VerificationProvenanceRecord` hợp lệ."""
    payload: dict[str, object] = {
        "candidate_id": "cand-01",
        "candidate_content_hash": _HASH_OK,
        "tenant_id": "tenant-01",
        "session_id": "session-01",
        "session_epoch": 1,
        "plan_id": "plan-01",
        "plan_revision": 1,
        "sku_id": "SKU-HONEY-01",
        "snapshot_versions": SnapshotVersions(
            knowledge_version=2,
            ocop_version=1,
            rights_version=3,
        ),
    }
    payload.update(overrides)
    return VerificationProvenanceRecord.model_validate(payload)


class TestVerificationProvenanceRecord:
    """Kiểm định tính toàn vẹn chuỗi truy vết `VerificationProvenanceRecord`."""

    def test_partial_provenance_before_p05_and_ack_does_not_claim_verified(self) -> None:
        """DTO mới ở bước guardrail chưa có P05/dispatch/ACK phải hợp lệ và không báo đủ chuỗi."""
        partial = _make_provenance(guardrail_decision_ids=("gr-conflict-01", "gr-qual-01"))
        assert partial.knowledge_version == 2
        assert partial.ocop_version == 1
        assert partial.rights_version == 3
        assert partial.p05_gate_decision_id is None
        assert partial.dispatch_event_id is None
        assert partial.playback_ack_event_id is None
        assert partial.has_p05_decision is False
        assert partial.has_complete_provenance_chain is False
        assert VerificationProvenanceRecord.model_validate_json(partial.model_dump_json()) == partial

    def test_complete_provenance_chain_roundtrip_and_immutability(self) -> None:
        """Chuỗi provenance đầy đủ qua ACK giữ nguyên dữ liệu sau JSON round-trip và bất biến."""
        full = _make_provenance(
            guardrail_decision_ids=("gr-01", "gr-02"),
            p05_gate_decision_id="p05-allow-01",
            pre_commit_reverification_id="precommit-01",
            dispatch_event_id="disp-01",
            playback_ack_event_id="ack-01",
        )
        assert full.has_p05_decision is True
        assert full.has_complete_provenance_chain is True
        assert VerificationProvenanceRecord.model_validate_json(full.model_dump_json()) == full

        with pytest.raises(ValidationError):
            full.p05_gate_decision_id = "tampered"  # type: ignore[misc]
        with pytest.raises(ValidationError):
            full.snapshot_versions.knowledge_version = 99  # type: ignore[misc]

    def test_invalid_hashes_duplicates_and_skipped_lifecycle_stages_rejected(self) -> None:
        """Từ chối SHA-256 sai, trùng guardrail ID, và nhảy cóc giai đoạn khi thiếu P05/dispatch."""
        with pytest.raises(ValidationError):
            _make_provenance(candidate_content_hash="not-a-sha256")

        with pytest.raises(ValidationError):
            _make_provenance(guardrail_decision_ids=("gr-01", "gr-01"))

        with pytest.raises(ValidationError):
            _make_provenance(pre_commit_reverification_id="precommit-01", p05_gate_decision_id=None)

        with pytest.raises(ValidationError):
            _make_provenance(dispatch_event_id="disp-01", p05_gate_decision_id=None)

        with pytest.raises(ValidationError):
            _make_provenance(
                p05_gate_decision_id="p05-01",
                pre_commit_reverification_id=None,
                dispatch_event_id="disp-01",
            )

        with pytest.raises(ValidationError):
            _make_provenance(
                p05_gate_decision_id="p05-01",
                pre_commit_reverification_id="precommit-01",
                dispatch_event_id=None,
                playback_ack_event_id="ack-01",
            )

        with pytest.raises(ValidationError):
            _make_provenance(extra_field="unexpected")

    def test_scope_binding_session_epoch_plan_revision_and_snapshot_bounds_rejected(self) -> None:
        """Từ chối `session_epoch`, `plan_revision`, scope IDs hoặc `SnapshotVersions` không hợp lệ."""
        for bad_int in (0, -1, True):
            with pytest.raises(ValidationError):
                _make_provenance(session_epoch=bad_int)
            with pytest.raises(ValidationError):
                _make_provenance(plan_revision=bad_int)
            with pytest.raises(ValidationError):
                SnapshotVersions(knowledge_version=bad_int, ocop_version=1, rights_version=1)  # type: ignore[arg-type]
            with pytest.raises(ValidationError):
                SnapshotVersions(knowledge_version=1, ocop_version=bad_int, rights_version=1)  # type: ignore[arg-type]
            with pytest.raises(ValidationError):
                SnapshotVersions(knowledge_version=1, ocop_version=1, rights_version=bad_int)  # type: ignore[arg-type]

        for blank_field in ("tenant_id", "session_id", "plan_id", "sku_id", "candidate_id"):
            with pytest.raises(ValidationError):
                _make_provenance(**{blank_field: "   "})
