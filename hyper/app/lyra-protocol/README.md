# Lyra 协议栈（自研集成候选，待 B1/B2 拍板后接入）

## 来源
-derived from pengpai.yueqihe 1.1.44 的 protocol/*.py（clean-room 逆向实现，无明确 LICENSE）
-第三方应用 maintainer: 情深深雨蒙蒙 (github.com/yueqihe)
-接入前需评估许可风险；build.sh 有"剔除第三方专有模块"红线

## 分层
- mDNS 发现: lyra_advertising.py / mdns_wire.py / mdns_advertiser.py
- KCP 握手: kcp_wire.py / mesh_wire.py / netbus_frames.py / logical_*.py
- 配对鉴权: account_pair_server.py / connection_cipher.py / quick_connect.py
- DFS 文件通道: dfs_channel.py / dfs_runtime.py / dfs_rpc_service.py / dfs_data_endpoint.py

## 依赖（已搬入 app/pylibs）
cryptography 51.0.1 / cffi / pycparser / requests

## 身份（待定 B1/B2）
- B2: 复制现有 device-hash.bin + mijia-cert2/3.pem + signing-key.pem 到应用私有目录
- B1: installation_identity.py 扫码官方换证书（未复制，需时再补）

## 验证状态
- 24/24 模块 import 通过（mike-hyper Python 3.12）
- mDNS 广播进程独立跑通: sent=3, packet_bytes=277, matched_queries=1
