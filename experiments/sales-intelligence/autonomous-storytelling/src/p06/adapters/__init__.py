"""Gói cổng giao tiếp và bộ chuyển đổi (`p06.adapters`) giữa P06 với P05 và P04.

1. File này giải quyết vấn đề gì?
   Cung cấp điểm nhập thống nhất cho các cổng trừu tượng (`interfaces.py`) và bộ chuyển đổi
   chỉ-đọc sang Cổng phát ngôn P05 (`P05KnowledgeAdapter`), giữ ranh giới sạch giữa logic
   nghiệp vụ P06 và các hệ thống phụ thuộc ngoài.
2. Trách nhiệm chính của module là gì?
   Tái xuất các DTO, Enum, Port trừu tượng và `P05KnowledgeAdapter` qua `__all__`.
3. Module này liên kết với các thành phần nào?
   Nhập từ `interfaces.py` và `p05_knowledge_adapter.py`; sử dụng bởi `guardrails/`,
   `simulation/`, `agent/nodes/`, và bộ kiểm thử hợp đồng `tests/contract/`.
4. Input và output chính là gì?
   Không xử lý dữ liệu runtime; xuất khẩu các hợp đồng và adapter công khai của gói `p06.adapters`.
5. Có những constraints hoặc invariants quan trọng nào?
   Các mock phục vụ PoC được tách riêng trong gói con `p06.adapters.mocks`, không trộn lẫn
   với cổng trừu tượng hay adapter production.
"""

from __future__ import annotations

import importlib
from typing import Any, Final

from p06.adapters.interfaces import (
    AckApplyStatus,
    CandidateVerificationResult,
    KnowledgeVerifierPort,
    PlaybackAckBusPort,
    PlaybackAckResult,
    PlaybackApplyResult,
    SkuEvidenceView,
)
from p06.adapters.p05_knowledge_adapter import P05KnowledgeAdapter

# Nạp lười (PEP 562) các thực thể của cầu nối tri thức nhằm ngăn vòng phụ thuộc import khi
# `guardrails/evidence_conflict_detector.py` nhập `SkuEvidenceView` từ `p06.adapters.interfaces`.
_BRIDGE_EXPORTS: Final[frozenset[str]] = frozenset(
    {
        "CoherentRuntimeEvidenceSnapshot",
        "IncoherentEvidenceSnapshotError",
        "MAX_ACQUISITION_ATTEMPTS",
        "P05TrustedEvidenceBridge",
        "TrustedRuntimeEvidencePort",
        "verify_coherent_snapshot_trust",
    }
)


def __getattr__(name: str) -> Any:
    """Nạp lười các biểu tượng từ `trusted_evidence_bridge` khi được truy cập từ gốc gói `p06.adapters`."""
    if name in _BRIDGE_EXPORTS:
        bridge_mod = importlib.import_module("p06.adapters.trusted_evidence_bridge")
        value = getattr(bridge_mod, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Liệt kê đầy đủ các biểu tượng công khai của `p06.adapters` kể cả biểu tượng nạp lười."""
    return sorted(set(globals()) | set(__all__))


__all__ = [
    "AckApplyStatus",
    "CandidateVerificationResult",
    "CoherentRuntimeEvidenceSnapshot",
    "IncoherentEvidenceSnapshotError",
    "KnowledgeVerifierPort",
    "MAX_ACQUISITION_ATTEMPTS",
    "P05KnowledgeAdapter",
    "P05TrustedEvidenceBridge",
    "PlaybackAckBusPort",
    "PlaybackAckResult",
    "PlaybackApplyResult",
    "SkuEvidenceView",
    "TrustedRuntimeEvidencePort",
    "verify_coherent_snapshot_trust",
]
