import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import healthcheck


def test_disabled_web_is_healthy():
    checker = healthcheck.HealthChecker(web_enabled=False)
    ok, message = checker.check_web_service()

    assert ok
    assert '已关闭' in message
