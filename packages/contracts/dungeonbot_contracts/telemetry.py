"""Non-content operational counters; optional on systems without getrusage."""
import sys


def process_metrics():
    try:
        import resource
    except ImportError:
        return {"process_cpu_seconds": None, "process_peak_rss_bytes": None}
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return {"process_cpu_seconds": usage.ru_utime + usage.ru_stime,
            "process_peak_rss_bytes": usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024)}
