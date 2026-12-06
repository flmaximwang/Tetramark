"""The repository-preset test package.

``._catalogue`` is the single source of truth for versions, kind sets, bundle
compositions and rule ids; the ``test_*`` modules cover the invariants, the
loader/vendoring contract, and each bundle's own behaviour.

Import caveat: the checkout keeps a ``presets/`` data directory at the repo
root, so inside this package always use relative imports
(``from ._catalogue import ...``).
"""
