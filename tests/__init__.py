"""Test package bootstrap: isolate all live ~/.wolfepack and ~/.claude state."""

from ._isolation import install_test_sandbox

install_test_sandbox()
