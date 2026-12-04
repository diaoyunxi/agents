---
name: new-repo
description: 当用户要求新建项目/仓库（新建项目、开一个项目、初始化仓库并创建远程）时使用
when_to_use: 用户要求创建全新项目目录、初始化 Git 仓库或创建 GitHub 远程仓库时
---

# 步骤
1. 新建文件夹，名称为项目名，并进入该文件夹（后续步骤都在其中执行）。
2. 在文件夹内执行 `git init` 初始化仓库，并提交一个初始 commit。
3. 用 `gh repo create` 创建远程仓库：用户未特别说明时创建公开仓库，明确要求私有则加 `--private`；把返回的仓库地址用 `git remote add origin <url>` 关联到本地。
4. 执行 `git push -u origin <当前分支名>` 推送初始提交，并用 `git remote -v` 与 `git status` 确认关联和推送结果；若 `gh` 不可用或推送失败，报告原因并停止，不要猜测结果。
