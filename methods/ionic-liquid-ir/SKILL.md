---
name: ionic-liquid-ir
description: 计算无溶剂纯离子液体的近似凝聚相中红外谱。适用于用 CL&P 或 LigParGen/OPLS-AA 准备全柔性离子、用 OpenMM 采集固定电荷总电流、从已有电流重算相对谱，或筛选可用于机器学习的谱描述符。
---

# 纯离子液体的凝聚相红外谱

为每一种阳离子、阴离子及其计量比生成同条件的相对谱。默认 **300 K、1 bar**，只放入组成该盐的离子。谱来自平衡后固定体积的经典动力学。保留原子真实质量、包括 X–H 共价键伸缩在内的全部柔性自由度及固定部分电荷。输出覆盖 **400–4000 cm⁻¹**。

## 准备离子和周期盒

1. 为每种离子准备一个显式氢的单组分 SDF。确认连接关系、键级、形式电荷、质子化状态和立体化学。可用 RDKit ETKDGv3 生成初始构象。遇到身份不确定、开壳层或参数来源覆盖不到的离子，记录原因并暂存。
2. 优先选结构身份明确、成键项完整且全柔性的 CL&P 模板。其余适用离子分别用 LigParGen 3.0.1 分配 OPLS-AA 参数和**未缩放 CM1A** 电荷。向参数生成器传单个带电离子和它的整数电荷。此协议不使用中性分子的 1.14 电荷倍数、LBCC 或统一的 0.8 缩放。常规使用三次 OPLS 几何优化。显式氢计入后若仅因 BOSS 内坐标预算 `3N−6 > 450` 受限，可用 `-o 0` 从已核查构象算电荷，记录此选择。[CL&P 模板](https://github.com/paduagroup/clandp) · [LigParGen 指南](https://jorgensenresearch.com/ligpargen/guide)
3. 用 [prepare_ion.py](scripts/prepare_ion.py) 转换并校验。CL&P 输入需要模板引用的力场文件和作者的 fftool 解析器。LigParGen 输入需要同一轮生成的 OpenMM 加载脚本、XML 和 PDB。转换器核对元素与成键图、角覆盖、1–4 例外、净电荷和有限势能，并在一个扰动构象上比对 LigParGen 原生模型的能量。只校正输出小数位可解释的电荷舍入差。完整保留 improper 的原子顺序及每个离子的参数来源。[fftool](https://github.com/paduagroup/fftool)
4. 用 [pack.py](scripts/pack.py) 从整数电荷推出最简中和计量，默认装入 **200 个化学式单元**。例如 `+2/−1` 对应 200 个阳离子、400 个阴离子。Packmol 使用 2 Å 距离容差和立方盒，从 0.7 g/cm³ 开始，装箱失败才依次尝试 0.5、0.3 g/cm³。初始盒边长至少 3 nm，装完核对元素顺序、粒子数和坐标。平衡密度由后续 NPT 给出。[Packmol](https://doi.org/10.1002/jcc.21224)

下面以一价有机阳离子与四氟硼酸根为例。命令使用相对路径。Python 环境需要 OpenMM 8.6、NumPy 2 或更高版本及 filelock。离子转换另需 RDKit、NetworkX，装箱需 Packmol。已有参数 JSON 可从装箱开始，已有正式段的总电流可直接重算谱。

```bash
ligpargen -i cation.sdf -n ion -r ION -c 1 -cgen CM1A -o 3 -p native
python scripts/prepare_ion.py cation.sdf cation.json --ligpargen native/ion.openmm.py
python scripts/prepare_ion.py anion.sdf anion.json --clp clandp/BF4.zmat --fftool fftool.py
python scripts/pack.py cation.json anion.json box
python scripts/run_md.py box result --platform CUDA
```

[opls.py](scripts/opls.py) 构建与生产计算一致的势能函数。静电用 PME，实空间截断 1.0 nm，Ewald 误差容限 10⁻⁵。Lennard–Jones 的 σ、ε 均用几何混合，截断 1.0 nm 并加长程色散修正。排除 1–2、1–3 相互作用，1–4 静电和 LJ 均缩放 0.5，例外只计一次。更换参数来源时须重新核对这些约定。

## 单体系 MD 与放行条件

| 阶段 | 生产设置 | 何时进入下一阶段 |
|---|---|---|
| 能量最小化 | 最多 5,000 次，必要时追加最多 20,000 次 | 力矢量 RMS，即 √⟨∣Fᵢ∣²⟩ ≤ 10.1 kJ mol⁻¹ nm⁻¹ |
| NVT | 100 ps，300 K，LangevinMiddle，摩擦系数 1 ps⁻¹ | 温度初始化一次，步长 0.5 fs |
| NPT | 300 K、1 bar，从 2 ns 开始，各向同性 Monte Carlo 压强耦合每 100 步尝试一次 | 末两个连续 500 ps 窗口通过一次即结束。未通过每次追加 1 ns，累计最多 5 ns |
| NVE 过渡 | 20 ps，完整保留 NPT 末帧盒子和位置 | 关闭恒温与恒压，按下式转换速度，丢弃过渡段电流 |
| NVE 正式采样 | 同一个 NVE context，连续 100 ps，每 1 fs 记录一次总电流 | 数值和半段谱形均通过则完成。谱形未通过可延至 200、300 ps |

默认合计 **2.22 ns**。支持用 `--minimized cache.npz` 复用相同初始盒的最小化坐标。缓存必须含 `positions_nm` 和 `model_sha256`（该盒 `model.json` 的 SHA-256），仍需通过力检查。单体系使用独立输出目录。中断后用相同输入和参数加 `--resume` 继续。优先恢复二进制检查点，若改用可移植 XML 状态，重启记录会标明随机数流重新初始化。

**NPT 到 NVE 的速度交接。** LangevinMiddle 返回半步速度。这里的速度 Verlet 使用整步速度。在相同的末帧坐标和盒子上计算力，用原 NPT 步长 h 转换 `v_full = v_half + 0.5 h F/m`。h 用 ps，F 用 kJ mol⁻¹ nm⁻¹，m 用 Da。保存转换后的完整初态。保持盒子体积和速度，不插入固定体积 NVT，也不再次去除质心速度。若重试 NVE，直接恢复该完整初态，避免重复半步校正。[OpenMM 积分器说明](https://docs.openmm.org/latest/api-python/generated/openmm.openmm.LangevinMiddleIntegrator.html)

**NPT 筛查。** 每 5 ps 记录一次。记两个窗口均值为 A、B（B 为较晚窗口）。密度要求 ∣A−B∣/B < 2%，B 窗口变异系数 < 3%。每原子势能均值差 < 0.1 kJ mol⁻¹，B 的温度偏离目标及两窗均温差均 < 目标温度的 3%。每组分跟踪前 16 个完整离子（不足则全取），逐组分回转半径差 < 0.01 nm + 5% ∣B∣，所选 proper 二面角的平均正弦和余弦变化均 < 0.1，0.7 nm 内被跟踪异号离子的平均配位数变化 < 0.2 + 10% ∣B∣。配位数是该子集的稳定性指标。去漂移 1 ns 质心 MSD < 0.01 nm² 只标记低移动性。

**NVE 数值筛查。** 检查坐标、速度、力、能量的有限性以及温度、密度和盒子异常。过渡段、正式段分别检查每原子总能量线性漂移绝对值 < 10⁻⁴ kJ mol⁻¹ ps⁻¹、每原子总能量极差 < 0.01 × 1.5 RT、均温偏差 < 5%、首尾均温差 < 目标温度的 2%。能量与温漂筛查未通过时从保存的整步初态以 **0.25 fs** 重做过渡和正式采样一次，电流间隔仍为 1 fs。

## 从电流得到谱

[ir_signal.py](scripts/ir_signal.py) 在设备端按三个方向归约 **J(t) = Σᵢ qᵢvᵢ(t)**。包含全部原子，q 和动力学使用同一组固定部分电荷（e），v 为整步速度（nm/ps）。批量取回三个电流分量。如果从其他轨迹导入，须保留等间隔采样、原子顺序、电荷和速度的时间位置。

1. 对三个电流分量分别去均值，以零填充 FFT 求线性点积自相关，除以 N−k 得到无偏估计。取 10 ps 滞后窗，乘有限记录因子 (N−k)/N 和 Bartlett 窗 (1−k/K)，K 为窗口的最大滞后点数。
2. 偶延拓后作实 FFT 并乘采样间隔（ps），用 c = 0.0299792458 cm/ps 将频率换为 cm⁻¹。原生频率格距约 1.67 cm⁻¹。线性插值到 400–4000 cm⁻¹ 的 1 cm⁻¹ 网格，保留原始相对谱，并用该波段梯形积分生成单位面积谱。电流已是偶极矩的时间导数，不再乘 ω²，也不加量子修正或经验频率缩放。
3. 将全部正式电流等分为两半，分别用相同算法求单位面积谱。计算 **L1 = ∫ ∣S₁−S₂∣ dν̃**。阈值为 ≤ 0.25。追加采样后用全部数据重分两半，依次比较 50/50、100/100、150/150 ps。此指标只检验单条轨迹内的谱形稳定性。

```bash
python scripts/ir_signal.py result/current.npz recomputed_spectrum.npz
```

只重算谱时仅需 NumPy。输入 `current.npz` 包含 `current`（正式段 N×3 电流）和 `sample_fs`。在 `spectrum.npz` 中，`grid_cm1`、`band_power`、`area_normalized` 是 3,601 点描述符，`wavenumber_cm1`、`power` 是原生格点与谱。另存无偏自相关、实际窗函数、归一化面积及半段谱。批处理按每个体系的 `status.json` 判断是否放行。运行目录保留协议与输入哈希、阶段状态、可恢复检查点、遥测记录和质检结果。

| 最终状态 | 后续使用 |
|---|---|
| `complete` | 通过本协议的基础质检，可纳入默认描述符集 |
| `equilibration_unresolved` | 5 ns NPT 后仍未通过稳定性筛查，保留检查点 |
| `spectrum_unstable` | 数值正常，300 ps 后半段谱形仍不一致，保留电流和谱 |
| `numerical_failed` | 最小化、有限性或积分数值检查失败，按记录定位原因 |

相态单独记录为 `phase_verified=false`。固定电荷相对强度适合作为统一条件下的谱描述符。`complete` 本身不能证明充分液相平衡、扩散收敛或实验吸收强度准确。
