# WSL2 启动、停止与重启操作手册

本机的 Ubuntu 发行版是 `PLE-Ubuntu-Minimal`，位于 Windows 的 `E:\WSL\PLE-Ubuntu-Minimal`。日常使用 Linux 用户 `ple`，Xshell 会话名为 `PLE-WSL`，连接地址为 `127.0.0.1:2222`。

## 命令速查

| 想做什么 | 在哪里执行 | 命令或操作 | 成功标志 |
|---|---|---|---|
| 查看状态 | Windows PowerShell | `wsl.exe --list --verbose` | 找到发行版名称，`VERSION` 为 `2` |
| 启动并等待 Xshell 登录 | Windows PowerShell | `wsl.exe -d PLE-Ubuntu-Minimal -u ple --cd /home/ple` | 进入 Ubuntu 提示符，保持该窗口打开 |
| 停止本发行版 | 另一个 Windows PowerShell 窗口 | `wsl.exe --terminate PLE-Ubuntu-Minimal` | 再查状态为 `Stopped` |
| 重启并验收 | PowerShell，然后 Xshell | 依次执行下面的“停止”和“启动”，再用 `PLE-WSL` 登录 | 出现过 `Stopped`，重新启动后能登录并执行命令 |

## 1. 启动 WSL2，等待登录

在 **Windows PowerShell** 查看当前状态。

```powershell
wsl.exe --list --verbose
```

如果显示 `Stopped`，下面的命令会启动发行版。如果已经是 `Running`，同一命令会进入现有实例。命令明确指定了用户和目录。

```powershell
wsl.exe -d PLE-Ubuntu-Minimal -u ple --cd /home/ple
```

此时窗口已经进入 **WSL Bash**。核对当前身份、目录和 SSH 服务。

```bash
id -un
pwd
systemctl is-active ssh
```

三行预期分别返回 `ple`、`/home/ple`、`active`。保持这个窗口停留在 Bash 提示符，即可等待 Xshell 连接。后面的 Windows 命令请在另一个 PowerShell 窗口执行。

## 2. 用 Xshell 登录并验证

打开 **Xshell → 会话 → PLE-WSL → 连接**。会话配置为 SSH、主机 `127.0.0.1`、端口 `2222`、用户名 `ple`、认证方式 `Public Key`，使用已有的 `id_ed25519` 用户密钥。若弹出私钥口令提示，在 Xshell 本地输入。

首次连接提示确认服务器身份时，可在已打开的 **WSL Bash** 中查看主机公钥指纹。按客户端提示的算法选择对应命令，确认 SHA-256 指纹一致后接受。

```bash
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
ssh-keygen -lf /etc/ssh/ssh_host_ecdsa_key.pub
ssh-keygen -lf /etc/ssh/ssh_host_rsa_key.pub
```

在 **Xshell 登录后的远程终端** 执行以下两行。看到 `ple` 和 `/home/ple` 即已验证真实登录。

```bash
id -un
pwd
```

也可以从 **Windows PowerShell** 用系统自带的 OpenSSH 做同样的验证。命令执行完会自动断开，再运行一次即可验证重连。

```powershell
ssh.exe -p 2222 -i "$env:USERPROFILE\.ssh\id_ed25519" ple@127.0.0.1 "id -un && pwd"
```

## 3. 停止 WSL2

**停止发行版会断开所有连到它的 SSH 会话，并终止其中的进程，包括正在进行的评测。** 如果状态已经是 `Stopped`，无需进入 Ubuntu。

1. 在当前 **WSL Bash 或 Xshell** 保存工作。若正在做比赛题，查看本机运行记录和容器列表。存在进行中的付费实跑时，等它得到正式结果并核对交付包后再停止。

   ```bash
   python3 -B /mnt/e/WSL/ple-runs/deepseek-round-01/status_round.py
   docker ps --format 'table {{.Names}}\t{{.Status}}'
   ```

2. 确认作业已结束、所需文件已保存，并停止自己在前台启动的模型代理。在 **WSL Bash** 请求将已写入的数据同步到磁盘，等命令返回提示符。

   ```bash
   sync
   ```

3. 在 **Windows PowerShell** 终止本发行版，再查看状态。

   ```powershell
   wsl.exe --terminate PLE-Ubuntu-Minimal
   wsl.exe --list --verbose
   ```

   验收时应看到 `PLE-Ubuntu-Minimal    Stopped    2`。若状态仍在变化，稍等片刻再查询。检查停止状态只需列出发行版；执行 `wsl.exe -d PLE-Ubuntu-Minimal ...` 会把它重新启动。

**全部停止的场景。** 只有明确要关闭所有 WSL 发行版及 WSL2 虚拟机时，才在 PowerShell 执行 `wsl.exe --shutdown`。日常管理这台 Ubuntu 使用上面的 `--terminate` 即可。

## 4. 重启并确认还能登录

1. 完成第 3 节，亲眼确认状态变为 `Stopped`。若一开始已停止，直接做下一步。
2. 在 **Windows PowerShell** 启动，并保留打开的 Bash 窗口。

   ```powershell
   wsl.exe -d PLE-Ubuntu-Minimal -u ple --cd /home/ple
   ```

3. 在**第二个 PowerShell 窗口**核对状态与端口。预期分别为 `Running`、`True`。

   ```powershell
   wsl.exe --list --verbose
   Test-NetConnection -ComputerName 127.0.0.1 -Port 2222 -InformationLevel Quiet
   ```

4. 打开 Xshell 的 `PLE-WSL`，执行第 2 节的 `id -un` 和 `pwd`。在 Xshell 输入 `exit` 断开，再连接一次并重复两条命令。**两次都返回正确的用户和目录，才完成登录验收。**

## 5. 常见故障

| 现象 | 处理 |
|---|---|
| Xshell 提示连接被拒绝，或端口检测返回 `False` | 先确认发行版是 `Running`。在本地 WSL Bash 执行 `systemctl status ssh --no-pager`；如果显示 `inactive`，执行 `sudo systemctl start ssh`，再测试端口。 |
| 端口通，但公钥认证失败 | 在 Xshell 核对端口 `2222`、用户 `ple` 和原来的用户密钥。可在本地 WSL Bash 执行 `sudo journalctl -u ssh -n 20 --no-pager`，对照本次连接时间查看认证记录。 |
| 启动时提示 `Failed to start the systemd user session` | 本机曾在出现此提示时仍可正常 SSH 登录。先用 `systemctl is-active ssh` 和一次真实登录确认 SSH 状态；用户级服务的报错可用 `systemctl status user@1000.service --no-pager` 单独查看。 |
| E 盘掉线，出现 `Input/output error` 或 `Read-only file system` | **先抢救仍可读取的交付物，再终止 WSL。** 检查 `findmnt -no SOURCE,FSTYPE,OPTIONS -T /home/ple`。把仍可读的 ZIP、运行记录和哈希复制到可用的独立存储，复读副本核对哈希。容器内可能保有唯一的交卷，重启会失去当前进程。待 Windows 能稳定读取 E 盘后再按第 4 节启动，并核对挂载选项为 `rw`。 |

比赛评测的运行记录和交付物位置见[机房评测手册](hall-a-wsl2-evaluation.md)和[电气评测手册](mv-study-wsl2-evaluation.md)。
