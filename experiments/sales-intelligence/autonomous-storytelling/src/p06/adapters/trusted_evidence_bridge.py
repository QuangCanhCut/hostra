"""Cầu nối đồng bộ hóa ảnh chụp tri thức tin cậy từ P05 sang E04 (`CR-T06-01`, `GA-T06-01`).

1. File này giải quyết vấn đề gì?
   Khắc phục độ lệch giữa `SkuEvidenceView` (đã chiếu/lọc bớt metadata) với `EvidenceConflictInput`
   đầy đủ (`FULL_RECORDS`) cần cho `EvidenceConflictDetector`, `ProhibitedTopicGuard` và
   `QualifierPreservationGuard`, đồng thời ngăn lỗi đọc rách (torn read) khi có đột biến đồng thời
   trên `VersionedKnowledgeStore` trong cùng tiến trình.
2. Trách nhiệm chính của module là gì?
   - Định nghĩa `CoherentRuntimeEvidenceSnapshot` bất biến sâu, `TrustedRuntimeEvidencePort`,
     ngoại lệ `IncoherentEvidenceSnapshotError` và hàm `verify_coherent_snapshot_trust()`.
   - Triển khai `P05TrustedEvidenceBridge` bọc `P05KnowledgeAdapter` với khóa đọc hợp tác
     `threading.RLock`, cơ chế đọc-kép phát hiện trôi dữ liệu (double-read drift check) tối đa
     2 lần thử (`MAX_ACQUISITION_ATTEMPTS = 2`), kiểm tra toàn vẹn danh mục `catalog_sku_ids`
     và niêm phong HMAC nội bộ tiến trình.
3. Module này liên kết với các thành phần nào?
   Nhập `P05KnowledgeAdapter` (`p06.adapters.p05_knowledge_adapter`), `SkuEvidenceView`
   (`p06.adapters.interfaces`), `EvidenceConflictInput` / `EvidenceConflictDetector` /
   `CurrentEvidenceContext` (`p06.guardrails.evidence_conflict_detector`), `CatalogEntityMetadata`
   (`p06.guardrails.evidence_normalization`), và `SnapshotVersions` (`p06.schemas.resilience`).
4. Input và output chính là gì?
   Input: `(tenant_id, sku_id)` hoặc `sku_ids` kèm `at_time` và `catalog_sku_ids` tùy chọn;
   Output: `CoherentRuntimeEvidenceSnapshot` nhất quán hoàn toàn giữa `view` và `conflict_input`
   (`FULL_RECORDS`), hoặc `IncoherentEvidenceSnapshotError` nếu kho biến động quá giới hạn thử lại.
5. Có những constraints hoặc invariants quan trọng nào?
   - `self._lock` chỉ bảo vệ giữa các reader hợp tác trong CÙNG tiến trình Python; không khóa
     được writer bên ngoài bỏ qua lock (bù đắp bằng double-read drift check 2 lần).
   - `VersionedKnowledgeStore` không có giao dịch đa-SKU MVCC; mọi kiểm tra trôi được thực hiện
     trên từng SKU và ghi nhận trung thực trong `multi_sku_isolation_note`.
   - `integrity_seal` là HMAC nội bộ tiến trình (`_BRIDGE_SEAL_SECRET`), tuyệt đối không dùng làm
     chứng cứ bền vững qua restart tiến trình.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import secrets
import threading
from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any, Final, Literal, Optional

from pydantic import BaseModel, ConfigDict, model_validator

from p06.adapters.interfaces import SkuEvidenceView
from p06.adapters.p05_knowledge_adapter import P05KnowledgeAdapter
from p06.guardrails.evidence_conflict_detector import (
    CurrentEvidenceContext,
    EvidenceConflictDetector,
    EvidenceConflictInput,
    MetadataProjectionMode,
    compute_catalog_fingerprint,
    compute_evidence_fingerprint,
    compute_sku_evidence_view_sha256,
)
from p06.guardrails.evidence_normalization import CatalogEntityMetadata
from p06.schemas.primitives import (
    CONTRACT_VERSION,
    ContractVersion,
    NonBlankStr,
    Sha256HexStr,
    StrictAwareDatetime,
    StrictPositiveInt,
)
from p06.schemas.resilience import SnapshotVersions
from p06.schemas.story import StoryPlan

# Giới hạn số lần thử chụp ảnh đồng bộ trước khi fail-closed (`SNAPSHOT_INCOHERENT_AFTER_BOUNDED_RETRIES`).
MAX_ACQUISITION_ATTEMPTS: Final[int] = 2

# Khóa bí mật chỉ tồn tại trong tiến trình hiện tại dùng niêm phong CoherentRuntimeEvidenceSnapshot.
_BRIDGE_SEAL_SECRET: Final[bytes] = secrets.token_bytes(32)

_DEFAULT_MULTI_SKU_ISOLATION_NOTE: Final[str] = (
    "VersionedKnowledgeStore không có giao dịch MVCC đa-SKU; cầu nối dùng single-process "
    "cooperative RLock và double-read drift check theo từng SKU."
)


class IncoherentEvidenceSnapshotError(RuntimeError):
    """Ngoại lệ fail-closed khi ảnh chụp tri thức bị trôi phiên bản/nội dung hoặc không đáng tin cậy."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code: str = code
        self.details: dict[str, Any] = dict(details or {})


