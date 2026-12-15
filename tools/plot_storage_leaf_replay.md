# 批量导出 Storage → Prefill / Decode Leaf 时序图

脚本：`tools/plot_storage_leaf_replay.py`。直接读取已完成仿真的 replay 日志，
不需要启动 Dashboard、生成 SQLite 缓存或重新运行仿真。

## 使用方式

在仓库根目录执行（Python 3.9+，需要 Matplotlib 和 NumPy）：

```bash
python3 -m pip install matplotlib numpy

python3 tools/plot_storage_leaf_replay.py \
  --case-dir /mnt/yuhaoze/pd-ns3-ub/ns-3-ub/scratch/mooncake_agent_v22_wcmp \
  --throughput-scale 100000
```

`--throughput-scale` 默认 1。若 Dashboard 的 manifest 设置了
`"throughputScale": 100000`，传相同的值，发送速率及容量才会使用同一显示尺度。
不需要缩放的仿真省略该参数即可。

默认在 case 目录下的 `replay/` 或 case 根目录查找
`replay_link_samples.csv`（也支持 `.csv.gz`），从 case 根目录读取
`node.csv` 和 `topology.csv`。如果日志或拓扑位于其他目录，使用：

```bash
python3 tools/plot_storage_leaf_replay.py \
  --case-dir /data/TE \
  --replay-dir /data/TE/replay \
  --topology-dir /data/ECMP \
  --out-dir /data/plots/te \
  --throughput-scale 100000
```

若仿真未开启 `--replay` 且没有上述日志，普通 traffic.csv 或任务完成统计
无法精确恢复真实物理链路发送时序，脚本会报错而非估算。

## 输出

标准拓扑从接入关系识别角色（沿用 replay 的服务器分类及 P0–P11、
D12–D15 的约定）。Storage L53–L56 到 Prefill L37–L48 共 48 对，
到 Decode L49–L52 共 16 对；只画 Storage 发往计算 Leaf 的方向。

```text
CASE_DIR/output/storage_leaf_replay/
  storage_to_prefill/
    L53_to_L37.png
    ...
  storage_to_decode/
    L53_to_L49.png
    ...
  index.csv
```

每个有向 Leaf 对一张 PNG，包含实际发送速率（实线）、有效链路容量
（虚线）。所有组合都生成文件，包括从未观测到正流量的组合。
对于其他拓扑，如果自动识别不适用，可同时显式传入三个互不相交且
覆盖全部交换机的 Leaf 集合，如：

```bash
--storage-leaves 53-56 --prefill-leaves 37-48 --decode-leaves 49-52
```

支持逗号及闭区间组合，例如 `37-39,42`。
`--dpi 200` 可调整图片分辨率。

默认针对每一对单独去掉开头连续、实测为零的采样窗口，横轴仍为原始
仿真绝对时间；开始有流量后的所有零值和空档均保留。不把缺失样本
视作零。全程无正流量的组合保留完整时间轴并标注，以便检查容量和
缺失数据。需要比较各图同一时间范围时，使用 `--keep-leading-zero`。

`index.csv` 记录方向、状态、图片路径、绘图时间范围、首次正流量时间、
峰值发送 Gbps、实测窗口数和裁剪的零流量窗口数。不同 case 建议使用
不同输出目录，避免覆盖。

## 与 replay 的统计关系

与 Dashboard 的 `prepare.py` 和 `/api/trend` 使用相同物理链路口径：
对同一个采样窗口、同一有向 Leaf 对的物理链路求和，

- 发送 Gbps = SUM(tx_wire_bytes) × 8 / 实际窗口纳秒数；
- 容量 Gbps = SUM(capacity_bits) / 实际窗口纳秒数。

兼容当前 node_pair 聚合记录及旧版逐端口采样；不会重复乘
circuit_count。包含链路实际发送的 wire bytes（包括协议开销、重传
等），不是端到端去重 KV payload，也不是 traffic.csv 的业务需求。
TE 绕路只计入实际经过的每一段有向物理链路；不把中转路径的流量
人为累加回源/目的 Leaf 对。TOE 重配时直接使用每个窗口的有效容量。

与 Dashboard 的全程趋势不同，本工具不再做按像素宽度的时间桶
平均，而以日志原始窗口画阶梯曲线，保留细粒度峰值及精确时间边界。
采样粒度取决于仿真记录（当前默认 10 ms），旧 500 ms 无法还原
10 ms。缺失 Leaf 对记录的流量留空、容量按 replay 查询约定为 0；
整个缺失时间窗的两条线均留空。

## 测试

```bash
python3 -m unittest discover -s tools/tests -p test_plot_storage_leaf_replay.py
```

测试覆盖角色与组合数、旧端口和新 node_pair 日志、方向过滤、容量变化、
缺失窗口、前导零裁剪、图片输出，以及仓库 ECMP / TE / TOE smoke10ms
样本解析。
