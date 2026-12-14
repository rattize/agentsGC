"""Frozen internal contracts shared with Runtime and Backends.

These modules mirror ``contracts/interfaces/runtime.pyi`` and
``contracts/interfaces/adapter.pyi``.  The declared symbols and signatures are
part of the internal contract and must not diverge; ``tests/core/test_contract_parity.py``
enforces the equality.
"""

from studio.contracts import adapter, runtime

__all__ = ["adapter", "runtime"]
