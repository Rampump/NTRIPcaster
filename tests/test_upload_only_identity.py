#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""upload_only / full 两种认证口径 + 源站上传的强制校验底线。

口径（用户确认，2026-12-02）：
1. `auth_mode=full`      → 下载必须校验密码，在线列表显示**校验通过的真实账号**；
2. `auth_mode=upload_only` → 下载不校验密码，所有连接**一律记为匿名占位名**
   （不论客户端带没带 Authorization、带的是正确/错误/乱码用户名）。
   既然下载侧不校验，自报的用户名就是可伪造的，显示出来只会让人误以为
   "已经登录"。管理页看到 anonymous 表示"这条连接走了免验证下载"。
3. **源站上传永远强制校验**，不受 `auth_mode` 影响（安全底线）。

性能红线：upload_only 的下载热路径不许做 PBKDF2 / 查库 / 解析自报用户名。
"""

import base64
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix='ntrip_anon_')
os.environ.setdefault('DATABASE_PATH', os.path.join(_TMP, 'test.db'))
os.environ.setdefault('LOG_DIR', os.path.join(_TMP, 'logs'))
os.makedirs(os.environ['LOG_DIR'], exist_ok=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import config      # noqa: E402
from src import forwarder   # noqa: E402
from src import ntrip       # noqa: E402
from src import ntrip_auth  # noqa: E402
from src import ntrip_registrar  # noqa: E402

PASSED = 0
FAILED = 0
_ORIG_MODE = getattr(config, 'AUTH_MODE', 'full')


def check(name, cond, detail=''):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f'  OK   {name}')
    else:
        FAILED += 1
        print(f'  FAIL {name}  {detail}')


def section(title):
    print()
    print('=' * 60)
    print(title)
    print('=' * 60)


def basic(user, password='whatever'):
    raw = f'{user}:{password}'.encode('utf-8')
    return 'Basic ' + base64.b64encode(raw).decode('ascii')


def main():
    section('1. resolve_download_auth：full 与 upload_only 两种口径')

    config.AUTH_MODE = 'full'
    need, user, reason = ntrip.resolve_download_auth('M1', basic('bob'), '10.0.0.1')
    check('full 模式必须校验，用户名由校验结果决定',
          need is True and user is None and reason == 'full', f'{need} {user} {reason}')

    config.AUTH_MODE = 'upload_only'
    anon = config.ANONYMOUS_DOWNLOAD_USERNAME
    for label, header in (
            ('无 Authorization', ''),
            ('合法 Basic', basic('bob')),
            ('错误口令的 Basic', basic('bob', 'wrongpass')),
            ('中文用户名', basic('张三')),
            ('emoji 用户名', basic('😀')),
            ('非法 base64', 'Basic @@@not-base64@@@'),
            ('非 Basic 方案', 'Digest username="bob"'),
            ('任意字符串', 'this-is-not-an-auth-header')):
        need, user, reason = ntrip.resolve_download_auth('M1', header, '10.0.0.1')
        check(f'upload_only + {label} → 放行且记匿名',
              need is False and user == anon and reason == 'upload_only',
              f'{need} {user} {reason}')

    section('2. 热路径不做密码校验 / 不解析自报用户名')


    def _boom(*a, **kw):
        raise AssertionError('upload_only 下载路径不允许调用 verify_user')


    _orig_verify = ntrip_auth.verify_user
    ntrip_auth.verify_user = _boom
    try:
        for name in ('bob', 'alice', 'x' * 10, '张三'):
            ntrip.resolve_download_auth('M1', basic(name), '10.0.0.2')
        ok, err = True, ''
    except AssertionError as exc:
        ok, err = False, str(exc)
    finally:
        ntrip_auth.verify_user = _orig_verify
    check('一条 verify_user 都没调（12k 建连性能红线）', ok, err)
    check('不暴露 declared_username 自报解析入口',
          not hasattr(ntrip, 'declared_username'))

    section('3. upload_only 单用户单挂载点上限不误踢')

    config.AUTH_MODE = 'upload_only'
    config.MAX_USERS_PER_MOUNT = 3000
    check('匿名占位名 → 0（不限）',
          forwarder.SimpleDataForwarder._per_user_mount_limit(anon) == 0)
    config.AUTH_MODE = 'full'
    check('full 模式仍按配置限制（保护真实账号多开）',
          forwarder.SimpleDataForwarder._per_user_mount_limit('bob') == 3000)

    section('4. 源站上传永远强制校验（不受 auth_mode 影响）')

    config.AUTH_MODE = 'upload_only'
    seen = []


    def _fake_verify(db, protocol_type, mount, auth_header, **kwargs):
        seen.append((protocol_type, mount, auth_header, kwargs.get('request_type')))
        return ntrip_auth.AuthResult(False, 'mocked auth failure')


    class _FakeMgr:
        def cleanup_zombie_connections(self):
            pass

        def force_refresh_connections(self):
            pass

        def is_mount_online(self, mount):
            return False


    _orig_src_verify = ntrip_registrar.ntrip_auth.verify_user
    _orig_get_mgr = ntrip_registrar.connection.get_connection_manager
    ntrip_registrar.ntrip_auth.verify_user = _fake_verify
    ntrip_registrar.connection.get_connection_manager = lambda: _FakeMgr()
    try:
        src = ntrip_registrar.SourceRegistrar(object())
        decision = src.register('/RTKGL', '10.0.0.9', auth_header=basic('bob'))
    finally:
        ntrip_registrar.ntrip_auth.verify_user = _orig_src_verify
        ntrip_registrar.connection.get_connection_manager = _orig_get_mgr

    check('upload_only 下源站仍调用 verify_user', len(seen) == 1, str(seen))
    check('源站以 request_type=upload 校验',
          bool(seen) and seen[0][3] == 'upload', str(seen))
    check('源站认证失败 → 401 挑战，不放行',
          decision.ok is False and decision.reason == 'auth_failed',
          f'{decision.ok} {decision.reason}')

    config.AUTH_MODE = _ORIG_MODE

    print()
    print('=' * 60)
    print(f'通过 {PASSED} 项，失败 {FAILED} 项')
    print('=' * 60)
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
