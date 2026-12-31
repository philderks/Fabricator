"""Bedrock crossplay: Geyser/Floodgate provisioning, Warden NetherNet + playit RakNet.

This package is deliberately self-contained. It touches upstream code only
through narrow seams (the process registry, server storage, the playit secret
file) so it can be updated or removed without rewriting Fabricator's server
management.
"""
from .logging_setup import configure as _configure_logging

# Import-time side effect, on purpose: the module logger has to be usable from
# whichever entry point imports a bedrock submodule first (routes, the boot
# hooks, or a script). It only adds a handler to this one namespace.
_configure_logging()

del _configure_logging
