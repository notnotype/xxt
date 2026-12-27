# 学习通题库导出工具

支持学习通自测题库和普通课程回顾。普通课程模式通过当前账号的学生端入口读取题目，按课程和班级导出。

## 安装

需要 Python 3.10 或更高版本：

```shell
git clone https://github.com/notnotype/xxt.git
cd xxt
python -m pip install -r requirements.txt
```

## 使用

### 普通课程

运行以下命令后，按菜单序号选择课程。支持输入 `1,3`、`1-3` 或 `a` 批量导出。

```shell
python main.py --regular
```

每门课合并导出三类可回顾的题目。

- **章节测验** 从学习记录中查找已完成的测验，核对章节、测验和作答记录。章节关闭或同一章内有无法区分的同名测验时跳过。
- **作业** 读取标为“已完成”且能打开回顾页的作业。
- **考试** 核对已完成的考试和学习记录中的截止时间，读取已截止且提供“查看试卷详情”入口的试卷。

列表同时显示课程名和班级名。若出现同名课程，请核对班级后将 `课程ID:班级ID` 传给 `--course-id`。支持中英文冒号。只有一个班级时可以只填课程 ID。导出为 0 题时，程序会提示其他同名课程的完整代码。

```shell
python main.py --regular --list-courses
python main.py --regular --course-id 课程ID:班级ID
python main.py --regular --course-id 课程ID:班级ID --format docx json qbank txt xlsx
```

默认输出到 `out/`。打开 `*-latest.docx` 查看最新的带答案题库。普通课程和自测均默认生成 Word，按来源和题型分组，保留题号、选项、正确答案和可见解析。普通课程会尝试嵌入题目中的公式图片。缺少可确认答案、题目内容不完整或配图加载失败的题会跳过并在终端提示。没有可收录的题目时保留上一次的 Word 文件。

使用 `--format docx json` 可同时保存原始记录。在 `*-latest.json` 中，`category` 标记来源，`answer` 保存页面公布的答案，`my_answer` 保存个人作答。缺少参考答案的题目标为 `missing_answer`，图片用 `[图片]` 占位。

### 自测课程

直接运行程序会登录学习通（并复用本地 `.xxt_session.json` 登录态，避免每次重登），进入**交互式选课菜单**，可按序号、范围（如 `1,3`、`1-3`）、`a`（全部）连续导出多门课程，并随时切换导出格式或输出目录：

```shell
python main.py
```

如需切换账号或强制重新登录：

```shell
python main.py --relogin
```

先列出当前账号可导出的自测课程：

```shell
python main.py --list-courses
```

导出指定课程的 Word 题库：

```shell
python main.py --course-id 课程ID
```

同时生成多种格式：

```shell
python main.py --course-id 课程ID --format docx qbank json txt xlsx --output-dir out
```

常用登录态参数：

- `--relogin`：忽略本地缓存的 `.xxt_session.json`，强制重新登录。
- `--no-session`：不读取也不保存本地登录状态。
- `-i` / `--interactive`：强制进入交互式选课菜单。

当课程页面结构变化、自动获取不到参数时，可以在已知参数的前提下使用恢复路径；`classId` 与 `cpi` 必须同时提供：

```shell
python main.py --course-id 课程ID --class-id 班级ID --cpi CPI
```

程序会在结束时打印每个输出文件的绝对路径，并报告总题数、完整解析数和待人工检查数。若题目缺少答案节点会标记为 `missing_answer`；题目/答案节点数量不一致时会标记为 `ambiguous_answer_mapping`。这两种情况都会以状态码 `2` 退出，避免把不完整导出误判为成功。

### 新版课程自测（刷题自测）

有些课程（例如部分思政课、大学英语）没有接入上面的马院自测平台，选课时会提示“当前课程不允许自测”，但学习通课程页里有「自测」入口，老师在里面发布了「模板自测」。这类课程按下面的半自动流程导出：

1. 在浏览器登录学习通，进入课程 →「自测」→ 模板自测 →「去练习」，按页面要求完成验证码并进入刷题自测。
2. 把每道题都答一遍（随便选也行）。刷题模式下，答过的题会显示正确答案。
3. 停在任意一题的作答页，复制地址栏中包含 `reVersionTestStartNew` 的完整链接。
4. 运行：

```shell
python main.py --exam-url "复制的链接" --course-name 大学英语2 --format qbank json txt
```

也可以在交互菜单中输入 `u` 后粘贴链接。

工具只会用 GET 逐题读取作答页，不会作答或提交。没答过的题读不到正确答案，会标记为 `missing_answer` 并在结束时提示数量；补答后重新导出即可。完形填空、阅读理解会按小题拆开，每个小题都带完整原文。链接中的 `enc` 由浏览器过验证码后生成，失效时请重新进入自测、复制新链接。浏览器和本工具需要登录同一个账号。

## 课程范围与常见问题

- 默认列表来自学校的自测目录；课程不出现在列表中不代表登录失败。查看普通课程请使用 `--regular --list-courses`。
- “未提供自测参数”表示课程没有开通兼容的自测页面，或页面结构已经变化；可检查课程是否存在自测入口，或在已知参数时使用上面的恢复路径。若页面提示“当前课程不允许自测”，请改用上面的「新版课程自测」流程。
- 请不要在 issue、截图或聊天中公开账号、密码、Cookie 或令牌。
- 登录和学校列表请求使用 HTTPS；密码仅在当前终端通过隐藏输入读取。

## 输出格式

- Word（`.docx`，默认）按来源和题型排版，正确答案紧跟各题。
- Qbank（`.qbank.json`）按 [HFUT-QuestionBank Schema](https://github.com/Junpgle/HFUT-QuestionBank/blob/main/docs/schemas/question-bank.schema.json) 生成可导入的题目。
- JSON（`.json`）：原始题号、题干、选项、答案和解析状态，便于后续处理。
- TXT（`.txt`）：便于直接阅读。
- XLSX（`.xlsx`）：题干、A–F 选项、答案和解析状态分列，便于筛选。

## 开发与验证

```shell
python -m unittest discover -s tests -v
python -m py_compile main.py
```

测试使用脱敏 HTML 夹具/模拟响应，不需要真实账号。

## 声明

请仅用于个人学习，并遵守学校与平台的使用规则。
