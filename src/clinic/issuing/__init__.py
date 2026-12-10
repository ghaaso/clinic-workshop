"""Issues of actual stock and the bill reference registry (S04).

Issue drafts post through the S02 kernel and stock ledger only; bill-book entries are
references with no stock or money effect; issues without a bill wait in the pending-reference
queue with one of four fixed reasons. Nothing here writes finance or patient details.
"""
