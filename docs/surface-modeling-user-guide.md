# Genkai 表面建模使用手册

本手册面向想用 Genkai 生成表面结构、但不参与代码开发的使用者。所有操作都通过一个命令
`genkai-surface` 和一个 YAML 任务文件完成，不需要了解各建模脚本的内部参数。

**随机生成**：`genkai-surface random -n 10 --seed 7 -o random_jobs` 从结构库 `sample/`（30 个 MP 稳定晶体、
30 个 VOC 分子）按现实规则随机组合出流水线，再 `genkai-surface run random_jobs/*.yaml`；`--list` 查看可用的晶体与方案，
`--scenarios amorphous --mlip <配置名>` 先熔融-淬火得到非晶再建表面。方案与规则见项目 README“用结构库随机生成复杂表面”。
吸附位点可以写 `site_symbols: [auto]`（表面裸露的阳离子，层状硫化物取最外层 S）；硫化物的空位写 `element: S`。

**最快的上手方式**：从 [examples/recipes](../examples/recipes) 里挑一个最接近的例子（Pt/SnO2 检测 CO、
ZnO 检测乙醇、SAM 修饰 SnO2 检测 NO2 等 12 个常见体系），复制后改晶体文件、气体名和吸附位点元素，
`./genkai run` 即可。气体直接写名字（`molecule: NO2`）。下面各节是完整说明。

## 1. 能做什么

| 方法 | 用途 | 必须提供 |
| --- | --- | --- |
| `slab` | 从块体晶体切出表面 slab（默认二维 Gauss 晶胞约化） | 块体结构 |
| `vacancy` | 在 slab 表面去掉 O 或 S 原子（表面阴离子空位） | slab |
| `doped` | 在块体晶体或 slab 中进行元素替换掺杂（支持超胞与分散/近邻排布） | 块体或 slab、基体与掺杂元素 |
| `adsorbate` | 把气体或有机分子放到表面位点上，生成不同覆盖度 | slab、分子（常见气体直接写名字，如 NO2、CO、乙醇 C2H5OH）、位点元素 |
| `cluster` | 构建 fcc/hcp/bcc 金属团簇并放到表面 | slab、金属元素、团簇大小 |
| `sam` | SAM 自组装单分子层：膦酸、羧酸、硫醇按选定结合方式锚定 | 块体或 slab、分子、结合方式、分子数 |
| `ald` | ALD 非晶覆盖层：全覆盖成膜，或部分覆盖成岛 | 块体或 slab、非晶块体、覆盖方式 |
| `amorphous_slab` | 从非晶块体切出纯非晶表面 | 非晶块体、厚度或周期数 |
| `amorphous_bulk` | 从晶体用 MLIP 熔融-淬火得到非晶块体（需要 MLIP 配置） | 晶体块体 |
| `relax` | 用 MLIP 弛豫或单点计算多帧结构（也可作流水线中间弛豫步） | 结构文件 |

用户输入的结构默认是 CIF，也可以用 POSCAR、XYZ、extxyz 等 ASE 能读取的格式。

**不启用 MLIP 时只生成结构。** 原有任务默认生成未弛豫的几何结构，用作后续计算的初始结构。
模拟计算器输出的能量没有物理意义。

安装脚本会生成 MLIP 配置与任务文件，以下方法也已支持 YAML 入口：

- SAM 能量搜索（`sam_search`）；
- 非晶表面能排序（`amorphous_surfaces`）和界面搜索（`amorphous_interface`）；
- 团簇或非晶岛的负载位置搜索（`cluster_search`）；
- 从晶体熔融-淬火得到非晶块体（`amorphous_bulk`），输出可直接交给 `amorphous_slab`、`ald`、
  `amorphous_surfaces` 作为非晶输入。手上只有晶体时，先跑它再切表面，见 5.1 节；

在 `genkai.yaml` 登记已有 MACE / UMA，在任务中写 `mlip: default` 或配置名称即可调用，
完整步骤见 [MACE / UMA 接口](mlip-interfaces.md)。Materials Project 需要联网和 API 密钥，
请先自己下载 CIF 文件，再作为 `bulk` 输入。

## 2. 安装

需要 Python 3.11 或更高版本（推荐 3.12）。下面使用的是只含建模部分的 `SAGE` 分支。

### 2.1 获取代码并安装（Linux、WSL、超算登录节点）

