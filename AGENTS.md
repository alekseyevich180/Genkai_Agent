# SAGE 分支工作指南

## 项目工作原理（先读这一节）

SAGE 把晶体和分子结构组装成气敏研究用的表面模型：先生成几何结构，需要时再用 MLIP（UMA/MACE）
计算能量、弛豫和挑选。使用者只写 YAML，统一用 `genkai-surface`（服务器上是 `./genkai`）运行；
代码在 `src/genkai/modeling/surface/`，按层次单向依赖：`structure_io` ← `mlip` ← `builders` ← `screening` ← `app`。

```text
输入：结构库 sample/（MP 晶体 + PubChem VOC 分子，见下文）、examples/recipes 的配方、或自己的 CIF/XYZ
  │   genkai-surface random   从库里按规则随机组合，写出流水线文件（app/random_jobs.py）
  │   手写 / 复制配方          examples/recipes/*.yaml
  ▼
流水线文件（顶层 pipeline: 步骤列表）——app/pipeline.py
  │   按层级检查顺序：[doped(体相) →] amorphous_bulk → slab/amorphous_slab/amorphous_surfaces
  │   → vacancy/doped → ald/amorphous_interface → cluster/cluster_search → sam/sam_search → adsorbate
  │   （relax 可插在任意一步之后；全部 14 种方法均已接入流水线）
  │   自动把上一步选中的结构接到下一步的输入；pick 选候选（first/序号/all/lowest_energy）
  │   支持 mlip: auto / mlip_routes 按方法路由、--resume 断点续跑（保留上游校验和）
  │   每步之后补原子来源标签、补顶部真空、保留固定原子、记录谱系
  ▼
每一步 = 一个普通任务（app/jobs.py）：按参数表和方法自己的 argparse 校验（含物理任务头提示）→ 在子进程
  │   （或 MLIP 环境）里运行方法 → 读回全部结构做检查 + 方法 manifest 物理告警升级（未收敛/未熔融/脱附/脱锚 → WARN）
  │   → 写 manifest.json（含 job_fingerprint）和 run.log
  ▼
方法（builders/ 生成结构；screening/ 能量搜索与弛豫；mlip/ 计算器、采样器、genkai.yaml 配置与路由）
  ▼
输出：每步的 extxyz 候选（统一含 *_best.extxyz）+ manifest；最终 pipeline_structures.extxyz
      + pipeline_manifest.json；可用 app/report.py（./genkai report）一键生成 REPORT.md、JSON 与顶/侧视图
```

必须知道的约定：

- **原子来源标签**：extxyz 的逐原子数组 `component`（substrate、overlayer、cluster、sam、adsorbate）。
  基底与覆盖层是“表面”；后面的步骤避开其他部分，被别的部分盖住的位点不再使用。没有标签的结构视为全部基底。
- **结构 vs 能量**：不写 `mlip` 时只生成未弛豫几何（`calculator=none`，证据等级 heuristic/mock），
  不得当作能量、吸附能或弛豫结果。写了 `mlip:`（genkai.yaml 中的配置名）才算真实 MLIP 能量
  （`mlip_predicted`；EMT 为 `empirical_potential`，仅金属与测试）。能量只在同一步、同一分支、同一组成内比较。
- **可复现**：`genkai-surface random --seed N` 生成同一组任务；每次运行的输入哈希、参数、命令和结果都在 manifest 里。
- **最常用的命令**：

  ```bash
  ./genkai random --list                               # 看库里能用的晶体、晶面、场景和分子
  ./genkai random -n 10 --seed 7 -o random_jobs        # 随机生成 10 个流水线
  ./genkai check random_jobs/*.yaml                    # 只检查（含 MLIP 路由与物理提示）
  ./genkai run --resume random_jobs/*.yaml             # 运行 / 断点续跑（MLIP 场景在服务器上运行）
  ./genkai report random_jobs/runs/<任务名> --copy-structures  # 一键汇总报告与多视角预览图
  ```

- **加一种新的建模方法**：在 `builders/` 写库函数与 `_build_parser()`/`main()`；给新原子打 `component` 标签，
  写出保留固定原子的 extxyz 候选文件；在 `app/jobs.py` 登记参数表；在 `app/pipeline.py` 的 `STEP_KINDS`
  登记层级、输入参数、候选文件和标签；需要随机生成时在 `app/random_jobs.py` 加场景；补测试、冒烟用例和文档。

