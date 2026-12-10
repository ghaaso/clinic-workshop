"""Importing this package registers every S09 metric (``clinic.reporting.registry``)."""

from clinic.reporting.metrics import money, purchasing, review, stock

__all__ = ["money", "purchasing", "review", "stock"]
