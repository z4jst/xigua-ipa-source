# 西瓜软件源（ESign / AltStore 自动更新源）

基于 **GitHub Actions + GitHub Pages** 的个人 iOS 软件源，每 3 小时自动检查 GitHub Releases、通过 HTTP Range 分段读取 `.ipa` 内的真实 `Info.plist` 与图标（自动将苹果专有 CgBI PNG 转为标准 PNG），并生成兼容轻松签（ESign）与 AltStore 的 `source.json`。

- 零第三方 Python 依赖（纯标准库）
- 仓库内**不保存**任何 `.ipa` 安装包，只保存轻量 `source.json`、缓存 `cache.json` 和提取后的小图标
- 默认已接入：`OpenMinis/OpenMinis`（全能力 `full` / `full-jit` 变体，包含 Pre-release）

---

## 一、三步上线

1. **在 GitHub 新建一个公开仓库**（例如 `ios-esign-source`）。
2. **推送本目录代码到该仓库的 `main` 分支**：
   ```bash
   git remote add origin https://github.com/<你的用户名>/<仓库名>.git
   git push -u origin main
   ```
3. **开启 GitHub Pages**：
   打开仓库 **Settings → Pages → Build and deployment**：
   - Source：`Deploy from a branch`
   - Branch：`main` / `/docs`
   - 点击 **Save**

推送后 GitHub Actions 会自动运行一次并填入你的真实 Pages 域名，稍等约 1 分钟即可访问：
- 展示页：`https://<你的用户名>.github.io/<仓库名>/`
- 软件源地址：`https://<你的用户名>.github.io/<仓库名>/source.json`

> 提示：如果仓库名为 `<你的用户名>.github.io`，则地址为 `https://<你的用户名>.github.io/source.json`。

---

## 二、在轻松签（ESign）中添加软件源

1. 打开轻松签 → **软件源** → 右上角 **+**
2. 粘贴你的源地址：`https://<你的用户名>.github.io/<仓库名>/source.json`
3. 确认添加后即可看到「西瓜软件源」及自动跟踪的最新版应用。

> 使用 **AltStore / SideStore** 时，也可以直接打开 Pages 展示页点击「导入 AltStore」。

---

## 三、添加更多 GitHub 应用

编辑 `config/apps.json`，在 `apps` 数组中添加新对象后推送到 `main`（会自动触发同步工作流）：

```json
{
  "repo": "所有者/仓库名",
  "enabled": true,
  "include_prerelease": false,
  "tag_regex": "",
  "asset_regex": "(?i)\\.ipa$",
  "version_strategy": "auto",
  "name": "",
  "developer_name": "",
  "subtitle": "一句话介绍",
  "tint_color": "#007AFF",
  "icon_url": ""
}
```

### 字段说明

| 字段 | 说明 |
| --- | --- |
| `repo` | GitHub 仓库名，格式 `owner/repo` |
| `enabled` | `true` 启用 / `false` 暂停跟踪 |
| `include_prerelease` | 是否包含 Pre-release 测试版（如 OpenMinis 必须为 `true`） |
| `tag_regex` | 可选，筛选 Release tag 的正则（如 `^ios-`） |
| `asset_regex` | 匹配 `.ipa` 资产文件名的正则（如 `(?i)-full(-jit)?\.ipa$`） |
| `version_strategy` | `auto`（推荐：同短版本自动拼 build 号）、`plist`、`plist_with_build`、`tag` |
| `name` | 留空时自动读取 IPA 内 `CFBundleDisplayName` / `CFBundleName` |
| `icon_url` | 留空时优先从 IPA 提取并转换图标，失败时自动回退到此 URL 或作者头像 |

---

## 四、可选配置与手动刷新

### 手动立即同步
无需等 3 小时：打开仓库 **Actions → Update ESign Source → Run workflow**（手机 GitHub App 也支持一键触发）。

### 国内下载镜像加速（可选）
在 `config/apps.json` 的 `source.download_mirror` 中填入镜像前缀，例如：
- 前缀模式：`"https://你的镜像域名/"`（会自动拼接在 GitHub Release 下载直链前）
- 模板模式：`"https://你的镜像域名/fetch?url={url}"`

### 本地调试
```bash
python3 -m unittest discover -s scripts -p "test_*.py" -v
python3 scripts/generate_source.py --base-url https://<你的用户名>.github.io/<仓库名>
```