## 分支定位

`SAGE` 分支由 `main`（提交 `4c7b0bc`）精简而来，只保留表面建模和 MLIP 筛选层，用于在服务器上
加入和运行 MLIP 测试。2026-11-16 创建。

- 保留：7 种结构生成方法、`genkai-surface` 任务文件入口、MLIP 筛选层（calculators、sam_search、
  amorphous_screen、cluster_search）、PToModel 建模计划、artifact 与运行清单契约、surface-modeling Skill 的
  薄入口与示例结构、建模冒烟测试、相关测试和测试结构。
- 删除：Agent 运行时（`agents/Agent/*.py`、`src/agent/`）、Web 界面、论文 PDF 抽取与 LLM、`genkai.cli`
  与 `genkai.workflows`（`genkai-workflow` 命令）、`genkai.mlip`/`compute`/`datasets`（训练与 VASP 适配器）、
  其他 Skill、知识图谱、`legacy/`、main 的 Harness 脚本和发布流程。
- 建模代码此后在 SAGE 上继续开发（MLIP 配置、OOM 回退、周期 GP 采样器等），2026-11-24 起
  `src/genkai/modeling/surface/` 又按职责拆成子包（见“目录结构”），与 `main` 的平铺布局不再一致。
  `literature/surface/__init__.py` 和 `core/catalog.py` 里仍以字符串形式提到已删除的模块，只有调用这些
  延迟导出时才会报错，建模代码不调用它们。

### 与 main 同步

- **不要再用 `git checkout main -- src/genkai/modeling`**：main 的平铺文件会覆盖 `surface/` 顶层的转发模块，
  形成两份实现（`tests/architecture/test_surface_layout.py` 会失败）。`src/genkai/contracts` 等未改布局的目录
  仍可按路径检出。不要直接 `git merge main`：会把已删除的部分带回来。
- 从 main 取某个建模文件：按下表放到新位置，再改相对导入（子包内同组模块仍用 `.x`；`structure_io` 用
  `..structure_io`；跨组用 `..mlip.x`、`..builders.x`），然后在 SAGE 上运行验证。例如
  `git show main:src/genkai/modeling/surface/sam.py > src/genkai/modeling/surface/builders/sam.py`。
  SAGE 上的版本多已改过，先对比差异再合并，不要整文件覆盖。

  | main 路径（`src/genkai/modeling/surface/`） | SAGE 路径 |
  | --- | --- |
  | `calculators.py`、`search_sampler.py`*、`mlip_config.py`* | `mlip/` |
  | `slab.py`、`materials_project_slab.py`、`substrate.py`、`sites.py`、`vacancy.py`、`adsorbate.py`、`sam.py`、`amorphous_overlayer.py`、`amorphous_slab.py`、`metal_cluster/` | `builders/` |
  | `sam_search.py`、`amorphous_screen.py`、`cluster_search.py` | `screening/` |
  | `jobs.py`、`setup.py`* | `app/` |
  | `structure_io.py`、`executor.py`、`facade.py`、`__init__.py` | 原位置 |

  \* 只在 SAGE 上存在。
- 把 SAGE 上的改进带回 main：在 main 上按上表反向放回平铺位置并改回相对导入；`git cherry-pick` 只适合
  不涉及 `surface/` 文件移动的提交。**不要把 SAGE 合并进 main**：精简提交会删除 main 的大部分内容。
- 两个分支都改过的文件（如本文件、README、pyproject.toml、冒烟脚本、`schema/task_parameter_schema.json`）
  按分支各自维护。

## 目录结构

