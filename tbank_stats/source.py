import os

from .store import DEFAULT_DB, import_inbox, snapshot
from .zenmoney import TOKEN_FILE, Snapshot, fetch_snapshot


def token_available() -> bool:
    return bool(os.environ.get('ZENMONEY_TOKEN', '').strip()) or TOKEN_FILE.is_file()


async def load_snapshot(start, end) -> Snapshot:
    mode = os.environ.get('TBANK_SOURCE', 'auto').strip().lower()
    if mode == 'files' or (mode == 'auto' and not token_available()):
        import_inbox(DEFAULT_DB)
        return snapshot(DEFAULT_DB, start, end)
    return await fetch_snapshot(start, end)
