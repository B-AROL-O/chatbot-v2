"""Optional OpenTelemetry export of metrics and logs (issue #22).

Nothing in this package may import an OpenTelemetry SDK module at import time:
with ``OTEL_METRICS_ENABLED`` and ``OTEL_LOGS_ENABLED`` both off, the backend must
not load the SDK at all (the same rule as ``eval/tracing.py``). ``names`` is pure
data and is safe to import anywhere.
"""
