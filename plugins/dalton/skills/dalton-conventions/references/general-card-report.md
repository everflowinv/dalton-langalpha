<!-- DALTON_CAP:fund_automations --># 通用卡片报告格式说明（`general-card-report`）

适用于配置了 `general-card-report` 外发的定时任务。卡片发给任务配置的报告卡片目标（`report_targets`）。

## 1. 最小卡片示例（飞书卡片 Schema 2.0 结构）

```json
{
  "schema": "2.0",
  "header": {
    "title": { "tag": "plain_text", "content": "主题标题｜YYYY-MM-DD" },
    "template": "indigo"
  },
  "body": {
    "elements": [
      {
        "tag": "markdown",
        "content": "**分节标题**\n- 要点 1\n- 要点 2"
      },
      { "tag": "hr" },
      {
        "tag": "note",
        "elements": [{ "tag": "plain_text", "content": "来源：…｜时间：YYYY-MM-DD HH:MM" }]
      }
    ]
  }
}
```

正文遵守 `references/writing.md` §2 与 §5；卡片内仅使用飞书卡片原生字段与 `https://` / `http://` 链接，省略本地路径、`IMG:` 标记以及 `file_path`、`local_path`、`images` 等附件字段。

## 2. 上限与拆卡

- 单卡上限：UTF-8 JSON ≤ 30,720 字节（30 KB）、元素 ≤ 200 个、表格 ≤ 5 张。
- 整批上限：单次最多 20 张卡、整批 JSON ≤ 262,144 字节（256 KB）；失败说明（`failure_text`）≤ 2,000 字符。
- 拆卡：多条独立条目按条目拆成多张卡；单篇超长按分节拆卡（标题可加 `(1/N)` 这类序号）。

## 3. 提交规则

- **有新增**：调用 `automation_report(action="submit", report_run_id="<稳定批次ID>", material="yes", cards=[...])`。重试时复用同一 `report_run_id`；返回 `card_invalid`（卡片格式校验未通过）时，修正元素后用同一 `report_run_id` 重新提交；仅在返回 `delivery_confirmed`（投递已确认）为 `true` 时，更新去重记录（游标）。
- **无新增**：保持静默，直接结束本轮。
- **运行失败**（取数出错、入库中断等任务内可发现的异常）：调用 `automation_report(action="submit", report_run_id="<失败批次ID>", material="yes", failure_text="<简短失败说明>")`（与 `cards` 二选一），系统会发送给失败提醒目标（`failure_targets`）或全局运维通知目标。失败批次 ID 须与成功卡片的批次 ID 区分（例如末尾加 `-failed`），避免恢复后用原 ID 提交卡片时触发内容冲突。
<!-- /DALTON_CAP -->
