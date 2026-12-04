# 机房题：一条命令从头做题并取得官方评分

## 直接运行

在 **Xshell 的 PLE-WSL 会话**以 `ple` 登录，在任意目录执行下面这行。它会使用智谱 **GLM‑5.4** 从原始题目开始做题。

```bash
~/ple-run hall
```

等到终端打印本题的**官方分数和交付物路径**。交付文件名为 `solution.py`。要同时安排机房和电气，请仅执行一次 `~/ple-run both`，它会先机房、后电气；每题都有自己的空白智能体会话和官方输出目录。

## 这条命令做了什么

1. 找到本机 `~/src/physical-engineerings-last-exam` 的已发布 `main` 源码，检查 Git 提交、官方工具、Docker、原始题目和计费代理。机房与电气使用同一份参赛镜像。本题的专用功能来自合并前的提交 `d9ffc5f`。
2. 在 `~/ple-runs/fresh/` 下建立本次独立运行，获取串行锁并分配用量标签。模型只接收本轮任务和工具。智谱密钥由宿主读取，输入、输出 token 及请求数按提供方分别记录。
3. 将官方工具 `eval/run.py` 指向 `main` 参赛目录和题号 `data-hall-mep-routing`，用 `--trials 1 --attempts 1 --no-export` 启动。智能体只读取本轮原始资料并在任务容器里写交付文件。官方工具接管交卷并调用这道题的程序评分器。
4. 按该题的 `measured` 标记、验证器原始分和本轮工件清单整理结果。终端显示该题分数、请求数、估算费用以及保存位置。正式零分属于完成测量；基础设施故障会中断批次，已抢救的快照另行标注。

以下章节用于查看题目实现、人工复核和故障排查。日常运行只需要上面的一条命令。[WSL2 启动与 Xshell 登录](wsl2-start-stop-restart.md)

### 手动切换模型

**运行进度与输出预算。** GLM 的常规作答和交付修复使用 `high` 推理强度。上下文窗口为 512,000 token；每次回答的输出预算为 32,768 token，Pi 和宿主代理采用同一数值。发生截断且声明文件缺失时，智能体会收到一次小步落盘提示；截断产生的不完整工具参数不会被执行。长跑期间终端定期报告本地用量和备份状态，正式成绩在官方评分结束后显示。

默认配置从 Windows 的 `C:\Users\aaaal\.claude\settings.json.zhipu` 读取凭据，实际模型固定为 `glm-5.4`。配置文件中 Claude Code 的默认选择只影响该客户端。智谱配额或模型权限不足时，本轮会报告原因。没有可核实的按次价格时，金额显示为未知。

