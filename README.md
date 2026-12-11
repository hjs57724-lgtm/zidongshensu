# zidongshensu · 飞鸟工具箱 复刻版（申诉 / 举报自动化）

拼多多商家后台的本地自动化工具：**货款申诉、运费申诉、负向体验申诉（客诉）、差评举报、评论回复**。

> 本项目是对某商业工具箱（Inno Setup + .NET 8 WPF）的**本地复刻**，仅用于自己店铺的运营操作。
> 原版客户端在「解处罚·去申诉」里只有两套原生自动化（订单申诉 + 评价举报），其余菜单靠远端网页完成；
> 本项目把这 7 个入口全部本地化，并补齐了客诉申诉。

## 结构

```
app/
  gui_server.py       本地 HTTP 服务（127.0.0.1:8765）+ Playwright 单线程队列
  pdd_ops.py          浏览器动作库：申诉 / 举报 / 客诉 / 筛选 / 上传 / 截图
  ui.html             单页界面（原生 JS，无需构建）
  launcher.py         启动器：起服务 + 开 Chromium --app 窗口
  selftest_appeal.py  货款申诉自检脚本
命令行工具/            0~9 号 .cmd（自检、登录、演练、真跑）
设置.ini              配置（cookie 需自己填，仓库里已清空）
说明书.md             安装、使用、排错、与原版差异
docs/                 与原版的差异审计、原版拆解报告
```

## 运行前提

- Windows 10/11
- 自带依赖（不入库，需自备）：
  - `python/`：嵌入式 CPython 3.12 + `playwright`、`greenlet`
  - `ms-playwright/`：Playwright 的 chromium-1255
- 安装 Playwright 浏览器：
  ```bat
  python\python.exe -m pip install playwright
  set PLAYWRIGHT_BROWSERS_PATH=%cd%\ms-playwright
  python\python.exe -m playwright install chromium
  ```

## 使用

1. 双击 `飞鸟复刻.exe`（或用 `命令行工具\1-登录商家后台.cmd`）
2. 点「登录商家后台」扫码
3. 选左边菜单 → 刷新列表 → 勾选 → 先「演练」再「真跑」

## 实现要点

- **读走接口**：拦截 `queryCanAppealInfoList` / `checkAppeal` / `saturn/reviews/list` / `colombo/tuju/appealList`
- **写走点击**：mms 的写接口带 `anti_content` 签名（页面 JS 现算），所以提交必须走页面点击
- **申诉链路**：售后详情（新标签页）→ 维权申诉 → 级联选原因 → 金额 → 说明 → 凭证 → 提交 → 校验「查看申诉记录」
- **客诉链路**：查看详情 → 我要申诉（新标签页 `/orders/appeals/negativeExperience`）→ 原因 → 说明 → 凭证 → 提交 →「确认并提交」
- **举报链路**：先点页面筛选（近 N 天 / 1星 2星）→ 行内「举报」→ 类型（可随机）→ 说明 → 提交
- **拟人化**：所有等待带 ±40% 抖动、间隔随机、滚动随机、无固定视口、`navigator.webdriver` 已抹除

## 免责

仅用于**自己店铺**的后台操作；请遵守平台规则。`设置.ini` 里的 `PASS_ID` 等于登录凭证，切勿提交到任何仓库。
