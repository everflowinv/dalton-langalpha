"""Shared minimum length for a secret value to be redacted.

Its own module so callers that only need the threshold (the managed-token
list the harness reads while it loads) need not import ``src.server.utils``,
whose package import pulls in FastAPI and the database pool.
"""

MIN_REDACT_SECRET_LEN = 8
