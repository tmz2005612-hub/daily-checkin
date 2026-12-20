# 豆包 / WorkBuddy 每日自动签到

跑在 GitHub 的服务器上，每天北京时间 00:05 自动签一次，00:35 兜底再跑一次。
**你的电脑关不关、开不开，都跟这件事没关系。**

- 零第三方依赖，Python 标准库直跑，Actions 里不需要 `pip install`
- 幂等：接口回「今天已签到」按成功处理，一天跑几次都不会重复领
- Cookie 只存在仓库的 Secrets 里，脚本日志自动打码
- 接口改版时改 Secret / Variable 就能救回来，不用改代码

---

## 一、部署（5 步）

### 第 1 步：建一个私有仓库

1. 打开 https://github.com/new
2. **Repository name** 填 `daily-checkin`
3. 选 **Private**（私有。私有仓库的 Actions 免费额度 2000 分钟/月，这个任务一次只跑十几秒，用不完）
4. 勾上 **Add a README file**，点最下面的绿色 **Create repository**

### 第 2 步：把文件传上去

1. 在仓库页面点 **Add file** → **Upload files**
2. 把本地 `daily-checkin` 文件夹里的**全部内容**（`checkin.py`、`tools`、`.github`、`.gitignore`、`README.md`）拖进虚线框
3. 底下 **Commit changes** 点绿

> 拖 `.github` 文件夹要注意：Windows 资源管理器默认不显示以点开头的文件夹。
> 如果拖不进去，用「Add file → Create new file」，文件名直接输 `.github/workflows/checkin.yml`，斜杠会自动变成文件夹。

### 第 3 步：抓 Cookie

**这一步是整个流程唯一需要动手的地方**，详细图文步骤见 [`抓Cookie教程.md`](抓Cookie教程.md)。

抓完你会得到一条 `curl` 命令，存成 `curl.txt`，然后在本地跑：

```
python tools\curl2env.py curl.txt
```

它会直接告诉你每一项该填什么名字、什么值。

### 第 4 步：填进仓库

进仓库 → **Settings** → 左侧 **Secrets and variables** → **Actions**

**Secrets 页签**（点 **New repository secret**，这些是敏感值，填完就看不见了）：

| Name | 值 |
| --- | --- |
| `DOUBAO_COOKIE` | 豆包的完整 Cookie 串 |
| `WORKBUDDY_COOKIE` | WorkBuddy 国内版（workbuddy.cn）的完整 Cookie 串 |
| `WORKBUDDY_AI_TOKEN` | WorkBuddy 国际版（workbuddy.ai）的 Bearer Token（JWT 字符串） |
| `WORKBUDDY_AI_UID` | WorkBuddy 国际版的账号 UID（`18ad9a0e-…` 那串） |
| `BARK_URL` / `SERVERCHAN_KEY` / `NOTIFY_WEBHOOK` | 可选，失败告警用，不填就静默 |

**Variables 页签**（点 **New repository variable**，这些不是敏感值）：

| Name | 值 | 什么时候要填 |
| --- | --- | --- |
| `DOUBAO_CHECKIN_URL` | 签到接口完整地址 | 抓到的地址和默认值不一样时 |
| `DOUBAO_CHECKIN_BODY` | 请求体 JSON | 接口要求 body 时 |
| `DOUBAO_EXTRA_HEADERS` | 额外请求头 JSON | 接口要求 `x-csrf-token`、`referer` 之类时 |
| `WORKBUDDY_BASE` | `https://www.workbuddy.cn` | 用国际站就换成 `https://www.workbuddy.ai` |
| `WORKBUDDY_CHECKIN_BODY` / `WORKBUDDY_EXTRA_HEADERS` | 同上 | 按需 |

只填一个服务也能跑，另一个留空就是跳过。

### 第 5 步：先试跑一次

1. 仓库顶部 **Actions** 标签页
2. 左侧点 **每日签到** → 右边 **Run workflow**
3. 把 `dry_run` 勾上先跑一遍——它只打印将要发出的请求，不真的签
4. 日志里确认 `POST https://...` 那条地址和 Cookie 看起来对，再取消勾选跑一次真的

看到 `结果：签到成功` 就完事了，之后每天自动跑。

---

## 二、本地自测（不想等 Actions 的话）

```
set DOUBAO_COOKIE=你的cookie
python checkin.py --dry-run     # 只打印请求
python checkin.py               # 真跑
python checkin.py --check       # 只检查配置齐没齐
```

PowerShell 里用 `$env:DOUBAO_COOKIE="..."`。

---

## 三、常见问题

**Cookie 多久过期？**
不固定，通常几周到几个月。过期后日志会写 `登录已失效，需要重抓 Cookie`，按教程重抓一次、更新 Secret 就行。所以建议配一个通知渠道，别等断签了才发现。

**WorkBuddy 国际版的 `WORKBUDDY_AI_TOKEN` 怎么来、多久过期？**
国际版和国内版是两套账号，不能用同一个 Cookie。它的 Token 是登录国际版客户端后的 Bearer Token，有效期约 1 年（到期时间看 JWT 里的 `exp`）。失效后日志会显示「登录已失效，需要重抓 Cookie」，重新登录国际版客户端后更新 `WORKBUDDY_AI_TOKEN` 即可。

**会不会重复领？**
不会。两个接口都是幂等的，当天再调只会回「今天已签到」，脚本按成功处理、退出码 0。

**定时任务准不准？**
不准，GitHub 高峰期延迟几分钟到几十分钟都正常，所以才配了 00:05 和 00:35 两次。只要在当天内跑成功就算签上。

**定时任务会不会自己停？**
私有仓库不会。公开仓库如果 60 天没有任何提交，GitHub 会暂停定时任务——仓库里带了 `keepalive.yml` 每月自动提交一次心跳来规避。用私有仓库的话可以直接删掉这个文件。

**能签多个账号吗？**
当前一个部署一个账号。多账号最简单的做法是 Fork 多份，每份填不同 Cookie。

**安全吗？**
Cookie 等同于你的登录状态。这里只存在 GitHub 的 Secrets 里（加密存储，Actions 日志自动打码），仓库里不存在任何明文。但请务必用**私有仓库**，也不要把 `curl.txt` 提交上去。

**会不会被封号？**
每天一次低频请求，行为上跟手动点一下没本质区别，但自动化本身可能不符合平台用户协议，风险自担。建议只给自己用、只跑一个账号、不要改成高频轮询。

---

## 四、目录说明

```
daily-checkin/
├── checkin.py                      主脚本，豆包 + WorkBuddy 都在里面
├── tools/
│   ├── curl2env.py                 把 cURL 翻译成要填的 Secrets 值
│   └── buddy-probe.js              WorkBuddy 网页版取请求用的控制台片段
├── .github/workflows/
│   ├── checkin.yml                 每天两次的签到任务
│   └── keepalive.yml               防定时任务被暂停
├── 抓Cookie教程.md                 抓包的具体点法
└── .env.example                    本地测试用的变量模板
```

免责声明：仅用于个人账号的日常自动化。活动规则、额度数值、有效期均以官方页面实时显示为准，本项目不保证任何特定收益。