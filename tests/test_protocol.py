"""NTRIP 协议解析纯函数测试（W1.2 验收）。

覆盖：NTRIP 0.8/1.0/2.0、SOURCE/POST/GET/OPTIONS/RTSP、非法挂载点、
超长头、空请求、\\r\\n 与 \\n、header 大小写、密码脱敏、增量握手。

这些用例是双模式一致性的第一道门禁：reactor 读侧与 thread 读侧都走
`parse_handshake`，任何解析漂移都会先在这里失败。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import ntrip_protocol as P

PASSED = 0
FAILED = 0


def check(name, cond, detail=''):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f'  OK   {name}')
    else:
        FAILED += 1
        print(f'  FAIL {name}  {detail}')


def eq(name, got, want):
    check(name, got == want, f'got={got!r} want={want!r}')


# ==================== 请求行 ====================

def test_request_line():
    print('\n[1] 请求行解析')

    rl = P.parse_request_line('GET /RTKSC HTTP/1.1')
    eq('GET + HTTP/1.1 三元组', rl.as_tuple(), ('GET', '/RTKSC', 'HTTP/1.1'))

    rl = P.parse_request_line('GET RTKSC HTTP/1.0')
    eq('GET 挂载点自动补前导 /', rl.path, '/RTKSC')

    rl = P.parse_request_line('SOURCE secret /RTKSC')
    eq('SOURCE 1.0 方法', rl.method, 'SOURCE')
    eq('SOURCE 1.0 挂载点', rl.path, '/RTKSC')
    eq('SOURCE 1.0 协议', rl.protocol, 'NTRIP/1.0')
    eq('SOURCE 1.0 密码', rl.password, 'secret')

    rl = P.parse_request_line('SOURCE /RTKSC')
    eq('SOURCE 无密码（等 401）协议', rl.protocol, 'NTRIP/1.0')
    check('SOURCE 无密码时 password 为空', rl.password is None)

    # 回归：`SOURCE <mount> HTTP/1.0` 是"无密码的 HTTP 风格请求行"，
    # 不能被当成 `SOURCE <password> <mount>`（否则 mount 会变成 "HTTP/1.0"，
    # 源站全部 400 Invalid mount point name）
    rl = P.parse_request_line('SOURCE /RTKSC HTTP/1.0')
    eq('SOURCE HTTP 风格挂载点', rl.path, '/RTKSC')
    eq('SOURCE HTTP 风格协议', rl.protocol, 'HTTP/1.0')
    check('SOURCE HTTP 风格无密码', rl.password is None)

    rl = P.parse_request_line('SOURCE secret /RTKSC HTTP/1.0')
    eq('SOURCE 带密码 + HTTP 协议版本：挂载点', rl.path, '/RTKSC')
    eq('SOURCE 带密码 + HTTP 协议版本：密码', rl.password, 'secret')

    rl = P.parse_request_line('SOURCE RTKSC HTTP/1.0')
    eq('SOURCE HTTP 风格自动补前导 /', rl.path, '/RTKSC')

    rl = P.parse_request_line('SOURCE pw http://user:pwd@10.0.0.1:2101/RTKSC')
    eq('SOURCE URL 协议 0.8', rl.protocol, 'NTRIP/0.8')
    eq('SOURCE URL 挂载点', rl.path, '/RTKSC')
    eq('SOURCE URL 优先用 URL 内密码', rl.password, 'pwd')
    eq('SOURCE URL host', rl.host, '10.0.0.1')
    eq('SOURCE URL port', rl.port, 2101)

    rl = P.parse_request_line('OPTIONS / HTTP/1.1')
    eq('OPTIONS 方法', rl.method, 'OPTIONS')

    rl = P.parse_request_line('DESCRIBE rtsp://10.0.0.1/RTKSC RTSP/1.0')
    eq('RTSP 保留原始 URL', rl.path, 'rtsp://10.0.0.1/RTKSC')

    for bad in ('', '   ', 'SOURCE', 'GET /only-two'):
        try:
            P.parse_request_line(bad)
            check(f'非法请求行抛 ValueError: {bad!r}', False, '未抛异常')
        except ValueError:
            check(f'非法请求行抛 ValueError: {bad!r}', True)

    try:
        P.parse_request_line('SOURCE pw http://10.0.0.1/')
        check('URL 无挂载点抛 ValueError', False, '未抛异常')
    except ValueError:
        check('URL 无挂载点抛 ValueError', True)


# ==================== 协议版本判定 ====================

def test_version():
    print('\n[2] 协议版本判定')

    v = P.determine_ntrip_version({'user-agent': 'NTRIP client/2.0'},
                                 'GET /RTKSC HTTP/1.1')
    eq('UA 含 2.0 → ntrip2_0', v.protocol_type, 'ntrip2_0')

    v = P.determine_ntrip_version({'user-agent': 'NTRIP client/1.0'},
                                 'GET /RTKSC HTTP/1.0')
    eq('UA 含 ntrip 但非 2.0 → ntrip1_0_http', v.protocol_type, 'ntrip1_0_http')

    v = P.determine_ntrip_version({'ntrip-version': 'NTRIP/2.0',
                                  'host': 'h', 'connection': 'close'},
                                 'GET /RTKSC HTTP/1.1')
    eq('Ntrip-Version 头 → ntrip2_0', v.protocol_type, 'ntrip2_0')

    v = P.determine_ntrip_version({'user-agent': 'Leica GR30'},
                                 'GET /RTKSC HTTP/1.1')
    eq('老设备 UA 降级 → ntrip1_0', v.protocol_type, 'ntrip1_0')

    v = P.determine_ntrip_version({}, 'GET /RTKSC HTTP/1.1')
    eq('缺 Host/Connection 降级 → ntrip1_0', v.protocol_type, 'ntrip1_0')

    v = P.determine_ntrip_version({'host': 'h', 'connection': 'close'},
                                 'GET /RTKSC HTTP/1.1')
    eq('普通 HTTP 无 ntrip 特征 → http', v.protocol_type, 'http')

    v = P.determine_ntrip_version({}, 'SOURCE pw /RTKSC')
    eq('SOURCE → ntrip1_0', v.protocol_type, 'ntrip1_0')

    v = P.determine_ntrip_version({}, 'SOURCE pw http://h/m')
    eq('SOURCE URL → ntrip0_8', v.protocol_type, 'ntrip0_8')

    v = P.determine_ntrip_version({}, 'DESCRIBE rtsp://h/m RTSP/1.0')
    eq('RTSP → rtsp', v.protocol_type, 'rtsp')


# ==================== 合法性 ====================

def test_validity():
    print('\n[3] 合法性校验')

    ok, _ = P.is_valid_request('GET', '/RTKSC', {'host': 'h'}, 'ntrip2_0')
    check('2.0 带 Host 合法', ok)

    ok, reason = P.is_valid_request('GET', '/RTKSC', {}, 'ntrip2_0')
    check('2.0 缺 Host 非法', not ok)
    eq('缺 Host 原因', reason, 'Missing Host header')

    ok, _ = P.is_valid_request('GET', 'RTKSC', {}, 'ntrip1_0')
    check('路径无前导 / 非法', not ok)

    ok, _ = P.is_valid_request('PUT', '/RTKSC', {'host': 'h'}, 'ntrip2_0')
    check('不支持的方法非法', not ok)

    ok, _ = P.is_valid_request('DESCRIBE', 'rtsp://h/m', {}, 'rtsp')
    check('RTSP 方法 + RTSP URL 合法', ok)

    ok, _ = P.is_valid_request('DESCRIBE', '/m', {}, 'rtsp')
    check('RTSP 方法 + 绝对路径合法', ok)

    check('空请求判定', P.is_empty_request('', '', {}) is True)
    check('非空请求判定', P.is_empty_request('GET', '/m', {'a': 'b'}) is False)


# ==================== 请求头 ====================

def test_headers():
    print('\n[4] 请求头解析')

    h = P.parse_headers(['Host: 1.2.3.4:2101', 'User-Agent: NTRIP x/2.0'])
    eq('host 转小写', h.get('host'), '1.2.3.4:2101')
    eq('user-agent 转小写 key', h.get('user-agent'), 'NTRIP x/2.0')

    h = P.parse_headers(['Authorization: Basic dXNlcjpwd2Q='])
    eq('Authorization 保留原值', h.get('authorization'), 'Basic dXNlcjpwd2Q=')

    h = P.parse_headers(['Host:a:b:c'])
    eq('只按第一个冒号切分', h.get('host'), 'a:b:c')

    h = P.parse_headers(['NoColonHere'])
    eq('无冒号行被忽略', h, {})

    h = P.parse_headers(['  HOST  :  h  '])
    eq('key/value 去空白', h.get('host'), 'h')


# ==================== 脱敏 ====================

def test_sanitize():
    print('\n[5] 日志脱敏')

    out = P.sanitize_request_for_logging(
        'SOURCE secretpw /RTKSC\r\nUser-Agent: x')
    check('SOURCE 请求行密码被遮盖', 'secretpw' not in out, out)
    check('挂载点保留', '/RTKSC' in out, out)

    out = P.sanitize_request_for_logging(
        'GET /RTKSC secretpw\r\nHost: h')
    check('GET 请求行密码被遮盖', 'secretpw' not in out, out)

    out = P.sanitize_request_for_logging(
        'GET /RTKSC HTTP/1.1\r\nAuthorization: Basic dXNlcjpwd2Q=')
    check('Authorization Basic 被遮盖', 'dXNlcjpwd2Q=' not in out, out)
    check('Authorization 类型保留', 'Basic [REDACTED]' in out, out)


# ==================== 握手（读侧入口） ====================

def test_handshake():
    print('\n[6] parse_handshake 读侧入口')

    raw = (b'GET /RTKSC HTTP/1.1\r\nHost: 127.0.0.1:2101\r\n'
           b'Ntrip-Version: Ntrip/2.0\r\nUser-Agent: NTRIP test/2.0\r\n\r\n')
    r = P.parse_handshake(raw)
    check('完整请求 complete=True', r.complete)
    check('合法请求 ok=True', r.ok)
    eq('方法', r.method, 'GET')
    eq('挂载点去前导 /', r.mount, 'RTKSC')
    eq('协议类型', r.protocol_type, 'ntrip2_0')
    eq('user_agent', r.user_agent, 'NTRIP test/2.0')

    # 分片到达：前半段只算未完成，不报错
    half = raw[:20]
    r = P.parse_handshake(half)
    check('半包 complete=False', not r.complete)
    check('半包不报错', r.error_code == 0)

    # 头之后已经跟着数据（源站首帧常与头同包）
    body = b'\xd3\x00\x13>\x00\x00\x00\x00'
    r = P.parse_handshake(raw + body)
    check('complete + trailing 保留', r.complete and r.trailing == body, repr(r.trailing))

    # 超长头
    r = P.parse_handshake(b'GET /' + b'A' * 20000)
    check('超长头判 400', r.error_code == 400 and r.complete, f'{r.error_code}')

    # 空请求
    r = P.parse_handshake(b'')
    check('空输入判 400', r.error_code == 400)

    # 只有分隔符
    r = P.parse_handshake(b'\r\n\r\n')
    check('只有分隔符判 400', r.error_code == 400)

    # 非 UTF-8 字节不能抛异常
    r = P.parse_handshake(b'GET /RTKSC HTTP/1.1\r\nHost: h\r\n\r\n\xff\xfe')
    check('非法 UTF-8 不抛异常', r.ok, f'err={r.error_message}')

    # 只发 \n 的客户端：与改造前一致，\r\n\r\n 才是头结束标志，
    # 所以握手层会一直等（complete=False）直到超时/超限判 400。
    # 这里锁定这个语义，避免改造中"顺手放宽"导致 thread/epoll 判据分叉。
    r = P.parse_handshake(b'GET /RTKSC HTTP/1.1\nHost: h\nNtrip-Version: Ntrip/2.0\n\n')
    check('仅 \\n 不算握手完成（与旧实现一致）', not r.complete and r.error_code == 0,
          f'complete={r.complete} err={r.error_code}')
    # 但一旦拿到头块，split_header_block 仍能正确按 \n 切分（供上层容错使用）
    lines, _ = P.split_header_block(b'GET /RTKSC HTTP/1.1\nHost: h\nNtrip-Version: Ntrip/2.0')
    eq('仅有 \\n 时切行仍得到 3 行', len(lines), 3)

    # SOURCE 走完整链路
    r = P.parse_handshake(b'SOURCE secret /RTKSC\r\nHost: h\r\n\r\n')
    check('SOURCE 握手合法', r.ok)
    eq('SOURCE 密码进结果', r.password, 'secret')
    eq('SOURCE 版本 1.0', r.ntrip_version, '1.0')

    # 非法请求行
    r = P.parse_handshake(b'GARBAGE\r\n\r\n')
    check('非法请求行判 400', r.error_code == 400, f'{r.error_code}')

    # find_header_end / split_header_block
    eq('find_header_end 未找到', P.find_header_end(b'abc'), -1)
    eq('find_header_end 位置', P.find_header_end(b'abc\r\n\r\nxyz'), 7)
    lines, trailing = P.split_header_block(b'GET /m HTTP/1.1\r\nHost: h\r\n\r\nBODY')
    eq('切行后请求行', lines[0], 'GET /m HTTP/1.1')
    eq('切行后剩余字节', trailing, b'BODY')


def main():
    test_request_line()
    test_version()
    test_validity()
    test_headers()
    test_sanitize()
    test_handshake()
    print('\n' + '=' * 56)
    print(f'PASS={PASSED} FAIL={FAILED}')
    print('=' * 56)
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
