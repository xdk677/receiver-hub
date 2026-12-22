# ReceiverHub

Windows 上的 GNSS 接收机管理平台。将串口和网口映射到 TCP，用本机网页查看多通道接收机的实时输出、使用情况和设备档案。支持一台管理电脑，以及一台可选的远端采集电脑。

[下载 Windows x64 免安装包](https://github.com/xdk677/receiver-hub/releases/latest) · [版本记录](CHANGELOG.md)

## 首次运行

1. 下载 Release 里的 `ReceiverHub-v1.1.0-windows-x64.zip`，完整解压到当前用户可写的文件夹。保留 exe、HTML 和示例 JSON 在同一目录。运行包自带 Python 运行环境。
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

## 网页添加与自动扫描

在管理页选择 **添加设备 / 自动扫描**。本机读取当前 Windows 用户的 SerialLanBridge 映射。要增加采集电脑，先在管理端的 `site.json` 填好 `central_ip` 并重启。点击登记电脑，填写其局域网 IPv4 地址，再选择生成配对包。把 `private-agents` 中对应的 ZIP 私下复制到该电脑，解压并在网桥同一 Windows 用户下启动 RackAgent.exe。同一电脑只运行一个采集端。配对包包含站点密钥，切勿公开。

采集程序每 2 秒报告网桥配置及连接，添加窗口每 3 秒更新。选择发现的未登记通道，填写名称和架位后确认。多个端口属于同一台接收机时一起选择。已有设备通过重新绑定调整通道。也可手动输入来源、TCP 监听端口和波特率，网口填 0。未配置的 IP 和端口不会被探测。旧版采集程序可继续报告占用，自动发现需新版配对包。检测到映射消失后暂停分配，等管理员重新绑定或确认下架。

## 固件、客户与资产履历

在设备资产库更新客户、项目、用途和版本。换固件后，可在空闲时主动查询版本和 SN，或手动更新。识别到同一 SN 的版本变化会提示确认项目。实测 SN 不同时核对设备并使用更换设备，原档案留存。下架、送修、报废后从实时看板移出，仍可按状态查询。维修完成后重新绑定，报废为终态。全部变更履历支持日期和文本筛选。操作人字段是记录信息，不提供身份认证。首次升级无法重建未记录的历史。

## 局域网只读看板

默认关闭。将 `site.json` 的 `central_ip` 设为本机局域网地址并设置 `lan_readonly` 为 true，重启后访问该 IP 的 web_port。只有管理地址所在 /24 范围可访问。访问码在本机 `lan-access.key`，私下提供给查看人。仅显示设备名称、架位、通道及状态。名称中如含客户名也会显示。HTTP 明文只适用于可信隔离内网，不要映射到公网。管理员操作、API、档案及停止功能只在本机开放。若需更换访问码，停止程序后移走该文件，重启自动生成。

## 持续运行与恢复

- 管理端 `/health` 返回运行时长、采样延迟、通道数及各采集端新鲜度。采样延迟 6 秒或远端超过 7 秒未上报时禁止自动分配。断连重试最多间隔 20 秒。看板隐藏时降低刷新频率。
- 异常退出守护可选用 PowerShell 运行同目录 `WatchHub.ps1` 代替直接启动。保留脚本进程，非零退出后按 5 至 120 秒退避重启，正常退出即停止。无响应需监控健康接口后人工检查。可设 `quiet_start` 为 true 禁止自动打开浏览器。程序不会更改系统开机启动或休眠策略。
- 台账以临时文件原子替换，`settings.bak` 为上一次保存前的副本。恢复前停止程序，备份现场目录，再复制该副本为 `settings.json`。同时备份 stations.json、site.json、devices.json、pairing.key、lan-access.key。监控异常日志轮转保留三份，每份约 1 MiB。手动导出的 samples 和履历需自行归档。
- 新版网桥对带校验的 NMEA、#/% ASCII、RTCM3、AA4412、AA4413 采样。先试当前速率，再优先尝试候选中的常用速率。慢速复扫覆盖 1 Hz，半帧延时最多 2.5 秒。客户端写入会中断被动扫描。无有效数据时回退重试。独立运行的旧网桥需在空闲时升级，管理页无法修改旧程序的识别算法。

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
| web_port | 18747 | 页面与 CLI 使用的本机端口，管理页仅监听 127.0.0.1 |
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
- “分析最近数据”将该通道最近 15 秒、最多 2 MiB 数据写入 `samples`，在分析工具中点击执行生成 MAT。样本可能从半帧开始。原始数据和外部工具留在本机。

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
