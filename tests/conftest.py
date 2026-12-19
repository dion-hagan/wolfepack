"""Pytest bootstrap: activate the shared test state sandbox before collection."""

from tests._isolation import install_test_sandbox

install_test_sandbox()
