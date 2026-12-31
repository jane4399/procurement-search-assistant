"""Shared optimistic-concurrency errors for independently versioned resources."""
from fastapi import HTTPException


def require_expected_version(expected_version: int | None) -> int:
    if expected_version is None:
        raise HTTPException(428, detail={
            "code": "precondition_required",
            "message": "expectedVersion is required. Reload the current record before saving.",
        })
    return expected_version


def version_conflict(current: dict) -> HTTPException:
    return HTTPException(409, detail={
        "code": "version_conflict",
        "message": "This record changed after you loaded it. Review the latest version before saving again.",
        "current": current,
    })
