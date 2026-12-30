"""NTLM hash（NT hash）计算 —— 私有 SMB 的 passdb 自己生成密码用。

为什么需要自己算
----------------
`smbpasswd -a` 命令只有 root 或 `-L`（local mode，也只能 root）能用，实测普通
应用用户（mike-hyper, uid 887）两条路都不通：

    $ smbpasswd -L -a -s -c smb.conf mike
    smbpasswd -L can only be used by root.

所以私有 smbd 模式下，`smbpasswd` 文件必须由应用自己写。文件格式：

    username:uid:LMhash:NThash:[U          ]:LCT-XXXXXXXX:

- LM hash：Samba 4 默认不启用 LM，写 32 个 `X` 占位（实测系统 smbpasswd 就这么写）。
- NT hash：`MD4(password.encode('utf-16-le'))`，32 位大写十六进制。
- LCT：上次改密时间，8 位大写十六进制 Unix 时间戳。

为什么自带 MD4
--------------
- `hashlib.new('md4')` 在 OpenSSL 3.x 下被移进 legacy provider，直接报
  `unsupported hash type md4`；
- 应用自带的 pylibs 里没有 pycryptodome（`Crypto` 模块不存在）；
- 调 `openssl dgst -md4 -provider legacy` 能用，但依赖外部命令与 provider 配置，
  不适合作为运行时路径。

所以这里带一份纯 Python MD4。已用三方对照验证（openssl legacy provider、
系统 smbpasswd 生成的条目、本实现），结果逐字节一致。

用法：
    from ntlm import nt_hash
    nt_hash("aB3xyz...")   # -> "697ED5212BF9CC06437B4E4670F63F7E"
"""

import struct
import time

__all__ = ["md4", "nt_hash", "smbpasswd_line", "LM_PLACEHOLDER"]

# Samba 4 不启用 LM hash 时写入的占位值（32 个 X）。
LM_PLACEHOLDER = "X" * 32

_INIT = (0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476)
_R2K = (0, 4, 8, 12, 1, 5, 9, 13, 2, 6, 10, 14, 3, 7, 11, 15)
_R3K = (0, 8, 4, 12, 2, 10, 6, 14, 1, 9, 5, 13, 3, 11, 7, 15)


def _rol(x, n):
    return ((x << n) | (x >> (32 - n))) & 0xFFFFFFFF


def md4(data):
    """纯 Python MD4。输入 bytes，返回 16 字节摘要。"""
    a, b, c, d = _INIT
    ml = (len(data) * 8) & 0xFFFFFFFFFFFFFFFF
    data = data + b"\x80"
    while len(data) % 64 != 56:
        data += b"\x00"
    data += struct.pack("<Q", ml)

    for off in range(0, len(data), 64):
        X = list(struct.unpack("<16I", data[off:off + 64]))
        aa, bb, cc, dd = a, b, c, d

        # Round 1：F(x,y,z) = (x&y)|(~x&z)，k 顺序 0..15，移位 3,7,11,19
        for j in range(16):
            s = (3, 7, 11, 19)[j % 4]
            k = j
            if j % 4 == 0:
                a = _rol((a + ((b & c) | (~b & d)) + X[k]) & 0xFFFFFFFF, s)
            elif j % 4 == 1:
                d = _rol((d + ((a & b) | (~a & c)) + X[k]) & 0xFFFFFFFF, s)
            elif j % 4 == 2:
                c = _rol((c + ((d & a) | (~d & b)) + X[k]) & 0xFFFFFFFF, s)
            else:
                b = _rol((b + ((c & d) | (~c & a)) + X[k]) & 0xFFFFFFFF, s)

        # Round 2：G(x,y,z) = (x&y)|(x&z)|(y&z)，加常量 0x5A827999，移位 3,5,9,13
        for j in range(16):
            s = (3, 5, 9, 13)[j % 4]
            k = _R2K[j]
            if j % 4 == 0:
                a = _rol((a + ((b & c) | (b & d) | (c & d))
                          + X[k] + 0x5A827999) & 0xFFFFFFFF, s)
            elif j % 4 == 1:
                d = _rol((d + ((a & b) | (a & c) | (b & c))
                          + X[k] + 0x5A827999) & 0xFFFFFFFF, s)
            elif j % 4 == 2:
                c = _rol((c + ((d & a) | (d & b) | (a & b))
                          + X[k] + 0x5A827999) & 0xFFFFFFFF, s)
            else:
                b = _rol((b + ((c & d) | (c & a) | (d & a))
                          + X[k] + 0x5A827999) & 0xFFFFFFFF, s)

        # Round 3：H(x,y,z) = x^y^z，加常量 0x6ED9EBA1，移位 3,9,11,15
        for j in range(16):
            s = (3, 9, 11, 15)[j % 4]
            k = _R3K[j]
            if j % 4 == 0:
                a = _rol((a + (b ^ c ^ d) + X[k] + 0x6ED9EBA1) & 0xFFFFFFFF, s)
            elif j % 4 == 1:
                d = _rol((d + (a ^ b ^ c) + X[k] + 0x6ED9EBA1) & 0xFFFFFFFF, s)
            elif j % 4 == 2:
                c = _rol((c + (d ^ a ^ b) + X[k] + 0x6ED9EBA1) & 0xFFFFFFFF, s)
            else:
                b = _rol((b + (c ^ d ^ a) + X[k] + 0x6ED9EBA1) & 0xFFFFFFFF, s)

        a = (a + aa) & 0xFFFFFFFF
        b = (b + bb) & 0xFFFFFFFF
        c = (c + cc) & 0xFFFFFFFF
        d = (d + dd) & 0xFFFFFFFF

    return struct.pack("<4I", a, b, c, d)


def nt_hash(password):
    """密码 → NT hash（32 位大写十六进制）。UTF-16LE 编码后取 MD4。"""
    return md4(str(password or "").encode("utf-16-le")).hex().upper()


def smbpasswd_line(username, uid, password, when=None):
    """拼一行 smbpasswd 条目（格式与系统 smbpasswd 生成的一致）。

    username:uid:LM占位:NT[L U 标志]:LCT-时间戳:
    """
    ts = int(time.time()) if when is None else int(when)
    return "%s:%s:%s:%s:[U          ]:LCT-%08X:" % (
        username, uid, LM_PLACEHOLDER, nt_hash(password), ts)