- `src/genkai/modeling/surface/`（2026-11-24 按职责拆分；依赖方向
  `structure_io` ← `mlip` ← `builders` ← `screening` ← `app`）：
  - `structure_io.py`：结构文件约定、真空层保障（`ensure_vacuum_gap`）和结构检查，所有子包共用。
  - `mlip/`：`calculators.py`（none/emt/MACE/UMA、`relax_with_stats`、任务头检查、证据等级）、`search_sampler.py`
    （Optuna TPE 与共享周期 GP）、`mlip_config.py`（`genkai.yaml`、可选 `routes:` 与 `mlip: auto` 方法路由、
    `physical_suitability_advisory` 物理适用性提示、无模型环境检查、OOM 回退配置）。
  - `builders/`：切面 `slab.py`（默认二维 Gauss 面内晶胞约化、`--orthogonalize-ab`、`--max-atoms`）、Materials Project 读取
    `materials_project_slab.py`（需要联网，可选依赖 `mp-api`）、`substrate.py`（共享基底加载与 bulk 切面选项）、
    `sites.py`、内置气体 `molecules.py`、空位 `vacancy.py`、元素替换掺杂 `doped.py`、吸附 `adsorbate.py`、
    SAM `sam.py`、ALD `amorphous_overlayer.py`、纯非晶表面 `amorphous_slab.py`、团簇 `metal_cluster/`，以及
    非晶块体 `amorphous_bulk.py`（晶体 → 扩胞/密度缩放 → Langevin 熔融-淬火-退火 → 弛豫，支持微扰与升温重试，
    输出可作为 `amorphous_slab`/ALD/`amorphous_screen` 的 `--amorphous`；需要有力的计算器，`none` 被拒绝，
    `--dry-run` 只准备超胞）。
  - `screening/`：SAM 锚定搜索 `sam_search.py`、非晶表面/界面筛选 `amorphous_screen.py`、团簇与岛放置搜索
    `cluster_search.py`、多帧结构的弛豫/单点 `relax.py`（流水线按能量挑选和中间弛豫用）；统一产出 `*_best.extxyz` 与收敛统计。
  - `app/`：任务文件入口 `jobs.py`（console script `genkai-surface`，支持 `--resume` 断点续跑与 manifest 告警升级）、
    流水线 `pipeline.py`（`pipeline:` 文件自动串联全部 14 种方法，支持 `mlip: auto` / `mlip_routes` 与上游校验和稳定续跑）、
    随机生成 `random_jobs.py`（`genkai-surface random` 从结构库按规则随机组合流水线）、
    一键汇总报告 `report.py`（`genkai-surface report`，支持 `pipeline`/`multi_step`/`single_job`，输出 `REPORT.md`、`report_summary.json`、顶/侧视 PNG 及可选结构归档）、
    安装向导 `setup.py`（`install.sh` 调用）。面向使用者统一走 `./genkai` / `genkai-surface`。
  - `executor.py`、`facade.py`：论文建模计划的 structure-only 执行。
  - 顶层的 `slab.py`、`jobs.py`、`metal_cluster/` 等旧路径是**转发模块**，只为服务器上已有脚本（hooks、
    `test_interface_kernels.py`、旧 `./genkai` 启动器、`python -m genkai.modeling.surface.<旧名>`）保留，
    不含代码；仓库内的代码和文档只用新路径。
- `src/genkai/modeling/`：PToModel（`mapping.py`、`ptomodel.py`、`checklist.py`、`schema/`）。
- `src/genkai/contracts/`、`src/genkai/workflow/`：artifact、`RunManifest`、阶段图和清单存储。
- `src/genkai/literature/surface/`：只保留 `artifacts.py`（读取已保存的抽取结果）和 `core/` 词表。
- `agents/Agent/skills/surface-modeling/`：各方法的薄入口脚本、`SKILL.md`、示例结构。
- `examples/surface_jobs/`：`genkai-surface` 示例任务文件；运行结果写到 `runs/`，已忽略。
- `sample/`：用户准备的结构库（2026-11-25 加入）：`crystals/`（30 个 MP 2026-09-28 凸包稳定晶体 + 2 个非稳定
  AB2O3 参考相，cif/vasp/extxyz/常规胞与 metadata）、`molecules/`（30 个 PubChem 核对身份、RDKit ETKDGv3+MMFF94s
  生成的 VOC 分子，xyz/sdf/extxyz）、`crystals/catalog.json`、`molecules/catalog.json`、来源记录与 SHA256SUMS。
  `genkai-surface random` 默认读这里；库自己的说明见 `sample/README.md`，`sample/.venv` 不提交。
  晶面规则（`random_jobs.PHASE_FACETS`）已用切面方法对 32 个晶体逐一验证（全部得到化学计量 slab）；
  极性终止面（部分钙钛矿、尖晶石 (001)）在生成的文件里注明。
- `examples/recipes/`：常见气敏体系的流水线配方（10 个只生成结构、2 个需要 MLIP），输入结构在 `inputs/`
  （SnO2、ZnO 纤锌矿、CeO2(111) slab、非晶 SnO2/TiO2、丁酸），运行结果写到 `runs/`，已忽略。
  `tests/modeling/test_recipes.py` 检查全部配方。气体名表（G2 几何）归 `builders/molecules.py`，
  吸附方法的 `molecule` 可写气体名或文件；流水线的吸附步骤默认 1 个分子、uniform。
