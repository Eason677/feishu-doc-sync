# Security and Privacy

本项目默认按“最小暴露”原则处理数据。

## 1. 不应入库的内容

- `FEISHU_APP_SECRET`、任何 Token、Cookie
- 包含飞书文档真实链接和 token 的运行报告
- 本地原始文档（`docx/pdf` 等）
- 个人路径信息（例如 `<UserHome>\\...`）

## 2. 已内置的保护

- `.gitignore` 已忽略：
  - `.env` 和常见密钥文件
  - 同步状态文件和报告目录
  - 常见本地文档格式

## 3. 推送前检查

执行：

```powershell
python .\tools\sanitize_before_push.py --root .
```

如返回非 0，请先处理命中项再推送。

## 4. 推荐实践

- 使用私有仓库
- 凭证只放环境变量，不写死在脚本
- 定期轮换 `App Secret`
- 最小化飞书应用权限
