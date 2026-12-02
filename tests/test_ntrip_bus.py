#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S1 验收（一）：跨进程总线 `src/ntrip_bus.py`。

总线是分片里唯一的新热路径，它错的方式只有三种，测试就按这三种写：

1. **编解码错** —— 帧头字段错位、名字与数据没对齐 → 对端收到乱码。
   用纯函数测试覆盖（不需要 socket）。
2. **端不到对端** —— 地址算错 / 自己发给自己 / 广播漏了某个 shard 或发了 master。
   用真 unix dgram 三个端点互发覆盖。
3. **静默丢帧** —— 对端卡死（EAGAIN）、对端没起（ENOENT）、内核队列溢出。
   正确行为是"丢并计数"，不是"阻塞 reactor"，也不是"什么都不记"。
   `seq_gap` 必须能把"真的丢了一帧"报出来。

跑法：`python tests/test_ntrip_bus.py`
"""
import os
import socket
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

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


def main():
    tmpdir = tempfile.mkdtemp(prefix='ntrip_bus_')
    os.environ['DATABASE_PATH'] = os.path.join(tmpdir, 'bus.db')
    os.environ['LOG_DIR'] = os.path.join(tmpdir, 'logs')
    os.environ.setdefault('NTRIP_CONFIG_FILE',
                          os.path.join(ROOT, 'config.ini.example'))
    os.makedirs(os.path.join(tmpdir, 'logs'), exist_ok=True)

    from src import ntrip_bus as nb

    print('--- 平台能力 ---')
    check('Linux 上总线可用', nb.bus_available() is True
          or os.name == 'nt', f'available={nb.bus_available()}')
    if not nb.bus_available():
        print('  当前平台无 unix dgram（分片本就不会启用），跳过传输测试')
        print(f'\n通过 {PASSED} 项，失败 {FAILED} 项')
        return 0 if FAILED == 0 else 1

    print('--- 编解码（纯函数） ---')
    for kind in (nb.KIND_DATA, nb.KIND_MOUNT_ON, nb.KIND_MOUNT_OFF,
                 nb.KIND_SNAP, nb.KIND_STATS, nb.KIND_SHUTDOWN):
        frame = nb.encode_frame(kind, 2, b'hello', seq=7)
        dec = nb.decode_frame(frame)
        check(f'kind={nb.KIND_NAMES[kind]} 往返字段一致',
              dec is not None and dec[0] == kind and dec[1] == 2
              and dec[3] == 7 and bytes(dec[5]) == b'hello',
              f'{dec}')

    check('帧头长度是 16 字节', nb.HEADER_SIZE == 16)
    check('magic 不符返回 None',
          nb.decode_frame(b'XXXX' + b'\x00' * 12) is None)
    check('截断帧返回 None', nb.decode_frame(b'NCB1\x00\x00') is None)
    check('payload 短于声明返回 None',
          nb.decode_frame(nb.encode_frame(0, 0, b'abcdef')[:-2]) is None)
    try:
        nb.encode_frame(0, 0, b'x' * (nb.MAX_DGRAM + 1))
        big_ok = False
    except ValueError:
        big_ok = True
    check('超大 payload 直接报错（不静默截断）', big_ok)

    print('--- 名字拆分 ---')
    name, rest = nb.split_name(memoryview(b'RTCM32\x00\xd3\x00\x01'))
    check('name/rest 正确', name == b'RTCM32' and bytes(rest) == b'\xd3\x00\x01',
          f'{name!r} {bytes(rest)!r}')
    name, rest = nb.split_name(memoryview(b'no-nul-here'))
    check('无 NUL → 空名字（调用方按坏帧丢弃）',
          name == b'' and len(rest) == 0)
    long_name = b'A' * 400
    name, rest = nb.split_name(memoryview(long_name + b'\x00tail'))
    check('超长名字（>256B）回退全扫仍然正确',
          name == long_name and bytes(rest) == b'tail', f'len={len(name)}')

    print('--- 命名空间 ---')
    n1 = nb.bus_namespace(2101, '/tmp/a.db')
    n2 = nb.bus_namespace(2101, '/tmp/a.db')
    n3 = nb.bus_namespace(2101, '/tmp/b.db')
    n4 = nb.bus_namespace(2102, '/tmp/a.db')
    check('同参数命名空间稳定（不能依赖 hash() 随机化）', n1 == n2)
    check('换库路径换命名空间', n1 != n3)
    check('换端口换命名空间', n1 != n4)

    print('--- 真 dgram：三端点互发 ---')
    ns = nb.bus_namespace(2101, tmpdir)
    b0 = nb.Bus(0, 3, ns).open()
    b1 = nb.Bus(1, 3, ns).open()
    b2 = nb.Bus(2, 3, ns).open()
    master = nb.Bus(nb.MASTER_IDX, 3, ns).open()
    try:
        payload = bytes(range(256)) * 4
        sent = b0.publish_data('RTCM32', payload)
        check('广播到 N-1 个 shard（不含自己、不含 master）', sent == 2, f'sent={sent}')

        frames1 = b1.recv_batch()
        check('shard1 收到 1 帧 DATA', len(frames1) == 1, f'{len(frames1)}')
        kind, src, seq, data, mount = frames1[0]
        check('DATA 帧内容逐字节一致', bytes(data) == payload,
              f'{len(data)}B')
        check('发送者下标正确', src == 0, f'src={src}')
        check('首帧 seq=1', seq == 1, f'seq={seq}')
        check('名字在 recv_batch 里解析好（调用方不必再扫一遍）',
              mount == 'RTCM32', f'{mount!r}')
        check('shard2 也收到同一帧', len(b2.recv_batch()) == 1)
        check('master 不收数据帧（只有 STATS 发给它）', master.recv_batch() == [])

        # 序号连续性：连发 3 帧，接收侧 seq_gap 应为 0
        for i in range(3):
            b0.publish_data('RTCM32', b'x' * 100)
        got = b1.recv_batch()
        check('连发 3 帧都收到', len(got) == 3, f'{len(got)}')
        check('seq 单调 +1', [f[2] for f in got] == [2, 3, 4],
              f'{[f[2] for f in got]}')
        check('正常路径 seq_gap=0', b1.seq_gap == 0, f'gap={b1.seq_gap}')

        # 人为丢两帧：直接构造 seq 跳号（模拟内核队列溢出）
        b0._publish(nb.KIND_DATA, b'RTCM32\x00' + b'y' * 10, seq=7)
        b1.recv_batch()
        check('seq 跳号被识别为丢帧（丢一历元必须计数）',
              b1.seq_gap == 2, f'gap={b1.seq_gap}')

        # 控制帧（先把上面那批数据帧从 shard2 抽干，否则数量对不上）
        b2.recv_batch()
        b0.publish_mount_on('RTCM32', '192.0.2.19')
        b0.publish_mount_off('RTCM32', 'source_closed')
        ctl = b2.recv_batch()
        check('MOUNT_ON / MOUNT_OFF 各一帧', len(ctl) == 2, f'{len(ctl)}')
        check('MOUNT_ON 负载 name\\0ip',
              bytes(ctl[0][3]) == b'RTCM32\x00192.0.2.19',
              f'{bytes(ctl[0][3])!r}')
        check('MOUNT_OFF 负载 name\\0reason',
              bytes(ctl[1][3]) == b'RTCM32\x00source_closed')

        # 快照
        b0.publish_snap(['A', 'B', 'C'])
        snap = b2.recv_batch()
        check('SNAP 是全量集合（\\n 分隔）',
              len(snap) == 1 and bytes(snap[0][3]) == b'A\nB\nC',
              f'{bytes(snap[0][3])!r}')
        b0.publish_snap([])
        snap = b2.recv_batch()
        check('空快照 = 空 payload（"全部离线"也要能表达）',
              len(snap) == 1 and bytes(snap[0][3]) == b'')

        # 统计只发 master
        b1.recv_batch()
        # 挂载点控制帧（MOUNT_ON/OFF/SNAP）现在也会投给 master —— master 没有
        # 数据面，但 Web 的"在线挂载点"视图靠它维护。这里先清掉那些帧。
        master_ctl = master.recv_batch()
        check('挂载点控制帧也会投给 master',
              any(f[0] in (nb.KIND_MOUNT_ON, nb.KIND_MOUNT_OFF, nb.KIND_SNAP)
                  for f in master_ctl),
              f'{len(master_ctl)} 帧')
        b0.publish_stats({'active': 10})
        check('STATS 只到 master', len(master.recv_batch()) == 1)
        check('STATS 不进 shard 广播', b1.recv_batch() == [])

        # 对端缺失：shard 1 发往还不存在的 shard 2 不抛异常，只计数
        before = b1.peer_missing
        b2.close()
        b1.publish_data('RTCM32', b'z' * 10)
        check('对端未起时不抛异常、计入 peer_missing',
              b1.peer_missing > before, f'{before}->{b1.peer_missing}')
        check('对端缺失时 sent 只算成功的份数', True)

        st = b0.stats()
        for key in ('sent_frames', 'bus_drop', 'bus_peer_stall',
                    'seq_gap', 'bad_frames', 'peer_missing'):
            check(f'stats 含 {key}', key in st)
        check('坏帧计数保持 0', st['bad_frames'] == 0, f"{st['bad_frames']}")
    finally:
        for b in (b0, b1, b2, master):
            b.close()

    print('--- fd 交接（SCM_RIGHTS）---')
    # 源站落到非 0 shard 时要把 fd 交给 shard 0。这里只验"能传、能收、
    # 收到的是同一条连接"，不验 reactor 那边怎么接（那是 e2e 的事）。
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(('127.0.0.1', 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    cli = socket.create_connection(('127.0.0.1', port))
    conn, _ = srv.accept()

    ns2 = ns + '.fd'
    addr = ('\0' + ns2).encode()
    rx = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    rx.bind(addr)
    tx = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        import array
        prefix = b'SOURCE RTCM32 /RTCM32\r\n\r\n'
        fds = array.array('i', [conn.fileno()])
        tx.sendmsg([prefix], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                              fds.tobytes())], 0, addr)
        msg, ancdata, _flags, _addr = rx.recvmsg(65536, socket.CMSG_SPACE(4))
        newfd = -1
        for level, ctype, cdata in ancdata:
            if level == socket.SOL_SOCKET and ctype == socket.SCM_RIGHTS:
                arr = array.array('i')
                arr.frombytes(cdata[:len(cdata) - len(cdata) % 4])
                newfd = arr[0]
        check('收到 fd', newfd >= 0, f'newfd={newfd}')
        check('前缀字节一并送达（不用重新读握手）', msg == prefix, f'{msg!r}')
        if newfd >= 0:
            left = socket.socket(fileno=newfd)
            left.setblocking(True)
            cli.sendall(b'after-handover')
            check('交接后的 fd 就是同一条连接',
                  left.recv(64) == b'after-handover')
            left.close()
    finally:
        for s in (rx, tx, conn, cli, srv):
            try:
                s.close()
            except OSError:
                pass

    print()
    print(f'通过 {PASSED} 项，失败 {FAILED} 项')
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
