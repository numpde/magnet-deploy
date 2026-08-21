"""Test what the provider does when work on one selected Job cannot continue.

In production, ``run_one`` reads the Job input, asks the API to start an
Attempt, runs the analysis, and reports the result. These tests begin after
that work has produced a result that the surrounding provider process must
interpret. They replace ``run_one`` with a scripted result and check whether
the provider may inspect another Job, must hold the analysis lane because API
state is unresolved, or must exit. An analysis lane is the provider worker for
one analysis kind. Reconciliation means establishing what the API recorded
before that lane resumes normal Job processing.

The returned ``EXIT_FAILURE`` value is not an API Attempt result and does not
mean the test failed. It tells the surrounding lane service to end this lane
operation unsuccessfully.

The suite therefore tests the provider's decision at this boundary. It does
not recreate the API exchange or analysis that produced the scripted result.
"""