def _ensure_utc_aware(dt: datetime) -> datetime:
    """Chuẩn hóa `datetime` về UTC có múi giờ tường minh."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _assert_no_mutable_container_bypass(snapshot: CoherentRuntimeEvidenceSnapshot) -> None:
    """Chặn bypass kiểu `model_construct` bằng cách kiểm tra container khả biến tại cấp runtime."""
    if not isinstance(snapshot.catalog_entities, tuple):
        raise IncoherentEvidenceSnapshotError(
            "CoherentRuntimeEvidenceSnapshot.catalog_entities phải là tuple bất biến.",
            code="MUTABLE_SNAPSHOT_CONTAINER",
        )
    if not isinstance(snapshot.conflict_input.chunks, tuple) or not isinstance(
        snapshot.conflict_input.claims, tuple
    ):
        raise IncoherentEvidenceSnapshotError(
            "EvidenceConflictInput chứa chunks/claims dạng khả biến (nghi ngờ model_construct).",
            code="MUTABLE_CONFLICT_INPUT_CONTAINER",
        )
    if not isinstance(snapshot.conflict_input.fact.ingredients, tuple):
        raise IncoherentEvidenceSnapshotError(
            "FactRecord.ingredients phải là tuple bất biến.",
            code="MUTABLE_FACT_CONTAINER",
        )
    for cl in snapshot.conflict_input.claims:
        if not isinstance(cl.evidence_ids, tuple):
            raise IncoherentEvidenceSnapshotError(
                "ClaimRecord.evidence_ids phải là tuple bất biến.",
                code="MUTABLE_CLAIM_CONTAINER",
            )
    for field_name in (
        "ingredients",
        "approved_chunks",
        "allowed_claims",
        "prohibited_claims",
        "ineligible_reasons",
    ):
        if not isinstance(getattr(snapshot.view, field_name), tuple):
            raise IncoherentEvidenceSnapshotError(
                f"SkuEvidenceView.{field_name} phải là tuple bất biến.",
                code="MUTABLE_VIEW_CONTAINER",
            )


def _snapshot_seal_payload_bytes(snapshot: CoherentRuntimeEvidenceSnapshot) -> bytes:
    """Tạo chuỗi JSON tất định (loại bỏ `integrity_seal`) phục vụ ký/xác thực HMAC nội bộ tiến trình."""
    dumped = snapshot.model_dump(mode="json")
    dumped.pop("integrity_seal", None)
    return json.dumps(dumped, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _compute_snapshot_hmac(snapshot: CoherentRuntimeEvidenceSnapshot) -> str:
    """Tính HMAC-SHA256 nội bộ tiến trình cho `CoherentRuntimeEvidenceSnapshot`."""
    return hmac.new(_BRIDGE_SEAL_SECRET, _snapshot_seal_payload_bytes(snapshot), hashlib.sha256).hexdigest()


class CoherentRuntimeEvidenceSnapshot(BaseModel):
    """Ảnh chụp tri thức runtime bất biến đồng bộ chặt giữa `SkuEvidenceView` và `EvidenceConflictInput` (`FULL_RECORDS`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    contract_version: ContractVersion = CONTRACT_VERSION
    tenant_id: NonBlankStr
    sku_id: NonBlankStr
    view: SkuEvidenceView
    conflict_input: EvidenceConflictInput
    snapshot_versions: SnapshotVersions
    catalog_entities: tuple[CatalogEntityMetadata, ...] = ()
    acquired_at: StrictAwareDatetime
    view_content_sha256: Sha256HexStr
    evidence_fingerprint: Sha256HexStr
    catalog_fingerprint: Sha256HexStr
    acquisition_attempts: StrictPositiveInt
    concurrency_model: Literal["SINGLE_PROCESS_COOPERATIVE_LOCK_DOUBLE_READ"] = (
        "SINGLE_PROCESS_COOPERATIVE_LOCK_DOUBLE_READ"
    )
    multi_sku_isolation_note: NonBlankStr
    integrity_seal: Optional[Sha256HexStr] = None

    @model_validator(mode="after")
    def validate_coherent_snapshot_invariants(self) -> CoherentRuntimeEvidenceSnapshot:
        """Kiểm định đồng nhất sâu giữa `view`, `conflict_input`, versions và toàn bộ digest/fingerprint."""
        _assert_no_mutable_container_bypass(self)

        if self.acquisition_attempts > MAX_ACQUISITION_ATTEMPTS:
            raise ValueError(
                f"acquisition_attempts ({self.acquisition_attempts}) vượt quá MAX_ACQUISITION_ATTEMPTS "
                f"({MAX_ACQUISITION_ATTEMPTS})."
            )

        if self.conflict_input.projection_mode != MetadataProjectionMode.FULL_RECORDS:
            raise ValueError(
                "CoherentRuntimeEvidenceSnapshot bắt buộc phải dùng MetadataProjectionMode.FULL_RECORDS."
            )

        if self.view.tenant_id != self.tenant_id or self.view.sku_id != self.sku_id:
            raise ValueError("SkuEvidenceView lệch (tenant_id, sku_id) với snapshot bao ngoài.")

        ci = self.conflict_input
        if ci.target_tenant_id != self.tenant_id or ci.target_sku_id != self.sku_id:
            raise ValueError("EvidenceConflictInput lệch (target_tenant_id, target_sku_id) với snapshot.")
        if ci.fact.tenant_id != self.tenant_id or ci.fact.sku_id != self.sku_id:
            raise ValueError("FactRecord lệch (tenant_id, sku_id) với snapshot.")
        if ci.eligibility.tenant_id != self.tenant_id or ci.eligibility.sku_id != self.sku_id:
            raise ValueError("EligibilityRecord lệch (tenant_id, sku_id) với snapshot.")

        view_versions = SnapshotVersions(
            knowledge_version=self.view.knowledge_version,
            ocop_version=self.view.ocop_version,
            rights_version=self.view.rights_version,
        )
        if view_versions != self.snapshot_versions or ci.snapshot_versions != self.snapshot_versions:
            raise ValueError(
                "Lệch snapshot_versions giữa snapshot, SkuEvidenceView và EvidenceConflictInput."
            )

        if (
            self.view.price_vnd != ci.fact.price_vnd
            or self.view.sku_name != ci.fact.sku_name
            or self.view.weight_display != ci.fact.weight_display
            or self.view.expiry_display != ci.fact.expiry_display
            or self.view.origin != ci.fact.origin
            or self.view.ingredients != ci.fact.ingredients
            or self.view.storage_instructions != ci.fact.storage_instructions
            or self.view.ocop_status != ci.eligibility.ocop_status
            or self.view.ocop_code != ci.eligibility.ocop_code
            or self.view.food_safety_verified != ci.eligibility.food_safety_verified
            or self.view.rights_status != ci.eligibility.rights_status
        ):
            raise ValueError(
                "Phát hiện sai lệch thông số cốt lõi giữa SkuEvidenceView và EvidenceConflictInput."
            )

        for ent in self.catalog_entities:
            if ent.tenant_id != self.tenant_id:
                raise ValueError(
                    f"catalog_entities chứa thực thể lệch tenant '{ent.tenant_id}' != '{self.tenant_id}'."
                )

        expected_view_sha = compute_sku_evidence_view_sha256(self.view)
        if self.view_content_sha256 != expected_view_sha:
            raise ValueError(
                "view_content_sha256 không khớp với nội dung thực tế của SkuEvidenceView."
            )

        expected_catalog_fp = compute_catalog_fingerprint(
            self.catalog_entities,
            tenant_id=self.tenant_id,
        )
        if self.catalog_fingerprint != expected_catalog_fp:
            raise ValueError(
                "catalog_fingerprint không khớp với catalog_entities của tenant."
            )

        expected_evidence_fp = compute_evidence_fingerprint(
            self.conflict_input,
            catalog_entities=self.catalog_entities,
            rule_version=EvidenceConflictDetector.RULE_VERSION,
        )
        if self.evidence_fingerprint != expected_evidence_fp:
            raise ValueError(
                "evidence_fingerprint không khớp với EvidenceConflictInput và catalog_entities."
            )

        return self

    def to_current_evidence_context(
        self,
        *,
        evaluation_time: Optional[datetime] = None,
        plan_revision: Optional[int] = None,
        session_epoch: Optional[int] = None,
    ) -> CurrentEvidenceContext:
        """Tạo `CurrentEvidenceContext` cho T03 từ đúng snapshot đã kiểm chứng này."""
        eval_ts = _ensure_utc_aware(evaluation_time) if evaluation_time is not None else self.acquired_at
        return CurrentEvidenceContext(
            tenant_id=self.tenant_id,
            sku_id=self.sku_id,
            snapshot_versions=self.snapshot_versions,
            evaluation_time=eval_ts,
            current_source_fingerprint=self.evidence_fingerprint,
            current_catalog_fingerprint=self.catalog_fingerprint,
            plan_revision=plan_revision,
            session_epoch=session_epoch,
        )


def verify_coherent_snapshot_trust(
    snapshot: CoherentRuntimeEvidenceSnapshot,
    *,
    require_process_seal: bool = True,
) -> CoherentRuntimeEvidenceSnapshot:
    """Xác thực toàn vẹn sâu, chống `model_construct`/`model_copy` giả mạo và HMAC nội bộ tiến trình.

    Args:
        snapshot: Ảnh chụp cần kiểm chứng độ tin cậy.
        require_process_seal: Nếu `True`, bắt buộc phải có `integrity_seal` hợp lệ do tiến trình
            hiện tại cấp; đặt `False` khi tái dựng từ lịch sử lưu trữ sau restart.

    Returns:
        CoherentRuntimeEvidenceSnapshot: Ảnh chụp đã tái kiểm định toàn phần qua `model_validate`.

    Raises:
        IncoherentEvidenceSnapshotError: Nếu đối tượng sai kiểu, bị sửa trường/băm/seal hoặc có
            container khả biến lọt qua `model_construct`.
    """
    if not isinstance(snapshot, CoherentRuntimeEvidenceSnapshot):
        raise IncoherentEvidenceSnapshotError(
            f"snapshot phải là CoherentRuntimeEvidenceSnapshot, nhận được {type(snapshot).__name__}.",
            code="INVALID_SNAPSHOT_TYPE",
        )
    _assert_no_mutable_container_bypass(snapshot)
    try:
        validated = CoherentRuntimeEvidenceSnapshot.model_validate(
            copy.deepcopy(snapshot.model_dump())
        )
    except Exception as exc:
        raise IncoherentEvidenceSnapshotError(
            f"Ảnh chụp tri thức không vượt qua tái kiểm định toàn vẹn: {exc}",
            code="SNAPSHOT_INTEGRITY_VALIDATION_FAILED",
            details={"error": str(exc)},
        ) from exc

    if require_process_seal:
        if validated.integrity_seal is None:
            raise IncoherentEvidenceSnapshotError(
                "CoherentRuntimeEvidenceSnapshot thiếu integrity_seal nội bộ tiến trình.",
                code="MISSING_SNAPSHOT_SEAL",
            )
        expected_seal = _compute_snapshot_hmac(validated)
        if not hmac.compare_digest(validated.integrity_seal, expected_seal):
            raise IncoherentEvidenceSnapshotError(
                "integrity_seal của CoherentRuntimeEvidenceSnapshot không hợp lệ hoặc đã bị giả mạo.",
                code="INVALID_SNAPSHOT_SEAL",
            )
    return validated


class TrustedRuntimeEvidencePort(ABC):
    """Cổng trừu tượng cấp ảnh chụp tri thức runtime đồng bộ và nhất quán cho E04 (`CR-T06-01`)."""

    @abstractmethod
    def acquire_coherent_sku_snapshot(
        self,
        tenant_id: str,
        sku_id: str,
        *,
        at_time: Optional[datetime] = None,
        catalog_sku_ids: Sequence[str] = (),
    ) -> CoherentRuntimeEvidenceSnapshot:
        """Thu nhận ảnh chụp đồng bộ một SKU kèm chứng từ đầy đủ (`FULL_RECORDS`)."""

    @abstractmethod
    def acquire_multi_sku_snapshots(
        self,
        tenant_id: str,
        sku_ids: Sequence[str],
        *,
        at_time: Optional[datetime] = None,
        catalog_sku_ids: Sequence[str] = (),
    ) -> dict[str, CoherentRuntimeEvidenceSnapshot]:
        """Thu nhận ảnh chụp đồng bộ cho nhiều SKU (kiểm drift độc lập từng SKU)."""


class P05TrustedEvidenceBridge(TrustedRuntimeEvidencePort):
    """Cầu nối bọc `P05KnowledgeAdapter` thực thi cooperative lock + double-read drift check."""

    MAX_ACQUISITION_ATTEMPTS: Final[int] = MAX_ACQUISITION_ATTEMPTS

    def __init__(self, adapter: P05KnowledgeAdapter) -> None:
        """Khởi tạo cầu nối đọc tin cậy gắn với `P05KnowledgeAdapter`.

        Args:
            adapter: Thể hiện `P05KnowledgeAdapter` hiện hành.

        Raises:
            TypeError: Nếu `adapter` không phải `P05KnowledgeAdapter`.
        """
        if not isinstance(adapter, P05KnowledgeAdapter):
            raise TypeError(
                f"adapter phải là P05KnowledgeAdapter, nhận được {type(adapter).__name__}."
            )
        self._adapter: P05KnowledgeAdapter = adapter
        # Lưu ý giới hạn: RLock chỉ đồng bộ giữa các reader hợp tác trong cùng 1 tiến trình Python.
        self._lock: threading.RLock = threading.RLock()

    @property
    def adapter(self) -> P05KnowledgeAdapter:
        """Adapter P05 gốc được cầu nối bọc."""
        return self._adapter

    def _capture_catalog_entities(
        self,
        tenant_id: str,
        catalog_sku_ids: Sequence[str],
    ) -> tuple[CatalogEntityMetadata, ...]:
        """Đọc và xác thực toàn bộ SKU trong `catalog_sku_ids` (không âm thầm bỏ qua thiếu/chéo tenant)."""
        if not catalog_sku_ids:
            return ()
        cleaned_skus: list[str] = []
        seen: set[str] = set()
        for raw_sku in catalog_sku_ids:
            if not isinstance(raw_sku, str) or not raw_sku.strip():
                raise ValueError("catalog_sku_ids không được chứa mã SKU rỗng.")
            clean = raw_sku.strip()
            if clean not in seen:
                seen.add(clean)
                cleaned_skus.append(clean)

        entities: list[CatalogEntityMetadata] = []
        for cat_sku in sorted(cleaned_skus):
            resolved_id, sku_name = self._adapter.read_catalog_entity_info(tenant_id, cat_sku)
            entities.append(
                CatalogEntityMetadata(
                    tenant_id=tenant_id,
                    sku_id=resolved_id,
                    sku_name=sku_name,
                )
            )
        return tuple(entities)

    def acquire_coherent_sku_snapshot(
        self,
        tenant_id: str,
        sku_id: str,
        *,
        at_time: Optional[datetime] = None,
        catalog_sku_ids: Sequence[str] = (),
    ) -> CoherentRuntimeEvidenceSnapshot:
        """Chụp ảnh tri thức đồng bộ với double-read drift check tối đa 2 lần thử.

        Args:
            tenant_id: Mã tenant yêu cầu (cô lập R10).
            sku_id: Mã SKU mục tiêu.
            at_time: Mốc thời gian đánh giá hiệu lực (mặc định UTC hiện tại).
            catalog_sku_ids: Danh sách các SKU khác trong danh mục cần kiểm tra hợp lệ và băm.

        Returns:
            CoherentRuntimeEvidenceSnapshot: Ảnh chụp đồng bộ đã ký HMAC nội bộ tiến trình.

        Raises:
            ValueError: Nếu `tenant_id`/`sku_id` rỗng hoặc dữ liệu có dấu hiệu prompt injection.
            KeyError: Nếu thiếu `sku_id` hoặc bất kỳ SKU nào trong `catalog_sku_ids`.
            PermissionError: Nếu `sku_id` hoặc bất kỳ SKU nào trong `catalog_sku_ids` thuộc tenant khác.
            IncoherentEvidenceSnapshotError: Nếu kho bị thay đổi version hoặc nội dung trong khi đọc
                vượt quá `MAX_ACQUISITION_ATTEMPTS = 2`.
        """
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant_id không được rỗng.")
        if not isinstance(sku_id, str) or not sku_id.strip():
            raise ValueError("sku_id không được rỗng.")
        clean_tenant = tenant_id.strip()
        clean_sku = sku_id.strip()
        eval_ts = _ensure_utc_aware(at_time) if at_time is not None else datetime.now(timezone.utc)

        drift_history: list[dict[str, Any]] = []
        with self._lock:
            for attempt in range(1, self.MAX_ACQUISITION_ATTEMPTS + 1):
                vv_before, digest_before = self._adapter.probe_sku_store_state(clean_tenant, clean_sku)
                raw_snap = self._adapter.capture_raw_sku_snapshot(
                    clean_tenant,
                    clean_sku,
                    at_time=eval_ts,
                )
                catalog_entities = self._capture_catalog_entities(clean_tenant, catalog_sku_ids)
                vv_after, digest_after = self._adapter.probe_sku_store_state(clean_tenant, clean_sku)
                catalog_entities_after = self._capture_catalog_entities(clean_tenant, catalog_sku_ids)

                snap_digest = self._adapter.compute_raw_records_digest(
                    fact=raw_snap["fact"],
                    eligibility=raw_snap["eligibility"],
                    chunks=raw_snap["chunks"],
                    claims=raw_snap["claims"],
                )

                versions_coherent = vv_before == raw_snap["version_vector"] == vv_after
                content_coherent = digest_before == snap_digest == digest_after
                catalog_coherent = catalog_entities == catalog_entities_after

                if versions_coherent and content_coherent and catalog_coherent:
                    view: SkuEvidenceView = raw_snap["view"]
                    conflict_input = EvidenceConflictInput.from_p05_records(
                        fact=raw_snap["fact"],
                        eligibility=raw_snap["eligibility"],
                        chunks=raw_snap["chunks"],
                        claims=raw_snap["claims"],
                        target_tenant_id=clean_tenant,
                        target_sku_id=clean_sku,
                    )
                    sv = SnapshotVersions(
                        knowledge_version=view.knowledge_version,
                        ocop_version=view.ocop_version,
                        rights_version=view.rights_version,
                    )
                    view_sha = compute_sku_evidence_view_sha256(view)
                    catalog_fp = compute_catalog_fingerprint(
                        catalog_entities,
                        tenant_id=clean_tenant,
                    )
                    evidence_fp = compute_evidence_fingerprint(
                        conflict_input,
                        catalog_entities=catalog_entities,
                        rule_version=EvidenceConflictDetector.RULE_VERSION,
                    )
                    unsealed = CoherentRuntimeEvidenceSnapshot(
                        tenant_id=clean_tenant,
                        sku_id=clean_sku,
                        view=view,
                        conflict_input=conflict_input,
                        snapshot_versions=sv,
                        catalog_entities=catalog_entities,
                        acquired_at=eval_ts,
                        view_content_sha256=view_sha,
                        evidence_fingerprint=evidence_fp,
                        catalog_fingerprint=catalog_fp,
                        acquisition_attempts=attempt,
                        multi_sku_isolation_note=_DEFAULT_MULTI_SKU_ISOLATION_NOTE,
                        integrity_seal=None,
                    )
                    seal = _compute_snapshot_hmac(unsealed)
                    payload = copy.deepcopy(unsealed.model_dump())
                    payload["integrity_seal"] = seal
                    return CoherentRuntimeEvidenceSnapshot.model_validate(payload)

                drift_history.append(
                    {
                        "attempt": attempt,
                        "vv_before": vv_before,
                        "vv_snap": raw_snap["version_vector"],
                        "vv_after": vv_after,
                        "digest_changed": not content_coherent,
                        "catalog_changed": not catalog_coherent,
                    }
                )

        raise IncoherentEvidenceSnapshotError(
            f"Không thể thu nhận ảnh chụp đồng bộ cho SKU '{clean_sku}' sau "
            f"{self.MAX_ACQUISITION_ATTEMPTS} lần thử do dữ liệu trôi trong lúc đọc.",
            code="SNAPSHOT_INCOHERENT_AFTER_BOUNDED_RETRIES",
            details={
                "tenant_id": clean_tenant,
                "sku_id": clean_sku,
                "max_attempts": self.MAX_ACQUISITION_ATTEMPTS,
                "drift_history": drift_history,
            },
        )

    def acquire_multi_sku_snapshots(
        self,
        tenant_id: str,
        sku_ids: Sequence[str],
        *,
        at_time: Optional[datetime] = None,
        catalog_sku_ids: Sequence[str] = (),
    ) -> dict[str, CoherentRuntimeEvidenceSnapshot]:
        """Thu nhận ảnh chụp đồng bộ cho tập SKU (lưu ý kiểm trôi độc lập theo từng SKU)."""
        if not sku_ids:
            raise ValueError("sku_ids không được rỗng khi gọi acquire_multi_sku_snapshots().")
        cleaned_targets: list[str] = []
        seen: set[str] = set()
        for raw_sku in sku_ids:
            if not isinstance(raw_sku, str) or not raw_sku.strip():
                raise ValueError("sku_ids không được chứa phần tử rỗng.")
            clean = raw_sku.strip()
            if clean not in seen:
                seen.add(clean)
                cleaned_targets.append(clean)

        effective_catalog = tuple(dict.fromkeys((*cleaned_targets, *catalog_sku_ids)))
        eval_ts = _ensure_utc_aware(at_time) if at_time is not None else datetime.now(timezone.utc)

        results: dict[str, CoherentRuntimeEvidenceSnapshot] = {}
        with self._lock:
            for target_sku in cleaned_targets:
                results[target_sku] = self.acquire_coherent_sku_snapshot(
                    tenant_id,
                    target_sku,
                    at_time=eval_ts,
                    catalog_sku_ids=effective_catalog,
                )
        return results


def compute_full_e04_story_plan_sha256(story_plan: StoryPlan) -> str:
    """Tính SHA-256 tất định toàn bộ `StoryPlan` bao gồm `replan_policy` và dấu vết duyệt (`D-T06-02`).

    Args:
        story_plan: Đối tượng `StoryPlan` cần lập mã băm toàn vẹn.

    Returns:
        str: Chuỗi hex SHA-256 (64 ký tự chữ thường).

    Raises:
        TypeError: Nếu `story_plan` không phải `StoryPlan`.
    """
    if not isinstance(story_plan, StoryPlan):
        raise TypeError(
            f"story_plan phải là StoryPlan, nhận được {type(story_plan).__name__}."
        )
    validated = StoryPlan.model_validate(copy.deepcopy(story_plan.model_dump()))
    encoded = json.dumps(
        validated.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


__all__ = [
    "CoherentRuntimeEvidenceSnapshot",
    "IncoherentEvidenceSnapshotError",
    "MAX_ACQUISITION_ATTEMPTS",
    "P05TrustedEvidenceBridge",
    "TrustedRuntimeEvidencePort",
    "compute_full_e04_story_plan_sha256",
    "verify_coherent_snapshot_trust",
]
