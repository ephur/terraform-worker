import threading
from typing import Any, Callable, Dict, Hashable


class KeyedOnce:
    """
    Run a function at most once per key and remember its result.

    Callers for the same key wait on a lock for that key, so concurrent
    callers share one call while different keys run in parallel. A call that
    raises is not remembered, the next caller for the key runs it again.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: Dict[Hashable, threading.Lock] = {}
        self._results: Dict[Hashable, Any] = {}

    def get(self, key: Hashable, func: Callable[[], Any]) -> Any:
        """Return the remembered result for key, calling func if there is none"""
        with self._guard:
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            with self._guard:
                if key in self._results:
                    return self._results[key]
            result = func()
            with self._guard:
                self._results[key] = result
            return result

    def clear(self) -> None:
        """Forget every remembered result"""
        with self._guard:
            self._results.clear()
