from adapters.quark.base import (
    AccountInfo,
    PersonalFile,
    PlaybackURL,
    QuarkTransferAdapter,
    ShareFile,
    Source,
    StorageInfo,
    TransferResult,
    TransferStatus,
)
from adapters.quark.factory import get_quark_adapter
from adapters.quark.mock import MockQuarkAdapter
from adapters.quark.real import RealQuarkAdapter

__all__ = [
    "AccountInfo",
    "PersonalFile",
    "PlaybackURL",
    "QuarkTransferAdapter",
    "ShareFile",
    "Source",
    "StorageInfo",
    "TransferResult",
    "TransferStatus",
    "MockQuarkAdapter",
    "RealQuarkAdapter",
    "get_quark_adapter",
]
