"""M4 evaluation dataset, validation and allocation (ADR 0013, M4.2).

Runner-side modules (``dataset``, ``fixtures``, ``fixture_hash``, ``grouping``,
``allocate``) never read labels. Labels load only through ``labels``, which the
validator and the oracle may import; an import test enforces the boundary.
"""
