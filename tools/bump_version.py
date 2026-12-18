#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""版本号一键自增：modules/realtime_board.py 的 APP_VERSION（唯一真源）
+ assets/win_version_info.txt（Windows exe 版本资源）
+ build-tmp/配送运营助手.spec（Mac BUNDLE 版本，存在才改）

用法:
    python tools/bump_version.py            # 自动 patch +1：oss-1.1.1 → oss-1.1.2
    python tools/bump_version.py --set 1.2.0
    python tools/bump_version.py --show
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RB = ROOT / 'modules' / 'realtime_board.py'
WVI = ROOT / 'assets' / 'win_version_info.txt'
SPEC = ROOT / 'build-tmp' / '配送运营助手.spec'


def read_ver():
    m = re.search(r"^APP_VERSION\s*=\s*'oss-(\d+)\.(\d+)\.(\d+)'", RB.read_text(encoding='utf-8'), re.M)
    if not m:
        sys.exit('没找到 APP_VERSION')
    return tuple(int(x) for x in m.groups())


def write_ver(v):
    a, b, c = v
    t = RB.read_text(encoding='utf-8')
    t2, n = re.subn(r"(^APP_VERSION\s*=\s*')oss-\d+\.\d+\.\d+(')", rf"\g<1>oss-{a}.{b}.{c}\g<2>", t, count=1, flags=re.M)
    assert n == 1
    RB.write_text(t2, encoding='utf-8')

    if WVI.exists():
        w = WVI.read_text(encoding='utf-8')
        w = re.sub(r'filevers=\(\d+, \d+, \d+, \d+\)', f'filevers=({a}, {b}, {c}, 0)', w)
        w = re.sub(r'prodvers=\(\d+, \d+, \d+, \d+\)', f'prodvers=({a}, {b}, {c}, 0)', w)
        w = re.sub(r"StringStruct\('FileVersion', '[^']+'\)", f"StringStruct('FileVersion', '{a}.{b}.{c}.0')", w)
        w = re.sub(r"StringStruct\('ProductVersion', '[^']+'\)", f"StringStruct('ProductVersion', 'oss-{a}.{b}.{c}')", w)
        WVI.write_text(w, encoding='utf-8')

    if SPEC.exists():
        s = SPEC.read_text(encoding='utf-8')
        s = re.sub(r"version='[^']*'", f"version='{a}.{b}.{c}'", s)
        SPEC.write_text(s, encoding='utf-8')
    return f'oss-{a}.{b}.{c}'


if __name__ == '__main__':
    cur = read_ver()
    args = sys.argv[1:]
    if args and args[0] == '--show':
        print(f'oss-{cur[0]}.{cur[1]}.{cur[2]}')
    elif args and args[0] == '--set' and len(args) > 1:
        nv = tuple(int(x) for x in args[1].split('.'))
        print(write_ver(nv))
    else:
        nv = (cur[0], cur[1], cur[2] + 1)
        print(write_ver(nv))
