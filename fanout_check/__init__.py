"""Catch double-counted totals in SQL joins by measuring the real rows."""

from fanout_check.checker import MAX_ROWS, Total, Unsupported, check

__all__ = ["MAX_ROWS", "Total", "Unsupported", "check"]
