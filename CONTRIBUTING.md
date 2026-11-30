# 贡献指南

感谢你关注 `course-pr-reviewer`。本项目是面向课程作业的、**fail-closed**（无法确定时宁可拒绝也不放行）的 GitHub PR 审核器，欢迎提交 issue 与 pull request。

## 环境要求

- Python 3.11 或更高版本（CI 在 3.11 / 3.12 上运行全部测试）
- 默认依赖已足够开发：`jsonschema`、`Pillow`、`PyYAML`
- Excel 导入与 OCR 为可选能力，按需安装（见下文）

## 本地开发

```bash
git clone https://github.com/<your-account>/course-pr-reviewer.git
cd course-pr-reviewer
python -m pip install -e .
```

可选的依赖分组：

```bash
python -m pip install -e '.[excel]'   # Excel 学生名单导入
python -m pip install -e '.[ocr]'     # 图片型作业的 OCR 识别
```

## 运行测试

测试基于标准库 `unittest`，不需要额外的测试框架：

```bash
python -m unittest discover -s tests -v
```

提交 PR 前请确保本地测试全部通过。

## 验证示例配置

改动配置结构或校验逻辑时，请同时用示例配置做一次端到端校验：

```bash
course-pr-reviewer validate \
  --config examples/course-review.yml \
  --students examples/students.yml
```

成功时会输出类似：

```json
{"valid": true, "course": "数据结构", "assignments": ["Lab1", "Lab2"], "students": 2}
```

## 提交 Pull Request

1. 从 `main` 切出独立分支，建议命名 `feat/...`、`fix/...`、`docs/...`。
2. 一个 PR 只做一件事，避免把重构与功能改动混在同一个 PR 里。
3. 行为变更请同步更新 `README.md`；涉及模板指标的改动请同步更新 `docs/template-metrics.md`。
4. 若新增或调整错误码，请沿用 `src/course_pr_reviewer/models.py` 中已有的定义方式，不要就地硬编码字符串。
5. 在 PR 描述中说明三件事：改动动机、具体改动点、你实际跑过的验证命令与结果。

## 与安全相关的改动

本项目的设计前提是 fail-closed，并且运行在 `pull_request_target` / `workflow_run` 这类带权限的工作流中。因此以下类型的改动请在 PR 中显式说明影响范围：

- 工作流权限、token 作用域、secret 的使用方式
- 外部模型（如 GLM vision）或第三方服务的调用
- 对 `grades` 分支数据的写入与覆盖逻辑

## 报告问题

提 issue 时请尽量附上：仓库的 `.github/course-review.yml` 片段（可脱敏）、出错的工作流日志片段、以及你期望的行为与实际行为。
