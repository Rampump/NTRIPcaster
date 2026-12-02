#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""upload_only 下的连接归属：按客户端**自报**用户名记账。

背景：`auth_mode = upload_only` 时下载侧不校验账号，原来的实现把所有订阅都
记在占位用户名（默认 `anonymous`）下。后果是管理页**永远**显示所有账号离线，
而首页"在线用户"显示 1 —— 两个面板说的不是一件事，用户会认为状态判定错了。

现在：客户端带 `Authorization` 就把里面的用户名作为连接归属（**不校验密码**，
不做 PBKDF2、不查库，这是热路径）；没带凭据仍回落到占位用户名。

覆盖：
1. `declared_username` 的解析与白名单（含注入/超长/乱码）
2. `resolve_download_auth` 三种模式分支
3. 热路径不许调 `verify_user`（性能红线，用替身断言）
4. `upload_only` 下单用户单挂载点上限不再生效（否则同名设备互踢）
"""

import os
import re
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix='ntrip_anon_')
os.environ.setdefault('DATABASE_PATH', os.path.join(_TMP, 'test.db'))
os.environ.setdefault('LOG_DIR', os.path.join(_TMP, 'logs'))
os.makedirs(os.environ['LOG_DIR'], exist_ok=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import base64  # noqa: E402

from src import config      # noqa: E402
from src import forwarder   # noqa: E402
from src import ntrip       # noqa: E402
from src import ntrip_auth  # noqa: E402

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


section('1. declared_username 解析')

check('正常 Basic 头解析出用户名',
      ntrip.declared_username(basic('joverking')) == 'joverking')
check('用户名里的点/下划线/横线/@ 保留',
      ntrip.declared_username(basic('rk_01.a-b@site')) == 'rk_01.a-b@site')
check('没有 Authorization → 空串',
      ntrip.declared_username('') == '' and ntrip.declared_username(None) == '')
check('不是 Basic 方案 → 空串（Digest/Bearer 一律不猜）',
      ntrip.declared_username('Digest username="x"') == '')
check('base64 非法 → 空串（不抛异常）',
      ntrip.declared_username('Basic @@@not-base64@@@') == '')
check('缺少冒号（不是 user:pass）→ 空串',
      ntrip.declared_username('Basic ' + base64.b64encode(b'justname').decode()) == '')
check('空用户名 → 空串（回落到占位名）',
      ntrip.declared_username(basic('')) == '')
check('超长用户名被拒（>50）',
      ntrip.declared_username(basic('a' * 51)) == '')
check('控制字符/分隔符被白名单挡住（不进日志与表格）',
      ntrip.declared_username(basic('bad;name')) == ''
      and ntrip.declared_username(basic('bad name')) == ''
      and ntrip.declared_username(basic('bad\x00name')) == '')
check('首尾空格被裁掉', ntrip.declared_username(basic('  bob  ')) == 'bob')
check('中文/emoji/斜杠/百分号等非白名单字符 → 空串（回落匿名）',
      ntrip.declared_username(basic('张三')) == ''
      and ntrip.declared_username(basic('😀')) == ''
      and ntrip.declared_username(basic('user/name')) == ''
      and ntrip.declared_username(basic('user%20name')) == '')

section('2. resolve_download_auth 分支')

config.AUTH_MODE = 'upload_only'
need, user, reason = ntrip.resolve_download_auth('M1', basic('bob'), '10.0.0.1')
check('upload_only + 带凭据 → 不校验但记自报名',
      need is False and user == 'bob' and reason == 'upload_only_declared',
      f'{need} {user} {reason}')

need, user, reason = ntrip.resolve_download_auth('M1', '', '10.0.0.1')
check('upload_only + 无凭据 → 占位用户名',
      need is False and user == config.ANONYMOUS_DOWNLOAD_USERNAME, str(user))

need, user, reason = ntrip.resolve_download_auth('M1', basic('张三'), '10.0.0.1')
check('upload_only + 非白名单自报名 → 占位用户名（显示匿名）',
      need is False and user == config.ANONYMOUS_DOWNLOAD_USERNAME
      and reason == 'upload_only', f'{need} {user} {reason}')

config.AUTH_MODE = 'full'
need, user, reason = ntrip.resolve_download_auth('M1', basic('bob'), '10.0.0.1')
check('full 模式行为不变（必须校验，用户名由校验结果决定）',
      need is True and user is None and reason == 'full', f'{need} {user} {reason}')

section('3. 热路径不许做密码校验 / 查库')

config.AUTH_MODE = 'upload_only'


def _boom(*a, **kw):
    raise AssertionError('upload_only 下不允许调用 verify_user（会拖垮建连）')


_orig_verify = ntrip_auth.verify_user
ntrip_auth.verify_user = _boom
try:
    for name in ('bob', 'alice', 'x' * 10):
        ntrip.resolve_download_auth('M1', basic(name), '10.0.0.2')
    ok = True
    err = ''
except AssertionError as exc:
    ok = False
    err = str(exc)
finally:
    ntrip_auth.verify_user = _orig_verify
check('带凭据的连接一次 verify_user 都没调', ok, err)

section('4. 单用户单挂载点上限：upload_only 下一律不限')

config.AUTH_MODE = 'upload_only'
config.MAX_USERS_PER_MOUNT = 3000
check('upload_only + 占位用户名 → 0（老行为保留）',
      forwarder.SimpleDataForwarder._per_user_mount_limit('anonymous') == 0)
check('upload_only + 自报用户名 → 也是 0（否则同名设备第 3001 台被踢）',
      forwarder.SimpleDataForwarder._per_user_mount_limit('bob') == 0)

config.AUTH_MODE = 'full'
check('full 模式仍然按配置限制（保护真实账号多开）',
      forwarder.SimpleDataForwarder._per_user_mount_limit('bob') == 3000)

config.AUTH_MODE = _ORIG_MODE

print()
print('=' * 60)
print(f'通过 {PASSED} 项，失败 {FAILED} 项')
print('=' * 60)
sys.exit(0 if FAILED == 0 else 1)
