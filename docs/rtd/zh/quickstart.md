# 快速开始

完成 {doc}`installation` 之后，在客户端里直接对模型说话。在 Cursor 里，使用规则已经交给那个模型。你只补充只有你知道的事实。

## 告诉模型你有什么

- 实验类型：ATAC-seq、DNase-seq、scATAC 或 deaminase
- BAM、CRAM、SAM 或 fragments 文件的路径
- 基因组版本
- 运行作业的那台机器上的绝对工作目录
- 本机，或者集群主机和 Slurm 分区
- 你更看重准确性、稳健性、时间、内存，还是这几项的平衡

请它推荐一个 caller。模型会给出两份名单：不依赖 motif 的 8 个已发表方法，和依赖 motif 的 7 个已发表方法。缺数据的方法留在名单里，按该项最差计。只有你要求加入新方法时，名单才会变长。从它展示的名单里选一个名称。

## 在创建或下载之前先同意

阅读计划。在创建目录、下载基因组或拉取镜像之前，先在对话里表示同意。Caller 在这次同意之后启动。在本机上，安装页的站点文件已经选择了 Docker。

一个步骤仍会提问，除非这一次调用明确豁免了这个问题。`confirmed` 就是对话里的那次同意。

```python
def asks(gate: str) -> bool:
    """True when this call still requires the question."""
    return gate not in _CALL_WAIVED.get()


def confirmation_satisfied(gate: str, confirmed: bool = False) -> bool:
    """True when the user just confirmed, or this call waived the question."""
    return bool(confirmed) or not asks(gate)
```

## 查看结果

作业结束后，运行目录里有 `footprints.bed` 和 `footprints.summary.json`。摘要写明写出了多少区间，以及这个 caller 的分数列表示什么。细节见 {doc}`outputs`。

一次已经跑完的 bulk demo，包括要求、返回和文件，见 {doc}`demo`。
