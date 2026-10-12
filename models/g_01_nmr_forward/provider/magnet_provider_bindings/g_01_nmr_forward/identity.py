"""Identify the G01 binding without claiming a public AnalysisKind.

The checkpoint/deployment proof owns this fixture key. The API catalog owner
must authorize a real forward kind before a public product can select G01;
see notes/029_g01_deployment_preparation_20261011.txt, Open integration decisions.
"""

IMPLEMENTATION_REF = "g01"
ANALYSIS_KIND_REF = "g01_local_runtime_fixture"