- `scripts/run_modeling_smoke.py`：建模冒烟测试。
- `tests/`：`modeling/`、`contracts/`、`architecture/`、`workflow/`、`integrations/`；测试结构在
  `tests/amorphous/`、`tests/se4c02105_surface_fullrun/automatic_modeling/`、`tests/fixtures/`。
- `docs/surface-modeling-user-guide.md`：给使用者的手册；`docs/artifact-contracts.md`：artifact 契约。
- `install.sh`：安装脚本；`.github/workflows/test.yml`：SAGE 分支的 CI。
- `work_logs/`：工作日志（含 main 的历史日志）；`work_log.md` 只作索引。

## 架构规则

- 稳定实现放在 `src/genkai/`，使用 `genkai.*` 导入；Skill 脚本只做 `from genkai... import *` 加 `main` 转发。
- 依赖方向：`skills` → `modeling` → `contracts`；`tests/architecture/` 检查导入边界和薄入口。
- `modeling/surface/` 内部：`mlip/` 不导入 builders/screening/app，`builders/` 不导入 screening/app，
  `screening/` 不导入 app；新模块放进对应子包，不再放在 `surface/` 顶层。仓库内任何代码不得经由旧路径
  转发模块导入。`tests/architecture/test_surface_layout.py` 检查分层、转发模块不含代码、新旧路径是同一个模块对象，
  以及旧路径 `python -m` 仍可运行。
- 公共 artifact 通过 `genkai.contracts` 和 `RunManifest` 传递。
- 修改某个方法的命令行参数时，同步 `jobs.py` 的参数表；`tests/modeling/test_surface_jobs.py` 会检查。
- 串联顺序（`app/pipeline.py` 的 `STEP_KINDS`）：`[doped(体相) →] amorphous_bulk → slab/amorphous_slab/amorphous_surfaces → vacancy/doped → ald/amorphous_interface → cluster/cluster_search → sam/sam_search → adsorbate`（`relax` 可放在任意一步之后）；倒序需 `allow_order: true`。全部 14 种方法均已接入流水线；新增方法进入流水线时需在 `STEP_KINDS` 登记层级、输入参数、候选文件和新原子的 `component`，并写出保留固定原子和标签的 extxyz 候选文件。
- 流水线按能量挑选与续跑：`pick: lowest_energy`（`pick_count`）先用顶层 `mlip`（或 `mlip_routes.relax`）调用 `screening/relax.py` 弛豫全部候选，再按化学组成分组取最低；`method: relax` 是可放在任意位置的中间弛豫步。能量只在同一步、同一分支、同一组成内比较，`relax` 拒绝 `calculator=none`。`run --resume` 基于 `job_fingerprint`（兼容无指纹历史 manifest）跳过已完成且输入未变的步骤，并在流水线续跑时复用上游中间 extxyz 文件以保持下游 SHA-256 稳定。

### 结构文件约定

实现位于 `genkai.modeling.surface.structure_io`。

- 用户输入默认 CIF，也接受 ASE 可读的其他格式；输入只在入口读取一次。
- 同一进程内传递 `ase.Atoms`；阶段之间和 artifact 的结构文件使用 extxyz（保留 `FixAtoms`、tags、
  逐原子数组和多帧）；元数据写进 JSON manifest，不放在 extxyz 的 info 里。
- 逐原子数组 `component`（substrate、overlayer、cluster、sam、adsorbate）记录每个原子由哪一步加入，
  辅助函数在 `structure_io`（`label_components`、`solid_mask`、`free_lateral_positions`、`local_solid_top`）。
  加原子的构建器必须给新原子打标签；没有该数组的结构视为全部基底，所以单独使用时行为不变。
  表面区域、SAM 位点、空位候选、吸附位点、团簇和 ALD 岛的位置都按“基底+覆盖层”为表面、避开其他部分。
- CIF 只用于导出（会丢失固定原子等信息）。导出 POSCAR 时不排序；`slab.py` 的 `slab.vasp` 是排过序的，
  不能与 `slab.extxyz` 混用原子索引。

## 安装与验证

