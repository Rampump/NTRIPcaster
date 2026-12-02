#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载认证模式（auth_mode）与单 IP 限流回归测试

对应实施计划 W0.2 / 设计文档 §7.6.1：
  1.1 full        → 下载仍必须校验用户名密码
  1.2 upload_only → 下载跳过密码校验，用占位用户名记账
  1.3 upload_only → 按用户限流失效（limit=0），改由 ip_limit 保护
  1.4 IP 计数随占位/移除正确加减，不漂移
  1.5 源站上传不受 auth_mode 影响（仍走 verify_user，本文件只校验判定函数不被误用）

运行：python tests/test_auth_mode.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import config  # noqa: E402
from src import ntrip  # noqa: E402
from src.connection import ConnectionManager  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=''):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  OK   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def with_auth_mode(mode, fn):
    """临时切换 config.AUTH_MODE，执行后恢复"""
    old = config.AUTH_MODE
    try:
        config.AUTH_MODE = mode
        return fn()
    finally:
        config.AUTH_MODE = old


def test_resolve_download_auth():
    print("\n[1] resolve_download_auth 判定")

    def full_case():
        need, user, reason = ntrip.resolve_download_auth('/M1', 'Basic xxx', '10.0.0.1')
        check('full 模式必须校验', need is True and user is None and reason == 'full',
              f'got {(need, user, reason)}')

    def anon_case():
        need, user, reason = ntrip.resolve_download_auth('/M1', '', '10.0.0.1')
        check('upload_only 跳过校验', need is False and reason == 'upload_only',
              f'got {(need, user, reason)}')
        check('upload_only 返回占位用户名',
              user == config.ANONYMOUS_DOWNLOAD_USERNAME, f'got {user}')
        # 带了错误 Authorization 也必须放行（这是"关闭验证"的本意），
        # 但用户名按客户端自报记账（不校验密码），管理页才能看到在线状态
        need2, user2, reason2 = ntrip.resolve_download_auth(
            '/M1', 'Basic Zm9vOmJhcg==', '10.0.0.1')
        check('upload_only 带错误 Authorization 仍放行且记自报名',
              need2 is False and user2 == 'foo' and reason2 == 'upload_only_declared',
              f'got {(need2, user2, reason2)}')

    with_auth_mode('full', full_case)
    with_auth_mode('upload_only', anon_case)


def test_reserve_policy():
    print("\n[2] download_reserve_policy 限流策略")

    def full_case():
        u, ip, tag = ntrip.download_reserve_policy()
        check('full: 按用户限流', u == config.MAX_CONNECTIONS_PER_USER and ip == 0 and tag == 'full',
              f'got {(u, ip, tag)}')

    def anon_case():
        u, ip, tag = ntrip.download_reserve_policy()
        check('upload_only: 用户限流关闭', u == 0 and tag == 'upload_only', f'got {(u, ip, tag)}')
        check('upload_only: IP 限制取配置',
              ip == (config.MAX_CONNECTIONS_PER_IP or 0), f'got {ip}')

    with_auth_mode('full', full_case)
    with_auth_mode('upload_only', anon_case)


def test_ip_limit():
    print("\n[3] try_reserve_slot 单 IP 限流")
    mgr = ConnectionManager()

    ok1, _, c1 = mgr.try_reserve_slot('anonymous', 'M1', '1.1.1.1', limit=0, ip_limit=2)
    ok2, _, c2 = mgr.try_reserve_slot('anonymous', 'M1', '1.1.1.1', limit=0, ip_limit=2)
    ok3, err3, _ = mgr.try_reserve_slot('anonymous', 'M1', '1.1.1.1', limit=0, ip_limit=2)
    check('同 IP 前两条放行', ok1 and ok2, f'{(ok1, ok2)}')
    check('同 IP 第三条被拒', ok3 is False and 'IP connection limit' in (err3 or ''), f'{err3}')
    check('IP 计数为 2', mgr.ip_connection_count.get('1.1.1.1') == 2,
          f'{dict(mgr.ip_connection_count)}')

    ok4, _, c4 = mgr.try_reserve_slot('anonymous', 'M1', '2.2.2.2', limit=0, ip_limit=2)
    check('不同 IP 不受影响', ok4 is True, f'{ok4}')

    # 移除一条后应能再进一条
    mgr.remove_user_connection('anonymous', c1)
    check('移除后 IP 计数回落', mgr.ip_connection_count.get('1.1.1.1') == 1,
          f'{dict(mgr.ip_connection_count)}')
    ok5, _, _ = mgr.try_reserve_slot('anonymous', 'M1', '1.1.1.1', limit=0, ip_limit=2)
    check('移除后可再占位', ok5 is True, f'{ok5}')

    # 全清后计数表应无残留
    for cid in [c2, c4]:
        mgr.remove_user_connection('anonymous', cid)
    for cid in list(mgr.online_users.get('anonymous', [])):
        mgr.remove_user_connection('anonymous', cid['connection_id'])
    check('全部断开后 IP 计数清空', not dict(mgr.ip_connection_count),
          f'{dict(mgr.ip_connection_count)}')


def test_anonymous_unlimited():
    print("\n[4] upload_only 匿名并发不误限流")
    mgr = ConnectionManager()
    created = []
    ok_all = True
    for i in range(50):
        ok, err, cid = mgr.try_reserve_slot('anonymous', 'M1', '9.9.9.9', limit=0, ip_limit=0)
        if not ok:
            ok_all = False
            print(f'    第 {i + 1} 条被拒: {err}')
            break
        created.append(cid)
    check('同一占位用户 50 条全部放行', ok_all and len(created) == 50, f'got {len(created)}')
    check('计数与占位一致', len(mgr.online_users.get('anonymous', [])) == 50,
          f'{len(mgr.online_users.get("anonymous", []))}')

    for cid in created:
        mgr.remove_user_connection('anonymous', cid)
    check('全部移除后无残留', 'anonymous' not in mgr.online_users,
          f'{list(mgr.online_users)}')


def test_verify_counts_rebuild_ip():
    print("\n[5] _verify_counts 单 IP 计数自愈")
    mgr = ConnectionManager()
    mgr.try_reserve_slot('anonymous', 'M1', '3.3.3.3', limit=0, ip_limit=0)
    mgr.try_reserve_slot('anonymous', 'M1', '3.3.3.3', limit=0, ip_limit=0)
    # 人为制造漂移
    mgr.ip_connection_count['3.3.3.3'] = 99
    with mgr.user_lock:
        # force=True：热路径默认节流（每 256 次 / 5 秒），测试要的是对账逻辑本身
        mgr._verify_counts(where='test', force=True)
    check('漂移被纠正为真实值', mgr.ip_connection_count.get('3.3.3.3') == 2,
          f'{dict(mgr.ip_connection_count)}')


def main():
    print("=" * 60)
    print("auth_mode / 单 IP 限流 回归测试")
    print("=" * 60)
    test_resolve_download_auth()
    test_reserve_policy()
    test_ip_limit()
    test_anonymous_unlimited()
    test_verify_counts_rebuild_ip()
    print("\n" + "=" * 60)
    print(f"PASS={PASS} FAIL={FAIL}")
    print("=" * 60)
    return 0 if FAIL == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
