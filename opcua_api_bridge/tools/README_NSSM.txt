NSSM 2.24 (nssm.exe) — 随仓库分发，供 install_service_v1_8.ps1 注册 Windows 服务使用。

来源：https://github.com/kirillkovalenko/nssm （官网 https://nssm.cc/）
许可证：Public Domain（公有领域）
原文：NSSM is public domain. You may unconditionally use it and/or its source code for any purpose you wish.

文件：nssm.exe，SHA256 f689ee9af94b00e9e3f0bb072b34caaf207f32dcb4f5782fc9ca351df9a06c97，331264 字节。
未修改原始二进制。
架构：64-bit (x64, PE Machine=0x8664)，仅适用于 64 位 Windows。32 位或 ARM64 机器需自行获取对应架构版本，并在安装脚本传 -NssmExe 指向新文件。判断方法：echo %PROCESSOR_ARCHITECTURE%（AMD64=可用）。