```bash
git clone -b SAGE --single-branch https://github.com/alekseyevich180/Genkai_Agent.git SAGE
cd SAGE
./install.sh
source .venv/bin/activate
```

`install.sh` 会在仓库内创建 `.venv`，安装建模依赖和测试工具，然后检查 `genkai-surface` 并跑一组快速测试。
有 `uv` 时用 `uv`，没有时用 `pip`。常用选项：

| 选项 | 作用 |
| --- | --- |
| `--mace-python PATH --mace-model PATH` | 连接用户已安装的 MACE 和本地模型 |
| `--uma-python PATH` | 连接用户已安装的 UMA |
| `--configure-only` | 修改环境路径后重新准备项目依赖，不安装 MLIP |
| `--non-interactive` | 自动检测，不交互提问 |
| `--system-site-packages` | 让环境能看到集群模块提供的包（如预装的 torch） |
| `--python PY` | 指定 Python 解释器 |
| `--dry-run` | 只显示将要执行的命令 |

全部选项见 `./install.sh --help`。

脚本不安装 MLIP、PyTorch、CUDA 或模型；它创建独立项目环境复用已有后端。
安装后可直接使用 `./genkai`，无需激活环境：

```bash
./genkai doctor
./genkai check tasks/sam_search.yaml
./genkai run tasks/sam_search.yaml
```

### 2.2 Windows 电脑

`install.sh` 也可以在 Git Bash 里运行。没有 Git Bash 时，在 PowerShell 中手动安装：

```powershell
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[test]"
genkai-surface setup
```

### 2.3 确认安装成功

```bash
genkai-surface methods
```

如果提示找不到 `genkai-surface`，先确认已经激活 `.venv`。下面的写法完全等价，任何时候都可以用：

```bash
python -m genkai.modeling.surface.app.jobs methods
```

## 3. 三步上手

```bash
# 1. 生成模板：带中文注释，列出该方法的全部参数
genkai-surface template sam -o my_sam.yaml

# 2. 用文本编辑器打开 my_sam.yaml，把 <...> 换成自己的文件，再检查一遍（不会运行）
genkai-surface check my_sam.yaml

# 3. 运行
genkai-surface run my_sam.yaml
```

运行结束后，屏幕上会显示每个结构文件的检查结果，输出都在任务文件里 `output` 指定的目录中。

可以先跑仓库自带的示例，看看效果（每个示例在普通电脑上需要几秒到半分钟）：

```bash
genkai-surface run examples/surface_jobs/05_sam_sno2_butanoic.yaml
genkai-surface run examples/surface_jobs/*.yaml        # 全部示例（Windows 上也可以这样写）
```

示例的说明见 [examples/surface_jobs/README.md](../examples/surface_jobs/README.md)。

## 4. 任务文件写法

### 4.1 基本结构

```yaml
method: sam                     # 建模方法
output: runs/sam_sno2           # 输出目录（可以不写，默认是 runs/<任务文件名>）
description: SnO2(110) 上的丁酸 SAM   # 备注，会记进 manifest.json（可以不写）

bulk: inputs/SnO2.cif
molecule: inputs/butanoic_acid.xyz
binding_mode: monodentate
counts: [1, 2]
```

用 `genkai-surface methods <方法名>` 查看某个方法的全部参数、默认值和组合规则。

### 4.2 规则

- **相对路径以任务文件所在目录为准**，与在哪个目录下运行命令无关。
- **Windows 路径**请用正斜杠：`D:/data/SnO2.cif`；或用单引号：`'D:\data\SnO2.cif'`。
  不要用双引号括反斜杠路径，YAML 会把 `\U`、`\n` 当成转义字符。
- 路径里有空格时，用单引号括起来：`surface: 'inputs/CeO2 (1 1 1).cif'`。
- **晶面**写成带引号的字符串（`"110"`、`"0001"`、`"1-10"`）或列表（`[1, 1, 0]`）。
- 多个数可以写成列表 `[1, 2]`，也可以写成 `1, 2`。
- 行首加 `#` 表示注释；不写的参数使用默认值。
- 文件请保存为 UTF-8 编码。
- 计算器、设备、模型统一写入 `genkai.yaml`，任务只用 `mlip: default` 或配置名称选择。
  `formula` 等联网参数仍不开放；请提供本地结构。

### 4.3 一个文件写多个任务，或把任务串联起来

