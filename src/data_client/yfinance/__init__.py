"""Yahoo Finance data source backed by the yfinance library (free, no API key)."""

# DALTON-HOOK(yfinance-cache): one sqlite cache folder per worker process, so
# concurrent workers never contend for yfinance's shared cache databases.
# Sandboxes mirror data_client without src.dalton; skip host cache setup there.
try:
    from src.dalton.yfinance_cache import configure_process_cache as _configure_cache
except ModuleNotFoundError:
    _configure_cache = None

if _configure_cache is not None:
    _configure_cache()
