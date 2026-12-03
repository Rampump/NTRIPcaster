#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""分片下的 STR 目录（SOURCETABLE 落到任意 shard 都要有内容）。

背景：`SOURCETABLE` 经 `SO_REUSEPORT` 落到**任意** shard，而源站只连在
pin 上。只读本地表的话，非 pin 的 shard 会回一张"只有 CAS + NET"的空源表
（实测 Content-Length: 163），第三方软件直接认为这个 Caster 没有挂载点。

覆盖：
1. `mount_directory` 的合并语义（本地优先、同名去重、空表回退）
2. 分帧收齐才替换（半张表不能上屏）、乱序/重发/parts 变化
3. `build_sourcetable_content()` 真的把远端行拼进去了
4. 总线 `STR_SNAP` 编解码（非 Linux 跳过）
"""

import json
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix='ntrip_strdir_')
os.environ.setdefault('DATABASE_PATH', os.path.join(_TMP, 'test.db'))
os.environ.setdefault('LOG_DIR', os.path.join(_TMP, 'logs'))
os.makedirs(os.environ['LOG_DIR'], exist_ok=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import mount_directory as md          # noqa: E402
from src import ntrip_bus                     # noqa: E402
from src import ntrip_registrar as registrar  # noqa: E402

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


def section(title):
    print()
    print('=' * 60)
    print(title)
    print('=' * 60)


def strline(mount, extra='x'):
    return f'STR;{mount};station;RTCM3.x;1005(3);L1;GPS;2rtk;CHN;0;0;0;0;2RTK;N;B;N;9600;{extra}'


def main():
    section('1. mount_directory 合并语义')

    md.clear()
    check('没有远端快照时原样返回本地行',
          md.merge([strline('A')]) == [strline('A')], str(md.merge([strline('A')])))
    check('本地为空、远端也为空 → 空表', md.merge([]) == [])

    md.set_remote([strline('A', 'remote'), strline('B')])
    merged = md.merge([strline('A', 'local')])
    check('同名以本地为准（local 版本保留）',
          merged[0] == strline('A', 'local'), merged[0])
    check('本地没有的远端行被补进来', len(merged) == 2 and 'B' in merged[1], str(merged))
    check('本地全空时全部来自远端', md.merge([]) == [strline('A', 'remote'), strline('B')])

    md.set_remote([strline('A'), strline('B'), strline('C')])
    check('远端整体替换（不累积上一轮）', len(md.merge([])) == 3)

    md.clear()
    check('clear() 之后远端为空', md.merge([]) == [])

    section('2. 分帧：收齐才替换')

    md.clear()
    md.apply_part(0, 3, [strline('P0')])
    check('只收到 1/3 帧时不上屏（半张表不能给客户端）', md.merge([]) == [])
    md.apply_part(2, 3, [strline('P2')])
    check('收到 2/3 帧仍不上屏', md.merge([]) == [])
    ok = md.apply_part(1, 3, [strline('P1')])
    check('收齐最后一帧返回 True', ok is True)
    names = [ln.split(';')[1] for ln in md.merge([])]
    check('三帧按 part 顺序拼好', names == ['P0', 'P1', 'P2'], str(names))

    # 重发同一 part 不该打乱顺序
    md.clear()
    md.apply_part(0, 2, [strline('X')])
    md.apply_part(0, 2, [strline('X')])
    md.apply_part(1, 2, [strline('Y')])
    check('同帧重发不影响结果',
          [ln.split(';')[1] for ln in md.merge([])] == ['X', 'Y'])

    # parts 变化（上一轮 3 帧的残留不能混进这一轮 2 帧）
    md.clear()
    md.apply_part(0, 3, [strline('OLD')])
    md.apply_part(0, 2, [strline('N0')])
    md.apply_part(1, 2, [strline('N1')])
    check('parts 变化时重置缓冲（不混入上一轮）',
          [ln.split(';')[1] for ln in md.merge([])] == ['N0', 'N1'],
          str([ln.split(';')[1] for ln in md.merge([])]))

    check('非法 part 被忽略（负数/越界）',
          md.apply_part(-1, 2, []) is False and md.apply_part(5, 2, []) is False)

    section('3. build_sourcetable_content 真的拼进去')

    md.clear()
    offline = registrar.build_sourcetable_content()
    check('没有远端时只有 CAS + NET（单进程口径不变）',
          offline.count('STR;') == 0 and offline.startswith('CAS;'), offline[:40])

    md.set_remote([strline('RTKGL')])
    content = registrar.build_sourcetable_content()
    check('远端行出现在源表里', 'STR;RTKGL;' in content, content[:120])
    check('CAS / NET 仍在最前两行',
          content.split('\r\n')[0].startswith('CAS;')
          and content.split('\r\n')[1].startswith('NET;'))
    check('以 CRLF 结尾（NTRIP 源表格式）', content.endswith('\r\n'))

    section('4. 总线 STR_SNAP 帧')

    if not ntrip_bus.bus_available():
        print()
        print('SKIP：本平台无 unix dgram（分片本就不会启用），跳过传输测试')
    else:
        ns = f'test.strdir.{os.getpid()}'
        shard_bus = ntrip_bus.Bus(0, 2, ns).open()
        master_bus = ntrip_bus.Bus(ntrip_bus.MASTER_IDX, 2, ns).open()
        try:
            sent = master_bus.publish_str_snap(0, 1, [strline('A'), strline('B')])
            check('master 广播出去至少一份', sent >= 1, str(sent))
            import time
            time.sleep(0.1)
            frames = shard_bus.recv_batch(8)
            snaps = [f for f in frames if f[0] == ntrip_bus.KIND_STR_SNAP]
            check('shard 收到 STR_SNAP', len(snaps) == 1, str([f[0] for f in frames]))
            doc = json.loads(bytes(snaps[0][3]).decode())
            check('帧体是 {part, parts, lines}',
                  doc['part'] == 0 and doc['parts'] == 1 and len(doc['lines']) == 2,
                  str(doc)[:120])
            check('帧头 sender 是 master',
                  snaps[0][1] == ntrip_bus.MASTER_IDX, str(snaps[0][1]))
        finally:
            shard_bus.close()
            master_bus.close()

    print()
    print('=' * 60)
    print(f'通过 {PASSED} 项，失败 {FAILED} 项')
    print('=' * 60)
    return 0 if FAILED == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