```yaml
jobs:
  - method: amorphous_slab
    output: runs/chain/amorphous
    amorphous: inputs/a-SnO2.vasp
    thickness: 8

  - method: sam
    output: runs/chain/sam
    surface: runs/chain/amorphous/amorphous_slab_000.extxyz   # 用上一个任务的输出
    molecule: inputs/butanoic_acid.xyz
    binding_mode: bidentate
    counts: [1]
```

任务按顺序运行。`check` 时第二个任务的输入还不存在，会提示“会由前面的任务生成”。
同一个文件里的某个任务失败后，后面的任务会被跳过。

### 4.4 流水线：自动串联（推荐）

`jobs:` 需要手写上一步的输出文件名。写成 `pipeline:` 时，每一步自动接上一步的结构，
`check`/`run` 命令不变（会自动识别流水线文件）：

```yaml
output: runs/pt_on_reduced_sno2       # 可选；默认 runs/<文件名>
pipeline:
  - method: slab
    bulk: inputs/SnO2.cif
    facet: "110"
    repeat_xy: [2, 4]                 # 面内超胞在第一步一次定够，后面的步骤不再扩胞
  - method: vacancy
    vacancy_counts: [1]
    samples_per_count: 2
    pick: all                         # 两个空位构型都往下做（两条分支）
  - method: cluster
    cluster_element: Pt
    cluster_atoms: 13
    cluster_structures: [fcc]
  - method: adsorbate
    molecule: inputs/CO.xyz
    site_symbols: [Pt]
```

规则：

- **顺序**：`[doped(体相) →]` 体相（`amorphous_bulk`）→ 表面（`slab`/`amorphous_slab`/`amorphous_surfaces`）→ 晶格缺陷（`vacancy`/`doped`）→ 覆盖层（`ald`/`amorphous_interface`）→ 负载团簇（`cluster`/`cluster_search`）→ 有机修饰（`sam`/`sam_search`）→ 气体吸附（`adsorbate`）；`relax` 可插在任意一步之后。全部 14 种方法均已支持在 `pipeline:` 中串联；同一层可以重复，倒序需在顶层写 `allow_order: true`。
- **接线**：第一步自己写输入（`bulk`、`crystal`、`amorphous` 或 `surface`）；后面的步骤不要写
  `surface`、`input`、`amorphous`，流水线会接上一步的结构。步骤里不能写 `output`。
- **`pick`**：`first`（默认）、一个序号或序号列表（从 0 开始，如 `[0, 2]`）、`all`，或 `lowest_energy`。
  `all` 会把每个候选都变成一条分支；分支总数超过 `max_branches`（默认 20）时停止。
- **按能量挑选**（需要 MLIP，只在获准的服务器上运行）：在顶层写 `mlip: <genkai.yaml 中的配置名>`，
  步骤里写 `pick: lowest_energy`。流水线先用该模型弛豫这一步的全部候选（方法 `relax`），按化学组成分组，
  每组保留能量最低的 `pick_count` 个（默认 1），选中的是弛豫后的结构。能量只在同一步、同一分支、同一组成
  的候选之间比较（例如 1 个空位和 2 个空位各取最低，变成两条分支）；不会使用模拟计算器的能量。
- **中间弛豫**：`- method: relax` 可以放在任意一步之后，用顶层 `mlip`（或该步自己写的 `mlip`）
  弛豫当前结构再往下做；`fmax`、`max_steps` 默认读取 genkai.yaml 的 settings，`max_steps: 0` 只算单点。
- **原子来源**：每个原子带一个来源标签 `component`（substrate、overlayer、cluster、sam、adsorbate）。
  后面的步骤据此避开前面加上的东西：空位只取基底的 O（流水线默认只取表面 2.5 Å 内，写了 `surface_depth`
  或 `z_frac_*` 就按你写的）；团簇放到下面没有其他添加物的位置，并以基底/覆盖层的局部表面为高度；
  SAM 只锚定在基底/覆盖层上；被团簇、SAM 或分子盖住的吸附位点会被排除（`site_components` 可进一步限定）。
- **ALD 的限制**：已有团簇、SAM 或分子时，全覆盖膜（overcoat）不能做，会报错；岛状覆盖会避开它们。
  ALD 岛为了留出间距可能扩大面内超胞，前面加上的团簇等会随超胞一起重复（覆盖度不变）。