```bash
./install.sh                 # 安装项目，连接使用者已安装的 MLIP，生成配置/任务；不安装 MLIP 或 PyTorch
./install.sh --configure-only # 修改环境路径后重新准备项目依赖，保留配置和任务文件
./genkai doctor              # 无模型环境检查
source .venv/bin/activate
python -m pytest -q
python scripts/run_modeling_smoke.py
python -m genkai.modeling.surface.app.jobs check examples/surface_jobs/*.yaml
```

用 `python -m pytest`（不是 `pytest`）运行测试：`tests/architecture` 需要仓库根目录在 `sys.path` 里。

历史基线（2026-11-16，本机 Windows + Python 3.11，所装 genkai 为 `2.2.0+sage`）：

- `python -m pytest -q`：114 passed。
- 冒烟：29 个用例，PASS 27 / WARN 1 / FAIL 0 / SKIP 1。WARN 是旧吸附脚本放置多个分子时不检查分子间重叠
  （`adsorbate_sno2_101_ketone`，0.51 Å 的 C…H 接触），SKIP 是需要联网的 Materials Project 用例。
- `examples/surface_jobs/` 的 10 个任务全部 PASS。
- 本机无法联网，`install.sh` 的完整安装由 CI（Ubuntu + Python 3.12，pip 路径）验证。

当前基线（2026-11-24，`surface/` 拆分子包之后，本机 Windows + Python 3.11，绝对路径 `PYTHONPATH=<仓库>/src`）：

- `python -m pytest -q`：201 passed / 2 deselected（external）；其中 `tests/architecture` 32 passed。
- 冒烟：29 个用例，PASS 28 / WARN 0 / FAIL 0 / SKIP 1（Materials Project 联网项），与拆分前服务器基线一致。
- `examples/surface_jobs/` 10 个任务配置检查通过；新旧模块路径的 `python -m ... --help` 均返回 0。
- 本机没有 `wheel`，新子包的打包只用 setuptools 包发现核对；实际 wheel 由 CI 安装验证。
- 同日加入 `amorphous_bulk` 后：`python -m pytest -q` 214 passed / 2 deselected；冒烟 31 个用例，
  PASS 29 / WARN 0 / FAIL 0 / SKIP 2（Materials Project 联网项；熔融-淬火用例需要 `--profile server`）。
- 同日加入流水线与原子来源标签后：`python -m pytest -q` 227 passed / 2 deselected；冒烟 33 个用例，
  PASS 31 / WARN 0 / FAIL 0 / SKIP 2，其中原有 31 个用例的状态、最小接触比和结构数与加入前逐项相同；
  `examples/surface_jobs/` 10 个任务和 2 个流水线检查通过。
- 同日加入第三期（`relax`、`pick: lowest_energy`）后：`python -m pytest -q` 233 passed / 2 deselected；
  冒烟 33 个用例 PASS 31 / WARN 0 / FAIL 0 / SKIP 2，与第三期之前逐项相同。
- 2026-11-25 加入气体名、配方和覆盖层遮挡修复后：`python -m pytest -q` 239 passed / 2 deselected；冒烟同上、逐项相同；
  `examples/recipes/` 10 个结构配方实际运行全部 PASS（约 5 分钟）。
- 同日加入 `sample/` 结构库与 `genkai-surface random` 后：`python -m pytest -q` 245 passed / 2 deselected；冒烟同上、逐项相同；
  随机覆盖测试 10 种晶体类型 × 全部结构场景（47 条）与 21 个氧化物 SAM、6 个硫化物 auto 位点逐一通过
  （失败项已修复或排除，见 `work_logs/2026-11-25.md`）。并行跑多个大体系时注意内存。
- 2026-12-07（Linux + Python 3.12，完成实用性改进 1–5 项及跨板块连通性整理后）：
  - `python -m pytest -q`：**289 passed, 1 skipped, 2 deselected**（含 `tests/architecture`、`test_usability_improvements.py` 12 项与 `test_cross_module_connectivity.py` 6 项）；
  - 冒烟：`python scripts/run_modeling_smoke.py` **PASS 32 / WARN 0 / FAIL 0 / SKIP 2**（34/34 项）；
  - 全部 30 份示例任务（`examples/surface_jobs/*.yaml` 11 份、`examples/recipes/*.yaml` 12 份、`examples/mlip_jobs/*.yaml` 7 份）`./genkai check` 全部通过；
  - `./genkai report` 已在真实历史输出（`33` / `34` / `35` / `37` / `38` 及 Job 289 / 290）上验证。

