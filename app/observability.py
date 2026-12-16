"""Shared read-only SQL for admin observability and executable DB proofs."""

CONVERSATION_LIST_SQL = """
WITH recent AS (
    SELECT c.id,c.tenant_id,c.channel,c.external_user_id,c.status,
           c.created_at,c.updated_at,t.slug,t.name
      FROM conversations c JOIN tenants t ON t.id=c.tenant_id
     WHERE ($1::int[] IS NULL OR c.tenant_id=ANY($1::int[]))
       AND ($2::bigint=0 OR c.id<$2)
       AND ($3::text IS NULL OR c.channel=$3)
     ORDER BY c.id DESC LIMIT 51
)
SELECT r.*,
       (SELECT count(*) FROM messages m WHERE m.conversation_id=r.id
         AND m.role IN ('user','assistant')) AS message_count,
       EXISTS(SELECT 1 FROM handoffs h WHERE h.conversation_id=r.id) AS had_handoff
  FROM recent r ORDER BY r.id DESC
"""

# 顧客視圖（刀 D，團隊：同一顧客一列、最後互動排序、不要分散）。
# Codex 退修後改寫：conversations 對身份本就唯一（tenant,channel,ext 唯一鍵、
# 品牌牆天然成立），GROUP BY 是純多餘成本——改成走 (tenant_id,updated_at,id)
# 索引的普通查詢；分頁用 (updated_at,id) 元組游標，同秒多列不漏不重。
# 未來若改成一人多對話，這裡要重寫成 latest-per-identity（先 latest 再分頁）。
CUSTOMER_ROLLUP_SQL = """
SELECT c.tenant_id, c.channel, c.external_user_id,
       t.slug, t.name,
       c.updated_at AS last_at,
       c.id AS latest_conversation_id,
       lm.content AS last_user_text
  FROM conversations c JOIN tenants t ON t.id = c.tenant_id
  LEFT JOIN LATERAL (
      SELECT m.content
        FROM messages m
       WHERE m.conversation_id = c.id
         AND m.role = 'user'
       ORDER BY m.created_at DESC, m.id DESC
       LIMIT 1
  ) lm ON TRUE
 WHERE ($1::int[] IS NULL OR c.tenant_id = ANY($1::int[]))
   AND ($2::timestamptz IS NULL OR (c.updated_at, c.id) < ($2, $4::bigint))
   AND ($3::text IS NULL OR c.channel = $3)
 ORDER BY c.updated_at DESC, c.id DESC LIMIT 51
"""


# 2026-11-23 source/runtime 對齊：以下兩個 KPI 查詢只存在於 runtime，
# 但 Wave 8 P2 的 admin.py 已 import，於是 source 一 import 就 ImportError。
# 從正在服務的 runtime 原封不動補回，讓 source 追上。
TODAY_SUMMARY_KPI_SQL = """
WITH today_tw AS (
  SELECT (date_trunc('day', now() AT TIME ZONE 'Asia/Taipei') AT TIME ZONE 'Asia/Taipei') AS since
)
SELECT
  (SELECT count(DISTINCT c.id)
     FROM conversations c, today_tw w
    WHERE c.updated_at >= w.since
      AND ($1::int[] IS NULL OR c.tenant_id = ANY($1::int[]))) AS conversations_today,
  (SELECT count(*) FROM (
     SELECT DISTINCT c.tenant_id, c.channel, c.external_user_id
       FROM conversations c, today_tw w
      WHERE c.updated_at >= w.since
        AND ($1::int[] IS NULL OR c.tenant_id = ANY($1::int[]))
  ) u) AS customers_today,
  (SELECT count(m.id)
     FROM messages m
     JOIN conversations c ON c.id = m.conversation_id, today_tw w
    WHERE m.created_at >= w.since AND m.role = 'user'
      AND ($1::int[] IS NULL OR c.tenant_id = ANY($1::int[]))) AS customer_messages_today,
  (SELECT count(h.id)
     FROM handoffs h
     JOIN conversations c ON c.id = h.conversation_id, today_tw w
    WHERE h.created_at >= w.since
      AND ($1::int[] IS NULL OR c.tenant_id = ANY($1::int[]))) AS handoffs_today,
  (SELECT count(h.id)
     FROM handoffs h
     JOIN conversations c ON c.id = h.conversation_id, today_tw w
    WHERE h.created_at >= w.since AND h.resolved_at IS NULL
      AND ($1::int[] IS NULL OR c.tenant_id = ANY($1::int[]))) AS handoffs_pending_today,
  (SELECT count(mm.id)
     FROM media_messages mm, today_tw w
    WHERE mm.created_at >= w.since
      AND mm.status IN ('stored', 'reviewed')
      AND ($1::int[] IS NULL OR mm.tenant_id = ANY($1::int[]))) AS media_today
"""


