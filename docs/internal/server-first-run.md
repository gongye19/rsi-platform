# 内网服务器首跑

实验机运行平台 CLI 和算法容器。业务测试服务继续处理任务、查库、鉴权和调用业务模型。实验机需要能访问业务 API、Harness Git 仓库、反思模型及选用的题包和评分服务。业务库由测试服务访问。

## 1. 一次性准备

把 [external 目录](../external/README.md) 整包给业务和评测负责人。收齐交接单，确认测试服务能隔离候选并允许重复执行。GEPA 和 RRSI 都需要 Benchmark，Trace 由每次试跑回传。

在装有 Python 3.11+、uv、Git、Docker 的实验机检出平台代码。从项目根目录执行下面两行。示例选 GEPA，选 RRSI 时把第二行的 `gepa` 换成 `rrsi`。复制命令保留现有配置。

```sh
cp -n configs/platform.example.toml configs/platform.toml
cp -n configs/gepa.experiment.example.toml configs/experiment.toml
```

## 2. 填好两份配置

[平台模板](../../configs/platform.example.toml) 只需每个环境配一次。将示例业务替换为交接单上的实际值。

| 配置位置 | 填什么 |
| --- | --- |
| `storage.state_dir` | 持久化目录，例如 `/srv/rsi/state`。平台账号要能创建目录并写文件。 |
| `businesses` 和 `.connection` | 测试根地址（不拼 `/v1/capabilities`）、超时和凭据环境变量名。`agent_id`、`deployment_revision` 分别对应能力响应的 `runtime.agent_id`、`runtime.business_revision`。 |
| `.slots` 和 `harness_repositories` | Git 地址、Harness ID、运行时版本，允许的命名空间为 `<agent_id>/<harness_id>`。默认分支 `work`。给运行账号配置 Git 读权限。 |
| `benchmarks` | 题包解压目录内有 `benchmark.json` 和分集文件。登记名与清单的 `benchmark_id@version` 一致。远程导出和评分配置见下方。 |
| `workers` | 反思模型网关、模型名、凭据环境变量名。业务模型由业务服务管理。 |

通过服务器的密钥管理方式注入各 `token_env` 指向的环境变量。模板使用 `RSI_INVOICE_TOKEN` 和 `RSI_REFLECTION_TOKEN`。所有相对数据路径以平台 TOML 所在目录为准。

[实验模板](../../configs/gepa.experiment.example.toml) 选择本次的业务、题包、算法和预算。只改登记名和预算即可沿用其余示例参数。下面是使用模板中默认预算的精简示例。

```toml
schema = "rsi.experiment.v1"
business = "invoice-staging@v1"
benchmark = "invoice-payable@v2"
optimizer = "gepa@v1"
```

## 3. 运行

```sh
uv run --locked rsi run
```

uv 按锁文件准备 Python 依赖。平台首次导入题包，读取业务当前加载的 Harness SHA，拉取基线，自动选择兼容目标，校验算法源码、镜像与预算，生成实验 ID 和版本锁。随后才会调用业务执行任务、评分、验收和归档。运行本身不会向远端推送。

想先检查接入时单独执行 `uv run --locked rsi preflight`。它也会准备缓存和镜像、读取业务能力及远端评分契约，但不派发试跑、不实际调用反思模型。无需先手动导入、发现组件或写锁。

终端的 `directory` 是本轮目录。用 `validation-report.json` 看验收结果，用 `experiment.lock.json` 查版本。`no_upgrade` 表示没有可发布的提升。`accepted` 后仍需人工决定是否[发布](runbook.md#git-仓库与版本规则)。

## 两种按需配置

**远程题包**。用下表替换本地 `.source`。只有采用远端评分的题包才要保留 `.grader`。题目、评分规则或数据依赖变更时登记新版本。平台会复用同一版本已导入的不可变快照。

```toml
[benchmarks."invoice-payable@v2".source]
adapter = "http-export@v1"
base_url = "https://benchmark.example.invalid"
token_env = "BENCHMARK_TOKEN"

[benchmarks."invoice-payable@v2".grader]
base_url = "https://grader.example.invalid"
token_env = "GRADER_TOKEN"
```

**封闭内网**。运维预置 uv 锁定的依赖、对应架构的算法镜像和固定版本的算法源码包。GEPA 需要 Docker 能按[固定镜像引用](../../backend/rsi_platform/integrations/optimizers/plugins/gepa/releases/v1.toml)查到镜像。RRSI 可预置[自建镜像](runbook.md#rrsi-v1)。在平台 TOML 中只登记使用的算法。

```toml
[optimizer_artifacts."gepa@v1"]
source_archive = "/srv/rsi/packages/gepa-v1.tar.gz"

[optimizer_artifacts."rrsi@v1"]
source_archive = "/srv/rsi/packages/rrsi-v1.tar.gz"
sandbox_image = "sha256:替换为本机镜像完整ID"
```

## 失败时先看终端

例如出现 `步骤【连接业务服务】失败` 和 `Required environment variable RSI_INVOICE_TOKEN is empty`，请在运行 CLI 的账号环境中注入这个变量。看到文件名和行列号，先修正对应文件。启动前失败可能尚未创建实验目录。已产生目录时按提示查看 `run.log`、`state.json` 和 `diagnostic.json`。业务已接单时先确认远端任务和写操作，再重新运行。[故障排查](runbook.md#报错怎么读)
