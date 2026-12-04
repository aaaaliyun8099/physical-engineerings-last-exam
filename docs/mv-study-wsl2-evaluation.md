# 电气题：一条命令从头做题并取得官方评分

## 直接运行

在 **Xshell 的 PLE-WSL 会话**以 `ple` 登录，在任意目录执行下面这行。它会使用智谱 **GLM‑5.4** 从原始题目开始做题。

```bash
~/ple-run electrical
```

等到终端打印本题的**官方分数和交付物路径**。交付文件名为 `submission.zip`。要同时安排机房和电气，请仅执行一次 `~/ple-run both`，它会先机房、后电气；每题都有自己的空白智能体会话和官方输出目录。

## 这条命令做了什么

1. 找到本机 `~/src/physical-engineerings-last-exam` 的已发布 `main` 源码，检查 Git 提交、官方工具、Docker、原始题目和计费代理。机房与电气使用同一份参赛镜像。本题的专用功能来自合并前的提交 `30475e9`。
2. 在 `~/ple-runs/fresh/` 下建立本次独立运行，获取串行锁并分配用量标签。模型只接收本轮任务和工具。智谱密钥由宿主读取，输入、输出 token 及请求数按提供方分别记录。
3. 将官方工具 `eval/run.py` 指向 `main` 参赛目录和题号 `mv-conveyance-study`，用 `--trials 1 --attempts 1 --no-export` 启动。智能体只读取本轮原始资料并在任务容器里写交付文件。官方工具接管交卷并调用这道题的程序评分器。
4. 按该题的 `measured` 标记、验证器原始分和本轮工件清单整理结果。终端显示该题分数、请求数、估算费用以及保存位置。正式零分属于完成测量；基础设施故障会中断批次，已抢救的快照另行标注。

以下章节用于查看题目实现、人工复核和故障排查。日常运行只需要上面的一条命令。[WSL2 启动与 Xshell 登录](wsl2-start-stop-restart.md)

### 手动切换模型

**运行进度与输出预算。** GLM 的常规作答和交付修复使用 `high` 推理强度。上下文窗口为 512,000 token；每次回答的输出预算为 32,768 token，Pi 和宿主代理采用同一数值。发生截断且声明文件缺失时，智能体会收到一次小步落盘提示；截断产生的不完整工具参数不会被执行。长跑期间终端定期报告本地用量和备份状态，正式成绩在官方评分结束后显示。

默认配置从 Windows 的 `C:\Users\aaaal\.claude\settings.json.zhipu` 读取凭据，实际模型固定为 `glm-5.4`。配置文件中 Claude Code 的默认选择只影响该客户端。智谱配额或模型权限不足时，本轮会报告原因。没有可核实的按次价格时，金额显示为未知。

