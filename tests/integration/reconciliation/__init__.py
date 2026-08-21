"""Test durable contradictions that require API-state reconciliation.

In production, ``run_one`` reads the Job input, asks the API to start an
Attempt, runs the analysis, and reports the result. These tests begin after
terminal delivery or Attempt observation has produced evidence that conflicts
with the provider's durable command or freshly admitted Attempt. They replace
``run_one`` with that reconciliation evidence and check the resulting hold or
shutdown decision. An analysis lane is the provider worker for one analysis
kind. Reconciliation means establishing which durable fact the API accepted
before that worker resumes normal Job processing.

The returned ``EXIT_FAILURE`` value is not an API Attempt result and does not
mean the test failed. It tells the surrounding lane service to end this lane
operation unsuccessfully.

The suite therefore tests the provider's decision at this boundary. It does
not recreate the API exchange or analysis that produced the scripted result.
"""
