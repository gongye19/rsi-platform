# RSI Platform 使用教程

RSI Platform 通过 `rsi run` 启动一轮实验。主进程调用业务 HTTP 接口，Docker 容器运行所选的进化算法。业务服务和反思模型需要在开跑前可访问。实验结束后，CLI 保存结果并退出。

还没有业务测试地址时，可以先跑 [本机联调案例](#本机联调案例)。

## 1. 准备配置文件

| 文件 | 用途 | 从哪份模板开始 |
| --- | --- | --- |
| `configs/platform.toml` | 平台共享配置，登记业务接口、Harness 仓库、Benchmark 来源、反思模型和数据目录。 | [通用平台模板](../configs/platform.example.toml) · [FDA / NMC 平台模板](../configs/research.platform.example.toml) |
| `experiments/invoice-gepa.toml` 或 `experiments/invoice-rrsi.toml` | 一轮实验的配置，选择业务、题包、算法、优化目标和预算。 | [GEPA 模板](../configs/gepa.experiment.example.toml) · [RRSI 模板](../configs/rrsi.experiment.example.toml) |
| Benchmark 目录 | `benchmark.json` 定义版本、分集和评分规则，`train.jsonl`、`val.jsonl` 保存题目与参考答案。 | [可导入的发票题包](../examples/invoice_benchmark/) · [题包制作指南](external/benchmark-handoff.md) |
| `experiment.lock.json` | 每轮自动生成，保存实际使用的版本和验收条件。也可以通过预检提前生成锁。 | [锁内字段与归档位置](internal/runbook.md#版本记录) |

下面的命令从仓库根目录执行。平台服务器需要 Python 3.11+、uv、Git 和可用的 Docker。

```sh
uv sync --locked
docker info
mkdir -p experiments
cp -n configs/platform.example.toml configs/platform.toml
cp -n configs/gepa.experiment.example.toml experiments/invoice-gepa.toml
export RSI_CONFIG="$PWD/configs/platform.toml"
```

平台也会从仓库根目录查找 `configs/platform.toml`。配置放在其他位置时，可以设置 `RSI_CONFIG`，或把 `--config /etc/rsi/platform.toml` 放在 `rsi` 和子命令之间。

## 2. 填写平台配置

模板里的 `example.invalid` 和示例仓库地址替换为自己的接入地址。发票例子的登记 ID 可以保留，实验模板已经引用这些 ID。

| 配置段 | 需要填写或确认 |
| --- | --- |
| `[storage]` | `state_dir` 是平台可写的数据目录。模板使用仓库下的 `.rsi`，服务器可改成绝对路径，例如 `/srv/rsi-data`。 |
| `[businesses."invoice-staging@v1"]` | `agent_id` 和 `deployment_revision` 与业务 GET 返回的 `runtime.agent_id`、`runtime.business_revision` 一致。 |
| 业务的 `.connection` 和 `.slots.invoice` | 填可从平台机器访问的 `base_url`、鉴权变量名、Harness ID 和 `expected_runtime`，例如 `opencode@1.18.32`。长任务的 `timeout_seconds` 要覆盖业务执行和附件下载。 |
| `[harness_repositories."invoice-harness@v1"]` | 一个业务登记一个 Harness Git 仓库。`allowed_namespaces` 列出该业务允许使用的 `<agent_id>/<harness_id>`，需要并行维护时在同一仓库追加新的 Harness ID。预检和实验需要读取权限，正式发布还需要写权限。 |
| `[benchmarks."invoice-payable@v2".source]` | 模板指向仓库里的发票题包。换成自有题包时填实际目录，并用 `benchmark.json` 的 ID 和版本作为登记名。`path` 相对于 `platform.toml`。 |
| `[workers."reflection@v1"]` | 填反思模型网关的 `url`、`model` 和鉴权变量名。这个模型用于生成或反思候选。 |

`token_env` 填环境变量名，实际令牌由部署环境注入。交互式测试可以在当前 shell 设置它们。

```sh
export RSI_INVOICE_TOKEN='<业务服务令牌>'
export RSI_REFLECTION_TOKEN='<反思模型令牌>'
```

平台默认从业务的 `active_harness.git_commit` 取当前 Harness 基线。首次接入尚未激活时，在实验文件中填 `[baseline]` 的 `tag` 或 `commit`。准备 `harness.json` 和原生文件时，可按 [OpenCode 组件目录模板](external/opencode-harness-template.md) 整理业务实际使用的文件，再按照 [Harness 仓库接入指南](external/harness-repository-handoff.md) 提交。OpenCode 的精确版本须与业务回执、Harness 基线一致。业务回报字段见 [业务 Agent 接入指南](external/business-agent-handoff.md#2-实验开跑前回报的业务版本)。

## 3. 导入题包和准备算法

```sh
uv run rsi benchmark import --ref invoice-payable@v2
uv run rsi benchmark show invoice-payable v2
```

示例题包有 4 道训练题、2 道验证题，用 `text_exact` 比较 `USD n.nn` 格式的金额。平台把每题的 `public` 送给业务，私有参考答案由评分侧使用。换业务时，要让 `public` 的字段符合业务接口，并在题包里定义对应的评分规则。

### GEPA

下载版本清单指定的源码归档，按清单拉取对应的 Docker 镜像。下例从 `fetch-optimizer` 的 JSON 返回值取镜像引用。

```sh
GEPA_IMAGE=$(uv run rsi fetch-optimizer gepa@v1 | python3 -c 'import json, sys; print(json.load(sys.stdin)["image"])')
docker pull "$GEPA_IMAGE"
```

服务器无法直接下载时，可以在 `[optimizer_artifacts."gepa@v1"]` 用 `source_archive` 指向已准备的归档，并提前把版本清单指定的镜像载入服务器的 Docker。 [GEPA 版本清单](../backend/rsi_platform/integrations/optimizers/plugins/gepa/releases/v1.toml)

### RRSI

在平台服务器构建 worker 镜像，并把 `docker image inspect` 输出的完整 `sha256:...` 填入 `platform.toml` 的 `[optimizer_artifacts."rrsi@v1"].sandbox_image`。源码归档默认下载到数据目录，也可以用 `source_archive` 登记已有归档。

```sh
docker build -f deploy/optimizer-worker/rrsi.Dockerfile -t rsi-rrsi-worker:v1 deploy/optimizer-worker
docker image inspect rsi-rrsi-worker:v1 --format '{{.Id}}'
uv run rsi fetch-optimizer rrsi@v1
cp -n configs/rrsi.experiment.example.toml experiments/invoice-rrsi.toml
```

RRSI 需要业务 Trace 提供每次试跑的实际 token 用量。扩大训练集、候选数或重复次数时，按预检结果调整 `max_trials`。 [算法参数说明](internal/runbook.md#rrsi-v1)

## 4. 选择目标并开跑

以 GEPA 为例。用 RRSI 时，下面的实验文件换成 `experiments/invoice-rrsi.toml`，并用新的 `run-id`。

```sh
uv run rsi discover experiments/invoice-gepa.toml
uv run rsi preflight experiments/invoice-gepa.toml --write-lock experiments/invoice-gepa.lock.json
uv run rsi run --lock experiments/invoice-gepa.lock.json --run-id invoice-gepa-01
```

`discover` 列出 Git 基线中的组件和资源 ID。省略 `[[targets]]` 时，平台使用当前算法支持的已登记资源。想只改 `AGENTS.md`、一个 Skill 或某个 Prompt 时，在 `[[targets]]` 填 `discover` 返回的 `id`。`operation` 按算法模板和 `rsi catalog` 的兼容清单填写。

`preflight` 会核对业务回执、Harness 基线、题包和 Docker 镜像，并输出本轮 `selection`。也可以直接执行 `uv run rsi run experiments/invoice-gepa.toml`，平台会解析配置并在运行目录生成自己的实验锁。每次正式试跑用一个新的 `run-id`。如果预检后条件改变，重新生成预检锁再开跑。

## 5. 看结果和发布

在 `<state_dir>/runs/<run-id>/` 找结果。先看 `state.json`，再检查有验收结果时生成的 `validation-report.json`。`experiment.lock.json` 记录本轮版本，`traces/` 和 `artifacts/` 保存试跑证据。`accepted` 表示候选通过验收并生成 `harness-bundle.json`，`no_upgrade` 表示本轮没有通过验收的候选。

要正式发布，可以在审核候选后执行下面的命令。路径按实际 `state_dir` 替换。业务侧随后选择该 Git 发布版本加载。

```sh
uv run rsi publish .rsi/runs/invoice-gepa-01 --version invoice-v1
```

如果要核对发布版本或按原候选 SHA 重跑，见 [回放和回滚](internal/runbook.md#git-仓库与版本规则)。

## 6. 换成 FDA 或 NMC

用 [研究业务模板](../configs/research.platform.example.toml) 替代通用平台模板，填写两套业务地址、Harness 仓库、题包目录和模型。首次导入时使用下面的题包引用。

| 业务 | 实验 TOML 的 `business` | 实验 TOML 的 `benchmark` | 参考 Runtime |
| --- | --- | --- | --- |
| FDA | `fda@v1` | `fdabench-report@lite-rs-train40-val20-s42` | `opencode@1.18.32` |
| NMC | `nmc@v1` | `nmc-claims-retrieval@train35-val15-json2-339f1b02e2c5` | `opencode@1.18.31` |

FDA 的 HTTP 评分器连接在题包登记的 `.grader` 下填写，NMC 使用题包里的 `json_fields`。用 `uv run rsi benchmark import --ref '<benchmark 引用>'` 导入实际冻结题包。复制 GEPA 或 RRSI 实验模板后换掉两个引用，并按真实分集重新设置试跑预算。通用模板的发票预算适合小题包。 [FDA / NMC 题包与验收设置](internal/runbook.md#fda-与-nmc-固定题包)

## 本机联调案例

想先验证平台能跑，可以使用仓库里的发票联调脚本。准备一个受支持的 OpenCode 二进制，并按前文准备 GEPA 的 Docker 镜像。将 `--runtime` 换成机器上的实际路径。已有经过校验的 GEPA 归档时，可以跳过下载，让 `--source` 指向该归档。

```sh
uv run rsi fetch-optimizer gepa@v1 .rsi/demo/gepa-v1.tar.gz
uv run python tests/e2e/author_invoice.py \
  --family opencode --algorithm gepa --target rules \
  --runtime /path/to/opencode --source .rsi/demo/gepa-v1.tar.gz \
  --output "runs/quickstart-$(date +%Y%m%d-%H%M%S)"
```

脚本会启动本机业务 HTTP 接口和测试模型，创建隔离的题包和 Git 仓库，跑完后验证发布和回放。结果在输出目录的 `search/`，这是用来检查链路的联调案例。正式接入从上面的平台与实验模板开始。