# 今日所有有活動的顧客（一人一列，最後互動時間排序）。
# 用 updated_at >= 台北今日 00:00 篩；與 CUSTOMER_ROLLUP_SQL 同一套欄位（slug/name/
# last_at/latest_conversation_id/last_user_text/had_handoff），讓現有 render 可複用。
TODAY_ACTIVE_CUSTOMERS_SQL = """
WITH today_tw AS (
  SELECT (date_trunc('day', now() AT TIME ZONE 'Asia/Taipei') AT TIME ZONE 'Asia/Taipei') AS since
)
SELECT c.tenant_id, c.channel, c.external_user_id,
       t.slug, t.name,
       c.updated_at AS last_at,
       c.id AS latest_conversation_id,
       lm.content AS last_user_text,
       EXISTS(SELECT 1 FROM handoffs h WHERE h.conversation_id = c.id) AS had_handoff,
       EXISTS(SELECT 1 FROM handoffs h WHERE h.conversation_id = c.id
              AND h.resolved_at IS NULL) AS handoff_pending
  FROM conversations c
  JOIN tenants t ON t.id = c.tenant_id, today_tw w
  LEFT JOIN LATERAL (
      SELECT m.content
        FROM messages m
       WHERE m.conversation_id = c.id
         AND m.role = 'user'
       ORDER BY m.created_at DESC, m.id DESC
       LIMIT 1
  ) lm ON TRUE
 WHERE c.updated_at >= w.since
   AND ($1::int[] IS NULL OR c.tenant_id = ANY($1::int[]))
 ORDER BY c.updated_at DESC, c.id DESC
 LIMIT 200
"""


CONVERSATION_DETAIL_SQL = """
SELECT c.id,c.tenant_id,c.channel,c.external_user_id,c.status,
       c.created_at,c.updated_at,t.slug,t.name
  FROM conversations c JOIN tenants t ON t.id=c.tenant_id
 WHERE c.id=$1 AND ($2::int[] IS NULL OR c.tenant_id=ANY($2::int[]))
"""

CONVERSATION_MESSAGES_SQL = """
SELECT m.id,m.role,m.content,m.model_used,m.top_score,m.latency_ms,m.created_at
  FROM messages m JOIN conversations c ON c.id=m.conversation_id
 WHERE c.id=$1 AND ($2::int[] IS NULL OR c.tenant_id=ANY($2::int[]))
   AND m.role IN ('user','assistant')
 ORDER BY m.created_at,m.id
"""