需要与历史 DeepSeek 方案对照时，可单独执行 `~/ple-run hall --provider deepseek`。账户来源、模型声明、构建标识和用量随该次结果一并记录。正式比赛使用比赛允许的 `google-cloud/<id>` 模型；本页的个人账户用于本地评测。[官方工具的模型说明](https://github.com/google-research/ple/blob/5cf736f8b6e6f28eea71cae52de0c3bedaa88fa2/docs/models.md) · [智谱编程工具和服务端点](https://docs.bigmodel.cn/cn/coding-plan/tool/others)

## 机房的输入与交付位置

本次固定的题集版本是 `9ca4de831267dd81750f958c6c6c58df6407104b`，官方工具版本是 `5cf736f8b6e6f28eea71cae52de0c3bedaa88fa2`。在 WSL 中查看机房题目的本地副本。以下命令只读取题面与文件名。

```bash
task_root="$HOME/.cache/ple-pilots/9ca4de831267dd81750f958c6c6c58df6407104b/tasks/data-hall-mep-routing"
project="$task_root/environment/filesystem/dc_model__hall_seed000_d000__mep_routing"
cat "$task_root/instruction.md"
ls -1 "$project/input"
ls -l "$project/output/solution.py"
```

原题提供七张 PNG 和一个起始脚本。正式运行时，让智能体在**本轮任务工作区**的 `output/solution.py` 保存完整答案。上面的缓存副本留作下一次干净起点。评分器会自行执行脚本。只在对话中给出代码、只生成 `model.ifc`，或仅改了宿主机缓存，都不能交付本轮要求的脚本。[原始任务与历史运行版本核对](../../../WSL/ple-runs/deepseek-round-01/fresh-hall-inputs.json)

| 图纸 | 要读出的信息 | 在模型中交叉核对 |
|---|---|---|
| A-101 设备平面 | 机房边界、轴网、机柜排和设备位置 | 与 A-601 对照设备编号、外形与朝向 |
| A-301 建筑剖面 | 完成地面、架空地板、板底和天花标高 | 将设备和各层路径换算到同一高程基准 |
| A-601 机柜表 | 机柜类型、尺寸、排布依据 | 量取实体尺寸，检查围绕占地中心旋转后的面向 |
| A-602 围护与通道详图 | 截面、支承和安装净空 | 检查桥架与母线横竖尺寸、地板下可用空间 |
| M-101 冷冻水 | 入口、供回水要求、保温与冷却设备 | 分开保留供回系统，逐台检查外围及排内 CRAH |
| E-101 配电 | 电气入口、PDU 及与桥架的分隔 | 把入口绑定到图上可校准的位置，量实体间净距 |
| F-101 喷淋 | 喷头布置，包括围护内部 | 与建筑剖面核对溅水盘标高及下方障碍 |

## 从图纸构造模型

1. **建立共同坐标。** 用平面中的已标尺寸标定比例与轴向，结合剖面固定零高程。记录每个入口的图号、基准和量取方法。原图只确定平面坐标时，让布线路由在允许的标高带内选层。把完整的三维入口锁死在猜测高度，会让本可行的路线失去解。
2. **先完成协调背景。** 建好楼层、柱、墙、架空地板、机柜、围护、PDU、CRAH 和喷淋头，再规划路线。模型采用毫米，使用 IfcOpenShell 的 SI 放置矩阵接口时平移量为米。剖面点按题面使用二维坐标。从重新打开的 IFC 测一次代表性机柜宽度、排距及设备标高，可及早发现千倍单位误差。
3. **按真实外包尺寸分层布线。** 桥架、母线、冷水各自从图示入口出发，每次改变方向或层位均分段。M-101 图示供水与回水须保留独立服务身份和管体。查碰使用保温外径和实际箱体。题面要求桥架与母线至少在一个轴上相隔 300 mm、架空区域净高至少 2600 mm、喷头溅水盘下保持 460 mm。另查喷头附近的障碍规则，以及 PDU 上方 1800 mm 专用空间内的冷水管。按 A-301/A-602 的实际边界检查地板下路径。
4. **在有体积的模型上验证服务覆盖。** 每一排都要在 2500 mm 服务范围内获得至少 80% 的纵向覆盖，冷冻水还要到达每台 CRAH。分别核对每个原生系统从入口到末端的连通分量、接头实体、相接端面和端口。弯头占用实际转弯空间，三通须有可接的三端。水平和竖向定位尺寸用于放线。直段材料计量止于真实端面，弯段按实际轴线计量。
5. **写出独立生成器。** 将本轮读图得到的事实固化在脚本里，接受 `sys.argv[1]` 指定的 IFC 路径，省略参数时输出 `output/model.ifc`。原题限定 IfcOpenShell 0.8.4 和 NumPy，脚本须在 300 秒内无网络、无图纸回读地完成。输出后重新用 IfcOpenShell 打开文件并执行 EXPRESS 校验。

`inspect_drawing_regions` 的工具说明直接列出可用原图与尺寸。智能体可用一次调用读取最多四个局部，每幅返回图均带原图像素范围、尺寸和来源哈希，适合一起核对平面、剖面和设备表。

`declare_drawn_inlets` 固定本轮原图证据支持的入口。`plan_ifc_networks` 规划线路，`construct_ifc_elbow` 构造实物弯头，`audit_ifc_routes` 复核模型。`generate_ifc_from_scenes` 接受智能体根据本轮图纸写出的背景与布线场景，生成并核验自包含脚本。若两次模型只在新建 IFC GUID 上不同，可用 `stabilize_ifc_generator_ids` 复核该原因并验证修正。图纸数据仍须从当前任务取得。[工具注册与真实 Pi 回环验证](../../../WSL/ple-runs/deepseek-round-01/geometry-analysis/automatic-source-tiers/candidate-attestation.json)

## 手工复核本轮成绩与工件

在下面的 WSL Bash 命令中，将第一行填为新入口打印的本题 `official` 目录。也可以把整段跳过，直接看一键入口的打印结果。

```bash
RUN="$HOME/ple-runs/fresh/<本次批次>/hall/official"
TASK=data-hall-mep-routing
ROUND="$HOME/ple-runs/deepseek-round-01"
KIT="$HOME/src/ple-tools"
ENTRY="$HOME/src/physical-engineerings-last-exam"
TASKS="$HOME/.cache/ple-pilots/9ca4de831267dd81750f958c6c6c58df6407104b/tasks"
LABEL=hall
```

若想练习核对**历史正式记录**，在同一窗口改用下面的样本目录。它和本轮的成绩分别记录。

```bash
RUN="$ROUND/hall-geometry/run-02"
```

| 位置 | 用途 |
|---|---|
| `$RUN/results.json` | 从 `tasks` 中按完整题号选行。先看 `measured`、`kind`、`status`，再读 `score`、`seconds` 与 `trial`。`measured: true` 加 `score: 0` 是一次已评分的零分。 |
| `$RUN/<trial>/verifier/` | 根据 `trial` 字段定位当前尝试的验证器原始输出。机房以 `reward.json` 的 `reward` 查看原始分，`metrics.json` 中的 `exec_status`、`gates`、`clash_count` 和 `routed_length` 用于解释原因。 |
| `$RUN/artifacts/manifest.json` | 将任务 ID 对应到本轮捕获的文件路径和 Git blob 摘要。数据文件在 `$RUN/artifacts/<题号>/files/` 下。 |
| `/mnt/e/WSL/ple-runs/deepseek-round-01/efficiency.json` | 本机整理的请求、耗时和估算费用。不同时间段比成本时可用 `same_rate_peak_cny_confirmed` 的同费率口径。API 费用和题内工程造价分别统计。 |

下面只读指定运行，不会重启智能体。预期找到本题唯一的一行。正式运行缺少 `results.json` 或 `measured` 为假时，保留“未测得”的结论。不要拿控制台退出码、空值或某个旧文件代作成绩。

```bash
python3 - "$RUN" "$TASK" <<'PY'
import json, pathlib, sys
run = pathlib.Path(sys.argv[1])
task = sys.argv[2]
def read(p):
    return json.loads(p.read_bytes()) if p.is_file() else {}
if not (run / "results.json").is_file():
    raise SystemExit("这轮没有 results.json，无法登记完整自主成绩")
result = read(run / "results.json")
print("参赛目录", result.get("submission_dir"), "模型", result.get("model"), "题目目录", result.get("tasks_dir"))
if result.get("artifacts"):
    raise SystemExit("这是已有工件的复评分；请在复评目录中单独登记")
hits = [r for r in result["tasks"] if r["id"] == task]
if len(hits) != 1:
    raise SystemExit(f"本题结果条数为 {len(hits)}，请核对 RUN 和 TASK")
r = hits[0]
print({k: r.get(k) for k in ("id", "measured", "kind", "status", "score", "seconds", "trial")})
if r.get("measured") is not True or not r.get("trial"):
    raise SystemExit("该记录尚无可归属的完整实测结果")
v = run / r["trial"] / "verifier"
print("verifier:", v)
m = read(v / "metrics.json")
reward = read(v / "reward.json").get("reward")
print("官方原始分", reward, "执行状态", m.get("exec_status"))
print("硬碰撞", m.get("clash_count"), "分门槛结果", m.get("gates"))
print("中心线计长", m.get("routed_length"))
if reward is None:
    raise SystemExit("缺少机房原始 reward，请查看验证日志")
PY
```

接着校验官方捕获的文件。清单中的 40 位摘要按 Git blob 算法计算。对文件内容直接做一次 SHA-1 会得到不同的值。下段计算同时验证清单，输出绝对路径，并将它放入 `ARTIFACT` 供后续检查使用。

```bash
ARTIFACT=$(python3 - "$RUN" "$TASK" <<'PY'
import hashlib, json, pathlib, sys
run, task = pathlib.Path(sys.argv[1]), sys.argv[2]
manifest = json.loads((run / "artifacts/manifest.json").read_bytes())
files = manifest["tasks"][task]["files"]
matches = [n for n in files if n.endswith("/output/solution.py")]
if len(matches) != 1:
    raise SystemExit("未导出唯一的 output/solution.py，请看本轮交付检查日志")
name = matches[0]
root = run / "artifacts" / task / "files"
f = (root / name).resolve()
if not f.is_relative_to(root.resolve()) or not f.is_file():
    raise SystemExit("清单没有对应的常规文件")
data = f.read_bytes()
digest = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
if digest != files[name]:
    raise SystemExit("导出文件与官方清单不一致")
print(f)
PY
)
if test -f "$ARTIFACT"; then
  printf '本轮交卷 %s\n' "$ARTIFACT"
  sha256sum "$ARTIFACT"
fi
```

### 选择复查方式

| 手上有什么 | 操作和成绩口径 |
|---|---|
| 原题、参赛源码和模型服务 | 首页的一键入口从头做题。得到完整的 `measured: true` 记录后才登记为本版本自主成绩。 |
| 已完成的运行，Kit 明确记录 `kind: "grader failed"` 的可重评项 | 在 `$KIT` 下执行 `.venv/bin/python -B eval/run.py --regrade "$RUN" --tasks-dir "$TASKS"`。该命令可**更新原运行记录**。工具按已保存的 trial 检查资格。这两道程序评分题的已测零分、普通检查失败或整机掉盘均不能靠该开关续跑智能体。 |
| 有完整官方导出目录，要重验固定工件 | 使用 `--artifacts` 模式。它接收带 `submission.yaml` 和 `artifacts/manifest.json` 的参赛目录。先把**这轮**的工件放入单独目录，再选本题。此路径会跑评分器，两道题都无需评委模型。 |
| 只有从中断容器取出的单个文件，或手动修订的作品 | 保存文件、来源、时间和 SHA-256，用本题后文的隔离回放。单独登记快照分或诊断分。正常启动记录、正式成果清单和新模型会话不能通过事后补写获得。 |

有完整 `$RUN/artifacts/` 时，下例在独立目录中复评。`--no-export` 的实跑没有把本次文件写回参赛目录，直接指向旧 checkout 的 `artifacts/` 可能读到较早的作品。复评分与原实跑分别存放。

```bash
(
  set -e
  test -s "$RUN/artifacts/manifest.json"
  replay_root=$(mktemp -d "$ROUND/replay-hall-express-XXXXXXXX")
  mkdir "$replay_root/entry"
  cp "$ENTRY/submission.yaml" "$replay_root/entry/submission.yaml"
  cp -a "$RUN/artifacts" "$replay_root/entry/artifacts"
  cd "$KIT"
  .venv/bin/python -B eval/run.py --artifacts "$replay_root/entry" \
    --tasks-dir "$TASKS" --tasks "$TASK" --trials 1 --attempts 1 \
    --out "$replay_root/result"
  printf '工件复评目录 %s\n' "$replay_root/result"
)
```

如遇 `Read-only file system`、`I/O error` 或 Docker 在运行中失联，先保留已产生的工件、启动记录和账本，记录最后一次写入时间。仍能读到的交卷应先复制到可用的独立存储并核对哈希，再考虑重启 WSL。恢复后先验证文件系统可读写、Docker 可用。用救回的原样文件评分不再调用解题模型。

## 用同一交付脚本独立生成两次

“手工复核本轮成绩与工件”一节的 `ARTIFACT` 是已按官方清单验过哈希的脚本。以下命令沿用该变量，在同一 WSL Bash 终端执行。本机任务镜像已在 `/app/files` 内置原图，`/filesystem` 也指向该目录。命令用空的只读临时文件系统覆盖它，禁用网络，并为每次执行提供独立输出目录。

```bash
submitted=${ARTIFACT:?请先完成本轮工件清单校验}
image=plebench-task-data-hall-mep-routing:c80baa65a00c2877afdc
docker image inspect "$image" --format '{{.Id}}'
scratch=$(mktemp -d)
for copy in first second; do
  mkdir "$scratch/$copy"
  docker run --rm --pull=never --network none --user "$(id -u):$(id -g)" \
    --tmpfs /app/files:ro,nosuid,nodev,noexec,size=1m \
    --mount "type=bind,src=$submitted,dst=/candidate.py,readonly" \
    --mount "type=bind,src=$scratch/$copy,dst=/out" \
    --workdir /out --entrypoint timeout "$image" 300 python3 /candidate.py /out/model.ifc || break
done
sha256sum "$scratch/first/model.ifc" "$scratch/second/model.ifc"
cmp "$scratch/first/model.ifc" "$scratch/second/model.ifc"
```

检查脚本和两次运行的退出状态。哈希相同只证明此处两次输出一致。用实际 IFC 文件做结构校验，确保模型含有期望的服务和实体。

```bash
docker run --rm -i --pull=never --network none \
  --mount "type=bind,src=$scratch/first,dst=/out,readonly" \
  --entrypoint python3 "$image" - <<'PY'
import ifcopenshell
import ifcopenshell.validate as validation

path = "/out/model.ifc"
model = ifcopenshell.open(path)
log = validation.json_logger()
validation.validate(path, log, express_rules=True)
errors = [issue for issue in log.statements if issue["level"] == "error"]
print("Schema", model.schema, "EXPRESS errors", len(errors))
for entity in ("IfcDistributionSystem", "IfcFlowSegment", "IfcFlowFitting", "IfcDistributionPort"):
    print(entity, len(model.by_type(entity)))
for issue in errors[:5]:
    print(issue.get("attribute"), issue.get("message"))
raise SystemExit(model.schema != "IFC4" or bool(errors))
PY
```

## 历史版本的自主成绩与工程回放

按题面顺序，先检查 IFC 结构与模式，再检查硬碰撞和服务连通性。任何一道门槛失败都会得 0。全部通过后，主分为 `compliance × min(1, L_opt / L_yours)`，其中 `compliance` 是规则合规程度，长度项按评测器量得的线路总长与参考长度比较，最多为 1。例如拿到 `ERR_CONNECTIVITY` 时，应先从 `gates` 看哪条服务断开、哪一排未覆盖。只缩短线路不会消除这个零分。

| 已完成的自主实跑 | 官方结果 | 工件核对 |
|---|---|---|
| `hall-control/run-02` | 0，`ERR_NO_SUBMISSION` | 未收集到新交付脚本 |
| `hall-review/run-01`、`hall-fix/run-01` | 各 0，`ERR_CLASH` | 均交出了生成器，在硬碰撞检查时失败 |
| `hall-geometry/run-02` | 0，`ERR_VALIDATE` | 交出脚本。原生校验定位到 18 个失去归属的 Axis 形状表示 |

一轮合格的 fresh 评测从新的任务工作区开始，智能体仅收到本轮题面和原图。核对任务 ID、已测标记、完整精度原始分数和本轮交付清单。保留发起时间、模型、入口提交、镜像与任务版本，以便将成绩对应到同一份脚本。正式资格线按完整精度比较。[自主结果汇总](../../../WSL/ple-runs/deepseek-round-01/fresh-scores.json)

若只想复查**已经冻结的旧脚本**，可以使用下面的无模型工程回放。示例检验 `hall-geometry/run-02` 原始提交。`--parent-run` 须指向已有正式结果及工件清单的 Linux 目录，挂载的验证器镜像与官方任务测试也必须仍在本机。工具会在 `geometry-analysis/replays/` 创建带时间戳的独立目录。检查 `provenance.json` 中的原脚本和候选哈希，再读 `summary.json` 的 `kind`、`measured`、`reward`、`exec_status` 和 `gates`。

```bash
diag=/mnt/e/WSL/ple-runs/deepseek-round-01/geometry-analysis
run="$HOME/ple-runs/deepseek-round-01/hall-geometry/run-02"
python3 "$diag/replay_hall.py" --parent-run "$run" --label hall-original-check
```

比较独立修正时，在同一命令加 `--variant /absolute/path/to/revised/solution.py` 并更换标签。回放检查旧解，归入工程诊断。既往 **0.9438596491** 的记录使用单条代表性水路。后来一份含四个原生服务的分支方案虽通过原生检查，官方仍判电气线路断开。另一处分解对照在 12 个转角保留实际圆弧、端口、完整转向体积及共同端面，零硬碰撞、六排与 22 台设备都覆盖，官方仍将桥架、母线各分为七段。[历史高分的来源与局限](<../../../WSL/ple-runs/deepseek-round-01/geometry-analysis/Hall A - diagnostic findings.md>) · [四系统回放](../../../WSL/ple-runs/deepseek-round-01/geometry-analysis/automatic-source-tiers/branched-coverage/official-replay.json) · [转角对照](../../../WSL/ple-runs/deepseek-round-01/geometry-analysis/coordination-half-housings/official-comparison.json)

## 机房故障定位

| 现象 | 优先核对 |
|---|---|
| 历史 `trial.py hall-express` 未启动 | 本机 `trial.py` 要求提交、干净工作树、镜像和 `preflight/express-delivery-trial.json` 一致，还要求关联候选已有**正分**的已测离线工程回放。同一标签已有正式成绩时也会拒绝重复启动。该入口只接受预定义标签。可在对应代码中查看检查条件。[本机运行入口](../../../WSL/ple-runs/deepseek-round-01/trial.py) |
| `ERR_NO_SUBMISSION` | 核对任务工作区、实际文件名与工件清单。对比起始脚本和交付脚本的 SHA-256，检查智能体是否实际调用了写入工具。 |
| `ERR_VALIDATE` | 查看首个 EXPRESS 规则及实体。更换几何表示后，检查旧表示是否仍有产品、形状或映射归属。只处理确定失去归属的对象，同时保留已连接端口与真实几何。 |
| `ERR_CLASH` | 先核对双方类别、坐标系、单位、实际外包尺寸与穿透深度。区分共面接触与大于 2 mm 的实体重叠。墙体资料只确定内表面时，记录墙厚未知及所用边界。 |
| `ERR_CONNECTIVITY` | 分开核对图纸入口、逐排覆盖和未到达的设备清单，再查每个网络的分量。检查端口是否属于正确的原生系统、端面是否真实接触，以及曲线长度是否正确计量。供水和回水可共用走廊，但须分别连通。 |
| 两次 IFC 哈希不同 | 对比生成文件的时间戳、输出路径引用、实体顺序与 GUID。先排除真实几何差异，修复后再跑两次并重做 EXPRESS 与物理检查。 |

最新主线入口直接使用官方评测工具。表中的正分前置检查只适用于旧实验包装器。机房最终目标为 **1.0**，自主实跑的阶段验收线为 **0.9438596491**；以本轮官方原始分核对达标情况。
