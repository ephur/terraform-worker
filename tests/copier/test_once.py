import threading
import time

import pytest

from tfworker.copier.once import KeyedOnce


class TestKeyedOnce:
    def test_remembers_result_per_key(self):
        once = KeyedOnce()
        calls = []

        def make(value):
            def func():
                calls.append(value)
                return value

            return func

        assert once.get("a", make(1)) == 1
        assert once.get("a", make(2)) == 1
        assert once.get("b", make(3)) == 3
        assert calls == [1, 3]

        once.clear()
        assert once.get("a", make(4)) == 4

    def test_exception_is_not_remembered(self):
        once = KeyedOnce()

        def fail():
            raise ValueError("boom")

        with pytest.raises(ValueError):
            once.get("a", fail)
        assert once.get("a", lambda: "ok") == "ok"

    def test_concurrent_callers_share_one_call(self):
        once = KeyedOnce()
        calls = []

        def slow():
            calls.append(1)
            time.sleep(0.05)
            return "done"

        results = []
        started = threading.Barrier(8)

        def caller():
            started.wait()
            results.append(once.get("k", slow))

        threads = [threading.Thread(target=caller) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert calls == [1]
        assert results == ["done"] * 8
