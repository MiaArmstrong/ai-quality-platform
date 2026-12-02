"""Shared fixtures for the three-tier evaluation tests.

The campaign preflight refuses unless the optional tiktoken estimator can be
imported.  CI installs only requirements-dev.txt, so tests must not depend on
whether tiktoken happens to be installed: they set availability explicitly.
"""

from unittest.mock import patch

TARGET = "tools.three_tier_evaluation.input_estimator_available"


def estimator_patch(available: bool = True):
    return patch(TARGET, return_value=available)
