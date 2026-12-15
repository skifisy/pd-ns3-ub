# ECMP / TE / TOE：Storage → Prefill / Decode Leaf 时序对比

脚本：`tools/plot_storage_leaf_replay.py`。一次读取三组已完成仿真的 replay 日志，
不需要启动 Dashboard、构建 SQLite 缓存或重新运行仿真。

## 使用方式

在仓库根目录执行（Python 3.9+，需要 Matplotlib 3.4+ 和 NumPy）：

```bash
python3 -m pip install 'matplotlib>=3.4' numpy

python3 tools/plot_storage_leaf_replay.py \
  --ecmp-dir /data/ECMP \
  --te-dir /data/TE \
  --toe-dir /data/TOE \
  --throughput-scale 100000 \
  --out-dir /data/compare_leaf_replay
```

三个 case 目录均为必填。默认在各 case 的 `replay/` 或 case 根目录查找
`replay_link_samples.csv`（也支持 `.csv.gz`），并从各 case 根目录读取
`node.csv` 和 `topology.csv`。三组 Leaf 角色及 ID 集合必须一致；
允许物理拓扑和容量不同（例如 TOE）。如果某组拓扑文件不在 case 中，
通过 `--topology-dir` 指定共享拓扑目录；如果日志位置不同，可分别使用
`--ecmp-replay-dir`、`--te-replay-dir`、`--toe-replay-dir` 覆盖。

`--throughput-scale` 默认 1；若 Dashboard manifest 设置了
`"throughputScale": 100000`，传入相同倍率。三组发送速率及容量统一缩放。
`--dpi 200` 可调整图片分辨率。

## 对比图及时间裁剪

默认 `--layout overlay`：同一有向 Leaf 对的一张 PNG 叠加三组发送速率实线
和三组容量虚线，ECMP 灰色、TE 蓝色、TOE 紫色，与 replay 的方案配色一致。

若曲线重叠过多，传入 `--layout stacked`，在同一张 PNG 内按 ECMP、TE、TOE
从上到下绘制三个子图，共享横轴绝对时间和纵轴 Gbps 范围，便于对比。

每一对独立确定三组共同绘图范围：默认只裁剪三组均实测为零的连续前缀，
不会分别对齐各组首次流量时间。例如首次正流量分别为 200、180、220 秒，
且三组从 0 秒到 180 秒均有实测零值，则三条曲线统一从 180 秒开始。
后续零流量及缺失窗口保留，三组中最晚结束的时刻作为横轴终点。
缺失数据或不同起点不会被当作零裁剪；未覆盖区间不补零。
如果三组全程没有正流量，保留完整时间范围。
`--keep-leading-zero` 可关闭裁剪。

## 输出

标准拓扑从接入关系识别角色（沿用 replay 的服务器分类及 P0–P11、
D12–D15 的约定）。Storage L53–L56 到 Prefill L37–L48 共 48 对，
到 Decode L49–L52 共 16 对；只画 Storage 发往计算 Leaf 的方向。

默认输出到 ECMP case 的 `output/storage_leaf_replay_compare/`，也可以通过
`--out-dir` 指定其他目录。每个 Leaf 对只生成一张三方案对比图，共 64 张。

```text
storage_leaf_replay_compare/
  storage_to_prefill/
    L53_to_L37.png
    ...
  storage_to_decode/
    L53_to_L49.png
    ...
  index.csv
```

其他拓扑可以显式指定三个互不相交且覆盖全部交换机的 Leaf 集合：

```bash
--storage-leaves 53-56 --prefill-leaves 37-48 --decode-leaves 49-52
```

支持逗号及闭区间组合，例如 `37-39,42`。
`index.csv` 每个 Leaf 对一行，包含共同绘图范围、图片路径、三组各自的
状态、首次正流量时间、峰值发送 Gbps 和实测窗口数。
状态为 active、zero_observed 或 unobserved。峰值按原始采样计算。

## 与 replay 的统计关系

与 Dashboard 的 `prepare.py` 和 `/api/trend` 使用相同物理链路口径：
对同一采样窗口及同一有向 Leaf 对的物理链路求和，

- 发送 Gbps = SUM(tx_wire_bytes) × 8 / 实际窗口纳秒数；
- 容量 Gbps = SUM(capacity_bits) / 实际窗口纳秒数。

兼容当前 node_pair 聚合记录及旧版逐端口采样；不会重复乘 circuit_count。
包含链路实际发送的 wire bytes（包括协议开销、重传等），不是端到端去重
KV payload，也不是 traffic.csv 的业务需求。TE 绕路只计入实际经过的每段
有向物理链路；TOE 重配时直接使用每个窗口的有效容量。

与 Dashboard 的全程趋势不同，绘图不再按像素宽度的时间桶平均，而使用各组
原始窗口的阶梯曲线，保留细粒度峰值和精确时间边界。即使三组的窗口边界
不同，也不插值或重采样；比较峰值时应留意不同采样粒度的影响。
缺失 Leaf 对记录的流量留空、容量按 replay 查询约定为 0；
整个缺失时间窗的两条线均留空。

如果历史仿真没有开启 `--replay` 且没有相应链路采样日志，普通 traffic.csv
或任务完成统计无法精确恢复实际物理链路发送时序，脚本会报错而非估算。

## 测试

```bash
python3 -m unittest discover -s tools/tests -p test_plot_storage_leaf_replay.py
```

测试覆盖角色与组合数、新旧日志聚合、方向过滤、容量变化、共同前缀裁剪、
不同起点和窗口边界、缺失采样、叠加和三子图输出，以及三组 smoke10ms 样本。
