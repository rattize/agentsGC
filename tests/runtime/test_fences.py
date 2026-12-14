"""Fence state machine: cancellation intent, idempotence and isolation."""

from __future__ import annotations

from studio.runtime.fences import FenceRegistry


def test_cancel_before_execute_is_remembered() -> None:
    registry = FenceRegistry()

    assert registry.request_cancel("fence-a") is True
    assert registry.cancelled("fence-a") is True

    fence = registry.get_or_create("fence-a", job_id="job-1", reuse_key="k")
    assert fence.cancel_requested is True
    assert fence.cancel_event.is_set()


def test_cancel_is_idempotent() -> None:
    registry = FenceRegistry()
    fence = registry.get_or_create("fence-a")

    assert registry.request_cancel("fence-a") is True
    assert registry.request_cancel("fence-a") is False
    assert fence.cancel_event.is_set()


def test_cancel_never_touches_another_fence() -> None:
    registry = FenceRegistry()
    first = registry.get_or_create("fence-a")
    second = registry.get_or_create("fence-b")

    registry.request_cancel("fence-a")

    assert first.cancel_requested is True
    assert second.cancel_requested is False
    assert second.cancel_event.is_set() is False
    assert registry.cancelled("fence-b") is False


def test_each_fence_has_its_own_lock() -> None:
    registry = FenceRegistry()
    first = registry.get_or_create("fence-a")
    second = registry.get_or_create("fence-b")

    assert first.lock is not second.lock
    assert registry.get_or_create("fence-a").lock is first.lock


def test_intent_history_is_bounded() -> None:
    registry = FenceRegistry(history=4)
    for index in range(10):
        registry.request_cancel(f"fence-{index}")

    assert registry.cancelled("fence-9") is True
    assert registry.cancelled("fence-0") is False


def test_terminal_fences_are_pruned() -> None:
    registry = FenceRegistry()
    registry.get_or_create("fence-a")
    registry.finish("fence-a", "FINISHED")
    registry.get_or_create("fence-b")

    registry.prune(keep=0)

    assert registry.get("fence-a") is None
    assert registry.get("fence-b") is not None
