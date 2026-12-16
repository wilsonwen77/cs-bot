# 專案文陳述 — CS-Bot 開源英文版（Sanitized Snapshot）

> 本文件說明這份開源快照「是什麼、從哪來、拿掉了什麼、還留著什麼」，供上傳前審閱。
> This document states what this open-source snapshot is, where it came from, what
> was removed, and what remains — for review before publishing.

## 1. 這是什麼 / What this is

以 LINE 為主的「品牌客服＋會員營運」平台的**去敏開源快照**。核心：AI 智能客服（知識庫
檢索 bge-m3＋BM25，可接本機 Qwen 或外部 LLM）→ 答不了轉真人（共用收件匣、指派、超時
提醒）；多租戶、每品牌可掛多個 LINE 官方帳號並自動分流；會員 360 檔案（身分／來源／標籤／
階段／下一步建議，含遮罩與同意紀錄）；知識匯入待審區（PDF/Word/Excel→人工核可才上線）；
自動化旅程（只排入不亂發）；網頁 widget＋後台主控台。

## 2. 來源 / Provenance

- 基底：內部 repo 的乾淨 commit `82af329`（dev master HEAD），以 `git archive` 白名單匯出。
- 只取：`app/ web/ scripts/ sql/ tests/ requirements.txt .env.example`。
- **未包含**（天然排除，從未進入本快照）：`.env`、`data/`（顧客資料）、`.claude/`、
  `devloop/`、`evidence/`、所有 `acceptance.manifest.*`、內部治理文件、`.git` 歷史、WIP。

## 3. 去敏處理 / Sanitization done

| 項目 | 處理 |
|---|---|
| 正式環境密鑰／憑證 | 掃描確認無明文；`.env.example` 僅 placeholder |
| 顧客資料 `data/` | 未納入 |
| 內部治理工具 | 移除 scripts/ 內 42 支（knife_ledger／deploy_files／closure／manifest／tunnel／品牌 corpus 等 QF 流程工具） |
| 正式站／內部網址（production & internal hostnames） | 全部泛化為 `demo.example.com`／`example.com`（12 檔，0 殘留） |
| 個人署名（決策者姓名，散見於程式註解） | 全部泛化為「團隊 / the team」（132 檔，0 殘留） |
| 示範品牌 `UTTEC`／`fit-notes` | **刻意保留為 demo 範例租戶**（不破壞程式/seed 邏輯），本文件揭露其為示範資料 |

## 4. 已知殘留 / Known remaining (待確認或待續)

- 🟡 **UI 翻英未完成**：網頁 widget 與後台 admin 仍有大量原始繁體中文字串；本輪以「安全去敏＋文件」為先，UI 全面英化為後續工作。
- 🟡 **程式內中文註解保留**（依決定「程式碼保留」，僅移除個人署名/內部網址）。
- 🟠 示範品牌 `UTTEC`/`fit-notes` 字樣仍在程式/seed（作為 demo，已於上表揭露）。
- 🟠 `scripts/` 保留的 21 支產品/eval/ingest/setup 工具可能仍含專案特定假設，使用者需自行調整。

## 5. 上傳前檢查紅線 / Pre-publish red lines

- 本快照**尚未上傳**；需經團隊審閱確認後才推 GitHub。
- 上傳前最終再跑一次密鑰/個資掃描。
- `.gitignore` 已排除 `.env`／`data/`／`__pycache__`／`.venv` 等，避免誤commit。

## 6. 授權 / License

MIT（見 `LICENSE`）。本快照無任何保證，正式使用前請自行審查。