- **真空**：每一步后自动把顶部真空补到 `min_vacuum`（默认 10 Å）；固定原子保持不变。
- **体系分类与分步路由**：可在任务/流水线顶层手动设置 `system_type:`（`auto`、`inorganic`、`magnetic`、`catalysis`、`solvated`、`molecule`、`mof`、`molecular_crystal`，单步也可单独覆盖），并配合 `mlip: auto` 按“体系类型 × 计算阶段”自动匹配 `genkai.yaml` 中的 UMA 任务头（`omat`/`oc25`/`omol`/`odac`/`omc`；`sam`/`cluster` 的 `pick: lowest_energy` 也会自动走 `oc25`）；也可用 `mlip_routes:` 显式覆写特定步骤。
- **断点续跑**：长流水线中途因超时/参数微调中断后，执行 `./genkai run --resume <文件>.yaml`，已完成且参数与输入未变的步骤会自动跳过并保留已有输出，仅从中断或改动处继续。
- **结果**：`<output>/pipeline_structures.extxyz` 是全部最终结构，每个结构的 `pipeline_label` 记录来源，
  如 `slab#0 > vacancy#1 > cluster#0 > adsorbate#0`；`pipeline_manifest.json` 记录每一步的运行、候选、
  选择和补真空情况。每一步的输出在 `<output>/<序号_方法>/<分支>/`，各自有 `manifest.json` 和 `run.log`。
  完成后可用 `./genkai report <output> --copy-structures` 一键汇总每步最优结构、物理指标与预览图。

示例：`examples/surface_jobs/09_pipeline_vacancy_cluster_water.yaml`、`10_pipeline_vacancy_sam_water.yaml`
（只生成结构）；`examples/mlip_jobs/06_pipeline_energy_pick.yaml`（按能量挑选，需要 MLIP）。

## 5. 各方法要点

- **slab**：不写 `facet` 时，按内置稳定晶面表选择。表里有 CeO2、TiO2、SnO2、RuO2、IrO2，
  以及 fcc、bcc、hcp 金属，岩盐、萤石、金红石结构。表里没有的材料会停下并提示，请写 `facet`。
  晶面指数默认相对常规晶胞。默认开启二维面内 Gauss 晶胞约化（避免斜六方/刚玉等切面扩出过大超胞；
  `no_reduce_in_plane: true` 可关闭）；需要近似正交面内超胞时可设 `orthogonalize_ab: true`，
  担心超胞过大可设 `max_atoms` 上限（通过 `bulk` 自动切面的 `sam`/`ald`/`sam_search`/`amorphous_interface` 同样支持 `no_reduce_in_plane`、`orthogonalize_ab`、`slab_max_atoms`）。
- **vacancy**：默认处理 O 空位，硫化物可写 `element: S`。`z_frac_min`/`z_frac_max` 按整个晶胞高度的分数坐标计算；
  slab 放在晶胞底部时，表层原子的 z 通常远小于 1；推荐优先使用 `surface_depth`（按表面深度 Å 筛选）。
- **doped**：支持块体或 slab 的元素替换掺杂（`host_element`、`dopant_element`、`dopant_counts`、`placement: spread|random|nearest`）；
  体相掺杂后串接 `amorphous_bulk` 时，流水线默认给 `amorphous_bulk` 设 `supercell: [1, 1, 1]` 避免掺杂数倍增。
- **adsorbate**：`site_symbols` 是吸附位点的表面元素，如 `Ce`。放置多个分子时，程序不检查分子之间的重叠，
  大分子在小晶胞上可能出现原子过近，检查结果会标为 WARN，请换大晶胞或减少分子数。
- **cluster**：`cluster_element` 和 `cluster_bulk_file` 至少写一个；大小用 `cluster_atoms`、`cluster_layers`、
  `cluster_radius` 三选一。团簇按几何规则放置，没有做优化。
- **sam**：`binding_mode` 由使用者选择。膦酸可选 monodentate、bidentate、tridentate；羧酸可选 monodentate、
  bidentate；硫醇可选 top、bridge、hollow、fcc、hcp。酸性 H 默认这样处理：在含 O 的表面转移成表面 OH，
  在金属表面直接去掉。分子里有多个锚定基团时，需要写 `anchor_kind`。
- **ald**：`coverage: full` 时必须写 `thickness`（膜厚，Å）。能晶格匹配时整体应变成膜，不能时切割并修复接缝；
  `film_fit` 可以指定方式。`coverage: partial` 时用 `island_atoms` 或 `island_radius` 控制岛的大小；
  不写 `facet` 时，岛放在最稳定晶面上。
