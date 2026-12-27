# 交互记录

每个任务在对话进行时写一份记录。一次调用在返回时追加一节，里面是发出去的参数和返回的结果。你在客户端里输入的句子不会抄进这份文件。

文件名里的编号是执行日志编号，不是 Slurm 作业号。某次调用返回的作业号留在那一节的结果里。

## 文件在哪里

工作目录确认之后，本机运行写在 `{工作目录}/_workspace/logs`。目录还不存在时，文件在 `~/.cache/yeti-mcp/logs`。在集群上，本机在这个缓存里留一份副本，同样的记录写到执行主机的 `_workspace/logs`。

| 文件 | 内容 |
| --- | --- |
| `task-<id>.md` | 可读记录。先是目标、范围和约束，然后每次调用一节。 |
| `task-<id>.detail.jsonl` | 同一次调用，每次一个 JSON 对象，同一时刻写入 |
| `task-<id>.config.jsonl` | 那次调用当时生效的服务、执行、参考、计划和调用工具设置 |

旁边的 `.server.json` 只记写入次数，没有参数，也没有结果。

键名中若包含 password、secret、token 或 api_key，也就是密码、密钥、令牌或接口密钥，会存成 `<redacted>`。客户端在发送前拦住的消息不会进入记录，集群服务自己的工具内部也不会进入记录。

## 多轮

下面每条返回只说明模型会给出什么样的内容，不是一份已经打分的排名。名次、偏好分数、Core time 和峰值内存取决于实验类型、文库和目标，所以本页不写这些数字。一次真实任务的排名和文件在已经跑完的批量示例里，见 {doc}`demo`。

:::{container} yeti-msg yeti-user
<p class="yeti-who">用户 · 1</p>

给这个示例推荐一个调用工具。
:::

:::{container} yeti-msg yeti-agent
<p class="yeti-who">模型 · 1</p>

计划还没有确认，也没有下载或提交。返回两份分开计分的名单。一份不使用模体，另一份使用模体。一边的第一名不是另一边的名次。每一行有名次、调用工具名称、偏好分数、Integrated Score、估计 Core time 和估计峰值内存。Integrated Score 会列出来，但不进入分数。缺数据的方法留在自己的名单里。从一份名单里选一个名称，并给出分区和绝对工作目录。
:::

:::{container} yeti-msg yeti-user
<p class="yeti-who">用户 · 2</p>

用名单里的一个调用工具。分区 {Slurm 分区}，工作目录 {你的工作目录}。
:::

:::{container} yeti-msg yeti-agent
<p class="yeti-who">模型 · 2</p>

回复会重述调用工具、实验类型、作业在哪里跑，以及工作目录。它会标明哪些材料已经在磁盘上、哪些准备还要做，然后给一份逐步的时间表。在你同意这份计划之前，准备不会开始。
:::

:::{container} yeti-msg yeti-user
<p class="yeti-who">用户 · 3</p>

同意这份计划。
:::

:::{container} yeti-msg yeti-agent
<p class="yeti-who">模型 · 3</p>

同意之后才会做准备步骤，然后准备运行，再提交。作业结束后，模型会读收集到的 BED 和摘要，告诉你区间数、分数的含义，以及写出了哪些文件。一次完成运行的这些数字见 {doc}`demo`。
:::

:::{container} yeti-msg yeti-user
<p class="yeti-who">用户 · 4</p>

把报告给我。
:::

:::{container} yeti-msg yeti-agent
<p class="yeti-who">模型 · 4</p>

回复会返回这次运行的 HTML 报告。里面的图由足迹 BED 和模体重叠表画出。已经跑完的批量示例的报告见 {doc}`demo`。
:::

## 结束一份记录

运行结束后，可以要求把这次对话归档。服务会先给出问题表。你同意之后，它在你点名的运行目录里写 `mcp_session_record.json`。文件里有问题表、确认、工具轨迹和计划。它写在执行主机上，不会被下一次对话当成配置读回去。

已经跑完的批量示例及其文件见 {doc}`demo`。