## MLIP 测试规则

- MACE / UMA 公共接口与本机独立环境的调用方法见 `docs/mlip-interfaces.md`；
  `genkai.yaml` 集中配置环境与模型；任务 YAML 用 `mlip` 选择配置。
  旧任务默认 structure-only；slab/vacancy/adsorbate 可显式启用 MLIP，
  sam_search/amorphous_surfaces/amorphous_interface/cluster_search/amorphous_bulk 已开放 YAML 入口。
  `amorphous_bulk` 是真实分子动力学（默认约 7.4 万步），与其他 MLIP 计算一样只在获准的服务器上运行；
  本机测试只用 EMT 小胞（32 个 Cu、约 360 步）检查流程，不代表非晶结构质量。
  完整晶体在 MD 中会明显过热（本机 EMT 实测：108 原子 Cu 在 3000 K 下 1 ps 仍未熔化），
  所以 manifest 记录熔融阶段各元素的均方根位移，低于 1.5 Å 时给出警告。
  安装脚本不得安装 MLIP、PyTorch、CUDA 或下载模型；只为已有后端准备独立项目依赖环境，
  使用源环境版本约束，并保留使用者配置与任务文件。
  `scripts/mlip-python.sh` 也读取同一个配置，不得重新加入本机专属环境路径。
- 2026-11-17 服务器验证：MACE 环境离线测试 131 passed / 1 skipped，UMA 环境 132 passed，
  两者各有 2 个 external 用例默认不运行。模拟冒烟 PASS 27 / WARN 1 / FAIL 0 / SKIP 1；
  WARN 为已有吸附示例重叠，SKIP 为 Materials Project 联网项。
  获准通过 Slurm 在 RTX 3080 上运行两个 Cu 原胞单点接口测试，MACE 和 UMA 各 1 passed。
  详见 `work_logs/2026-11-17.md`；未执行真实表面搜索和 DFT 精度验证。
- 同日配置化用户入口的最终基线：普通安装环境 166 passed / 1 skipped / 2 external deselected；
  安装脚本实际自动发现两个后端，11 个生成任务和 4 个筛选示例检查通过，重复配置保留文件校验值；
  模拟冒烟仍为 PASS 27 / WARN 1 / FAIL 0 / SKIP 1。真实单点在安装步骤之外独立验证。

- UMA、DFT、MD、GPU 和调度器作业只在获准做真实计算的环境里运行；不要在没有授权时自动扩展。
- 先确定 UMA 任务头（用少量 DFT 单点对比），并确认所装 fairchem 支持它；`calculators.validate_uma_task`
  会在加载模型前检查。本机 fairchem 2.7.1 有 omol、omat、odac、oc20、oc25、omc，没有 oc22。
- Hugging Face 令牌只从环境变量读取，不写入命令输出、artifact、日志或提交。
- 不得把 `calculator=none`、mock、dry-run 的结果描述为真实能量、力、吸附能或弛豫结果。
  `evidence_for` 会把模拟、经验势和 MLIP 结果分别标为 mock、empirical_potential、mlip_predicted。
- 新的 MLIP 测试默认不在 CI 中运行；需要 GPU 或网络的测试标记为 `external`，用
  `python -m pytest -m external <文件>` 显式运行。

## 修改规则

- 改动与任务一致，不顺便重构无关模块；Bug 修复先加能捕获问题的回归测试。
- 修改 `src/genkai/modeling/surface/` 或其入口时，运行冒烟测试并报告 PASS/WARN/FAIL/SKIP 数量。
- 引入新依赖前说明必要性和运行环境；基础依赖写在 `pyproject.toml` 的 `dependencies`，
  MLIP 相关写在 `mlip` 可选项。
- 不要提交 `.venv/`、冒烟输出或 `examples/surface_jobs/runs/`。

## 工作日志

- 每日详情写入 `work_logs/YYYY-MM-DD.md`，`work_log.md` 只加索引。
- 记录修改文件、实际命令、结果、未运行项和残余风险；不得记录密钥，不得把计划中的验证写成已通过。

## 完成标准

只有当要求的行为已实现、相应测试和冒烟实际运行、文档与命令一致、`git diff --check` 通过时，才报告完成。
完成报告列出通过、失败、未运行和残余风险。
