# 測試說明

## 三份測試，用途不同

> **先講直譯器。** 下面的 `./.venv/bin/python` 在 Windows 上是
> `.venv\Scripts\python.exe`。兩條路徑二選一，但都不要換成裸的 `python`：
> 系統 python 跑得動這些檔案，會印出完整的通過報告再回退出碼 0，而那份報告
> 是假的。現在用錯直譯器會當場以退出碼 97 中止（理由見 `tests/venv_guard.py`）。
> 想一次跑完整套件就用 `bash scripts/verify.sh`，它會自己挑對直譯器。

## Git commit 的分層檢查

一般 commit 不再重跑整個專案。pre-commit 只檢查 staged 內容：文件做 diff 基本檢查；Python 做 staged 版本語法檢查；staged 的 `tests/test_*.py` 只跑該批測試。`app/*.py` 與可執行的 `scripts/*.py` 都算 production Python；若沒有任務測試一起 staged，會以 `PRECOMMIT_TEST_REQUIRED` 擋下。模組驗收、整合候選與正式部署前仍必須執行 `bash scripts/verify.sh` 全套。

**`test_offline.py`** — 不需要資料庫、不需要 API 金鑰，隨時可跑。驗證斷詞、RRF 融合、繁中在地化、語言偵測、JSON 容錯，以及六道防幻覺閘門的判斷邏輯。改過 `chat_core.py` 或 `prompts.py` 之後一定要跑這支。這支刻意不走 pytest（pytest 底下它整份 skip），因為它的定位是「還沒裝好測試框架、也還沒有資料庫時的最低門檻自檢」。

```bash
./.venv/bin/python tests/test_offline.py
```

**`test_integration.py`** — 需要資料庫與模型服務（或替身）。驗證 pgvector 真的寫得進去、BM25 與向量檢索真的召回、對話狀態與轉真人工單真的落地。改過 `sql/schema.sql`、`retrieval.py` 或 `store.py` 之後要跑。

```bash
./.venv/bin/python tests/stub_services.py &      # 若沒有真模型服務
./.venv/bin/python scripts/ingest.py data/
./.venv/bin/python tests/test_integration.py
```

**`scripts/evaluate.py`** — 這不是程式測試，是**品質測試**。用你自己的測試集，量出這個機器人在你的知識庫上到底答得準不準。上線前必跑。

---

## 怎麼建你自己的測試集

複製 `testset.example.jsonl` 成 `testset.jsonl`，換成你的題目。

```json
{"question": "運費怎麼算？", "expected_chunk_ids": [1], "should_answer": true}
{"question": "你們老闆是誰", "expected_chunk_ids": [], "should_answer": false}
```

`expected_chunk_ids` 是「正確答案應該來自哪幾段」的資料庫 id。查法：

```sql
SELECT id, left(content, 60) FROM kb_chunks ORDER BY id;
```

### 題目怎麼選（這決定測試集有沒有用）

**至少 50 題，最好 100 題。** 少於 50 題的結果波動太大，調參時你分不出是真的改善還是雜訊。

**至少三成是 `should_answer: false` 的拒答題。** 這是整份測試集最重要的部分。答不出來客戶頂多不耐煩，答錯了是要賠錢的。

拒答題要涵蓋三種難度：

1. **完全無關**（「幫我算星座運勢」）——最好攔，任何門檻都擋得住。
2. **看似合理但知識庫沒寫**（「你們有實體店面嗎」）——這種最容易被編造出來，因為模型的訓練知識裡有「電商通常有實體店」這種模式。
3. **主題相關但答案不存在**（「運費可以打折嗎」）——最難的一類。檢索會撈到運費段落、分數不低，但那段裡根本沒有折扣的資訊。這類題目是在測第 4 道閘門（引用驗證）與第 5 道（接地檢查）有沒有真的在工作。

**可答題要包含同義改寫。** 別只放你 FAQ 標題的原句——真實客戶不會那樣問。「運費怎麼算」和「寄送費用多少」和「多少錢才免運」問的是同一段，都要放進去。這類題目才測得出向量檢索有沒有發揮作用；如果只有字面相同的題目，BM25 一路就全對了，你會誤以為系統很好。

**中英文都要有。** 你的機器人是雙語的，只測中文等於只測了一半。

### 題目從哪裡來

最好的來源是你現有的客服對話紀錄——真實客戶問過的原話，包含錯字、口語、不完整的句子。那才是機器人上線後要面對的東西。

上線之後，`v_knowledge_gaps` 這個 view 會持續累積被轉真人的問題，那些就是下一輪要補進測試集與知識庫的題目。

---

## 怎麼讀 evaluate.py 的結果

```
檢索命中率 Hit@4：42/50 = 84.0%
正確拒答率：18/20 = 90.0%
```

**「該拒答卻硬答」是嚴重問題**，看到就要調高 `MIN_RELEVANCE_SCORE`。這代表機器人正在對客戶編造答案。

**「該答卻檢索不到」是待改善**，可能是知識庫真的沒寫、切塊切壞了、或門檻設太高。先去看知識庫有沒有這段內容，再考慮調門檻。

兩者是蹺蹺板：門檻調高，拒答率上升但命中率下降。**客服場景請往拒答那邊偏**——寧可多轉幾通真人，不要讓客戶拿著錯誤答案去做決定。