- **amorphous_slab**：只保留不需要删除原子的切割位置，以保持化学计量；`samples` 控制切出几个不同的表面。
- **amorphous_bulk**：需要 `mlip`。流程为 扩胞（`min_atoms`，默认 150，自动选接近立方的超胞；或直接写
  `supercell`）→ 按 `density` 缩放（不写则保持晶体密度，非晶氧化物通常低 5–10%）→ 在 `melt_temperature`
  熔融 `melt_ps` → 以 `quench_rate`（K/ps）线性降温到 `final_temperature` → 退火 `anneal_ps` → 弛豫原子和晶胞。
  默认 3000 K / 10 ps、50 K/ps、300 K / 10 ps，共约 7.4 万步 MD，只在获准的 GPU 服务器上运行。

### 5.1 只有晶体时：先得到非晶块体，再切出表面

一个任务文件里串联两个任务即可（完整示例见 `examples/mlip_jobs/05_crystal_to_amorphous_slab.yaml`）：

```yaml
jobs:
  - method: amorphous_bulk
    mlip: default
    output: runs/a_sno2/bulk
    crystal: inputs/SnO2.cif
    density: 6.4            # 按文献或实验确认
    samples: 2
  - method: amorphous_slab
    output: runs/a_sno2/slab
    amorphous: runs/a_sno2/bulk/amorphous_bulk_000.extxyz
    thickness: 10
```

使用切出的表面之前，先看 `runs/a_sno2/bulk/amorphous_bulk_manifest.json`：

- `melt_rms_displacement_A`：熔融阶段各元素的均方根位移。小于 1.5 Å 会给出警告，说明晶体可能还没熔化——
  完整晶体在 MD 中会明显过热，要提高 `melt_temperature` 或延长 `melt_ps`；
- `diagnostics.pairs` 与 `crystal_diagnostics.pairs`：非晶与晶体的配位数分布、RDF 第一峰位置，
  完整 g(r) 在 `amorphous_bulk_rdf.json`；
- `delta_e_vs_crystal_eV_per_atom`：相对弛豫晶体的能量，应为正值；
- 结构取决于势函数、温度程序和降温速率（远快于实验），用于研究前应与实验 PDF/配位数或 DFT 对照，
  并用 `samples` 做多个独立样本。

## 6. 看结果

每个任务的输出目录里有：

| 文件 | 内容 |
| --- | --- |
| 主结构文件（见下表） | 生成的结构 |
| `exports/` | 额外导出的 CIF 或 POSCAR，便于用 VESTA 查看或作为 DFT 输入（sam、ald、amorphous_slab） |
| `manifest.json` | 运行记录：输入文件和它们的 sha256、参数、软件版本、每个结构的检查结果 |
| `job_resolved.yaml` | 实际运行的任务（路径已展开），可用来复现 |
| `run.log` | 方法本身的完整输出；出错时先看这里 |

| 方法 | 主结构文件 |
| --- | --- |
| slab | `slab.extxyz`（另有 POSCAR 格式的 `slab.vasp`；`export_relaxed: true` 时另有 `slab_relaxed.extxyz`） |
| vacancy、adsorbate | `structures/*.cif`、`vacancy_structures.extxyz` / `adsorbate_structures.extxyz`（MLIP 最优：`stable_vacancy_structure.extxyz` / `single_adsorbate_best.extxyz`） |
| doped | `doped_structures.extxyz`（及单帧 `doped_NNN.extxyz`） |
| cluster | `*_on_surface.cif`、`cluster_structures.extxyz` |
| sam / sam_search | `sam_structures.extxyz` / `sam_search_structures.extxyz` + `sam_search_best.extxyz` |
| ald | `ald_structures.extxyz` |
| amorphous_slab / amorphous_surfaces / amorphous_interface | `amorphous_slab_structures.extxyz` / `amorphous_surfaces_ranked.extxyz` + `surface_best.extxyz` / `amorphous_interfaces_ranked.extxyz` + `interface_best.extxyz` |
| cluster_search | `mlip_output/mlip_best_structure.extxyz`、`mlip_output/cluster_search_structures.extxyz`、`cluster_search_manifest.json` |
| amorphous_bulk / relax | `amorphous_bulk_structures.extxyz` / `relaxed_structures.extxyz` |

