# 权限管理中心（RBAC）实施计划

## 一、目标与结论

将现有 `admin.html` 替换为“权限管理中心”，保留原有同步管理能力，并新增完整的角色管理、用户权限分配、菜单权限配置、操作权限设置、权限数据列表与筛选。

已确认的决策：
- **页面形态：替换现有管理页**。仍使用 `/admin.html`，因此主页现有 iframe、账号面板入口无需改路由。
- **权限真实生效**：不仅保存角色配置，还在现有页面和服务端接口执行菜单及操作权限校验。
- 沿用原生 HTML/CSS/JavaScript、Python JSON 文件存储，不引入前端框架或数据库。
- 默认超级管理员仍由 `config.json.admins` 判定，拥有全部权限且不可被降级或删除。

## 二、现状分析

1. [admin.html](file:///d:/fx/admin.html) 当前是单页卡片式“同步账号管理”，已有公共链接、游客主页、关联账号、同步任务、自动同步和日志；样式变量、按钮、表格、标签、提示消息可直接复用。
2. [cloud.py](file:///d:/fx/cloud.py#L124-L156) 目前只有“配置管理员 / 普通用户”两级身份；`user_by_token()` 返回 `_public(user)`，没有角色及权限集合。
3. [cloud.py](file:///d:/fx/cloud.py#L1217-L1250) 中所有 `/api/admin/*` 目前统一要求 `is_admin`，需要拆分为“权限管理”和“同步管理”两类操作权限。
4. [sync.js](file:///d:/fx/sync.js#L194-L204) 的 `window.FxAccount` 仅提供 `isAdmin()`，无法支持细粒度权限；需要增加 `can()`、`canMenu()`。
5. [index.html](file:///d:/fx/index.html#L3391-L3408) 通过 `body.is-admin` 和 `.admin-only` 控制按钮，创建工具、创建分类等操作只判断 `fxIsAdmin()`；需要改为具体操作权限。
6. 工具、分类、主页留言主要通过 localStorage 整包同步。如果只在前端隐藏按钮，用户仍可直接构造 `/api/sync` 请求绕过权限，因此服务端必须对同步差异进行授权。
7. [serve.py](file:///d:/fx/serve.py) 的静态页面、图床上传/删除目前没有经过角色权限；分享访问只执行现有 ACL。
8. 测试采用临时 `CLOUD_DIR`、临时图片目录和随机端口 HTTP 服务，新增权限测试可复用该模式，不触碰真实数据。

## 三、权限模型与默认规则

### 3.1 存储

新增运行数据文件 `data/cloud/permissions.json`，由 `cloud.py` 在首次读取时自动初始化：

```json
{
  "version": 1,
  "roles": [
    {
      "id": "admin",
      "name": "超级管理员",
      "description": "系统内置，拥有全部菜单和操作权限",
      "builtin": true,
      "locked": true,
      "menus": ["*"],
      "actions": ["*"]
    },
    {
      "id": "editor",
      "name": "内容编辑",
      "description": "可维护工具、分类、留言和音乐库",
      "builtin": true,
      "locked": false,
      "menus": ["home", "music", "images", "share"],
      "actions": []
    },
    {
      "id": "viewer",
      "name": "普通用户",
      "description": "默认角色，可使用工具、留言和管理图片",
      "builtin": true,
      "locked": false,
      "menus": ["home", "music", "images", "share"],
      "actions": []
    }
  ],
  "assignments": {"用户uid": "角色id"},
  "default_role": "viewer",
  "updated_at": 0
}
```

实际写入时，`editor`、`viewer` 的 `actions` 使用下文完整默认值，而不是空数组。

### 3.2 菜单目录

| key | 名称 | 控制范围 |
|---|---|---|
| `home` | 工具工坊 | `index.html`、主页导航入口 |
| `music` | 音乐播放 | `music.html`、主页音乐入口 |
| `images` | 图床分享 | `payment.html`、图床列表接口、主页图床入口 |
| `share` | 公开分享 | 已登录用户访问 `share.html`、`/share/<uid>`、分享数据接口 |
| `admin` | 管理中心 | `admin.html` 及主页内嵌管理视图；具体标签页仍由操作权限决定 |

菜单权限只约束**已登录账号**。匿名访客继续走现有本地主页、游客主页及公共 ACL 规则，避免破坏已完成的匿名只读功能。

### 3.3 操作目录

| 分组 | action key | 说明 |
|---|---|---|
| 工具 | `tool.use` | 使用、复制、下载及使用统计 |
| 工具 | `tool.favorite` | 收藏/取消收藏 |
| 工具 | `tool.create` | 新建工具及创建副本 |
| 工具 | `tool.edit` | 编辑已有工具 |
| 工具 | `tool.delete` | 删除工具 |
| 分类 | `category.create` | 新建分类 |
| 分类 | `category.delete` | 删除分类及迁移其中工具 |
| 留言 | `comment.create` | 主页或分享页发布留言 |
| 留言 | `comment.delete` | 删除留言 |
| 图床 | `image.upload` | 上传图片 |
| 图床 | `image.delete` | 删除图片 |
| 音乐 | `music.manage` | 管理音乐来源、音乐库和在线音源配置；普通播放和收藏不需要该权限 |
| 同步 | `sync.manage` | 公共链接、游客主页、关联账号、一键/自动同步、日志 |
| 权限 | `permission.manage` | 角色、用户分配、菜单和操作权限配置 |

### 3.4 默认角色权限

- **超级管理员 `admin`**：所有菜单、所有操作；由 `config.json.admins` 中的账号强制继承，不能编辑、删除或重新分配。
- **内容编辑 `editor`**：菜单 `home/music/images/share`；拥有普通用户全部操作，并增加 `tool.create/tool.edit/tool.delete/category.create/category.delete/comment.delete/music.manage`。
- **普通用户 `viewer`**：菜单 `home/music/images/share`；操作 `tool.use/tool.favorite/comment.create/image.upload/image.delete`。这是所有未分配角色的非管理员账号的默认角色，保持现有普通账号基本可用能力。
- 自定义角色可拥有空菜单或空操作集合；界面明确显示“无权限”，保存时不强制至少选择一项。

### 3.5 角色约束

- 角色名称必填、去空格后 1–24 字符且不可重名；描述最多 100 字符。
- 自定义角色 ID 由服务端生成 `r_<随机hex>`，创建后不可修改。
- `admin` 完全锁定；`editor/viewer` 可调整名称、描述和规则，但不可删除。
- 自定义角色只有未被任何用户分配时才可删除；否则返回 400，并显示当前使用人数。
- 删除内置角色、修改角色 ID、分配不存在的角色、提交目录外菜单或操作均由服务端拒绝。

## 四、服务端改动

### 4.1 `cloud.py`：RBAC 基础与账号载荷

新增以下内部能力：
- `_permissions_data()`、`load_permissions()`、`save_permissions()`：读取、初始化、校验并通过现有 `_write()` 原子写入 `permissions.json`。
- `get_role(role_id)`、`role_for_user(user)`、`effective_permissions(user)`：合并角色、默认角色与管理员通配权限。
- `_account_payload(user)`：在 `_public(user)` 基础上增加 `role_id/role_name/menus/actions`；公开分享 owner、公开留言等仍使用 `_public()`，不额外公开权限配置。
- `has_menu(user, menu)`、`has_action(user, action)`：统一处理管理员通配、角色权限和默认角色。
- `require_menu()`、`require_action()` 的异常分支统一抛出可显示的中文 `CloudError`，接口返回 403 时包含 `message` 及缺失的 `menu` 或 `action`。

调整登录、`/api/auth/me` 和 GET `/api/sync` 的账号返回，使前端能拿到最新角色及权限；同步响应中的账号信息用于已打开页面及时刷新权限。

### 4.2 `cloud.py`：权限管理 API

以下接口均要求已登录且具有 `permission.manage`，超级管理员自动通过：

- `GET /api/admin/permissions`：返回角色、分配关系、全部账号的安全公开字段、菜单目录、操作目录、默认角色及统计数。
- `POST /api/admin/permissions/role`：新建或更新角色基础资料；通过是否存在 `id` 区分更新与创建。
- `POST /api/admin/permissions/role-delete`：删除未被使用的自定义角色。
- `POST /api/admin/permissions/role-rules`：整体保存某角色的 `menus/actions`，逐项校验目录合法性。
- `POST /api/admin/permissions/assign`：为指定非管理员账号分配一个角色；管理员账号返回明确错误，不写入分配表。

所有保存操作在锁内完成，成功后返回最新完整权限状态，前端无需自行拼接数据。

### 4.3 `cloud.py`：现有管理接口拆分

- `/api/admin/permissions*` 使用 `permission.manage`。
- 其余现有 `/api/admin/overview`、ACL、游客主页、关联账号、同步任务、自动同步接口改用 `sync.manage`，不再一律要求配置管理员。
- 配置管理员仍然全部通过；没有相应操作权限的普通账号返回 403。

### 4.4 `cloud.py`：同步写入差异授权

在 `sync_push()` 写入前增加统一的 `authorize_sync_items(user, items)`，先完整校验，再一次性写入，任何一项越权都拒绝整批请求，避免半成功状态。

对 `tplStudio.templates.v1` 按工具 ID 比较服务端旧值和本次新值：
- 新增工具 ID：要求 `tool.create`。
- 消失的工具 ID：要求 `tool.delete`。
- 名称、分类、链接、正文、标签、下载配置、评论开关等内容变化：要求 `tool.edit`。
- 仅 `favorite` 变化：要求 `tool.favorite`。
- 仅 `uses/visitors` 变化：要求 `tool.use`。
- 评论按评论 ID 比较：新增要求 `comment.create`，减少要求 `comment.delete`。
- `updatedAt` 等时间字段单独变化不额外要求 `tool.edit`。
- 删除分类时工具统一迁移到“未分类”的差异归入 `category.delete`，不重复要求 `tool.edit`。
- 一次同步包含多种变化时，每一种对应权限都必须具备。

对 `tplStudio.categories.v1`：
- 新增分类要求 `category.create`，移除分类要求 `category.delete`。

对其他同步键：
- `tplStudio.music.sources/library/onlineConfig` 的变化要求 `music.manage`。
- 音乐收藏、收藏元数据和播放设置只需已登录及 `music` 菜单。
- 个人资料、主题、天气、小组件等个人化键允许账号本人同步，不按工具编辑权限处理。
- 服务端一键全量同步任务属于系统复制，不受目标账号自身角色差异校验影响；任务发起仍要求 `sync.manage`。

### 4.5 `serve.py`：页面和图床真实拦截

- 在静态文件返回前增加已登录用户的菜单检查：`/index.html`、`/music.html`、`/payment.html`、`/share/<uid>`、`/admin.html`；匿名请求保持现有逻辑。
- `admin.html` 除 `admin` 菜单外，还要求 `sync.manage` 或 `permission.manage` 至少一项。
- 已登录但无菜单权限时返回统一的中文 403 页面；分享页在菜单检查后继续执行原 `can_access_public()` ACL，不能用菜单权限绕过公共链接规则。
- `/api/images` 对已登录用户检查 `images` 菜单。
- POST `/api/upload` 检查 `image.upload`，DELETE `/api/upload` 检查 `image.delete`；匿名行为保持现状，登录用户的角色规则优先。
- 分享留言接口在 `share_comment()` 前增加 `share` 菜单和 `comment.create` 校验，再执行现有 ACL 与内容校验。

## 五、权限管理中心界面（替换 `admin.html`）

### 5.1 整体结构

保留现有 CSS 变量、深浅色、卡片、按钮、输入框、表格、标签、头像、消息提示风格，页面标题改为“权限管理 · 工具工坊”，顶部保留“← 返回工具工坊”和当前账号信息。

使用顶部可横向滚动的标签页：
1. 角色管理
2. 用户权限
3. 菜单权限
4. 操作权限
5. 权限列表
6. 同步管理

只有具备相应权限时显示“同步管理”；无 `permission.manage` 但有 `sync.manage` 的账号只进入同步管理。原公共链接、游客主页、关联账号、一键同步、自动同步、日志全部原样迁入第 6 个标签页，现有交互和接口路径不变。

### 5.2 角色管理

- 顶部显示角色总数和“新建角色”按钮。
- 表格列：角色名称、角色 ID、类型、用户数、菜单数、操作数、描述、操作。
- 新建/编辑弹窗包含名称、描述；名称显示内联错误，保存期间按钮禁用并显示“保存中…”。
- 超级管理员显示“系统锁定”，不显示编辑/删除；内置普通角色仅隐藏删除；自定义角色提供编辑和删除。
- 删除沿用现有关联账号的“两次点击确认 + 取消 + 5 秒自动复位”，不使用容易被 iframe 拦截的原生 `confirm()`。

### 5.3 用户权限分配

- 工具栏：按用户名/邮箱/用户 ID 搜索，按角色筛选，显示结果数和清除筛选。
- 表格列：用户 ID、头像与用户名、邮箱、当前角色、有效菜单数、有效操作数、最近登录、角色分配。
- 每行使用角色下拉框；变更后出现“保存”按钮，保存成功后以最新服务端数据重绘。
- 超级管理员行显示锁定标签，不允许修改；空列表和筛选无结果分别显示对应空状态。

### 5.4 菜单权限配置

- 顶部角色选择器，选择后读取该角色规则。
- 表格列出菜单名称、key、对应页面/路径、说明和开关；提供“全选”“清空”和“保存菜单权限”。
- 切换角色存在未保存修改时给出明确提示，避免静默丢失。

### 5.5 操作权限配置

- 与菜单权限使用相同角色选择器、保存和未保存提醒逻辑。
- 按工具、分类、留言、图床、音乐、同步、权限分组展示操作开关；每项显示 action key 与中文说明。
- 超级管理员只读展示全部选中；其他角色可编辑。

### 5.6 权限数据列表与筛选

- 将每个用户的有效角色规则展开为“用户—角色—权限类型—权限项”只读审计列表。
- 筛选项：关键词（用户/邮箱/权限名/key）、角色、权限类型（菜单/操作）、具体权限项。
- 显示匹配条数、清空筛选、客户端分页（每页 50 条），角色规则或分配保存后刷新该列表。
- 权限来源标记为“角色继承”或“超级管理员通配”，不把直接用户分配误认为独立权限点。

### 5.7 表单、反馈与异常

- 所有请求统一沿用当前 `api()` 包装；401 显示“请先登录”，403 显示具体缺失权限，网络错误显示“无法连接本地服务”。
- 初次加载、切换标签、保存、删除分别维护 `loading/saving/deleting` 状态，防止重复提交。
- 顶部 `#msg` 展示成功或失败；表单字段旁展示必填、重名等具体错误。
- 所有动态文本继续通过 `esc()` 输出，角色名、描述和筛选内容不直接注入 HTML。

### 5.8 响应式与视觉一致性

- 主容器沿用居中卡片布局，最大宽度调整为 1180px 以容纳权限表格，保持现有 16px 圆角、边框和间距。
- 所有表格增加横向滚动容器；工具栏允许换行；标签页横向滚动。
- 约 900px 以下表单由双列变单列，约 680px 以下操作按钮纵向排列；不依赖悬停才能完成操作。
- 自检 1920×1080、1366×768、1024×768 的浅色和深色显示，无内容遮挡、按钮不可达或页面级横向溢出。

## 六、现有页面接入

### 6.1 `sync.js`

- 扩展 `FxAccount`：`can(action)`、`canMenu(menu)`、`getRole()`、`getPermissions()`；超级管理员由服务端返回通配权限，前端统一解释。
- 保留 `isAdmin()` 兼容现有“配置管理员”语义，不把它等同于所有业务操作权限。
- `fullSync()` 收到最新账号权限后更新 `state.user`，权限签名变化时重新 `publishAccount()` 并触发 `fx-account-change`。
- 无账号时仅保留现有匿名本地能力：`tool.use/tool.favorite/comment.create` 及匿名页面访问；游客主页原有 `guestReadonly` 守卫仍优先。
- 管理中心入口在具备 `admin` 菜单且拥有 `sync.manage` 或 `permission.manage` 时显示，文案改为“管理中心（权限 / 同步）”。

### 6.2 `index.html`

- 用 `fxCan(action)`、`fxCanMenu(menu)` 替代各业务按钮对 `fxIsAdmin()` 的硬编码判断；配置管理员仍通过通配权限自动可操作。
- 新建工具/副本：`tool.create`；编辑：`tool.edit`；删除：`tool.delete`；收藏：`tool.favorite`；使用/复制/下载：`tool.use`。
- 新建分类：`category.create`；删除分类：`category.delete`。
- 发布留言：`comment.create`；删除留言：`comment.delete`；游客只读判断继续放在最前面。
- 将现有 `#newBtn/#emptyNew/#addCatBtn` 及动态卡片操作改为统一的 `data-permission` 标记，在账号变化和每次列表重绘后统一刷新可见性，不再只依赖 `.admin-only`。
- 主页音乐、图床导航根据 `canMenu()` 控制；管理视图按 `admin` 菜单及相应操作权限开放，iframe 仍指向 `/admin.html`。

### 6.3 `music.html`

- 页面加载和账号变化时根据 `music` 菜单显示无权限状态。
- 播放、搜索、收藏保持默认可用；来源添加/删除、音乐库管理和在线音源配置操作统一检查 `music.manage`，服务端同步差异再次校验。

### 6.4 `payment.html`

- 上传按钮和实际上传调用检查 `image.upload`；删除按钮和删除调用检查 `image.delete`。
- 无权限时隐藏操作入口并保留说明；接口返回 403 时显示具体错误，不伪造成功状态。

### 6.5 `share.html`

- 已登录用户根据 `share` 菜单显示无权限状态，匿名公共访问不变。
- 发布留言检查 `comment.create`，无权限时隐藏表单并显示说明；阅读、搜索、排序保持原有交互。

## 七、测试与验收

### 7.1 新增 `tests/test_permissions.py`

复用临时目录、临时账号和随机端口 HTTP 服务，覆盖：
1. 权限文件初始化、默认角色、角色 ID 唯一性、原子保存。
2. 角色新建/编辑/重名/空名称/非法菜单或操作/删除规则。
3. 超级管理员锁定、默认 viewer、用户分配与取消后回退、删除已分配角色被拒绝。
4. `permission.manage` 与 `sync.manage` 分离，普通账号访问管理接口返回 403。
5. `/api/auth/me` 和同步响应返回最新有效权限，角色修改后生效。
6. 页面菜单矩阵：有/无 `music`、`admin`、`share` 时分别返回预期状态；匿名分享仍按 ACL 执行。
7. 图床上传/删除和分享留言的操作权限允许与拒绝。
8. 同步差异矩阵：工具新增、编辑、删除、收藏、使用、分类新增/删除、留言新增/删除、音乐管理键分别验证；越权时整批不写入。

### 7.2 回归与浏览器自检

- 运行 `python -m unittest discover -s tests -v`，确保既有 38 项测试及新增测试全部通过；仅在返回结构变化影响旧断言时调整旧测试，不放宽原权限要求。
- 使用开发登录模式和测试账号验证，不修改真实管理员角色；完成后恢复测试账号及临时数据。
- 角色全流程：创建自定义角色 → 配置菜单和操作 → 分配给测试用户 → 用户重新获取权限 → 页面和接口真实受限 → 改回并删除角色。
- 管理中心全流程：角色增删改、用户筛选分配、菜单/操作保存、审计列表组合筛选、重复提交防护、空状态和错误提示。
- 现有功能回归：公共链接、游客主页、关联账号、同步任务、工具与分类管理员操作、普通用户留言和图床上传。
- 视觉与交互：三种桌面分辨率、深浅色、键盘操作、长角色名/长邮箱、空数据、多数据表格滚动；控制台无脚本错误。

## 八、实施顺序

1. 在 `cloud.py` 完成权限文件、目录、有效权限计算、管理 API 和单元测试基础。
2. 替换 `admin.html` 为权限管理中心，并迁移原同步管理全部功能。
3. 扩展 `sync.js` 和各前端页面的权限判断及可见性刷新。
4. 在 `serve.py`、`sync_push()`、分享和图床接口完成服务端真实拦截及差异授权。
5. 补齐 `tests/test_permissions.py`，运行全量测试和浏览器验收，修复发现的问题后再交付。
