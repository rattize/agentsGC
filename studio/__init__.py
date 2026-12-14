"""Creation Studio control plane.

The public HTTP contract lives in ``contracts/openapi.yaml`` and
``contracts/schemas/types.json``.  The frozen internal worker boundary lives in
``contracts/interfaces/`` and is mirrored by :mod:`studio.contracts`.
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
