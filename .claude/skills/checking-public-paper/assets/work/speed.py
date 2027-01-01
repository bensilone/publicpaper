"""Local bookkeeping that saves requests and time. Used by w.py.

Lease slots: the server allows 5 open leases, so workers wait here for a free one
instead of being refused. Text index: hashes of finished and released item texts,
so a lease call does not re-read every saved item.
"""
import contextlib, datetime, fcntl, glob, hashlib, json, os, time, uuid

CAP = 5
PENDING_SECONDS = 120   # a lease request that never reported back
DEFAULT_TTL = 1800      # used only when the server sends no expires_at


@contextlib.contextmanager
def _locked(D, name):
    with open(os.path.join(D, name), "w") as h:
        fcntl.flock(h, fcntl.LOCK_EX)
        yield


def _slot_dir(D):
    p = os.path.join(D, "open")
    os.makedirs(p, exist_ok=True)
    return p


def _live(path, now):
    """True if this slot file still holds a slot; an expired one is removed."""
    try:
        with open(path) as h:
            until = float(h.read())
    except (OSError, ValueError):
        return False
    if until > now:
        return True
    with contextlib.suppress(OSError):
        os.remove(path)
    return False


def reserve(D, wait):
    """Wait up to `wait` seconds for a free slot. Returns a reservation name, or None if none came free."""
    end = time.time() + wait
    while True:
        with _locked(D, ".slots.lock"):
            d, now = _slot_dir(D), time.time()
            if sum(_live(os.path.join(d, f), now) for f in os.listdir(d)) < CAP:
                name = "pending-" + uuid.uuid4().hex
                with open(os.path.join(d, name), "w") as h:
                    h.write(str(now + PENDING_SECONDS))
                return name
        if time.time() >= end:
            return None
        time.sleep(0.5)


def opened(D, lease_id, expires_at=None):
    try:
        until = datetime.datetime.fromisoformat(str(expires_at).replace("Z", "+00:00")).timestamp()
    except ValueError:
        until = time.time() + DEFAULT_TTL
    with open(os.path.join(_slot_dir(D), str(lease_id)), "w") as h:
        h.write(str(until))


def closed(D, name):
    """Free the slot of a lease id or a reservation token."""
    if name:
        with contextlib.suppress(OSError):
            os.remove(os.path.join(_slot_dir(D), str(name)))


def _hash(text):
    return hashlib.sha1(text.encode()).hexdigest()


def _lease_text(D, lease_id):
    try:
        with open(f"{D}/items/{lease_id}.lease.json") as h:
            return json.load(h)["item"]["text"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _build(D):
    """One-off index of what is already on disk."""
    rows = []
    for f in glob.glob(f"{D}/items/*.submit.json"):
        t = _lease_text(D, os.path.basename(f)[: -len(".submit.json")])
        if t is not None:
            rows.append(("done", _hash(t)))
    with contextlib.suppress(FileNotFoundError), open(f"{D}/log.jsonl") as h:
        for line in h:
            r = json.loads(line)
            if r["type"] == "release" and r["label"] == "cannot_process":
                t = _lease_text(D, r["lease_id"])
                if t is not None:
                    rows.append(("released", _hash(t)))
    tmp = f"{D}/textidx.tmp"
    with open(tmp, "w") as h:
        h.writelines(f"{k} {v}\n" for k, v in rows)
    os.replace(tmp, f"{D}/textidx")


def _ensure(D):
    if not os.path.exists(f"{D}/textidx"):
        _build(D)


def remember(D, kind, lease_id):
    """Add a finished ("done") or released ("released") item to the index."""
    t = _lease_text(D, lease_id)
    if t is None:
        return
    with _locked(D, ".textidx.lock"):
        _ensure(D)
        with open(f"{D}/textidx", "a") as h:
            h.write(f"{kind} {_hash(t)}\n")


def known(D, text):
    """(already finished, previously released) for this exact item text."""
    with _locked(D, ".textidx.lock"):
        _ensure(D)
        with open(f"{D}/textidx") as h:
            rows = set(h.read().splitlines())
    v = _hash(text)
    return f"done {v}" in rows, f"released {v}" in rows


def times_released(D, text):
    """How often this exact item text was released as uncheckable."""
    with _locked(D, ".textidx.lock"):
        _ensure(D)
        with open(f"{D}/textidx") as h:
            return h.read().splitlines().count(f"released {_hash(text)}")