需要与历史 DeepSeek 方案对照时，可单独执行 `~/ple-run electrical --provider deepseek`。账户来源、模型声明、构建标识和用量随该次结果一并记录。正式比赛使用比赛允许的 `google-cloud/<id>` 模型；本页的个人账户用于本地评测。[官方工具的模型说明](https://github.com/google-research/ple/blob/5cf736f8b6e6f28eea71cae52de0c3bedaa88fa2/docs/models.md) · [智谱编程工具和服务端点](https://docs.bigmodel.cn/cn/coding-plan/tool/others)

## 从任务资料建立设计依据

任务容器内先读 `/filesystem/final_batch4__electrical_task12_conveyance_study__blind/task.md`。同目录下有 `templates/conveyance_study_TEMPLATE.xlsx` 及项目资料。WSL 宿主机可在本机开发集目录 `~/.cache/ple-pilots/9ca4de831267dd81750f958c6c6c58df6407104b/tasks` 的 `mv-conveyance-study/environment/filesystem/` 下找到同名项目目录。实际运行时的目录由任务协议传入。

| 资料 | 读取和核对 |
|---|---|
| `00_admin/`、`10_criteria/` | 从当前 RFP 修订、转交清单和 RFI 日志确认生效版本。按条款记录适用回路、方法许可、净距、拉线和计价要求。标有 `SUPERSEDED` 或位于 `archive/` 的版本可用于解释差异。 |
| `20_drawings/` | 从 C-101 的实际 DXF 图层读取室外端点、铺装及限制区。从 E-101 读取室内设备接口、房间及防火墙。结合 A-501 吊顶空间表判断导管或桥架能否通过。地下设施的坐标、管外径和埋深还要核对 SUE 调查表。 |
| `30_geotech/`、`40_electrical_data/` | 由钻孔记录核定土类、地下水及开挖保护。将回路对应到有效保护定值表，读取设计电流、故障电流和切除时间，再查电缆载流量表、技术手册和已批准的牵引限值。 |
| `50_cost/` | 按定额代码取单位工时和工班构成。分别读取工资决定、附加费、设备费率、供应商及分包报价。核对计量单位、报价基月、具体价格指数序列和截止日期。 |

例如，电缆卡阻计算需要报价表中的导管**净内径**和所选电缆的**实际外径**。用前者除以后者，再与电缆手册的禁用区间比较。填充率另行计算。资料登记应能让复核人从工作簿中的数字回到文件版本、表头、具体行或条款，并说明此值应用于哪些回路。

## 程序怎样使用这些资料

1. `serve.py` 接收官方任务协议，`harness.py` 启动 Pi。电气扩展 `study-tools.ts` 通过 taskbridge 在题目工作区执行检查。模型可以用 `project_sources` 批量检索条款、表格和图层，并保存有出处的参数。
2. `design_drawing_corridors` 按给定端点、方法和障碍生成候选路线。`review_underground_profile` 核对纵断面。`site_pull_stations` 在选定路线上检查井位并比较双向拉力。候选路网上的低价路线仍须逐段验证覆土、穿越、施工方法和净距。
3. `size_project_feeder` 比较给定设计条件下的导体和并联套数。选定方案写入工作簿后，用 `verify_submitted_raceway` 重新读取实际采购代码、线径、导管、套数及拉段。两次检查之间发生换型或改线，应同步更新工程量与报告。
4. `price_project_equipment` 核对设备与工班成本，`reconcile_schedule_inputs` 回查输入表，`study_evidence_register` 检查条款和差异登记。`assemble_study_package` 打包，`materialize_estimate_formulas` 整理汇总公式及报告数值，`audit_estimate` 复核实物包。历史配置启用了 `PLE_VERIFY_DELIVERABLES=1`。本地检查报告中的“通过”应连同所提供的规则、已覆盖项目和未核实项解读。

## 十一张工作表和一份报告

题目要求交到任务工作区的 `output/submission.zip`。本次救回的 ZIP 中有 `conveyance_study.xlsx` 和 `conveyance_study_report.md`。模板里的表名和字段拼写参与解析。

| 工作表 | 应能从表中复核什么 |
|---|---|
| `Items` | 每条回路的推荐方法、导体规格、并联套数、设计电流、载流量、路线长度、总价及每英尺造价。 |
| `Segments` | 从电源端按序排列的方案线段、英尺坐标折线、施工方法、覆土、导管排列、余管和开挖条件。上下段端点应衔接。 |
| `Structures` | 实际人孔、杆或拉线箱的类型、位置和施工条件。设备端点与独立构筑物分别建模。 |
| `Pulls` | 相邻结构或 `START`、`END` 之间的拉段，列出长度、最大张力、侧壁压力、卡阻比及填充率。 |
| `Alternatives` | 各回路每种要求比较的方法、适用条款、工程量汇总与造价。每个回路只有一行标记为推荐。被排除的方法也需按题意说明和计价。 |
| `Takeoff` | 以回路、备选方法、定额或物料代码追溯数量、单位、人工工时以及人工、设备、材料、分包金额。 |
| `LaborRates` | 工资档次、职业类别、基本工资、福利、负担率和含负担时薪。 |
| `EquipmentRates` | 机械或租赁设备的标识、描述、费率来源和小时费率。 |
| `Markups` | 现场及总部管理费、利润、保证金、时间调整、设计预备费和 SIOH 等估算参数。 |
| `Register` | 已实际采用的要求、版本、条款、数值、单位及适用回路。把现场应用和数值写清楚。 |
| `Findings` | 提供资料中的冲突或过时数据、原值、纠正值、两者来源及影响范围。 |

在报告中解释推荐理由、被排除的方法及关键设计条件。将拉段与实际结构 ID 对上，把材料数量、备选方案汇总、推荐总价和单位造价逐项与工作簿对账。

### 从路线到美元的复核顺序

- **分开计量长度与数量。** 分别记录平面路线、立管、每套管材、三根单芯电缆的采购长度及终端余量。按 RFP 的计量规则处理余管、弯头、防火封堵和共用设施。例如采购两根并行导管时，两根都要计价，推荐方案的线路里程只计一次。
- **按工班还原人工和设备费。** 数量乘单位工时，再应用实际适用的生产率系数。按工班人数把人工工时换算为工班小时，再乘设备台数及核实后的小时费率。固定租价、燃油调整及不同工种应分别核算。
- **按 RFP 规定的基数计价。** 材料按报价数量、单价、损耗、适用的价格指数及销售税核算。人工、设备、材料及分包构成直接费。本题 RFP `3.6 规定现场管理费为直接费的 9.5%，总部管理费为直接费与现场管理费之和的 4.5%。利润按加权指南计算。保证金用全部推荐方案的合计基数分档求得有效费率，再应用到各备选方案。价格调整系数用指定建设中点与研究日的 UFS 表值之比，按日插值。最后计入设计预备费与 SIOH，每英尺造价用该方案的总项目成本除以其路线长度。
- **验证公式联动。** 让 `Alternatives` 汇总 `Takeoff`，让 `Items` 引用获推荐的方案。题目会改输入验证公式联动。分支内的 `formula_caches.py` 能为支持的公式刷新缓存，便于读表和同步报告。独立检查时仍应读取公式本身，并对至少一处输入做副本上的变动测试。

## 手工复核本轮成绩与工件

在下面的 WSL Bash 命令中，将第一行填为新入口打印的本题 `official` 目录。也可以把整段跳过，直接看一键入口的打印结果。

```bash
RUN="$HOME/ple-runs/fresh/<本次批次>/electrical/official"
TASK=mv-conveyance-study
ROUND="$HOME/ple-runs/deepseek-round-01"
KIT="$HOME/src/ple-tools"
ENTRY="$HOME/src/physical-engineerings-last-exam"
TASKS="$HOME/.cache/ple-pilots/9ca4de831267dd81750f958c6c6c58df6407104b/tasks"
LABEL=electrical
```

若想练习核对**历史正式记录**，在同一窗口改用下面的样本目录。它和本轮的成绩分别记录。

```bash
RUN="$ROUND/workbook-efficient/run-01"
```

| 位置 | 用途 |
|---|---|
| `$RUN/results.json` | 从 `tasks` 中按完整题号选行。先看 `measured`、`kind`、`status`，再读 `score`、`seconds` 与 `trial`。`measured: true` 加 `score: 0` 是一次已评分的零分。 |
| `$RUN/<trial>/verifier/` | 根据 `trial` 字段定位当前尝试的验证器原始输出。电气从 `paper_score.json` 的 `reward` 取论文口径的全精度分数，`metrics.json` 用于逐回路归因。 |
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
p = read(v / "paper_score.json")
m = read(v / "metrics.json")
if "reward" not in p:
    raise SystemExit("缺少电气 paper_score.json 中的论文分，请查看验证日志")
print("论文原始分", p["reward"], "评分备注", p.get("note"))
for item, result in m.get("per_item", {}).items():
    print(item, "G =", result.get("G"), "p =", result.get("p"), "未通过项", result.get("failed", []))
PY
```

接着校验官方捕获的文件。清单中的 40 位摘要按 Git blob 算法计算。对文件内容直接做一次 SHA-1 会得到不同的值。下段计算同时验证清单，输出绝对路径，并将它放入 `ARTIFACT` 供后续检查使用。

```bash
ARTIFACT=$(python3 - "$RUN" "$TASK" <<'PY'
import hashlib, json, pathlib, sys
run, task = pathlib.Path(sys.argv[1]), sys.argv[2]
manifest = json.loads((run / "artifacts/manifest.json").read_bytes())
files = manifest["tasks"][task]["files"]
matches = [n for n in files if n.endswith("/output/submission.zip")]
if len(matches) != 1:
    raise SystemExit("未导出唯一的 output/submission.zip，请看本轮交付检查日志")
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
  replay_root=$(mktemp -d "$ROUND/replay-workbook-contract-XXXXXXXX")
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

## 只读打开实际交卷

以下从 WSL bash 读取内置 D 盘上的原样抢救包。只用 Python 标准库，直接在内存中校验两个 ZIP 层次，不会解压到项目目录或执行电子表格内容。检查刚完成的新实验时，把第一行改为 `pkg="$ARTIFACT"`，沿用前文已经核对的 ZIP。

```bash
pkg='/mnt/d/workspace/ple-recovery/20261203-workbook-contract/submission-proc-a96084cdcc6f6b28.zip'
python3 - "$pkg" <<'PY'
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from sys import argv
from xml.etree import ElementTree as ET
from zipfile import ZipFile

blob = Path(argv[1]).read_bytes()
print("bytes", len(blob), "sha256", sha256(blob).hexdigest())
with ZipFile(BytesIO(blob)) as bundle:
    assert bundle.testzip() is None
    print("members", bundle.namelist())
    data = bundle.read("conveyance_study.xlsx")
    report = bundle.read("conveyance_study_report.md").decode("utf-8-sig")
    print("report first line", report.splitlines()[0])
with ZipFile(BytesIO(data)) as book:
    assert book.testzip() is None
    root = ET.fromstring(book.read("xl/workbook.xml"))
    sheets = [s.get("name") for s in root.findall("{*}sheets/{*}sheet")]
    print("sheets", len(sheets), sheets)
PY
```

该包应为 **111,721 字节**，SHA-256 为 `a96084cdcc6f6b2875c6d5bccfe32bfc1c8fc8140913e13b9c2916bd124e2772`。Windows 归档副本位于 `E:\WSL\ple-runs\deepseek-round-01\deliverables\workbook-contract-recovered\submission.zip`。CRC 和工作表数量只验证可读性，设计是否合规要看复评的回路明细。

## 原样复评已有电气 ZIP

本机的 `diagnostic_workbook.py` 以已缓存的官方验证镜像启动隔离容器，禁用网络，显式传入 `--variant` 选择要检查的 ZIP。不传该参数时，脚本选取公开 starter 原件。下面这条命令会在诊断目录生成新的本地复评记录，无需模型密钥。

```bash
pkg='/mnt/d/workspace/ple-recovery/20261203-workbook-contract/submission-proc-a96084cdcc6f6b28.zip'
python3 /mnt/e/WSL/ple-runs/deepseek-round-01/diagnostic_workbook.py \
  --label recovered-electrical-readback --variant "$pkg"
```

返回 JSON 的 `out` 指向 `electrical-analysis/replays/<标签>-<UTC时间戳>/`。核对归档哈希与输入一致，再读同目录的 `summary.json`、`metrics.json` 和 `paper_score.json`。原始答卷和工程修订副本应分别复评，以各自 SHA-256 标识。

## 怎样解释电气分数

此开发题要求提交 C01 至 C07 七条回路。本次公开开发划分提供 C01、C02、C04、C05、C06 五条的分项成绩。逐回路读取 `verifier/metrics.json` 中的 `per_item`、`failed`、`notes`，检查路线、导管、拉段、资料登记及成本目标。评分程序会按几何和提交方案复算成本。论文规则记录为 `0.4 p + 0.6 [h=1] O′`，其中目标项受硬性条件和适用要求登记约束。原生程序的详细诊断见 `metrics.json`。完整运行的对外论文分取 `verifier/paper_score.json` 的 `reward`。外层 `results.json` 按较少小数位显示。

| 完成的独立自主运行 | 官方本地论文分 | 说明 |
|---|---:|---|
| `workbook-control/run-01` | 0 | 基线组。 |
| `workbook-review/run-01` | 0.21834785903751422 | 开启交付复查的早期版本。 |
| `workbook-study/run-01` | 0.2136870026525199 | 接入工程工具后，以原始项目资料重新解题。 |
| `workbook-efficient/run-01` | 0.19120121258052294 | 合并到主线前的一次完整自主运行。 |

**2026 年 12 月 3 日的 `workbook-contract/run-01` 中途停止，正式运行分数为空。** 外置 E 盘在约 17:47（北京时间）中断。恢复人员从当时仍存活的任务容器只读复制了智能体已写出的 ZIP，写入 D 盘，并核对了文件哈希。随后将完全相同的字节交给官方本地评分器，单独取得 **0.18773020083364914**。该快照中 C05 通过全部物理硬条件，五个计分回路均有适用要求登记缺项。`interruption-01.json` 位于 `run-01` 的上一级。[救回的原包](../../../WSL/ple-runs/deepseek-round-01/deliverables/workbook-contract-recovered/submission.zip) · [完整评分与来源](../../../WSL/ple-runs/deepseek-round-01/deliverables/workbook-contract-recovered/recovered-score.json)

**以下为免费工程对照**，均以指定旧交卷的副本为起点。同一行的后续分数只说明该副本经过对应改动后的表现。

| 对照起点 | 操作 | 官方本地复评分 |
|---|---|---:|
| 公开 starter 工作簿 | 原样回放 | 0.3534369079 |
| `workbook-review` | 修复费用公式并同步报告 | 0.2467677150 |
| `workbook-study` | 重设构筑物并核算拉段，五个计分回路的这两项均通过 | 0.22789693065555133 |
| `workbook-study` | 将构筑物更正与设备、人工、公式及报告修复合并 | 0.2501629405077681 |
| `workbook-efficient` | 在副本中重新核对 C05 的采购管径、导体、拉段和报价 | 0.20350890488821521 |

例如，`workbook-efficient` 的 C05 原表已经写出 3.08 的卡阻比。用报价表净内径 5.047 英寸除以所选电缆外径 1.64 英寸，得到 3.0774，落入随题手册的禁止区间。该副本重新选型、核价后 C05 通过全部物理硬条件，整体得分仍受其他回路、备选物料和要求登记影响。最直接的排查方式是从失败回路的 `notes` 定位具体冲突，再核对该次 ZIP 里真正交付的单元格及来源。以上记录均为本地开发集结果，未据此登记 Kaggle 排行榜成绩。

[历次完整自主成绩](../../../WSL/ple-runs/deepseek-round-01/fresh-scores.json) · [按运行统计的费用](../../../WSL/ple-runs/deepseek-round-01/efficiency.json) · [最新电气输入和镜像核对](../../../WSL/ple-runs/deepseek-round-01/workbook-contract-inputs.json)
