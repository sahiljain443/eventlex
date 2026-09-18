"""Source adapters: the contract (``BaseAdapter``/``Asset``) and the registry."""

from eventlex.sources.base import (  # noqa: F401
    CENSUS_WINDOW_H,
    SAMPLE_WINDOW_H,
    STRATIFIED_BUCKETS,
    Asset,
    BaseAdapter,
    NotSupported,
    SourceConfigError,
    adapter_for,
    configure_from_env,
    get_adapter,
    register_adapter,
    registered,
    sample_method_label,
    unregister_all,
)