# 日／週／月客服 KPI。零 schema 變更——首次回應與處理時長來自 handoffs.assigned_at
# （sql/005-agent-presence.sql:19），該欄位早就存在但先前沒有任何介面用到。
# 時區固定台北後再 date_trunc，否則跨日的數字會跟顧客摘要頁對不上。
# $1 = 允許的 tenant id 陣列（NULL 代表 admin 看全部），$2 = 'day'|'week'|'month'。
REPORTS_SQL = """
WITH bucket AS (
  SELECT date_trunc($2, (h.created_at AT TIME ZONE 'Asia/Taipei')) AS period,
         c.tenant_id,
         h.id AS handoff_id,
         h.conversation_id,
         h.assigned_at,
         h.resolved_at,
         h.created_at
    FROM handoffs h
    JOIN conversations c ON c.id = h.conversation_id
   WHERE ($1::int[] IS NULL OR c.tenant_id = ANY($1::int[]))
     AND h.created_at >= NOW() - INTERVAL '180 days'
),
convs AS (
  SELECT date_trunc($2, (c.created_at AT TIME ZONE 'Asia/Taipei')) AS period,
         c.tenant_id,
         count(DISTINCT c.id) AS conversations,
         count(m.id) FILTER (WHERE m.role = 'user') AS customer_messages
    FROM conversations c
    LEFT JOIN messages m ON m.conversation_id = c.id
   WHERE ($1::int[] IS NULL OR c.tenant_id = ANY($1::int[]))
     AND c.created_at >= NOW() - INTERVAL '180 days'
   GROUP BY 1, 2
)
SELECT COALESCE(b.period, v.period) AS period,
       t.slug, t.name,
       COALESCE(v.conversations, 0) AS conversations,
       COALESCE(v.customer_messages, 0) AS customer_messages,
       count(b.handoff_id) AS handoffs,
       count(b.handoff_id) FILTER (WHERE b.resolved_at IS NOT NULL) AS resolved,
       count(b.handoff_id) FILTER (WHERE b.resolved_at IS NULL) AS backlog,
       percentile_cont(0.5) WITHIN GROUP (
         ORDER BY EXTRACT(EPOCH FROM (b.assigned_at - b.created_at))
       ) FILTER (WHERE b.assigned_at IS NOT NULL) AS first_response_median_sec,
       avg(EXTRACT(EPOCH FROM (b.resolved_at - b.assigned_at)))
         FILTER (WHERE b.assigned_at IS NOT NULL AND b.resolved_at IS NOT NULL)
         AS handle_avg_sec
  FROM tenants t
  LEFT JOIN bucket b ON b.tenant_id = t.id
  LEFT JOIN convs v ON v.tenant_id = t.id AND v.period = b.period
 WHERE t.is_active AND ($1::int[] IS NULL OR t.id = ANY($1::int[]))
 GROUP BY COALESCE(b.period, v.period), t.slug, t.name, v.conversations, v.customer_messages
 HAVING COALESCE(b.period, v.period) IS NOT NULL
 ORDER BY 1 DESC, t.name
 LIMIT 200
"""

# 慢回覆。門檻取自 self_learning.analyze_turn 的 slow_threshold_ms 預設（8000ms）——
# 兩邊用同一條線，後台報表指出來的那幾通，才會跟智慧學習挑出來的候選是同一批；
# 各訂各的門檻只會讓客服在兩個畫面上看到兩組互相矛盾的「慢」。
# 聚合到「對話」而不是「訊息」：客服要處理的單位是一通對話，
# 列 200 則訊息只會讓人找不到該從哪一通開始看。
# $1 = 允許的 tenant id 陣列（NULL 代表 admin 看全部），$2 = 門檻毫秒數。
SLOW_REPLIES_SQL = """
SELECT t.slug, t.name,
       c.id AS conversation_id, c.channel,
       count(*) AS slow_turns,
       max(m.latency_ms) AS worst_latency_ms,
       round(avg(m.latency_ms)) AS avg_latency_ms,
       max(m.created_at) AS last_at
  FROM messages m
  JOIN conversations c ON c.id = m.conversation_id
  JOIN tenants t ON t.id = c.tenant_id
 WHERE ($1::int[] IS NULL OR c.tenant_id = ANY($1::int[]))
   AND m.role = 'assistant'
   AND m.latency_ms >= $2::int
   AND m.created_at >= NOW() - INTERVAL '30 days'
 GROUP BY t.slug, t.name, c.id, c.channel
 ORDER BY max(m.latency_ms) DESC, count(*) DESC
 LIMIT 50
"""

# 轉人工轉換率。刻意跟 REPORTS_SQL 的「AI 自助率」分開算，因為兩者問的不是同一件事：
# 報表那一欄是「這段期間的工單張數 ÷ 對話數」，工單與對話各自照自己的建立時間分桶，
# 跨桶時會互相錯位；這裡問的是「這 30 天進來的對話，有幾成最後找了真人」，
# 所以分母與分子都必須是**同一批對話**、而且以對話為單位去重（同一通開了兩張單只算一次）。
# LATERAL 而非 LEFT JOIN handoffs：直接 join 會讓一通兩張單的對話在分母裡被數兩次，
# 分母膨脹的轉換率會看起來比實際低，而且沒有人會發現。
# $1 = 允許的 tenant id 陣列（NULL 代表 admin 看全部）。
HANDOFF_CONVERSION_SQL = """
SELECT t.slug, t.name,
       count(c.id) AS conversations,
       count(c.id) FILTER (WHERE h.conversation_id IS NOT NULL) AS handed_off,
       count(c.id) FILTER (WHERE h.resolved_at IS NOT NULL) AS resolved
  FROM conversations c
  JOIN tenants t ON t.id = c.tenant_id
  LEFT JOIN LATERAL (
      SELECT hh.conversation_id, max(hh.resolved_at) AS resolved_at
        FROM handoffs hh
       WHERE hh.conversation_id = c.id
       GROUP BY hh.conversation_id
  ) h ON TRUE
 WHERE ($1::int[] IS NULL OR c.tenant_id = ANY($1::int[]))
   AND c.created_at >= NOW() - INTERVAL '30 days'
 GROUP BY t.slug, t.name
 ORDER BY count(c.id) DESC, t.name
"""

