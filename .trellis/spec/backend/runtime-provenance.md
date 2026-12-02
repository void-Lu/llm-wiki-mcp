# MCP 运行版本追溯契约

## 1. Scope / Trigger

- 触发范围：修改包版本读取、构建 backend、MCP 服务初始化、`wiki_status`
  状态契约或进程启动身份时。
- 目标：MCP 握手与状态工具必须引用同一份进程级身份，能够区分同版本号下的不同
  构建和不同服务进程。
- 正式构建不得依赖部署机器仍保留 `.git`；editable/源码运行不得因追溯信息缺失
  而拒绝启动。

## 2. Signatures

```python
@dataclass(frozen=True)
class RuntimeProvenance:
    package_version: str
    revision: str | None
    dirty: bool | None
    revision_source: Literal["build", "editable", "unknown"]
    started_at: str
    warnings: tuple[str, ...]

    @property
    def server_version(self) -> str: ...

    def to_public_dict(self) -> dict[str, object]: ...


def create_runtime_provenance(...) -> RuntimeProvenance: ...
```

构建环境变量：

- `LLM_WIKI_BUILD_REVISION`：40–64 位十六进制完整 revision。
- `LLM_WIKI_BUILD_DIRTY`：仅接受 `true`、`false`、`1`、`0`。

## 3. Contracts

- 正式构建优先级：显式环境变量 → sdist 已生成的 `_build_info.py` → 当前 Git
  工作区。
- `_build_info.py` 只允许写入 sdist release tree 或 wheel `build_lib`，禁止写回
  `src/llm_wiki_mcp/`。
- `_build_info.py` 只包含 `SCHEMA_VERSION`、`REVISION`、`DIRTY`，不得包含路径、
  PID、用户名、环境变量值或构建时间。
- editable 运行在模块导入时只读取一次 Git revision/dirty，并创建
  `RUNTIME_PROVENANCE` 单例。
- `wiki_status.version` 必须保留并等于 `package_version`；新增
  `wiki_status.runtime`：

```text
package_version: str
revision: 完整 revision，缺失时为 "unknown"
dirty: bool | null
revision_source: "build" | "editable" | "unknown"
started_at: UTC ISO-8601
provenance_incomplete: bool
warnings: list[str]
```

- MCP `serverInfo.version` 使用
  `<package_version>+<revision前12位>[.dirty]`；revision 未知时仅使用包版本。
- MCP Python SDK 2.x 必须在 `MCPServer` 构造时通过公开的关键字参数 `version=`
  注入共享单例的 `server_version`；不得向低层 server 写入私有 version 属性。测试
  必须通过 v2 `Client` 的 initialize 握手锁定该版本。

## 4. Validation & Error Matrix

| 条件 | 行为 |
|---|---|
| 正式构建缺少环境 revision、生成元数据和 Git | 构建失败：`build revision is required` |
| 显式 revision 不是 40–64 位十六进制 | 构建失败：`invalid build revision` |
| dirty 标记缺失或不在允许集合 | 构建失败 |
| 运行时 `_build_info.py` 损坏或执行失败 | 服务继续启动，`revision_source=unknown`，警告 `invalid_build_info` 与 `provenance_incomplete` |
| editable Git revision 不可用 | 服务继续启动，`revision="unknown"`，警告 `provenance_incomplete` |
| revision 可用但 dirty 无法判断 | 保留 revision，`dirty=null`，警告 `dirty_state_unknown` 与 `provenance_incomplete` |

## 5. Good / Base / Bad Cases

- Good：CI 显式注入完整 revision 和 dirty，wheel 在无 `.git` 环境隔离导入后报告
  `revision_source=build`。
- Base：editable checkout 从 Git 读取完整 revision；有未提交修改时报告
  `dirty=true`，但不阻止服务启动。
- Bad：用 `package_version` 冒充 revision、每次调用 `wiki_status` 都重新读取 Git、
  在源码目录生成并提交 `_build_info.py`，或让握手与状态分别拼装版本。

## 6. Tests Required

- 单元测试覆盖 build、editable、unknown、dirty、损坏构建模块和同进程
  `started_at` 稳定性。
- Git 工具测试必须区分 clean (`False`) 与 unavailable (`None`)。
- MCP 测试必须通过 `Client` 握手断言 `server_info.version` 等于共享
  `RUNTIME_PROVENANCE.server_version`。
- `wiki_status` 测试必须断言旧 `version` 保留、`runtime` 字段完整，且 runtime
  对象不包含路径或 PID。
- wheel 回归必须在不复制 `.git` 的临时项目中构建，检查 `_build_info.py`，并以
  隔离 Python 进程导入；两个独立进程的 `started_at` 必须不同。
- 发布前运行目标测试、`uv build`、全量 pytest 和 `git diff --check`。

## 7. Wrong vs Correct

### Wrong

```python
from mcp.server import MCPServer

mcp = MCPServer("llm-wiki-mcp")

def wiki_status(...):
    return {"version": metadata.version("llm-wiki-mcp")}
```

握手会回退为 MCP SDK 自身版本，状态也不能证明当前进程加载了哪个 revision。

### Correct

```python
from mcp.server import MCPServer
from llm_wiki_mcp.runtime_provenance import RUNTIME_PROVENANCE

mcp = MCPServer(
    "llm-wiki-mcp",
    version=RUNTIME_PROVENANCE.server_version,
)

def wiki_status(...):
    return {
        "version": RUNTIME_PROVENANCE.package_version,
        "runtime": RUNTIME_PROVENANCE.to_public_dict(),
    }
```
