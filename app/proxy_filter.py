"""Traffic accounting helpers (dependency-free so they can be unit tested)."""


def is_proxied(chain):
    """Whether a mihomo connection actually left through a proxy node.

    `chain` is the " > "-joined chain string from mihomo's /connections, with
    the real exit first, e.g. "DIRECT", "DIRECT > 自动选择" or
    "HK 01 > 自动选择". A DIRECT first hop means the traffic never used a
    remote proxy node. Empty or missing chains count as not proxied.
    """
    first = (chain or "").split(">", 1)[0].strip()
    if not first:
        return False
    return first.upper() != "DIRECT"


def should_record(chain, record_direct=False):
    """Whether this connection's traffic should be written to `samples`.

    Direct traffic is skipped by default; `RECORD_DIRECT=1` keeps it for
    troubleshooting.
    """
    return bool(record_direct) or is_proxied(chain)
