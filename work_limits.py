from contextlib import contextmanager


ACTIVE_LIMIT = 3
_active_chats: set[int] = set()


@contextmanager
def reserve(chat_id: int, *, network: bool = True):
    """Reserve a chat and a slot in the single polling process without queuing requests."""
    if chat_id in _active_chats or (network and len(_active_chats) >= ACTIVE_LIMIT):
        yield False
        return
    _active_chats.add(chat_id)
    try:
        yield True
    finally:
        _active_chats.remove(chat_id)
