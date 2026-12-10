"""Restricted pay information (S08).

Minimal staff records, pay periods, pay accruals with approved manual components, their
correction versions, and pay payments through S07's ``cash.pay_out``. Every posting runs through
the S02 kernel; every read needs ``payroll.read``. Q-09 is open: periods, components and amounts
are PROPOSED defaults on synthetic data, never clinic facts. See
docs/application/s08-decision-record.md.
"""
