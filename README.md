# ReceiverHub

Windows 上的 GNSS 接收机管理平台。将串口和网口映射到 TCP，用本机网页查看多通道接收机的实时输出、使用情况和设备档案。支持一台管理电脑，以及一台可选的远端采集电脑。

[下载 Windows x64 免安装包](https://github.com/xdk677/receiver-hub/releases/latest) · [版本记录](CHANGELOG.md)

## 首次运行

1. 下载 Release 里的 `ReceiverHub-v1.0.0-windows-x64.zip`，完整解压到当前用户可写的文件夹。保留 exe、HTML 和示例 JSON 在同一目录。运行包自带 Python 运行环境。
2. 双击 `ReceiverHub.exe`。默认使用 [本机看板](http://127.0.0.1:18747/)。已有网桥在运行时，程序接入其 TCP 端口。独立部署时同时打开内置网桥窗口。新建网桥配置中的两个示例默认停用，已有配置沿用各通道的自动启动选项。
3. 首次运行会生成 `site.json`、`devices.json` 和独立的 32 字节 `pairing.key`。在网桥中编辑或添加串口、波特率、设备网口和 TCP 监听端口。网桥的转发配置保存在 Windows 用户目录的 `%APPDATA%\ByNavSerialLanBridge\devices.json`。
4. 将程序目录下的 `devices.json` 改成实际台账。网桥中的通道来源和端口须与台账对应。修改后重启 ReceiverHub。内置模式关闭网桥窗口即退出，外接模式使用看板底部“停止看板”。关闭浏览器标签后后台继续运行。
5. 在“设备档案”填写位置、型号、用途、接线、项目、负责人和使用限制。可用机架规划页核对三架容量。网页编辑的信息保存在 `settings.json`，按设备 ID 关联。

| 程序 | 运行位置 | 功能 |
| --- | --- | --- |
| ReceiverHub.exe | 管理电脑 | 网页、服务和可选的内置网桥 |
| SerialLanBridge-Hub.exe | 任一接收机所在电脑 | 独立运行网桥。相同端口只需运行一份网桥 |
| RackAgent.exe | 远端采集电脑 | 上报指定转发端口的 IPv4 客户端连接 |
| ReceiverCLI.exe | 管理电脑 | 查询、登记和释放，返回 JSON |

## 如何配置设备

[示例台账](devices.example.json) 中使用文档示例地址。单台接收机的多条通道写在同一个 `channels` 数组内。下例表示两条串口属于同一台接收机。

```json
[
  {
    "id": "receiver-a",
    "name": "A 架接收机",
    "host": "127.0.0.1",
    "channels": [
      {"port": 4200, "source": "COM4", "baud": 115200},
      {"port": 4201, "source": "COM5", "baud": 921600}
    ]
  }
]
```

- `id` 在台账内唯一。换位时保持 ID，替换设备时分配新 ID。可填写 `sn`、`board`、`version`，网页登记值优先。
- `host` 使用本机环回地址或站点配置里的远端 IPv4 地址。`port` 是网桥监听端口。每个主机加端口组合只能使用一次。
- 对网口设备，`source` 写上游的 `IP:端口`，`baud` 填 0。串口通道填写实际 COM 名和初始波特率。
- 看板的“待核对映射”表示本机网桥配置与台账来源有差异。“远端未监听”表示远端采集已连接，目标 TCP 端口未启动。

## 两台电脑的部署

编辑 [站点配置](site.example.json) 的本地副本 `site.json`。下表中的地址仅用于演示。

| 字段 | 示例 | 含义 |
| --- | --- | --- |
| central_ip | 192.0.2.10 | 管理电脑的局域网 IPv4 地址 |
| remote_ip | 192.0.2.20 | 远端电脑的局域网 IPv4 地址，空字符串表示单机 |
| remote_ports | [4200,4201] | 需要采集占用状态的远端网桥监听端口 |
| web_port | 18747 | 页面与 CLI 使用的本机端口，网页仅监听 127.0.0.1 |
| integrated_bridge | true | 无现有网桥时启动内置界面。专用管理电脑可设为 false |
| analysis_dir | 空字符串 | 可选数据分析工具的完整目录。Windows 路径可使用正斜杠 |

1. 在管理电脑的台账中增加远端设备，重启管理程序。
2. 通过受控方式把管理电脑上的 `site.json`、`pairing.key` 和 `RackAgent.exe` 放入远端电脑的同一目录。配对密钥由管理电脑生成，升级时应保留。独立网桥可以放在远端的另一个目录运行。
3. 在远端启动网桥，确认相应端口已监听，然后运行 RackAgent。采集窗口显示 UDP OK 或 TCP OK 时，查看管理端最近上报时间。Ctrl+C 退出采集。
4. 主路径为远端每 2 秒发往管理电脑 UDP 18748 的签名上报。备用路径为管理电脑向远端 TCP 18749 发起验证请求。连续 7 秒没有可用上报时，未登记的远端设备占用状态变为未知。NO ACK 时核对 IP、两端密钥、网络策略和时钟，UDP 允许 30 秒偏差。

管理页仅供本机用户使用。原始转发端口允许客户端双向收发，按实际需要选择监听网卡和访问范围。采集签名用于验证上报来源，数据传输使用局域网。

## 使用与自动化

设备任一路最近 6 秒有数据即计在线。可分配的空闲设备要求全部通道有数据、没有登记和外部 TCP 连接、占用信息有效、实测 SN 与登记无冲突。额外 TCP 连接和手动登记都会显示使用中，客户端 IP 仅表示连接来源。登记用于协调使用，通过转发端口直连的程序仍能访问设备。

```powershell
.\ReceiverCLI.exe list
.\ReceiverCLI.exe free
.\ReceiverCLI.exe free --search 静态
.\ReceiverCLI.exe claim receiver-a --owner 张三
.\ReceiverCLI.exe release receiver-a --owner 张三
```

给本机 AI 助手的指令示例为“查询用途包含静态的空闲接收机，按设备 ID 登记一台给张三，返回接入地址”。助手可在安装目录执行上面的 CLI，读取 JSON。登记前重新核对占用和版本，发生冲突时退出码非零，重新查询再选择。释放时使用登记人的姓名。登记姓名是用户自行填写的标识。

## 报文与分析

- 串口自动波特率支持 NMEA、RTCM3、北云 AA 44 12 长帧及 AA 44 13 短帧。网桥可在客户端退出后执行版本和板卡查询。看板也提供兼容设备的网口查询入口，使用 LOG VERSION 与 SETBOARDINFO。
- “报文明细”汇总最近 15 秒的帧数、频率、流量与占比。保留消息 ID，按长短帧区分相同 ID。实时文本按报文名统计。
- 可选的 KB-00115 使用本机安装的完整应用包。将 `analysis_dir` 指到包含 `msg_ana_multi_process.exe` 与 `_internal` 的目录。默认尝试桌面下的“自制小工具/KB-00115_01_数据分析应用包”。字段表来自该包，缺少时仍显示原始帧 ID。
- “分析最近数据”将该通道最近 15 秒、最多 8 MiB 数据写入 `samples`，在分析工具中点击执行生成 MAT。样本可能从半帧开始。原始数据和外部工具留在本机。

## 项目构建

Windows x64、Python 3.12。建议使用独立环境。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe launcher.py
.\.venv\Scripts\python.exe build.py
```

关闭测试窗口后再执行打包命令。产物在 `dist`，使用 `Get-FileHash -Algorithm SHA256` 与 `SHA256SUMS.txt` 核对。构建脚本只打包程序、页面、示例配置和文档。更新时从旧目录迁移 `site.json`、`devices.json`、`settings.json`、`pairing.key`，并保留需要的样本。旧试用版升级还需要按本机实际地址填写站点配置，远端同步新版采集端和配对文件。

网桥模块基于 [Serial LAN Bridge 1.2.0 · b5d98f9](https://github.com/xdk677/serial-lan-bridge/tree/b5d98f9) 集成。
