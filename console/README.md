# RSI 管理界面原型

使用 TypeScript、React 和 Bun 静态构建。原型读取内置用例与归档的实验结果。新增实验、发布和业务加载在浏览器内模拟，状态可从侧栏「原型说明」重置。

## 运行

从仓库根目录进入 `console/` 后执行。

```sh
bun install --frozen-lockfile
bun run typecheck
bun run build
python3 -m http.server 4174 --bind 127.0.0.1 --directory out
```

浏览器打开 `http://127.0.0.1:4174/`，或直接在浏览器打开构建生成的 `out/prototype.html` 单文件。`out/` 也可由其他 HTTP 静态服务器提供访问。

## 一条演示路径

这里演示规则改写、逐题评测和发布。

1. 在「业务 Agent」接入示例业务，验证后保存。在「Benchmark」载入并导入样例包。
2. 新建实验，选择业务、Benchmark、`project/AGENTS.md` 和 GEPA 0.1.4。运行模拟预检并启动实验。
3. 验收后查看规则 Diff 和逐题输出，在 Trace 抽屉切换基线或候选，查看调用链或导出 JSON。
4. 发布一个新 Tag。版本页先展示 Git 分支头变化，点击同步后业务才加载新版本。选旧 Tag 回滚时，业务版本切回历史 commit，Git 分支头继续指向新发布版本。

| 界面 | 关键状态和组件 |
| --- | --- |
| 接入与新建实验 | 分段表单、基线 SHA、配置摘要、预检。基线缺失资源和不兼容算法禁用，并显示原因。 |
| 实验与 Trace | 验证集均分、逐题结果表、候选 Diff 和 Trace 抽屉。Trace 取自实际归档，模型请求正文和原生日志已为静态预览精简。 |
| 发布与回滚 | 版本表和当前／目标确认对话框，分别追踪发布 Tag 和业务加载版本。重复 Tag 禁止提交。 |

样例包含题单、验证报告和四条归档 Trace。模拟实验复用这组结果。 [项目验收记录](../docs/internal/runbook.md#复跑与验收)

## 参考与验证

采用已确认的表格与侧栏详情布局。新建和回滚参考分阶段表单、当前与目标对照，使用原型自己的布局和视觉样式。 [Braintrust 实验详情](https://mobbin.com/screens/72e6a843-d9c9-41f9-aefb-2513594b66d5) · [Vercel 导入流程](https://mobbin.com/flows/0d992538-325c-42ff-ae7f-66d1ef3dbba8) · [Vercel 回滚对照](https://mobbin.com/screens/f10497e6-9a53-4d09-b1fe-e72cebede2a6)

用 TypeScript 检查、静态构建和真实浏览器路径验证。验收覆盖接入、预检、不兼容项、逐题 Trace、重复 Tag、发布、同步、回滚、刷新恢复和窄屏浏览。
