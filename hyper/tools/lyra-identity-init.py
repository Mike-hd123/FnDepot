#!/usr/bin/env python3
"""首次登录生成应用私有 lyra-identity（2026-12-28 全新安装 P0）。

Cloud registration / DFS / 广播都依赖 lyra-identity 下的
device-hash.bin、signing-key.pem、account-uid.json、discovery-version.json。
以前这些文件只在老机上从澎湃备份拷过来，全新安装永远缺，
界面报「该账号缺少 identity 目录」、sync_storage_to_identity 也读不到 account_uid。

用法：VAR_DIR=/vol1/@appdata/mike-hyper python3 tools/lyra-identity-init.py <小米数字UID>
幂等：已有 account-uid.json 且绑定同一账号时不会改动密钥。
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
for _base in (APP, os.path.join(APP, "app")):
    if os.path.isdir(os.path.join(_base, "lyra-protocol")):
        sys.path.insert(0, os.path.join(_base, "lyra-protocol"))
    if os.path.isdir(os.path.join(_base, "pylibs")):
        sys.path.insert(0, os.path.join(_base, "pylibs"))

from lab_identity import csr_for_account  # noqa: E402


def main():
    if len(sys.argv) < 2 or not str(sys.argv[1]).isdigit():
        sys.exit("用法：lyra-identity-init.py <小米数字UID>")
    uid = str(sys.argv[1])
    var_dir = os.environ.get("VAR_DIR") or os.path.join(APP, "var")
    root = os.path.join(var_dir, "lyra-identity")
    binding = os.path.join(root, "account-uid.json")
    if os.path.isfile(binding):
        try:
            if str(json.load(open(binding, encoding="utf-8")).get("account_uid") or "") == uid:
                print(json.dumps({"ok": True, "root": root, "created": False}, ensure_ascii=False))
                return
        except (OSError, ValueError):
            pass
    result = csr_for_account(root, uid)
    print(json.dumps({"ok": True, "root": root, "created": True,
                      "did": result.get("did", "")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