运行完成后可执行一键汇总命令，自动生成 `REPORT.md`、`report_summary.json`、各阶段顶视/侧视 PNG 预览图，并可选统一归档最优结构：

```bash
./genkai report runs/my_pipeline --copy-structures
```

extxyz 文件可以包含多个结构（多帧），并保留固定原子的信息，可以用 OVITO 或 `ase gui 文件名` 打开。
CIF 不保存固定原子信息。

空位和吸附方法的输出目录里还有一些文件名带 stable、relaxed、best 的 CIF（如 `stable_vacancy_structure.cif`、
`surface_relaxed.cif`、`single_adsorbate_best.cif`），以及能量表格和图。它们来自这两个脚本的能量计算流程。
未启用 MLIP 时，计算器为 `none`，这些文件要么没有弛豫，要么按模拟能量挑选。
启用 MLIP 后使用真实预测能量；具体模型、环境、计算参数和证据级别记录在 `manifest.json`。
请只使用 `structures/` 里的结构。

屏幕上的检查结果：

- **PASS**：结构可以读取、没有原子过近、有真空层，extxyz 文件里有固定原子。
- **WARN**：结构生成了，但有需要人工检查的问题。
  - 原子过近：最小接触比小于 0.6，即原子间距小于两原子共价半径之和的 0.6 倍。
  - 真空层小于 5 Å。
  - extxyz 里没有固定原子。
  - 真实 MLIP 物理告警（也会将步骤状态升级为 WARN）：弛豫步数耗尽仍未收敛至 `fmax`、`amorphous_bulk` 熔融位移不足（< 1.5 Å）、`cluster_search` 最优构型脱附或形貌筛选失败、`sam_search` 锚定键断裂。
- **FAIL**：方法运行出错或没有生成结构。屏幕上会显示最后几行输出，完整内容见 `run.log`。
- **SKIP**：同一任务文件里前面的任务失败，这个任务没有运行。

## 7. 在超算上使用

安装方法与第 2 节相同（Linux）。结构生成只用 CPU，每个任务通常只需要几秒到一分钟，
一般可以直接在登录节点运行：

```bash
source .venv/bin/activate
genkai-surface run my_job.yaml
```

如果所在中心不允许在登录节点运行程序，可以通过 PJM 提交。下面是模板，`<...>` 按中心的说明填写。
这份模板还没有在超算上实际提交验证过。

```bash
#!/usr/bin/env bash
#PJM -N surface_jobs
#PJM -L rscgrp=<CPU 资源组>
#PJM -L node=1
#PJM -L elapse=1:00:00
#PJM -j
#PJM -S

set -euo pipefail
cd "${PJM_O_WORKDIR}"
source <仓库路径>/.venv/bin/activate
genkai-surface run --quiet my_job.yaml
```

用 `pjsub 脚本名.sh` 提交。`--quiet` 只显示检查结果，方法本身的输出写进各任务的 `run.log`。

## 8. 常见问题

| 现象 | 处理 |
| --- | --- |
| 找不到 `genkai-surface` | 先激活 `.venv`；也可以用 `python -m genkai.modeling.surface.app.jobs` |
| `YAML 格式错误` | 检查缩进和冒号后的空格；Windows 路径用 `/` 或单引号 |
| `xxx 没有参数 yyy，是不是 zzz？` | 参数名拼错了；用 `genkai-surface methods <方法名>` 查看全部参数 |
| `calculator 不能设置` | 目前只开放结构生成，删掉这一行 |
| `输出目录已有内容` | 换一个 `output`，或删除旧目录，或加 `--resume`（断点续跑跳过已完成步骤），或加 `--overwrite`（旧文件不会被删除） |
| slab 不写 facet 时报错要求审核 | 材料不在内置稳定晶面表里，请写 `facet` |
| 吸附结构标为 WARN（原子过近） | 多个大分子挤在小晶胞里；换大晶胞（slab 的 `min_lateral_size` 或 `repeat_xy`）或减少分子数 |
| 中文注释显示乱码或读取失败 | 把任务文件另存为 UTF-8 编码 |

## 9. 反馈问题

请把以下内容发给维护者：

- 任务文件；
- 输出目录里的 `job_resolved.yaml`、`run.log`、`manifest.json`；
- `genkai-surface run` 在屏幕上的输出。

如果输入结构不方便公开，可以只发这几个文本文件。