# 熱門問題排行。
#
# HAVING 這一條是**隱私設計**，不只是排序條件：只列至少兩位不同顧客都問過的句子。
# 一則夾帶電話、地址或病史的訊息，本質上只會有一個人講得出來，所以它永遠過不了
# 「兩位不同顧客」這一關。把門檻寫成 count(*) >= 2 是不夠的——同一個人連問兩次
# 就過關了，而那正是最可能含個資的情況（顧客重貼一次自己的地址）。
# 長度上限 60 字同理：熱門問題是能被歸類的短句，貼上來的長段落每一段都是獨一無二的，
# 它們不會成為排行，只會把逐字稿搬到報表上。
# 這兩條合起來，讓這份資料連 CSV 都能安心帶走（見 tests/test_admin_reports_live.py 的哨兵測試）。
# $1 = 允許的 tenant id 陣列（NULL 代表 admin 看全部）。
TOP_QUESTIONS_SQL = """
SELECT t.slug, t.name,
       btrim(m.content) AS question,
       count(*) AS times,
       count(DISTINCT c.external_user_id) AS askers,
       max(m.created_at) AS last_at
  FROM messages m
  JOIN conversations c ON c.id = m.conversation_id
  JOIN tenants t ON t.id = c.tenant_id
 WHERE ($1::int[] IS NULL OR c.tenant_id = ANY($1::int[]))
   AND m.role = 'user'
   AND m.created_at >= NOW() - INTERVAL '30 days'
   AND char_length(btrim(m.content)) BETWEEN 2 AND 60
 GROUP BY t.slug, t.name, btrim(m.content)
HAVING count(DISTINCT c.external_user_id) >= 2
 ORDER BY count(*) DESC, max(m.created_at) DESC
 LIMIT 50
"""

USAGE_SQL = """
SELECT t.id,t.slug,t.name,
       count(DISTINCT c.id) AS active_records,
       count(m.id) FILTER (WHERE m.role='user') AS customer_messages,
       count(m.id) FILTER (WHERE m.role='assistant') AS assistant_messages,
       count(m.id) FILTER (WHERE m.role='assistant' AND m.model_used='cache') AS cache_answers,
       count(m.id) FILTER (WHERE m.role='assistant' AND m.model_used IN ('flash','pro')) AS model_answers,
       count(m.id) FILTER (WHERE m.role='assistant' AND m.model_used='human-agent') AS human_answers,
       count(m.id) FILTER (WHERE m.role='assistant' AND m.model_used IS NOT NULL
         AND m.model_used NOT IN ('flash','pro','cache','human-agent')) AS local_answers,
       count(m.id) FILTER (WHERE m.role='assistant' AND m.model_used IS NULL) AS unclassified_answers,
       round(avg(m.latency_ms) FILTER (WHERE m.role='assistant' AND m.latency_ms IS NOT NULL)) AS avg_latency,
       count(m.id) FILTER (WHERE m.role='assistant' AND m.latency_ms IS NOT NULL) AS latency_samples,
       (SELECT count(*) FROM handoffs h
         JOIN conversations hc ON hc.id=h.conversation_id
        WHERE hc.tenant_id=t.id AND h.created_at >= NOW()-INTERVAL '30 days') AS handoffs
  FROM tenants t
  LEFT JOIN conversations c ON c.tenant_id=t.id AND c.updated_at >= NOW()-INTERVAL '30 days'
  LEFT JOIN messages m ON m.conversation_id=c.id AND m.created_at >= NOW()-INTERVAL '30 days'
 WHERE t.is_active AND ($1::int[] IS NULL OR t.id=ANY($1::int[]))
 GROUP BY t.id,t.slug,t.name ORDER BY t.name
"""
