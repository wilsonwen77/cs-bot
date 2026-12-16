"""管理後台。

存在理由：品牌會持續增加，如果每次加品牌、看工單、補 FAQ 都要下指令，
這套系統就只有寫程式的人能操作，那不叫產品。

設計取捨：
  - 伺服器直接吐 HTML，不引入前端框架與建置流程（R32 最小代碼）。
    後台是內部工具，功能正確比畫面漂亮重要。
  - 驗證用單一 ADMIN_TOKEN 存 cookie。沒設 ADMIN_TOKEN ＝ 後台整個關閉，
    不允許「沒設密碼就等於不用密碼」這種預設。
  - 所有寫入操作都會順手重載品牌與索引，不必記得另外按重建。
"""
from __future__ import annotations

import asyncio
import csv
from datetime import date, datetime, timedelta, timezone
import html
import io
import ipaddress
import json
import logging
import re
import secrets
import time
from contextvars import ContextVar
from typing import NamedTuple
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, Cookie, Form, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from . import adaptive_phrases, admin_auth, admin_preview, cache, customer_profiles, health_banner, importer, journey_runner, knowledge_changes, llm, miss_log, self_learning, service_hours as service_hours_model, ticket_summary
from .chat_core import ChatCore
from .observability import (CONVERSATION_DETAIL_SQL, CONVERSATION_LIST_SQL, CUSTOMER_ROLLUP_SQL,
                            CONVERSATION_MESSAGES_SQL, HANDOFF_CONVERSION_SQL, REPORTS_SQL,
                            SLOW_REPLIES_SQL, TODAY_ACTIVE_CUSTOMERS_SQL, TODAY_SUMMARY_KPI_SQL,
                            TOP_QUESTIONS_SQL, USAGE_SQL)
from .channels.line_channel import push as line_push
from .config import settings
from .usage_ledger import UsageContext

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin")

COOKIE = "csbot_admin"
AGENT_COOKIE = "csbot_agent_session"
EMERGENCY_ADMIN = "emergency-admin"

# 接手失敗時給人看的話。每一句都要回答「為什麼失敗、我現在該做什麼」。
CLAIM_FAILURE_HELP = {
    "AGENT_NOT_ACTIVE":
        "您目前不是在線狀態，所以還不能接手顧客。"
        "請在右上角先選好「服務品牌」，再把「客服狀態」切成「在線」，"
        "等狀態列顯示回報成功後再按一次接手。",
    "HANDOFF_ALREADY_CLAIMED":
        "這位顧客剛剛已經被其他客服接走了。請重新整理頁面，換一位還在等的顧客。",
    "HANDOFF_UNAVAILABLE":
        "這張工單已經結案或不存在了。請重新整理頁面看看最新的等待名單。",
    # 工作階段核對（Codex r3–r6）：UUID 不是祕密，配錯登入者就擋；擋下來也要講人話。
    "AGENT_SESSION_INVALID":
        "找不到您的客服工作階段（可能已過期或還沒上線）。"
        "請重新整理頁面、把「客服狀態」切成「在線」，再按一次。（AGENT_SESSION_INVALID）",
    "AGENT_SESSION_MISMATCH":
        "這個客服工作階段屬於另一位登入者，不能用它接手、回覆或結案。"
        "請重新整理頁面，用自己的工作階段再試一次。（AGENT_SESSION_MISMATCH）",
}

# 緊急管理員（ADMIN_TOKEN）不准碰的路徑前綴。
# 它可以登入、可以看、可以管帳號——那是救援本來就要做的事；
# 但破壞性或會影響顧客的操作必須由具名帳號執行，稽核才追得到人。
EMERGENCY_ADMIN_DENIED = (
    "/admin/knowledge/",          # 發布／撤回知識，直接影響顧客看到的答案
    "/admin/knowledge-import/",   # 匯入整份檔案＝一次改變機器人懂的事
    "/admin/self-learning/",      # 審核學習草稿
    "/admin/adaptive-learning/",  # 審核快取詞
    "/admin/reindex",             # 全站重建索引
    "/admin/tenants/",            # 改品牌設定（含 LINE 憑證）與刪內容
    "/admin/service-hours/",      # 改班表＝改顧客聽到的服務承諾（Codex 2026-09-03 Major）
    "/admin/campaigns/",          # 群發：送出去收不回來，且會扣掉不可加購的每月額度
    "/admin/web-bots/",           # 官網機器人的歡迎詞＝每一位官網訪客看到的第一句話
    "/admin/members/",            # 貼標＝決定誰會收到下一次群發，等同在編輯收件人
    "/admin/short-links/",        # 建短碼＝用我們的網域名義把人導去任何地方（看不擋，只擋帶斜線的子路徑）
    "/admin/tag-rules/",          # 同上，而且是批次回溯：按一下可以貼幾百人

    "/admin/form-setup/",         # 改表單題目＝改顧客看到的問題，刪表單＝刪顧客的回覆
    "/admin/journeys/",           # 旅程預演會算出「誰會被自動發訊息」
    "/admin/rich-menus/",         # 換選單＝所有顧客下次打開聊天室就看到新的
    "/admin/lottery/",            # 開獎不可逆，救援鑰匙不該決定誰拿到獎品
    "/admin/birthdays/",          # 產名單＝決定誰會被祝賀，等同編輯收件人
    "/admin/catalog/",            # 改商品價格＝改顧客看到的報價
)

CSS = """
*{box-sizing:border-box}
/* 設計代幣。原本 20 幾個顏色、7 種字級、14 種間距散落在規則裡，
   改一個顏色要全檔搜尋。舊的 5 個變數名與值原樣保留，既有規則行為不變。 */
:root{
  --c-slate-900:#0f172a; --c-slate-700:#334155; --c-slate-500:#64748b;
  --c-slate-300:#cbd5e1; --c-slate-200:#e2e8f0; --c-slate-50:#f8fafc;
  --c-blue-600:#2563eb;  --c-blue-700:#1d4ed8;
  /* 青色識別＝業務系統「Light Tech」原色。2026-09-03 團隊 拍板「調出業務
     系統頁面 CSS 直接使用」，來源：Documents/code/業務系統/frontend 的
     tailwind.config.js（accent.cyan #0891B2、primary-foreground 白）。
     已知取捨：白字對 #0891B2 為 3.68:1、未達 AA 4.5——業務系統原樣如此，
     視覺一致性優先，此為 團隊 明確決定。hover 用 cyan-700。 */
  --c-teal-600:#0891B2;  --c-teal-700:#0E7490;
  --c-green-600:#059669; --c-amber-500:#d97706; --c-red-600:#dc2626; --c-violet-600:#6d28d9;
  --bg:var(--c-slate-50);
  --panel:#fff; --panel-2:#f8fafc; --panel-3:#f1f5f9;
  --ink:#0f172a; --ink-2:var(--c-slate-700); --muted:#64748b;
  --line:#e2e8f0; --line-2:#eef0f3;
  /* 識別色＝業務系統青。2026-09-03 團隊 拍板 A 案：把 09-01 只做了一半的
     「引用業務系統 UI」補齊——版型/字型/按鈕早已對齊，這次補上最顯眼的顏色。
     用 #0E7490 不用 #0891B2：白字前者 5.36:1 過 AA、後者 3.68:1 不過。
     狀態色（--st-info 的資訊藍等）不動，那是語意色不是識別色。 */
  --brand:var(--c-teal-600); --brand-hover:var(--c-teal-700);
  /* 2026-09-03 按鈕稽核：頂列早已改白，這兩個深色時代的值卻留著——
     鈴鐺與頂列連結變成 slate-300 配白底（實測 1.5:1，近乎隱形）。 */
  --topbar:var(--panel); --topbar-ink:var(--c-slate-700);
  /* 顧客來源徽章色（LINE 品牌綠的淺底深字版）。 */
  --ch-line-bg:#e7f7ee; --ch-line-ink:#0b6e4f;
  /* 狀態五色：等待／完成／危險／資訊／閒置，各有專屬語意，不再共用 */
  --st-wait:var(--c-amber-500);  --st-wait-bg:#fffbeb;   --st-wait-ink:#92400e;
  --st-ok:var(--c-green-600);    --st-ok-bg:#ecfdf5;     --st-ok-ink:#065f46;
  --st-danger:var(--c-red-600);  --st-danger-bg:#fef2f2; --st-danger-ink:#991b1b;
  --st-info:var(--c-blue-600);   --st-info-bg:#eef2ff;   --st-info-ink:#3730a3;
  --st-idle:var(--c-slate-500);  --st-idle-bg:#f1f5f9;   --st-idle-ink:#334155;
  /* 間距：4px 基數 */
  --s1:4px; --s2:8px; --s3:12px; --s4:16px; --s5:24px; --s6:32px;
  /* 字級 */
  /* 2026-10-29 團隊 十追：預設中檔對齊 Gmail 標準（body 14px / header 18px）；
     大檔 18 = 原中檔、小檔 12 = Gmail 的 compact density 以下。JS 載入前先用這組，
     JS 載入後若 localStorage 有存則覆蓋。 */
  --fs-2xs:11px; --fs-xs:12px; --fs-sm:13px; --fs-md:14px; --fs-lg:18px; --fs-metric:24px;
  --lh-tight:1.35; --lh:1.6; --fw-med:600;
  --r-sm:6px; --r-md:10px; --r-lg:14px; --r-pill:999px;
  /* 兩層陰影：近的一層畫出邊緣，遠的一層讓卡片浮起來。
   2026-09-01 實測長青業務系統用的就是這個手法
   （rgba(15,23,42,.06) 0 4px 12px -2px 疊 rgba(15,23,42,.04) 0 2px 4px -1px）。
   原本只有單層 1px，卡片貼在背景上沒有層次，這是「看起來不夠精緻」的一半原因。 */
--sh-1:0 4px 12px -2px rgba(15,23,42,.06), 0 2px 4px -1px rgba(15,23,42,.04);
--sh-2:0 12px 32px -8px rgba(15,23,42,.12), 0 4px 8px -2px rgba(15,23,42,.06);
--glow-cyan:0 0 0 1px rgba(8,145,178,.18), 0 8px 24px -4px rgba(8,145,178,.25);
  --dur:180ms; --ease:cubic-bezier(.2,.6,.3,1);
  --on-brand:#fff;            /* 深色底上的文字 */
  --nav-label:#7d8ba1;        /* 導覽群組標籤 */
  --nav-active:#22d3ee;       /* 導覽選中標記（深側欄上的亮青，9.88:1）*/
  --focus-ring:#67e8f9;       /* 鍵盤焦點外框 */
  --danger-hover:#b91c1c;
  --hover-tint:#E0F2FE;       /* 快捷回覆 hover 底＝業務系統 cyan-soft 原值 */
}
/* Noto Sans TC 排第一，跟 團隊 的長青業務系統一致（2026-09-01 實測它的
   font-family 是 "Noto Sans TC", system-ui）。原本 -apple-system 在前，
   Windows 上會落到 Segoe UI 去描中文字，兩套系統並排看會像不同產品。 */
body{font-family:"Noto Sans TC",-apple-system,"Segoe UI",sans-serif;margin:0;
     background:var(--bg);color:var(--ink);line-height:var(--lh);font-size:var(--fs-md);
     /* 業務系統「Light Tech」的雲霧背景，index.css 原樣：三束極淡光暈
        （cyan 頂、violet 右上、green 左下）鋪在 slate-50 上，fixed 讓捲動時
        光不跟著跑。純色底看起來像原型，這層幾乎看不見但少了就是不一樣。 */
     background-image:
       radial-gradient(ellipse 80% 50% at 50% -20%, rgba(8,145,178,.10), transparent),
       radial-gradient(ellipse 50% 30% at 100% 0%, rgba(124,58,237,.06), transparent),
       radial-gradient(ellipse 50% 40% at 0% 100%, rgba(5,150,105,.05), transparent);
     background-attachment:fixed}
/* 側邊欄版型。2026-09-01 實測 團隊 的長青業務系統（demo.example.com）：
   它把 18 個功能放在一條可捲動的深色側邊欄，一眼掃完、目前位置一看就知道。
   cs-bot 原本把 16 個連結擠在頂部橫向列，量到的結果是 113px 高、
   每個點擊區只有 18px、五個群組黏成一面牆——「後台很不直觀」大半來自這裡。
   縱向排列本來就適合放很多項目：多一項只是往下長一點，不會擠壓其他項目。 */
.shell{display:grid;grid-template-columns:232px minmax(0,1fr);min-height:100vh;
  transition:grid-template-columns .2s var(--ease)}
/* 2026-10-28 團隊 #19 C：側欄可收合，省垂直/水平空間；
   自動 collapse 於 ≤1400px、手動 toggle 覆寫、localStorage 記選擇。 */
.shell.sidebar-collapsed{grid-template-columns:0 minmax(0,1fr)}
.shell.sidebar-collapsed>.sidebar{visibility:hidden;padding-left:0;padding-right:0;overflow:hidden}
@media (max-width:1400px){
  .shell:not(.sidebar-force-open){grid-template-columns:0 minmax(0,1fr)}
  .shell:not(.sidebar-force-open)>.sidebar{visibility:hidden;padding-left:0;padding-right:0;overflow:hidden}
}
/* 2026-09-03 依 團隊「調出業務系統 CSS 直接使用」重造：它的側欄不是深色，
   是半透明白玻璃（AppShell.tsx：bg-surface/80 + backdrop-blur + border-r），
   選中項是 cyan-soft 藥丸。深藍側欄是 09-01 只看截圖臆測的產物，這次照原始碼。 */
.sidebar{background:rgba(255,255,255,.8);-webkit-backdrop-filter:blur(16px);
  backdrop-filter:blur(16px);border-right:1px solid var(--line);
  color:var(--ink);padding:var(--s4) var(--s3);
  position:sticky;top:0;align-self:start;max-height:100vh;overflow-y:auto}
.sidebar .brand{display:flex;align-items:center;gap:10px;color:var(--ink);
  text-decoration:none;padding:0 var(--s2) var(--s4)}
/* 品牌小方塊：cyan→purple 漸層＋光暈，AppShell 的 h-8 w-8 rounded-md 原樣 */
.sidebar .brand::before{content:"尋";display:flex;align-items:center;justify-content:center;
  width:32px;height:32px;border-radius:var(--r-sm);flex:none;
  background:linear-gradient(135deg,var(--brand),#7C3AED);color:#fff;
  font-size:var(--fs-md);font-weight:700;box-shadow:var(--glow-cyan)}
.sidebar .brand b{display:block;font-size:var(--fs-md);line-height:1.25;font-weight:700}
.sidebar .brand span{display:block;font-size:10px;color:var(--muted);
  letter-spacing:.2em;margin-top:2px}
.shell-main{min-width:0;display:flex;flex-direction:column}
/* 頂列改成淺色，因為深色已經給側邊欄了。兩塊都深色會讓畫面上半整片沉下去。 */
/* 頂列釘住（團隊 2026-09-03）：捲動時工具列不離場——業務系統 AppShell
   的 h-14 玻璃頂列同款：半透明白＋毛玻璃，內容從底下滑過。 */
header{background:rgba(255,255,255,.85);backdrop-filter:blur(12px);
       color:var(--ink);border-bottom:1px solid var(--line);
       padding:var(--s3) var(--s5);display:flex;align-items:center;gap:var(--s4);
       flex-wrap:wrap;position:sticky;top:0;z-index:40}
header b{font-size:var(--fs-lg)}
header .muted{color:var(--muted)}
header a{color:var(--topbar-ink);text-decoration:none;font-size:var(--fs-sm);
         transition:color var(--dur) var(--ease)}
header a:hover{color:var(--brand)}
/* 內文連結的基礎色。2026-09-03 視覺 QA 抓到：全站只有 header a 著過色，
   側欄改版把導覽搬離 header 後，側欄與內文的 <a> 全部退回瀏覽器預設藍
   rgb(0,0,238)——量測計算樣式為證，且已在線上跑了兩天沒人發現。
   內文用品牌青（與業務系統一致）；側欄連結色併在 .nav-group 規則裡。 */
main a{color:var(--brand)}
main a:hover{color:var(--brand-hover)}
header select{min-height:44px;min-width:92px}
/* 側邊欄裡要垂直堆疊。原本是橫向 flex（因為導覽在頂部橫列），
   搬進 232px 寬的側邊欄之後會折成兩欄擠在一起，比原本更難掃。 */
.nav-groups{display:flex;flex-direction:column;gap:var(--s4);align-items:stretch}
.nav-group{display:flex;flex-direction:column;gap:1px;line-height:var(--lh-tight)}
.nav-group>span{font-size:var(--fs-2xs);color:var(--c-slate-500);letter-spacing:.06em;
  padding:0 var(--s2) 2px}
/* 每個連結都要有自己的內距。2026-09-01 瀏覽器實測：16 個導覽連結的點擊區
   全部只有 18px 高——那是文字行高，因為連結身上一點 padding 都沒有。
   WCAG 2.5.8（AA）要求目標至少 24px；18px 表示要瞄準才點得到，
   而這正是「後台很不好用」最具體的來源。加上內距後是 28px。
   負的 margin 讓文字仍然對齊群組標籤，視覺上不會往右縮排。 */
.nav-group a{color:var(--ink-2);display:block;padding:6px var(--s2);margin-left:calc(var(--s2) * -1);
  border-radius:6px;text-decoration:none}
.nav-group a,.sidebar a.nav-home{min-height:44px;display:flex;align-items:center}
.nav-group a:hover{color:var(--ink);background:var(--panel-3)}
/* 桌機看不到這顆按鈕——桌機的側邊欄本來就攤得開，收合只會多一次點擊。
   顏色要跟著頂列走：這顆按鈕原本是白字配白色半透明底，因為當時頂列是深色的。
   導覽搬進側邊欄、頂列改成淺色之後，量到的對比度是 1.00——白字白底、完全隱形，
   而手機上側邊欄是收起來的，等於導覽整個消失、沒有任何辦法打開。
   改成深字淺底之後是 12.6:1。 */
/* 2026-10-28 團隊 #19 C：toggle 桌機也顯示，用來手動開/收側欄。
   窄視窗 (<1400px) 原本就自動收合，點它強制展開；寬視窗預設展開，點它收合。 */
.nav-toggle{display:inline-flex;align-items:center;justify-content:center;
  background:var(--panel-3);color:var(--ink);
  border:1px solid var(--line);border-radius:var(--r-sm);
  min-height:36px;min-width:36px;padding:4px 8px;font-size:var(--fs-sm);cursor:pointer}
.nav-toggle:hover{background:var(--line)}
.nav-toggle::before{content:"☰"}
/* 「總覽」跟群組裡的連結長一樣——它就是一個入口，只是不屬於任何群組。
   選擇器從 header 換成 .sidebar：導覽已經搬進側邊欄，留著 header 會選不到。 */
.sidebar a.nav-home{display:flex;align-items:center;min-height:44px;padding:6px var(--s2);margin:0 0 var(--s3);
  border-radius:6px;color:var(--ink-2);text-decoration:none}
.sidebar a.nav-home:hover{color:var(--ink);background:var(--panel-3)}
/* 選中＝cyan-soft 藥丸（AppShell：bg-accent-cyan-soft text-accent-cyan font-medium）。
   拋棄舊的左緣指示線——藥丸本身就是指示。 */
.nav-group a.active,.sidebar a.nav-home.active{color:var(--brand);font-weight:var(--fw-med)}
.sidebar a.nav-home.active{background:var(--hover-tint)}
.nav-group a.active{color:var(--brand);background:var(--hover-tint)}
/* 2026-09-04 團隊：畫面空白太多。1240 是 2K 螢幕上左右各留 340px 的來源；
   放到 1600 之後 1320 以下的視窗完全不受影響（那時 main 本來就吃滿欄）。 */
/* width:100% 不是多餘的。.shell-main 是 column flex 容器，左右 auto margin
   在 flex 裡會蓋掉預設的 stretch，於是 main 縮成內容寬再置中——實測顧客工作表
   兩側各被 auto margin 吃掉 290px，內容只用了 1073 可用寬中的 493。
   給了寬度之後 auto margin 只在超過 max-width 的大螢幕上才有事做。 */
/* 2026-10-28 團隊 二追：整個後台卡距/內距再縮一輪、main margin 從 s4(16) → 6 */
main{width:100%;max-width:1760px;margin:6px auto;padding:0 10px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--r-md);
      padding:8px 12px;margin-bottom:6px;box-shadow:var(--sh-1)}
.admin-page>.card{padding:10px 14px;margin-bottom:6px;border-radius:10px}
.admin-page>.card>h2{margin-bottom:6px;font-size:var(--fs-md)}
.admin-page .filters{gap:8px 12px;margin:12px 0;padding:10px 12px;border:1px solid var(--line-2);
  border-radius:10px;background:var(--panel-2)}
.admin-page .actions{gap:8px}
.admin-page table{border-collapse:separate;border-spacing:0}
.admin-page table th,.admin-page table td{padding:10px 14px}
.admin-page .empty{padding:24px 16px;border:1px dashed var(--line);border-radius:12px;background:var(--panel-2)}
.admin-page .notice{margin:12px 0;padding:12px 16px;border-radius:10px}
h2{margin:0 0 var(--s3);font-size:var(--fs-lg);line-height:var(--lh-tight)}
table{width:100%;border-collapse:collapse;font-size:var(--fs-sm)}
th,td{text-align:left;padding:var(--s2) var(--s3);border-bottom:1px solid var(--line-2);
      vertical-align:top}
th{color:var(--muted);font-weight:var(--fw-med);font-size:var(--fs-xs);text-transform:uppercase;
   letter-spacing:.04em;position:sticky;top:0;background:var(--panel)}
tbody tr:hover td{background:var(--panel-2)}
input,select,textarea{width:100%;padding:var(--s2) var(--s3);border:1px solid var(--c-slate-300);
                      border-radius:var(--r-sm);font:inherit;font-size:var(--fs-sm);
                      background:var(--panel);color:var(--ink)}
label{display:block;margin-bottom:var(--s3);font-size:var(--fs-sm);color:var(--ink-2)}
label span{display:block;margin-bottom:var(--s1);font-weight:var(--fw-med)}
/* 字級與字重刻意比原本大一階。2026-09-01 實測比對：
   長青業務系統的主要按鈕是 16px / 600、48px 高；cs-bot 原本是 13px / 400。
   同樣是藍底白字，字太細太小就會顯得沒份量——這是「介面不夠精緻」最具體的一項。
   高度維持 44px（已達點擊區標準），只把字撐起來。 */
/* 盒子的尺寸寫在同一條規則裡，button 和 a.ghost 共用。
   2026-09-01 教訓：原本 a.ghost 是「抄一份當時 button 的值」，
   結果我在九分鐘後把 button 的字級調成 15px、字重調成 600，a.ghost 沒跟上，
   強制改密碼頁那顆唯一的出口變成 13px/400/36.8px，旁邊的主按鈕是 15px/600/40px。
   同一件事我在同一天修壞了兩次——抄值遲早會分岔，共用宣告不會。 */
button,a.ghost{padding:var(--s2) var(--s4);border-radius:var(--r-sm);
       font:inherit;font-size:var(--fs-md);font-weight:600;cursor:pointer;
       transition:background var(--dur) var(--ease)}
button{background:var(--brand);color:var(--on-brand);border:0;
  transition:background var(--dur) var(--ease),box-shadow var(--dur) var(--ease),transform 120ms ease}
/* 業務系統 button.tsx：hover 光暈、按下微縮（active:scale-[0.98]）、
   focus 用青色 40% 光圈不是瀏覽器預設外框 */
button:hover{box-shadow:var(--glow-cyan)}
button:active{transform:scale(.98)}
button:focus-visible,a.ghost:focus-visible{outline:none;
  box-shadow:0 0 0 2px var(--panel),0 0 0 4px rgba(8,145,178,.4)}
button:hover{background:var(--brand-hover)}
button:focus-visible,a:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible{outline:3px solid var(--focus-ring);outline-offset:2px}
/* 選擇器要涵蓋 <a class="ghost">：登出是連結不是按鈕，原本寫死 button.ghost，
   所以它吃不到樣式，畫面上是一個裸連結貼在按鈕旁邊。
   注意內距、圓角、字級是寫在 button{} 這條元素選擇器上的，<a> 一樣選不到——
   第一次只補了 background 和 color，量出來仍是 75×24px 貼字方角，
   旁邊的按鈕是 110×37px。整個盒子都要補，不是只補顏色。
   強制改密碼頁的「取消並登出」是那頁唯一的出口，不能長得不像按鈕。 */
button.ghost,a.ghost{background:var(--panel-3);color:var(--ink-2)}
/* 這裡只留連結專屬的東西。尺寸在上面的 button,a.ghost 共用宣告裡，
   不要在這裡重寫任何一項——重寫就是下一次分岔的起點。 */
a.ghost{text-decoration:none;display:inline-block}
button.ghost:hover,a.ghost:hover{background:var(--line)}
.danger{background:var(--st-danger)}.danger:hover{background:var(--danger-hover)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:var(--s4)}
/* 最小寬從 170px 降到 150px。導覽搬進側邊欄之後主內容窄了 232px，
   四張 KPI 卡需要 4×170＋3 個間距 ≈ 716px，而容器只有 715px——差 1px 就折成 3+1，
   「等待接手 / 我正在處理 / 尚未結案 / 最近已完成」這組本來要並排比較的數字被拆成兩行。 */
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:var(--s3);margin-bottom:var(--s4)}
.stat{background:var(--panel);border:1px solid var(--line);border-radius:var(--r-md);padding:var(--s4)}
/* 2026-10-28 團隊 二追：KPI 數字 fs-metric 30→22 讓卡高顯著縮 */
.stat b{display:block;font-size:22px;line-height:1.15;letter-spacing:-.02em}
.stat span{color:var(--muted);font-size:var(--fs-sm)}
/* 總覽指揮中心（對齊業務系統 DashboardPage.tsx 的節奏）：
   問候頭 → 顧客摘要薄卡 → 行動型 KPI（皆可點）→ 預警中心 2/3 ＋ 快捷動作 1/3。
   Codex 四軸評審採納：KPI 欄最小 170px（塞得下「›」與語境行）、
   預警列左緣 3px severity 色條、chevron 全站統一「›」。 */
.hero-head{margin-bottom:var(--s4)}
.hero-head .eyebrow{font-size:var(--fs-2xs);letter-spacing:.18em;color:var(--brand);
  font-weight:var(--fw-med)}
.hero-head h1{margin:2px 0 var(--s2);font-size:26px;line-height:var(--lh-tight)}
.hero-head h1 b{color:var(--brand)}
.role-pill{display:inline-block;background:var(--hover-tint);color:var(--brand);
  border-radius:999px;padding:2px 10px;font-size:var(--fs-xs);font-weight:var(--fw-med)}
.card.slim-link{display:flex;justify-content:space-between;align-items:center;gap:var(--s3);
  padding:var(--s3) var(--s5);text-decoration:none;color:var(--ink)}
.card.slim-link:hover{background:var(--hover-tint)}
.card.slim-link .num{font-size:var(--fs-lg)}
/* 2026-10-28 團隊 二追：KPI 卡再緊，padding 10/12→6/10、min-width 140→120、數字字號小一點 */
.stats.kpi-row{grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:6px}
.kpi-row .kpi{position:relative;display:block;text-decoration:none;color:inherit;padding:6px 10px;margin:0;
  transition:border-color var(--dur) var(--ease)}
.kpi-row .kpi:hover,.kpi-row .kpi:focus-visible{border-color:var(--brand)}
.kpi-row .kpi b{font-variant-numeric:tabular-nums}
.kpi-row .kpi .ctx{display:block;color:var(--muted);font-size:var(--fs-2xs);margin-top:2px}
.kpi-row .kpi .go{position:absolute;top:var(--s3);right:var(--s3);color:var(--brand)}
.overview-grid{display:grid;grid-template-columns:1fr 1fr;gap:var(--s4);align-items:start}
.alert-row{display:flex;justify-content:space-between;align-items:center;gap:var(--s3);
  padding:var(--s2) var(--s3);margin-bottom:var(--s2);border:1px solid var(--line);
  border-left:3px solid var(--line);border-radius:var(--r-sm);
  text-decoration:none;color:var(--ink)}
.alert-row:hover{background:var(--hover-tint)}
.alert-row.red{border-left-color:var(--st-danger)}
.alert-row.amber{border-left-color:var(--st-wait)}
.alert-count{border-radius:999px;padding:1px 9px;font-size:var(--fs-xs);font-weight:var(--fw-med)}
.alert-row.red .alert-count{background:var(--st-danger-bg);color:var(--st-danger-ink)}
.alert-row.amber .alert-count{background:var(--st-wait-bg);color:var(--st-wait-ink)}
.quicklink{display:flex;align-items:center;gap:var(--s3);padding:var(--s2) var(--s3);
  margin-bottom:var(--s2);border:1px solid var(--line);border-radius:var(--r-sm);
  text-decoration:none;color:var(--ink)}
.quicklink:hover{background:var(--hover-tint);border-color:rgba(8,145,178,.4)}
.quicklink .ql-t{font-weight:var(--fw-med)}
.quicklink small{display:block;color:var(--muted)}
.quicklink .chev{margin-left:auto;color:var(--muted)}
/* 總覽的「全部功能」。側欄在窄視窗會收起來，總覽是唯一一定看得到的頁，
   所以完整清單放這裡。auto-fill 而非固定欄數：手機一欄、桌機三四欄，
   不必為斷點各寫一次。 */
/* 2026-10-28 團隊 #14：總覽右區功能列表壓縮上下間距，別浪費垂直空間。 */
.feature-map{display:grid;gap:4px 8px;
  grid-template-columns:repeat(auto-fill,minmax(220px,1fr))}
.feature-group{margin:0 0 2px;font-size:var(--fs-xs);color:var(--nav-label);
  font-weight:var(--fw-med);letter-spacing:.04em}
.feature-map .quicklink{margin-bottom:2px;padding:4px 8px;font-size:var(--fs-sm)}
.feature-map .quicklink small{font-size:var(--fs-2xs);line-height:1.25}
/* 首頁改版（2026-10-05）：警示帶兩區、可折疊卡、設定區。 */
/* 2026-10-28 團隊 三追+六追：/admin/me 改左右兩面濃縮集中、上下再縮。
   卡 padding 10→6/10、卡 gap 6→4、me-split margin-bottom 從 s3→4。
   me-profile-table 每列 padding 壓到 3/8，fs-xs 字體讓資料更密。 */
.me-split{display:grid;grid-template-columns:minmax(300px,1fr) minmax(0,1.8fr);
  gap:8px;align-items:start;margin-bottom:4px}
.me-col-left,.me-col-right{display:flex;flex-direction:column;gap:4px;min-width:0}
.me-col-left .card,.me-col-right .card{padding:6px 10px;margin-bottom:0}
.me-col-left .card h2,.me-col-right .card h2{margin:0 0 4px;font-size:var(--fs-sm)}
.me-profile-table{width:100%;font-size:var(--fs-xs)}
.me-profile-table th,.me-profile-table td{padding:3px 8px;vertical-align:top;line-height:1.25}
.me-profile-table th{color:var(--muted);font-size:var(--fs-2xs);white-space:nowrap;width:30%}
@media (max-width:960px){.me-split{grid-template-columns:1fr}}
/* 2026-10-28 團隊 二追：alertband 再緊，margin 6→4、card padding 8/12→5/10 */
.alertband{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin:4px 0}
.alertband .card{border-left:4px solid var(--st-danger);padding:5px 10px;margin-bottom:0}
.alertband .card.bandops{border-left-color:var(--st-wait)}
.alertband h2{margin:0 0 4px;font-size:var(--fs-sm)}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:var(--s2);vertical-align:middle;flex:none}
.dot.red{background:var(--st-danger)}.dot.amber{background:var(--st-wait)}.dot.ok{background:var(--st-ok)}
.okline{padding:var(--s2) 0;color:var(--st-ok-ink);font-size:var(--fs-sm)}
.sysitem{border-top:1px solid var(--line-2)}
.sysitem>summary{list-style:none;cursor:pointer;padding:var(--s2) 0;font-size:var(--fs-sm)}
.sysitem>summary::-webkit-details-marker{display:none}
.sysitem>summary::before{content:"▸";color:var(--muted);margin-right:4px;font-size:11px}
.sysitem[open]>summary::before{content:"▾"}
.sysdetail{font-size:var(--fs-sm);color:var(--ink-2);padding:0 0 var(--s2) 16px;line-height:1.5}
.sysdetail ul{margin:4px 0;padding-left:18px}
.opsrow{display:flex;justify-content:space-between;align-items:center;gap:var(--s2);
  padding:var(--s2) 0;border-top:1px solid var(--line-2);text-decoration:none;color:var(--ink);font-size:var(--fs-sm)}
.opsrow:hover{color:var(--brand)}
.alertband .more{display:inline-block;margin-top:var(--s2);font-size:var(--fs-sm)}
.foldcard>summary,.settings>summary{list-style:none;cursor:pointer;display:flex;align-items:center;
  gap:var(--s2);flex-wrap:wrap}
.foldcard>summary::-webkit-details-marker,.settings>summary::-webkit-details-marker{display:none}
.foldcard>summary .fold-t,.settings>summary .fold-t{font-size:var(--fs-lg);font-weight:var(--fw-med)}
.foldcard>summary .chev,.settings>summary .chev{margin-left:auto;color:var(--muted);
  transition:transform var(--dur) var(--ease)}
.foldcard[open]>summary .chev,.settings[open]>summary .chev{transform:rotate(90deg)}
.settings{margin-top:var(--s4)}
.actions{display:flex;gap:var(--s2);align-items:center;flex-wrap:wrap}.actions form{margin:0}
/* 工單清單吃寬的那一欄，旁邊的說明吃窄的。
   2026-09-01 瀏覽器實測：原本反過來寫成 34% / 1fr，於是「處理順序」那段固定說明文字
   拿到 781px，真正要做事的工單只有 411px；而說明只有 234px 高，右側因此空了一萬五千像素。
   說明看一次就會了，工單是每天要看的——寬度要給後者。 */
.support-grid{display:grid;grid-template-columns:1fr minmax(240px,300px);gap:var(--s4);align-items:start}
/* 側欄資訊跟著捲（2026-09-04 團隊：空白太多）。右欄內容只有兩三百像素高，
   工單清單卻有好幾千——不釘住的話，捲第二屏開始右側就是一整片死白。
   top 值＝sticky 頁首高度＋一點呼吸；max-height 讓內容過長時自己捲。 */
.support-grid>aside,.workbench-hero>aside{position:sticky;top:72px;
  max-height:calc(100vh - 88px);overflow:auto}
/* 收合起來的對話紀錄。summary 要看起來可以按——原生樣式太像純文字，
   實測時很容易被當成標題而沒人去點。 */
/* 提示區塊的說明文字。2026-09-01 瀏覽器實測：兩塊設定提示各 88px 高、四五行說明，
   把第一張顧客卡片推到 740px（視窗才 900px），等於一進工作台先讀兩段教學。
   標題講「是什麼」、這行講「怎麼做」，一行就夠。 */
.notice-hint{display:block;margin-top:4px;font-size:.85rem;color:var(--ink-2);line-height:1.5}
/* 搜尋列。2026-09-01 查證：全站 27 個頁面，type="search" 出現 0 次——
   顧客一多就只能用瀏覽器的 Ctrl+F 在「這一頁載到的那批」裡找，找不到的以為不存在。
   搜尋框刻意吃掉整行寬度：它是這一頁最常用的東西，不該跟按鈕擠在一起。 */
.filters{display:flex;gap:var(--s3);align-items:flex-end;flex-wrap:wrap;
  margin:var(--s3) 0}
.filter-search{flex:1 1 320px;margin:0}
.filter-search input{width:100%}
/* 工作台的搜尋列與狀態籤併成一列（2026-09-12 團隊「上半部緊襯一點」）：
   寬的時候搜尋在左、籤在右；窄的時候自然折成兩列，不需要另寫斷點。 */
/* 2026-10-17 團隊 第四輪：toolbar 壓矮、留更多空間給對話。 */
.wb-toolbar{display:flex;flex-wrap:wrap;gap:4px var(--s2);align-items:center;margin:0 0 var(--s1);font-size:var(--fs-xs)}
/* ③ 搜尋框＋「搜尋」鈕固定同一行：flex-wrap:nowrap，窄螢幕縮框寬（min-width:0）而非折到第二行。 */
.wb-toolbar .filters{flex:1 1 320px;min-width:0;margin:0;flex-wrap:nowrap;align-items:center}
.wb-toolbar .actions{flex:0 1 auto}
/* 「搜尋工單」標籤放輸入框左邊同一列，不再自己佔一行。 */
.wb-toolbar .filter-search{display:flex;align-items:center;gap:8px;flex:1 1 auto;min-width:0;margin:0}
.wb-toolbar .filter-search>span{white-space:nowrap;font-size:var(--fs-sm)}
.wb-toolbar .filter-search input{min-width:0}
.wb-toolbar .filters>button{white-space:nowrap;flex:0 0 auto}
/* 放大鏡用背景圖，不佔 DOM——這裡沒有圖示系統，加一個 <svg> 只為了裝飾
   會讓螢幕閱讀器多唸一個沒有意義的東西。 */
.filter-search input[type=search]{
  background-image:url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%2364748b' stroke-width='2'><circle cx='11' cy='11' r='7'/><path d='M20 20l-3.5-3.5'/></svg>");
  background-repeat:no-repeat;background-position:10px center;background-size:16px;
  padding-left:34px}
/* 等寬數字：預設字型的 1 比 0 窄，上下兩列的位數就對不齊，要一位一位數才知道誰大。
   只換數字寬度、不動對齊方式——逐欄右對齊要為每一欄加 class，那是另一件事。 */
table td,table th,.stat b,.stat-value{font-variant-numeric:tabular-nums}
.ticket-log{margin:var(--s2) 0}
.ticket-log>summary{cursor:pointer;padding:var(--s2) 0;font-size:.86rem;color:var(--ink-2);
  list-style:none;display:flex;align-items:center;gap:6px}
.ticket-log>summary::-webkit-details-marker{display:none}
/* 用 --muted 不用 --ink-3：後者從來沒有定義過，var() 失效會讓 color 變成繼承，
   箭頭因此跟文字同色，「淺一階」的意圖根本沒生效。 */
.ticket-log>summary::before{content:"▸";color:var(--muted);transition:transform .15s}
.ticket-log[open]>summary::before{transform:rotate(90deg)}
.ticket-log>summary:hover{color:var(--ink)}
.ticket-log>summary:focus-visible{outline:2px solid var(--brand);outline-offset:2px;border-radius:4px}
/* 品牌管理頁每張品牌卡的表單收合（2026-09-07 收密度）。summary 要比工單卡的大一號、
   看起來像可以按的東西——它是這一頁唯一的入口，被當成標題略過的話整張卡就是空的。 */
.brand-fold>summary{font-size:.95rem;font-weight:600;color:var(--ink);padding:var(--s2) 0}
.workbench-hero{display:grid;grid-template-columns:minmax(0,1fr) minmax(280px,380px);gap:var(--s4);align-items:start}
.workbench-alert{border:1px solid var(--st-wait);background:var(--st-wait-bg);color:var(--st-wait-ink);
                 border-radius:var(--r-lg);padding:var(--s3) var(--s4);margin:var(--s3) 0}
/* 2026-10-17 團隊 砍 ①：空文字時整個 banner 收起不佔版面。 */
.workbench-alert:empty{display:none}
/* 分頁列。2026-09-02：在這之前工作台的 SQL 是 LIMIT 100，第 101 張以後沒有任何
   路徑到得了——沒有網址、沒有按鈕、沒有捲軸。現在每一頁都有自己的網址。
   「上一頁」在第 1 頁不是隱藏而是變灰字：位置固定，手指才不會因為按鈕跳位而按錯。 */
.pager{display:flex;gap:var(--s2);align-items:center;flex-wrap:wrap;
  margin:var(--s4) 0 var(--s2);padding-top:var(--s3);border-top:1px solid var(--line)}
.pager-at{font-size:var(--fs-sm);color:var(--ink-2);font-variant-numeric:tabular-nums}
.pager .muted{opacity:.6}
/* 工單列表的 Gmail 式條列（2026-09-08 團隊）。
   一列一張工單，收合時只有一行；點一下展開就是原本的完整卡片。
   用原生 <details>，沒有 JavaScript——這一頁的既有收合也是這樣做的。 */
.mail-item{border-bottom:1px solid var(--line);background:var(--panel)}
.mail-item:first-of-type{border-top:1px solid var(--line)}
/* 六欄（團隊 2026-09-08 指定）：時間／來源／名稱／問題分類／負責人／狀態。
   用 grid 而不是 flex，因為條列的價值全在「上下對齊、可以用掃的」——
   flex 每一列各自算寬度，同一欄在不同列會左右錯開，眼睛就得重新找一次。
   欄寬與表頭共用同一組變數，改一次兩邊一起動，不會表頭與內容對不齊。 */
/* 欄寬依序：未讀點／時間／來源／名稱／問題分類／負責人／狀態。
   2026-09-08 修正：上一版把 1fr 給了「名稱」，但最需要空間的是「問題分類」
   （它放的是顧客講的那句話）。名稱是人名，固定寬就夠；1fr 要給會變長的那一欄。
   欄寬與表頭共用這一組變數，所以改這裡兩邊一起動。 */
/* 2026-10-06 再改版：六欄精簡成五欄＝未讀點／時間／名稱·需求／負責人／動作。
   來源與問題分類不再各佔一欄，收進「名稱·需求」欄的小字；狀態不再獨立成欄
   （負責人欄的「待接手」＋整列明暗＋動作鈕已足以辨識）。三處欄數仍要一致：
   --mail-cols 五個值＝mail_head 五個 span＝row() summary 五格。 */
/* ④ 欄距重配（2026-10-07 微調）：時間窄（放得下「2026-09-10 17:57」即可）、名稱·需求吃主要寬度、
   負責人中等；gap 由 12px 拉到 16px，三欄不再互相擠。仍是五欄＝mail_head 五 span＝row() 五格。 */
.mail-list{--mail-cols:10px 120px minmax(0,1fr) 96px 84px;
  display:flex;flex-direction:column}
.mail-head,.mail-item>summary{display:grid;grid-template-columns:var(--mail-cols);
  align-items:center;gap:var(--s2) var(--s4);padding:var(--s2) var(--s3)}
.mail-head{font-size:var(--fs-xs);color:var(--muted);letter-spacing:.04em;
  border-bottom:1px solid var(--line);background:var(--panel-2)}
.mail-item>summary{cursor:pointer;list-style:none;min-height:44px}
.mail-col{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mail-time{font-variant-numeric:tabular-nums}
.mail-time small,.mail-source small,.mail-kind small{display:block;
  font-size:var(--fs-xs);color:var(--muted);font-weight:400;
  overflow:hidden;text-overflow:ellipsis}
/* 名稱欄：頭像 ＋ 名字。頭像固定 22px，名字自己撐開並可截斷——
   grid 子項要能縮，所以內層那個 span 也要 min-width:0（外層設了不夠）。 */
.mail-name{font-weight:var(--fw-med);display:flex;align-items:center;gap:6px}
.mail-name-text{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mail-avatar{flex:0 0 22px;width:22px;height:22px;border-radius:50%;object-fit:cover}
/* 沒有頭像時用字首替身，不留一個空洞——空洞會讓有頭像與沒頭像的兩列對不齊。 */
.mail-avatar-none{display:inline-flex;align-items:center;justify-content:center;
  background:var(--hover-tint);color:var(--brand);font-size:var(--fs-xs)}
/* 顧客傳的圖片。橫向捲而不是換行：張數不固定，換行會讓卡片高度跳來跳去。 */
.ticket-media{padding:var(--s2) var(--s3) 0}
.ticket-media>b{font-size:var(--fs-sm);color:var(--ink-2)}
.media-strip{display:flex;gap:var(--s2);overflow-x:auto;padding:var(--s2) 0}
.media-strip img{height:72px;width:auto;border-radius:var(--r-sm);
  border:1px solid var(--line);flex:0 0 auto}
.media-strip a:focus-visible img{outline:2px solid var(--brand);outline-offset:2px}
.mail-kind{color:var(--ink-2)}
.mail-unassigned{color:var(--st-wait-ink);font-weight:var(--fw-med)}
.mail-state{display:flex;gap:var(--s1);flex-wrap:wrap;justify-content:flex-end}
/* 預設的三角形箭頭要兩種寫法才在各家瀏覽器都消失。 */
.mail-item>summary::-webkit-details-marker{display:none}
.mail-item>summary::marker{content:""}
.mail-item>summary:hover{background:var(--hover-tint)}
.mail-item>summary:focus-visible{outline:2px solid var(--brand);outline-offset:-2px}
.mail-item[open]>summary{background:var(--panel-2);border-bottom:1px solid var(--line)}
/* 未接手＝Gmail 的未讀：整列加粗，左邊一顆點。
   顏色不是唯一的訊號——狀態籤仍然寫著字，色盲與灰階列印都讀得到。 */
.mail-item.unread>summary{font-weight:var(--fw-med)}
.mail-dot{flex:0 0 8px;width:8px;height:8px;border-radius:50%;background:var(--st-wait)}
.mail-dot.mine{background:var(--st-ok)}
.mail-item.done>summary{opacity:.66}
/* 展開後的卡片不再需要自己的外框與陰影——它已經在列裡面了。 */
.mail-item>.ticket{border:0;border-radius:0;box-shadow:none;margin:0}
/* 每列末端的主動作鈕（2026-10-05）。刻意用 mail-act / mail-act-btn，不叫 handoff-claim-primary：
   那個名字被 test_claim_discoverability 用來定位控制區的接手鈕，列上再冒一顆會誤傷它。 */
.mail-act{display:flex;justify-content:flex-end;align-items:center;min-width:0}
.mail-act form{margin:0}
/* ①C（團隊 2026-10-14：3 處重疊入口精簡 ①C）：列展開後，列上「接手」鈕隱藏，
   由控制區「接手後直接回覆」承接。用 [open] attr 選擇器與 server 吐的 `.mail-item[open]` 一致，
   無 JS 時仍生效。防「同一列同時出現兩顆接手鈕」的視覺重複。 */
.mail-item[open] .mail-act-btn{display:none}
.mail-act-btn{min-height:32px;padding:4px 12px;border-radius:var(--r-pill);
  background:var(--panel-2);color:var(--ink);border:1px solid var(--c-slate-300);
  font-size:var(--fs-xs);white-space:nowrap;cursor:pointer}
.mail-act-btn[data-needs-online]{background:var(--brand);color:var(--on-brand);border-color:var(--brand);font-weight:var(--fw-med)}
.mail-act-btn[data-needs-online]:disabled{background:var(--line);color:var(--muted);border-color:var(--line);cursor:not-allowed}
.mail-act-btn:hover{background:var(--hover-tint)}
/* 雙欄主從（團隊 2026-10-05 核准樣板）：左收件匣、右工單內容。
   只有「有 JS（.wb-split.wb-js）＋ ≥1101px」時才成立（見檔尾的 @media(min-width:1101px)）；
   否則 .wb-detail 收起、退回整欄收件匣＋原生 <details> 行內展開，不留空白或死按鈕。 */
.wb-detail{display:none}
.wb-collapse-btn{display:none;min-height:32px;padding:4px 10px;border-radius:var(--r-pill);
  background:var(--panel-2);color:var(--ink);border:1px solid var(--c-slate-300);
  font-size:var(--fs-xs);white-space:nowrap;cursor:pointer}
.wb-collapse-btn:hover{background:var(--hover-tint)}
/* 窄畫面收成三欄：時間、名稱、狀態。
   「來源／問題分類／負責人」在手機上讓位——不是因為不重要，
   而是六欄擠在 375px 裡每一欄都只剩兩個字，等於六欄都讀不到。
   讓位的三欄在展開後的卡片裡仍然看得到，沒有資訊消失。 */
@media (max-width:720px){
  .mail-list{--mail-cols:8px auto minmax(0,1fr) auto}
  .mail-head{display:none}
  /* 窄螢幕讓位：負責人整欄與名稱欄裡的來源／問題分類小字收起，只留時間·名稱·動作。
     讓位的資訊在展開後的卡片裡仍看得到，沒有消失。 */
  .mail-owner{display:none}
  .mail-name .mail-source,.mail-name .mail-kind{display:none}
}
.ticket{border:1px solid var(--line);border-radius:var(--r-lg);padding:var(--s3) var(--s4);
        margin-bottom:var(--s2);background:var(--panel);box-shadow:var(--sh-1)}
.ticket.open{border-left:5px solid var(--st-wait)}.ticket.mine{border-left:5px solid var(--st-ok)}
.ticket.done{opacity:.72}.ticket textarea{min-height:112px;resize:vertical}.ticket button{min-height:44px}
/* 2026-10-28 團隊 追修 v2 + 四追：reply form 底部工具欄扁平化、不超過底部。
   - 整塊 flex column、內部 textarea+submit 橫排
   - padding 再壓一輪、quick-reply 更小、textarea 更矮
   - sticky bottom 保證永遠在可視底部 */
/* 2026-10-29 團隊 十六追：reply panel 從直立長方形 → 橫向扁平（row 排列省直立空間） */
.handoff-reply-panel{margin-top:var(--s2);padding:4px 6px;border:1px solid var(--brand);
  border-radius:8px;background:color-mix(in srgb,var(--hover-tint) 42%,var(--panel));box-shadow:var(--sh-1);
  display:flex;flex-direction:row;flex-wrap:wrap;gap:4px 6px;align-items:center;
  position:sticky;bottom:0;z-index:5}
.handoff-reply-panel>label{flex:1 1 180px;min-width:0;margin:0}
.handoff-reply-panel .reply-row{width:100%;order:99}
.handoff-reply-panel>label>span{font-size:var(--fs-2xs);color:var(--muted);font-weight:500}
.handoff-reply-panel .ticket-tools{margin:0;display:flex;flex-wrap:wrap;gap:4px;align-items:center;font-size:var(--fs-2xs)}
.handoff-reply-panel .ticket-tools b{font-size:var(--fs-xs)}
.handoff-reply-panel .ticket-tools .muted{display:none}
.handoff-reply-panel .reply-guidance{margin:0;padding:0;border:0;background:none;font-size:var(--fs-2xs)}
.handoff-reply-panel .reply-guidance>summary{display:inline-block;padding:2px 8px;border-radius:999px;
  background:var(--panel);border:1px solid var(--line);color:var(--muted);cursor:pointer}
.handoff-reply-panel .reply-guidance>summary::-webkit-details-marker{display:none}
.handoff-reply-panel .reply-guidance[open]{padding:4px 8px;background:var(--panel);border:1px solid var(--line);border-radius:6px}
.handoff-reply-panel .wb-quote-src{margin:0;font-size:var(--fs-2xs)}
.handoff-reply-panel .wb-quote-src>summary{display:inline-block;padding:2px 8px;border-radius:999px;
  background:var(--panel);border:1px solid var(--line);color:var(--muted);cursor:pointer}
.handoff-reply-panel .quick-reply{min-height:24px;padding:2px 8px;font-size:var(--fs-2xs);line-height:1.2}
.handoff-reply-panel label{margin-bottom:0;display:block}
.handoff-reply-panel .reply-row{display:flex;align-items:stretch;gap:4px}
.handoff-reply-panel .reply-row textarea{flex:1 1 auto;min-height:32px;max-height:96px;
  border-color:var(--brand);padding:4px 8px;font-size:var(--fs-sm);line-height:1.35;resize:vertical}
.handoff-reply-panel .reply-row button[type=submit]{min-height:0;padding:4px 10px;font-weight:600;
  font-size:var(--fs-xs);align-self:stretch;white-space:nowrap;flex:0 0 auto}
/* 2026-10-28 團隊 四追：結案 details inline 貼在 reply form 右下角一起扁平 */
.handoff-resolve-fold{margin:0;font-size:var(--fs-2xs);align-self:flex-end}
.handoff-resolve-fold>summary{display:inline-block;padding:2px 8px;border-radius:999px;cursor:pointer;
  background:var(--panel);border:1px solid var(--line);color:var(--muted);list-style:none}
.handoff-resolve-fold>summary::-webkit-details-marker{display:none}
.handoff-resolve-fold[open]{padding:4px 8px;background:var(--panel);border:1px solid var(--line);border-radius:6px}
.handoff-resolve-fold form{display:flex;gap:4px;align-items:center;flex-wrap:wrap;margin:4px 0 0}
.handoff-resolve-fold form select{width:auto;flex:1 1 120px;padding:2px 6px;font-size:var(--fs-2xs)}
.handoff-resolve-fold form button{min-height:0;padding:3px 10px;font-size:var(--fs-2xs)}
/* 2026-10-28 團隊 追修 v3：頂部「服務品牌／客服狀態」label 從上下組合改成左右，
   讓標題與下拉同一行，省垂直空間。 */
.topbar-pick{display:inline-flex!important;align-items:center;gap:6px}
.topbar-pick>span{display:inline-block!important;margin:0!important;white-space:nowrap}
.topbar-pick>select{width:auto!important;min-width:120px}
.handoff-direct-reply{scroll-margin-top:80px}
/* 2026-10-28 團隊 二追：bubble 比照 Gmail 密度放寬——
   之前砍太緊看不清楚；gap 3→5、padding 3/9→6/12、line-height 1.35→1.45。 */
.handoff-transcript{display:flex;flex-direction:column;gap:5px;
  padding:10px 12px;min-height:200px;max-height:min(360px,50vh);overflow:auto;
  background:var(--panel);border:1px solid var(--line);border-radius:10px}
.handoff-transcript .msg{max-width:72%;padding:6px 12px;line-height:1.45;
  word-wrap:break-word;white-space:pre-wrap;font-size:var(--fs-sm)}
.handoff-transcript .msg-user{align-self:flex-start;background:var(--panel-3);color:var(--ink);
  border-radius:12px 12px 12px 2px}
/* 2026-10-28 團隊 #15：機器人也靠右（跟客服一致對齊），兩者用不同底色區分：
   機器人 = 淺藍；客服 = 深藍白字。顧客仍靠左（灰）。 */
.handoff-transcript .msg-bot{align-self:flex-end;background:var(--st-info-bg);color:var(--ink);
  border-radius:12px 12px 2px 12px}
/* 2026-10-17 團隊 第五輪：砍每則氣泡上的「🤖 智能客服」label、改用 section header 分段。 */
.handoff-transcript .msg-section-header{align-self:stretch;text-align:center;
  color:var(--muted);font-size:var(--fs-2xs);padding:4px 0 2px;
  border-top:1px dashed var(--line);margin-top:6px}
.handoff-transcript .msg-section-header:first-child{border-top:0;margin-top:0}
.handoff-transcript .msg-agent{align-self:flex-end;background:var(--c-blue-600);color:var(--panel);
  border-radius:14px 14px 2px 14px}
.handoff-transcript .msg-sys{align-self:center;background:transparent;color:var(--muted);
  font-size:var(--fs-xs);max-width:90%;text-align:center;padding:4px 8px}
/* 2026-10-28 團隊 #8：訊息時間戳（[HH:MM] 從 transcript 行首解析），
   貼在氣泡右下角、tabular-nums、不搶主內容。 */
.handoff-transcript .msg time.msg-time{display:block;margin-top:2px;
  font-size:var(--fs-2xs);color:var(--muted);font-variant-numeric:tabular-nums;text-align:right;opacity:.75}
.handoff-transcript .msg-agent time.msg-time{color:rgba(255,255,255,.75)}
/* 2026-10-28 團隊 #13：轉人工發起點色帶 marker — 區分建單前對話與接手後回覆 */
.handoff-transcript .msg-handoff-marker{align-self:stretch;text-align:center;
  color:var(--on-brand);font-size:var(--fs-xs);font-weight:600;
  padding:4px 8px;margin:6px 0;border-radius:6px;
  background:linear-gradient(90deg,transparent,var(--brand) 20%,var(--brand) 80%,transparent);
  letter-spacing:.08em}
/* 2026-10-16：工單列表來源平台 chip（團隊 全 A Q2） */
.mail-name .mail-source{display:inline-flex;align-items:center;gap:4px;
  padding:2px 8px;border-radius:999px;font-size:var(--fs-2xs);
  background:var(--panel-3);color:var(--c-slate-700);border:1px solid var(--line)}
.mail-name .mail-source[data-ch='line']{background:var(--st-ok-bg);color:var(--st-ok-ink);border-color:var(--st-ok)}
.mail-name .mail-source[data-ch='web']{background:var(--st-info-bg);color:var(--st-info-ink);border-color:var(--st-info)}
.mail-name .mail-source small{color:inherit;opacity:0.7;margin-left:2px}
/* 2026-10-16：功能鍵折下拉（團隊 全 A Q1）
   2026-10-28 團隊 四追：margin/padding 壓、border dashed→無，整塊更扁平。 */
.wb-more-actions{margin-top:4px;padding-top:4px}
.wb-more-actions>summary{cursor:pointer;color:var(--muted);font-size:var(--fs-sm);
  list-style:none;padding:4px 0}
.wb-more-actions>summary::-webkit-details-marker{display:none}
.wb-more-actions>summary::before{content:'▸ ';transition:transform .2s}
.wb-more-actions[open]>summary::before{content:'▾ '}
.wb-more-actions>*:not(summary){margin-top:var(--s2)}
/* 2026-10-16：右欄上半基礎資料折疊（團隊 全 A Q3） */
/* 2026-10-17 團隊 第四輪：ticket-more 的 summary 更窄、展開內容更小。 */
.ticket-more{margin:2px 0}
.ticket-more>summary{cursor:pointer;color:var(--muted);font-size:var(--fs-2xs);
  list-style:none;padding:1px 0;line-height:1.2}
.ticket-more>summary::-webkit-details-marker{display:none}
.ticket-more>summary::before{content:'▸ '}
.ticket-more[open]>summary::before{content:'▾ '}
.ticket-more .ticket-times{margin:2px 0;font-size:var(--fs-2xs)}
.ticket-more-pills{display:flex;gap:2px;flex-wrap:wrap;margin-top:2px;font-size:var(--fs-2xs)}
.handoff-transcript-legacy{margin:var(--s2) 0 0;padding:var(--s3);max-height:520px;overflow:auto;
  white-space:pre-wrap;overflow-wrap:anywhere;background:var(--panel-3);border:1px solid var(--line-2);
  border-radius:10px;line-height:1.6;font:inherit;color:var(--ink)}
.handoff-claim-primary{min-height:48px;padding-inline:20px;font-weight:700}
.handoff-claim-primary:disabled{background:var(--line);color:var(--muted);cursor:not-allowed;box-shadow:none}
/* 訊息式雙欄工單卡（團隊 2026-09-24 核准）：左問題串、右回覆區；窄螢幕自動堆疊。 */
/* 2026-10-06 再改版：右欄以完整對話為主，操作不再佔右半欄。.ticket-panes 改成單欄堆疊
   （保留 display:grid），寬螢幕右欄用 order 把操作收成頂部工具列、對話全寬在下。 */
/* 2026-10-17 團隊 第四輪：panes 間距壓小。 */
.ticket-panes{display:grid;grid-template-columns:1fr;gap:4px;align-items:start;margin-top:4px}
.ticket-pane{min-width:0;display:flex;flex-direction:column;gap:var(--s2)}
@media(max-width:900px){.ticket-panes{grid-template-columns:1fr}}
/* 接手前提閘門：不只是提示，要醒目到跳不過。 */
#claim-precondition{border:2px solid var(--st-wait);background:color-mix(in srgb,var(--st-wait) 12%,var(--panel))}
#claim-precondition>b{font-size:var(--fs-md)}
/* 2026-10-28 團隊 #20：/admin/conversations 做成 Gmail split pane——
   左邊列表、右邊 inline detail panel；點列表某項 AJAX fetch 詳情塞 panel、
   URL hash 記選中、refresh 保留。深連結 /admin/conversations/{id} 仍可用。
   2026-10-28 團隊 G8：預設全列表（panel 0 寬）、選中後列表收窄 300px 詳情全寬。
   2026-10-28 團隊 G2：選中列背景改用 st-info-bg（跟 Gmail 一致的淺藍）。 */
.gm-conv-split{display:grid;grid-template-columns:1fr 0;gap:0;
  align-items:start;margin-bottom:var(--s4);transition:grid-template-columns .2s var(--ease),gap .2s var(--ease)}
.gm-conv-split.gm-focus{grid-template-columns:minmax(260px,320px) minmax(0,1fr);gap:12px}
.gm-conv-split .conversation-list-card{margin:0}
.gm-conv-panel{position:sticky;top:72px;max-height:calc(100vh - 100px);overflow:auto;
  background:var(--panel);border:1px solid var(--line);border-radius:12px;
  padding:12px;box-shadow:var(--sh-1);visibility:hidden}
.gm-conv-split.gm-focus .gm-conv-panel{visibility:visible}
.gm-conv-panel-placeholder{display:flex;align-items:center;justify-content:center;
  min-height:280px;color:var(--muted);font-size:var(--fs-sm);text-align:center;padding:16px}
.gm-conv-panel-placeholder::before{content:"📧 ";font-size:28px;display:block;margin-bottom:8px}
.gm-conv-split .conversation-list-table tr{cursor:pointer}
.gm-conv-split .conversation-list-table tr.gm-selected td{background:var(--st-info-bg);font-weight:var(--fw-med)}
.gm-conv-split .conversation-list-table tr.gm-selected td:first-child{border-left:3px solid var(--brand)}
/* G8 收窄模式下只顯關鍵欄位（時間+顧客+操作），其餘藏起省空間 */
.gm-conv-split.gm-focus .conversation-list-table th:nth-child(2),
.gm-conv-split.gm-focus .conversation-list-table th:nth-child(3),
.gm-conv-split.gm-focus .conversation-list-table th:nth-child(5),
.gm-conv-split.gm-focus .conversation-list-table th:nth-child(6),
.gm-conv-split.gm-focus .conversation-list-table td:nth-child(2),
.gm-conv-split.gm-focus .conversation-list-table td:nth-child(3),
.gm-conv-split.gm-focus .conversation-list-table td:nth-child(5),
.gm-conv-split.gm-focus .conversation-list-table td:nth-child(6){display:none}
/* G9 pop-out 按鈕：panel 和 drawer 共用 */
.gm-popout{float:right;background:none;border:0;color:var(--muted);min-height:0;
  padding:2px 8px;font-size:14px;cursor:pointer;margin-right:4px}
.gm-popout:hover{color:var(--brand)}
.gm-popout::before{content:"🪟 "}
/* G5 鍵盤快捷鍵說明 modal */
.gm-help-modal{position:fixed;inset:0;background:rgba(15,23,42,.4);z-index:50;
  display:none;align-items:center;justify-content:center}
.gm-help-modal.gm-open{display:flex}
.gm-help-modal>div{background:var(--panel);border-radius:12px;padding:20px 24px;
  max-width:420px;box-shadow:var(--sh-2)}
.gm-help-modal h3{margin:0 0 12px}
.gm-help-modal dl{display:grid;grid-template-columns:auto 1fr;gap:4px 16px;margin:0 0 12px}
.gm-help-modal dt{font-family:ui-monospace,SFMono-Regular,monospace;background:var(--panel-3);
  padding:2px 8px;border-radius:4px;font-size:var(--fs-xs);color:var(--brand);text-align:center}
.gm-help-modal dd{margin:0;align-self:center;font-size:var(--fs-sm)}
/* G9 focus 模式：pop-out 新視窗（?focus=1）藏側欄/頂列，純對話全頁 */
body.conv-focus .sidebar,body.conv-focus header,body.conv-focus #csbot-session-expired{display:none!important}
body.conv-focus .shell{grid-template-columns:1fr}
body.conv-focus main.admin-page{max-width:none;padding:12px}
body.conv-focus .conversation-detail-card{margin-top:0}
.gm-conv-panel .gm-close{float:right;background:none;border:0;color:var(--muted);
  min-height:0;padding:2px 8px;font-size:16px;cursor:pointer}
.gm-conv-panel .gm-close:hover{color:var(--ink)}
.gm-conv-panel .conversation-shell{max-height:none;height:auto;border:0;padding:0}
.gm-conv-panel .conversation-thread{max-height:calc(100vh - 300px)}
.gm-conv-panel .conversation-compact-head{padding-bottom:8px;border-bottom:1px solid var(--line-2)}
@media (max-width:960px){
  .gm-conv-split{grid-template-columns:1fr}
  .gm-conv-panel{position:static;max-height:none;display:none}
  .gm-conv-split.gm-focus .conversation-list-card{display:none}
  .gm-conv-split.gm-focus .gm-conv-panel{display:block}
}
/* 2026-10-28 團隊 A：/admin/handoffs 等頁沒有 split layout，panel 用右側浮動
   drawer 呈現；點「到完整對話頁 →」等 js-open-conv 連結就展開這 drawer。 */
.gm-conv-drawer{position:fixed;top:72px;right:0;bottom:0;width:min(640px,55vw);
  background:var(--panel);border-left:1px solid var(--line);
  box-shadow:-8px 0 28px rgba(15,23,42,.14);z-index:30;overflow:auto;padding:12px;
  transform:translateX(100%);transition:transform .18s var(--ease)}
.gm-conv-drawer.gm-open{transform:translateX(0)}
.gm-conv-drawer .gm-close{float:right;background:none;border:0;color:var(--muted);
  min-height:0;padding:2px 8px;font-size:18px;cursor:pointer}
.gm-conv-drawer .gm-close:hover{color:var(--ink)}
.gm-conv-drawer .conversation-shell{max-height:none;height:auto;border:0;padding:0}
.gm-conv-drawer .conversation-thread{max-height:calc(100vh - 240px)}
.gm-conv-drawer-backdrop{position:fixed;inset:0;background:rgba(15,23,42,.18);
  z-index:29;opacity:0;pointer-events:none;transition:opacity .18s var(--ease)}
.gm-conv-drawer-backdrop.gm-open{opacity:1;pointer-events:auto}
.conversation-list-card{padding:var(--s3) var(--s4);padding-bottom:var(--s3)}
.conversation-list-card>h2{display:flex;align-items:center;gap:var(--s2);margin-bottom:var(--s2)}
.conversation-list-card>table{margin-top:var(--s2);border-collapse:separate;border-spacing:0}
.conversation-list-table th,.conversation-list-table td{padding:10px 14px}
.conversation-list-table th{position:static}
.conversation-list-card>table tr:not(:first-child):hover{background:var(--hover-tint)}
.conversation-list-card>table td:last-child,.conversation-list-card>table th:last-child{white-space:nowrap}
.conversation-list-card>table a{font-weight:var(--fw-med)}
.conversation-last-msg{font-size:var(--fs-2xs);color:var(--muted);margin-top:2px;max-width:320px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;line-height:1.4;word-break:break-word}
/* 2026-10-19 團隊 要「文字小一點、密集一點、不浪費空間」：
   gap 10→5、padding 壓窄、bubble padding 10×14→5×10、字 15→13、avatar 30→22、line-height 1.55→1.4 */
.conversation-detail-card{padding:8px 12px;margin-bottom:8px}
.conversation-compact-head{display:flex;align-items:center;gap:8px;min-width:0;white-space:nowrap}
.conversation-compact-head .conversation-person{font-weight:700;overflow:hidden;text-overflow:ellipsis}
.conversation-compact-head .conversation-number{margin-left:auto;color:var(--muted);font-size:var(--fs-xs)}
.conversation-icon-link,.conversation-member-link{display:inline-flex;align-items:center;justify-content:center;width:30px;height:30px;flex:0 0 30px;border:1px solid var(--line);border-radius:50%;text-decoration:none;background:var(--panel-2);font-size:15px}
.conversation-channel{font-size:var(--fs-xs);padding:2px 7px;border-radius:var(--r-pill);background:var(--ch-line-bg);color:var(--ch-line-ink)}
.conversation-shell{display:flex;flex-direction:column;height:calc(100dvh - 190px);min-height:360px;max-height:720px;padding:0;overflow:hidden}
/* 2026-10-28 團隊 二追：對話欄高比照 Gmail 密度放寬——
   之前砍太緊；gap 2→5、padding 4/6→8/10、message gap 4→6。 */
.conversation-thread{display:flex;flex:1;min-height:0;overflow-y:auto;flex-direction:column;gap:5px;padding:8px 10px 10px;background:var(--panel-3);border-bottom:1px solid var(--line-2);font-size:var(--fs-sm);scroll-behavior:smooth}
.conversation-message{display:flex;max-width:min(78%,760px);gap:6px;align-items:flex-end}
.conversation-message.customer{align-self:flex-start}
.conversation-message.assistant,.conversation-message.human{align-self:flex-end;flex-direction:row-reverse}
/* 2026-10-28 團隊 二追：avatar 18→24、bubble padding 3/8→6/12 向 Gmail 看齊 */
.conversation-message .conversation-avatar{width:24px;height:24px;flex:0 0 24px;border-radius:50%;object-fit:cover;background:var(--hover-tint);display:inline-flex;align-items:center;justify-content:center;color:var(--brand);font-weight:var(--fw-med);font-size:11px}
.conversation-bubble{border:1px solid var(--line);border-radius:12px;padding:6px 12px;background:var(--panel-2);min-width:0;line-height:1.45}
/* 2026-10-28 團隊 #11/#20：對話紀錄跟轉人工頁用同一套 bubble 樣式。
   顧客靠左灰、智能客服靠右淺藍、人工客服靠右深藍白字——與
   .handoff-transcript .msg-user / .msg-bot / .msg-agent 完全對齊。 */
.conversation-message.customer .conversation-bubble{border-top-left-radius:4px;background:var(--panel-3)}
.conversation-message.assistant .conversation-bubble{background:var(--st-info-bg);border-color:rgba(37,99,235,.25);border-top-right-radius:4px}
.conversation-message.human .conversation-bubble{background:var(--c-blue-600);color:var(--panel);border-color:var(--c-blue-600);border-top-right-radius:4px}
.conversation-message.human .conversation-bubble .conversation-meta,
.conversation-message.human .conversation-bubble .conversation-meta time{color:rgba(255,255,255,.85)}
.conversation-message.human .conversation-bubble .conversation-content,
.conversation-message.human .conversation-bubble .muted{color:rgba(255,255,255,.92)}
/* 2026-10-28 團隊 #12：對話紀錄頁的轉人工發起 marker — 一條色帶同時標 id 和時間 */
.conversation-handoff-marker{align-self:stretch;display:flex;align-items:center;justify-content:center;gap:8px;
  margin:8px 0;padding:4px 10px;border-radius:6px;font-size:var(--fs-xs);font-weight:600;
  color:var(--on-brand);background:linear-gradient(90deg,transparent,var(--brand) 15%,var(--brand) 85%,transparent);
  letter-spacing:.04em}
.conversation-handoff-marker time{color:rgba(255,255,255,.85);font-variant-numeric:tabular-nums;font-weight:500}
.conversation-handoff-marker .pill{background:rgba(255,255,255,.22);color:#fff;font-size:var(--fs-2xs)}
/* 2026-10-28 團隊 ③+追修：時間戳 10px 看不見→加大到 11px；gap/margin 再擠。 */
.conversation-message .conversation-meta{display:flex;align-items:center;gap:3px;font-size:11px;color:var(--muted);margin-bottom:1px}
.conversation-message .conversation-meta time{font-variant-numeric:tabular-nums;color:var(--ink-2);font-weight:500}
.conversation-message .conversation-content{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.3}
.conversation-actions{display:flex;align-items:center;justify-content:space-between;gap:var(--s3);flex-wrap:wrap;margin:0 0 var(--s2)}
.conversation-composer{display:flex;align-items:flex-end;gap:8px;flex-wrap:wrap;margin:0;padding:8px 10px;border:0;background:var(--panel);box-shadow:0 -4px 14px rgba(15,23,42,.06)}
.conversation-composer .composer-input{flex:1;min-width:160px;margin:0}
.conversation-composer textarea{min-height:42px;max-height:96px;resize:vertical;width:100%;line-height:1.35;border-radius:18px;padding:10px 13px}
.conversation-composer button[type=submit]{width:42px;height:42px;min-height:42px;flex:0 0 42px;padding:0;border-radius:50%;font-size:18px}
.conversation-owner-warning{flex-basis:100%;margin:0;padding:4px 8px;border-radius:8px;background:var(--st-wait-bg);color:var(--st-wait-ink);font-size:var(--fs-xs)}
/* 2026-11-04 團隊：對話詳情加入工單的快捷回覆／回覆節奏／引用／結案。
   tools 列佔滿整行放 textarea 上方，不擾動既有 sticky composer 佈局。 */
.conversation-composer .conversation-tools{flex-basis:100%;display:flex;align-items:center;flex-wrap:wrap;gap:6px;margin:0 0 4px}
.conversation-composer .conversation-tools details{margin:0;font-size:var(--fs-2xs)}
.conversation-composer .conversation-tools details>summary{display:inline-block;padding:2px 8px;border-radius:999px;background:var(--panel-2);cursor:pointer;color:var(--ink-2);list-style:none}
.conversation-composer .conversation-tools details>summary::-webkit-details-marker{display:none}
.conversation-composer .conversation-tools .wb-quote-text{margin:4px 0 0;padding:4px 8px;border-left:3px solid var(--brand);background:var(--panel-2);font-size:var(--fs-2xs);color:var(--ink-2)}
.conversation-composer .quick-reply{min-height:24px;padding:2px 8px;font-size:var(--fs-2xs);line-height:1.2}
.conversation-composer .handoff-resolve-fold{flex-basis:100%;margin:4px 0 0;font-size:var(--fs-2xs)}
.conversation-composer .handoff-resolve-fold>summary{display:inline-block;padding:2px 8px;border-radius:999px;background:var(--panel-2);cursor:pointer;color:var(--ink-2);list-style:none}
.conversation-composer .handoff-resolve-fold>summary::-webkit-details-marker{display:none}
.conversation-composer .handoff-resolve-fold form{display:flex;align-items:center;gap:6px;margin-top:4px}
.visually-hidden{position:absolute!important;width:1px!important;height:1px!important;padding:0!important;margin:-1px!important;overflow:hidden!important;clip:rect(0,0,0,0)!important;white-space:nowrap!important;border:0!important}
.conversation-status{display:inline-flex;align-items:center;gap:6px;font-size:var(--fs-sm)}
.conversation-status::before{content:"";width:8px;height:8px;border-radius:50%;background:var(--st-idle)}
.conversation-status.live::before{background:var(--st-ok)}
@media(max-width:720px){
  .conversation-message{max-width:94%}
  .conversation-shell{height:calc(100dvh - 170px);min-height:320px}
  .conversation-detail-card{padding:6px 8px}
  .conversation-compact-head{gap:5px}
  .conversation-list-card>table{min-width:680px}
}
.ticket-head{display:flex;justify-content:space-between;gap:var(--s3);align-items:center;margin-bottom:var(--s2)}
/* 2026-10-17 團隊 第四輪：ticket-meta 壓窄、字小。 */
.ticket-meta{display:flex;gap:4px;flex-wrap:wrap;margin:4px 0;font-size:var(--fs-xs)}
.ticket-tools{display:flex;gap:var(--s2);flex-wrap:wrap;margin:var(--s1) 0}
.quick-reply{background:var(--panel-2);color:var(--ink);border:1px solid var(--c-slate-300);
             padding:var(--s2) var(--s3);border-radius:var(--r-pill);min-height:36px}
.quick-reply:hover{background:var(--hover-tint)}
.reply-guidance{background:var(--panel-2);border:1px dashed var(--c-slate-300);
                border-radius:var(--r-md);padding:var(--s3);margin:var(--s2) 0}
.channel{font-size:var(--fs-xs);color:var(--muted);text-transform:uppercase}
.pill{display:inline-block;padding:2px var(--s2);border-radius:var(--r-pill);font-size:var(--fs-xs);
      background:var(--st-info-bg);color:var(--st-info-ink)}
.warn{background:var(--st-danger-bg);color:var(--st-danger-ink)}
.ok{background:var(--st-ok-bg);color:var(--st-ok-ink)}
.wait{background:var(--st-wait-bg);color:var(--st-wait-ink)}
.idle{background:var(--st-idle-bg);color:var(--st-idle-ink)}
/* 導覽列燈號。放在導覽列而不是工作台裡，是因為客服大部分時間停在別的頁面，
   這是唯一「不管人在哪一頁都看得到有人在等」的位置。
   用數字不用圓點：等 1 個和等 44 個的處理順序完全不同，圓點會把這個差別抹平。 */
.nav-badge{display:none;margin-left:var(--s1);padding:0 6px;min-width:18px;
  border-radius:var(--r-pill);font-size:var(--fs-2xs);font-weight:var(--fw-med);
  /* 底色刻意比 --st-wait 深一階：白字配 #d97706 只有 3.17:1，達不到 AA 的 4.5。
     全站最需要被看見的元件，不能是全站最看不清的那個。#b45309 是 5.02:1。 */
  line-height:18px;text-align:center;background:#b45309;color:var(--on-brand);
  /* 與導覽列同色的描邊：徽章疊在深色列上時，邊界才不會糊成一團。 */
  box-shadow:0 0 0 1.5px var(--topbar)}
.nav-badge.on{display:inline-block}
/* 等太久用危險色。把「顧客等了好幾天沒人接」歸類成故障是誠實的——
   那確實是流程失效，不是正常等待。 */
.nav-badge.late{background:var(--st-danger)}
/* 做「呼吸」不做「閃爍」：1.25 秒一循環等於每秒 0.8 次，只有 WCAG 2.3.1
   每秒三閃上限的四分之一。要的是餘光會被勾到，不是盯著會不舒服。 */
@keyframes csbot-breathe{0%,100%{opacity:1}50%{opacity:.42}}
/* 2026-10-28 團隊 五追：有工單時頂部紅底呼吸警示 banner，一登入就直接看到。
   粘在頁首頂部、紅底白字、呼吸提示（不過度閃爍、WCAG 2.3.1 下）。 */
.pending-banner{display:flex;align-items:center;justify-content:space-between;gap:12px;
  margin:0 0 8px;padding:10px 16px;border-radius:8px;
  background:linear-gradient(90deg,var(--st-danger),#ef4444);color:#fff;
  font-size:var(--fs-md);font-weight:600;text-decoration:none;box-shadow:var(--sh-1);
  animation:csbot-breathe 1.6s var(--ease) infinite}
.pending-banner:hover{filter:brightness(1.08);text-decoration:none}
.pending-banner b{font-size:1.3em;margin:0 2px}
.pending-banner-cta{font-size:var(--fs-sm);font-weight:500;opacity:.9;white-space:nowrap}
/* 只有「還沒被看到的新工單」會呼吸。看過之後動畫停、數字留著——
   若一路動到工單被處理掉為止，客服很快就會學會無視它，燈號就報廢了。 */
.nav-badge.new{animation:csbot-breathe 1.25s var(--ease) infinite}
/* 等越久節奏越沉而不是越急：急促的節奏會催出焦慮，但催不出處理速度。 */
.nav-badge.new.late{animation-duration:2s}
/* 靜音鈕做成沒有底色的圖示鈕，不搶燈號視線；hover 用淺灰底深字——
   舊的「白底疊白字」是深色頂列的殘留，在白頂列上等於隱形。 */
#alert-sound-toggle{background:transparent;color:var(--topbar-ink);padding:var(--s1) var(--s2);
  font-size:var(--fs-md);line-height:1;min-width:44px;min-height:44px;border-radius:var(--r-sm)}
#alert-sound-toggle:hover{background:var(--panel-3);color:var(--ink)}
/* 2026-10-28 團隊 二追：/admin 要更顯眼縮，再壓一輪：h1 到 1rem、scope min 20px。 */
.wb-title h1{margin:0;color:var(--ink);font-size:1rem;line-height:1.2;font-weight:600}
.wb-scope{display:inline-flex;align-items:center;min-height:20px;margin-top:2px;padding:0 6px;
  border-radius:var(--r-pill);background:var(--st-info-bg);color:var(--st-info-ink);font-size:var(--fs-xs);
  font-weight:var(--fw-med)}
.wb-context{margin:3px 0 0;color:var(--ink-2);font-size:var(--fs-xs);line-height:1.3}
.wb-toolbar .actions a.pill{min-height:44px;display:inline-flex;align-items:center;justify-content:center;gap:5px;padding:0 var(--s2)}
/* ③ 狀態籤各帶數字：縮小 padding、數字用等寬字；選中時數字跟著反白。 */
.wb-toolbar .actions a.pill .n{font-weight:700;font-variant-numeric:tabular-nums;font-size:var(--fs-xs);
  color:var(--ink-2)}
.wb-toolbar .actions a.pill.sel .n{color:inherit}
/* 「目前在這一頁」是操作狀態，不是工單狀態——用品牌色，不佔用五個狀態色，
   否則綠色會同時代表「已完成」和「你在這裡」，掃視就失效了。 */
.pill.sel{background:var(--brand);color:var(--on-brand);font-weight:var(--fw-med)}
/* 顧客來源徽章（2026-09-03）：清單掃過去就知道這位是從哪裡來的。
   LINE 綠取品牌識別、網站用我們的青；都配深字淺底，AA 對比。 */
.pill.ch-line{background:var(--ch-line-bg);color:var(--ch-line-ink)}
.pill.ch-web{background:var(--hover-tint);color:var(--c-teal-700)}
.pill.ch-other{background:var(--panel-3);color:var(--ink-2)}
.cust-cell{display:flex;align-items:center;gap:var(--s2)}
.avatar{width:28px;height:28px;border-radius:50%;object-fit:cover;flex:none}
.avatar-fallback{display:inline-flex;align-items:center;justify-content:center;
  background:var(--hover-tint);color:var(--brand);font-weight:var(--fw-med);
  font-size:var(--fs-sm)}
.cust-cell .cust-name{font-weight:var(--fw-med)}
.cust-cell small{display:block;color:var(--muted)}
.oa-label{display:block;color:var(--muted);font-size:var(--fs-2xs);margin-top:2px}
.cust-contact{display:block;color:var(--ink-2);font-size:var(--fs-2xs)}
/* 試問頁的小節標：結果區裡的分段不是頁面級標題，18px 的 h2 會把
   一次試問撐成三個螢幕。 */
.sub{display:block;margin:var(--s3) 0 var(--s1);font-size:var(--fs-sm);
  font-weight:var(--fw-med);color:var(--ink-2)}
.meta-chips{display:flex;gap:var(--s2);flex-wrap:wrap;margin-top:var(--s2)}
.meta-chips .pill{font-size:var(--fs-2xs)}
/* 空狀態的緊湊變體：結構與指路照舊（V4 憲章），體積縮成一行半——
   試問結果區的「沒來源／沒下一步」是行內註記，不是整頁空白。 */
.empty.slim{padding:var(--s2) var(--s3);margin:var(--s1) 0}
.empty.slim b{font-size:var(--fs-sm)}
.empty.slim span{font-size:var(--fs-xs)}
.event-log{margin:var(--s2) 0;padding-left:var(--s4);font-size:var(--fs-sm);color:var(--ink-2)}
.event-log li{margin-bottom:2px;padding:3px 8px;border-radius:6px;border-left:3px solid transparent}
/* 2026-10-28 團隊 ③④：時間戳 tabular + 事件類型用左邊色條分，一眼看出「轉人工發起」。
   created（轉人工發起）＝綠；escalate（催促）＝橙；reassign（轉派）＝紫；
   reply_failed＝紅警示；其他 claim/reply/note/resolve 走中性灰條。 */
.event-log li .event-time{font-variant-numeric:tabular-nums;color:var(--muted);font-size:var(--fs-xs);margin-right:6px}
.event-log li[data-kind="created"]{background:color-mix(in srgb,var(--st-ok) 10%,transparent);border-left-color:var(--st-ok)}
.event-log li[data-kind="escalate"]{background:color-mix(in srgb,var(--st-wait) 12%,transparent);border-left-color:var(--st-wait)}
.event-log li[data-kind="reassign"]{background:color-mix(in srgb,var(--c-blue-600) 10%,transparent);border-left-color:var(--c-blue-600)}
.event-log li[data-kind="reply_failed"]{background:var(--st-danger-bg);border-left-color:var(--st-danger)}
.event-log li[data-kind="claim"],.event-log li[data-kind="reply"],.event-log li[data-kind="note"],.event-log li[data-kind="resolve"]{border-left-color:var(--line-2)}
/* 2026-10-17 團隊 第四輪：ticket-summary 壓矮、不佔太多空間。 */
.ticket-summary{margin:4px 0;padding:4px var(--s2);font-size:var(--fs-sm);
  background:var(--panel-2);border-left:3px solid var(--brand);
  border-radius:var(--r-sm);font-size:var(--fs-sm);white-space:pre-wrap}
.muted{color:var(--muted);font-size:var(--fs-sm)}
/* 空狀態：只說「沒有資料」等於把「所以呢」丟給使用者自己想。
   這個元件強制第二行寫出「這代表什麼、下一步可以做什麼」。 */
.empty{text-align:center;padding:var(--s6) var(--s4);color:var(--muted)}
.empty b{display:block;color:var(--ink-2);font-size:var(--fs-md);margin-bottom:var(--s2);font-weight:var(--fw-med)}
.empty span{display:block;font-size:var(--fs-sm);line-height:var(--lh)}
/* 提示條：長句要用整條，不要塞進膠囊——膠囊是給兩三個字的標籤用的。 */
.notice{display:block;border-radius:var(--r-md);padding:var(--s3) var(--s4);margin:var(--s3) 0;
        font-size:var(--fs-sm);line-height:var(--lh);border:1px solid transparent}
.notice.info{background:var(--st-info-bg);color:var(--st-info-ink);border-color:var(--st-info)}
.notice.wait{background:var(--st-wait-bg);color:var(--st-wait-ink);border-color:var(--st-wait)}
.notice.warn{background:var(--st-danger-bg);color:var(--st-danger-ink);border-color:var(--st-danger)}
.notice.ok{background:var(--st-ok-bg);color:var(--st-ok-ink);border-color:var(--st-ok)}
/* `.notice{display:block}` 的權重跟瀏覽器預設的 `[hidden]{display:none}` 一樣，
   而作者樣式永遠贏過瀏覽器樣式——所以 JS 寫 `hint.hidden = true` 那一行從來沒有生效過，
   兩塊「設定沒做好」的提示是**每次開頁都在**的，即使設定早就做好了。
   2026-09-02 手機實測：這兩塊在工作台佔 204px，是把工單推下去的第二大原因。
   提示要能消失，這條就得補回來。 */
.notice[hidden]{display:none}
pre{white-space:pre-wrap;background:var(--panel-2);padding:var(--s3);border-radius:var(--r-sm);
    font-size:var(--fs-xs);max-height:220px;overflow:auto;margin:0;border:1px solid var(--line-2)}
/* 工作台的兩欄什麼時候該收成一欄，跟導覽什麼時候該收起來，是兩件事。
   原本兩者綁在 720px，於是 721–1100px 這一段（直立平板、半螢幕視窗）留在兩欄，
   但寬度根本不夠：2026-09-02 在 768×1024 實測，工單欄只剩 173px，
   第一張工單被推到 4,075px——比手機還糟，因為手機至少已經收成一欄了。
   說明欄不會因為螢幕變窄就變得比較不重要，它只是本來就不該跟工單搶寬度。
   所以堆疊的斷點提到 1100px，導覽收合與表格橫捲留在 720px。 */
/* 1101–1400 這一帶（橫放平板、窄桌機視窗）維持兩欄，但側欄不能再吃滿
   380px 上限：2026-09-03 在 1110×900 實測，服務姿態欄佔 380px、
   工作主欄只剩 435px——說明欄比工單欄還寬，主從顛倒。
   這一帶把側欄縮到 260–300px，主欄在 1110px 實測拿回到 547px。 */
@media(max-width:1400px){
  .workbench-hero{grid-template-columns:minmax(0,1fr) minmax(260px,300px)}
  .support-grid{grid-template-columns:1fr minmax(220px,260px)}
}
@media(max-width:1100px){
  .support-grid,.workbench-hero,.overview-grid{grid-template-columns:1fr}
  .alertband{grid-template-columns:1fr}
  /* 收成一欄之後 sticky 會把側欄釘在畫面中間擋住工單——只在兩欄時才釘。 */
  .support-grid>aside,.workbench-hero>aside{position:static;max-height:none}
  /* 收成一欄之後要重排，不然順序會變成「先讀兩頁說明才看到工單」。
     2026-09-02 實測第一張顧客卡片的位置：375×812 是 1,286px、768×1024 是 4,075px，
     而桌機早就只有 666px。順序的原則：會改變你下一個動作的先出現，回顧用的往後排。
       1 這是哪一頁      wb-title
       2 現在有幾件、接手前提  wb-signal（看完就知道要不要先切在線）
       3 顧客卡片        wb-list ← 這才是今天要做的事
       4 四個數字        wb-kpi（回顧用的，不是待辦）
       5 通知音設定      wb-setup（設定好一次就不用再看）
       6 兩張說明卡      wb-posture / wb-guide（看一次就會了）
     兩層 display:contents 把三層容器拆掉，讓這六塊變成 .workbench 的直接子項；
     沒有這一步，跨容器（卡片裡的 KPI vs 另一個網格裡的工單）就排不了序。
     display:contents 會連同 .card 的底色與內距一起消失，所以下面替 wb-title
     重新補上卡片外觀；wb-kpi／wb-signal／wb-setup 裡的元件本來就各自有底色，
     不需要再包一層框。 */
  .workbench{display:flex;flex-direction:column;gap:var(--s3)}
  .workbench-hero,.support-grid,.wb-brief{display:contents}
  /* 窄螢幕沒有並排的空間：讓 .wb-split 也化掉，.wb-list 才能回到 .workbench 的直接子項、
     繼續吃下面的 order:3（.wb-detail 在窄螢幕是 display:none，不參與排序）。 */
  .wb-split{display:contents}
  .wb-title{order:1;background:var(--panel);border:1px solid var(--line);
    border-radius:var(--r-lg);padding:var(--s4);box-shadow:var(--sh-1)}
  .wb-title h2{margin-top:0}
  .wb-signal{order:2}
  .wb-list{order:3}
  .wb-kpi{order:4}
  .wb-setup{order:5}
  .wb-posture{order:6}
  .wb-guide{order:7}
  /* 疊起來之後每一塊自己有 margin，會跟 flex 的 gap 疊加成雙倍空白。 */
  .wb-signal>:first-child,.wb-setup>:first-child{margin-top:0}
  .wb-kpi .stats{margin-bottom:0}
  body.workbench-page .wb-settings>summary,body.workbench-page .wb-help>summary{width:44px!important;height:44px!important}
  body.workbench-page .wb-icon-menu>summary,body.workbench-page .wb-icon-link{width:44px!important;height:44px!important}
  body.workbench-page .wb-source-options .srcbtn{min-height:44px;display:inline-flex;align-items:center}
  body.workbench-page .wb-commandbar{display:flex;flex-wrap:wrap;align-items:center;gap:4px;padding:var(--s2);background:var(--panel);border:1px solid var(--line);border-radius:var(--r-lg)}
  body.workbench-page .wb-commandbar>.wb-topbar,body.workbench-page .wb-commandbar>.wb-toolbar{display:contents}
  body.workbench-page .wb-commandbar .wb-kpi{order:1;flex:1 1 100%}
  body.workbench-page .wb-commandbar .wb-settings,body.workbench-page .wb-commandbar .wb-help,body.workbench-page .wb-commandbar .wb-icon-menu,body.workbench-page .wb-commandbar .wb-icon-link{order:2}}
@media(max-width:720px){header{padding:var(--s3) var(--s4)}main{padding:0 var(--s3)}
  .card{padding:var(--s4);overflow-x:auto}th,td{min-width:110px}
  .stats{grid-template-columns:1fr 1fr}
  .nav-groups{gap:var(--s3)}
  /* 手機上把選單收起來。2026-09-01 實測（375×812）：導覽列 274px，佔掉三分之一螢幕，
     第一張顧客卡片被推到 1,595px——要捲快兩個螢幕才看得到今天要做的事。
     預設在 HTML 是展開的，所以沒有 JavaScript 也只是「選單一直開著」，不會壞掉。 */
  .nav-toggle{display:inline-block}
  /* 手機沒有並排的空間，側邊欄改成整條收在「功能選單」後面。 */
  .shell{grid-template-columns:1fr}
  .sidebar{position:static;max-height:none;height:auto}
  .sidebar[data-collapsed="1"]{display:none}}
/* 工作台上排精簡（2026-09-11 團隊：「紅色區域的畫面佔太大了，這是工作後台，要求精簡效率。」）
   原本上排約 430px 高：標題＋說明句、四張大數字卡、一整條提示框、一顆大按鈕＋說明、
   右欄一大段「服務姿態」——工單清單被擠到螢幕下半部。
   改成一條橫列：標題｜四個小計數｜提示（一行）｜通知鈕；服務姿態收進可展開的說明。
   只在 ≥1101px 生效：1100 以下是「疊成一欄＋display:contents 重排」那一套（見上方），
   這裡的 flex 若在那個寬度生效，會把手機版的排序整個打亂。 */
@media(min-width:1101px){
  /* 2026-09-12 團隊：「上半部緊襯一點，參考對話紀錄」——那一頁是標題、一句說明、一列篩選就進表格。
     這裡原本疊四列（標題計數／黃色提示／紅框前提／通知鈕）；改成提示與前提並排一列、通知鈕縮成一行，
     行距與內距都減半，工單清單往上提一個提示框的高度。 */
  .workbench-hero{margin-bottom:var(--s2)}
  .wb-brief{display:flex;flex-wrap:wrap;align-items:center;gap:4px var(--s3);
    padding:var(--s2) var(--s4)}
  .wb-brief .wb-title h2{margin:0;font-size:var(--fs-lg)}
  .wb-brief .stats{display:flex;flex-wrap:wrap;gap:var(--s2);margin:0}
  .wb-brief .stat{display:flex;align-items:baseline;gap:6px;padding:2px 10px;border-radius:var(--r-pill)}
  .wb-brief .stat b{display:inline;font-size:var(--fs-lg)}
  .wb-brief .stat span{font-size:var(--fs-xs)}
  .wb-brief .wb-signal{flex:1 1 100%;min-width:0;display:flex;flex-wrap:wrap;gap:var(--s2);align-items:stretch}
  .wb-brief .workbench-alert{flex:1 1 300px;margin:0;padding:4px 12px;font-size:var(--fs-sm)}
  /* 通知鈕排到第一列右側（標題 126px＋四個計數 402px＋按鈕 ≈ 700px，一列放得下）；
     提示與前提那一列自己佔滿第二列。DOM 順序不動（手機版靠 DOM 順序＋order 重排）。 */
  .wb-brief .wb-setup{display:flex;flex-wrap:wrap;align-items:center;gap:var(--s2);order:1;margin-left:auto}
  .wb-brief .wb-signal{order:2}
  .wb-brief .wb-setup p{margin:0;display:flex;align-items:center;gap:6px;white-space:nowrap}
  .wb-brief .notice{flex:1 1 300px;margin:0;padding:4px 12px;font-size:var(--fs-sm)}
  .wb-brief .notice .notice-hint{display:inline;margin:0 0 0 6px;font-size:var(--fs-xs)}
  .wb-brief #enable-voice{padding:6px 12px;font-size:var(--fs-sm)}
  .wb-brief #voice-state{font-size:var(--fs-xs)}
  .wb-posture{padding:var(--s2) var(--s3);font-size:var(--fs-sm)}
  .wb-posture h2{font-size:var(--fs-sm);margin:0 0 4px;color:var(--muted)}
  .wb-posture p{margin:4px 0}
  .wb-posture-help summary{cursor:pointer;color:var(--muted);margin-top:4px}
  /* 2026-09-21 UI 收口：右側狀態／處理順序卡再縮短垂直佔位，保留閱讀與操作空間。 */
  .workbench-hero>aside.wb-posture,.support-grid>aside.wb-guide{padding:var(--s2) var(--s3)}
  .wb-posture h2,.wb-guide h2{margin-top:0;margin-bottom:var(--s2)}
  .wb-posture .empty.slim{padding:var(--s2) var(--s3);margin:var(--s2) 0}
  .wb-guide ol{margin:var(--s2) 0;padding-left:var(--s4)}
  .wb-guide li{margin-bottom:2px}
}
/* 全後台共用的「說明收合」（2026-09-11 團隊：「這些說明都可以塞到下拉選單或是彈出視窗」）。
   用原生 <details>：不靠 JavaScript、鍵盤可操作、螢幕閱讀器認得。
   規則：會改變下一個動作的（錯誤、警告、要做的事）不收；教學與背景說明一律收。 */
.help-fold>summary{cursor:pointer;list-style:none;color:var(--ink-2)}
.help-fold>summary::-webkit-details-marker{display:none}
.help-fold>summary::before{content:"▸ ";color:var(--muted)}
.help-fold[open]>summary::before{content:"▾ "}
.help-fold[open]>summary{margin-bottom:var(--s3)}
.help-fold:not([open]){padding-top:var(--s3);padding-bottom:var(--s3)}
.compact-actions{display:flex;flex-wrap:wrap;align-items:center;gap:var(--s2);padding:var(--s2) var(--s4)}
.compact-actions .muted{font-size:var(--fs-sm)}
/* 回答修訂的表單（2026-09-11 團隊：「這一頁佔的也有點大」）：三個短欄位並排，
   窄畫面自動掉成一欄。流程說明收合，想看再展開。 */
.kb-row{display:grid;grid-template-columns:minmax(160px,1fr) minmax(130px,170px) minmax(0,2.2fr);gap:var(--s3)}
@media(max-width:900px){.kb-row{grid-template-columns:1fr}}
.kb-propose h2{margin-bottom:4px}
.kb-propose>p.muted{margin:0 0 var(--s2)}
.kb-help{margin:0 0 var(--s3)}
.kb-help summary{cursor:pointer;color:var(--muted);font-size:var(--fs-sm)}
.kb-help p{margin:6px 0;font-size:var(--fs-sm)}
/* 全站密度（2026-09-12 團隊：「每一頁都緊湊些」）。
   集中在這一段覆寫，不改上面各條的原值——上面那些規則各有測試盯著字面，而且它們記錄的是
   每一次「為什麼是這個數」的理由。這一段是最後生效的一層：以後要調鬆緊只改這裡。
   原則：卡片內距 16→12/16、卡距 16→12、表格列 8→6、段落 15→8、標題底距 12→8、
   主區邊距 16→12、頂列 12/24→8/16；字級不動（密度來自空白，不是把字縮小）。 */
body{line-height:1.5}
main{margin:var(--s3) auto;padding:0 var(--s3)}
header{padding:var(--s2) var(--s4)}
.card{padding:var(--s3) var(--s4);margin-bottom:var(--s3)}
h2{margin-bottom:var(--s2)}
.card p{margin:var(--s2) 0}
th,td{padding:6px var(--s3)}
label{margin-bottom:var(--s2)}
.stats{gap:var(--s2);margin-bottom:var(--s3)}
.stat{padding:var(--s2) var(--s3)}
.stat b{font-size:26px}
.hero-head{margin-bottom:var(--s3)}
.hero-head h1{margin:0 0 var(--s1);font-size:22px}
.notice{padding:var(--s2) var(--s3);margin:var(--s2) 0}
.empty{padding:var(--s5) var(--s4)}
.pager{margin:var(--s3) 0 var(--s1);padding-top:var(--s2)}
.grid,.overview-grid,.support-grid,.workbench-hero{gap:var(--s3)}
.ticket{padding:var(--s2) var(--s3)}
.filters{margin:var(--s2) 0}
.help-fold[open]>summary{margin-bottom:var(--s2)}
.help-fold:not([open]){padding-top:var(--s2);padding-bottom:var(--s2)}
/* 桌機的工單列 44→40px：44 是手指的下限，滑鼠不需要；手機版（≤1100）維持 44。 */
@media(min-width:1101px){.mail-item>summary{min-height:40px;padding:6px var(--s3)}}
/* 這條原本只擋 transition。後來導覽列燈號加了 @keyframes 呼吸動畫，
   只擋 transition 等於讓「我不要動態效果」的使用者照樣被閃——
   對前庭功能敏感或光敏性癲癇的人，那不是美感問題是身體反應。
   animation 一起擋掉，訊息強度改用外框補回來，資訊不會因此消失。 */
@media(prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}
  .nav-badge.new{outline:2px solid var(--on-brand);outline-offset:1px}}
/* 雙欄主從只在寬螢幕＋有 JS 時成立。沒有 .wb-js（JS 掛掉）或 ≤1100px 時，
   這一段全部不生效，.wb-detail 維持 display:none、.wb-list 獨佔整欄＝原生 details 行內展開。 */
@media(min-width:1101px){
  .wb-split.wb-js{display:grid;grid-template-columns:minmax(0,1.25fr) minmax(0,1fr);
    gap:var(--s3);align-items:start}
  .wb-split.wb-js>.wb-list{min-width:0}
  .wb-split.wb-js .wb-detail{display:flex;flex-direction:column;position:sticky;top:72px;
    max-height:calc(100vh - 88px);overflow:auto;background:var(--panel);
    border:1px solid var(--line);border-radius:var(--r-lg);box-shadow:var(--sh-1)}
  .wb-split.wb-js .wb-detail-bar{display:flex;align-items:center;gap:var(--s2);
    padding:var(--s2) var(--s3);border-bottom:1px solid var(--line);
    background:var(--panel-2);position:sticky;top:0;z-index:1}
  .wb-split.wb-js .wb-collapse-btn{display:inline-block}
  .wb-split.wb-js .wb-current{display:none;min-width:0;flex:1;overflow:hidden;
    text-overflow:ellipsis;white-space:nowrap;color:var(--ink-2);font-size:var(--fs-sm);
    font-variant-numeric:tabular-nums}
  .wb-split.wb-js .wb-detail-body{padding:var(--s3) var(--s4)}
  .wb-split.wb-js .wb-detail .ticket{border:0;box-shadow:none;margin:0;padding:0}
  .wb-split.wb-js .mail-item.mail-selected>summary{background:var(--panel-2);
    box-shadow:inset 3px 0 0 var(--brand)}
  /* 收起清單：左欄讓位，右欄獨佔，頂端一行顯示當前工單（時間　顧客　狀態）。 */
  .wb-split.wb-js.wb-collapsed{grid-template-columns:minmax(0,1fr)}
  .wb-split.wb-js.wb-collapsed>.wb-list{display:none}
  .wb-split.wb-js.wb-collapsed .wb-current{display:block}
}
/* === /admin/handoffs 工作台「再改版」（2026-10-06 核准樣板）===
   標題縮一行、在線同事併進頁籤列、處理順序改成 ? 彈出、來源計數籤、右欄對話為主。
   舊的 .workbench-hero／.support-grid／.wb-brief／.wb-posture／.wb-guide 版型規則刻意保留
   （本頁不再使用，但其他斷點／回歸仍引用那些字面），這裡只新增本次要用到的類別。 */
.workbench{display:flex;flex-direction:column;gap:var(--s3)}
/* ① 一行標題列 */
.wb-topbar{display:flex;flex-wrap:wrap;align-items:center;gap:6px var(--s3);padding:var(--s2) var(--s4)}
.wb-topbar h1{margin:0;font-size:var(--fs-lg);line-height:var(--lh-tight);white-space:nowrap}
.wb-topbar .wb-scope{margin:0}
.wb-topbar .wb-kpi{display:flex;min-width:0}
.wb-topbar .stats{display:flex;flex-wrap:wrap;gap:4px var(--s3);margin:0}
.wb-topbar .stat{display:flex;align-items:baseline;gap:5px;padding:0;border:0;background:none;margin:0}
.wb-topbar .stat b{display:inline;font-size:var(--fs-lg)}
.wb-topbar .stat span{font-size:var(--fs-xs);color:var(--muted)}
.wb-topbar-spacer{flex:1 1 auto}
/* ② ⚙設定：圓形按鈕＋原生 details 彈出（無 JS 也能開），把「啟用提醒音」鈕收進來。 */
.wb-settings{position:relative}
.wb-settings>summary{list-style:none;cursor:pointer;width:30px;height:30px;border-radius:999px;
  border:1px solid var(--line);background:var(--panel);color:var(--ink-2);font-size:15px;
  display:inline-flex;align-items:center;justify-content:center}
.wb-settings>summary::-webkit-details-marker{display:none}
.wb-settings>summary::marker{content:""}
.wb-settings>summary:hover,.wb-settings[open]>summary{background:var(--hover-tint)}
.wb-settings-pop{position:absolute;right:0;top:36px;z-index:30;width:min(300px,92vw);
  background:var(--panel);border:1px solid var(--line);border-radius:var(--r-lg);box-shadow:var(--sh-2);
  padding:var(--s3) var(--s4);font-size:var(--fs-sm);line-height:var(--lh)}
.wb-settings-pop .notice{margin:0 0 var(--s2)}
.wb-settings-pop #enable-voice{margin-top:var(--s1)}
/* ③ ?：圓形按鈕＋原生 details 彈出（無 JS 也能開，不是死元素）*/
.wb-help{position:relative}
.wb-help>summary{list-style:none;cursor:pointer;width:30px;height:30px;border-radius:999px;
  border:1px solid var(--line);background:var(--panel);color:var(--brand);font-weight:700;font-size:15px;
  display:inline-flex;align-items:center;justify-content:center}
.wb-help>summary::-webkit-details-marker{display:none}
.wb-help>summary::marker{content:""}
.wb-help>summary:hover,.wb-help[open]>summary{background:var(--hover-tint)}
.wb-help-pop{position:absolute;right:0;top:36px;z-index:30;width:min(340px,92vw);
  background:var(--panel);border:1px solid var(--line);border-radius:var(--r-lg);box-shadow:var(--sh-2);
  padding:var(--s3) var(--s4);font-size:var(--fs-sm);line-height:var(--lh)}
.wb-help-pop h3{margin:var(--s2) 0 var(--s1);font-size:var(--fs-sm)}
.wb-help-pop h3:first-child{margin-top:0}
.wb-help-pop ol{margin:0 0 var(--s2);padding-left:18px}
.wb-help-pop li,.wb-help-pop p{margin:3px 0}
/* ① 可關閉浮窗 toast（右上角固定定位）。純 CSS checkbox hack：點「×」label 勾選隱藏的
   checkbox，`:checked ~ .wb-toast` 收掉整顆——無 JS 也能關、不卡死、不永久遮擋。
   接手前提 #claim-precondition（上線前提）併進這顆 toast，保留其 id/hidden 與既有 JS 切換。 */
.wb-toast-close{position:absolute;width:1px;height:1px;opacity:0;pointer-events:none;overflow:hidden}
.wb-toast{position:fixed;right:18px;top:72px;z-index:40;width:min(320px,92vw);
  background:var(--panel);border:1px solid var(--st-wait);border-left:4px solid var(--st-wait);
  border-radius:var(--r-lg);box-shadow:var(--sh-2);padding:var(--s3) 34px var(--s3) var(--s4);
  font-size:var(--fs-sm);line-height:var(--lh);color:var(--ink-2)}
.wb-toast .wb-toast-x{position:absolute;right:6px;top:6px;min-width:28px;min-height:28px;
  display:inline-flex;align-items:center;justify-content:center;border:0;background:none;cursor:pointer;
  color:var(--muted);font-size:18px;line-height:1;border-radius:8px;text-decoration:none}
.wb-toast .wb-toast-x:hover{background:var(--hover-tint);color:var(--ink)}
.wb-toast .notice{margin:var(--s2) 0 0}
.wb-toast-note{margin:0}
.wb-toast-close:checked ~ .wb-toast{display:none}
/* 收掉的 notice 帶：只剩一行即時提醒，不再佔整條。 */
.wb-signal{margin:0}.wb-signal .workbench-alert{margin:0}
/* 圖示功能列：文字只留四個基本數據，所有功能仍有 title／aria-label 與可點開的完整名稱。 */
.wb-icon-menu{position:relative;margin:0}
.wb-icon-menu>summary,.wb-icon-link{list-style:none;width:30px;height:30px;border:1px solid var(--line);
  border-radius:999px;background:var(--panel);color:var(--brand);display:inline-flex;align-items:center;
  justify-content:center;padding:0;cursor:pointer;text-decoration:none}
.wb-icon-menu>summary::-webkit-details-marker{display:none}
.wb-icon-menu>summary::marker{content:""}
.wb-icon-menu>summary:hover,.wb-icon-menu[open]>summary,.wb-icon-link:hover{background:var(--hover-tint)}
.wb-icon-menu svg,.wb-icon-link svg,.wb-settings svg,.wb-help svg{width:16px;height:16px;display:block;fill:none;
  stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.wb-icon-pop{position:absolute;top:36px;right:0;z-index:55;min-width:220px;max-width:min(420px,92vw);
  background:var(--panel);border:1px solid var(--line);border-radius:var(--r-lg);box-shadow:var(--sh-2);
  padding:var(--s2);font-size:var(--fs-sm)}
.wb-status-menu .wb-icon-pop{left:0;right:auto}
.wb-icon-pop .actions{display:flex;gap:4px;flex-wrap:wrap}
.wb-source-options{display:flex;gap:var(--s2);align-items:center;flex-wrap:wrap}
.wb-roster-options .wb-roster{margin:0;display:flex;flex-wrap:wrap}
.wb-icon-link.wb-advanced-search{margin-left:0;font-size:0}
body.workbench-page .wb-commandbar .wb-title{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
body.workbench-page .wb-commandbar .wb-scope{display:none}
body.workbench-page .wb-signal{flex:0 0 auto;overflow:hidden}
body.workbench-page .workbench-alert:empty{display:none}
body.workbench-page .wb-signal:has(>.workbench-alert:empty){display:none}
body.workbench-page .workbench-alert:not(:empty){width:30px;height:30px;padding:0;font-size:0;display:flex;align-items:center;justify-content:center;border-radius:999px}
body.workbench-page .workbench-alert:not(:empty)::before{content:"!";font-size:var(--fs-sm);font-weight:700}
/* handoff compact topbar */
@media(min-width:1101px){
body.workbench-page{overflow:hidden}
body.workbench-page .shell{height:100vh;height:100dvh;min-height:0}
body.workbench-page .shell-main{height:100%;min-height:0;overflow:hidden}
body.workbench-page header{height:44px;min-height:44px;padding:0 var(--s4);gap:var(--s2);flex-wrap:nowrap;top:0}
body.workbench-page header label{white-space:nowrap}
body.workbench-page header label:nth-of-type(2){margin-left:auto!important}
body.workbench-page header select{height:34px;min-height:34px;padding-top:0;padding-bottom:0}
body.workbench-page main.admin-page{flex:1;min-height:0;margin:0 auto;padding:0 var(--s3) var(--s2);display:flex;flex-direction:column;overflow:hidden}
body.workbench-page .workbench{flex:1;min-height:0;gap:var(--s2)}
body.workbench-page .wb-commandbar{position:relative;top:auto;z-index:35;min-height:44px;display:flex;flex-wrap:nowrap;align-items:center;gap:4px var(--s2);padding:4px var(--s3);background:rgba(255,255,255,.96);border:1px solid var(--line);border-radius:0 0 var(--r-lg) var(--r-lg);box-shadow:var(--sh-1)}
body.workbench-page .wb-commandbar>.wb-topbar,body.workbench-page .wb-commandbar>.wb-toolbar{display:contents}
body.workbench-page .wb-commandbar .wb-topbar-spacer{display:none}
body.workbench-page .wb-commandbar .stats{flex-wrap:nowrap}
body.workbench-page .wb-commandbar .pill,body.workbench-page .wb-commandbar .srcbtn{min-height:30px;padding-top:3px;padding-bottom:3px;white-space:nowrap}
/* 2026-10-28 團隊 矯正：原本把全部子元素壓 10px，連按鈕與列表都變不可讀；
   團隊 連三輪說「字還是小」，根因就在這條。改用 var(--fs-sm) (16px)：
   保留壓縮意圖、不犧牲最小可讀字級；排版密度仍由 padding/line-height 控制。 */
body.workbench-page header,body.workbench-page header *,body.workbench-page .wb-commandbar *,body.workbench-page .wb-split.wb-js *{font-size:var(--fs-sm)}
body.workbench-page .wb-commandbar .wb-title h1{font-size:var(--fs-md)}
body.workbench-page .mail-list{--mail-cols:8px 150px minmax(0,1fr) 72px 54px}
body.workbench-page .mail-head,body.workbench-page .mail-item>summary{gap:2px var(--s2);padding:1px var(--s2)}
body.workbench-page .mail-item>summary{min-height:22px;padding:1px var(--s2)}
body.workbench-page .mail-time small{display:inline;margin-left:4px}
body.workbench-page .mail-avatar{flex-basis:14px;width:14px;height:14px}
body.workbench-page .mail-name-main{flex-direction:row;align-items:center;gap:5px;min-width:0;overflow:hidden;white-space:nowrap}
body.workbench-page .mail-name-top{flex:0 1 auto;min-width:0}
body.workbench-page .mail-kind{flex:1 1 auto;display:block;min-width:0}
body.workbench-page .mail-source small,body.workbench-page .mail-kind small{display:inline;margin-left:2px}
body.workbench-page .mail-act-btn{min-height:20px;padding:0 6px}
body.workbench-page .pager{margin:2px 0 0;padding-top:2px;gap:4px}
body.workbench-page .wb-list>.muted{line-height:1.2;margin:2px 0}
body.workbench-page .wb-detail-bar{min-height:26px;padding:2px var(--s2)}
body.workbench-page .wb-detail-body{padding:4px var(--s2)}
body.workbench-page .ticket-meta,body.workbench-page .ticket-panes{margin-top:2px}
body.workbench-page .ticket-log{margin:2px 0}
body.workbench-page .ticket-log>summary{padding:2px 0}
body.workbench-page .wb-split.wb-js{flex:1;min-height:0;overflow:hidden;align-items:stretch}
body.workbench-page .wb-split.wb-js>.wb-list{min-height:0;overflow:auto}
body.workbench-page .wb-split.wb-js .wb-detail{position:relative;top:auto;max-height:none;min-height:0;overflow:auto}
}
@media(min-width:1101px) and (max-width:1400px){
body.workbench-page .wb-commandbar{font-size:var(--fs-xs)}
body.workbench-page .wb-commandbar .wb-title h1{font-size:var(--fs-md)}
body.workbench-page .wb-commandbar .stats{gap:2px var(--s2)}
}
/* ② 狀態頁籤列＋在線同事（同一列、靠右）。沿用既有 .wb-toolbar 外框。 */
.wb-roster{margin-left:auto;display:flex;flex-wrap:wrap;align-items:center;gap:6px var(--s2);
  font-size:var(--fs-sm);color:var(--ink-2)}
.wb-roster .wb-who{display:inline-flex;align-items:center;gap:5px}
.wb-roster .wb-who .dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--st-ok)}
.wb-roster .wb-who .dot.busy{background:var(--st-wait)}
.wb-roster .wb-who small{color:var(--muted)}
/* ② 在線同事空狀態：縮進頁籤列右側一行短灰字，不佔高（仍用共用 .empty 元件，不退回裸 muted）。 */
.wb-roster .wb-roster-empty{display:inline-flex;align-items:baseline;gap:3px;margin:0;padding:0;
  border:0;background:none;color:var(--muted);font-size:var(--fs-xs)}
.wb-roster .wb-roster-empty small{color:var(--muted);font-size:var(--fs-2xs)}
/* ⑦ 來源計數籤：純連結、免 JS，點了＝伺服器端 ?channel= 篩選 */
/* 2026-10-17 團隊 折 ⑥：檢視下拉收進 details、省頁面垂直空間。 */
.wb-view-fold{margin:0 0 var(--s2)}
.wb-view-fold>summary{cursor:pointer;color:var(--muted);
  font-size:var(--fs-sm);list-style:none;padding:4px 0;user-select:none}
.wb-view-fold>summary::-webkit-details-marker{display:none}
.wb-view-fold>summary::before{content:'▸ '}
.wb-view-fold[open]>summary::before{content:'▾ '}
/* 2026-10-28 團隊 ①：右欄頁首擠一行、把詳細資訊／切換檢視壓成圖標。
   原字串「詳細資訊」「切換檢視」保留在 DOM 給測試與螢幕閱讀器，視覺上用 ::before
   圖標＋把文字 visually-hidden。 */
.wb-headbar{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin:4px 0 6px}
.wb-headbar .ticket-meta{margin:0;flex:1 1 auto;min-width:0}
.wb-headbar .ticket-more,.wb-headbar .wb-view-fold{margin:0;flex:0 0 auto}
.wb-headbar .ticket-more>summary,.wb-headbar .wb-view-fold>summary{
  padding:3px 7px;border:1px solid var(--line);border-radius:999px;
  background:var(--panel-2);line-height:1;font-size:0;
  display:inline-flex;align-items:center;justify-content:center;min-width:26px;min-height:26px}
.wb-headbar .ticket-more>summary::before,
.wb-headbar .wb-view-fold>summary::before{font-size:14px;line-height:1;color:var(--ink-2);content:''}
.wb-headbar .ticket-more>summary::before{content:'ⓘ'}
.wb-headbar .wb-view-fold>summary::before{content:'⇄'}
.wb-headbar .ticket-more[open]>summary::before,
.wb-headbar .wb-view-fold[open]>summary::before{color:var(--brand)}
/* 展開內容讓它換行、填滿整列、不被 flex 擠。 */
.wb-headbar .ticket-more[open],.wb-headbar .wb-view-fold[open]{flex-basis:100%}
.wb-headbar .ticket-more>summary:hover,.wb-headbar .wb-view-fold>summary:hover{background:var(--hover-tint)}
.wb-headbar .ticket-more>summary:focus-visible,
.wb-headbar .wb-view-fold>summary:focus-visible{outline:2px solid var(--brand);outline-offset:1px}
/* 2026-10-17 團隊 第三輪：來源快選放進 toolbar、跟狀態 chip 同列。 */
.wb-sources-inline{display:inline-flex;flex-wrap:wrap;align-items:center;gap:var(--s2);
  padding-left:var(--s2);margin-left:var(--s2);border-left:1px solid var(--line)}
.wb-sources-inline>.muted{font-size:var(--fs-xs)}
/* 2026-10-17 團隊 第三輪：搜尋工單整列砍、留一顆小連結到 /admin/customers。
   form 以 CSS 視覺隱藏（HTML 保留以兼容既有 URL 契約與測試）。 */
.wb-advanced-search{margin-left:auto;font-size:var(--fs-xs)}
.wb-filters-hidden{display:none !important}
.wb-sources{display:flex;flex-wrap:wrap;align-items:center;gap:var(--s2);margin:0 0 var(--s2)}
.wb-sources>.muted{font-size:var(--fs-xs)}
.wb-sources .srcbtn{display:inline-flex;align-items:center;gap:6px;padding:4px 11px;border-radius:var(--r-pill);
  border:1px solid var(--line);background:var(--panel);color:var(--ink-2);font-size:var(--fs-sm);text-decoration:none}
.wb-sources .srcbtn .n{font-weight:700;color:var(--ink);font-variant-numeric:tabular-nums}
.wb-sources .srcbtn:hover{background:var(--hover-tint)}
.wb-sources .srcbtn.sel{border-color:var(--brand);background:var(--hover-tint);color:var(--brand-hover)}
.wb-sources .srcbtn.sel .n{color:inherit}
/* ⑤ 名稱·需求欄：兩行緊湊（名字＋來源小字／問題分類）。覆寫 .mail-col 的 nowrap。 */
.mail-name{white-space:normal;overflow:visible;align-items:center}
.mail-name-main{min-width:0;display:flex;flex-direction:column;gap:0;line-height:1.25}
.mail-name-top{display:flex;align-items:baseline;gap:6px;min-width:0}
.mail-name-top .mail-name-text{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mail-name .mail-source{font-size:var(--fs-2xs);color:var(--muted);white-space:nowrap;flex:0 0 auto}
.mail-name .mail-source small{color:var(--muted)}
.mail-name .mail-kind{display:block;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
  font-size:var(--fs-xs);color:var(--ink-2)}
.mail-name .mail-kind small{color:var(--muted);margin-left:5px}
.mail-owner .mail-urging{margin-left:6px}
/* ⑤ 寬螢幕右欄：完整對話為主（逐字稿／處理紀錄在上、全寬），直接回覆框收到底部。
   2026-10-07 微調把順序改過來——原本操作在頂、對話在下，現在對話為主、回覆在底。 */
.wb-split.wb-js .wb-detail .ticket-pane-left{order:1}
.wb-split.wb-js .wb-detail .ticket-pane-right{order:2}
.wb-split.wb-js .wb-detail .actions{flex-wrap:wrap}
/* ⑥ 右欄對話檢視：工單數＋「檢視」下拉（完整對話／僅工單訊息／處理歷程）＋處理歷程清單。
   純前端切換（換顯示／貼字），不動伺服器吐出的內容、不新增端點。檢視列整條只在「有 JS
   ＋雙欄（.wb-split.wb-js）」時顯示——無 JS／窄螢幕時整條隱藏，不留按不動的死控；
   那時完整對話（.ticket-log）server 端預設可見，處理歷程 .wb-hist 維持 hidden。 */
.wb-view-bar{display:none;align-items:center;gap:var(--s2);flex-wrap:wrap;margin:0 0 var(--s2)}
.wb-split.wb-js .wb-view-bar{display:flex}
.wb-tcount{display:inline-flex;align-items:center;gap:4px;padding:3px 10px;border-radius:var(--r-pill);
  border:1px solid var(--line);background:var(--panel-2);color:var(--brand-hover);font-size:var(--fs-xs);
  cursor:pointer;font-variant-numeric:tabular-nums}
.wb-tcount:hover{background:var(--hover-tint)}
.wb-view-pick{display:inline-flex;align-items:center;gap:6px;margin:0}
.wb-view-pick .muted{font-size:var(--fs-xs)}
.wb-view{padding:3px 8px;border:1px solid var(--line);border-radius:8px;background:var(--panel);
  color:var(--ink);font:inherit;font-size:var(--fs-xs)}
.wb-hist{margin:var(--s2) 0 0;border:1px solid var(--line);border-radius:var(--r-md);overflow:hidden}
.wb-hist-head{margin:0;padding:6px var(--s3);background:var(--panel-2);color:var(--muted);font-size:var(--fs-xs)}
.wb-histrow{display:grid;grid-template-columns:minmax(118px,auto) 1fr auto;gap:var(--s2);
  padding:7px var(--s3);border-top:1px solid var(--line);font-size:var(--fs-sm);color:var(--ink);
  text-decoration:none;align-items:center}
.wb-histrow:hover{background:var(--hover-tint)}
.wb-histrow .wb-hist-k{color:var(--muted);font-size:var(--fs-xs);white-space:nowrap}
.wb-histrow .wb-hist-g{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.wb-histrow .wb-hist-s{color:var(--brand-hover);font-size:var(--fs-xs);white-space:nowrap}
.wb-histrow.wb-hist-cur{background:var(--panel-2);font-weight:var(--fw-med)}
/* ⑥ 引用原始問題：原生 details。無 JS 時展開即見原問題文字（不是死元素）；有 JS 時點了
   直接把原問題填進回覆框（preventDefault 省掉多餘展開）。不新增端點、不改 /reply。 */
.wb-quote-src{margin:0 0 var(--s2)}
.wb-quote-src>summary{list-style:none;cursor:pointer;display:inline-flex;align-items:center;gap:4px;
  padding:4px 10px;border:1px solid var(--brand);border-radius:8px;background:var(--hover-tint);
  color:var(--brand-hover);font-size:var(--fs-sm)}
.wb-quote-src>summary::-webkit-details-marker{display:none}
.wb-quote-src>summary::marker{content:""}
.wb-quote-text{margin:var(--s2) 0 0;padding:var(--s2) var(--s3);border-left:3px solid var(--brand);
  background:var(--panel-3);border-radius:8px;color:var(--ink-2);font-size:var(--fs-sm);white-space:pre-wrap}
/* 2026-10-29 團隊 十五追：人工客服 bubble 不顯示 who/timestamp/路徑延遲
   客服 panel 要像顧客 LINE 看到的那樣乾淨，只有訊息內容。 */
.conversation-message.human .conversation-meta,
.conversation-message.human .conversation-bubble>.muted{display:none}
/* 2026-10-29 團隊 十七追（大掃除 8 項）：
   B1 /admin h2+說明壓單行 / B2 handoffs 浮框改 pill / B3 /admin/me padding 10
   C4 split pane 下「到完整對話頁」冗餘隱藏 / D1 側邊欄中文橫排保護 / D2 handoffs 分頁 sticky */
body.admin-overview-page h1,body.admin-overview-page h2{margin:4px 0;font-size:var(--fs-md);line-height:1.3}
body.admin-overview-page .page-intro,body.admin-overview-page .admin-intro{color:var(--muted);font-size:var(--fs-xs);margin:2px 0 8px}
.wb-toast-note{position:static!important;max-width:none;padding:4px 10px;background:var(--panel-2);
  border:1px solid var(--line);border-radius:var(--r-pill);font-size:var(--fs-xs);
  display:inline-flex;align-items:center;margin:4px 8px}
body.me-page .card,body.me-page .me-split .card{padding:10px}
.gm-conv-split.gm-focus .conversation-link,
.gm-conv-split.gm-focus .js-open-conv.pill{display:none}
.wb-split.wb-js .ticket-meta .pill.sel.js-open-conv{display:none}
.sidebar nav a,.sidebar .brand b,.sidebar .brand span,.sidebar .nav-group>span{
  word-break:keep-all;overflow-wrap:normal}
body.workbench-page .wb-split.wb-js .wb-list>p.conversation-pager,
body.workbench-page .wb-split.wb-js .wb-list>.pager{position:sticky;bottom:0;flex:0 0 auto;
  margin:4px -8px -8px;padding:8px 12px;background:var(--panel);
  border-top:1px solid var(--line);text-align:center;z-index:2}
/* 2026-11-02 團隊：中欄分頁 pager 要一直看得見——card 設 max-height 強制內 scroll、
   pager sticky 相對 card 底、ID (slug) 隱藏讓每筆更簡略。 */
.gm-conv-split.gm-focus .conversation-list-card{max-height:calc(100vh - 120px)}
.gm-conv-split.gm-focus .conversation-list-table .muted,
.gm-conv-split.gm-focus .conversation-list-table [class*=slug]{display:none}
/* 2026-10-29 團隊 十六追：handoffs 的 wb-split 統一視覺跟 conversations 一樣（4:6 + resize） */
@media(min-width:1101px){
  body.workbench-page .wb-split.wb-js{display:flex!important;gap:12px;align-items:stretch}
  body.workbench-page .wb-split.wb-js>.wb-list{flex:0 0 40%!important;resize:horizontal;overflow:auto;
    min-width:260px;max-width:60%}
  body.workbench-page .wb-split.wb-js>.wb-detail{flex:1 1 60%!important;min-width:0}
  /* 列表單行壓縮：mail-item 壓到 40-44px，像 Gmail 收件匣 */
  body.workbench-page .wb-split.wb-js .mail-item>summary{min-height:36px;padding:4px 8px;
    gap:4px var(--s2);line-height:1.3}
  body.workbench-page .wb-split.wb-js .mail-list{--mail-cols:8px 120px minmax(0,1fr) 60px}
  body.workbench-page .wb-split.wb-js .mail-avatar{width:16px;height:16px;flex-basis:16px}
  body.workbench-page .wb-split.wb-js .mail-item>summary small{display:none}
}
/* 2026-10-30 團隊 十八追 D3：KPI 從 <div> 改 <a>，保留視覺樣式、加 hover 提示 */
a.stat{text-decoration:none;color:inherit;cursor:pointer;transition:background var(--dur) var(--ease)}
a.stat:hover{background:var(--hover-tint)}
a.stat:hover b{color:var(--brand)}
/* 2026-10-29 團隊 十四追：取消字體滑桿 CSS；保留桌面 header 單行壓縮
   「功能選單」按鈕改成 ☰ icon（字放在 aria-label）、滑桿功能全移除 */
.nav-toggle{font-size:18px;line-height:1;padding:4px 10px;min-height:36px}
@media(min-width:1101px){
  header{flex-wrap:nowrap!important}
  header .topbar-pick .muted{display:none}
  header .topbar-pick{gap:4px}
  header #whoami{max-width:150px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:inline-block;vertical-align:middle}
}
/* 2026-10-29 團隊 十四追：中欄留言預覽從 block（最底下）→ inline（跟顧客名同行、第 3 位置） */
.gm-conv-split.gm-focus .conversation-list-table .conversation-last-msg{display:inline;
  margin-left:8px;color:var(--muted);font-size:var(--fs-2xs);line-height:1.2;white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis}
/* 2026-10-29 團隊 十四追：中欄底部分頁連結要可見——sticky 貼在 card 底 */
.gm-conv-split.gm-focus .conversation-list-card{display:flex;flex-direction:column}
.gm-conv-split.gm-focus .conversation-list-card>table{flex:1 1 auto;min-height:0}
.gm-conv-split.gm-focus .conversation-list-card>p.conversation-pager{position:sticky;bottom:0;flex:0 0 auto;
  margin:4px -8px -8px;padding:8px 12px;background:var(--panel);
  border-top:1px solid var(--line);text-align:center;z-index:2}
/* 2026-10-29 團隊 十二追+十三追：split pane 整組優化：
   (1) 中:右 固定 4:6 預設、可拖拉調寬（flex + resize）
   (2) 清單兩行（顧客名+最後訊息預覽，像 Gmail 收件匣）
   (3) 底部工具可見（panel flex column + composer sticky）
   (4) 頁首收合（h2 單行、說明段落隱藏）
   (5) 拿掉彈出按鈕（團隊 2026-10-29：×／彈出 擇一，留×） */
.gm-conv-split.gm-focus{display:flex!important;gap:12px}
.gm-conv-split.gm-focus .conversation-list-card{flex:0 0 40%;resize:horizontal;overflow:auto;
  min-width:260px;max-width:60%}
.gm-conv-split.gm-focus .gm-conv-panel{flex:1 1 60%;min-width:0}
.gm-conv-split.gm-focus .conversation-list-table td{padding:4px 8px;line-height:1.3;
  vertical-align:middle}
.gm-conv-split.gm-focus .conversation-list-table th{padding:4px 8px;font-size:var(--fs-2xs)}
.gm-conv-split.gm-focus .conversation-list-table img,
.gm-conv-split.gm-focus .conversation-list-table .list-avatar{width:18px!important;height:18px!important}
.gm-conv-split.gm-focus .conversation-list-table .list-sub,
.gm-conv-split.gm-focus .conversation-list-table small{display:none}
.gm-conv-split.gm-focus .conversation-list-table td,
.gm-conv-split.gm-focus .conversation-list-table td *{white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;max-width:100%}
/* 2026-10-29 團隊 十四追：留言預覽改 inline（規則上移到 line 1413，這裡拿掉舊 block 定義） */
.gm-conv-panel{display:flex;flex-direction:column}
.gm-conv-panel>*{flex-shrink:0}
.gm-conv-panel .conversation-shell{flex:1 1 auto;min-height:0;max-height:none;height:auto;
  display:flex;flex-direction:column}
.gm-conv-panel .conversation-thread{flex:1 1 auto;min-height:0;max-height:none}
.gm-conv-panel .conversation-composer{position:sticky;bottom:0;background:var(--panel);z-index:5}
.gm-conv-split.gm-focus .conversation-list-card>h2{font-size:var(--fs-sm);margin:0 0 4px;line-height:1.3}
.gm-conv-split.gm-focus .conversation-list-card>h2 .conversation-status{display:none}
.gm-conv-split.gm-focus .conversation-list-card>p.muted,
.gm-conv-split.gm-focus .conversation-list-card>p.pill{display:none}
.gm-conv-split.gm-focus .conversation-list-card{padding:8px 10px}
/* 拿掉彈出按鈕——× 關閉與彈出獨立視窗重複；留 × 即可 */
.gm-popout{display:none!important}
"""

_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _valid_slug(value: str) -> bool:
    return bool(_SLUG.fullmatch(value.strip()))


def _normalize_origins(raw: str) -> list[str]:
    """只接受明確的 http(s) origin，移除 path 與結尾斜線。"""
    result: list[str] = []
    for value in raw.split(","):
        value = value.strip()
        if not value:
            continue
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            continue
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in result:
            result.append(origin)
    return result


def _embed_snippet(slug: str) -> str:
    """產生客戶要貼的那一行。

    網址取自 settings.public_base_url——沒設就用 localhost 並在畫面上標明，
    因為貼著 127.0.0.1 的嵌入碼在客戶網站上一定失效，
    寧可讓人一眼看出「這還沒設定」，也不要給一段看起來像對的錯東西。
    """
    base = settings.public_base_url or "http://127.0.0.1:8000"
    return f'<script src="{base}/embed.js?tenant={slug}" async></script>'


def _authed(token: str | None) -> bool:
    """沒設 ADMIN_TOKEN 就一律拒絕——空密碼不是「不用密碼」。"""
    if not settings.admin_token:
        return False
    return actor_from_token(token) is not None


def actor_from_token(token: str | None) -> admin_auth.Actor | None:
    if token and settings.admin_token and secrets.compare_digest(token, settings.admin_token):
        return admin_auth.Actor(None, EMERGENCY_ADMIN, "緊急管理員", "admin", frozenset(), True)
    return admin_auth.session_actor(token)


def is_emergency_admin(actor: admin_auth.Actor | None) -> bool:
    """這個 actor 是不是由 ADMIN_TOKEN 直接產生的緊急管理員。

    緊急管理員是為了「還沒有任何帳號」或「所有帳號都進不去」時能救援而存在。
    它的權杖永不過期、無法從介面撤銷，稽核紀錄的 user_id 也是 NULL——
    所以它只該用來救援，不該當日常帳號用。
    """
    return bool(actor and actor.user_id is None and actor.username == EMERGENCY_ADMIN)


def _allowed(actor: admin_auth.Actor, tenant_id: int) -> bool:
    return actor.role == "admin" or tenant_id in actor.tenant_ids


def _cache_health(total: int, valid: int) -> tuple[str, str]:
    """Return a plain-language, presentation-only cache state."""
    if total == 0:
        return "尚未建立", "pill"
    if valid == 0:
        return "全部過期", "pill warn"
    if valid < total:
        return "部分可用", "pill"
    return "運作正常", "pill ok"


def _mask_identifier(value: str) -> str:
    """Keep an identifier useful for support without exposing the full value."""
    value = value.strip()
    if len(value) <= 8:
        return "••••"
    return f"{value[:4]}…{value[-4:]}"


def _handoff_bubbles(text: str) -> str:
    """2026-10-17 團隊 全 A 第五輪 + 2026-10-28 團隊 #7/#13：
    - 砍每則氣泡上的「🤖 智能客服」label（移到 CSS 不再 render）
    - 角色切換時插入 section header「以下由 X 為您服務」
    - 第一次進入 bot/agent 區段時各出現一次
    - 2026-10-28 團隊 #13：認 ===HANDOFF_START=== marker、render 工單發起點色帶
    - 2026-10-28 團隊 #7：擴充 agent prefix 認 `客服Xxx：`（名字可帶）
    保留 msg-sys 給解析不到的 fallback。"""
    import re as _re
    out = []
    last_role: str | None = None
    for raw in (text or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        # 工單發起點 marker（server 在 create_handoff / reply_handoff 時插入）
        if line.strip() == "===HANDOFF_START===":
            out.append("<div class='msg-handoff-marker'>── 轉人工發起 ──</div>")
            last_role = None
            continue
        # 2026-10-28 團隊 #8：行首 [HH:MM] 時間戳，拉出來給 bubble 右下角顯示。
        ts_html = ""
        ts_m = _re.match(r"^\[(\d{1,2}:\d{2})\]\s+(.*)", line)
        if ts_m:
            ts_html = f"<time class='msg-time'>{html.escape(ts_m.group(1))}</time>"
            line = ts_m.group(2)
        # 2026-10-28 團隊 #15 debug：原 fallback="sys" 讓無 prefix 行全部置中，
        # 團隊 看不到「左右開」。transcript 多數內容是機器人訊息（建單前）或
        # 系統 marker（【系統】xxx）。改預設為 bot（靠右藍底），系統類別仍可
        # 由 `【系統】` prefix 保留 sys。
        role = "bot"
        body = line
        # 先認帶名字的 `客服Xxx：`（agent）、再認無名的 `客服：`、客服機器人優先 bot。
        # 順序重要：客服機器人／智能客服／機器人 都在客服前面避免被誤判。
        if line.startswith("【系統】"):
            role = "sys"
            body = line[len("【系統】"):]
        elif line.startswith(("客服機器人：", "智能客服：", "機器人：")):
            for p in ("客服機器人：", "智能客服：", "機器人："):
                if line.startswith(p):
                    role = "bot"
                    body = line[len(p):]
                    break
        elif line.startswith("客服"):
            colon = line.find("：")
            if colon > 0 and colon <= 12:  # 「客服團隊：」最長容忍 10 字 agent name
                role = "agent"
                body = line[colon + 1:]
        elif line.startswith(("客戶：", "顧客：")):
            role = "user"
            body = line[len("客戶：") if line.startswith("客戶：") else len("顧客："):]
        elif line.startswith("小幫手："):
            role = "bot"
            body = line[len("小幫手："):]
        # 角色切換到 bot 或 agent 時插入「以下由 X 為您服務」section header。
        # user 不插（顧客自己打的、不用提示）。sys 也不插。
        if role in ("bot", "agent") and role != last_role:
            label = "智能客服" if role == "bot" else "人工客服"
            out.append(f"<div class='msg-section-header'>以下由{label}為您服務</div>")
            last_role = role
        elif role == "user":
            last_role = "user"
        out.append(f"<div class='msg msg-{role}'>{html.escape(body)}{ts_html}</div>")
    return "".join(out) or "<div class='msg msg-sys muted'>（沒有對話內容）</div>"


def _tw_time(value) -> str:
    return value.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")


def _private_page(title: str, body: str, *, page_class: str = "") -> HTMLResponse:
    response = _page(title, body, page_class=page_class)
    response.headers["Cache-Control"] = "no-store, private"
    return response


def _safe_public_source(source: str) -> str | None:
    parsed = urlsplit(source)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        return None
    host = parsed.hostname.lower()
    if host == "localhost" or host.endswith(".local"):
        return None
    try:
        if ipaddress.ip_address(host).is_private:
            return None
    except ValueError:
        pass
    netloc = host + (f":{parsed.port}" if parsed.port else "")
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


async def _finish_preview_safely(pool, request_id, **values) -> None:
    try:
        await admin_preview.finish(pool, request_id, **values)
    except Exception:
        logger.exception("後台試問狀態寫入失敗 request_id=%s", request_id)


def _forbidden() -> Response:
    """各頁 helper 閘門的拒絕。沒有參數——上百個呼叫處一個都不用改。

    2026-09-11（Codex 異質討論）：中介層擋的總管理者頁已經會說明「你是誰」，
    但這裡擋的頁（匯入知識、自動學習、稽核、各品牌資料…）只回一行 JSON。
    現在瀏覽器開頁時給一頁說明、程式呼叫時仍給 JSON（code 不變，多一段 detail）。

    **措辭刻意籠統**：這裡只知道「被擋了」，不知道是角色不夠還是品牌不對——
    有些 helper 故意把「不存在」與「不是你的品牌」合併成同一個回應，
    說成「需要 admin」是錯的，說出「那筆資料屬於別的品牌」則是洩漏。
    """
    actor = CURRENT_ACTOR.get()
    req = CURRENT_REQUEST.get()
    if actor is not None:
        logger.warning("ROLE_FORBIDDEN user=%s role=%s path=%s",
                       actor.username, actor.role, getattr(req, "path", "?"))
    if actor is not None and req is not None and req.method == "GET" and wants_html(req.accept):
        return HTMLResponse(forbidden_html(
            actor, title="你目前的權限不能使用這個功能",
            reason="這個功能需要對應的角色，以及目標品牌的授權。"
                   "如果你認為應該有權限，請把上面顯示的帳號告訴總管理者。"),
            status_code=403)
    body = {"code": "ROLE_FORBIDDEN"}
    if actor is not None:
        body["detail"] = (f"目前身分 {actor.display_name or actor.username}"
                          f"（{actor.username}，{actor.role}）；此操作需要對應的角色與品牌授權")
    return JSONResponse(body, status_code=403)


def _admin_base_url(request: Request) -> str:
    base = settings.public_base_url.rstrip("/") if settings.public_base_url else str(request.base_url).rstrip("/")
    return base + "/admin"


def _line_webhook_url(request: Request) -> str:
    """品牌客戶要貼進 LINE Developers 的 webhook 網址。

    路徑必須跟 line_channel 的 @router.post("/webhook/line") 一致；
    沒設 PUBLIC_BASE_URL 時退回本次請求的 base_url，此時顯示的可能是內網位址，
    line-check 會另外提醒。
    """
    base = settings.public_base_url.rstrip("/") if settings.public_base_url else str(request.base_url).rstrip("/")
    return base + "/webhook/line"


def _line_status_lights(line: dict) -> str:
    """三格接線狀態燈。只回報「有沒有設定」，永遠不吐憑證值。"""
    checks = (
        ("Bot User ID", bool(line.get("destination"))),
        ("Channel secret", bool(line.get("channel_secret"))),
        ("Access token", bool(line.get("channel_token"))),
    )
    return "".join(
        f"<span class='pill {'ok' if ok else 'warn'}'>{label}：{'已設定' if ok else '尚未設定'}</span>"
        for label, ok in checks
    )


_RETURN_TO_OK = re.compile(r"^/admin(?:[/?#]|$)")


def _safe_return_to(value: str | None, default: str = "/admin/handoffs") -> str:
    """表單送完之後要回哪一頁。

    2026-09-09：工單的六個 POST（接手／回覆／結案／轉派／注記／重摘要）
    全都寫死 `RedirectResponse("/admin/handoffs")`。**同一組表單也長在
    「工單查詢」上**——從那裡按下接手，人會被丟到工作台，剛剛打的搜尋字、
    選的時間範圍、篩的狀態全部消失，要重打一次才回得到原地。

    所以改成讓表單自己說要回哪裡。因為那個值來自請求，**它是開放轉址的入口**：
    只收 `/admin` 開頭的站內路徑，其餘一律回預設值。
    擋掉的形狀：`//evil.com`（瀏覽器當成協議相對網址）、`https://…`、
    `/admin@evil.com`（`@` 沒有被 `[/?#]` 放行）、反斜線、換行。
    """
    if not value:
        return default
    candidate = value.strip()
    if any(c in candidate for c in "\\\r\n\t") or candidate.startswith("//"):
        return default
    if not _RETURN_TO_OK.match(candidate):
        return default
    return candidate


def _reply_sent_return(value: str | None, default: str = "/admin/handoffs") -> str:
    """成功後才由伺服器加上已送出旗標；不信任表單自行宣稱成功。"""
    safe = _safe_return_to(value, default)
    parts = urlsplit(safe)
    query = [(key, val) for key, val in parse_qsl(parts.query, keep_blank_values=True)
             if key != "reply"]
    query.append(("reply", "sent"))
    return urlunsplit(("", "", parts.path, urlencode(query), parts.fragment))


def no_brand_empty_state(actor, reason: str) -> str:
    """「這一頁逐品牌列出，而一個品牌都沒有」時該說的話。

    `reason` 是各頁自己的一句話，說明「為什麼沒有品牌就等於沒有東西看」——
    貼標規則、匯入知識、快取監控三頁的理由各不相同，共用文案會把它們磨成
    一句誰都看不懂的通則。共用的只有**標題與出路**，那兩件事才是會分岔的。

    2026-09-09 異質審查（F2）：同一種「把『沒有品牌』說成『你沒被授權』」的錯，
    全站還有 9 處。這裡先接上兩個最該修的：
      - `admin_tag_rules.py` 是**活頁**（全角色看得到，不在 HIDDEN_HREFS）
      - `admin_knowledge_import.py` 是 **admin 專屬頁**，所以那句「請管理員為你
        授權」對它的每一個讀者都是錯的——看到那句話的人自己就是管理員。
    """
    if actor is not None and actor.role == "admin":
        return ("<div class='empty'><b>目前沒有啟用中的品牌</b>"
                f"<span>{reason}這不是故障。<br>"
                "到 <a href='/admin/tenants'>品牌管理</a> 建立品牌，"
                "或把停用中的品牌重新啟用。</span></div>")
    return ("<div class='empty'><b>你的帳號還沒有被授權任何品牌</b>"
            f"<span>{reason}這不是故障。<br>"
            "請管理員在「帳號與稽核」為你授權——"
            "那一頁只有管理員開得了，所以這裡不放連結。</span></div>")


def _no_brand_rows_empty_state(actor, colspan: int) -> str:
    """「逐品牌列出」的頁面在沒有列的時候要說什麼。

    2026-09-09（唯讀分析代理抓到）：快取監控與使用量原本都印同一句
    「您目前沒有被授權的品牌／請管理員為您加上品牌授權」。
    **那句話對 admin 是錯的**——admin 的 `tenant_ids` 是 None、查詢是
    `WHERE t.is_active`，所以空白代表「一個啟用中的品牌都沒有」，
    而不是「沒被授權」。叫一個管理員去請管理員幫他授權，是循環指路。

    抽成一支共用：兩頁原本各寫一份一模一樣的文字，
    **兩份各自維護的文案一定會分岔，而分岔的那天沒有人會發現**。

    非 admin 那一支刻意不放連結：帳號與稽核只有 admin 開得了，
    放一個他點不動的連結比不放更糟（見 `/admin/tenants` 的同款處理）。

    兩支各自寫完整的空狀態 div（class 為 empty）區塊，而不是共用一個外殼再插內文：
    （這裡刻意不寫出那段 HTML 字面值：掃描器用正則讀原始碼，註解裡的字面值會被當成一個空狀態。）
    掃描空狀態的檢查（`tests/test_admin_humane_states.py`）讀的是原始碼，
    只看得到 `{inner}` 這四個字，於是「這個空狀態有沒有標題」永遠答不出來。
    重複的只有一層 div，值得。
    """
    block = no_brand_empty_state(actor, "這一頁逐品牌列出，沒有品牌就沒有東西可看。")
    return f"<tr><td colspan='{colspan}'>{block}</td></tr>"


# 這一次請求是誰在看。由 main.py 的 admin_audit_trail 在呼叫 handler 之前放進來。
#
# 2026-09-10：團隊 用 uttec.agent1（supervisor）登入、以為自己是總管理者，
# 點「品牌管理」撞到 ROLE_FORBIDDEN，回報成權限 bug。畫面上**沒有任何地方寫著你是誰**，
# 也**沒有登出按鈕**（只有總覽頁最底下藏一個），於是「換個帳號」這條路根本看不到。
# `_page()` 有 93 個呼叫處、沒有一個傳 actor——所以不改簽名，改由中介層放進這裡。
# 沒放（例如測試直接呼叫 _page）時是 None：頁首不顯示身分，側欄維持原本的 admin 視角。
CURRENT_ACTOR: ContextVar = ContextVar("csbot_admin_current_actor", default=None)
# 這一次請求的 method／Accept／path，同樣由中介層放進來、在 finally 清掉。
# `_forbidden()` 有上百個呼叫處、全都沒有參數——靠它才能在不改呼叫處的前提下，
# 分辨「瀏覽器開頁」（給一頁人話）與「程式呼叫」（給 JSON）。
CURRENT_REQUEST: ContextVar = ContextVar("csbot_admin_current_request", default=None)


class RequestInfo(NamedTuple):
    method: str
    accept: str
    path: str


def wants_html(accept: str) -> bool:
    """瀏覽器開頁才給 HTML。`text/html;q=0` 是「明確不要」，不能用子字串就當成要
    （Codex 異質審查 2026-09-11 Minor）。"""
    for part in (accept or "").split(","):
        media, *params = [p.strip() for p in part.split(";")]
        if media.lower() != "text/html":
            continue
        for param in params:
            key, _, value = param.partition("=")
            if key.strip().lower() == "q":
                try:
                    return float(value) > 0
                except ValueError:
                    return False
        return True
    return False


def same_origin(request: Request) -> bool:
    """寫入要來自後台自己的頁面。規則與「試問客服」（preview_answer）、官網機器人設定一致。

    cookie 的 SameSite=Strict 擋不了「同站、不同源」的請求（例如同網域底下的其他子網域），
    瀏覽器送表單一定帶 Origin；沒帶、帶 null、或跟本站不同，一律不收。
    隧道後面 request.url 仍是 https://本站：uvicorn 預設信任 127.0.0.1 送來的 X-Forwarded-Proto，
    正式站的試問客服用同一條規則已經成功送出過（admin_audit_logs 實查）。
    """
    origin = request.headers.get("origin")
    if not origin or origin == "null":
        return False
    return _origin_in(origin, trusted_origins(request))


def trusted_origins(request: Request) -> set[str]:
    """後台寫入可以接受的來源：這次請求看到的 scheme://netloc，加上設定的 PUBLIC_BASE_URL 的來源。

    兩個都要：隧道／反向代理可能把 Host 改寫成內部主機名（Cloudflare Tunnel 的 httpHostHeader），
    瀏覽器送的 Origin 卻是公開網址；只認 request.url 會把所有合法寫入擋掉（Codex C1 r2）。
    PUBLIC_BASE_URL 非 https 的壞設定在啟動時就被 config.public_base_url_problem 擋下，不會走到這裡放寬信任。
    三處嚴格檢查（試問客服、自動學習、官網機器人設定）與全站閘都用這一套，不各自漂。
    """
    expected = {f"{request.url.scheme}://{request.url.netloc}"}
    public = _public_base_url()
    if public:
        p = urlsplit(public)
        if p.scheme and p.netloc:
            expected.add(f"{p.scheme}://{p.netloc}")
    return expected


def _origin_in(value: str, expected: set[str]) -> bool:
    parts = urlsplit(value)
    return bool(parts.scheme and parts.netloc) and f"{parts.scheme}://{parts.netloc}" in expected


def cookie_secure() -> bool:
    from .config import cookie_secure_for
    return cookie_secure_for(_public_base_url())


def write_origin_verdict(request: Request) -> tuple[bool, str]:
    """全站後台寫入的跨站判定（app/main.py 的 admin_cross_origin_write_guard 用）。

    跟 same_origin() 的差別：那一條是「沒帶 Origin 也不收」，只掛在兩個明確要求瀏覽器表單的路由；
    這一條掛在**所有** /admin 的 POST/PUT/PATCH/DELETE 上，所以不能把「沒帶」當跨站——
    curl、排程、測試都不帶。瀏覽器跨站送表單或 fetch 一律帶 Origin（Referrer-Policy: no-referrer 時
    非 GET 請求帶的是 `Origin: null`，本閘視為跨站——這是刻意的營運限制：全站若加上 no-referrer，
    後台表單寫入會被擋，屆時要改用同步 CSRF token，不能放行 null），所以：
        Origin 有帶 → 必須等於本站（"null" 也算跨站）
        Origin 沒帶、Referer 有帶 → Referer 的來源必須等於本站
        兩者都沒帶 → 放行（非瀏覽器；cookie 沒被瀏覽器自動附上就沒有 CSRF）
    回 (是否放行, 理由代碼)。

    Codex 審查（2026-09-13）修正兩件事：
    - 「兩者都沒帶」只有在**沒有後台 cookie** 時才放行——帶著 cookie 卻沒有任何可驗的來源，
      可能是被剝掉標頭的舊 UA／擴充功能／代理，fail-closed。真正的 CLI／排程用 X-Admin-Token 不帶 cookie。
    - 期望的來源除了 request.url（隧道後 Host 可能被改寫），也接受設定的 PUBLIC_BASE_URL。
    """
    expected = trusted_origins(request)

    def _matches(value: str) -> bool:
        return _origin_in(value, expected)

    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    if origin is not None:
        if origin == "null":
            return False, "ORIGIN_NULL"
        return _matches(origin), "ORIGIN_MISMATCH"
    if referer is not None:
        # 空字串也算「有帶」：帶了卻空白，跟帶錯一樣不收（不是「沒帶」）。
        return _matches(referer), "REFERER_MISMATCH"
    browser_session = COOKIE in request.cookies or AGENT_COOKIE in request.cookies
    if browser_session:
        return False, "NO_ORIGIN_WITH_COOKIE"
    return True, "NO_ORIGIN"


def _public_base_url() -> str:
    from .config import settings as cfg
    return getattr(cfg, "public_base_url", "") or ""


def forbidden_html(actor, *, title: str, reason: str, hint: str = "") -> str:
    """被擋時給瀏覽器看的一頁：伺服器眼中你是誰、為什麼不行、下一步。

    中介層（總管理者專屬頁）與各頁的 helper 閘門共用這一份，文字由呼叫端決定。
    """
    who = f"{actor.display_name or actor.username}（{actor.username}，{actor.role}）"
    return ("<!doctype html><meta charset='utf-8'>"
            f"<title>{html.escape(title)}</title>"
            "<div style='font-family:system-ui,\"Noto Sans TC\",sans-serif;"
            "max-width:560px;margin:10vh auto;padding:24px;line-height:1.7'>"
            f"<h2 style='margin:0 0 12px'>{html.escape(title)}</h2>"
            f"<p>伺服器目前認得的你是：<b>{html.escape(who)}</b></p>"
            f"<p>{html.escape(reason)}</p>"
            + (f"<p>{hint}</p>" if hint else "")
            + "<p><a href='/admin/logout'>登出並改用其他帳號登入</a>"
            "　·　<a href='/admin/handoffs'>回到工作台</a>"
            "　·　<a href='/admin/me'>看我的帳號與權限</a></p>"
            "</div>")


# 2026-10-29 團隊 十四追：取消字體滑桿功能，單一預設尺寸 (:root --fs-md:14px) 即可。
# 留空字串，_who_html 繼續 prepend 這個常數維持結構不變、下輪若要加回可就地改。
_FONT_SCALE_HTML = ""


def _who_html() -> str:
    """頁首右上：字體切換（A-/A/A+）＋目前登入的是誰＋登出。
    字體切換永遠在，記在 localStorage；身分有才顯示；登出永遠在。"""
    actor = CURRENT_ACTOR.get()
    who = ""
    if actor is not None:
        label = OVERVIEW_ROLE_LABELS.get(actor.role, actor.role)
        who = (f'<a id="whoami" href="/admin/me" title="我的帳號：身份、設定、工作記錄、目前進度">'
               f'登入：{html.escape(actor.display_name or actor.username)}'
               f'（{html.escape(actor.username)}・{html.escape(label)}）</a>')
    return _FONT_SCALE_HTML + who + '<a class="ghost" id="logout-link" href="/admin/logout">登出</a>'


# 非 admin 一律進不去的路徑前綴。**唯一來源**：main.py 的 admin_audit_trail 拿它擋人，
# `_page()` 拿它把看的人打不開的連結變成純文字，功能表的角色標記用測試跟它對帳。
# 2026-09-10 以前這份名單只寫在 main.py 裡，功能表與空狀態都看不到它——
# 「服務與品牌」「品牌管理」「知識缺口」因此對主管／客服是假出口。
ADMIN_ONLY_PREFIXES: tuple[str, ...] = (
    "/admin/services", "/admin/gaps", "/admin/tenants",
    "/admin/reindex", "/admin/test-mail", "/admin/accounts",
)

_ANCHOR = re.compile(r"""<a\b([^>]*?)\bhref=(['"])(/admin[^'"]*)\2([^>]*)>(.*?)</a>""", re.S)


def _can_open(role: str, href: str) -> bool:
    """這個角色點這條連結會不會被擋。只看路徑，不看查詢字串。"""
    path = href.split("?")[0].split("#")[0]
    if role != "admin" and path.startswith(ADMIN_ONLY_PREFIXES):
        return False
    # 子路徑一起算：`/admin/knowledge-import/template` 跟 `/admin/knowledge-import`
    # 是同一道閘門（Codex 異質審查 2026-09-10 指出只比完整路徑會漏）。
    # 用「等於或以 h + '/' 開頭」而不是單純 startswith，免得 `/admin/knowledge`
    # 把 `/admin/knowledge-import` 也吃進來，或反過來。
    for _group, items in ADMIN_FEATURES:
        for _n, _d, h, roles in items:
            base = h.rstrip("/")
            if role not in roles and (path.rstrip("/") == base or path.startswith(base + "/")):
                return False
    return True


def _defang_for(role: str, body: str) -> str:
    """把「這個角色打不開的頁」的連結換成純文字。

    空狀態、提示句、表格裡叫人「去品牌管理設定」的連結散在 93 個呼叫處，
    其中一份還在別人的施工範圍裡。逐頁改一定會漏，漏的那一頁就是下一個假出口；
    所以在所有頁面都會經過的這一個出口統一處理。文字留著（它說的事是真的），
    只是不再是一個點下去會 403 的按鈕。
    """
    if role == "admin":
        return body

    def swap(m):
        if _can_open(role, m.group(3)):
            return m.group(0)
        return (f'<span class="muted" title="這一頁需要總管理者權限">{m.group(5)}</span>')
    return _ANCHOR.sub(swap, body)


def _page(title: str, body: str, *, page_class: str = "") -> HTMLResponse:
    viewer = CURRENT_ACTOR.get()
    if viewer is not None:
        body = _defang_for(viewer.role, body)
    body_class = (f' class="{html.escape(page_class, quote=True)}"'
                  if page_class else "")
    return HTMLResponse(f"""<!doctype html><html lang="zh-Hant"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}｜客服後台</title><style>{CSS}</style>
<script>
function csbotCopy(id, btn) {{
  // 2026-09-03 按鈕稽核：writeText 被拒（權限、視窗未聚焦、非安全來源）時
  // 原本只有 .then()——按了什麼都沒發生。先走舊式 execCommand 後備，
  // 兩條路都失敗才誠實說失敗，總之按下去一定有回饋。
  var t = document.getElementById(id).textContent;
  var done = function () {{
    var old = btn.textContent; btn.textContent = '已複製 ✓';
    setTimeout(function () {{ btn.textContent = old; }}, 1600);
  }};
  var fallback = function () {{
    var ta = document.createElement('textarea');
    ta.value = t; ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    var ok = false;
    try {{ ok = document.execCommand('copy'); }} catch (_) {{}}
    document.body.removeChild(ta);
    if (ok) {{ done(); return; }}
    var old = btn.textContent; btn.textContent = '複製失敗，請手動選取';
    setTimeout(function () {{ btn.textContent = old; }}, 2400);
  }};
  if (navigator.clipboard && navigator.clipboard.writeText) {{
    navigator.clipboard.writeText(t).then(done).catch(fallback);
  }} else {{
    fallback();
  }}
}}
// 接手的兩個前提沒滿足時，把工作台上那段說明顯示出來。
// 只在真的還沒設定好時出現，設好就收起來，不變成永遠掛著的雜訊。
function csbotClaimHint(ready) {{
  const tsel = document.getElementById('agent-tenant-select');
  const hasTenant = !!(tsel && tsel.value);
  const hint = document.getElementById('claim-precondition');
  // 「要先切成在線」只在選了品牌但尚未在線時顯示；沒選品牌時引導由下方 toast-note 承載。
  if (hint) hint.hidden = ready || !hasTenant;
  // 修 2026-10-10 重複：「請先選擇服務品牌」只在還沒選品牌時顯示，不再與 #handoff-live-alert 同時整句出現。
  const toastNote = document.querySelector('.wb-toast-note');
  if (toastNote) toastNote.hidden = hasTenant;
  // 修 2026-10-10 殘留：完全就緒（選品牌＋在線）整顆 toast 收起、不必手動×；
  // 手動× 走 CSS checkbox，與這裡的 hidden 各自獨立、互不覆蓋。
  const toast = document.querySelector('.wb-toast');
  if (toast) toast.hidden = ready;
  // 接手前提沒滿足時，「接手」按鈕直接停用，不讓它靜默送出後才在後端 409/401。
  // 預設 HTML 不寫 disabled：JS 掛掉時仍可點，會得到 CLAIM_FAILURE_HELP 的人話說明
  // （降級成舊行為，而不是永遠按不了）。
  document.querySelectorAll('button[data-needs-online]').forEach(function(b) {{
    b.disabled = !ready;
    b.title = ready ? '接手顧客並開始服務'
                    : '請先在上方選好「服務品牌」並把「客服狀態」切成「在線」';
  }});
}}
// 兩支輪詢共用的過期處理。**只看 status === 401，不看回應內容**：
// 心跳的 401 帶 code＝ADMIN_UNAUTHORIZED 或 AGENT_SESSION_INVALID，工單數的 401
// 帶 detail＝unauthorized——三種形狀不同，而它們是同一件事。
// （這裡刻意不寫成 JSON 字面值：內嵌 JS 的註解會原樣送進每一頁的 HTML，
//   而 tests/test_knowledge_double_submit_live.py 會把頁面裡的 JSON 片段當成「把原始錯誤丟給使用者」。）
// 照字串判斷的話，任何一邊改字就會安靜地變成「繼續輪詢」。
//
// 這裡做四件事，缺一件就會讓壞掉跟正常長得一樣：
//   ① 閂上旗標並停掉兩個計時器（不然 10 秒後又打一次，401 會刷滿整個下午）
//   ② 徽章不准留舊數字——留著等於把「看不到新資料」演成「沒有新資料」
//   ③ 心跳狀態改成過期，不是「心跳中斷」（那句會讓人去查網路）
//   ④ 顯示提示並附登入連結，但**不自動導向**：整頁跳走會弄丟正在填的表單
function csbotSessionExpired() {{
  if (csbotSessionOver) return;
  csbotSessionOver = true;
  if (csbotHeartbeatTimer) {{ clearInterval(csbotHeartbeatTimer); csbotHeartbeatTimer = null; }}
  if (csbotPollTimer) {{ clearInterval(csbotPollTimer); csbotPollTimer = null; }}
  if (csbotSeenTimer) {{ clearTimeout(csbotSeenTimer); csbotSeenTimer = null; }}
  csbotPresenceReady = false;
  const badge = document.getElementById('handoff-badge');
  if (badge) {{
    badge.textContent = '—';
    badge.classList.remove('on', 'late', 'new');
    badge.setAttribute('aria-label', '登入已過期，工單數已停止更新');
  }}
  const status = document.getElementById('agent-presence-status');
  if (status) {{ status.textContent = '登入已過期'; status.className = 'pill warn'; }}
  const notice = document.getElementById('csbot-session-expired');
  if (notice) notice.hidden = false;
  const live = document.getElementById('handoff-live-alert');
  if (live) live.textContent = '登入已過期，新單提醒已停止。';
}}
async function csbotHeartbeat() {{
  if (csbotSessionOver) return;
  const status = document.getElementById('agent-presence-status');
  if (!status) return;
  try {{
    const value = document.getElementById('agent-presence-select').value;
    const tenant = document.getElementById('agent-tenant-select').value;
    if (!tenant) {{
      status.textContent='請先選擇服務品牌'; status.className='pill wait';
      csbotPresenceReady = false;
      csbotClaimHint(false); return;
    }}
    const resp = await fetch('/admin/presence/heartbeat', {{method:'POST', headers:{{'Content-Type':'application/x-www-form-urlencoded'}}, body:'status='+encodeURIComponent(value)+'&tenant='+encodeURIComponent(tenant)}});
    // 401 要先接住。丟進下面的 catch 的話，畫面會說「心跳中斷，顧客端將視為離線」，
    // 而人會去查網路——真正的原因是他的登入過期了，查網路查不到。
    if (resp.status === 401) {{ csbotSessionExpired(); return; }}
    if (!resp.ok) throw new Error();
    const data = await resp.json();
    // 狀態已切換時，較慢的舊心跳不能把忙碌／離線重新誤判為在線。
    if (document.getElementById('agent-presence-select').value !== value ||
        document.getElementById('agent-tenant-select').value !== tenant) {{
      csbotPresenceReady = false; return;
    }}
    status.textContent = '最後活動：' + new Date(data.last_seen_at).toLocaleTimeString('zh-TW');
    status.className = 'pill ok';
    csbotPresenceReady = value === 'online';
    csbotClaimHint(value === 'online');
  }} catch (_) {{
    status.textContent='心跳中斷，顧客端將視為離線'; status.className='pill warn';
    csbotPresenceReady = false;
    csbotClaimHint(false);
  }}
}}
async function csbotSuggestAnswer(btn) {{
  const form = btn.closest('form');
  const box = document.getElementById('ai-suggestion-results');
  if (!form || !box) return;
  const fd = new FormData();
  fd.append('tenant_id', form.elements['tenant_id'].value);
  fd.append('question', form.elements['question'].value);
  fd.append('answer', form.elements['answer'].value);
  fd.append('reason', form.elements['reason'].value);
  box.innerHTML = "<p class='muted'>AI 正在幫您把語氣修得更像真人客服，稍等一下。</p>";
  btn.disabled = true;
  try {{
    const resp = await fetch('/admin/knowledge/ai-suggest', {{method:'POST', body:fd}});
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.code || 'AI_SUGGEST_FAILED');
    if (!data.suggestions || !data.suggestions.length) throw new Error('AI_SUGGEST_EMPTY');
    box.innerHTML = data.suggestions.map((item, idx) =>
      `<article class="ticket"><p><b>建議 ${{idx + 1}}</b></p><p>${{item.answer.replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;')}}</p>` +
      `<button type="button" class="ghost" onclick="document.querySelector('textarea[name=answer]').value=this.previousElementSibling.textContent">套用這一句</button></article>`
    ).join('');
  }} catch (err) {{
    box.innerHTML = `<p class='pill warn'>AI 建議暫時產生失敗：${{String(err.message || err)}}。您仍可手動修改後送出提案。</p>`;
  }} finally {{
    btn.disabled = false;
  }}
}}
document.addEventListener('DOMContentLoaded', function() {{
  const select = document.getElementById('agent-presence-select');
  if (!select) return;
  const tenantSelect = document.getElementById('agent-tenant-select');
  select.value = localStorage.getItem('csbot-agent-status') || 'offline';
  const initialLive = document.getElementById('handoff-live-alert');
  if (initialLive) initialLive.textContent = '正在確認客服待命狀態；新單提醒暫停。';
  fetch('/admin/presence/tenants', {{cache:'no-store'}}).then(r => r.json()).then(data => {{
    data.tenants.forEach(t => {{ const o=document.createElement('option'); o.value=t.slug; o.textContent=t.name; tenantSelect.appendChild(o); }});
    tenantSelect.value = localStorage.getItem('csbot-agent-tenant') || '';
    csbotHeartbeat().then(csbotAlertPoll);
  }});
  function csbotResetSelectedPresence(key, value) {{
    csbotPresenceReady = false;
    localStorage.setItem(key, value);
    // 過期之後切換品牌或客服狀態：選擇照樣記下來（重新登入後沿用），但不准把
    // 「登入已過期」改寫成「正在確認客服待命狀態」——那句是 aria-live，
    // 螢幕報讀會把過期這件事唸成「正在確認」，而它永遠確認不完。
    if (csbotSessionOver) return;
    const live = document.getElementById('handoff-live-alert');
    if (live) live.textContent = '正在確認客服待命狀態；新單提醒暫停。';
    csbotHeartbeat().then(csbotAlertPoll);
  }}
  select.addEventListener('change', function() {{ csbotResetSelectedPresence('csbot-agent-status', select.value); }});
  tenantSelect.addEventListener('change', function() {{ csbotResetSelectedPresence('csbot-agent-tenant', tenantSelect.value); }});
  csbotHeartbeatTimer = setInterval(csbotHeartbeat, 10000);
}});
/* ---- 轉真人提醒：燈號、呼吸、提示音 ----
   這一段刻意放在全站共用版型，不放工作台頁。舊版整套提醒只掛在 /admin/handoffs 的
   IIFE 裡，等於「客服剛好開著那一頁」才可能響；實測 44 張工單一次都沒響過，
   這是最大單一原因。搬上來之後，人在報表頁、知識缺口頁一樣看得到、聽得到。 */
// csbotSpokeOnce / csbotLastBeepAt 已經移除：它們是頁面層級變數，每次換頁歸零，
// 節流因此形同虛設。改存 localStorage，見 csbotReadStamp / csbotWriteStamp。
var csbotAudioCtx = null;
var csbotSeenId = 0, csbotPollTimer = null, csbotSeenTimer = null;
// 登入過期是一個閂：閂上之後這一頁不再發任何輪詢請求，直到整頁重新載入。
// 心跳那個 setInterval 以前沒有留下 id，所以它停不掉——現在留著。
var csbotSessionOver = false, csbotHeartbeatTimer = null;
var csbotSeenAssigned = 0, csbotPresenceReady = false, csbotSeenTenant = null;
try {{ csbotSeenAssigned = parseInt(localStorage.getItem('csbot-my-assigned-seen') || '0', 10) || 0; }} catch (_) {{}}
try {{ csbotSeenId = parseInt(localStorage.getItem('csbot-handoff-seen-id') || '0', 10) || 0; }} catch (_) {{}}

function csbotAlertOn() {{
  // 沿用既有的 csbot-alert-enabled，不另開新鍵：舊版已經在用它記啟用狀態，
  // 換鍵會讓已經按過啟用的客服在升級後突然又變回靜音。
  try {{ return localStorage.getItem('csbot-alert-enabled') === '1'; }} catch (_) {{ return false; }}
}}

/* 瀏覽器規定音訊要有使用者手勢才出得了聲。掛在第一次 pointerdown／keydown 上，
   客服在後台的任何一次點擊（切品牌、按接手、點導覽）都會順手解鎖，
   多數情況下根本不必特地去找那顆啟用按鈕。 */
function csbotUnlockAudio() {{
  const Ctx = window.AudioContext || window.webkitAudioContext;
  if (!Ctx) return null;
  // 單例。舊版每次提醒都 new 一個且從不 close，後台掛整天會累積到撞上
  // 瀏覽器對單一文件的 AudioContext 數量上限，症狀是「開越久越不會響」。
  try {{
    if (!csbotAudioCtx) csbotAudioCtx = new Ctx();
    if (csbotAudioCtx.state === 'suspended') csbotAudioCtx.resume();
  }} catch (_) {{ return null; }}
  return csbotAudioCtx;
}}
document.addEventListener('pointerdown', csbotUnlockAudio, {{once: true}});
document.addEventListener('keydown', csbotUnlockAudio, {{once: true}});

function csbotBeep() {{
  const ctx = csbotUnlockAudio();
  if (!ctx) return;
  // 三短音約 0.6 秒，比舊雙音更容易辨認；仍維持短促與跨分頁節流。
  // 不用預錄檔：後台是伺服器直出 HTML，沒有靜態資源管線，加一個檔案的成本
  // 遠高於這十幾行 oscillator。
  [[880, 0], [660, 0.22], [880, 0.44]].forEach(function (tone) {{
    const osc = ctx.createOscillator(), gain = ctx.createGain();
    const at = ctx.currentTime + tone[1];
    osc.frequency.value = tone[0];
    osc.connect(gain); gain.connect(ctx.destination);
    // 30ms 淡入、淡出到近乎零。正弦波被硬切會有爆音，聽起來像故障不像提示。
    // exponentialRamp 的目標值不能是 0，所以用 0.0001 當地板。
    gain.gain.setValueAtTime(0.0001, at);
    gain.gain.exponentialRampToValueAtTime(0.10, at + 0.03);
    gain.gain.exponentialRampToValueAtTime(0.0001, at + 0.16);
    osc.start(at); osc.stop(at + 0.18);
  }});
}}

// 節流狀態必須存在頁面之外。後台是伺服器直出 HTML，點一次導覽就是一次完整換頁，
// 頁面層級的變數會全部歸零——2026-09-01 實測：把 csbotLastBeepAt 設成 999999，
// 換一頁之後讀回來是 0。於是只要有一張沒看過的工單，客服每點一次選單就聽一次
// 「您有一個顧客留言」，實測 20 秒內響了兩次。60 秒節流形同虛設。
// 用 localStorage 而不是 sessionStorage：開兩個分頁時也該只響一次。
function csbotReadStamp(key) {{
  try {{ return parseInt(localStorage.getItem(key) || '0', 10) || 0; }}
  catch (_) {{ return 0; }}
}}
function csbotWriteStamp(key, value) {{
  try {{ localStorage.setItem(key, String(value)); }} catch (_) {{}}
}}

function csbotAnnounce(maxId, newlyMine, assignedStamp) {{
  if (!csbotAlertOn() || !csbotPresenceReady) return;
  // 新工單 60 秒、新轉派 20 秒節流。一批工單連著進來時，不節流的話幾個提示音會疊在一起變成噪音，
  // 而噪音的下場是客服把整個提醒關掉。
  const now = Date.now();
  const key = newlyMine ? 'csbot-alert-last-assigned-beep' : 'csbot-alert-last-beep';
  const elapsed = now - csbotReadStamp(key);
  // 工作站時鐘若從未來校正回現在，負的 elapsed 不是「還在節流」，而是失效戳。
  if (elapsed >= 0 && elapsed < (newlyMine ? 20000 : 60000)) return;
  csbotWriteStamp(key, now);
  csbotBeep();
  // 語音只在「出現新的一批工單」時唸一次，而不是每次載入頁面唸一次。
  // 舊版連唸三遍約 6 秒且中途無法中斷，遠超通知音 1–3 秒的慣例。
  const spokenKey = newlyMine ? 'csbot-alert-spoken-assigned' : 'csbot-alert-spoken-id';
  const spokenFor = csbotReadStamp(spokenKey);
  const eventStamp = newlyMine ? assignedStamp : maxId;
  if (eventStamp && eventStamp > spokenFor && 'speechSynthesis' in window) {{
    csbotWriteStamp(spokenKey, eventStamp);
    try {{
      speechSynthesis.cancel();
      const voice = new SpeechSynthesisUtterance(newlyMine ? '有工單剛轉派給您' : '您有一個顧客留言');
      voice.lang = 'zh-TW'; voice.rate = 0.9; speechSynthesis.speak(voice);
    }} catch (_) {{}}
  }}
}}

function csbotRenderSoundToggle() {{
  const on = csbotAlertOn();
  const btn = document.getElementById('alert-sound-toggle');
  if (btn) {{
    btn.textContent = on ? '🔔' : '🔕';
    btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    // 圖示本身對螢幕閱讀器沒有意義，狀態要用文字講清楚。
    btn.setAttribute('aria-label', on ? '轉真人提醒音已開啟，點一下關閉' : '轉真人提醒音已關閉，點一下開啟');
  }}
  // 「你現在聽不到任何提醒」必須講明白。舊版只放一顆灰色次要按鈕，
  // 看起來像可有可無的裝飾，結果就是沒人按。
  const hint = document.getElementById('alert-muted-hint');
  if (hint) hint.hidden = on;
  // 靜音時連呼吸動畫一起停。這顆按鈕原本只管聲音，於是「我不想被打擾」的人
  // 關掉聲音之後，眼角還是一直有東西在動，而且沒有別的地方可以關它。
  // WCAG 2.2.2 要的就是「使用者能自己停下來」——數字仍然留著，資訊不會消失。
  const badge = document.getElementById('handoff-badge');
  if (badge && !on) badge.classList.remove('new');
}}

function csbotEnableSound(on) {{
  try {{ localStorage.setItem('csbot-alert-enabled', on ? '1' : '0'); }} catch (_) {{}}
  csbotRenderSoundToggle();
  // 開啟當下試響一次。這既是「聲音確實會出來」的確認，也剛好落在使用者手勢裡，
  // 是解鎖音訊最保險的時機。刻意跳過節流，否則剛被提醒過就會聽不到回饋。
  if (on) csbotBeep();
}}

/* 已讀水位只決定「要不要出聲、要不要呼吸」，絕不影響徽章數字。
   若讓它一併清掉數字，客服掃一眼就會把 44 張未結案工單「已讀」掉，
   那些人就真的再也沒有人看見了。 */
function csbotMarkSeen(maxId) {{
  if (!maxId || maxId <= csbotSeenId) return;
  csbotSeenId = maxId;
  const key = csbotSeenTenant ? 'csbot-handoff-seen-id-' + csbotSeenTenant : 'csbot-handoff-seen-id';
  try {{ localStorage.setItem(key, String(maxId)); }} catch (_) {{}}
  const badge = document.getElementById('handoff-badge');
  if (badge) badge.classList.remove('new');
}}

function csbotLoadSeenTenant(tenant) {{
  if (csbotSeenTenant === tenant) return;
  if (csbotSeenTimer) {{ clearTimeout(csbotSeenTimer); csbotSeenTimer = null; }}
  csbotSeenTenant = tenant;
  const idKey = tenant ? 'csbot-handoff-seen-id-' + tenant : 'csbot-handoff-seen-id';
  const assignedKey = tenant ? 'csbot-my-assigned-seen-' + tenant : 'csbot-my-assigned-seen';
  csbotSeenId = csbotReadStamp(idKey);
  csbotSeenAssigned = csbotReadStamp(assignedKey);
}}

async function csbotAlertPoll() {{
  if (csbotSessionOver) return;
  const badge = document.getElementById('handoff-badge');
  if (!badge) return;
  try {{
    const tenant = (document.getElementById('agent-tenant-select') || {{value: ''}}).value;
    const resp = await fetch('/admin/handoffs/open-count' +
      (tenant ? '?tenant=' + encodeURIComponent(tenant) : ''), {{cache: 'no-store'}});
    // 靜默 return 會讓徽章停在過期前那個數字。畫面上「7 張等著」與「我看不到了」
    // 長得一模一樣，而值班的人會相信前者。
    if (resp.status === 401) {{ csbotSessionExpired(); return; }}
    if (!resp.ok) return;
    const data = await resp.json();
    // 已切品牌時，較慢的前一品牌輪詢不能污染本品牌提醒水位或觸發聲音。
    if ((document.getElementById('agent-tenant-select') || {{value: ''}}).value !== tenant) return;
    csbotLoadSeenTenant(tenant);
    const count = data.open_count || 0;
    const alertCount = data.alert_open_count || 0;
    const maxId = data.alert_max_id || 0;
    const oldest = data.oldest_minutes || 0;
    const alertOldest = data.alert_oldest_minutes || 0;
    // 三位數以上截斷。徽章一旦被撐寬就會把導覽列擠位移，反而更難掃視。
    badge.textContent = count > 99 ? '99+' : String(count);
    badge.classList.toggle('on', count > 0);
    // 15 分鐘當「等太久」門檻：超過就轉紅、呼吸放慢。
    badge.classList.toggle('late', count > 0 && oldest >= 15);
    // 判斷「有新工單」看最大編號有沒有變大，不看總數。
    // 只比總數的話，同一輪內結掉一張、又進來一張，總數不變，新來的那位就被靜默漏接。
    const unseen = maxId > csbotSeenId;
    // 伺服器事件時間只能跟同一次查詢的伺服器時間比較；工作站時鐘偏差不應讓提醒失效。
    const serverNow = data.server_now || 0;
    const createdAge = serverNow - (data.alert_latest_created_at || 0);
    const recentlyCreated = serverNow > 0 && createdAge >= 0 && createdAge <= 120;
    const freshNew = unseen && recentlyCreated;
    // 剛被轉派給我的單：水位變大且在最近 120 秒才響；舊積壓更新水位但保持安靜。
    const myAssigned = data.my_assigned_at || 0;
    const assignedAge = serverNow - myAssigned;
    const recentAssignment = serverNow > 0 && myAssigned > 0 &&
      assignedAge >= 0 && assignedAge <= 120;
    const newlyMine = csbotPresenceReady && myAssigned > csbotSeenAssigned && recentAssignment;
    const needsShiftReview = csbotPresenceReady && unseen && csbotSeenId === 0 && alertCount > 0;
    // 轉派時間查自第二支 SQL，可能比第一支 SQL 的 server_now 晚一秒。
    // 這種未來時間先不寫「已見」水位；下一輪再判，才不會永久漏音。
    if (csbotPresenceReady && myAssigned > csbotSeenAssigned && assignedAge >= 0) {{
      csbotSeenAssigned = myAssigned;
      const assignedKey = tenant ? 'csbot-my-assigned-seen-' + tenant : 'csbot-my-assigned-seen';
      try {{ localStorage.setItem(assignedKey, String(myAssigned)); }} catch (_) {{}}
    }}
    // 靜音也要一起關掉動畫，而且要在**每一次輪詢**都成立。
    // 2026-09-01 審查抓到：csbotRenderSoundToggle 把 new 拿掉之後，
    // 下一次輪詢這行就無條件把它加回來——因為它只看 unseen 不看靜音。
    // 也就是說 🔔 只是「停一下下」，不是使用者能依靠的停止開關，
    // 而 WCAG 2.2.2 要的正是「能停下來並且維持停住」。
    badge.classList.toggle('new', alertCount > 0 && csbotPresenceReady && csbotAlertOn() &&
      (freshNew || newlyMine || needsShiftReview));
    badge.setAttribute('aria-label', count > 0
      ? ('轉真人工單，' + count + ' 件等待處理')
      : '轉真人工單，目前沒有人在等');
    const liveAlert = document.getElementById('handoff-live-alert');
    if (liveAlert) {{
      const waited = alertOldest >= 60
        ? '，最久的已等 ' + Math.floor(alertOldest / 60) + ' 小時'
        : (alertOldest > 0 ? '，最久的已等 ' + alertOldest + ' 分鐘' : '');
      let text = count === 0
        ? '目前沒有顧客在等真人客服。'
        : (tenant && alertCount === 0
            ? '目前待命品牌沒有顧客在等；其他品牌有 ' + count + ' 件未結案。'
            : (newlyMine
            ? '有一張工單剛轉派給你，請到工作台接續服務。'
            : (freshNew
                ? '有新的顧客留言進來。請打開等待接手的工單並接手服務。'
                : (needsShiftReview
                    ? '接班提醒：待命品牌還有 ' + alertCount + ' 件尚未結案' + waited + '。先看看等待最久的顧客。'
                    : '目前待命品牌有 ' + alertCount + ' 件尚未結案' + waited + '。請先處理等待最久的顧客。'))));
      // 2026-10-17 團隊 砍 ①：未選品牌不佔版面、整個 banner 收起。
      if (!tenant) text = '';
      else if (!csbotPresenceReady) text = '您目前未在線待命，新單提醒已暫停。需要接手時再切成「在線」就好。';
      // 只在文字真的變了才寫入。這一塊是 aria-live，無條件重寫會讓螢幕閱讀器
      // 每 10 秒把同一句重唸一次，對視障客服是持續噪音。
      if (liveAlert.textContent.trim() !== text) liveAlert.textContent = text;
    }}
    if (alertCount > 0 && (freshNew || newlyMine)) csbotAnnounce(maxId, newlyMine, myAssigned);
    // 分頁在前景停留一段時間就當作「已經看到了」：呼吸停下來，數字留著。
    // 看到不等於處理完，所以只停動畫不清數字。
    //
    // 這個計時器原本只在 /admin/handoffs 掛上，於是在報表頁、顧客工作表這些頁面，
    // 呼吸動畫永遠停不下來（2026-09-01 實測：停留 16 秒後 new 類別仍在、seenId 還是 0）。
    // WCAG 2.2.2（Level A）要求自動播放超過 5 秒的動態必須有辦法暫停或停止；
    // 🔔 只管聲音，prefers-reduced-motion 是使用者的系統設定不是頁面提供的機制，
    // 所以當時等於沒有任何機制。現在每一頁都會停。
    // 工作台給 3 秒（人就是為了這個來的），其他頁面給 8 秒（餘光要有時間掃到）。
    const onWorkbench = location.pathname.indexOf('/admin/handoffs') === 0;
    if (alertCount > 0 && unseen && csbotPresenceReady && document.visibilityState === 'visible'
        && !csbotSeenTimer) {{
      const timerTenant = csbotSeenTenant;
      csbotSeenTimer = setTimeout(function () {{
        csbotSeenTimer = null;
        if (document.visibilityState === 'visible' && csbotSeenTenant === timerTenant)
          csbotMarkSeen(maxId);
      }}, onWorkbench ? 3000 : 8000);
    }}
    if (alertCount === 0 && csbotPresenceReady) csbotMarkSeen(maxId);
  }} catch (_) {{ /* 下一輪自動重試，不打斷客服正在做的事 */ }}
}}

function csbotSchedulePoll() {{
  if (csbotPollTimer) clearInterval(csbotPollTimer);
  // visibilitychange 會呼叫這一支，所以「過期時清掉 interval」不夠：
  // 使用者切個分頁再回來，輪詢就自己復活了。閂要在這裡也看一次。
  if (csbotSessionOver) {{ csbotPollTimer = null; return; }}
  // 分頁在背景時瀏覽器本來就會把計時器降頻，堅持 10 秒只是白白製造請求。
  // 主動放寬到 30 秒，回到前景時再立刻補打一次。
  const gap = document.visibilityState === 'hidden' ? 30000 : 10000;
  csbotPollTimer = setInterval(csbotAlertPoll, gap);
}}

document.addEventListener('visibilitychange', function () {{
  csbotSchedulePoll();
  if (document.visibilityState === 'visible') csbotAlertPoll();
  else if (csbotSeenTimer) {{ clearTimeout(csbotSeenTimer); csbotSeenTimer = null; }}
}});

document.addEventListener('DOMContentLoaded', function () {{
  csbotRenderSoundToggle();
  const btn = document.getElementById('alert-sound-toggle');
  if (btn) btn.addEventListener('click', function () {{ csbotEnableSound(!csbotAlertOn()); }});
  csbotAlertPoll();
  csbotSchedulePoll();
}});
// 選中態：依網址標記目前所在頁。用一段 script 而不是給 _page() 加參數，
// 是為了把改動壓在一處，而不是散到 15 個 return _page(...) 呼叫點（R32）。
document.addEventListener('DOMContentLoaded', function() {{
  var here = location.pathname;
  if (here.length > 1 && here.slice(-1) === '/') here = here.slice(0, -1);
  var best = null, bestLen = -1;
  document.querySelectorAll('.sidebar a.nav-home, .nav-group a[href^="/admin"]').forEach(function(a) {{
    var path = a.getAttribute('href');
    if (path.length > 1 && path.slice(-1) === '/') path = path.slice(0, -1);
    if ((here === path || here.indexOf(path + '/') === 0) && path.length > bestLen) {{
      best = a; bestLen = path.length;
    }}
  }});
  if (best) best.classList.add('active');
}});
// 這支 script 在 <head> 執行，那時候 <body> 還沒解析到，getElementById 會拿到 null。
// 第一版就是這樣：按鈕畫出來了但點不動、也不會自動收起。
const initNavToggle = () => {{
  // 手機版選單收合。HTML 裡預設是展開的，這段只在小螢幕把它收起來——
  // 這樣沒有 JavaScript 的時候只是「選單一直開著」，而不是「選單打不開」。
  const toggle = document.getElementById('nav-toggle');
  const nav = document.getElementById('admin-nav');
  if (!toggle || !nav) return;
  const small = window.matchMedia('(max-width:720px)');
  const setState = (expanded) => {{
    toggle.setAttribute('aria-expanded', expanded ? 'true' : 'false');
    if (expanded) nav.removeAttribute('data-collapsed');
    else nav.setAttribute('data-collapsed', '1');
  }};
  // 換到桌機寬度時一律攤開，不要因為剛剛在手機寬度按過收合就一直藏著。
  const sync = () => setState(!small.matches);
  sync();
  small.addEventListener('change', sync);
  toggle.addEventListener('click', () => {{
    setState(toggle.getAttribute('aria-expanded') !== 'true');
  }});
}};
// 側欄捲動位置跨頁保留（2026-09-11 團隊：「左手邊的目錄點選之後不要移動或跳下頁」）。
// 側欄是自己捲的一塊（sticky＋overflow），每換一頁它都從最上面重來——
// 點了下半部的項目，新頁一開那一項就跳到看不到的地方。換頁前記下位置、新頁放回去。
// sessionStorage 只活在這個分頁，不跨分頁、不跨工作階段；讀寫失敗（隱私模式）就照舊從頂端開始。
const keepNavScroll = () => {{
  const nav = document.getElementById('admin-nav');
  if (!nav) return;
  const KEY = 'csbot-nav-scroll';
  try {{
    const saved = sessionStorage.getItem(KEY);
    if (saved !== null) nav.scrollTop = parseInt(saved, 10) || 0;
  }} catch (e) {{}}
  const remember = () => {{ try {{ sessionStorage.setItem(KEY, String(nav.scrollTop)); }} catch (e) {{}} }};
  nav.addEventListener('click', (e) => {{ if (e.target.closest('a')) remember(); }});
  window.addEventListener('pagehide', remember);
}};
// 2026-10-28 團隊 #20：/admin/conversations Gmail 式 split pane——
// 點列表某列 AJAX fetch ?partial=1、塞 .gm-conv-panel、更新 hash #conv-<id>。
// 深連結 /admin/conversations/<id> 仍可用（server-side 全頁回傳）。
const initConvSplitPane = () => {{
  let split = document.getElementById('gm-conv-split');
  let panel = document.getElementById('gm-conv-panel');
  let isDrawer = false;
  // 2026-10-28 團隊 A：若頁面無 inline split (handoff 工作台等)，動態建 drawer。
  if (!split || !panel) {{
    if (!document.querySelector('.js-open-conv')) return;  // 本頁沒有可展開的連結，skip
    const backdrop = document.createElement('div');
    backdrop.className = 'gm-conv-drawer-backdrop';
    backdrop.id = 'gm-conv-drawer-backdrop';
    const drawer = document.createElement('aside');
    drawer.className = 'gm-conv-drawer';
    drawer.id = 'gm-conv-panel';
    drawer.setAttribute('aria-label', '對話詳情');
    document.body.appendChild(backdrop);
    document.body.appendChild(drawer);
    backdrop.addEventListener('click', () => {{
      drawer.classList.remove('gm-open'); backdrop.classList.remove('gm-open');
      try {{ history.replaceState(null, '', location.pathname + location.search); }} catch (e) {{}}
    }});
    split = document.body;
    panel = drawer;
    isDrawer = true;
  }}
  const rows = isDrawer ? [] : split.querySelectorAll('.js-conv-row');
  const load = async (convId, push) => {{
    if (!convId) return;
    panel.innerHTML = "<div class='gm-conv-panel-placeholder'>載入中…</div>";
    try {{
      const resp = await fetch('/admin/conversations/' + encodeURIComponent(convId) + '?partial=1', {{
        credentials: 'same-origin', headers: {{'Accept': 'text/html'}},
      }});
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      const html = await resp.text();
      panel.innerHTML = '<button type="button" class="gm-close" aria-label="收起詳情">×</button>'
        + '<button type="button" class="gm-popout" aria-label="彈出獨立視窗" title="彈出獨立視窗（新 window）" data-conv-id="' + convId + '">彈出</button>'
        + html;
      // 捲到最新（複用 handoff-transcript / conversation-thread 捲底邏輯）
      panel.querySelectorAll('.conversation-thread, .handoff-transcript').forEach((b) => {{ b.scrollTop = b.scrollHeight; }});
      rows.forEach((r) => r.classList.toggle('gm-selected', r.dataset.convId === String(convId)));
      if (isDrawer) {{
        panel.classList.add('gm-open');
        const backdrop = document.getElementById('gm-conv-drawer-backdrop');
        if (backdrop) backdrop.classList.add('gm-open');
      }} else {{
        split.classList.add('gm-focus');
      }}
      if (push) try {{ history.replaceState(null, '', '#conv-' + convId); }} catch (e) {{}}
      // G9 pop-out：點彈出按鈕 → window.open 新窗 + 關閉本頁 panel
      const popBtn = panel.querySelector('.gm-popout');
      if (popBtn) popBtn.addEventListener('click', () => {{
        const cid = popBtn.dataset.convId;
        if (!cid) return;
        const w = window.open('/admin/conversations/' + cid + '?focus=1',
          'conv_' + cid, 'width=820,height=740,resizable=yes,scrollbars=yes');
        if (w) w.focus();
        // 關閉本頁 panel 避免重複
        const cb = panel.querySelector('.gm-close');
        if (cb) cb.click();
      }});
      const closeBtn = panel.querySelector('.gm-close');
      if (closeBtn) closeBtn.addEventListener('click', () => {{
        if (isDrawer) {{
          panel.classList.remove('gm-open');
          const bd = document.getElementById('gm-conv-drawer-backdrop');
          if (bd) bd.classList.remove('gm-open');
        }} else {{
          panel.innerHTML = "<div class='gm-conv-panel-placeholder'>點左邊任一列顧客，右側就會顯示對話詳情。</div>";
          split.classList.remove('gm-focus');
        }}
        rows.forEach((r) => r.classList.remove('gm-selected'));
        try {{ history.replaceState(null, '', location.pathname + location.search); }} catch (e) {{}}
      }});
    }} catch (e) {{
      panel.innerHTML = "<div class='gm-conv-panel-placeholder'>載入失敗，請重試或改用「查看」直接開新頁。</div>";
    }}
  }};
  // 列 click 開啟（整列可點，但真正連結仍可用）
  split.addEventListener('click', (ev) => {{
    const link = ev.target.closest('.js-open-conv');
    if (link) {{
      const cid = link.dataset.convId;
      if (cid) {{ ev.preventDefault(); load(cid, true); }}
      return;
    }}
    const row = ev.target.closest('.js-conv-row');
    if (row && !ev.target.closest('a')) {{
      const cid = row.dataset.convId;
      if (cid) {{ ev.preventDefault(); load(cid, true); }}
    }}
  }});
  // 初始化：讀 hash #conv-<id> 自動載入；沒指定時自動開第一列 split pane
  // 2026-10-29 團隊 十一追：進頁即呈現 split pane 效果（像 Gmail 預設開啟最新信）
  const m = (location.hash || '').match(/^#conv-(\\d+)$/);
  if (m) {{
    load(m[1], false);
  }} else {{
    const firstRow = split.querySelector('.js-conv-row[data-conv-id]');
    if (firstRow && firstRow.dataset.convId) load(firstRow.dataset.convId, true);
  }}
  // 瀏覽器 Back/Forward：hash change 時重新 load
  window.addEventListener('hashchange', () => {{
    const m2 = (location.hash || '').match(/^#conv-(\\d+)$/);
    if (m2) load(m2[1], false);
  }});
  // 2026-10-28 團隊 延伸：Gmail 式鍵盤導航——j/k/↓/↑ 切下/上一列、enter 開啟、Esc 關 panel。
  // 不干擾一般打字（輸入框、textarea 聚焦時 skip）。
  document.addEventListener('keydown', (ev) => {{
    const tag = (ev.target && ev.target.tagName) || '';
    if (tag === 'INPUT' || tag === 'TEXTAREA' || ev.target.isContentEditable) return;
    if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
    const rowList = Array.from(split.querySelectorAll('.js-conv-row'));
    if (!rowList.length) return;
    let idx = rowList.findIndex((r) => r.classList.contains('gm-selected'));
    const nextIdx = (() => {{
      switch (ev.key) {{
        case 'j': case 'ArrowDown': return Math.min(rowList.length - 1, idx < 0 ? 0 : idx + 1);
        case 'k': case 'ArrowUp':   return Math.max(0, idx < 0 ? 0 : idx - 1);
        default: return null;
      }}
    }})();
    if (nextIdx !== null) {{
      ev.preventDefault();
      const target = rowList[nextIdx];
      if (target) {{
        target.scrollIntoView({{block:'nearest', behavior:'smooth'}});
        load(target.dataset.convId, true);
      }}
      return;
    }}
    if (ev.key === 'Escape' && split.classList.contains('gm-focus')) {{
      ev.preventDefault();
      const closeBtn = panel.querySelector('.gm-close');
      if (closeBtn) closeBtn.click();
    }}
    // G5 ? 鍵顯示快捷鍵說明
    if (ev.key === '?' || (ev.shiftKey && ev.key === '/')) {{
      ev.preventDefault();
      let modal = document.getElementById('gm-help-modal');
      if (!modal) {{
        modal = document.createElement('div');
        modal.id = 'gm-help-modal';
        modal.className = 'gm-help-modal';
        modal.innerHTML = '<div><h3>鍵盤快捷鍵</h3><dl>'
          + '<dt>j / ↓</dt><dd>下一列顧客</dd>'
          + '<dt>k / ↑</dt><dd>上一列顧客</dd>'
          + '<dt>Esc</dt><dd>關閉詳情面板</dd>'
          + '<dt>?</dt><dd>本說明</dd>'
          + '</dl><p class="muted">在輸入框內時快捷鍵自動停用。</p>'
          + '<button type="button" class="ghost" id="gm-help-close">知道了</button></div>';
        document.body.appendChild(modal);
        modal.addEventListener('click', (e) => {{ if (e.target === modal || e.target.id === 'gm-help-close') modal.classList.remove('gm-open'); }});
      }}
      modal.classList.toggle('gm-open');
    }}
  }});
}};
// 2026-10-28 團隊 #19 C：側欄收合/展開手動切換；寬視窗預設展開、
// 窄視窗 (<1400px) 由 CSS 自動收合；手動選擇存 localStorage、下次沿用。
const initSidebarToggle = () => {{
  const btn = document.getElementById('nav-toggle');
  const shell = document.querySelector('.shell');
  if (!btn || !shell) return;
  const KEY = 'csbot_sidebar_mode';  // 'open' | 'collapsed' | null (auto by viewport)
  const apply = (mode) => {{
    shell.classList.toggle('sidebar-collapsed', mode === 'collapsed');
    shell.classList.toggle('sidebar-force-open', mode === 'open');
    btn.setAttribute('aria-expanded', mode === 'collapsed' ? 'false' : 'true');
  }};
  try {{ apply(localStorage.getItem(KEY)); }} catch (e) {{}}
  btn.addEventListener('click', () => {{
    const wide = window.innerWidth > 1400;
    const curr = shell.classList.contains('sidebar-collapsed') ||
      (!shell.classList.contains('sidebar-force-open') && !wide) ? 'collapsed' : 'open';
    const next = curr === 'collapsed' ? 'open' : 'collapsed';
    apply(next);
    try {{ localStorage.setItem(KEY, next); }} catch (e) {{}}
  }});
}};
const initConversationReply = () => {{
  document.querySelectorAll('.conversation-thread').forEach((thread) => {{
    thread.scrollTop = thread.scrollHeight;
  }});
  // 2026-10-28 團隊 #13：右欄完整對話紀錄載入後自動捲到最新（最新內容在底部）。
  document.querySelectorAll('.handoff-transcript').forEach((box) => {{
    box.scrollTop = box.scrollHeight;
  }});
  document.querySelectorAll('.conversation-composer[data-takeover-owner]').forEach((form) => {{
    form.addEventListener('submit', (event) => {{
      const field = form.querySelector('input[name="takeover"]');
      if (!field || field.value === '1') return;
      const owner = form.dataset.takeoverOwner || '其他客服';
      const confirmed = window.confirm(
        `目前由 ${{owner}} 處理。繼續送出會轉由你接手並留下紀錄，確定繼續嗎？`);
      if (!confirmed) {{ event.preventDefault(); return; }}
      field.value = '1';
    }});
  }});
}};
// 送出的表單按一次就鎖住（2026-09-11 團隊 回報「核准發布」跳 REQUEST_NOT_PENDING：
// 第一次其實已經發布成功，錯的是第二次送出）。只管 POST——搜尋、篩選照常。
// 被 confirm() 取消或由頁面自己用 fetch 處理的（defaultPrevented）不鎖；
// 鎖按鈕放到下一拍，按鈕本身的 name/value 才來得及進送出的資料。
// 從上一頁回來（bfcache）時解鎖，不然整頁按鈕會一直是灰的。
const guardDoubleSubmit = () => {{
  document.addEventListener('submit', (e) => {{
    const form = e.target;
    if (e.defaultPrevented || (form.method || '').toLowerCase() !== 'post') return;
    if (form.dataset.submitting) {{ e.preventDefault(); return; }}
    form.dataset.submitting = '1';
    setTimeout(() => form.querySelectorAll('button, input[type=submit]').forEach((b) => {{
      if ((!b.type || b.type === 'submit') && !b.disabled) {{ b.disabled = true; b.dataset.locked = '1'; }}
    }}), 0);
  }});
  window.addEventListener('pageshow', () => document.querySelectorAll('form[data-submitting]').forEach((f) => {{
    delete f.dataset.submitting;
    f.querySelectorAll('[data-locked]').forEach((b) => {{ b.disabled = false; delete b.dataset.locked; }});
  }}));
}};
// 2026-11-04 團隊：對話紀錄開著時每 15 秒輪詢刷新 thread 區。
// 條件（全部成立才跑）：
//   - 頁面可見（visibilityState === 'visible'）：切分頁或縮到背景時不消耗伺服器
//   - session 未過期（csbotSessionOver false）
//   - DOM 有 .conversation-thread[data-conv-id]：panel 真的打開才刷
// 差異偵測：比對 server fragment 的最後一個 article[data-msg-id] 與目前 DOM 的最後一個。
//   相同 → 什麼都不動（避免不必要的 DOM 擾動、也不會打斷使用者打字）。
//   不同 → 替換整個 .conversation-thread.innerHTML + 捲到最底；composer textarea
//           草稿保留（因為只替換 thread 區，composer 不在裡面）。
// 失敗（網路、401）→ 靜默 skip 這輪、下一輪再試；401 跑 csbotSessionExpired 停輪詢。
const CSBOT_CONV_REFRESH_MS = 15000;
let csbotConvRefreshTimer = null;
async function csbotConvRefreshTick() {{
  if (typeof csbotSessionOver !== 'undefined' && csbotSessionOver) return;
  if (document.visibilityState !== 'visible') return;
  const thread = document.querySelector('.conversation-thread[data-conv-id]');
  if (!thread) return;
  const cid = thread.getAttribute('data-conv-id');
  if (!cid) return;
  const lastLocal = thread.querySelector('.conversation-message[data-msg-id]:last-child');
  const lastLocalId = lastLocal ? lastLocal.getAttribute('data-msg-id') : '';
  try {{
    const resp = await fetch('/admin/conversations/' + encodeURIComponent(cid) + '?partial=1', {{
      credentials: 'same-origin', headers: {{'Accept': 'text/html'}}, cache: 'no-store',
    }});
    if (resp.status === 401) {{
      if (typeof csbotSessionExpired === 'function') csbotSessionExpired();
      return;
    }}
    if (!resp.ok) return;
    const html = await resp.text();
    const tmp = document.createElement('div');
    tmp.innerHTML = html;
    const newThread = tmp.querySelector('.conversation-thread[data-conv-id="' + cid + '"]');
    if (!newThread) return;
    const lastRemote = newThread.querySelector('.conversation-message[data-msg-id]:last-child');
    const lastRemoteId = lastRemote ? lastRemote.getAttribute('data-msg-id') : '';
    if (lastRemoteId && lastRemoteId !== lastLocalId) {{
      thread.innerHTML = newThread.innerHTML;
      thread.scrollTop = thread.scrollHeight;
    }}
  }} catch (e) {{ /* 網路錯誤：靜默 skip，下輪再試 */ }}
}}
const initConversationAutoRefresh = () => {{
  if (csbotConvRefreshTimer) clearInterval(csbotConvRefreshTimer);
  csbotConvRefreshTimer = setInterval(csbotConvRefreshTick, CSBOT_CONV_REFRESH_MS);
  // 切回前景立刻刷一次，不用等下一個 15 秒滿才看到
  document.addEventListener('visibilitychange', () => {{
    if (document.visibilityState === 'visible') csbotConvRefreshTick();
  }});
}};

// 2026-11-04 團隊：對話詳情加了工單的「快捷回覆」與「⮪ 引用原始問題」。
// 用 document-level event delegation，整頁開或 split pane AJAX 塞進來都能用；
// 這段也跟 workbench 的 `.quick-reply` 貼字行為對齊（參考 line 5949 附近）。
const initConversationToolDelegation = () => {{
  if (document._csbotConvToolDelegated) return;
  document._csbotConvToolDelegated = true;
  document.addEventListener('click', (ev) => {{
    const qr = ev.target.closest('.conversation-composer .quick-reply');
    if (qr) {{
      const form = qr.closest('form');
      const box = form ? form.querySelector('textarea[name="message"]') : null;
      if (!box) return;
      const text = qr.getAttribute('data-template') || '';
      box.value = box.value ? (box.value.trimEnd() + '\\n' + text) : text;
      box.focus();
      return;
    }}
    const qp = ev.target.closest('.conversation-composer .wb-quote');
    if (qp) {{
      ev.preventDefault();
      const form = qp.closest('form');
      const box = form ? form.querySelector('textarea[name="message"]') : null;
      if (!box) return;
      const quote = qp.getAttribute('data-quote') || '';
      box.value = (quote ? '（引用）' + quote + '\\n\\n' : '') + box.value;
      box.focus();
    }}
  }});
}};
if (document.readyState === 'loading') {{
  document.addEventListener('DOMContentLoaded', initNavToggle);
  document.addEventListener('DOMContentLoaded', initSidebarToggle);
  document.addEventListener('DOMContentLoaded', keepNavScroll);
  document.addEventListener('DOMContentLoaded', initConversationReply);
  document.addEventListener('DOMContentLoaded', initConvSplitPane);
  document.addEventListener('DOMContentLoaded', initConversationToolDelegation);
  document.addEventListener('DOMContentLoaded', initConversationAutoRefresh);
  document.addEventListener('DOMContentLoaded', guardDoubleSubmit);
}} else {{
  initNavToggle(); initSidebarToggle(); keepNavScroll();
  initConversationReply(); initConvSplitPane(); initConversationToolDelegation();
  initConversationAutoRefresh(); guardDoubleSubmit();
}}
// 2026-10-30 團隊 十八追 C3+C5：icon-only 元素自動把 aria-label 複製到 title，
// 滑鼠 hover 就有原生 tooltip，不用改 render 多處。
function initIconTitles() {{
  document.querySelectorAll('[aria-label]:not([title])').forEach(function(el) {{
    var txt = el.textContent && el.textContent.trim();
    if (!txt || txt.length < 3) el.title = el.getAttribute('aria-label');
  }});
}}
if (document.readyState === 'loading') {{
  document.addEventListener('DOMContentLoaded', initIconTitles);
}} else {{ initIconTitles(); }}
</script></head><body{body_class}>
<div class="shell">
<aside class="sidebar" id="admin-nav">
  <a href="/admin" class="brand"><b>CS Bot Admin</b><span>UT</span></a>
  <a href="/admin" class="nav-home">Overview</a>
  <nav class="nav-groups" aria-label="Admin features">{_nav_html()}</nav>
</aside>
<div class="shell-main">
<header>
  <button type="button" class="nav-toggle" id="nav-toggle"
          aria-expanded="true" aria-controls="admin-nav" aria-label="Feature menu" title="Feature menu">☰</button>
  <label class="topbar-pick" style="margin:0"><span class="muted">Service brand</span><select id="agent-tenant-select" aria-label="Service brand"><option value="">Select…</option></select></label>
  <!-- 2026-10-28 團隊 G4：topbar 置中大搜尋框（Gmail 式）、Enter 跳到 /admin/customers?q=xxx -->
  <form class="topbar-search" method="get" action="/admin/customers" role="search" style="margin:0 var(--s3);flex:1 1 240px;max-width:520px">
    <input type="search" name="q" placeholder="搜尋顧客、電話、Email、工單…" aria-label="全站搜尋"
           style="width:100%;padding:6px 12px;border-radius:999px;background:var(--panel-3);border:1px solid var(--line);font-size:var(--fs-sm)">
  </form>
  <label class="topbar-pick" style="margin:0 0 0 auto"><span class="muted">客服狀態</span><select id="agent-presence-select" aria-label="客服狀態" style="width:auto"><option value="online">在線</option><option value="busy">忙碌</option><option value="offline">離線</option></select></label>
  <!-- 預設畫成靜音。JS 一載入就會依 localStorage 改成正確狀態，
       先畫 🔔 等於在還沒讀到設定前先騙使用者「你聽得到」。 -->
  <button type="button" id="alert-sound-toggle" aria-pressed="false"
          aria-label="轉真人提醒音已關閉，點一下開啟" title="轉真人提醒音">🔕</button>
  <span id="agent-presence-status" class="pill" role="status" aria-live="polite">尚未回報</span>
  {_who_html()}
</header>
<div class="notice warn" id="csbot-session-expired" role="alert" hidden>
  <b>登入已過期，請重新登入。</b>
  這一頁已停止自動更新：工單數與客服狀態不再刷新，頁面上其他的數字與清單停在過期前那一刻。
  <a href="/admin/login">前往登入頁</a>（這裡不會自動跳轉，您正在填的內容不會不見）
</div>
<main class="admin-page">{body}</main>
</div>
</div>
</body></html>""")


def _login_page(msg: str = "") -> HTMLResponse:
    hint = "" if settings.admin_token else (
        '<p class="pill warn">尚未設定 ADMIN_TOKEN，後台目前完全停用。'
        '請在 .env 加入 ADMIN_TOKEN 後重啟服務。</p>')
    return HTMLResponse(f"""<!doctype html><html lang="zh-Hant"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>登入｜客服後台</title><style>{CSS}</style></head><body><main>
<div class="card" style="max-width:380px;margin:80px auto">
<h2>客服機器人後台</h2>{hint}
{f'<p class="pill warn">{html.escape(msg)}</p>' if msg else ''}
<form method="post" action="/admin/login">
<label><span>帳號</span><input name="username" autocomplete="username" autofocus></label>
<label><span>密碼</span><input type="password" name="password" autocomplete="current-password"></label>
<p class="muted">個別帳號尚未建立時，可使用下方緊急管理密碼。</p>
<label><span>緊急管理密碼</span><input type="password" name="token"></label>
<button>登入</button></form></div></main>
<script>
// 換人接班時把上一位客服的「已讀水位」清掉。
//
// csbot-handoff-seen-id-品牌 存在 localStorage，仍不綁使用者。
// 客服共用一台工作站是常態：第二位登入後若繼承第一位的已讀水位，
// 舊積壓連接班視覺提醒都沒有。清除後待處理數量與接班提示可見；
// 舊積壓刻意不發聲，只有最近 120 秒的新單才發聲，避免接班時被歷史單吵到。
//
// 為什麼在登入頁清而不是用 session id 當 key：agent session 的 cookie 是 httponly，
// JavaScript 讀不到；把它改成可讀等於為了方便削弱安全性。
// 而「會看到登入頁」本身就代表上一段工作階段已經結束（登出、逾時、或換人），
// 這正是該重置的時機。
//
// 提示音開關（csbot-alert-enabled）刻意不清：那是這台機器的偏好設定，
// 不是某個人的閱讀進度，接班的人也會想要有聲音。
try {{
  for (let i = localStorage.length - 1; i >= 0; i--) {{
    const key = localStorage.key(i) || '';
    if (key.startsWith('csbot-handoff-seen-id-') ||
        key.startsWith('csbot-my-assigned-seen-')) localStorage.removeItem(key);
  }}
  localStorage.removeItem('csbot-handoff-seen-id');
  localStorage.removeItem('csbot-my-assigned-seen');
  localStorage.removeItem('csbot-alert-spoken-id');
  localStorage.removeItem('csbot-alert-last-beep');
  localStorage.removeItem('csbot-alert-spoken-assigned');
  localStorage.removeItem('csbot-alert-last-assigned-beep');
  localStorage.removeItem('csbot-agent-status');
  localStorage.removeItem('csbot-agent-tenant');
}} catch (_) {{}}
</script>
</body></html>""")


def _change_password_page(msg: str = "", *, error: bool = False) -> HTMLResponse:
    klass = "pill warn" if error else "pill ok"
    notice = f'<p class="{klass}">{html.escape(msg)}</p>' if msg else ""
    return _private_page("首次修改密碼", f"""
<div class="card" style="max-width:520px;margin:40px auto">
<h2>請先設定自己的正式密碼</h2>
<p class="muted">這一步是為了避免臨時密碼一直被使用。新密碼至少 12 個字，設定完成後會重新登入。</p>
{notice}
<form method="post" action="/admin/change-password">
<label><span>新密碼</span><input type="password" name="password" minlength="12" required autocomplete="new-password"></label>
<label><span>再次輸入新密碼</span><input type="password" name="password_confirm" minlength="12" required autocomplete="new-password"></label>
<button>設定正式密碼</button>
<a class="ghost" href="/admin/logout">取消並登出</a>
</form></div>""")


def _invite_page(token: str, *, display_name: str = "", username: str = "",
                 msg: str = "", error: bool = False) -> HTMLResponse:
    klass = "pill warn" if error else "pill ok"
    notice = f'<p class="{klass}">{html.escape(msg)}</p>' if msg else ""
    who = html.escape(display_name or username or "受邀人員")
    return HTMLResponse(f"""<!doctype html><html lang="zh-Hant"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>設定密碼｜客服後台</title><style>{CSS}</style></head><body><main>
<div class="card" style="max-width:520px;margin:80px auto">
<h2>設定客服後台密碼</h2>
<p class="muted">{who} 您好，請設定自己的正式密碼。邀請連結只能使用一次，完成後原連結會失效。</p>
{notice}
<form method="post" action="/admin/invite/{html.escape(token)}">
<label><span>新密碼</span><input type="password" name="password" minlength="12" required autocomplete="new-password"></label>
<label><span>再次輸入新密碼</span><input type="password" name="password_confirm" minlength="12" required autocomplete="new-password"></label>
<button>完成設定</button>
</form></div></main></body></html>""")


# 登入失敗節流：同一 IP 連續失敗就鎖一段時間。
# 存記憶體即可——重啟服務等於解鎖，而這對單機內部工具是可接受的取捨；
# 真正的防線是 ADMIN_TOKEN 本身夠長，這裡只是讓暴力猜測變得不划算。
_FAILS: dict[str, tuple[int, float]] = {}
_MAX_FAILS = 5
_LOCK_SECONDS = 300


def _throttled(ip: str) -> int:
    """回傳還要等幾秒；0 表示可以嘗試。"""
    count, until = _FAILS.get(ip, (0, 0.0))
    if count >= _MAX_FAILS and time.time() < until:
        return int(until - time.time())
    return 0


@router.get("/login")
async def login_page() -> HTMLResponse:
    """直接 GET /admin/login 時顯示登入表單。

    POST handler 的設計本意是接 <form action="/admin/login">，但使用者
    把 /admin/login 收進書籤或從瀏覽器歷史自動補全直接 GET 時，會撞
    FastAPI 預設 405 回 `{"detail":"Method Not Allowed"}`——Chrome 直接
    顯示那串 JSON，使用者讀起來像「服務掛了」（團隊 2026-10-14 回報）。
    補 GET 直接回登入頁，與 /admin 未登入時相同。POST 契約零變更。
    """
    return _login_page()


@router.post("/login")
async def login(request: Request, token: str = Form(""), username: str = Form(""),
                password: str = Form("")):
    ip = request.client.host if request.client else "?"
    wait = _throttled(ip)
    if wait:
        logger.warning("後台登入被節流 ip=%s 還需 %d 秒", ip, wait)
        return _login_page(f"嘗試次數過多，請於 {wait} 秒後再試")

    actor = None
    cookie_value = token
    if token and settings.admin_token and secrets.compare_digest(token, settings.admin_token):
        actor = actor_from_token(token)
    elif username.strip() and password:
        actor = await admin_auth.authenticate(request.app.state.pool, username, password)
        if actor:
            cookie_value = admin_auth.new_session(actor)
            await admin_auth.persist_session(request.app.state.pool, cookie_value, actor)
    if actor is None:
        count = _FAILS.get(ip, (0, 0.0))[0] + 1
        _FAILS[ip] = (count, time.time() + _LOCK_SECONDS)
        logger.warning("後台登入失敗 ip=%s（第 %d 次）", ip, count)
        left = _MAX_FAILS - count
        msg = "密碼錯誤" + (f"，再錯 {left} 次將鎖定 5 分鐘" if 0 < left <= 2 else "")
        return _login_page(msg)

    _FAILS.pop(ip, None)
    target = "/admin/change-password" if actor.must_change_password and not actor.bootstrap else "/admin"
    resp = RedirectResponse(target, status_code=303)
    # httponly + samesite：後台 cookie 不該被前端腳本或跨站請求拿到
    secure_cookie = cookie_secure()   # 沒設公開網址也算正式（Secure），只有 loopback http 的本機開發才不加
    resp.set_cookie(COOKIE, cookie_value, httponly=True, secure=secure_cookie,
                    samesite="strict", max_age=86400)
    resp.set_cookie(AGENT_COOKIE, str(uuid4()), httponly=True, secure=secure_cookie,
                    samesite="strict", max_age=86400)
    return resp


def _feature_name(path: str) -> str:
    """稽核紀錄裡的路徑 → 功能表上的名稱（找最長的前綴）。對不到就原樣顯示。"""
    best = ("", "")
    for _group, items in ADMIN_FEATURES:
        for name, _d, h, _r in items:
            if (path == h or path.startswith(h.rstrip("/") + "/")) and len(h) > len(best[0]):
                best = (h, name)
    return best[1] or path


# 在線心跳每 30 秒一筆，不排除的話 30 筆「最近操作」全是它，真正按過的儲存看不到。
# 邀請／重設連結的路徑本身就是權杖，印在畫面上等於把鑰匙貼在牆上——即使已經用過。
_SECRET_PATH = re.compile(r"^(/admin/(?:invite|reset-password|password-reset)/)[^/?#]+")


def _op_path(path: str) -> str:
    return _SECRET_PATH.sub(lambda m: m.group(1) + "…", path or "")


def _op_result(code) -> str:
    return "成功" if (code or 0) < 400 else f"失敗（{code}）"


_ME_PRESENCE = {"online": "在線", "busy": "忙碌", "offline": "離線"}
# 角色旁邊那句話回答「我能做什麼」。今天的誤會就是從「以為自己是總管理者」開始的。
_ME_ROLE_CAN = {
    "admin": "可跨品牌管理、開帳號、設定品牌與服務",
    "supervisor": "可管理被授權的品牌、審核發布回答；不能進品牌設定與帳號管理",
    "agent": "可接手與回覆工單、提出回答修訂",
}

_ME_ACTIONS = {"claim": "接手", "reply": "回覆", "note": "注記", "reassign": "改派",
               "escalate": "升級", "resolve": "結案", "created": "建立"}


@router.get("/me", response_class=HTMLResponse)
async def my_account(request: Request, csbot_admin: str | None = Cookie(default=None)):
    """我的帳號：登入身份、設定、工作記錄、目前工作進度。

    團隊 2026-09-10：「要有登入人員身份、設定、工作記錄、目前工作進度。」
    起因是他用 uttec.agent1 登入、以為自己是總管理者，撞到 ROLE_FORBIDDEN——
    **後台沒有任何一頁告訴你「你是誰、能做什麼」**。

    只看自己的東西：稽核用 user_id 比對，工單事件用顯示名稱比對
    （事件表記的就是登入者的顯示名稱，見 presence_heartbeat），而且限在自己能服務的品牌內。
    """
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _login_page()
    pool = request.app.state.pool
    tenants = request.app.state.tenants.all()
    allowed_ids = [t.id for t in tenants if _allowed(actor, t.id)]
    my_name = actor.display_name or actor.username or "客服人員"
    tw_midnight = datetime.now(timezone(timedelta(hours=8))).replace(hour=0, minute=0, second=0, microsecond=0)
    async with pool.acquire() as conn:
        # 客服基本資料（團隊 2026-09-10「客服基本資料 剛說的請加」）。
        # 緊急管理員沒有帳號列，user_id 是 None——那一格顯示「系統救援權杖」而不是空白。
        profile = await conn.fetchrow(
            "SELECT created_at, last_login_at, is_active FROM admin_users WHERE id=$1",
            actor.user_id) if actor.user_id is not None else None
        # 2026-09-11 起（sql/041，刀 B）事件、在線、接手人都記帳號 ID：有 ID 的列用 ID 比對，
        # 沒有 ID 的舊列（部署前寫的、或緊急救援權杖）才退回比名字。
        # 同名提醒留著：它現在只針對「舊列」有意義，但看的人分不出哪些數字來自舊列。
        namesakes = await conn.fetchval(
            "SELECT count(*) FROM admin_users WHERE display_name=$1 AND is_active"
            " AND id IS DISTINCT FROM $2", my_name, actor.user_id)
        # 客服狀態看的是「現在」：超過心跳有效期的舊列不算，不然關掉分頁的人永遠顯示在線。
        presence = await conn.fetchrow("""
            SELECT p.status, p.last_seen_at, t.name AS brand
              FROM agent_presence p JOIN tenants t ON t.id = p.tenant_id
             WHERE (p.user_id = $4 OR (p.user_id IS NULL AND p.display_name = $1))
               AND p.tenant_id = ANY($2::int[])
               AND p.last_seen_at > NOW() - make_interval(secs => $3)
             ORDER BY p.last_seen_at DESC LIMIT 1""",
            my_name, allowed_ids, service_hours_model.PRESENCE_TTL_SECONDS, actor.user_id)
        progress = await conn.fetchrow("""
            SELECT count(*) FILTER (WHERE h.resolved_at IS NULL
                                      AND (h.assigned_user_id = $3
                                           OR (h.assigned_user_id IS NULL AND h.assigned_agent_name = $2))) AS mine_open,
                   count(*) FILTER (WHERE h.resolved_at IS NULL AND h.assigned_session_id IS NULL) AS waiting
              FROM handoffs h JOIN conversations c ON c.id = h.conversation_id
             WHERE c.tenant_id = ANY($1::int[])""", allowed_ids, my_name, actor.user_id)
        today = await conn.fetch("""
            SELECT e.kind, count(*) AS n
              FROM handoff_events e JOIN handoffs h ON h.id = e.handoff_id
              JOIN conversations c ON c.id = h.conversation_id
             WHERE (e.actor_user_id = $4 OR (e.actor_user_id IS NULL AND e.actor = $2))
               AND e.at >= $3 AND c.tenant_id = ANY($1::int[])
             GROUP BY e.kind""", allowed_ids, my_name, tw_midnight, actor.user_id)
        work = await conn.fetch("""
            SELECT e.at, e.kind, e.handoff_id, c.id AS conversation_id, t.name AS brand
              FROM handoff_events e JOIN handoffs h ON h.id = e.handoff_id
              JOIN conversations c ON c.id = h.conversation_id
              JOIN tenants t ON t.id = c.tenant_id
             WHERE (e.actor_user_id = $3 OR (e.actor_user_id IS NULL AND e.actor = $2))
               AND c.tenant_id = ANY($1::int[])
             ORDER BY e.at DESC LIMIT 30""", allowed_ids, my_name, actor.user_id)
        ops = await conn.fetch("""
            SELECT created_at, action, path, status_code FROM admin_audit_logs
             WHERE user_id = $1 AND path <> '/admin/presence/heartbeat'
             ORDER BY created_at DESC LIMIT 30""", actor.user_id) \
            if actor.user_id is not None else []

    role_label = OVERVIEW_ROLE_LABELS.get(actor.role, actor.role)
    brands = ("全部品牌（總管理者）" if actor.role == "admin"
              else "、".join(html.escape(t.name) for t in tenants if t.id in allowed_ids)
              or "尚未授權任何品牌")
    counts = {r["kind"]: r["n"] for r in today}
    stats = (
        "<div class='stats'>"
        f"<div class='stat'><b>{progress['mine_open'] if progress else 0}</b><span>我手上未結案</span></div>"
        f"<div class='stat'><b>{progress['waiting'] if progress else 0}</b><span>等待接手（我的品牌）</span></div>"
        f"<div class='stat'><b>{counts.get('claim', 0)}</b><span>今天接手</span></div>"
        f"<div class='stat'><b>{counts.get('reply', 0)}</b><span>今天回覆</span></div>"
        f"<div class='stat'><b>{counts.get('resolve', 0)}</b><span>今天結案</span></div>"
        "</div>")
    work_rows = "".join(
        f"<tr><td>{_tw_time(r['at'])}</td><td>{html.escape(r['brand'])}</td>"
        f"<td>{_ME_ACTIONS.get(r['kind'], html.escape(r['kind']))}</td>"
        f"<td><a href='/admin/conversations/{r['conversation_id']}'>工單 #{r['handoff_id']}</a></td></tr>"
        for r in work) or ("<tr><td colspan='4'><div class='empty'><b>還沒有你處理過的工單</b>"
                           "<span>接手、回覆、結案都會記在這裡。"
                           "到 <a href='/admin/handoffs'>轉真人工單</a> 接手第一件。</span></div></td></tr>")
    op_rows = "".join(
        f"<tr><td>{_tw_time(r['created_at'])}</td><td>{html.escape(_feature_name(_op_path(r['path'])))}</td>"
        f"<td class='muted'>{html.escape(r['action'])} {html.escape(_op_path(r['path']))}</td>"
        f"<td>{_op_result(r['status_code'])}</td></tr>"
        for r in ops) or ("<tr><td colspan='4'><div class='empty'><b>還沒有後台操作紀錄</b>"
                          "<span>這裡記的是你按過的「儲存、送出、核准」等動作，瀏覽頁面不算。"
                          "例如到 <a href='/admin/handoffs'>轉真人工單</a> 接手或回覆一件，"
                          "就會出現在這裡。</span></div></td></tr>")
    settings_links = (
        "<a class='ghost' href='/admin/change-password'>修改密碼</a> "
        if not actor.bootstrap and actor.user_id is not None else "")
    if presence is not None:
        state = _ME_PRESENCE.get(presence["status"], html.escape(presence["status"]))
        presence_text = f"{state}（{html.escape(presence['brand'])}，{_tw_time(presence['last_seen_at'])} 回報）"
    else:
        presence_text = "離線（這個帳號目前沒有開著工作台）"
    if actor.user_id is None:
        created_text = last_login_text = "系統救援權杖，沒有帳號紀錄"
        active_text = "—"
    else:
        created_text = _tw_time(profile["created_at"]) if profile and profile["created_at"] else "—"
        last_login_text = (_tw_time(profile["last_login_at"])
                           if profile and profile["last_login_at"] else "沒有紀錄")
        active_text = "啟用中" if profile and profile["is_active"] else "已停用"
    profile_rows = "".join(
        f"<tr><th style='width:9em'>{label}</th><td>{value}</td></tr>" for label, value in (
            ("姓名／顯示名稱", f"<b>{html.escape(my_name)}</b>"),
            ("登入帳號", html.escape(actor.username)),
            ("角色", f"<span class='role-pill'>{html.escape(role_label)}</span>　"
                     f"<span class='muted'>{_ME_ROLE_CAN.get(actor.role, '')}</span>"),
            ("可服務的品牌", brands),
            ("帳號狀態", active_text),
            ("建立日期", created_text),
            ("上次登入", last_login_text),
            ("目前客服狀態", presence_text),
        ))
    namesake_warning = (
        f"<p class='pill wait'>另有 {namesakes} 個帳號也叫「{html.escape(my_name)}」，"
        f"上面的數字可能混了他們的。請總管理者在「帳號與稽核」把名字改成不重複。</p>"
        if namesakes else "")
    # 2026-10-28 團隊 要「左右兩面濃縮集中」：
    # 左欄＝個人固定資料（基本資料 + 設定），右欄＝活動紀錄（進度 + 工作/後台記錄）。
    # 2026-10-28 團隊 六追：砍 h1「我的帳號」頁首（頂列已有 title）、上下再壓。
    body = f"""<div class="me-split">
<div class="me-col-left">
<div class="card"><h2>客服基本資料</h2>
<table class="me-profile-table">{profile_rows}</table>
<p class="muted" style="font-size:var(--fs-xs);margin:4px 0 0">姓名、角色與可服務品牌由總管理者在「帳號與稽核」設定。</p></div>
<div class="card"><h2>設定</h2>
<p>{settings_links}<a class='ghost' href='/admin/logout'>登出</a></p></div>
</div>
<div class="me-col-right">
<div class="card"><h2>目前工作進度</h2>{stats}
<p class="muted" style="font-size:var(--fs-xs);margin:4px 0 0">進度依你的帳號比對；2026-09-11 以前舊紀錄依顯示名稱「{html.escape(my_name)}」比對。</p>{namesake_warning}</div>
<div class="card"><h2>工作記錄（最近 30 筆工單動作）</h2>
<table><tr><th>時間</th><th>品牌</th><th>動作</th><th>工單</th></tr>{work_rows}</table></div>
<div class="card"><h2>後台操作記錄（你自己的，最近 30 筆）</h2>
<table><tr><th>時間</th><th>功能</th><th>請求</th><th>結果</th></tr>{op_rows}</table></div>
</div>
</div>"""
    return _private_page("我的帳號", body)


@router.get("/change-password", response_class=HTMLResponse)
async def change_password_page(csbot_admin: str | None = Cookie(default=None)):
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _login_page()
    if actor.bootstrap or actor.user_id is None:
        return RedirectResponse("/admin", status_code=303)
    return _change_password_page()


@router.post("/change-password")
async def change_password(request: Request, password: str = Form(...), password_confirm: str = Form(...),
                          csbot_admin: str | None = Cookie(default=None)):
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _login_page()
    if actor.bootstrap or actor.user_id is None:
        return RedirectResponse("/admin", status_code=303)
    if password != password_confirm:
        return _change_password_page("兩次密碼不一致，請再輸入一次。", error=True)
    try:
        await admin_auth.change_own_password(request.app.state.pool, actor.user_id, password)
    except ValueError as exc:
        return _change_password_page(str(exc), error=True)
    fresh_actor = admin_auth.Actor(actor.user_id, actor.username, actor.display_name, actor.role,
                                   actor.tenant_ids, actor.bootstrap, False)
    cookie_value = admin_auth.new_session(fresh_actor)
    await admin_auth.persist_session(request.app.state.pool, cookie_value, fresh_actor)
    resp = RedirectResponse("/admin", status_code=303)
    secure_cookie = cookie_secure()   # 沒設公開網址也算正式（Secure），只有 loopback http 的本機開發才不加
    resp.set_cookie(COOKIE, cookie_value, httponly=True, secure=secure_cookie,
                    samesite="strict", max_age=86400)
    return resp


@router.get("/invite/{token}", response_class=HTMLResponse)
async def invite_password_page(token: str, request: Request):
    row = await admin_auth.invite_summary(request.app.state.pool, token)
    if row is None or row["used_at"] is not None or row["expires_at"] <= datetime.now(timezone.utc):
        return _invite_page(token, msg="邀請連結已失效，請聯絡管理員重新產生。", error=True)
    return _invite_page(token, display_name=row["display_name"], username=row["username"])


@router.post("/invite/{token}")
async def invite_password_submit(token: str, request: Request,
                                 password: str = Form(...), password_confirm: str = Form(...)):
    if password != password_confirm:
        row = await admin_auth.invite_summary(request.app.state.pool, token)
        return _invite_page(token,
                            display_name=row["display_name"] if row else "",
                            username=row["username"] if row else "",
                            msg="兩次密碼不一致，請再輸入一次。",
                            error=True)
    try:
        username = await admin_auth.set_password_with_invite(request.app.state.pool, token, password)
    except ValueError:
        return _invite_page(token, msg="邀請連結已失效，請聯絡管理員重新產生。", error=True)
    return _login_page(f"{username} 的密碼已設定完成，請用新密碼登入。")


@router.get("/logout")
@router.post("/logout")
async def logout(request: Request, csbot_agent_session: str | None = Cookie(default=None)):
    # C1（Codex r4 Minor）：登出是會改狀態的 GET（撤 session、標離線、刪 cookie），不在中介層的 POST 閘內。
    # 保留 GET（頁首連結、書籤、可達性測試都指著它），但來源標頭**存在且跨站**時不登出、只導回後台：
    # 嵌在別人網頁裡的 <img>／<a> 帶的是那個站的 Referer 或 Origin。沒帶標頭的（手打網址、書籤）照舊。
    # POST 版走同一個處理器，受外層閘保護，之後頁首可改成表單。
    origin, referer = request.headers.get("origin"), request.headers.get("referer")
    foreign = ((origin is not None and (origin == "null" or not _origin_in(origin, trusted_origins(request))))
               or (origin is None and referer is not None and not _origin_in(referer, trusted_origins(request))))
    if foreign:
        logger.warning("CROSS_ORIGIN_LOGOUT ignored origin=%r referer=%r", origin, referer)
        return RedirectResponse("/admin", status_code=303)
    session = _agent_session(csbot_agent_session)
    if session:
        try:
            await request.app.state.store.mark_agent_offline(session)
        except Exception:
            logger.exception("登出時更新客服離線狀態失敗")
    resp = RedirectResponse("/admin", status_code=303)
    await admin_auth.revoke_session(request.app.state.pool, request.cookies.get(COOKIE))
    resp.delete_cookie(COOKIE)
    resp.delete_cookie(AGENT_COOKIE)
    return resp


def _agent_session(raw: str | None) -> UUID | None:
    try:
        return UUID(raw) if raw else None
    except ValueError:
        return None


@router.post("/presence/heartbeat")
async def presence_heartbeat(request: Request, status: str = Form("online"), tenant: str = Form(""),
                             csbot_admin: str | None = Cookie(default=None),
                             csbot_agent_session: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    session = _agent_session(csbot_agent_session)
    if csbot_agent_session and session is None:
        return JSONResponse({"code": "AGENT_SESSION_INVALID"}, status_code=401)
    session = session or uuid4()
    if status not in {"online", "busy", "offline"}:
        return JSONResponse({"code": "AGENT_STATUS_INVALID"}, status_code=422)
    selected = request.app.state.tenants.by_slug(tenant)
    if selected is None:
        return JSONResponse({"code": "AGENT_TENANT_INVALID"}, status_code=422)
    actor = actor_from_token(csbot_admin)
    if actor is None or not _allowed(actor, selected.id):
        return _forbidden()
    # 帶上登入者的真實姓名。2026-09-01 查資料庫：agent_presence 8 筆全部叫「客服人員」，
    # 因為這裡從來沒有把 actor 的名字傳進去，store 就一路用預設值。
    # 後果不只是難看：顧客收到的是「客服人員 已經接手您的問題」，
    # 工單上寫的是「已由 客服人員 接手」——誰負責這件事完全追不到人，
    # 交接、結案紀錄、每日統計全部失去意義。
    try:
        await request.app.state.store.heartbeat_agent(
            session, selected.id, status,
            display_name=(actor.display_name or actor.username or "客服人員"),
            user_id=actor.user_id)
    except ValueError as exc:
        # 這個工作階段已經是別人的：拒絕，不是 500（Codex r4）。前端收到 409 該重新取一個工作階段。
        if str(exc) == "AGENT_SESSION_MISMATCH":
            return JSONResponse({"code": "AGENT_SESSION_MISMATCH"}, status_code=409)
        raise
    from datetime import datetime, timezone
    resp = JSONResponse({"ok": True, "status": status,
                         "last_seen_at": datetime.now(timezone.utc).isoformat()})
    if not csbot_agent_session:
        # 讓部署前已登入的後台分頁平順升級，不必強迫重新輸入密碼。
        resp.set_cookie(AGENT_COOKIE, str(session), httponly=True,
                        secure=cookie_secure(),
                        samesite="strict", max_age=86400)
    return resp


@router.get("/presence/tenants")
async def presence_tenants(request: Request, csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    actor = actor_from_token(csbot_admin)
    return {"tenants": [{"slug": t.slug, "name": t.name} for t in request.app.state.tenants.all()
                        if actor and _allowed(actor, t.id)]}


OVERVIEW_ROLE_LABELS = {"admin": "管理員", "supervisor": "主管", "agent": "客服"}

# 工單的「問題分類」欄。這些代碼原本直接印在畫面上，客服看到的是 low_confidence。
# 對照表查無此鍵時**原樣顯示代碼**，不落到「其他」——
# 新增一種轉真人理由卻忘了補中文時，畫面會露出代碼提醒有人補，
# 落到「其他」則會安靜地把它跟真正的其他混在一起，再也數不出來。
# 「來源」欄＝顧客從哪個管道進來（團隊 2026-09-08：「LINE 或是網路站」）。
# 查無此鍵時原樣顯示代碼，理由與底下的分類表相同：新增通道卻忘了補中文時，
# 畫面要露出代碼提醒有人補，而不是安靜地落到「其他」。
CHANNEL_SOURCE_LABELS = {"line": "LINE", "web": "網頁"}

HANDOFF_REASON_LABELS = {
    "user_request": "顧客要求真人",
    "contact_start": "顧客要求真人",
    "medical_device": "醫療器材法規",
    "low_confidence": "機器人沒把握",
    "model_declined": "機器人拒答",
    "llm_error": "機器人出錯",
    "high_risk": "高風險議題",
    "repeated": "重複詢問",
    # 2026-10-01：由背景掃描補的放棄單（handoff_abandon）。分兩種、別把主動要真人的人降級。
    "abandoned_offer": "被勸轉真人後未回覆（可主動聯繫）",
    "abandoned_requested": "要過真人卻未接通（可主動聯繫，優先）",
}

# 後台有 34 個功能頁，但總覽的「快捷動作」只列 6 個，其餘只在左側欄裡。
# 2026-09-08 團隊 登入後回報「品牌客戶端管理頁 找不到功能」——他要的
# 品牌管理與帳號管理兩頁都存在、也都在側欄裡，只是總覽上沒有任何入口，
# 而側欄在窄視窗是收起來的。功能在不在，跟看不看得到，是兩件事。
#
# roles 是「點進去不會被擋」的角色。這份表跟各 handler 的角色檢查是
# 兩份獨立的真相，會分岔——所以 tests/test_admin_feature_map.py 用 AST
# 讀每個 handler 的實際檢查來對帳，不是比對這裡的字串。
ADMIN_FEATURES: tuple[tuple[str, tuple[tuple[str, str, str, frozenset[str]], ...]], ...] = (
    ("Service Workbench", (
        ("My Account", "Identity, settings, work log, progress", "/admin/me", frozenset({"admin", "supervisor", "agent"})),
        ("Handoff Tickets", "Claim and reply to handed-off customers", "/admin/handoffs", frozenset({"admin", "supervisor", "agent"})),
        # 2026-09-09 改名（Codex 異質審查）：它查的是 handoffs（工單），不是顧客。
        # 舊名「顧客工作表」讓人以為看得到 3612 筆對話裡的人——一個都不會出現。
        # 團隊 今天兩次問「為何沒資料」，兩次都是這個誤解。
        ("Ticket Search", "Search historical tickets over time", "/admin/customers", frozenset({"admin", "supervisor", "agent"})),
        ("Customer Images", "Customer-sent images and review", "/admin/media", frozenset({"admin", "supervisor", "agent"})),
    )),
    ("Customers & Records", (
        ("Conversations", "Browse full conversations", "/admin/conversations", frozenset({"admin", "supervisor", "agent"})),
        ("Today's Customer Summary", "Who came and what they asked today", "/admin/customer-summary", frozenset({"admin", "supervisor", "agent"})),
    )),
    ("Members & Marketing", (
        ("Members", "Member profiles and tags", "/admin/members", frozenset({"admin", "supervisor", "agent"})),
        ("Tag Management", "Create and retire tags", "/admin/members/tags", frozenset({"admin", "supervisor", "agent"})),
        ("Tagging Rules", "Auto-tag by conditions", "/admin/tag-rules", frozenset({"admin", "supervisor", "agent"})),
        ("Brand Overview", "Members and performance by brand", "/admin/brands", frozenset({"admin", "supervisor", "agent"})),
        ("Segmented Broadcast", "Message a chosen segment", "/admin/campaigns", frozenset({"admin", "supervisor", "agent"})),
        ("Short-link Stats", "Short-link click stats", "/admin/short-links", frozenset({"admin", "supervisor", "agent"})),
        ("Journeys", "Event-triggered automated messages", "/admin/journeys", frozenset({"admin", "supervisor", "agent"})),
        ("Forms & Sign-ups", "Survey and sign-up results", "/admin/forms", frozenset({"admin", "supervisor", "agent"})),
        ("Form Builder", "Design form questions and flow", "/admin/form-setup", frozenset({"admin", "supervisor", "agent"})),
        ("Rich Menus", "LINE rich menu management", "/admin/rich-menus", frozenset({"admin", "supervisor", "agent"})),
        ("Rich Menu Reconcile", "Compare with live LINE state", "/admin/rich-menus/reconcile", frozenset({"admin", "supervisor", "agent"})),
        ("Products & Stores", "Product list and stores", "/admin/catalog", frozenset({"admin", "supervisor", "agent"})),
        ("Lucky Draw", "Draw campaigns and results", "/admin/lottery", frozenset({"admin", "supervisor", "agent"})),
        ("Birthday Greetings", "Birthday list and greeting messages", "/admin/birthdays", frozenset({"admin", "supervisor", "agent"})),
    )),
    ("Knowledge & Learning", (
        ("Answer Revisions", "Propose and review KB answers", "/admin/knowledge", frozenset({"admin", "supervisor", "agent"})),
        # 2026-09-09：改成 admin。這一頁的閘門在 `admin_knowledge_import._guard()` 裡
        # （要求 `role == "admin"`），而表上標成全角色——**團隊 本人今天用
        # supervisor 帳號點下去撞到 ROLE_FORBIDDEN，才發現這是假出口**。
        # 舊版的 AST 對帳只看 handler 本體、看不到 helper 裡的閘門，所以測試一直是綠的。
        ("Knowledge Import", "Bulk import/export via spreadsheet", "/admin/knowledge-import", frozenset({"admin"})),
        ("Knowledge Gaps", "Most-asked, poorly-answered questions (sortable)", "/admin/gaps", frozenset({"admin"})),
        # 2026-09-09 修正兩個方向相反的錯誤標記（唯讀分析代理抓到）：
        #
        # 自動學習：handler 第一行是 `_adaptive_review_actor(...) is None → _forbidden()`，
        # 而那個 helper 要求 `role == "admin"`（它的 docstring 明寫「限定全域 admin」，
        # 因為待審清單裡帶著來自所有品牌、去識別化過的顧客原句）。
        # 原本標成全角色 ⇒ supervisor／agent 的側欄列出它、**點下去必定 403**。
        # 那是一個假出口，而且守它的測試是綠的——閘門搬進 helper，AST 掃不到。
        ("Adaptive Learning", "Manual approval of candidate answers", "/admin/adaptive-learning", frozenset({"admin"})),
        # 智慧學習：相反的錯。handler 只檢查 `actor is None`，全角色都進得去；
        # 裡面那句 `if actor.role != "admin":` 是**篩品牌**用的（決定 allowed_slugs），
        # 不是權限閘。原本標成 admin 專屬 ⇒ 對其他角色白白藏起一個他們開得了的頁。
        ("Self-Learning", "Auto-generated learning items", "/admin/self-learning",
         frozenset({"admin", "supervisor", "agent"})),
        ("Try the Bot", "Test the bot via the real flow", "/admin/preview", frozenset({"admin", "supervisor", "agent"})),
    )),
    ("Reports", (
        ("Reports (D/W/M)", "Traffic and service-volume stats", "/admin/reports", frozenset({"admin", "supervisor", "agent"})),
        ("Usage", "Model and channel usage", "/admin/usage", frozenset({"admin", "supervisor", "agent"})),
        ("Cache Monitor", "Cache hit rate and capacity", "/admin/cache", frozenset({"admin", "supervisor", "agent"})),
    )),
    ("System Settings", (
        ("Onboarding Checklist", "Go-live checks for new brands", "/admin/onboarding", frozenset({"admin", "supervisor", "agent"})),
        # 2026-09-10：這兩頁（和上面的知識缺口）原本標成全角色，但 main.py 的
        # admin_audit_trail 對非 admin 一律回 ROLE_FORBIDDEN——閘門在中介層，
        # handler 的 AST 對帳看不到它。uttec.agent1 從側欄點進去撞牆，被回報成權限 bug。
        # 對帳現在也讀中介層那份 blocked 名單（tests/test_role_forbidden_page.py）。
        ("Services & Brands", "Map services to brands", "/admin/services", frozenset({"admin"})),
        ("Brand Management", "Brand settings, knowledge, LINE wiring", "/admin/tenants", frozenset({"admin"})),
        ("Service Hours", "Human agent schedule", "/admin/service-hours", frozenset({"admin", "supervisor", "agent"})),
        # 2026-09-11：官網聊天視窗的自稱、歡迎詞與嵌入碼。主管改得了自己品牌的；客服不開放。
        ("Web Bot", "Bot name, greeting and embed code", "/admin/web-bots", frozenset({"admin", "supervisor"})),
        ("Accounts & Audit", "Create accounts, assign roles and brand scope", "/admin/accounts", frozenset({"admin"})),
        # 2026-09-09：改成 admin。閘門在 `admin_audit._guard()` 裡。
        # 這是同一次對帳挖出的第三個假出口（另兩個：匯入知識、自動學習）——
        # 三個都是「閘門寫在 helper 裡」，舊版 AST 只看 handler 本體，全部漏掉。
        ("Audit Log", "Who changed what and when", "/admin/audit", frozenset({"admin"})),
        # 2026-11-05 團隊：admin 一鍵切 LLM 廠牌／模式；不改 .env 不重啟。
        # 閘門在 admin_llm._guard（admin only），nav 標籤同步 frozenset({"admin"})。
        ("LLM Settings", "Switch LLM provider and mode", "/admin/llm", frozenset({"admin"})),
    )),
)


# 2026-09-08 團隊：「行銷功能暫時不開放」。這裡只是**不列出入口**，
# 不是關閉——知道網址的人仍然打得進去，後端沒有多一道擋。要真的關閉是
# 另一件事（handler 層拒絕），刻意不順手做，因為那會改到權限行為。
# 恢復開放：把要放行的 href 從這個集合移除即可，不必找回被刪掉的程式碼。
#
# 2026-09-14 團隊 核准 E-8「只放兩個入口：短網址成效、問卷報名」：
#   - `/admin/short-links` 從這裡移除（W4）。
#   - `/admin/forms` 當時卡在同伴未提交的 tests/test_member_ops_wiring.py 把它釘成「必須隱藏」（L-023）。
#     2026-09-18 那個檔已由整合線提交（d2fcd73），改掉那一條後放出（階段 3）。
#     角色不變：admin／supervisor／agent 都看得到，handler 的品牌牆只列自己被指派的品牌（團隊 勾選）。
HIDDEN_HREFS = frozenset({
    "/admin/campaigns", "/admin/journeys",
    "/admin/rich-menus",
    "/admin/rich-menus/reconcile", "/admin/catalog",
    "/admin/lottery", "/admin/birthdays",
    # 2026-11-04 團隊：對話紀錄頁已含工單全部功能（快捷回覆、引用、結案、
    # 「只看轉工單」篩選），/admin/handoffs 與 /admin/customers 的導覽入口退役。
    # route 保留（結案 fold 的 action 仍走 /admin/handoffs/{id}/resolve；/admin/customers
    # 仍可被其他地方的連結或直接輸入 URL 使用），只是左側導覽與總覽不再顯示。
    "/admin/handoffs", "/admin/customers",
})

# 2026-09-09：`/admin/form-setup` 從隱藏清單移除。
#
# 它一度被藏起來，因為名字叫「表單設定」、看起來屬於行銷。實際上它同時是
# **全站唯一能建立標籤的地方**（`POST /admin/form-setup/tags`，
# `app/admin_forms.py:1069`；`/admin/members/tags` 只能改名與停用，不能新建）。
#
# 於是藏它的後果不是「行銷功能暫緩」，是**會員分眾的起點整條斷掉**——
# 而斷掉的樣子跟「還沒有人建標籤」一模一樣：兩者畫面上都是一份空的標籤清單。
#
# 我藏它時只看了頁面名稱，沒查它實際承載什麼功能。**用名字判斷性質，
# 是這個清單最容易犯的錯**：這裡每一項都只是一個字串，看不出背後接了什麼。
# 之後要再往這個集合加東西，先問「這一頁是不是某件事的唯一入口」。


def _visible_features(role: str):
    """(群組, [(名稱, 說明, href)]) —— 側欄與總覽共用這一份。

    兩處各自維護清單的下場已經看過了：功能加在側欄、總覽沒有，
    而側欄在窄視窗是收起來的，於是功能等於不存在。
    """
    for group, items in ADMIN_FEATURES:
        rows = [(n, d, h) for n, d, h, roles in items
                if role in roles and h not in HIDDEN_HREFS]
        if rows:
            yield group, rows


def _nav_html() -> str:
    """側欄。目前不分角色（維持既有行為），只套用「暫不開放」。

    角色過濾還沒接上來，因為 _page() 拿不到 actor（93 個呼叫處都沒傳）。
    後果是 supervisor／agent 的側欄仍會出現點下去 403 的連結——已知殘留，不是沒看到。

    2026-09-09 更正：這段原本寫「帳號與稽核、智慧學習」兩個。**智慧學習那個是錯的**
    ——它全角色都開得了（handler 只擋 `actor is None`）。真正會 403 的是
    `ADMIN_FEATURES` 裡標成 `{admin}` 的那幾項，以那份表為準，不要在這裡另記一份清單：
    **兩處各自維護的名單一定會分岔，而分岔的那天沒有人會發現。**
    """
    actor = CURRENT_ACTOR.get()
    groups = []
    for group, rows in _visible_features(actor.role if actor is not None else "admin"):
        links = "".join(
            f'<a href="{h}">{html.escape(n)}'
            + ('<span class="nav-badge" id="handoff-badge" role="status" aria-live="polite"'
               ' aria-label="轉真人工單，目前沒有人在等"></span>'
               if h == "/admin/handoffs" else "")
            + "</a>"
            for n, _d, h in rows)
        groups.append(f'<div class="nav-group"><span>{html.escape(group)}</span>{links}</div>')
    return "".join(groups)


def _feature_map_html(role: str) -> str:
    """總覽頁的「全部功能」。只列這個角色點進去不會被擋的頁。

    刻意不畫成「停用的灰色項目」：看得到卻點不動的入口，比沒有入口更糟——
    它讓人以為權限出問題，然後來問客服。要開通就去帳號與稽核加角色。
    """
    groups = []
    for group, rows in _visible_features(role):
        links = "".join(
            f"<a class='quicklink' href='{href}'><span><span class='ql-t'>{html.escape(name)}</span>"
            f"<small>{html.escape(desc)}</small></span><span class='chev'>›</span></a>"
            for name, desc, href in rows
        )
        groups.append(f"<div><h3 class='feature-group'>{html.escape(group)}</h3>{links}</div>")
    return "".join(groups)


def _overview_alerts(*, pending: int, oldest_open_hours: float, agents_online: int,
                     service_open: bool, pending_reviews: int, provider_failed: int,
                     provider_stuck: int, broken_channels: int, today_conversations: int,
                     week_conversations: int, local_hour: int,
                     infra_visible: bool) -> list[tuple[str, str, int, str]]:
    """把「今天要處理什麼」彙整成 (severity, 白話標籤, 數量, 連結) 清單。

    純函式、不碰資料庫——這樣「什麼情況該亮什麼燈」可以直接被單元測試釘住。
    門檻沿用每日健檢的語彙（24 小時未結轉紅、過午零流量疑入口壞）。
    provider／基礎設施級訊號只給 admin（infra_visible）——非全域角色看不到
    跨品牌的基礎設施數字（Codex 權限評審採納）。
    """
    rows: list[tuple[str, str, int, str]] = []
    if pending:
        sev = "red" if oldest_open_hours >= 24 else "amber"
        rows.append((sev, f"待處理轉真人工單（最久已等 {oldest_open_hours:.0f} 小時）",
                     pending, "/admin/handoffs"))
    if service_open and agents_online == 0:
        rows.append(("red", "人工服務時段中，卻沒有任何客服在線", 0, "/admin/handoffs"))
    if today_conversations == 0 and week_conversations > 0 and local_hour >= 12:
        rows.append(("amber", "過了中午還沒有任何對話——入口可能壞了", 0, "/admin/conversations"))
    if pending_reviews:
        rows.append(("amber", "回答修訂等待審核", pending_reviews, "/admin/knowledge"))
    if infra_visible and (provider_failed or provider_stuck):
        total = provider_failed + provider_stuck
        rows.append(("red" if total > 10 else "amber",
                     "24 小時內 AI 呼叫異常（失敗或卡住）", total, "/admin/usage"))
    if broken_channels:
        rows.append(("amber", "通道憑證不完整（缺 secret 或 token）",
                     broken_channels, "/admin/tenants"))
    rows.sort(key=lambda r: 0 if r[0] == "red" else 1)
    return rows


# 旅程排程的心跳（2026-09-18）。這一格刻意**不放進 _overview_alerts**：那一支在安靜的日子
# 回空串列，接著畫「✓ 一切正常」——心跳放那裡的話，正常時就消失了，而「迴圈死了」跟
# 「一切正常」又會長得一樣。所以它自己一格，而且**正常時也寫一行字**。
#
# 讀取路徑只有一條：handler 讀 request.app.state、呼叫 journey_runner.loop_status。
# 健檢橫幅恆亮一條錯誤黃條十一天，就是因為測試走的路徑跟正式站不是同一條。
_JOURNEY_NOTICE_CLASS = {"ok": "notice ok", "running": "notice ok", "starting": "notice info"}
_JOURNEY_POOL_CAVEAT = ("限制：連線池耗盡時，這一頁本身也載不出來——那種情況下看不到這一格，"
                        "不代表旅程排程正常。")


def _journey_heartbeat_html(state, *, now: datetime) -> str:
    status = journey_runner.loop_status(getattr(state, "journey_heartbeat", None),
                                        getattr(state, "journey_task", None), now=now)
    css = _JOURNEY_NOTICE_CLASS.get(status.state, "notice warn")
    return (f"<div class='{css}' id='journey-heartbeat' data-state='{status.state}'>"
            f"<b>{html.escape(status.headline)}</b>　{html.escape(status.detail)}"
            f"<span class='notice-hint'>{html.escape(_JOURNEY_POOL_CAVEAT)}</span></div>")


@router.get("", response_class=HTMLResponse)
async def dashboard(request: Request, csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _login_page()
    # Codex 權限評審（Major）：總覽放進營運數字後，必須比照 conversations/reports
    # 套 tenant 範圍——非全域 admin 只能看到自己品牌的彙總。
    scope = None if actor.role == "admin" else sorted(actor.tenant_ids)

    now_tw = datetime.now(service_hours_model.TAIPEI)
    day_start = now_tw.replace(hour=0, minute=0, second=0, microsecond=0)
    service_open = service_hours_model.is_human_service_open(now_tw)

    pool = request.app.state.pool
    async with pool.acquire() as conn:
        tenants = await conn.fetch("""
            SELECT t.slug, t.name, t.min_relevance_score,
                   (SELECT count(*) FROM kb_chunks c WHERE c.tenant_id = t.id) AS chunks,
                   (SELECT count(*) FROM handoffs h
                      JOIN conversations cv ON cv.id = h.conversation_id
                     WHERE cv.tenant_id = t.id AND h.resolved_at IS NULL) AS open_handoffs
            FROM tenants t
            WHERE t.is_active AND ($1::int[] IS NULL OR t.id = ANY($1::int[]))
            ORDER BY t.slug
        """, scope)
        channels = await conn.fetch("""
            SELECT t.slug, c.kind,
                   (c.credentials ? 'channel_secret') AND (c.credentials ? 'channel_token') AS has_creds
            FROM tenant_channels c JOIN tenants t ON t.id = c.tenant_id
            WHERE c.is_active AND ($1::int[] IS NULL OR c.tenant_id = ANY($1::int[]))
            ORDER BY t.slug, c.kind
        """, scope)
        kpi = await conn.fetchrow("""
            SELECT
              (SELECT count(*) FROM conversations cv WHERE cv.created_at >= $2
                 AND ($1::int[] IS NULL OR cv.tenant_id = ANY($1::int[]))) AS today_convs,
              (SELECT count(*) FROM conversations cv
                 WHERE cv.created_at >= now() - interval '7 days'
                 AND ($1::int[] IS NULL OR cv.tenant_id = ANY($1::int[]))) AS week_convs,
              (SELECT count(DISTINCT cv.external_user_id) FROM conversations cv
                 WHERE cv.created_at >= $2
                 AND ($1::int[] IS NULL OR cv.tenant_id = ANY($1::int[]))) AS today_customers,
              (SELECT count(*) FROM knowledge_change_requests k WHERE k.status = 'pending'
                 AND ($1::int[] IS NULL OR k.tenant_id = ANY($1::int[]))) AS pending_reviews,
              COALESCE((SELECT EXTRACT(EPOCH FROM (now() - min(h.created_at))) / 3600.0
                 FROM handoffs h JOIN conversations cv ON cv.id = h.conversation_id
                 WHERE h.resolved_at IS NULL
                 AND ($1::int[] IS NULL OR cv.tenant_id = ANY($1::int[]))), 0) AS oldest_open_hours,
              (SELECT count(*) FROM agent_presence p WHERE p.status IN ('online','busy')
                 AND p.last_seen_at > now() - ($3::int * interval '1 second')
                 AND ($1::int[] IS NULL OR p.tenant_id = ANY($1::int[]))) AS agents_online
        """, scope, day_start, service_hours_model.PRESENCE_TTL_SECONDS)
        gaps7 = await conn.fetchval("""
            SELECT count(*) FROM v_knowledge_gaps g JOIN tenants t ON t.slug = g.tenant
            WHERE g.created_at >= now() - interval '7 days'
              AND NOT (g.handoff_reason = ANY($2))
              AND ($1::int[] IS NULL OR t.id = ANY($1::int[]))
        """, scope, list(GAP_NOISE_REASONS))
        if actor.role == "admin":
            provider = await conn.fetchrow("""
                SELECT count(*) FILTER (WHERE status = 'failed')::int AS failed,
                       count(*) FILTER (WHERE status = 'pending'
                           AND started_at < now() - interval '1 hour')::int AS stuck
                FROM provider_usage_events
                WHERE started_at >= now() - interval '24 hours'
            """)
        else:
            provider = {"failed": 0, "stuck": 0}

    rows = "".join(
        f"<tr><td><b>{html.escape(t['slug'])}</b><div class='muted'>{html.escape(t['name'])}</div></td>"
        f"<td>{t['chunks']}</td>"
        f"<td>{t['min_relevance_score'] if t['min_relevance_score'] is not None else f'預設 {settings.min_relevance_score}'}</td>"
        f"<td>{'<span class=\"pill wait\">' + str(t['open_handoffs']) + ' 件待處理</span>' if t['open_handoffs'] else '<span class=\"pill ok\">0</span>'}</td></tr>"
        for t in tenants
    ) or ("<tr><td colspan=4><div class='empty'><b>還沒有任何啟用中的品牌</b>"
          "<span>品牌是知識庫、網域白名單與 LINE 接線的單位；沒有品牌，智能客服沒有任何可以回答的依據。<br>"
          "請到 <a href='/admin/tenants'>品牌管理</a> 建立第一個品牌。</span></div></td></tr>")

    ch = "".join(
        f"<tr><td>{html.escape(c['slug'])}</td><td>{html.escape(c['kind'])}</td>"
        f"<td>{'✅ 已設定' if c['has_creds'] else '⚠️ 憑證不完整（缺 secret 或 token）'}</td></tr>"
        for c in channels
    ) or ("<tr><td colspan=3><div class='empty'><b>還沒有接上任何顧客入口</b>"
          "<span>沒有通道，顧客就沒有地方能找到客服——LINE 加不到、網頁也叫不出聊天視窗。<br>"
          "請到 <a href='/admin/tenants'>品牌管理</a> 為品牌設定 LINE 或網頁通道。</span></div></td></tr>")

    mail = ("✅ " + html.escape(settings.smtp_host)) if settings.smtp_host else "❌ 未設定"
    to = html.escape(settings.handoff_notify_to) if settings.handoff_notify_to else "❌ 未設定收件人"

    # 通知壞掉是靜默失敗：顧客按了轉真人、工單進資料庫、然後沒有任何人收到消息。
    # 2026-09-01 實測就是這樣累積出 44 張沒人指派的工單。原本只在下面一行小字寫
    # 「收件人：未設定」，沒人會注意到。改成頂端警示，並直接說出後果。
    notify_broken = not settings.handoff_notify_to or not settings.smtp_host
    pending = sum(t["open_handoffs"] for t in tenants)
    # 首頁改版（2026-10-05 團隊）：原本整寬的長紅警示（轉真人通知壞掉／每日健檢結論）
    # 文字太多。改成「系統狀態」只列標題、完整後果與處置收進各自「詳情」可展開；並與
    # 「營運待辦」分成兩區放不同內容。健檢只給 admin 看（跨品牌基礎設施、同一道牆）。
    sys_items: list[tuple[str, str, str]] = []   # (sev, 標題, 詳情 html)
    if notify_broken:
        missing = []
        if not settings.smtp_host:
            missing.append("SMTP 主機")
        if not settings.handoff_notify_to:
            missing.append("通知收件人")
        sys_items.append(("red", f"轉真人通知目前送不出去（缺{'、'.join(missing)}）",
                          f"顧客按下轉真人後，工單會進資料庫，但<b>不會有任何人收到通知</b>。"
                          f"目前已有 <b>{pending}</b> 張待處理工單。請到伺服器 .env 補上 SMTP 與 "
                          f"HANDOFF_NOTIFY_TO，或在品牌管理為該品牌設定專屬收件信箱。"))
    journey_html = ""
    if actor.role == "admin":
        banner = health_banner.summarise(health_banner.read_latest(),
                                         now=datetime.now(timezone.utc))
        if banner is not None:
            # 讀不到報告時 summarise 回 stale 橫幅而不是 None——健檢自己死掉時，
            # 「系統正常」會跟真的正常長得一樣，那正是要避免的。分級留在每條文字（[CRIT]/[WARN]）。
            lines = "".join(f"<li>{html.escape(line)}</li>" for line in banner.lines)
            sys_items.append(("red", html.escape(banner.headline),
                              f"<ul>{lines}</ul><span class='muted'>每日健檢 08:30 自動執行；"
                              f"完整報告在伺服器的 .tmp-deploy-logs/health/。</span>"))
        # 旅程排程是行程內的背景引擎（跨品牌基礎設施、同一道牆）；正常時也寫一行、不消失。
        journey_html = _journey_heartbeat_html(request.app.state, now=datetime.now(timezone.utc))
    # 左欄：系統狀態（每條標題一行、詳情點開）。右欄：營運待辦（可點進頁）。分兩區放不同內容。
    sys_rows = "".join(
        f"<details class='sysitem'><summary><span class='dot {sev}'></span>{head}</summary>"
        f"<div class='sysdetail'>{detail}</div></details>"
        for sev, head, detail in sys_items
    ) or "<div class='okline'><span class='dot ok'></span>系統正常，目前無警示</div>"
    ops_rows_list = []
    if pending:
        ops_rows_list.append((f"{pending} 張轉真人工單待接手", "/admin/handoffs"))
    if kpi["pending_reviews"]:
        ops_rows_list.append((f"{kpi['pending_reviews']} 則回答修訂待審核", "/admin/knowledge"))
    ops_rows = "".join(
        f"<a class='opsrow' href='{href}'><span><span class='dot amber'></span>{txt}</span>"
        f"<span class='chev'>›</span></a>" for txt, href in ops_rows_list
    ) or "<div class='okline'><span class='dot ok'></span>目前沒有待處理事項</div>"
    # 2026-10-28 團隊 要「減量」：砍整個「系統狀態」卡（技術 debug 多、客服不每天看），
    # 只保留「營運待辦」占全寬，一卡搞定。原 bandsys 的內容仍在 /admin/reports 可查。
    band_html = (f"<div class='card bandops'><h2>營運待辦</h2>{ops_rows}"
                 f"<a class='more' href='/admin/customer-summary'>看今日顧客摘要 →</a></div>")

    broken_channels = sum(1 for c in channels if not c["has_creds"])
    alert_rows = _overview_alerts(
        pending=pending, oldest_open_hours=float(kpi["oldest_open_hours"]),
        agents_online=kpi["agents_online"], service_open=service_open,
        pending_reviews=kpi["pending_reviews"], provider_failed=provider["failed"],
        provider_stuck=provider["stuck"], broken_channels=broken_channels,
        today_conversations=kpi["today_convs"], week_conversations=kpi["week_convs"],
        local_hour=now_tw.hour, infra_visible=actor.role == "admin")
    alert_html = "".join(
        f"<a class='alert-row {sev}' href='{href}'><span>{html.escape(label)}</span>"
        f"<span class='alert-count {sev}'>{count}</span></a>"
        for sev, label, count, href in alert_rows
    ) or ("<div class='empty'><b>✓ 一切正常</b>"
          "<span>目前沒有需要立刻處理的警示。想看整體趨勢，"
          "到 <a href='/admin/reports'>日週月報表</a>；"
          "想確認顧客實際在問什麼，看 <a href='/admin/customer-summary'>今日顧客摘要</a>。</span></div>")

    quicks = [("客服工作台", "接手與回覆轉真人顧客", "/admin/handoffs"),
              ("今日顧客摘要", "今天誰來過、聊了什麼", "/admin/customer-summary"),
              ("知識熱點", "顧客最常問、答不好的問題，可依欄位排序", "/admin/gaps"),
              ("回答修訂", "提案與審核知識庫答案", "/admin/knowledge"),
              ("試問客服", "用真流程試問機器人", "/admin/preview"),
              ("日週月報表", "流量與服務量統計", "/admin/reports")]
    if actor.role == "admin":
        quicks.append(("服務時段", "人工客服班表（僅管理員）", "/admin/service-hours"))
    quick_html = "".join(
        f"<a class='quicklink' href='{href}'><span><span class='ql-t'>{t}</span>"
        f"<small>{d}</small></span><span class='chev'>›</span></a>"
        for t, d, href in quicks)

    role_label = OVERVIEW_ROLE_LABELS.get(actor.role, actor.role)
    display = actor.display_name or actor.username

    def _kpi(n, label, ctx, href):
        return (f"<a class='stat kpi' href='{href}' "
                f"aria-label='{label} {n}，前往{label}'>"
                f"<b>{n}</b><span>{label}</span><span class='ctx'>{ctx}</span>"
                f"<span class='go'>›</span></a>")

    # 2026-10-28 團隊 要「減量」：砍 eyebrow 裝飾、hero-head 單行、
    # 「0 位顧客今日進線」只在 >0 時顯示（0 時沒意義）。
    today_customers_html = (
        f"<a class='card slim-link' href='/admin/customer-summary'>"
        f"<div><b class='num'>{kpi['today_customers']}</b>"
        f"<span class='muted'> 位顧客今日進線</span></div>"
        f"<span class='muted'>前往今日顧客摘要 ›</span></a>"
        if kpi['today_customers'] else "")
    # 2026-10-28 團隊 五追：有工單要在畫面上直接跳警示——頂部紅底呼吸 banner、
    # 客服一登入就看到、點了直接跳 /admin/handoffs。
    oldest_hours = int(float(kpi.get('oldest_open_hours') or 0))
    hours_phrase = f"（最久已等 {oldest_hours} 小時）" if oldest_hours else ""
    pending_banner = (
        f"<a class='pending-banner' href='/admin/handoffs' "
        f"aria-label='有 {pending} 件轉真人工單待處理，前往工作台'>"
        f"⚠ 有 <b>{pending}</b> 件轉真人工單待處理{hours_phrase}"
        f"<span class='pending-banner-cta'>前往客服工作台 →</span></a>"
        if pending else "")
    return _page("總覽", f"""
{pending_banner}
<div class="hero-head"><h1>歡迎回來，<b>{html.escape(display)}</b></h1>
<span class="role-pill">{html.escape(role_label)}</span>
<span class="muted" style="margin-left:8px">{now_tw:%m月%d日} 台北</span></div>
<div class="stats kpi-row">{_kpi(kpi['today_convs'], '今日對話', '台北今日', '/admin/conversations')}
{_kpi(pending, '待處理工單', '目前未結', '/admin/handoffs')}
{_kpi(kpi['pending_reviews'], '待審修訂', '回答修訂', '/admin/knowledge')}
{_kpi(gaps7, '真缺口', '近 7 日', '/admin/gaps')}</div>
{band_html}
{today_customers_html}
<div class="overview-grid">
<details class="card foldcard" open><summary><span class="fold-t">預警中心</span><span class="chev">›</span></summary>{alert_html}</details>
<details class="card foldcard"><summary><span class="fold-t">快捷動作</span><span class="chev">›</span></summary>{quick_html}</details></div>
<details class="card settings"><summary><span class="fold-t">設定區</span>
<span class="muted">全部功能、統計報表、系統設定、品牌/通道/通知/維護</span><span class="chev">›</span></summary>
<p class="muted">左側功能選單有同一份清單；視窗較窄時它會收起來，按左上角「功能選單」可展開。</p>
<div class="feature-map">{_feature_map_html(actor.role)}</div>
<h3 class="feature-group">品牌</h3>
<table><tr><th>品牌</th><th>知識段落</th><th>相關度門檻</th><th>待處理工單</th></tr>{rows}</table>
<h3 class="feature-group">通道</h3>
<table><tr><th>品牌</th><th>通道</th><th>憑證</th></tr>{ch}</table>
<h3 class="feature-group">轉真人通知</h3>
<p>SMTP：{mail}　收件人：{to}</p>
<form method="post" action="/admin/test-mail"><button class="ghost">寄一封測試信</button></form>
<h3 class="feature-group">維護</h3>
<form method="post" action="/admin/reindex"><button>重建索引並重載品牌</button>
<span class="muted">　匯入新知識庫或改品牌設定後執行</span></form>
<p style="margin-top:14px"><a href="/admin/logout">登出</a></p></details>""")


@router.get("/services", response_class=HTMLResponse)
async def services_page(request: Request, csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    # 2026-09-07：這一頁跟修掉的 /admin/gaps 同一個病——只問「有沒有登入」。
    # 兩句查詢都沒有品牌條件，而下面那張表逐列印出品牌代稱、顯示名稱、
    # 網域數與知識量，還附上「管理內容」的連結。外洩的不是顧客講過的話，
    # 是**客戶名單**：這套後台四個品牌共用，一個品牌的客服看得到我們還服務誰、
    # 對方的知識庫多大。連結本身點不進去（tenant_content 有 _allowed），
    # 但清單早就把答案印在畫面上了。
    #
    # 用總覽（本檔 :1398）那個 scope 寫法而不是 gaps 的 slug 名單：這兩句
    # 對得上的欄位就是 t.id，不必換算；而且它們本來就只算 is_active 的品牌，
    # 跟 registry 的口徑一致，不會出現缺口頁那種「停用品牌讓兩個數字打架」。
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    scope = None if actor.role == "admin" else sorted(actor.tenant_ids)
    async with request.app.state.pool.acquire() as conn:
        # 名單條件掛在 JOIN 的 ON 而不是 WHERE：擺到 WHERE 會把 LEFT JOIN
        # 變成內連接的語意，於是「這個服務底下沒有你的品牌」跟
        # 「這個服務不存在」在結果裡分不出來——而下面那個 EXISTS 才是
        # 刻意要做這件事的地方，兩個各司其職比一句話兼兩用好改。
        services = await conn.fetch("""
            SELECT s.id, s.slug, s.name, s.description,
                   count(DISTINCT t.id) FILTER (WHERE t.is_active) AS brands,
                   count(DISTINCT d.id) AS documents,
                   count(DISTINCT c.id) AS chunks
              FROM services s
              LEFT JOIN tenants t ON t.service_id = s.id
                   AND ($1::int[] IS NULL OR t.id = ANY($1::int[]))
              LEFT JOIN kb_documents d ON d.tenant_id = t.id
              LEFT JOIN kb_chunks c ON c.document_id = d.id
             WHERE s.is_active
               AND ($1::int[] IS NULL OR EXISTS (
                     SELECT 1 FROM tenants t2
                      WHERE t2.service_id = s.id AND t2.is_active
                        AND t2.id = ANY($1::int[])))
             GROUP BY s.id ORDER BY s.name
        """, scope)
        brands = await conn.fetch("""
            SELECT t.id, t.slug, t.name, s.name AS service_name,
                   cardinality(t.allowed_origins) AS domains,
                   count(DISTINCT d.id) AS documents, count(DISTINCT c.id) AS chunks
              FROM tenants t JOIN services s ON s.id=t.service_id
              LEFT JOIN kb_documents d ON d.tenant_id=t.id
              LEFT JOIN kb_chunks c ON c.document_id=d.id
             WHERE t.is_active AND ($1::int[] IS NULL OR t.id = ANY($1::int[]))
             GROUP BY t.id,s.name ORDER BY s.name,t.name
        """, scope)
    service_rows = "".join(
        f"<tr><td><b>{html.escape(r['name'])}</b><div class='muted'>{html.escape(r['slug'])}</div></td>"
        f"<td>{html.escape(r['description'])}</td><td>{r['brands']}</td><td>{r['documents']}</td><td>{r['chunks']}</td></tr>"
        for r in services) or ("<tr><td colspan=5><div class='empty'><b>還沒有服務群組</b>"
                               "<span>服務是品牌的營運分組，用來把同一批人管理的品牌放在一起；品牌資料仍各自隔離。<br>"
                               "先用 <a href='#new-service'>新增服務</a> 建立第一個，"
                               "再到 <a href='/admin/tenants'>品牌管理</a> 把品牌指派進去。</span></div></td></tr>")
    brand_rows = "".join(
        f"<tr><td>{html.escape(r['service_name'])}</td><td><b>{html.escape(r['name'])}</b><div class='muted'>{html.escape(r['slug'])}</div></td>"
        f"<td>{r['domains']}</td><td>{r['documents']}</td><td>{r['chunks']}</td>"
        f"<td class='actions'><a href='/admin/tenants/{r['id']}/content'>管理內容</a><a href='/admin/tenants?brand={html.escape(r['slug'])}#{html.escape(r['slug'])}'>品牌設定</a></td></tr>"
        for r in brands) or ("<tr><td colspan=6><div class='empty'><b>這些服務底下還沒有品牌</b>"
                             "<span>品牌才是顧客實際接觸的對象，網域白名單與知識文件都掛在品牌上。<br>"
                             "請到 <a href='/admin/tenants'>品牌管理</a> 新增品牌並選擇所屬服務。</span></div></td></tr>")
    return _page("服務與品牌", f"""
<div class="card"><h2>服務群組</h2><p class="muted">服務是營運分組；品牌資料仍由 tenant_id 嚴格隔離。</p>
<table><tr><th>服務</th><th>說明</th><th>品牌</th><th>文件</th><th>段落</th></tr>{service_rows}</table></div>
<div class="card"><h2>所有品牌與網域內容</h2>
<table><tr><th>服務</th><th>品牌</th><th>網域</th><th>文件</th><th>段落</th><th>操作</th></tr>{brand_rows}</table></div>
<div class="card" id="new-service"><h2>新增服務</h2><form method="post" action="/admin/services/create"><div class="grid">
<label><span>服務代稱</span><input name="slug" required pattern="[a-z0-9]+(?:-[a-z0-9]+)*" placeholder="commerce-support"></label>
<label><span>服務名稱</span><input name="name" required placeholder="電商客服"></label>
<label><span>說明</span><input name="description" placeholder="管理台灣電商品牌"></label></div><button>建立服務</button></form></div>""")


@router.get("/cache", response_class=HTMLResponse)
async def cache_observability(request: Request, csbot_admin: str | None = Cookie(default=None)):
    """Read-only cache health for tenants visible to the signed-in actor."""
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)

    tenant_ids = None if actor.role == "admin" else sorted(actor.tenant_ids)
    async with request.app.state.pool.acquire() as conn:
        cache_rows = await conn.fetch("""
            SELECT t.id, t.slug, t.name, COALESCE(v.version, 0) AS kb_version,
                   count(a.id) AS total,
                   count(a.id) FILTER (
                       WHERE a.kb_version = COALESCE(v.version, 0)
                   ) AS valid,
                   count(a.id) FILTER (
                       WHERE a.kb_version <> COALESCE(v.version, 0)
                   ) AS stale,
                   COALESCE(sum(a.hit_count), 0) AS hits,
                   max(a.last_used_at) AS last_used_at
              FROM tenants t
              LEFT JOIN kb_versions v ON v.tenant_id = t.id
              LEFT JOIN answer_cache a ON a.tenant_id = t.id
             WHERE t.is_active
               AND ($1::int[] IS NULL OR t.id = ANY($1::int[]))
             GROUP BY t.id, t.slug, t.name, v.version
             ORDER BY t.name
        """, tenant_ids)

    total_rows = sum(row["total"] for row in cache_rows)
    valid_rows = sum(row["valid"] for row in cache_rows)
    total_hits = sum(row["hits"] for row in cache_rows)
    table_rows = []
    for row in cache_rows:
        label, css_class = _cache_health(row["total"], row["valid"])
        last_used = (row["last_used_at"].strftime("%Y-%m-%d %H:%M")
                     if row["last_used_at"] else "尚無命中")
        table_rows.append(
            f"<tr><td><b>{html.escape(row['name'])}</b>"
            f"<div class='muted'>{html.escape(row['slug'])}</div></td>"
            f"<td>{row['kb_version']}</td><td>{row['valid']}</td>"
            f"<td>{row['stale']}</td><td>{row['hits']}</td>"
            f"<td>{html.escape(last_used)}</td>"
            f"<td><span class='{css_class}'>{label}</span></td></tr>"
        )
    rows_html = "".join(table_rows) or _no_brand_rows_empty_state(actor, 7)
    return _page("快取監控", f"""
<div class="stats"><div class="stat"><b>{len(cache_rows)}</b><span>可查看品牌</span></div>
<div class="stat"><b>{valid_rows}</b><span>目前有效答案</span></div>
<div class="stat"><b>{total_rows - valid_rows}</b><span>過期保留答案</span></div>
<div class="stat"><b>{total_hits}</b><span>累積快取命中</span></div></div>
<div class="card"><h2>各品牌快取健康狀態</h2>
<p class="muted">知識內容更新後，舊版本會自動變成過期；系統不會把過期答案回覆給顧客。此頁只顯示狀態，不會新增、清除或預熱快取。</p>
<table><tr><th>品牌</th><th>知識版本</th><th>有效</th><th>過期</th><th>累積命中</th><th>最後命中</th><th>狀態</th></tr>{rows_html}</table>
</div>""")


CHANNEL_BADGES = {
    "line": ("LINE 顧客", "ch-line"),
    "web": ("網站顧客", "ch-web"),
}


def _notify_email_warning(tenant_settings: dict) -> str:
    """通知信箱留空時，就地說清楚信會寄到哪裡去。

    `notify.py` 的 `_recipient_for` 在這一欄是空的時候會退回全域的
    `handoff_notify_to`。那封信裡有顧客的電話與 Email，還有整段對話逐字稿——
    也就是說留空不是「不寄」，是「寄到別的地方」，而畫面上原本只寫
    「留空則用全域設定」，看不出代價是什麼。

    2026-09-05 查正式庫：四個品牌這一欄全是空的（兩個空字串、兩個 NULL），
    所有品牌的顧客個資都落在同一個信箱裡。

    警告只在留空時出現：填好了就不該再唸一次，那只會讓人學會忽略它。
    """
    if str(tenant_settings.get("notify_email") or "").strip():
        return ""
    return ("<small class='notice-hint' style='color:var(--c-amber-500)'>"
            "留空的話，這個品牌的轉真人通知會寄到全域信箱——"
            "信件內含顧客的聯絡方式與完整對話逐字稿。"
            "不同品牌要分開收，就把收件信箱填在這裡。</small>")


def _channel_badge(channel: str, oa_label: str = "") -> str:
    label, cls = CHANNEL_BADGES.get(channel, (channel or "未知來源", "ch-other"))
    badge = f"<span class='pill {cls}'>{html.escape(label)}</span>"
    if channel == "line" and oa_label:
        # 團隊 2026-09-03 補充：要記錄顧客來自哪一個社群官方帳號。
        badge += f"<small class='oa-label'>來自 {html.escape(oa_label)}</small>"
    return badge


def _customer_cell(row, prof: dict | None) -> str:
    """頭像＋名稱＋遮罩 id。LINE 有快取就給真名真照；沒有就字首替身。

    頭像加 referrerpolicy='no-referrer'：不把後台網址洩給 LINE CDN。
    """
    masked = html.escape(_mask_identifier(row["external_user_id"]))
    name = (prof or {}).get("display_name") or (
        "網站顧客" if row["channel"] == "web" else "LINE 顧客")
    picture = (prof or {}).get("picture_url")
    if picture and not picture.startswith("https://"):
        picture = None  # 寫入端已擋非 https；這裡是資料被人工改動時的第二道
    if picture:
        avatar = (f"<img class='avatar' src='{html.escape(picture)}' alt='' "
                  f"referrerpolicy='no-referrer' loading='lazy'>")
    else:
        initial = html.escape((((prof or {}).get("display_name") or masked)[:1]).upper())
        avatar = f"<span class='avatar avatar-fallback'>{initial}</span>"
    contact_bits = []
    if (prof or {}).get("contact_phone"):
        contact_bits.append("📞 " + html.escape(prof["contact_phone"]))
    if (prof or {}).get("contact_email"):
        contact_bits.append("✉ " + html.escape(prof["contact_email"]))
    if (prof or {}).get("contact_landline"):
        contact_bits.append("☎ " + html.escape(prof["contact_landline"]))
    if (prof or {}).get("kind") == "org_partner":
        # 團隊 裁示：市話/機構名稱只能判「統一機構夥伴」，要再確認身分。
        contact_bits.append("<span class='pill wait'>機構夥伴・待確認身分</span>")
    elif (prof or {}).get("kind") == "staff":
        # 後台會員卡標成內部人員（admin_members 的切換鈕）。原本的機構夥伴標示會跟著消失，
        # 換成這一個——接手工單的人要知道他在跟同事說話，不是顧客。
        contact_bits.append("<span class='pill'>內部人員</span>")
    contact = (f"<small class='cust-contact'>{'　'.join(contact_bits)}</small>"
               if contact_bits else "")
    # 名字連到會員檔案。2026-09-04 巡查發現會員 360 檔案只有「會員名單」一個入口——
    # 客服接手一張工單時看不到他，得先記住名字、切過去、再搜一次。
    # member_id 是 for_conversations 查 members 時順手帶回來的，沒有多一次查詢；
    # 對不到的（022 遷移之前的舊對話）就維持純文字，不給一個會 403 的連結。
    member_id = (prof or {}).get("member_id")
    if member_id:
        name_html = (f"<a class='cust-name' href='/admin/members/{int(member_id)}'"
                     f" title='看這位顧客的完整檔案'>{html.escape(name)}</a>")
    else:
        name_html = f"<span class='cust-name'>{html.escape(name)}</span>"
    return (f"<span class='cust-cell'>{avatar}<span>"
            f"{name_html}"
            f"<small>{masked}</small>{contact}</span></span>")


# members 與 conversations 之間沒有外鍵，兩張表各自帶
# (tenant_id, channel, external_user_id)，那三欄就是接點。刻意不新增外鍵：
# 補鍵是一次 schema 遷移，不是「順手加上去」的東西。
#
# tenant_id 一定要在條件裡。schema.sql 原始的 conversations 沒有這一欄
# （002-multi-tenant.sql 才加的），只看原始定義就會寫出一條跨品牌的查詢——
# 同一個 LINE 帳號在兩個品牌下是兩位客戶（品牌牆），少了這個條件，
# A 品牌的客服會讀到這個人在 B 品牌講的話，而畫面上完全看不出來。
MEMBER_CONVERSATION_SQL = """
SELECT m.tenant_id,
       (SELECT c.id FROM conversations c
         WHERE c.tenant_id = m.tenant_id
           AND c.channel = m.channel
           AND c.external_user_id = m.external_user_id
         ORDER BY c.updated_at DESC LIMIT 1) AS conversation_id
  FROM members m WHERE m.id = $1
"""


async def _member_conversation_redirect(request: Request, actor, member_id: int):
    """會員名單 →「查看對話」的落點。

    2026-09-08 團隊：「會員名單要可以連動到對話內容」。做成轉址而不是
    在對話列表加一個篩選器：客服要看的是這個人講過什麼，多一頁清單只是
    多一次點擊。查不到時給的是說明，不是空清單——空清單跟壞掉長得一樣。
    """
    async with request.app.state.pool.acquire() as conn:
        row = await conn.fetchrow(MEMBER_CONVERSATION_SQL, member_id)
    if row is None:
        return _private_page("對話紀錄", """
<div class="card"><div class="empty"><b>找不到這位會員</b>
<span>連結上的會員可能已被移除。回到 <a href="/admin/members">會員名單</a> 重新選擇。</span>
</div></div>""")
    # 品牌牆：非 admin 只能看自己被授權的品牌。放在查到 tenant_id 之後才判斷，
    # 因為「這個人不歸你管」與「查無此人」要給同一種回應，否則回應本身
    # 就洩漏了別的品牌有沒有這個會員。
    if actor.role != "admin" and row["tenant_id"] not in actor.tenant_ids:
        return _private_page("對話紀錄", """
<div class="card"><div class="empty"><b>找不到這位會員</b>
<span>連結上的會員可能已被移除。回到 <a href="/admin/members">會員名單</a> 重新選擇。</span>
</div></div>""")
    if row["conversation_id"] is None:
        return _private_page("對話紀錄", f"""
<div class="card"><div class="empty"><b>這位會員還沒有對話紀錄</b>
<span>他加入了，但還沒說過話——所以沒有時間軸可以看。<br>
回到 <a href="/admin/members/{member_id}">他的會員資料</a>，
或看 <a href="/admin/conversations">全部對話紀錄</a>。</span></div></div>""")
    return RedirectResponse(f"/admin/conversations/{row['conversation_id']}", status_code=303)


@router.get("/conversations", response_class=HTMLResponse)
async def conversation_list(request: Request, before_id: int = 0,
                            channel: str = "", view: str = "customers",
                            before_at: str = "", before_cid: int = 0,
                            member_id: int = 0,
                            handoff: str = "",
                            csbot_admin: str | None = Cookie(default=None)):
    # 2026-11-04 團隊：加「轉工單」篩選按鈕——?handoff=1 只顯示曾轉工單的身份。
    # 2026-11-02 團隊 遇到：session 過期在瀏覽器開 URL 看到裸 JSON；
    # 這 route 主要給瀏覽器用（XHR 走 /conversations/{id}?partial=1），改為跳登入頁。
    if not _authed(csbot_admin):
        return _login_page("登入已過期，請重新登入")
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _login_page("登入已過期，請重新登入")
    tenant_ids = None if actor.role == "admin" else sorted(actor.tenant_ids)
    if member_id:
        return await _member_conversation_redirect(request, actor, member_id)
    channel_key = channel if channel in CHANNEL_BADGES else ""
    only_handoff = handoff in {"1", "true", "yes", "on"}
    # 顧客視圖（預設，刀 D）：同一顧客一列、最後互動排序。
    # 翻舊帳 before_id 時自動落回逐場視圖。
    show_log = view == "log" or before_id > 0
    if not show_log:
        cursor = None
        if before_at:
            try:
                cursor = datetime.fromisoformat(before_at)
            except ValueError:
                cursor = None
        async with request.app.state.pool.acquire() as conn:
            people = await conn.fetch(CUSTOMER_ROLLUP_SQL, tenant_ids, cursor,
                                      channel_key or None,
                                      before_cid if cursor else 0,
                                      True if only_handoff else None)
        has_more_people = len(people) > 50
        people = people[:50]
        profiles = await customer_profiles.for_conversations(
            request.app.state.pool, people)
        households = await customer_profiles.household_matches(
            request.app.state.pool, people)
        oa = await customer_profiles.oa_labels(
            request.app.state.pool,
            [p["tenant_id"] for p in people if p["channel"] == "line"])
        person_rows = []
        for p in people:
            prof = profiles.get((p["tenant_id"], p["channel"], p["external_user_id"]))
            mates = households.get(
                (p["tenant_id"], p["channel"], p["external_user_id"]), [])
            household_html = ""
            if mates:
                labels = "、".join(
                    CHANNEL_BADGES.get(m["channel"], (m["channel"], ""))[0]
                    for m in mates)
                household_html = (f"<div><span class='pill ch-other'>同戶："
                                  f"{html.escape(labels)}（同手機/信箱）</span></div>")
            # Codex 退修（Major 3）：raw external_user_id 不進 URL——
            # 「歷次」在一人一對話的現況本就多餘，時間軸即全紀錄。
            # 2026-11-02 團隊 要求：顯示顧客最後發言約 15 字（舊 30 字太長、split pane 下擠爆單行）。
            # 空值不渲染（新顧客尚未開口時沒東西顯示比空字串好）。
            # 不塞 title 防顧客原文（可能含手機/身分證）被 HTML attr 複製外洩——要全文請點查看時間軸。
            last_text = p.get("last_user_text") or ""
            last_snippet_html = ""
            if last_text:
                clean = " ".join(last_text.split())
                snippet = clean[:15] + ("…" if len(clean) > 15 else "")
                last_snippet_html = (f"<div class='conversation-last-msg'>"
                                     f"最近：{html.escape(snippet)}</div>")
            # 2026-11-04 團隊：顧客欄尾巴加「轉工單」徽章；也是篩選按鈕的視覺錨。
            handoff_badge = ("<span class='pill idle conversation-handoff-badge'>轉工單</span>"
                             if p.get("had_handoff") else "")
            person_rows.append(
                f"<tr class='js-conv-row{(' js-handoff-row' if p.get('had_handoff') else '')}' "
                f"data-conv-id='{int(p['latest_conversation_id'])}' "
                f"data-handoff='{1 if p.get('had_handoff') else 0}'>"
                f"<td>{_tw_time(p['last_at'])}</td>"
                f"<td><b>{html.escape(p['name'])}</b><div class='muted'>{html.escape(p['slug'])}</div></td>"
                f"<td>{_channel_badge(p['channel'], oa.get(p['tenant_id'], ''))}</td>"
                f"<td>{_customer_cell(p, prof)}{last_snippet_html}{handoff_badge}{household_html}</td>"
                f"<td><a href='/admin/conversations/{p['latest_conversation_id']}' class='js-open-conv' data-conv-id='{int(p['latest_conversation_id'])}'>查看</a></td></tr>")
        # 2026-11-04 團隊：空清單時區分「沒資料」vs「有資料但篩選後沒命中」兩種情況。
        if person_rows:
            people_html = "".join(person_rows)
        elif only_handoff:
            people_html = (
                "<tr><td colspan='5'><div class='empty'><b>目前沒有曾轉工單的顧客</b>"
                "<span>再按一次「只看轉工單」可取消篩選，或 "
                "<a href='/admin/conversations'>回到全部</a>。</span></div></td></tr>")
        else:
            people_html = (
                "<tr><td colspan='5'><div class='empty'><b>目前沒有可查看的顧客</b>"
                "<span>顧客只要從網頁或 LINE 說第一句話，這裡就會出現一列。<br>"
                "一直是空的，請到 <a href='/admin/tenants'>品牌管理</a> 確認入口接線。</span></div></td></tr>")
        qs_ch = f"&channel={channel_key}" if channel_key else ""
        qs_handoff = "&handoff=1" if only_handoff else ""
        view_tabs = (f"<a class='pill sel' href='/admin/conversations{('?channel=' + channel_key) if channel_key else ''}{('&handoff=1' if only_handoff and channel_key else ('?handoff=1' if only_handoff else ''))}'>顧客視圖</a> "
                     f"<a class='pill' href='/admin/conversations?view=log{qs_ch}{qs_handoff}'>逐場對話</a>")
        def _f(key, label):
            sel = " sel" if channel_key == key else ""
            # 篩選器之間互不干擾：切通道仍保留 handoff 篩選狀態。
            parts = []
            if key:
                parts.append(f"channel={key}")
            if only_handoff:
                parts.append("handoff=1")
            qs = ("?" + "&".join(parts)) if parts else ""
            href = f"/admin/conversations{qs}"
            return f"<a class='pill{sel}' href='{href}'>{label}</a>"
        # 2026-11-04 團隊：加「轉工單」篩選。按下後只顯示曾轉過工單的顧客；
        # 再按一次（指向純淨 URL）就取消篩選。
        if only_handoff:
            handoff_parts = ["view=customers"] if False else []
            if channel_key:
                handoff_parts.append(f"channel={channel_key}")
            qs_off = ("?" + "&".join(handoff_parts)) if handoff_parts else ""
            handoff_pill = f"<a class='pill sel' href='/admin/conversations{qs_off}'>只看轉工單 ✕</a>"
        else:
            parts = []
            if channel_key:
                parts.append(f"channel={channel_key}")
            parts.append("handoff=1")
            handoff_pill = (f"<a class='pill' href='/admin/conversations?"
                            f"{'&'.join(parts)}'>只看轉工單</a>")
        filters = ("<p>" + view_tabs + "　|　" + _f("", "全部") + " "
                   + _f("line", "LINE 顧客") + " " + _f("web", "網站顧客")
                   + "　|　" + handoff_pill + "</p>")
        next_link = ""
        if has_more_people and people:
            # 元組游標（Codex 退修 Major 2）：同秒多列不漏不重。
            cur = people[-1]["last_at"].isoformat()
            cid = people[-1]["latest_conversation_id"]
            next_link = (f"<p class='conversation-pager'><a href='/admin/conversations?before_at={quote(cur)}"
                         f"&before_cid={cid}{qs_ch}{qs_handoff}'>查看更早的顧客 →</a></p>")
        return _private_page("對話紀錄", f"""
<div class="gm-conv-split" id="gm-conv-split">
<div class="card conversation-list-card"><h2>顧客視圖：一人一列，最後互動排序 <span class="conversation-status">對話收件匣</span></h2>
<p class="muted">同一位顧客的往來收在同一列（跨品牌永遠分開——品牌牆）。時間為台灣時間，顧客識別碼已遮罩。</p>
{filters}
<table class="conversation-list-table" aria-label="顧客對話收件匣"><tr><th>最後互動</th><th>品牌</th><th>來源</th><th>顧客</th><th>操作</th></tr>{people_html}</table>{next_link}
<p class="pill">目前尚未建立自動保存期限；請僅因客服需求查看完整內容，詳情檢視會留下稽核紀錄。</p></div>
<aside class="gm-conv-panel" id="gm-conv-panel" aria-label="所選對話詳情">
<div class="gm-conv-panel-placeholder">點左邊任一列顧客，右側就會顯示對話詳情。<br><span class="muted">也支援 URL hash 深連結 #conv-&lt;id&gt;</span></div>
</aside>
</div>""")
    async with request.app.state.pool.acquire() as conn:
        conversations = await conn.fetch(CONVERSATION_LIST_SQL, tenant_ids, before_id,
                                         channel_key or None)
    has_more = len(conversations) > 50
    conversations = conversations[:50]
    profiles = await customer_profiles.for_conversations(request.app.state.pool, conversations)
    oa = await customer_profiles.oa_labels(
        request.app.state.pool,
        [r["tenant_id"] for r in conversations if r["channel"] == "line"])
    rows = []
    for row in conversations:
        prof = profiles.get((row["tenant_id"], row["channel"], row["external_user_id"]))
        rows.append(
            f"<tr class='js-conv-row' data-conv-id='{int(row['id'])}'>"
            f"<td>{_tw_time(row['updated_at'])}</td>"
            f"<td><b>{html.escape(row['name'])}</b><div class='muted'>{html.escape(row['slug'])}</div></td>"
            f"<td>{_channel_badge(row['channel'], oa.get(row['tenant_id'], ''))}</td>"
            f"<td>{_customer_cell(row, prof)}</td>"
            f"<td>{row['message_count']}</td>"
            f"<td>{'<span class=\"pill idle\">曾轉人工</span>' if row['had_handoff'] else '<span class=\"pill\">智能客服</span>'}</td>"
            f"<td><a href='/admin/conversations/{row['id']}' class='js-open-conv' data-conv-id='{int(row['id'])}'>查看</a></td></tr>"
        )
    rows_html = "".join(rows) or ("<tr><td colspan='7'><div class='empty'><b>目前沒有可查看的對話</b>"
                                  "<span>顧客只要從網頁或 LINE 說第一句話，這裡就會出現一筆。<br>"
                                  "一直是空的，通常是入口還沒接上——請到 <a href='/admin/tenants'>品牌管理</a> "
                                  "確認網域白名單與 LINE 接線狀態。</span></div></td></tr>")
    qs = "&view=log" + (f"&channel={channel_key}" if channel_key else "")
    next_link = (f"<p class='conversation-pager'><a href='/admin/conversations?before_id={conversations[-1]['id']}{qs}'>查看更早 50 筆 →</a></p>"
                 if has_more and conversations else "")
    def _f(key, label):
        sel = " sel" if channel_key == key else ""
        href = f"/admin/conversations?view=log{('&channel=' + key) if key else ''}"
        return f"<a class='pill{sel}' href='{href}'>{label}</a>"
    filters = ("<p><a class='pill' href='/admin/conversations'>顧客視圖</a> "
               "<a class='pill sel' href='/admin/conversations?view=log'>逐場對話</a>　|　"
               + _f("", "全部") + " " + _f("line", "LINE 顧客")
               + " " + _f("web", "網站顧客") + "</p>")
    return _private_page("對話紀錄", f"""
<div class="gm-conv-split" id="gm-conv-split">
<div class="card conversation-list-card"><h2>依建立順序顯示 50 筆對話 <span class="conversation-status">對話收件匣</span></h2>
<p class="muted">包含未轉人工的對話；時間為台灣時間。列表不顯示訊息內容，顧客識別碼已遮罩，系統流程資料不會顯示。</p>
{filters}
<table class="conversation-list-table" aria-label="逐場對話收件匣"><tr><th>最後活動</th><th>品牌</th><th>通道</th><th>顧客</th><th>訊息</th><th>服務</th><th>操作</th></tr>{rows_html}</table>{next_link}
<p class="pill">目前尚未建立自動保存期限；請僅因客服需求查看完整內容，詳情檢視會留下稽核紀錄。</p></div>
<aside class="gm-conv-panel" id="gm-conv-panel" aria-label="所選對話詳情">
<div class="gm-conv-panel-placeholder">點左邊任一列顧客，右側就會顯示對話詳情。<br><span class="muted">也支援 URL hash 深連結 #conv-&lt;id&gt;</span></div>
</aside>
</div>""")


@router.get("/conversations/{conversation_id}", response_class=HTMLResponse)
async def conversation_detail(conversation_id: int, request: Request,
                              csbot_admin: str | None = Cookie(default=None),
                              return_to: str = "", reply: str = "",
                              partial: str = "", focus: str = ""):
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    tenant_ids = None if actor.role == "admin" else sorted(actor.tenant_ids)
    async with request.app.state.pool.acquire() as conn:
        conversation = await conn.fetchrow(CONVERSATION_DETAIL_SQL, conversation_id, tenant_ids)
        if conversation is None:
            raise HTTPException(status_code=404, detail="conversation not found")
        messages = await conn.fetch(CONVERSATION_MESSAGES_SQL, conversation_id, tenant_ids)
        latest_handoff = await conn.fetchrow(
            """SELECT h.id, h.resolved_at, h.assigned_session_id, h.assigned_user_id,
                      h.assigned_agent_name, h.resolution_status
                 FROM handoffs h
                WHERE h.conversation_id = $1
                ORDER BY h.created_at DESC, h.id DESC LIMIT 1""",
            conversation_id,
        )
        # 2026-10-28 團隊 #12：對話紀錄頁要標註哪些段是轉人工發起的。
        # 拉所有 handoffs 的建立時刻，在 timeline 對應位置插入 marker。
        all_handoffs = await conn.fetch(
            """SELECT id, created_at, resolved_at
                 FROM handoffs WHERE conversation_id = $1
                ORDER BY created_at""",
            conversation_id,
        )
        # 2026-11-04 團隊：顧客傳來的圖片要與對話紀錄並列顯示（原本只在
        # /admin/handoffs 工作台看得到）。只取 stored / reviewed 的：received
        # 可能還沒下載內容。依 created_at 插入 timeline 對應位置。
        media_rows = await conn.fetch(
            """SELECT id, created_at FROM media_messages
                WHERE conversation_id = $1
                  AND status IN ('stored', 'reviewed')
                ORDER BY created_at, id""",
            conversation_id,
        )
    profiles = await customer_profiles.for_conversations(request.app.state.pool, [conversation])
    profile = profiles.get((conversation["tenant_id"], conversation["channel"],
                            conversation["external_user_id"]))
    # 2026-10-19 團隊 要「客服人員回覆要標名字」：human-agent 訊息顯示「人工客服 X」。
    # agent_name 來源：此 conversation 的 latest handoff 的 assigned_agent_name。
    # 轉派過的話只顯示最新接手者，conversation 通常對應一個主要客服所以 acceptable。
    agent_display_name = (latest_handoff.get("assigned_agent_name")
                          if latest_handoff else None) or ""
    timeline = []
    previous_customer_text = ""
    # 2026-10-28 團隊 #12：轉人工 marker 迭代器。每遇到一個 message 時間跨過
    # 下一個 handoff.created_at，就先插一個 marker。
    handoff_iter = iter(all_handoffs)
    pending_handoff = next(handoff_iter, None)
    # 2026-11-04 團隊：顧客圖片 merge 進 timeline。iterator 邏輯跟 handoff marker 一樣。
    media_iter = iter(media_rows)
    pending_media = next(media_iter, None)

    def _flush_media_before(ts):
        nonlocal pending_media
        while pending_media is not None and pending_media["created_at"] <= ts:
            mid = int(pending_media["id"])
            mts = _tw_time(pending_media["created_at"])
            timeline.append(
                f"<article class='conversation-message customer conversation-media' "
                f"data-msg-id='media-{mid}'>"
                f"<span class='conversation-avatar' aria-hidden='true'>顧</span>"
                f"<div class='conversation-bubble'><div class='conversation-meta'>"
                f"<b>顧客</b><time>{html.escape(mts)}</time>"
                f"<span class='pill'>圖片</span></div>"
                f"<div class='conversation-content'>"
                f"<a href='/admin/media/{mid}/content' target='_blank' rel='noopener' "
                f"aria-label='放大檢視顧客傳來的圖片'>"
                f"<img src='/admin/media/{mid}/content' alt='顧客傳來的圖片' "
                f"loading='lazy' decoding='async' "
                f"style='max-width:260px;max-height:260px;border-radius:12px;display:block'>"
                f"</a></div></div></article>"
            )
            pending_media = next(media_iter, None)

    for message in messages:
        # 先插入所有 created_at 早於這則訊息的圖片
        _flush_media_before(message["created_at"])
        # 插入所有已經「到時」的轉人工 marker
        while pending_handoff is not None and message["created_at"] >= pending_handoff["created_at"]:
            resolved_label = "已結案" if pending_handoff.get("resolved_at") else "進行中"
            ts = _tw_time(pending_handoff["created_at"])
            timeline.append(
                f"<div class='conversation-handoff-marker' aria-label='轉人工發起點'>"
                f"🚨 轉人工發起 #{int(pending_handoff['id'])}"
                f"<time>{html.escape(ts)}</time>"
                f"<span class='pill'>{resolved_label}</span></div>"
            )
            pending_handoff = next(handoff_iter, None)
        is_customer = message["role"] == "user"
        route = message["model_used"] or "customer"
        who = ("顧客" if is_customer else
               ((f"人工客服 {agent_display_name}" if agent_display_name else "人工客服")
                if route == "human-agent" else "智能客服"))
        content = message["content"] or ""
        quick_fix = ""
        if is_customer:
            previous_customer_text = content
        elif previous_customer_text and route != "human-agent":
            safe_question = adaptive_phrases.redact_customer_text(previous_customer_text)[:200]
            safe_answer = adaptive_phrases.redact_customer_text(content)[:300]
            quick_reason = f"從對話 {conversation_id} 的智能客服回覆建立；請人工確認後再發布。"
            quick_href = (
                "/admin/knowledge?"
                f"tenant_id={conversation['tenant_id']}&"
                f"question={quote(safe_question, safe='')}&"
                f"answer={quote(safe_answer, safe='')}&"
                f"reason={quote(quick_reason, safe='')}"
            )
            quick_fix = (
                f"<div class='actions'><a href='{quick_href}'>建立回答修訂</a></div>"
            )
        meta = "" if is_customer else (
            f"<div class='muted'>路徑：{html.escape(route)}"
            f"　延遲：{message['latency_ms'] if message['latency_ms'] is not None else '—'} ms</div>"
        )
        role_class = "customer" if is_customer else ("human" if route == "human-agent" else "assistant")
        avatar = "顧" if is_customer else ("人" if route == "human-agent" else "智")
        timeline.append(
            # 2026-11-04 團隊：對話即時刷新——每個 article 帶 data-msg-id，
            # 前端 initConversationAutoRefresh 用它比對是否有新訊息。
            f"<article class='conversation-message {role_class}' data-msg-id='{int(message['id'])}'>"
            f"<span class='conversation-avatar' aria-hidden='true'>{avatar}</span>"
            f"<div class='conversation-bubble'><div class='conversation-meta'><b>{who}</b>"
            f"<time>{_tw_time(message['created_at'])}</time></div>"
            f"<div class='conversation-content'>{html.escape(content)}</div>{meta}{quick_fix}</div></article>"
        )
    # 把 messages 之後還沒插入的 media 補齊（例如全部 media 都晚於最後一則訊息，
    # 或純圖片對話無文字訊息）。直接 flush 剩下的，不比對時間——避開 naive/aware tz 問題。
    while pending_media is not None:
        mid = int(pending_media["id"])
        mts = _tw_time(pending_media["created_at"])
        timeline.append(
            f"<article class='conversation-message customer conversation-media' "
            f"data-msg-id='media-{mid}'>"
            f"<span class='conversation-avatar' aria-hidden='true'>顧</span>"
            f"<div class='conversation-bubble'><div class='conversation-meta'>"
            f"<b>顧客</b><time>{html.escape(mts)}</time>"
            f"<span class='pill'>圖片</span></div>"
            f"<div class='conversation-content'>"
            f"<a href='/admin/media/{mid}/content' target='_blank' rel='noopener' "
            f"aria-label='放大檢視顧客傳來的圖片'>"
            f"<img src='/admin/media/{mid}/content' alt='顧客傳來的圖片' "
            f"loading='lazy' decoding='async' "
            f"style='max-width:260px;max-height:260px;border-radius:12px;display:block'>"
            f"</a></div></div></article>"
        )
        pending_media = next(media_iter, None)
    timeline_html = "".join(timeline) or ("<div class='empty'><b>這段對話沒有可顯示的訊息</b>"
                                          "<span>通常是這通只留下系統事件、沒有真正的對話內容。<br>"
                                          "回 <a href='/admin/conversations'>對話紀錄</a> 換一筆看看；"
                                          "若整批對話都是空的，請通知維運確認訊息有沒有寫進資料庫。</span></div>")
    safe_return = _safe_return_to(return_to, default="/admin/conversations")
    back_link = (safe_return if urlsplit(safe_return).path == "/admin/handoffs"
                 else "/admin/conversations")
    back_label = "← 回人工工單" if back_link != "/admin/conversations" else "← 回對話列表"
    current_session = _agent_session(getattr(request, "cookies", {}).get(AGENT_COOKIE))
    # 舊測試夾具／部分資料庫遷移可能沒有回傳工單欄位；缺欄位時安全視為不可回覆，
    # 不把一筆對話資料誤當成可送出的人工工單。
    handoff_fields = dict(latest_handoff) if latest_handoff else {}
    handoff_open = bool(handoff_fields and handoff_fields.get("resolved_at") is None
                        and "resolved_at" in handoff_fields)
    handoff_assigned = handoff_fields.get("assigned_session_id")
    handoff_mine = handoff_open and _handoff_is_mine(
        handoff_fields, current_session, getattr(actor, "user_id", None))
    # 回覆就是接手：他人持有時仍顯示輸入列，但必須由前端明確確認 takeover，
    # 後端再以列鎖與品牌／在線狀態重新驗證，查看或打字本身不改 owner。
    handoff_taken = handoff_open and bool(
        handoff_assigned is not None or handoff_fields.get("assigned_user_id") is not None)
    can_reply = bool(current_session)
    owner_name = html.escape(handoff_fields.get("assigned_agent_name") or "其他客服")
    status_label = ("人工客服處理中" if handoff_mine else
                    (f"{owner_name} 處理中" if handoff_taken else
                     ("等待接手" if handoff_open else "智能客服紀錄")))
    status_class = "live" if handoff_mine else ""
    sent_notice = ("<div class='notice ok' role='status'><b>回覆已送出。</b> 接下來可等待顧客回覆、"
                   "繼續對話，或確認問題已解決後結案並切回智能客服。</div>"
                   if reply == "sent" else "")
    reply_block = ""
    if can_reply:
        takeover_attr = (f" data-takeover-owner='{owner_name}'"
                         if handoff_taken and not handoff_mine else "")
        owner_warning = (f"<p class='conversation-owner-warning'><b>目前由 {owner_name} 處理。</b> "
                         "繼續送出會轉由你接手，系統會保留轉派與回覆紀錄。</p>"
                         if handoff_taken and not handoff_mine else "")
        # 2026-11-04 團隊：右側對話詳情要有工單的「所有功能」——
        # 直接回覆顧客（既有）＋ 已接手／追問需求／忙線留言 快捷按鈕 ＋ 回覆節奏 ＋
        # ⮪ 引用原始問題 ＋ 結案（若此通對話的 handoff 由我接手）。
        orig_q = ""
        for message in messages:
            if message["role"] == "user" and (message["content"] or "").strip():
                orig_q = message["content"].strip()
                break
        for _pfx in ("顧客：", "顧客:", "客人：", "訪客：", "使用者："):
            if orig_q.startswith(_pfx):
                orig_q = orig_q[len(_pfx):].strip()
                break
        quote_block = (f"<details class='wb-quote-src'>"
                       f"<summary class='wb-quote' data-quote='{html.escape(orig_q)}'>"
                       f"⮪ 引用原始問題</summary>"
                       f"<blockquote class='wb-quote-text'>"
                       f"{html.escape(orig_q) or '（沒有擷取到顧客最初的提問）'}</blockquote></details>")
        # 2026-11-04 團隊：取消「回覆節奏」hint——對熟的客服是雜訊，
        # 想看規則的新客服可以到培訓文件裡找。
        tools_block = (
            f"<div class='conversation-tools' aria-label='快捷回覆'>"
            f"<button type='button' class='quick-reply' data-template='您好，我是客服人員，已接手為您確認。請稍等一下，我先看前面的對話。'>已接手</button>"
            f"<button type='button' class='quick-reply' data-template='我需要再跟您確認一個小問題：請問您主要想了解定位鞋墊、Ultra Tag App，還是方案報價呢？'>追問需求</button>"
            f"<button type='button' class='quick-reply' data-template='目前客服暫時忙線，請留下電話或 Email 與需求，我們會轉交專人回覆。'>忙線留言</button>"
            f"{quote_block}</div>")
        resolve_block = ""
        if handoff_mine and handoff_fields.get("id"):
            handoff_id = int(handoff_fields["id"])
            resolve_block = (
                f"<details class='handoff-resolve-fold'><summary>結案</summary>"
                f"<form method='post' action='/admin/handoffs/{handoff_id}/resolve'>"
                f"<input type='hidden' name='return_to' value='/admin/conversations/{conversation_id}'>"
                f"<select name='resolution_status'>"
                f"<option value='solved'>已解決</option>"
                f"<option value='no_response'>顧客未回應</option>"
                f"<option value='duplicate'>重複單</option>"
                f"<option value='transferred'>轉出處理</option>"
                f"<option value='needs_followup'>待追蹤</option>"
                f"</select><button class='ghost'>結案並切回智能客服</button></form></details>")
        reply_block = (f"<form class='conversation-composer handoff-direct-reply' method='post'{takeover_attr} "
                       f"action='/admin/conversations/{conversation_id}/reply'>"
                       f"<input type='hidden' name='return_to' value='/admin/conversations/{conversation_id}'>"
                       f"<input type='hidden' name='takeover' value=''>"
                       f"{owner_warning}{tools_block}"
                       f"<label class='composer-input'><span class='visually-hidden'>直接回覆顧客</span>"
                       f"<textarea name='message' maxlength='1000' required aria-label='直接回覆顧客' "
                       f"placeholder='輸入訊息…'></textarea></label>"
                       f"<button type='submit' aria-label='傳送回覆' title='傳送回覆'>➤</button>"
                       f"{resolve_block}</form>")
    else:
        reply_block = ("<div class='conversation-composer'><span class='conversation-status'>請先登入客服身份才能回覆</span></div>")
    customer_name = (profile or {}).get("display_name") or (
        "網站顧客" if conversation["channel"] == "web" else "LINE 顧客")
    safe_customer_name = html.escape(customer_name)
    member_id = (profile or {}).get("member_id")
    member_link = (f"<a class='conversation-member-link' href='/admin/members/{int(member_id)}' "
                   f"aria-label='開啟 {safe_customer_name} 的會員資料' title='會員資料'>👤</a>"
                   if member_id else "")
    channel_label = CHANNEL_BADGES.get(
        conversation["channel"], (conversation["channel"] or "未知來源", ""))[0]
    detail_body = f"""
<div class="card conversation-detail-card"><div class="conversation-compact-head">
<a class="conversation-icon-link" href="{html.escape(back_link, quote=True)}" aria-label="{back_label}" title="{back_label}">←</a>
<span class="conversation-person">{safe_customer_name}</span>
<span class="conversation-channel">{html.escape(channel_label)}</span>{member_link}
<span class="conversation-status {status_class}">{status_label}</span>
<span class="conversation-number">#{conversation_id}</span></div></div>
{sent_notice}<section class="card conversation-shell" aria-label="完整顧客／客服對話">
<h2 class="visually-hidden">完整顧客／客服對話</h2>
<div class="conversation-thread" aria-live="polite" data-conv-id="{conversation_id}">{timeline_html}</div>{reply_block}</section>"""
    # 2026-10-28 團隊 #20：?partial=1 回 fragment only，給 Gmail split pane
    # AJAX 用；不含 shell/nav/style，塞進 .gm-conv-panel 即是詳情區。
    if partial:
        resp = HTMLResponse(detail_body)
        resp.headers["Cache-Control"] = "no-store, private"
        return resp
    # 2026-10-28 團隊 G9：?focus=1 用 window.open 開獨立窗，CSS 隱藏 shell/nav
    # 專注單一對話回覆（像 Gmail 的「新視窗」按鈕）。
    if focus:
        return _private_page("對話", detail_body, page_class="conv-focus")
    return _private_page("對話時間軸", detail_body)


_REPORT_PERIODS = {"day": "每日", "week": "每週", "month": "每月"}


# 報表頁三張會長很長的表。2026-09-07 在 1320×760 實測：慢回覆與熱門問題各列滿五十列，
# 兩張卡各 3100px，整頁 7708px——一屏只看得到兩張卡，第三張以後要捲十屏。
# 折法不靠 JS：前 keep 列照常顯示，其餘放進 <details> 裡第二張同表頭的表。
# 看趨勢的人看前幾列就夠；要全部的人本來就該按旁邊的「匯出 CSV」。
# 表頭做成常數，讓可見的那張與折起來的那張永遠長一樣——寫兩次的話遲早一邊多一欄。
_KPI_HEAD = ("<tr><th>期間</th><th>品牌</th><th>進線對話</th><th>顧客訊息</th><th>轉真人</th>"
             "<th>結案／結案率</th><th>未結案積壓</th><th>首次回應中位數</th><th>平均處理時長</th>"
             "<th>AI 自助率</th></tr>")
_SLOW_HEAD = ("<tr><th>品牌</th><th>對話</th><th>超時輪數</th><th>最慢一次</th><th>平均</th>"
              "<th>最近一次</th></tr>")
_QUESTION_HEAD = ("<tr><th>品牌</th><th>問句</th><th>被問次數</th><th>問過的顧客數</th>"
                  "<th>最近一次</th></tr>")


def _fold_rows(rows: list[str], keep: int, head: str) -> tuple[str, str]:
    """回傳 (可見列, 折起來的區塊)。列數不超過 keep 時第二個是空字串。

    折起來的那塊是一張完整的表（帶同一個表頭），不是把 <tr> 藏起來：
    後者要 JS 才打得開，而且螢幕閱讀器會把隱藏列當成不存在。
    """
    if len(rows) <= keep:
        return "".join(rows), ""
    rest = len(rows) - keep
    folded = (f"<details class='ticket-log'><summary>還有 {rest} 列——展開看全部，"
              f"或直接匯出 CSV</summary><table>{head}{''.join(rows[keep:])}</table></details>")
    return "".join(rows[:keep]), folded


def _duration_label(seconds) -> str:
    """秒數轉人看得懂的長度；沒有樣本就誠實顯示破折號。"""
    if seconds is None:
        return "—"
    total = int(seconds)
    if total < 60:
        return f"{total} 秒"
    if total < 3600:
        return f"{total // 60} 分 {total % 60} 秒"
    return f"{total // 3600} 小時 {(total % 3600) // 60} 分"


def _rate_label(part, whole) -> str:
    """沒有分母就沒有比率可言——顯示破折號，不要除以零，也不要假裝 0%。"""
    part, whole = int(part or 0), int(whole or 0)
    return f"{part * 100 // whole}%" if whole else "—"


def _ms_label(ms) -> str:
    """毫秒轉秒。慢回覆看的是「幾秒」，讓人在 8000 與 12000 之間換算不是報表該做的事。"""
    return "—" if ms is None else f"{int(ms) / 1000:.1f} 秒"


# 慢回覆門檻。跟 self_learning.analyze_turn 的 slow_threshold_ms 預設同值，
# 理由寫在 observability.SLOW_REPLIES_SQL 上方：兩個畫面要指向同一批對話。
SLOW_REPLY_MS = 8000


# 問題類型：顧客問句用選單分類器（line_menu.detect）歸成大類。
# 資料庫沒有存「這句在問什麼」，而分類器就是機器人自己判斷要回哪段選單答案的那一支——
# 用同一支，報表上的分類跟顧客實際拿到的答案才會一致。
# 大類而不是細類：分類器有八十幾種細類，攤開來每類個位數，看不出重點。
# 每一個細類都要落在某一類（tests/test_report_question_types.py 盯著），
# 新增的選單答案沒歸類時會掉進「其他選單」而不是消失。
_QUESTION_CATEGORIES = (
    ("產品與規格", ("product", "product_features", "product_en", "product_ja", "product_location",
                 "company", "spec", "tracker_vs_insole", "shoe_fit", "accuracy", "battery",
                 "water_resistance", "audience", "trust_check", "sales_reputation", "care_fit",
                 "care_eligible", "use_cases")),
    ("App 與安裝使用", ("app", "app_download", "app_help", "android_help", "ios_help", "install_clarify",
                     "tracker_install", "usage", "activity_history", "family_shared", "family_location")),
    ("故障排除", ("troubleshoot", "troubleshoot_insole", "troubleshoot_tracker")),
    ("方案、價格與購買", ("quote", "quote_family", "quote_institution", "plan_discovery", "family_plan", "family_quote_ready",
                      "care_plan", "purchase_location", "commerce")),
    ("付款、發票、配送、退換", ("payment", "invoice", "shipping", "return_policy", "order_lookup")),
    ("照護、緊急與醫療", ("wandering_emergency", "family_wandering", "family_outdoor_all", "care_emergency_limit", "care_limit",
                      "care_practical_limit", "care_not_applied", "care_professional", "medical_device",
                      "medical_professional", "privacy_consent")),
    ("機構、物流與合作", ("institution_detail", "institution_service_ready", "daycare_devices",
                      "daycare_module", "daycare_outdoor", "daycare_records", "partner",
                      "partner_agent_detail", "partner_institution", "partner_retail",
                      "partner_retail_detail", "logistics_detail", "logistics_assets",
                      "logistics_carrier", "logistics_goods", "logistics_module", "logistics_vehicle")),
    ("找真人", ("contact_start", "phone_contact")),
    ("其他選單", ("main_menu", "vague_clarify", "where_clarify", "image_notice", "bot_continue",
               "zh_tw_only", "service_scope")),
)
_KIND_CATEGORY = {kind: label for label, kinds in _QUESTION_CATEGORIES for kind in kinds}
_OTHER_MENU = "其他選單"
_FREE_QUESTION = "自由提問（交給 AI 回答）"
_LONG_TAIL = "只出現幾次的其他講法（未逐句分類）"
_QUESTION_TYPE_PER_BRAND = 1500

# 近 30 日顧客訊息，**同一句話先在資料庫合併**再拿出來分類：按鈕文字一天被按上百次，
# 分類一次就好。**每個品牌各自**取次數最多的前 1500 種講法——全站一起取的話，
# 大品牌的講法會把小品牌整個擠出去，切到那個品牌時才又冒出來（Codex 異質審查 2026-09-11 Minor）。
# brand_total 是該品牌近 30 日全部顧客訊息數，當占比的分母；沒進前 1500 的那些，
# 在畫面上誠實列成一列「未逐句分類」，不假裝它們不存在。
_QUESTION_TYPE_SQL = """
WITH counted AS (
    SELECT c.tenant_id, m.content, count(*)::int AS times
      FROM messages m
      JOIN conversations c ON c.id = m.conversation_id
     WHERE m.role = 'user'
       AND m.created_at >= now() - interval '30 days'
       AND ($1::int[] IS NULL OR c.tenant_id = ANY($1::int[]))
     GROUP BY c.tenant_id, m.content
), ranked AS (
    SELECT tenant_id, content, times,
           row_number() OVER (PARTITION BY tenant_id ORDER BY times DESC, content) AS rn,
           sum(times) OVER (PARTITION BY tenant_id)::int AS brand_total
      FROM counted
)
SELECT t.slug, t.name, r.content, r.times, r.brand_total
  FROM ranked r
  JOIN tenants t ON t.id = r.tenant_id
 WHERE t.is_active AND r.rn <= """ + str(_QUESTION_TYPE_PER_BRAND)


def _classify_questions(rows: list[dict]) -> list[dict]:
    """(品牌, 問題類型) → 次數與占該品牌的比例；品牌 A→Z，同品牌次數多的在前。

    在執行緒裡跑（見 _fetch_report）：分類器每句約 1 毫秒（它會讀快取詞檔），
    三千句就是三秒，不能卡住事件迴圈——顧客的對話也在同一個迴圈上。
    """
    from .line_menu import detect as detect_menu_kind

    totals: dict[tuple[str, str, str], int] = {}
    brand_totals: dict[str, int] = {}
    classified: dict[str, int] = {}
    names: dict[str, str] = {}
    for row in rows:
        kind = detect_menu_kind(str(row["content"] or ""))
        label = _FREE_QUESTION if kind is None else _KIND_CATEGORY.get(kind, _OTHER_MENU)
        times = int(row["times"] or 0)
        slug = row["slug"]
        key = (slug, row["name"], label)
        totals[key] = totals.get(key, 0) + times
        names[slug] = row["name"]
        classified[slug] = classified.get(slug, 0) + times
        # 分母：該品牌全部訊息（SQL 的 brand_total）；沒有這欄時（舊呼叫端）退回已分類的總和。
        brand_totals[slug] = max(brand_totals.get(slug, 0), int(row.get("brand_total") or 0))
    for slug, done in classified.items():
        brand_totals[slug] = max(brand_totals[slug], done)
        rest = brand_totals[slug] - done
        if rest > 0:
            totals[(slug, names[slug], _LONG_TAIL)] = rest
    out = [{"slug": slug, "name": name, "category": label, "times": times,
            "share": _rate_label(times, brand_totals[slug])}
           for (slug, name, label), times in totals.items()]
    # 長尾那一列固定排在該品牌最後，不跟真的類型搶排名。
    return sorted(out, key=lambda r: (r["name"], r["category"] == _LONG_TAIL, -r["times"], r["category"]))


async def _fetch_report(request: Request, dataset: str, tenant_ids, period: str):
    """撈一份報表。頁面與 CSV 共用這一支，兩邊的數字才不會有兩種算法。

    每一句 SQL 都自帶 tenant 條件（品牌牆），這裡只負責把 actor 換算出來的
    允許清單原封傳下去；不在 Python 端事後過濾——那種寫法過濾的永遠是
    「已經被 LIMIT 截斷的那一批」，2026-09-01 工作台就是這樣說謊的。
    """
    if dataset == "types":
        async with request.app.state.pool.acquire() as conn:
            rows = [dict(r) for r in await conn.fetch(_QUESTION_TYPE_SQL, tenant_ids)]
        return await asyncio.to_thread(_classify_questions, rows)
    async with request.app.state.pool.acquire() as conn:
        if dataset == "conversion":
            return await conn.fetch(HANDOFF_CONVERSION_SQL, tenant_ids)
        if dataset == "slow":
            return await conn.fetch(SLOW_REPLIES_SQL, tenant_ids, SLOW_REPLY_MS)
        if dataset == "questions":
            return await conn.fetch(TOP_QUESTIONS_SQL, tenant_ids)
        return await conn.fetch(REPORTS_SQL, tenant_ids, period)


# CSV 匯出的欄位一律逐欄指名，跟每日顧客摘要同一個原則：**匯出的是統計，不是對話**。
# 這四份沒有任何一欄放得下逐字稿；熱門問題那一欄是「至少兩位不同顧客問過、60 字以內」
# 的句子，過不了那道門檻的訊息連查詢都撈不出來（見 observability.TOP_QUESTIONS_SQL）。
# 時間一律寫成台北時間的字串，不丟 timestamptz 進 Excel——它會用開檔那台電腦的時區重解。
_CSV_EXPORTS = {
    "kpi": (
        "reports-kpi",
        ["期間", "品牌代碼", "品牌", "進線對話", "顧客訊息", "轉真人",
         "結案", "結案率", "未結案積壓", "首次回應中位數秒", "平均處理時長秒", "AI 自助率"],
        lambda r: [f"{r['period']:%Y-%m-%d}", r["slug"], r["name"],
                   r["conversations"], r["customer_messages"], r["handoffs"],
                   r["resolved"], _rate_label(r["resolved"], r["handoffs"]), r["backlog"],
                   "" if r["first_response_median_sec"] is None else round(float(r["first_response_median_sec"])),
                   "" if r["handle_avg_sec"] is None else round(float(r["handle_avg_sec"])),
                   _rate_label(int(r["conversations"] or 0) - int(r["handoffs"] or 0), r["conversations"])],
    ),
    "conversion": (
        "reports-handoff-rate",
        ["品牌代碼", "品牌", "近 30 日對話", "其中轉真人", "轉人工轉換率", "已結案", "結案率"],
        lambda r: [r["slug"], r["name"], r["conversations"], r["handed_off"],
                   _rate_label(r["handed_off"], r["conversations"]),
                   r["resolved"], _rate_label(r["resolved"], r["handed_off"])],
    ),
    "slow": (
        "reports-slow-replies",
        ["品牌代碼", "品牌", "對話編號", "通道", "超時輪數", "最慢秒數", "平均秒數", "最近一次"],
        lambda r: [r["slug"], r["name"], r["conversation_id"], r["channel"],
                   r["slow_turns"], round(int(r["worst_latency_ms"]) / 1000, 1),
                   round(float(r["avg_latency_ms"]) / 1000, 1),
                   f"{_taipei(r['last_at']):%Y-%m-%d %H:%M}"],
    ),
    "questions": (
        "reports-top-questions",
        ["品牌代碼", "品牌", "問句", "被問次數", "問過的顧客數", "最近一次"],
        lambda r: [r["slug"], r["name"], r["question"], r["times"], r["askers"],
                   f"{_taipei(r['last_at']):%Y-%m-%d %H:%M}"],
    ),
    # 只有類型與次數，沒有任何一句顧客原文。
    "types": (
        "reports-question-types",
        ["品牌代碼", "品牌", "問題類型", "次數", "占該品牌"],
        lambda r: [r["slug"], r["name"], r["category"], r["times"], r["share"]],
    ),
}
_REPORT_VIEWS = {"brand": "依品牌", "types": "依問題類型"}


def _report_scope(request: Request, actor, brand: str):
    """(可選的品牌清單, 選中的品牌, 送進 SQL 的允許清單)。

    選品牌也是走 SQL 的 tenant 條件，不是撈完再挑——理由同 _fetch_report。
    選了一個自己沒權限的品牌（手改網址）就當沒選，退回自己的範圍。
    """
    registry = getattr(request.app.state, "tenants", None)
    brands = sorted((t for t in registry.all() if _allowed(actor, t.id)),
                    key=lambda t: t.name) if registry is not None else []
    chosen = next((t for t in brands if str(t.id) == str(brand).strip()), None)
    if chosen is not None:
        return brands, chosen, [chosen.id]
    return brands, None, (None if actor.role == "admin" else sorted(actor.tenant_ids))


def _taipei(moment: datetime) -> datetime:
    """報表上的時間一律台北。資料庫存的是 timestamptz，直接印會跟顧客摘要頁對不上。"""
    return moment.astimezone(timezone(timedelta(hours=8)))


def _question_type_view(rows: list[dict], scope_bar: str, brand_key: str) -> str:
    """依問題類型：每個品牌一段，類型依次數多→少，附一條占比長條。"""
    body = []
    current = None
    for row in rows:
        if row["name"] != current:
            current = row["name"]
            body.append(f"<tr class='group'><th colspan='4'>{html.escape(row['name'])}"
                        f" <span class='muted'>{html.escape(row['slug'])}</span></th></tr>")
        width = int(row["share"].rstrip("%")) if row["share"].endswith("%") else 0
        body.append(f"<tr><td>{html.escape(row['category'])}</td><td>{row['times']}</td>"
                    f"<td>{html.escape(row['share'])}</td>"
                    f"<td><span class='bar' style='display:inline-block;height:8px;border-radius:4px;"
                    f"background:var(--accent,#3b82f6);width:{max(width, 1)}%'></span></td></tr>")
    table = ("<table><tr><th>問題類型</th><th>次數</th><th>占該品牌</th><th style='width:40%'></th></tr>"
             + "".join(body) + "</table>") if rows else (
        "<div class='empty'><b>近 30 日沒有顧客訊息可以分類</b>"
        "<span>有顧客傳訊息進來之後，這裡會依類型統計。<br>"
        "想看目前有沒有進線，到 <a href='/admin/handoffs'>客服工作台</a>。</span></div>")
    csv_link = (f"<a class='ghost' href='/admin/reports.csv?dataset=types"
                f"{'&brand=' + brand_key if brand_key else ''}'>匯出這張表 CSV</a>")
    return f"""<div class="card"><h2>客服營運報表</h2>{scope_bar}</div>
<div class="card"><h2>顧客問題類型（近 30 日）</h2>
<details class="help-fold"><summary>怎麼分類的？</summary>
<p class="muted">每一句顧客訊息用機器人自己判斷「該回哪段選單答案」的同一支分類器歸類，
所以這裡的分類跟顧客實際拿到的答案一致。對不上任何選單的，算「{_FREE_QUESTION}」。
只統計次數，不列出任何一句顧客原文；同一句話先合併，每個品牌取次數最多的前 {_QUESTION_TYPE_PER_BRAND} 種講法，
其餘列成「{_LONG_TAIL}」；占比的分母是該品牌近 30 日全部顧客訊息。</p></details>
<div class="actions">{csv_link}</div>{table}</div>"""


@router.get("/reports", response_class=HTMLResponse)
async def reports_page(request: Request, period: str = "day", view: str = "brand",
                       brand: str = "", csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _forbidden()
    # 白名單而非字串拼接：period 會進 SQL 的 date_trunc，不能讓外部值直接進去。
    period = period if period in _REPORT_PERIODS else "day"
    view = view if view in _REPORT_VIEWS else "brand"
    brands, chosen, tenant_ids = _report_scope(request, actor, brand)
    brand_key = str(chosen.id) if chosen else ""

    def link(**over) -> str:
        args = {"view": view, "period": period, "brand": brand_key}
        args.update(over)
        return "/admin/reports?" + urlencode({k: v for k, v in args.items() if v})

    view_tabs = "".join(
        f"<a href='{html.escape(link(view=key))}'"
        f"{' class="pill sel" aria-current="page"' if key == view else ' class="pill"'}>{label}</a>"
        for key, label in _REPORT_VIEWS.items())
    brand_tabs = ("".join(
        [f"<a href='{html.escape(link(brand=''))}'"
         f"{' class="pill sel" aria-current="true"' if chosen is None else ' class="pill"'}>全部品牌</a>"]
        + [f"<a href='{html.escape(link(brand=str(t.id)))}'"
           f"{' class="pill sel" aria-current="true"' if chosen is not None and t.id == chosen.id else ' class="pill"'}>"
           f"{html.escape(t.name)}</a>" for t in brands])
        if len(brands) > 1 else "")
    scope_bar = (f"<div class='actions'>{view_tabs}</div>"
                 + (f"<div class='actions'><span class='muted'>品牌</span>{brand_tabs}</div>" if brand_tabs else ""))

    if view == "types":
        return _page("日／週／月報表", _question_type_view(await _fetch_report(request, "types", tenant_ids, period),
                                                  scope_bar, brand_key))

    rows = await _fetch_report(request, "kpi", tenant_ids, period)
    # 依品牌排：同一個品牌的日子排在一起、新的在前（兩次穩定排序）。
    # 撈的是「最近的 200 列」（SQL 依期間新→舊取），這裡只改順序，不改撈到哪些。
    rows = sorted(sorted(rows, key=lambda r: r["period"], reverse=True), key=lambda r: r["name"])
    conversion = await _fetch_report(request, "conversion", tenant_ids, period)
    slow = await _fetch_report(request, "slow", tenant_ids, period)
    questions = await _fetch_report(request, "questions", tenant_ids, period)

    def render(row) -> str:
        handoffs = int(row["handoffs"] or 0)
        resolved = int(row["resolved"] or 0)
        conversations = int(row["conversations"] or 0)
        resolved_rate = _rate_label(resolved, handoffs)
        self_service = _rate_label(conversations - handoffs, conversations)
        return (f"<tr><td>{row['period']:%Y-%m-%d}</td>"
                f"<td><b>{html.escape(row['name'])}</b><div class='muted'>{html.escape(row['slug'])}</div></td>"
                f"<td>{conversations}</td><td>{row['customer_messages']}</td>"
                f"<td>{handoffs}</td><td>{resolved}<div class='muted'>{resolved_rate}</div></td>"
                f"<td>{row['backlog']}</td>"
                f"<td>{_duration_label(row['first_response_median_sec'])}</td>"
                f"<td>{_duration_label(row['handle_avg_sec'])}</td>"
                f"<td>{self_service}</td></tr>")

    body_rows, body_more = _fold_rows([render(row) for row in rows], 15, _KPI_HEAD)
    body_rows = body_rows or \
        ("<tr><td colspan='10'><div class='empty'><b>這段期間還沒有資料</b>""<span>報表要有顧客對話才算得出來。試試切換上面的每週或每月，<br>""或先到 <a href='/admin/handoffs'>客服工作台</a> 看看目前有沒有進線。</span></div></td></tr>")
    tabs = "".join(
        f"<a href='{html.escape(link(period=key))}'"
        f"{' class=\"pill sel\" aria-current=\"page\"' if key == period else ' class=\"pill\"'}>{label}</a>"
        for key, label in _REPORT_PERIODS.items()
    )

    conversion_rows = "".join(
        f"<tr><td><b>{html.escape(r['name'])}</b><div class='muted'>{html.escape(r['slug'])}</div></td>"
        f"<td>{r['conversations']}</td><td>{r['handed_off']}</td>"
        f"<td><b>{_rate_label(r['handed_off'], r['conversations'])}</b></td>"
        f"<td>{r['resolved']}<div class='muted'>{_rate_label(r['resolved'], r['handed_off'])}</div></td></tr>"
        for r in sorted(conversion, key=lambda r: r["name"])
    ) or ("<tr><td colspan='4'><div class='empty'><b>近 30 日沒有對話可以算轉換率</b>"
          "<span>轉換率的分母是進線對話，沒有對話就沒有比率，這裡不會拿 0% 混充。<br>"
          "先到 <a href='/admin/tenants'>品牌管理</a> 確認 LINE 有接上；"
          "已經有人在等真人的話會出現在 <a href='/admin/handoffs'>客服工作台</a>。</span></div></td></tr>")

    slow_list = [
        f"<tr><td><b>{html.escape(r['name'])}</b><div class='muted'>{html.escape(r['slug'])}</div></td>"
        f"<td><a href='/admin/conversations/{int(r['conversation_id'])}'>#{int(r['conversation_id'])}</a>"
        f"<div class='muted'>{html.escape(r['channel'])}</div></td>"
        f"<td>{r['slow_turns']}</td><td><b>{_ms_label(r['worst_latency_ms'])}</b></td>"
        f"<td>{_ms_label(r['avg_latency_ms'])}</td>"
        f"<td>{_taipei(r['last_at']):%m-%d %H:%M}</td></tr>"
        for r in slow
    ]
    slow_rows, slow_more = _fold_rows(slow_list, 10, _SLOW_HEAD)
    slow_rows = slow_rows or (f"<tr><td colspan='6'><div class='empty'><b>近 30 日沒有超過 {SLOW_REPLY_MS // 1000} 秒的回覆</b>"
          "<span>這是好消息，但也可能是還沒有足夠的流量。<br>"
          "想確認機器人真的在回答，到 <a href='/admin/conversations'>對話紀錄</a> 看幾通；"
          "整體延遲分佈在 <a href='/admin/usage'>使用量</a>。</span></div></td></tr>")

    question_list = [
        f"<tr><td><b>{html.escape(r['name'])}</b><div class='muted'>{html.escape(r['slug'])}</div></td>"
        f"<td>{html.escape(r['question'])}</td>"
        f"<td>{r['times']}</td><td>{r['askers']}</td>"
        f"<td>{_taipei(r['last_at']):%m-%d %H:%M}</td></tr>"
        for r in questions
    ]
    question_rows, question_more = _fold_rows(question_list, 10, _QUESTION_HEAD)
    question_rows = question_rows or ("<tr><td colspan='5'><div class='empty'><b>還沒有問句達到上榜門檻</b>"
          "<span>要至少兩位不同顧客問過同一句話才會進榜——只有一個人問過的不算熱門。<br>"
          "想看顧客實際問了什麼，到 <a href='/admin/conversations'>對話紀錄</a>；"
          "想看答不出來的那些，到 <a href='/admin/gaps'>知識熱點</a>。</span></div></td></tr>")

    def _csv(dataset: str, label: str) -> str:
        return (f"<a class='ghost' href='/admin/reports.csv?dataset={dataset}&period={period}"
                f"{'&brand=' + brand_key if brand_key else ''}'>{label}</a>")

    return _page("日／週／月報表", f"""
<div class="card"><h2>客服營運報表</h2>{scope_bar}
<details class="help-fold"><summary>數字怎麼算？</summary>
<p class="muted">時間一律以台北時區切分。首次回應＝顧客轉真人到客服接手；處理時長＝接手到結案。
沒有樣本的欄位顯示「—」，不會用 0 混充。每一張表都可以單獨匯出 CSV，
匯出的是統計數字，不含顧客的對話逐字稿。表格依品牌排列，同一個品牌新的日期在前。</p></details>
<div class="actions">{tabs}</div></div>
<div class="card"><h2>{_REPORT_PERIODS[period]}指標（近 180 天，最多 200 列）</h2>
<div class="actions">{_csv('kpi', '匯出這張表 CSV')}</div>
<table>{_KPI_HEAD}{body_rows}</table>{body_more}</div>
<div class="card"><h2>轉人工轉換率（近 30 日）</h2>
<p class="muted">問的是「這 30 天進來的對話，有幾成最後找了真人」，以<b>對話</b>為單位去重，
同一通開過兩張工單只算一次。這跟上表的「AI 自助率」不是同一個算法：那一欄的分子分母
各自照建立時間分桶，跨桶時會錯位；要看趨勢用上表，要回答「幾成需要真人」看這張。</p>
<div class="actions">{_csv('conversion', '匯出這張表 CSV')}</div>
<table><tr><th>品牌</th><th>近 30 日對話</th><th>其中轉真人</th><th>轉人工轉換率</th><th>已結案／結案率</th></tr>
{conversion_rows}</table></div>
<div class="card"><h2>慢回覆（近 30 日，回應超過 {SLOW_REPLY_MS // 1000} 秒）</h2>
<p class="muted">門檻跟智慧學習的慢回覆判定同一條線，所以這裡列出來的對話，
就是那邊會挑成候選的同一批。點對話編號可以直接看完整時間軸。</p>
<div class="actions">{_csv('slow', '匯出這張表 CSV')}</div>
<table>{_SLOW_HEAD}{slow_rows}</table>{slow_more}</div>
<div class="card"><h2>熱門問題排行（近 30 日）</h2>
<p class="muted">只列<b>至少兩位不同顧客</b>都問過、且 60 字以內的句子。這道門檻同時是隱私設計：
夾帶電話或地址的訊息只有本人講得出來，過不了「兩位不同顧客」這一關，所以不會被搬上報表或 CSV。
想看答不出來的問題，那是另一份清單：<a href="/admin/gaps">知識熱點</a>。</p>
<div class="actions">{_csv('questions', '匯出這張表 CSV')}</div>
<table>{_QUESTION_HEAD}{question_rows}</table>{question_more}</div>""")


# 這條字面路徑必須留在任何 /reports/{...} 參數路由之前。FastAPI 按註冊順序比對，
# 參數路由排前面的話，"export" 會被拿去轉型別，使用者收到 422，
# 而路由清單、log 與 app.openapi() 看起來全都正常——那種壞法只有真的送一個
# 請求進去才看得見（tests/test_admin_reports_live.py 每個 dataset 都真的打一次）。
@router.get("/reports.csv")
async def reports_csv(request: Request, dataset: str = "kpi", period: str = "day",
                      brand: str = "", csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _forbidden()
    # 兩個查詢參數都走白名單再回退，跟頁面同一個規則：外部值不進 SQL，也不進檔名。
    dataset = dataset if dataset in _CSV_EXPORTS else "kpi"
    period = period if period in _REPORT_PERIODS else "day"
    _brands, _chosen, tenant_ids = _report_scope(request, actor, brand)
    stem, header, to_row = _CSV_EXPORTS[dataset]
    rows = await _fetch_report(request, dataset, tenant_ids, period)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(header)
    for row in rows:
        writer.writerow(to_row(row))
    suffix = f"-{period}" if dataset == "kpi" else ""
    return Response(
        # BOM 是給 Excel 的：沒有它，中文欄名在台灣的 Excel 開起來是亂碼。
        "\ufeff" + output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{stem}{suffix}.csv"'},
    )


@router.get("/usage", response_class=HTMLResponse)
async def usage_observability(request: Request, csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    tenant_ids = None if actor.role == "admin" else sorted(actor.tenant_ids)
    async with request.app.state.pool.acquire() as conn:
        usage_rows = await conn.fetch(USAGE_SQL, tenant_ids)
    totals = {key: sum(int(row[key] or 0) for row in usage_rows)
              for key in ("active_records", "customer_messages", "assistant_messages", "cache_answers", "model_answers")}
    rows = "".join(
        f"<tr><td><b>{html.escape(row['name'])}</b><div class='muted'>{html.escape(row['slug'])}</div></td>"
        f"<td>{row['active_records']}</td><td>{row['customer_messages']}</td><td>{row['assistant_messages']}</td>"
        f"<td>{row['cache_answers']}</td><td>{row['local_answers']}</td><td>{row['model_answers']}</td>"
        f"<td>{row['unclassified_answers']}</td><td>{row['human_answers']}</td><td>{row['handoffs']}</td>"
        f"<td>{row['avg_latency'] if row['avg_latency'] is not None else '—'} ms<div class='muted'>{row['latency_samples']} 筆有紀錄</div></td></tr>"
        for row in usage_rows
    ) or _no_brand_rows_empty_state(actor, 11)
    return _page("使用量", f"""
<div class="stats"><div class="stat"><b>{totals['active_records']}</b><span>近 30 日有活動的對話紀錄</span></div>
<div class="stat"><b>{totals['customer_messages']}</b><span>顧客訊息</span></div>
<div class="stat"><b>{totals['model_answers']}</b><span>模型回答路徑</span></div>
<div class="stat"><b>{totals['cache_answers']}</b><span>快取回答</span></div></div>
<div class="card"><h2>各品牌近 30 日使用量</h2>
<p class="pill">目前尚未保存供應商回傳的 Token 用量，因此無法精確顯示金額；本頁不會用字數猜成本。</p>
<p class="muted">同一品牌、通道與顧客長期共用一筆對話紀錄；「模型路徑」是最終回答分類，不等於模型 API 呼叫次數。延遲只平均有留下整輪耗時的回答。</p>
<table><tr><th>品牌</th><th>有活動紀錄</th><th>顧客訊息</th><th>客服回答</th><th>快取</th><th>本地／流程</th><th>模型路徑</th><th>未分類</th><th>人工</th><th>工單</th><th>有紀錄的整輪延遲</th></tr>{rows}</table></div>""")


def _preview_page(tenants, *, selected_id: int = 0, question: str = "",
                  result=None, result_options=(), notice: str = "", error: bool = False) -> HTMLResponse:
    options = "".join(
        f"<option value='{tenant.id}' {'selected' if tenant.id == selected_id else ''}>"
        f"{html.escape(tenant.name)}（{html.escape(tenant.slug)}）</option>"
        for tenant in tenants
    )
    result_html = ""
    if result is not None:
        public_sources = [safe for source in result.sources if (safe := _safe_public_source(source))]
        sources = "".join(
            f"<li><a href='{html.escape(source)}' target='_blank' rel='noopener noreferrer'>{html.escape(source)}</a></li>"
            for source in public_sources
        ) or ("<li><div class='empty slim'><b>沒有可公開顯示的來源</b>"
              "<span>答案不是從知識文件引用來的；該有依據就到 "
              "<a href='/admin/knowledge'>回答修訂</a> 補內容。</span></div></li>")
        route_label = "建議轉人工" if result.handoff else html.escape(result.model_used or "未分類")
        model_call = "可能是" if result.model_used in {"flash", "pro"} else "否或無法確認"
        next_steps = "".join(f"<span class='pill'>{html.escape(option)}</span> " for option in result_options) or (
            "<div class='empty slim'><b>沒有可按的下一步</b>"
            "<span>顧客得自己想下一句；該引導就到 "
            "<a href='/admin/knowledge'>回答修訂</a> 調整。</span></div>")
        result_html = f"""<div class='card'><div class='ticket-head'><h2>試問結果</h2><span class='pill'>{route_label}</span></div>
<div class='meta-chips'><span class='pill ok'>未建立對話或工單</span>
<span class='pill'>{result.latency_ms} ms</span>
<span class='pill'>相關度 {result.top_score:.3f}</span>
<span class='pill'>呼叫模型：{model_call}</span></div>
<span class='sub'>顧客會看到的回答</span><div class='ticket'>{html.escape(result.text).replace(chr(10), '<br>')}</div>
<span class='sub'>顧客可選的下一步</span><div>{next_steps}</div>
<details><summary>回答依據（{len(public_sources)} 個來源）</summary><ul>{sources}</ul></details></div>"""
    notice_html = (f"<p class='pill {'warn' if error else 'ok'}'>{html.escape(notice)}</p>"
                   if notice else "")
    return _private_page("單題試問", f"""
<div class='card'><h2>單題試問</h2>
<p class='muted'>選品牌、輸入測試問句，看實際回答路徑與耗時。
不會建立對話／工單／發 LINE；請勿輸入真實個資；未命中本地規則時可能呼叫模型產生費用。</p>{notice_html}
<form method='post' action='/admin/preview'>
<label><span>測試品牌</span><select name='tenant_id' required><option value=''>請先選擇品牌</option>{options}</select></label>
<label><span>顧客可能會怎麼問？</span><textarea name='question' maxlength='500' required placeholder='例如：我家長輩常外出，哪個方案比較適合？'>{html.escape(question)}</textarea></label>
<div class='actions'><button>開始試問</button>
<span class='muted'>額度：每人每小時 20 次、每品牌每日 100 次；失敗也計入。</span></div>
</form></div>{result_html}""")


@router.get("/preview", response_class=HTMLResponse)
async def preview_page(request: Request, csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    actor = actor_from_token(csbot_admin)
    tenants = [tenant for tenant in request.app.state.tenants.all()
               if actor and _allowed(actor, tenant.id)]
    return _preview_page(tenants)


@router.post("/preview", response_class=HTMLResponse)
async def preview_answer(request: Request, tenant_id: int = Form(...), question: str = Form(...),
                         csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    actor = actor_from_token(csbot_admin)
    tenant = request.app.state.tenants.by_id(tenant_id)
    if actor is None or tenant is None or not _allowed(actor, tenant_id):
        raise HTTPException(status_code=404, detail="preview tenant not found")
    if not same_origin(request):   # 與自動學習、官網機器人設定共用同一套可信來源（Codex C1 r2）
        return JSONResponse({"code": "ADMIN_ORIGIN_FORBIDDEN"}, status_code=403)
    tenants = [item for item in request.app.state.tenants.all() if _allowed(actor, item.id)]
    try:
        clean_question = admin_preview.validate_question(question)
    except admin_preview.PreviewInputError as exc:
        response = _preview_page(tenants, selected_id=tenant_id, notice=str(exc), error=True)
        response.status_code = 422
        return response
    request_id = uuid4()
    actor_key = str(actor.user_id) if actor.user_id is not None else actor.username
    try:
        quota = await admin_preview.reserve(
            request.app.state.pool, request_id, actor_key, actor.user_id, tenant_id, clean_question)
    except Exception:
        logger.exception("後台試問配額服務失敗")
        response = _preview_page(tenants, selected_id=tenant_id,
                                 notice="配額服務暫時無法使用，為避免費用失控，本次未執行試問。", error=True)
        response.status_code = 503
        return response
    if not quota.allowed:
        reasons = {"actor_hour": "個人最近 60 分鐘額度已滿", "tenant_day": "此品牌今日額度已滿",
                   "tenant_busy": "此品牌同時試問較多"}
        reason = reasons.get(quota.reason, "試問額度暫時不可用")
        response = _preview_page(tenants, selected_id=tenant_id,
                                 notice=f"{reason}，請稍候再試。", error=True)
        response.status_code = 429
        retry_after = {"actor_hour": "3600", "tenant_day": "86400", "tenant_busy": "120"}
        response.headers["Retry-After"] = retry_after.get(quota.reason, "120")
        return response
    try:
        from .line_menu import detect_for as detect_menu_for, response as menu_response
        from .handoff_flow import offer
        # 試問要跟顧客看到的一樣：傳這個品牌進去，非 UT 品牌不會預覽到 UT 的選單答案。
        menu_kind = detect_menu_for(tenant, clean_question)
        result_options = ()
        if menu_kind:
            menu_text, result_options = menu_response(menu_kind, tenant=tenant)
            from .chat_core import Reply
            result = Reply(text=menu_text, model_used="local-menu")
        else:
            core = ChatCore(request.app.state.retriever, pool=None,
                            usage_pool=request.app.state.pool,
                            use_embedding_memo=False)
            result = await asyncio.wait_for(
                core.handle(
                    clean_question, tenant, history=[], lang=tenant.default_lang,
                    request_id=request_id, subject_kind="admin_preview",
                    subject_id=str(request_id),
                ), timeout=25)
            if result.handoff:
                proposal = offer(result.handoff_reason or "unknown", tenant=tenant)
                result.text = proposal.text
                result_options = proposal.options
        await _finish_preview_safely(request.app.state.pool, request_id, status="succeeded",
                                     model_used=result.model_used, latency_ms=result.latency_ms)
        return _preview_page(tenants, selected_id=tenant_id, result=result, result_options=result_options,
                             notice=f"額度已使用：個人 {quota.actor_used}/20；品牌今日 {quota.tenant_used}/100。")
    except asyncio.TimeoutError:
        await _finish_preview_safely(request.app.state.pool, request_id, status="failed",
                                     error_code="TEST_QUERY_TIMEOUT")
        response = _preview_page(tenants, selected_id=tenant_id,
                                 notice="回答逾時，未建立工單或傳送訊息；本次仍計入額度。", error=True)
        response.status_code = 504
        return response
    except Exception:
        logger.exception("後台單題試問失敗 request_id=%s", request_id)
        await _finish_preview_safely(request.app.state.pool, request_id, status="failed",
                                     error_code="TEST_QUERY_FAILED")
        response = _preview_page(tenants, selected_id=tenant_id,
                                 notice="目前無法完成試問，未建立工單，也未傳送任何訊息。", error=True)
        response.status_code = 503
        return response


@router.post("/services/create")
async def create_service(request: Request, slug: str = Form(...), name: str = Form(...),
                         description: str = Form(""), csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    slug = slug.strip().lower()
    if not _valid_slug(slug) or not name.strip():
        raise HTTPException(status_code=422, detail="服務代稱或名稱格式錯誤")
    async with request.app.state.pool.acquire() as conn:
        await conn.execute("""INSERT INTO services(slug,name,description) VALUES($1,$2,$3)
            ON CONFLICT(slug) DO UPDATE SET name=EXCLUDED.name,description=EXCLUDED.description""",
                           slug, name.strip(), description.strip())
    return RedirectResponse("/admin/services", status_code=303)


# 一頁倒幾張工單。2026-09-01 瀏覽器實測：60 張全列出來，整頁 12,730px，
# 客服要滾十四個螢幕；而工單是由上往下處理的，看不到的那幾十張現在也用不到。
#
# 2026-09-02：這個數字同時也是 SQL 的 LIMIT。原本是「SQL 撈 100 張、Python 再切 20 張」，
# 於是第 101 張以後在任何路徑上都到不了——沒有網址、沒有按鈕、沒有捲軸能到達。
# 現在改成真的分頁（LIMIT/OFFSET），每一張都有一個能貼給同事的網址。
PAGE_SIZE = 30  # 2026-10-28 團隊：清單一頁可以列到 30（原 20）
# ⑥ 顧客歷史工單批次查詢的封頂：避免病態顧客（數百張工單）把右欄「處理歷程」撐爆，
# 也替這支唯讀查詢設一道上界。一頁 20 位顧客、各取最近數十張，400 足夠涵蓋。
HANDOFF_HISTORY_CAP = 400


def _page_number(raw: str, total_pages: int) -> int:
    """把網址上的 page 解析成 1..total_pages 之間的整數。

    刻意在 Python 裡自己解析、而且吃進來的是 str：宣告成 int 時 `?page=abc`
    或 `?page=`（書籤存壞、網址被截斷、同事手改網址）會讓 FastAPI 直接吐一頁
    422 JSON 驗證錯誤，客服看到的不是工作台而是一段英文錯誤訊息。
    看不懂就當第 1 頁；超出範圍就夾回最後一頁，而不是給一頁空白。
    """
    try:
        page = int(raw.strip())
    except (AttributeError, ValueError):
        page = 1
    return max(1, min(page, max(1, total_pages)))


def _handoff_is_mine(row, session: UUID | None, user_id: int | None) -> bool:
    """單一 ownership 規則：具名帳號看 user_id，其餘只認原 session。"""
    if session is None:
        return False
    assigned_user_id = row.get("assigned_user_id")
    if assigned_user_id is not None and user_id is not None:
        return assigned_user_id == user_id
    return bool(session and row.get("assigned_session_id") == session)


def _handoff_filter_sql(keyword: str, status_key: str, first_param: int,
                        channel_key: str = ""):
    """工作台的搜尋與狀態快篩，回傳 (SQL 片段, 額外參數)。

    片段一定以 ` AND ` 開頭，或是空字串——這樣呼叫端不管有沒有篩選，
    都只要把它接在既有的 WHERE 後面，不必分兩種寫法。

    `_CUSTOMER_STATUS` 定義在這支函式下面（跟工單查詢共用）。刻意共用而不是
    各寫一份：**兩頁對「處理中」的定義一旦分岔，同一張單會在兩頁各說一種狀態**，
    而那種分岔沒有人會發現。

    篩選下推到 SQL，不在 Python 裡對已取回的那 20 筆過濾——工作台是分頁的，
    在頁內過濾等於「只搜這一頁」，使用者卻以為自己搜了全部。

    `channel_key`（2026-10-06 來源計數籤）預設空字串，空就不加任何 channel 條件——
    這樣既有呼叫端不傳它也完全不受影響；非空時多比一條 `c.channel = $N`。
    """
    clauses: list[str] = []
    params: list = []
    if keyword:
        params.append(f"%{keyword}%")
        idx = first_param + len(params) - 1
        # 跟工單查詢同一組欄位。逐字稿裡就含姓名、聯絡方式與需求；
        # 品牌另外比對，因為多品牌的人常常先想到品牌再找人。
        clauses.append(f"(h.transcript ILIKE ${idx} OR t.slug ILIKE ${idx})")
    if channel_key:
        params.append(channel_key)
        idx = first_param + len(params) - 1
        # 只加 WHERE、不動既有語意：來源＝顧客進線的管道（c.channel）。
        clauses.append(f"c.channel = ${idx}")
    if status_key:
        clauses.append(_CUSTOMER_STATUS[status_key][1])
    return (" AND " + " AND ".join(clauses) if clauses else ""), params


@router.get("/handoffs", response_class=HTMLResponse)
async def handoffs(request: Request, csbot_admin: str | None = Cookie(default=None),
                   # 網址上叫 page，程式裡也叫 page——這個名字不會遮蔽任何內建函式。
                   # （前身叫 all／show_all，因為 all 會遮蔽 Python 內建的 all()。）
                   page: str = Query("1", alias="page"),
                   # 2026-09-09：搜尋與狀態快篩本來全站只有「工單查詢」有。
                   # 客服每天用的是這一頁，要找特定顧客卻得換一頁重來——
                   # 搬過來之後兩頁的網址參數也對得起來（q／status 同名同義）。
                   # 寫成純字串預設值而不是 `Query("")`：這一頁有一批測試直接
                   # 呼叫 handoffs()，不經過 FastAPI 的依賴解析——那時 `Query("")`
                   # 會原封不動地當成參數值傳進來，`q.strip()` 直接 AttributeError。
                   # 純預設值在兩條路徑上行為一致（FastAPI 照樣認得是查詢參數）。
                   q: str = "", status: str = "",
                   # 2026-10-06 來源計數籤：?channel= 做伺服器端來源篩選（純連結、免 JS）。
                   # 純字串預設值的理由同 q／status：有一批測試直接呼叫 handoffs()，不走依賴解析。
                   channel: str = "", reply: str = ""):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    allowed_ids = [t.id for t in request.app.state.tenants.all() if actor and _allowed(actor, t.id)]
    keyword = q.strip()[:80]
    status_key = status if status in _CUSTOMER_STATUS else ""
    channel_key = (channel or "").strip()[:40]
    filter_qs = urlencode({k: v for k, v in (("q", keyword), ("status", status_key),
                                             ("channel", channel_key)) if v})
    # 「我正在處理」這個數字要在查詢前先知道自己是誰，才能交給資料庫去數。
    # 舊寫法是從撈回來的那一批裡數，分頁之後第 2 頁就會變成 0——
    # 我的工單全在第 1 頁，但畫面會說我手上沒有工單。
    current_session = _agent_session(request.cookies.get(AGENT_COOKIE))
    current_user_id = getattr(actor, "user_id", None)
    async with request.app.state.pool.acquire() as conn:
        # 先問總數，才知道有幾頁、要不要把使用者要的頁碼夾回範圍內。
        totals_filter, totals_params = _handoff_filter_sql(keyword, status_key, 4, channel_key)
        totals = await conn.fetchrow(f"""
            SELECT count(*) FILTER (WHERE h.resolved_at IS NULL) AS open_total,
                   count(*) FILTER (WHERE h.resolved_at IS NOT NULL) AS done_total,
                   count(*) FILTER (WHERE h.resolved_at IS NULL
                                      AND h.assigned_session_id IS NULL) AS waiting_total,
                   count(*) FILTER (WHERE h.resolved_at IS NULL AND $2::uuid IS NOT NULL AND CASE
                       WHEN h.assigned_user_id IS NOT NULL AND $3::bigint IS NOT NULL
                         THEN h.assigned_user_id = $3
                       ELSE h.assigned_session_id = $2::uuid
                   END) AS mine_total,
                   count(*) AS all_total,
                   -- 上面四個數字**刻意不吃篩選**：它們是這一頁的全局狀態
                   -- （現在總共有幾件沒結案），搜一個名字不該讓「未結案 44 件」變成 1。
                   -- 只有分頁要看篩過之後還剩幾張，否則會算出多餘的空白頁。
                   count(*) FILTER (WHERE TRUE{totals_filter}) AS filtered_total,
                   -- 來源計數籤（2026-10-06）：各通路的**未結案**數，一次查回來不另開往返。
                   -- 這裡不吃 keyword／status／channel 篩選，與上面四個全局數字同性質，
                   -- 所以各通路加總＝open_total。NULL channel 收進 'other'，避免 agg 報錯。
                   (SELECT jsonb_object_agg(src, cnt) FROM (
                        SELECT COALESCE(c2.channel, 'other') AS src, count(*) AS cnt
                          FROM handoffs h2
                          JOIN conversations c2 ON c2.id = h2.conversation_id
                          JOIN tenants t2 ON t2.id = c2.tenant_id
                         WHERE t2.id = ANY($1::int[]) AND h2.resolved_at IS NULL
                         GROUP BY COALESCE(c2.channel, 'other')) s) AS channel_counts
            FROM handoffs h
            JOIN conversations c ON c.id = h.conversation_id
            JOIN tenants t ON t.id = c.tenant_id
            WHERE t.id = ANY($1::int[])
        """, allowed_ids, current_session, current_user_id, *totals_params)
        all_total = int(totals["all_total"]) if totals else 0
        listed_total = int(totals["filtered_total"]) if totals else 0
        total_pages = max(1, -(-listed_total // PAGE_SIZE))  # 無條件進位
        current_page = _page_number(page, total_pages)
        offset = (current_page - 1) * PAGE_SIZE
        # 在第 3 頁按下結案，就回第 3 頁；有搜尋條件時連條件一起帶回來。
        # 原本一律回第 1 頁的無條件清單，等於「處理一張就要重新搜一次、翻兩次頁」。
        back_to = f"/admin/handoffs?page={current_page}" + (f"&{filter_qs}" if filter_qs else "")
        return_field = (f"<input type='hidden' name='return_to' "
                        f"value='{html.escape(back_to)}'>")
        rows_filter, rows_params = _handoff_filter_sql(keyword, status_key, 2, channel_key)
        limit_at = 2 + len(rows_params)
        rows = await conn.fetch(f"""
            SELECT h.id, h.conversation_id, t.slug, c.channel, h.reason, h.transcript, h.lang,
                   h.created_at, h.resolved_at, h.assigned_session_id, h.assigned_agent_name,
                   h.assigned_user_id,
                   h.assigned_at,
                   h.escalation_count, h.last_escalated_at, c.tenant_id,
                   h.summary, h.summary_at, h.resolution_status,
                   m.id AS member_id,
                   -- 顧客的名字與頭像（2026-09-09 團隊：「有 LINE 的資料就要顯示出來
                   -- 包含照片」）。members 已經 LEFT JOIN 在下面，直接多帶兩欄就好，
                   -- 不必再開一條查詢——LINE 會員 14 位裡 13 位有頭像。
                   m.display_name AS member_name, m.picture_url AS member_picture,
                   -- 顧客傳過來的圖片（團隊：「/admin/media 同步在留言清單中，也要有」）。
                   -- media_messages 有指向 conversations 的外鍵，所以是這張表少數
                   -- 能直接接起來的關聯——不像 members 要靠三個欄位對。
                   -- 只取已存下來的（received 的還沒有內容可看，reviewed 是已審過的）。
                   -- LIMIT 4：工單卡不是相簿，四張足以判斷「他傳了什麼」，
                   -- 再多會把展開後的卡片撐長，那正是這一頁 09-08 剛治好的病。
                   (SELECT array_agg(mm.id ORDER BY mm.created_at DESC)
                      FROM (SELECT id, created_at FROM media_messages
                             WHERE conversation_id = h.conversation_id
                               AND status IN ('stored', 'reviewed')
                             ORDER BY created_at DESC LIMIT 4) mm) AS media_ids
            FROM handoffs h
            JOIN conversations c ON c.id = h.conversation_id
            JOIN tenants t ON t.id = c.tenant_id
            -- 會員檔案的連結。members 的唯一鍵自 026 起含 channel_account_id，所以同一個人
            -- 可能有兩列（E2：舊寫法 acct=0 與 LINE 進線的真實帳號）；直接 JOIN 會讓同一張
            -- 工單出現兩次、而且姓名頭像可能接到空白那列（2026-09-11 團隊：「欄位要正確」）。
            -- LATERAL 只取一列：有姓名的優先，其次是目前啟用帳號那列。
            -- LEFT JOIN 是必要的：022 遷移之前的舊對話沒有對應的會員列，
            -- 用 INNER JOIN 會讓那些工單整張從工作台消失。
            LEFT JOIN LATERAL (
                SELECT mm.id, mm.display_name, mm.picture_url
                  FROM members mm
                 WHERE mm.tenant_id = c.tenant_id
                   AND mm.channel = c.channel
                   AND mm.external_user_id = c.external_user_id
                 ORDER BY (NULLIF(BTRIM(mm.display_name), '') IS NOT NULL) DESC,
                          (mm.channel_account_id IN (SELECT tc.id FROM tenant_channels tc
                                                      WHERE tc.tenant_id = c.tenant_id
                                                        AND tc.kind = c.channel AND tc.is_active)) DESC,
                          mm.id
                 LIMIT 1) m ON TRUE
            WHERE t.id = ANY($1::int[]){rows_filter}
            -- 未結案的排前面，而且**等最久的排最前面**。
            -- 2026-09-01 瀏覽器實測：原本寫 created_at DESC（最新在前），
            -- 44 張未結案裡等最久的那位排在第 44 張，客服要捲過 43 張才看得到他。
            -- 已結案的最近處理的排前面——那是查紀錄，不是待辦。
            --
            -- 三個鍵各自負責一件事，別合併：
            --   1. 未結案 (false) 排在已結案 (true) 前面
            --   2. 只對未結案生效：等最久的先出來
            --   3. 只對已結案有意義：最近結案的先出來（未結案這欄是 NULL，不影響）
            -- 曾經寫成 `h.resolved_at NULLS FIRST` 當第一鍵，那對已結案列等於
            -- resolved_at ASC，變成「最早結案的排最前面」——跟這段註解說的相反。
            -- 是 tests/test_workbench_ordering_db.py 讓資料庫真的排一次才抓出來的。
            -- h.id 是最後一道平手鍵，分頁之後才加的。前三個鍵有可能平手
            -- （同一秒進來的兩張未結案工單），平手時資料庫不保證每次回傳同樣的順序，
            -- 於是同一張工單可能在第 1 頁和第 2 頁各出現一次、也可能兩頁都沒有——
            -- 「有一位顧客在翻頁時消失了」是這種分頁最典型也最難查的錯。
            ORDER BY (h.resolved_at IS NOT NULL),
                     CASE WHEN h.resolved_at IS NULL THEN h.created_at END ASC,
                     h.resolved_at DESC,
                     h.id ASC
            LIMIT ${limit_at} OFFSET ${limit_at + 1}
        """, allowed_ids, *rows_params, PAGE_SIZE, offset)

        # ⑥ 顧客歷史工單（唯讀、單支批次查詢）：為當頁每位顧客撈其所有 handoffs（跨單、跨頁），
        # 供右欄「處理歷程」檢視與「工單 N」計數用。身分鍵＝conversations 的
        # (tenant_id, channel, external_user_id)——比 member_id 穩：026 之後同一人可能有兩列
        # members，用它分組會把同一人的歷史拆開。收集當頁各列的來源對話 id→一次查→Python 依
        # 來源對話分組，避免 N+1。純讀：只 SELECT，不新增也不改任何寫入端點或既有 totals/rows 查詢。
        page_conv_ids = [int(r["conversation_id"]) for r in rows if r.get("conversation_id")]
        history_by_conv: dict[int, list] = {}
        if page_conv_ids:
            history_rows = await conn.fetch("""
                SELECT c0.id AS src_conv,
                       h2.id AS h_id, h2.conversation_id AS h_conv,
                       h2.created_at AS h_created, h2.resolved_at AS h_resolved,
                       h2.resolution_status AS h_resolution, h2.reason AS h_reason,
                       h2.summary AS h_summary, h2.transcript AS h_transcript,
                       h2.assigned_session_id AS h_assigned
                  FROM conversations c0
                  -- 同一位顧客的所有對話：靠 (品牌, 管道, 外部使用者 id) 三欄對齊。
                  -- external_user_id IS NULL 的舊對話不參與配對（= 自成一類、只看本單）。
                  JOIN conversations c2
                    ON c2.tenant_id = c0.tenant_id AND c2.channel = c0.channel
                   AND c2.external_user_id = c0.external_user_id
                   AND c0.external_user_id IS NOT NULL
                  JOIN handoffs h2 ON h2.conversation_id = c2.id
                  JOIN tenants t2 ON t2.id = c2.tenant_id
                 WHERE c0.id = ANY($1::bigint[]) AND t2.id = ANY($2::int[])
                 ORDER BY h2.created_at DESC
                 LIMIT $3 OFFSET $4
            """, page_conv_ids, allowed_ids, HANDOFF_HISTORY_CAP, 0)
            for hr in history_rows:
                src = hr.get("src_conv")
                if src is None:
                    continue
                history_by_conv.setdefault(int(src), []).append(hr)

    now = datetime.now(timezone.utc)
    # 這幾份清單只在「連統計查詢都沒回話」時當備援用，正常情況下數字一律來自資料庫。
    open_rows = [r for r in rows if r["resolved_at"] is None]
    waiting_rows = [r for r in open_rows if r["assigned_session_id"] is None]
    mine_rows = [r for r in open_rows
                 if _handoff_is_mine(r, current_session, current_user_id)]
    handled_rows = [r for r in rows if r["resolved_at"] is not None]

    def age_label(created_at, resolved_at=None) -> str:
        """等了多久。已結案的算到結案為止，不是算到現在。

        2026-09-01：原本一律用 now - created_at，於是已結案工單的「等待時間」
        會永遠長大——一張早就處理完的單子，過一個月再看會寫「等待 672 小時」。
        我自己就被這個數字誤導過，以為有顧客等了 28 天沒人理，
        實際上那張早就結案了，真正還在等的最久是 612 小時。
        顯示假的急迫感，跟漏掉真的急迫感一樣糟。
        """
        created = created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
        end = now
        if resolved_at is not None:
            end = resolved_at if resolved_at.tzinfo else resolved_at.replace(tzinfo=timezone.utc)
        minutes = max(0, int((end - created).total_seconds() // 60))
        if minutes < 1:
            return "剛剛進線"
        if minutes < 60:
            return f"等待 {minutes} 分"
        return f"等待 {minutes // 60} 小時 {minutes % 60} 分"

    # 四個總數全部來自資料庫的統計查詢，不受這一頁的 LIMIT/OFFSET 影響。
    # 「我正在處理」2026-09-02 也改成資料庫算：分頁之後我的工單只會在第 1 頁，
    # 若還從 rows 數，翻到第 2 頁就會顯示「我正在處理 0」——那是假的。
    open_total = (totals["open_total"] if totals else len(open_rows))
    done_total = (totals["done_total"] if totals else len(handled_rows))
    waiting_total = (totals["waiting_total"] if totals else len(waiting_rows))
    mine_total = (totals["mine_total"] if totals else len(mine_rows))
    # 2026-10-30 團隊 十八追 D3：KPI 數字變超連結，點數字跳到對應篩選。
    stats = (
        f"<div class='stats'>"
        f"<a class='stat' href='/admin/handoffs?status=waiting' title='只看待接手工單'>"
        f"<b>{waiting_total}</b><span>等待接手</span></a>"
        f"<a class='stat' href='/admin/handoffs?status=active' title='只看處理中工單'>"
        f"<b>{mine_total}</b><span>我正在處理</span></a>"
        f"<a class='stat' href='/admin/handoffs' title='清除篩選、看所有未結案'>"
        f"<b>{open_total}</b><span>尚未結案</span></a>"
        f"<a class='stat' href='/admin/handoffs?status=done' title='只看近期已結案'>"
        f"<b>{done_total}</b><span>最近已完成</span></a>"
        f"</div>"
    )
    # 來源計數（2026-10-06）：各通路未結案數。asyncpg 的 jsonb 以字串回來（本專案無全域 codec），
    # 所以字串就 json.loads；FakeConn／舊假資料沒有這個鍵，.get 回 None 時當成沒有分布。
    raw_counts = totals.get("channel_counts") if totals else None
    if isinstance(raw_counts, (bytes, bytearray)):
        raw_counts = raw_counts.decode("utf-8")
    if isinstance(raw_counts, str):
        try:
            raw_counts = json.loads(raw_counts)
        except ValueError:
            raw_counts = None
    channel_counts = ({str(k): int(v) for k, v in raw_counts.items()}
                      if isinstance(raw_counts, dict) else {})

    def row(r, index=0):
        done = r["resolved_at"] is not None
        mine = _handoff_is_mine(r, current_session, current_user_id)
        card_class = "done" if done else ("mine" if mine else "open")
        status = (
            "<span class='pill ok'>已處理</span>" if done
            else ("<span class='pill sel'>我正在服務</span>" if mine
                  else "<span class='pill wait'>等待客服接手</span>")
        )
        age = html.escape(age_label(r["created_at"], r["resolved_at"]))
        # ⑥ 引用原始問題：取顧客最初那句話（逐字稿第一行非空內容），去掉「顧客：」之類前綴。
        # data-quote 給 JS 填入回覆框（純前端、不另開端點）；blockquote 讓無 JS 時也看得到原問題。
        orig_q = next((ln.strip() for ln in (r["transcript"] or "").splitlines() if ln.strip()), "")
        for _pfx in ("顧客：", "顧客:", "客人：", "訪客：", "使用者："):
            if orig_q.startswith(_pfx):
                orig_q = orig_q[len(_pfx):].strip()
                break
        quote_block = (f"<details class='wb-quote-src'>"
                       f"<summary class='wb-quote' data-quote='{html.escape(orig_q)}'>"
                       f"⮪ 引用原始問題</summary>"
                       f"<blockquote class='wb-quote-text'>"
                       f"{html.escape(orig_q) or '（沒有擷取到顧客最初的提問）'}</blockquote></details>")
        if done:
            # 狀態籤已經寫著「已處理」，控制區再印一次是純粹的重複佔位
            # （2026-09-04 團隊 看截圖指出畫面太鬆）。有結案結果就說結果。
            outcome = RESOLUTION_LABELS.get(r["resolution_status"] or "")
            controls = (f"<span class='muted'>結案：{html.escape(outcome)}</span>"
                        if outcome else "")
        elif r["assigned_session_id"] is None:
            controls = (f"<form method='post' action='/admin/handoffs/{r['id']}/claim'>"
                        f"{return_field}"
                        f"<button type='submit' class='handoff-claim-primary' data-needs-online aria-label='接手第 {r['id']} 號顧客' title='接手顧客並開始服務'>接手後直接回覆</button></form>")
        elif mine:
            # 2026-10-28 團隊 追修 v2：reply form 改橫式濃縮，標題收成小字、
            # textarea 與送出鈕橫排、結案 form 折入 .handoff-resolve-fold。
            # 既有測試關鍵字（直接回覆顧客 / 立即傳送回覆 / 結案並切回智能客服 /
            # 已接手 / 追問需求 / 忙線留言）全部保留。
            controls = (f"<form class='handoff-reply-panel handoff-direct-reply' method='post' action='/admin/handoffs/{r['id']}/reply' aria-label='直接回覆顧客'>"
                        f"{return_field}"
                        f"<p class='ticket-tools' aria-label='快捷回覆'>"
                        f"<b>直接回覆顧客</b>"
                        f"<span class='muted'>可使用下方快速回答，再自行調整內容。</span>"
                        f"<button type='button' class='quick-reply' data-template='您好，我是客服人員，已接手為您確認。請稍等一下，我先看前面的對話。'>已接手</button>"
                        f"<button type='button' class='quick-reply' data-template='我需要再跟您確認一個小問題：請問您主要想了解定位鞋墊、Ultra Tag App，還是方案報價呢？'>追問需求</button>"
                        f"<button type='button' class='quick-reply' data-template='目前客服暫時忙線，請留下電話或 Email 與需求，我們會轉交專人回覆。'>忙線留言</button>"
                        f"<details class='reply-guidance'><summary>回覆節奏</summary>"
                        f"先安撫，再回答；資料不足時一次只問一件事。</details>"
                        f"{quote_block}</p>"
                        f"<label><span>客服回覆</span>"
                        f"<div class='reply-row'>"
                        f"<textarea name='message' maxlength='1000' required "
                        f"placeholder='輸入要傳給顧客的內容；建議 300 字內，先回答再追問一件事。'></textarea>"
                        f"<button type='submit'>立即傳送回覆</button>"
                        f"</div></label>"
                        f"</form>"
                        f"<details class='handoff-resolve-fold'><summary>結案</summary>"
                        f"<form method='post' action='/admin/handoffs/{r['id']}/resolve'>"
                        f"{return_field}"
                        f"<select name='resolution_status'><option value='solved'>已解決</option><option value='no_response'>顧客未回應</option><option value='duplicate'>重複單</option><option value='transferred'>轉出處理</option><option value='needs_followup'>待追蹤</option></select><button class='ghost'>結案並切回智能客服</button></form>"
                        f"</details>")
        else:
            controls = f"<span class='pill'>已由 {html.escape(r['assigned_agent_name'] or '其他客服')} 接手</span>"
        # 對話紀錄預設收合。2026-09-01 瀏覽器實測：60 張工單全部攤開，整頁高 16,435px，
        # 等於 18 個螢幕；客服要滾十幾次才滾得到底，等最久的那位根本看不到。
        # 用原生 <details> 收合，不需要 JavaScript，鍵盤和螢幕閱讀器也都吃得到。
        # 前三張維持展開——那是最該立刻處理的三位顧客，一進頁面就要看到內容。
        transcript_raw = r["transcript"] or ""
        # 2026-10-16（團隊 全 A）：對話改氣泡 UI、顧客左灰、客服右藍、機器人左淺藍。
        # per-line parse 保留 .handoff-transcript class 給既有測試定位。
        transcript_bubbles = _handoff_bubbles(transcript_raw)
        first_line = next((ln.strip() for ln in transcript_raw.splitlines() if ln.strip()), "")
        preview = html.escape(first_line[:40]) + ("…" if len(first_line) > 40 else "")
        # 2026-10-28 團隊 #13：右欄完整對話紀錄預設展開並呈現最新內容。
        # 原規則「只有第 1 頁的前三張展開」收掉——未結案全展開讓最新訊息直接看得見。
        # 已結案的仍然收合，不佔視覺重點。配合下方 JS 把 .handoff-transcript 捲到底。
        open_attr = " open" if r["resolved_at"] is None else ""
        # ⑨ 對話快捷切換（2026-10-06）：右欄完整對話可切成「只看有工單的對話」。
        # 本頁的 <pre> 是這張工單的對話快照（轉真人前的往來），沒有「別張工單的訊息」
        # 可分；所以把「有工單的對話」實作成「隱藏自動客服機器人那幾句閒聊、只留顧客與
        # 真人往來」——最小視覺切換。按鈕只在寬螢幕＋有 JS 的右欄顯示（CSS），窄螢幕／無 JS
        # 時隱藏＝不是死按鈕；<pre> 內容與渲染長度完全不動（純前端換 textContent）。
        # ⑥ 完整對話（＝右欄「檢視」下拉的預設視圖）。保留 <details class='ticket-log'> 與
        # 「完整對話紀錄」摘要字樣（既有測試與下方 JS 都靠它定位）；「僅工單訊息」與「處理歷程」
        # 由 convo_view 外層的下拉切換，純前端換顯示，不動這裡 server 吐出的 <pre> 內容。
        transcript_block = (f"<details class='ticket-log'{open_attr}>"
                            f"<summary>完整對話紀錄{f'：{preview}' if preview else ''}</summary>"
                            f"<div class='handoff-transcript'>{transcript_bubbles}</div></details>")
        colleagues = [ag for ag in roster_by_tenant.get(r["tenant_id"], [])
                      if str(ag["session_id"]) != str(current_session)]
        if mine and colleagues:
            options_html = "".join(
                f"<option value='{ag['session_id']}'>{html.escape(ag['display_name'])}"
                f"{'（忙碌）' if ag['status'] == 'busy' else ''}</option>"
                for ag in colleagues)
            reassign_form = (f"<form method='post' action='/admin/handoffs/{r['id']}/reassign'"
                             f" class='actions'>"
                             f"{return_field}"
                             f"<select name='target_session'>{options_html}</select>"
                             f"<button class='ghost'>轉給同事</button></form>")
        elif mine:
            reassign_form = "<span class='muted'>目前沒有其他在線同事可轉派</span>"
        else:
            reassign_form = ""
        events = events_by_id.get(r["id"], [])
        handled = _handled_by(events)
        handled_html = (f"<span class='pill'>處理過：{html.escape('、'.join(handled))}</span>"
                        if handled else "")
        kind_labels = {"created": "建單", "claim": "接手", "reply": "回覆",
                       "note": "注記", "reassign": "轉派", "escalate": "顧客催促",
                       "resolve": "結案", "reply_failed": "回覆送出失敗・請重試"}
        # 送出狀態直接掛在事件上：reply 只在 LINE push「平台已接受」時才記
        # （見 reply_handoff 的 fail-closed），所以標「已送出」（不宣稱已讀／已送達）；
        # 送失敗記成 reply_failed，客服重整後仍看得到、可自行重送。
        event_rows = "".join(
            f"<li data-kind='{html.escape(e['kind'])}'>"
            f"<span class='event-time'>{_tw_time(e['at'])}</span>"
            f"<b>{html.escape(e['actor'])}</b>"
            f"　{kind_labels.get(e['kind'], e['kind'])}"
            f"{'（已送出）' if e['kind'] == 'reply' else ''}"
            f"{('：' + html.escape((e['detail'] or '')[:120])) if e['detail'] else ''}</li>"
            for e in events)
        note_form = (f"<form method='post' action='/admin/handoffs/{r['id']}/note' class='actions'>"
                     f"{return_field}"
                     f"<input name='message' maxlength='500' required placeholder='留一句注記給同事'>"
                     f"<button class='ghost'>加注記</button></form>")
        if events or not done:
            # 沒有紀錄又已結案的卡，這一塊只是一行「處理紀錄（0 筆）」的佔位；
            # 20 張就是 20 行空白。未結案的仍要留著——同事得進得去加注記。
            history_block = (
                f"<details class='ticket-log history'><summary>處理紀錄（{len(events)} 筆）</summary>"
                f"<ul class='event-log'>{event_rows or '<li>尚無紀錄</li>'}</ul>{note_form}</details>")
        else:
            history_block = ""
        # 已催 N 次（刀 A）：同一位顧客重複要求轉真人不再開新單，
        # 催促次數直接掛在卡上，讓客服知道這位等得最不耐煩。
        summary_block = ""
        if r["summary"]:
            when = _tw_time(r["summary_at"]) if r["summary_at"] else ""
            summary_block = (f"<p class='ticket-summary'>🤖 {html.escape(r['summary'])}"
                             f"<small class='muted'>　千問摘要{('・' + when) if when else ''}</small>"
                             f"<form method='post' action='/admin/handoffs/{r['id']}/summarize'"
                             f" style='display:inline;margin-left:8px'>"
                             f"{return_field}"
                             f"<button class='ghost' style='padding:2px 8px'>重新產生</button></form></p>")
        # Codex 審查（Major）：催促標記若只活在 transcript 尾端，長對話截斷後
        # 就看不見——時間直接進 pill，不靠內文。
        # 會員檔案的入口。2026-09-04 巡查：工單卡上連顧客叫什麼都沒有，
        # 客服想看他過去留過什麼、貼了哪些標籤，只能自己切到會員名單再搜一次。
        # 對不到 member 的舊工單不給連結——一個會 403 的按鈕比沒有按鈕更糟。
        profile_link = ""
        if r["member_id"]:
            profile_link = (f"<a class='pill' href='/admin/members/{int(r['member_id'])}'>"
                            f"顧客檔案</a>")
        # 工單快照可能截短；完整對話入口沿用既有 tenant/角色授權頁。
        history_return = f"{back_to}#handoff-{int(r['id'])}"
        # ③A（團隊 2026-10-14 ③A）：pill 從「完整對話 →」改成「到完整對話頁 →」，
        # 區分「右欄下拉的本單快照」vs「這把 pill 跳到含接手後新訊息的活對話頁」。
        # 2026-10-28 團隊 A：加 js-open-conv class 讓它改成就地開 Gmail panel
        # （複用 /admin/conversations split pane 架構）、不跳頁；JS 失效時仍跳 route。
        conversation_link = (f"<a class='pill sel js-open-conv' "
                             f"data-conv-id='{int(r['conversation_id'])}' "
                             f"href='/admin/conversations/"
                             f"{int(r['conversation_id'])}?return_to={quote(history_return, safe='')}' "
                             f"aria-label='查看第 {r['id']} 號工單完整對話頁'>"
                             f"到完整對話頁 →</a>") if r.get("conversation_id") else ""
        urging = ""
        if r["escalation_count"] > 1:
            last = _tw_time(r["last_escalated_at"]) if r["last_escalated_at"] else ""
            urging = (f"<span class='pill warn'>已催 {r['escalation_count']} 次"
                      f"{('・最近 ' + last) if last else ''}</span>")
        # 2026-09-08 團隊：「列表要條列化，像是 Gmail」。
        # 做法是把整張卡包進 <details>，<summary> 就是那一行——收合時是清單、
        # 點開就是原本的完整卡片。刻意不改成「清單頁 + 詳細頁」兩頁式：
        # 客服最常做的事是掃過去找該接的那一位，多一次換頁就多一次等待。
        # 也刻意不寫 JavaScript：原生 <details> 鍵盤與螢幕閱讀器都吃得到，
        # 而這一頁的既有收合（對話紀錄、處理紀錄）本來就是這樣做的。
        #
        # 一行裡放什麼，照 Gmail 的三欄：寄件人 / 主旨摘要 / 時間。
        # 對應到工單是「品牌·來源 / 顧客在講什麼 / 等多久」。
        # 「等多久」放右邊而不是狀態籤，因為這一頁的排序鍵就是等待時間，
        # 掃視時眼睛要能沿著同一欄往下看。
        # 顧客傳過來的圖片（2026-09-09 團隊：「/admin/media 同步在留言清單中，也要有」）。
        # 放在展開後的卡片最上面，不放在收合的那一列——列上放縮圖會讓每一列高度不一，
        # 條列就不能用掃的了，而「可以用掃的」正是這一頁 09-08 改成六欄的全部理由。
        #
        # 圖片本身不內嵌，指向既有的 /admin/media/{id}/content：那條路由有自己的
        # 權限檢查與稽核，這裡繞過它自行讀檔等於多開一個沒人看守的門。
        media_ids = r["media_ids"] or []
        media_block = ""
        if media_ids:
            thumbs = "".join(
                f"<a href='/admin/media/{int(mid)}/content' target='_blank' rel='noopener'>"
                f"<img src='/admin/media/{int(mid)}/content' alt='顧客傳來的圖片' "
                f"loading='lazy'></a>"
                for mid in media_ids)
            media_block = (f"<div class='ticket-media'>"
                           f"<b>顧客傳的圖片（{len(media_ids)} 張）</b>"
                           f"<div class='media-strip'>{thumbs}</div></div>")

        # ⑥ 右欄對話檢視：工單數＋「檢視」下拉＋處理歷程清單。
        # 此顧客的所有工單來自上面那支唯讀批次查詢（history_by_conv）；撈不到（無
        # external_user_id／假資料）時退回只列本單，數字顯示「工單 1」。
        conv_id = r.get("conversation_id")
        raw_hist = history_by_conv.get(int(conv_id), []) if conv_id else []
        hist_items = [{
            "hid": int(he["h_id"]), "conv": he.get("h_conv"), "created": he.get("h_created"),
            "resolved": he.get("h_resolved"), "assigned": he.get("h_assigned"),
            "resolution": he.get("h_resolution"), "reason": he.get("h_reason"),
            "summary": he.get("h_summary"), "transcript": he.get("h_transcript") or "",
        } for he in raw_hist]
        if not hist_items:
            hist_items = [{
                "hid": int(r["id"]), "conv": conv_id, "created": r["created_at"],
                "resolved": r["resolved_at"], "assigned": r["assigned_session_id"],
                "resolution": r["resolution_status"], "reason": r["reason"],
                "summary": r["summary"], "transcript": r["transcript"] or "",
            }]
        ticket_count = len(hist_items)
        hist_list = []
        for it in hist_items:
            it_state = ("已結案" if it["resolved"] is not None
                        else ("處理中" if it["assigned"] is not None else "待接手"))
            it_first = next((ln.strip() for ln in (it["transcript"] or "").splitlines()
                             if ln.strip()), "")
            it_gist = (it["summary"] or it_first
                       or HANDOFF_REASON_LABELS.get(it["reason"], it["reason"] or ""))
            it_gist = (it_gist[:40] + "…") if len(it_gist) > 40 else it_gist
            it_date = _tw_time(it["created"]) if it["created"] else ""
            # 每列跳到該單的完整對話（既有、有授權的頁；真連結，無 JS 也能跳）。
            it_href = (f"/admin/conversations/{int(it['conv'])}"
                       f"?return_to={quote(history_return, safe='')}" if it["conv"] else "#")
            cur_cls = " wb-hist-cur" if it["hid"] == int(r["id"]) else ""
            hist_list.append(
                f"<a class='wb-histrow{cur_cls}' href='{it_href}'>"
                f"<span class='wb-hist-k'>#{it['hid']}・{html.escape(it_date)}</span>"
                f"<span class='wb-hist-g'>{html.escape(it_gist)}</span>"
                f"<span class='wb-hist-s'>{it_state}</span></a>")
        convo_history_block = (f"<div class='wb-hist' hidden>"
                               f"<p class='wb-hist-head'>此顧客的所有工單（共 {ticket_count} 張）"
                               f"，點任一列可跳到該單的完整對話。</p>"
                               f"{''.join(hist_list)}</div>")
        # ②A（團隊 2026-10-14 ②A）：砍 wb-tcount「工單 N ▸」入口，與下拉「處理歷程」
        #   目的地相同、同列相鄰、算真重疊；N 筆數併進下拉 option 小字不丟資訊。
        # ③A（團隊 2026-10-14 ③A）：下拉「完整對話」改成「本單對話快照」區分「跳頁到活對話」。
        # 2026-10-17 團隊 折 ⑥：檢視下拉收進 details、省一行。
        # 2026-10-28 團隊 ①：wb-view-fold 從 convo_view 內拉出、與 ticket-meta/ticket-more
        # 同列（.wb-headbar）；原字串「<details class='wb-view-fold'><summary>切換檢視</summary>」
        # 完整保留，位置換而已，現有測試仍會通過。
        view_fold_block = (f"<details class='wb-view-fold'><summary>切換檢視</summary>"
                           f"<div class='wb-view-bar'>"
                           f"<label class='wb-view-pick'><span class='muted'>檢視</span>"
                           f"<select class='wb-view' aria-label='切換對話檢視'>"
                           f"<option value='full'>本單對話快照</option>"
                           f"<option value='ticket'>僅工單訊息</option>"
                           f"<option value='hist'>處理歷程（{ticket_count} 張）</option></select></label></div></details>")
        # ③A：view-bar 下加一句 muted 說明，把「下方是快照」「要看活對話請按右上」講清楚。
        # 2026-10-17 團隊 砍 ⑦：拿掉說明文字（已有「到完整對話頁 →」連結、不用解釋）。
        convo_view = f"<div class='wb-convo-view'>{transcript_block}{convo_history_block}</div>"

        # 六欄由 團隊 指定（2026-09-08）：時間／來源／名稱／問題分類／負責人／狀態。
        # 每一欄各回答一個問題，順序就是客服掃視時的提問順序：
        # 什麼時候來的 → 從哪來 → 是誰 → 什麼事 → 誰在處理 → 到哪一步了。
        # 名字有兩個來源，優先用會員檔案：那是 LINE 帶進來的真名，
        # 而 transcript 裡的「姓名」是顧客在留言流程中自己打的。
        # 兩個都沒有才說「未留姓名」——那是一個事實，比印一個「—」清楚。
        person = r["member_name"] or _summary_field(r["transcript"] or "", "姓名")
        if not person or person == "—":
            person = "未留姓名"
        # 頭像。非 https 一律不顯示：這一格會把網址直接放進 <img src>，
        # 而寫入端擋過一次不代表資料庫裡的每一列都乾淨（人工改過、舊資料）。
        # referrerpolicy 是不把後台網址洩給 LINE 的 CDN——與 _customer_cell 同一套理由。
        picture = r["member_picture"] or ""
        if picture and picture.startswith("https://"):
            avatar = (f"<img class='mail-avatar' src='{html.escape(picture)}' alt='' "
                      f"referrerpolicy='no-referrer' loading='lazy'>")
        else:
            avatar = (f"<span class='mail-avatar mail-avatar-none' aria-hidden='true'>"
                      f"{html.escape(person[:1])}</span>")
        owner = html.escape(r["assigned_agent_name"] or "") or (
            "—" if done else "<span class='mail-unassigned'>待接手</span>")
        reason_label = HANDOFF_REASON_LABELS.get(r["reason"], r["reason"])
        # 「問題分類」這一欄放的是**顧客實際講的那句話**，分類退成底下的小字
        # （團隊 2026-09-08 澄清：「就是他問題是哪一類的，或是問題內容的節略版」）。
        # 順序這樣排是因為掃視時「他要什麼」比「系統怎麼歸類」更能決定先接哪一張；
        # 分類仍然留著，它是唯一能用來統計的欄位。
        gist = html.escape(r["summary"] or first_line or "")
        gist = (gist[:60] + "…") if len(gist) > 60 else gist
        # 來源＝顧客從哪個管道進來（團隊：LINE 或是網路站），不是品牌。
        # 品牌退成小字：多品牌後台仍然需要它，但它不是「來源」這個問題的答案。
        source = CHANNEL_SOURCE_LABELS.get(r["channel"], r["channel"] or "其他")
        # 2026-10-06 再改版：狀態不再獨立成欄。進行中／已結案由「負責人欄的待接手＋整列明暗＋
        # 動作鈕（接手／回覆／查看）」辨識；三態完整文字仍在展開後的卡片裡（status）。
        # 已結案沒有未讀點，但那一格**一定要在**：grid 是照子項順序填格子的，少一個 span
        # 整列左移一格——時間被擠進 10px 的點欄、來源跑到時間欄……（2026-09-12 團隊：
        # 「清單好像忘了日期」，其實是結案列的日期被壓成一個看不見的字）。
        # 類名刻意不含 mail-dot：同伴的 test_workbench_mail_list 以子字串斷言「結案列沒有 mail-dot」。
        dot = ("<span class='mail-cell-spacer' aria-hidden='true'></span>" if done
               else ("<span class='mail-dot mine'></span>" if mine else "<span class='mail-dot'></span>"))
        # 列上的主動作鈕（2026-10-05）。未接手＝真的送出接手表單（連 data-needs-online，
        # 與控制區的接手鈕同一把上線鎖）；我的＝「回覆」；其餘／已結案＝「查看」。
        # 「回覆」「查看」是 type=button：由頁尾 script 掛 stopPropagation＋選取右欄；
        # JS 掛掉時沒有 listener，點擊會冒泡回 summary＝原生展開，不會變成死按鈕。
        # class 刻意用 mail-act-btn，避開 handoff-claim-primary（test_claim_discoverability 的定位點）。
        if not done and r["assigned_session_id"] is None:
            act_btn = (f"<form method='post' action='/admin/handoffs/{r['id']}/claim'>"
                       f"{return_field}"
                       f"<button type='submit' class='mail-act-btn' data-needs-online "
                       f"aria-label='接手第 {r['id']} 號顧客'>接手</button></form>")
        elif mine:
            act_btn = (f"<button type='button' class='mail-act-btn' "
                       f"aria-label='回覆第 {r['id']} 號顧客'>回覆</button>")
        else:
            act_btn = (f"<button type='button' class='mail-act-btn' "
                       f"aria-label='查看第 {r['id']} 號工單'>查看</button>")
        row_class = "mail-item " + card_class + ("" if done else " unread")
        # 前三張未結案的預設展開，判準與對話紀錄那一格相同：
        # 「最該立刻處理的三位」在第 1 頁才成立，第 2 頁的前三張只是第 21 名起。
        row_open = " open" if current_page == 1 and index < 3 and not done else ""
        # 2026-10-06 再改版：五欄＝未讀點／時間／名稱·需求／負責人／動作。
        # 來源（管道＋品牌）與問題分類（顧客講的話＋分類）收進「名稱·需求」欄的小字，
        # 整列壓矮；欄數＝--mail-cols 五值＝mail_head 五 span＝這裡五格。
        return (f"<details class='{row_class}'{row_open} id='handoff-{r['id']}'>"
                f"<summary class='mail-row'>"
                f"{dot}"
                # 完整日期（2026-09-12 團隊：「清單好像忘了日期」）：跟對話紀錄頁同一種格式，
                # 跨月、跨年的舊單一眼看得出是哪一天，不用點開卡片。
                f"<span class='mail-col mail-time'>{_tw_time(r['created_at'])}"
                f"<small>{age}</small></span>"
                f"<span class='mail-col mail-name'>{avatar}"
                f"<span class='mail-name-main'>"
                f"<span class='mail-name-top'>"
                f"<b class='mail-name-text'>{html.escape(person)}</b>"
                f"<span class='mail-source' data-ch='{html.escape(r['channel'] or 'other')}'>{html.escape(source)}"
                f"<small>{html.escape(r['slug'])}</small></span></span>"
                f"<span class='mail-kind'>{gist or html.escape(reason_label)}"
                f"<small>{html.escape(reason_label)}</small></span>"
                f"</span></span>"
                f"<span class='mail-col mail-owner'>{owner}"
                f"{(f'<span class=\"mail-urging\">{urging}</span>') if urging else ''}</span>"
                f"<span class='mail-act'>{act_btn}</span>"
                f"</summary>"
                f"{media_block}"
                f"<article class='ticket {card_class}'>"
                # 列上的「狀態」只有兩種（團隊 指定），但「還沒人接／我正在服務／
                # 別人接走了」這三態對客服仍然有用——放進展開後的卡片，不消失。
                # 2026-10-28 團隊 七追：把 status + age 兩個 pill 塞進 ⓘ 詳情 popover，
                # ticket-meta 只留「到完整對話頁 →」連結；ticket-more 展開才看得到完整狀態。
                f"<div class='wb-headbar'>"
                f"<div class='ticket-meta'>{conversation_link}</div>"
                f"<details class='ticket-more'><summary>詳細資訊</summary>"
                f"<div class='ticket-more-pills'>"
                f"{status}<span class='pill'>{age}</span>"
                f"<span class='pill'>{html.escape(reason_label)}</span>"
                f"{handled_html}{profile_link}</div>"
                f"<p class='muted ticket-times'>建單 {_tw_time(r['created_at'])}"
                f"{('　接手 ' + _tw_time(r.get('assigned_at'))) if r.get('assigned_at') else ''}"
                f"{('　結案 ' + _tw_time(r['resolved_at'])) if r['resolved_at'] else ''}</p>"
                f"</details>"
                f"{view_fold_block}"
                f"</div>"
                f"{summary_block}"
                # 訊息式雙欄（團隊 2026-09-24 核准樣板）：左欄＝顧客問題串與處理紀錄，
                # 右欄＝直接回覆／結案操作。所有表單與路由不變，只是版面分左右。
                f"<div class='ticket-panes'>"
                f"<div class='ticket-pane ticket-pane-left'>{convo_view}{history_block}</div>"
                f"<div class='ticket-pane ticket-pane-right'>"
                f"<div class='actions'>{controls}</div>"
                # 2026-10-16（團隊 全 A Q1）：次要功能折下拉。
                f"{(f'<details class=' + chr(39) + 'wb-more-actions' + chr(39) + '><summary>更多功能（轉派、注記、檢視）</summary>' + reassign_form + '</details>') if reassign_form else ''}"
                f"</div>"
                f"</div></article></details>")

    events_by_id = await request.app.state.store.handoff_events([r["id"] for r in rows])
    roster = await request.app.state.store.online_agents(allowed_ids)
    roster_by_tenant: dict[int, list[dict]] = {}
    for agent_row in roster:
        roster_by_tenant.setdefault(agent_row["tenant_id"], []).append(agent_row)
    # 空清單＝**畫頁當下、可服務品牌內**連看這頁的人自己都不在線：online_agents 查的是
    # 所有 online／busy 且心跳未逾時的客服，不排除看頁面的人（在線時你會列在上面）。
    # 所以空白提示不能說「只有你在線上」——畫頁當下那句話不可能為真
    # （團隊 2026-09-16 回報：離線且無人在線時出現）。畫完之後你才第一次送心跳的話，
    # 舊提示會留在畫面上：這一欄沒有自動刷新，文案因此要講「重新整理」。
    # 轉派對象是同品牌、online 或 busy 且心跳未逾時的人（store.reassign_handoff），忙碌也算。
    # 未選服務品牌時前端不送心跳（csbotHeartbeat 直接 return），所以選品牌是第一步。
    # ② 在線同事併進頁籤列：把 roster 壓成一排小徽章（在線綠點／忙碌黃點＋名字＋slug），
    # 靠右顯示在狀態頁籤那一列。服務姿態說明不再佔一張 aside，收進 ? 彈出。
    roster_chips = "".join(
        f"<span class='wb-who'><span class='dot{'' if ag['status'] == 'online' else ' busy'}'></span>"
        f"{html.escape(ag['display_name'])}<small>{html.escape(ag['slug'])}</small></span>"
        for ag in roster
    ) or ("<span class='empty slim wb-roster-empty'>目前無人在線"
          "<small>（切成在線後重整）</small></span>")
    icon_filter = ("<svg aria-hidden='true' viewBox='0 0 24 24'>"
                   "<path d='M3 5h18l-7 8v5l-4 2v-7z'/></svg>")
    icon_source = ("<svg aria-hidden='true' viewBox='0 0 24 24'>"
                   "<circle cx='12' cy='12' r='9'/><path d='M3 12h18M12 3a15 15 0 0 1 0 18M12 3a15 15 0 0 0 0 18'/></svg>")
    icon_search = ("<svg aria-hidden='true' viewBox='0 0 24 24'>"
                   "<circle cx='11' cy='11' r='7'/><path d='m20 20-4-4'/></svg>")
    icon_people = ("<svg aria-hidden='true' viewBox='0 0 24 24'>"
                   "<path d='M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2M9 11a4 4 0 1 0 0-8M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75'/></svg>")
    icon_bell = ("<svg aria-hidden='true' viewBox='0 0 24 24'>"
                 "<path d='M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4'/></svg>")
    icon_help = ("<svg aria-hidden='true' viewBox='0 0 24 24'>"
                 "<circle cx='12' cy='12' r='9'/><path d='M9.8 9a2.4 2.4 0 1 1 3.7 2c-1 .6-1.5 1.1-1.5 2M12 17h.01'/></svg>")
    roster_block = (f"<details class='wb-icon-menu wb-roster-menu'>"
                    f"<summary aria-label='查看在線同事' title='查看在線同事'>{icon_people}</summary>"
                    f"<div class='wb-icon-pop wb-roster-options'><div class='wb-roster'>"
                    f"<span class='muted'>在線同事：</span>{roster_chips}</div></div></details>")
    # 表頭與資料列共用 .mail-list 上的欄寬變數，所以永遠對得齊。
    # 2026-10-06 五欄：未讀點／時間／名稱·需求／負責人／動作（＝--mail-cols 五值＝row() 五格）。
    # 空清單時不印表頭——欄名底下什麼都沒有，看起來像資料載入失敗。
    mail_head = ("<div class='mail-head'><span></span><span>時間</span>"
                 "<span>名稱 · 需求</span><span>負責人</span><span></span></div>")
    listing = "".join(row(r, i) for i, r in enumerate(rows))

    # 連結小工具：保留現有參數、只替換要改的那一個。
    def _handoff_href(**extra):
        qs = urlencode({k: v for k, v in (("q", keyword), ("status", status_key),
                                          ("channel", channel_key), *extra.items()) if v})
        return f"/admin/handoffs?{qs}" if qs else "/admin/handoffs"

    # 搜尋與狀態快篩（2026-09-09 從「工單查詢」搬過來）。網址同名同義（q／status／channel），
    # 兩頁連結可互相貼。狀態籤改成切換 status 但保留 q／channel。
    # ③ 狀態籤各帶數字：沿用 handoffs() 既有全局 totals，不新增查詢。
    # 全部＝all_total／待接手＝waiting_total／處理中＝未結案−待接手／已結案＝done_total。
    status_counts = {
        "": all_total,
        "waiting": waiting_total,
        "active": max(open_total - waiting_total, 0),
        "done": done_total,
    }
    status_chips = (
        f"<a href='{_handoff_href(status='')}'"
        f"{' class=\"pill sel\" aria-current=\"true\"' if not status_key else ' class=\"pill\"'}>"
        f"全部 <span class='n'>{status_counts['']}</span></a>"
        + "".join(
            f"<a href='{_handoff_href(status=key)}'"
            f"{' class=\"pill sel\" aria-current=\"true\"' if key == status_key else ' class=\"pill\"'}>"
            f"{label} <span class='n'>{status_counts.get(key, 0)}</span></a>"
            for key, (label, _cond) in _CUSTOMER_STATUS.items()))
    status_menu = (f"<details class='wb-icon-menu wb-status-menu'>"
                   f"<summary aria-label='篩選工單狀態' title='篩選工單狀態'>{icon_filter}</summary>"
                   f"<div class='wb-icon-pop'><div class='actions'>{status_chips}</div></div></details>")
    # ⑦ 來源計數籤：先「全部 N」（＝未結案總數），再每個有資料的通路一顆。純連結、免 JS；
    # 命中目前 channel 時加 sel／aria-current。未知通路自然回空清單、不報錯。
    src_chips = [
        f"<a class='srcbtn{' sel' if not channel_key else ''}'"
        f"{' aria-current=\"true\"' if not channel_key else ''} href='{_handoff_href(channel='')}'>"
        f"全部 <span class='n'>{open_total}</span></a>"]
    for ch_key, ch_n in sorted(channel_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        if ch_n <= 0:
            continue
        ch_label = CHANNEL_SOURCE_LABELS.get(ch_key, ch_key)
        ch_sel = ch_key == channel_key
        src_chips.append(
            f"<a class='srcbtn{' sel' if ch_sel else ''}'"
            f"{' aria-current=\"true\"' if ch_sel else ''} href='{_handoff_href(channel=ch_key)}'>"
            f"{html.escape(ch_label)} <span class='n'>{ch_n}</span></a>")
    # 2026-10-17 團隊 第三輪：來源快選放到品牌服務旁邊（挪進 wb-toolbar、
    # 跟狀態 chip 同列、不再獨立佔一行）。
    sources_block = (f"<details class='wb-icon-menu wb-source-menu'>"
                     f"<summary aria-label='篩選工單來源' title='篩選工單來源'>{icon_source}</summary>"
                     f"<div class='wb-icon-pop wb-source-options'><span class='wb-sources-inline'>"
                     f"<span class='muted'>來源</span>{''.join(src_chips)}</span></div></details>")
    # 2026-10-17 團隊 砍搜尋工單這一行：form 以 CSS 視覺隱藏（既有測試仍要求
    # 其 HTML 存在以保證 URL q=/status= 契約）、UI 入口改到頁首「進階搜尋 →」
    # 連結指向 /admin/customers；本頁 toolbar 只顯示狀態籤 + 來源快選 + 在線同事。
    search_form = (
        f"<div class='wb-toolbar'>"
        f"<form method='get' action='/admin/handoffs' class='filters wb-filters-hidden' role='search'>"
        f"<input type='hidden' name='status' value='{html.escape(status_key)}'>"
        f"<input type='hidden' name='channel' value='{html.escape(channel_key)}'>"
        f"<label class='filter-search'><span class='muted'>搜尋工單</span>"
        f"<input type='search' name='q' value='{html.escape(keyword)}' "
        f"placeholder='姓名、電話、Email、需求內容或品牌代號' "
        f"aria-label='搜尋工單內容或品牌'></label>"
        f"<button type='submit'>搜尋</button>"
        f"{'<a class=\"ghost\" href=\"/admin/handoffs\">清除</a>' if filter_qs else ''}"
        f"</form>"
        f"{status_menu}"
        f"{sources_block}"
        f"<a class='wb-icon-link wb-advanced-search' href='/admin/customers'"
        f" aria-label='跨時間搜尋工單、顧客名單' title='跨時間搜尋工單、顧客名單'>{icon_search}</a>"
        f"{roster_block}</div>")
    top_controls = f"{search_form}"
    if listing:
        body = f"<div class='mail-list'>{mail_head}{listing}</div>"
    elif filter_qs:
        # 篩掉之後空了，跟「沒有人在等」是兩回事。原本只有一種空狀態，
        # 搜不到東西會被告知「這是好消息」——**那句話會讓人以為自己找的人不存在**。
        body = (f"<div class='empty'><b>這個條件下沒有工單</b>"
                f"<span>目前這個品牌範圍內共有 {all_total} 張工單，"
                f"只是沒有一張符合你現在的條件。<br>"
                f"換個關鍵字、改成「全部」狀態，或"
                f"<a href='/admin/handoffs'>清除條件看全部</a>。</span></div>")
    else:
        body = (f"<div class='empty'><b>目前沒有顧客在等真人客服</b>"
                "<span>這是好消息——顧客的問題都由智能客服處理掉了。<br>"
                "想看<b>所有來過的顧客</b>：<a href='/admin/conversations'>對話紀錄</a>的顧客視圖；"
                "想<b>跨時間查過去的工單</b>：<a href='/admin/customers'>工單查詢</a>。</span></div>")
    # 分頁列。網址上只有 page 一個參數，所以「第 3 頁」是可以貼給同事的連結——
    # 跟顧客工作表的篩選條件同一種做法：看到什麼，網址就是什麼。
    if total_pages > 1:
        first_index = offset + 1
        last_index = offset + len(rows)
        # 翻頁不能把搜尋條件弄丟。原本只帶 page，所以搜完之後按「下一頁」
        # 會跳回沒有條件的第 2 頁——看起來像搜尋壞了。
        def _page_href(n: int) -> str:
            return f"/admin/handoffs?page={n}" + (f"&{filter_qs}" if filter_qs else "")

        prev_link = (f"<a class='ghost' href='{_page_href(current_page - 1)}'>← 上一頁</a>"
                     if current_page > 1 else
                     "<span class='muted'>← 上一頁</span>")
        next_link = (f"<a class='ghost' href='{_page_href(current_page + 1)}'>下一頁 →</a>"
                     if current_page < total_pages else
                     "<span class='muted'>下一頁 →</span>")
        # 最後一頁單獨給一個入口：已結案的排在最後面，查舊紀錄的人最常要的就是那裡，
        # 不然他得按十幾次「下一頁」。
        last_link = (f"<a class='ghost' href='{_page_href(total_pages)}'>最後一頁（第 {total_pages} 頁）</a>"
                     if current_page < total_pages - 1 else "")
        body += (f"<nav class='pager' aria-label='工單分頁'>"
                 f"{prev_link}"
                 f"<span class='pager-at'>第 {current_page} / {total_pages} 頁"
                 f"（第 {first_index}–{last_index} 張，共 {listed_total} 張）</span>"
                 f"{next_link}{last_link}</nav>"
                 f"<p class='muted list-more'>未結案的排在前面、等最久的排最上面；"
                 f"已結案的排在最後幾頁。處理掉幾張之後重新整理，後面的會往前遞補。</p>")
    # 這個數字會直接寫進 aria-live 區塊唸給人聽，更不能是被截斷的。
    open_count = open_total
    # 2026-10-06 再改版（核准樣板）：① 標題縮一行（標題＋範圍＋四個小計數＋通知鈕＋?）；
    # ② 在線同事併進頁籤列（top_controls 裡）；③ 處理順序與服務姿態收進 ? 彈出；
    # 雙欄主從不變（.wb-split / .wb-detail），只是版心加寬、左欄為主、右欄對話為主。
    # 保留 wb-title／wb-kpi／wb-signal／wb-setup 類名：窄螢幕堆疊順序仍沿用既有 CSS。
    sent_notice = ("<div class='notice ok' role='status'><b>回覆已送出。</b>"
                   " 您可以先等待顧客回覆、繼續對話；確認問題處理完成後，再按「結案並切回智能客服」。</div>"
                   if reply == "sent" else "")
    return _page("線上客服工作台", f"""<div class="workbench">
{sent_notice}
<div class="wb-commandbar">
<section class="card wb-topbar">
<div class="wb-title"><h1>線上客服工作台</h1></div>
<span class="wb-scope" aria-label="目前工單範圍">全部可管理品牌</span>
<div class="wb-kpi">{stats}</div>
<span class="wb-topbar-spacer"></span>
<details class="wb-settings"><summary aria-label="通知設定" title="通知設定">{icon_bell}</summary>
<div class="wb-settings-pop">
<div class="notice warn" id="alert-muted-hint" hidden>
<b>目前聽不到提醒音</b>
<span class="notice-hint">瀏覽器規定要先點一下才能出聲，按下面的按鈕開啟一次就會記住。右上角 🔔 可隨時切換。</span>
</div>
<p class="muted" style="margin:0 0 6px">新顧客留言的蜂鳴與語音通知：</p>
<button type="button" class="ghost" id="enable-voice">啟用蜂鳴與語音通知</button>
</div></details>
<details class="wb-help"><summary aria-label="處理順序與服務姿態說明" title="處理順序與服務姿態">{icon_help}</summary>
<div class="wb-help-pop">
<h3>處理順序</h3>
<ol><li>先接手等待最久或需求最清楚的顧客。</li><li>回覆前快速看完整對話，不要讓顧客重複說明。</li><li>資料不足時一次只問一件事。</li><li>處理完成後結案並切回智能客服。</li></ol>
<h3>服務姿態</h3>
<p><b>在線：</b>顧客會看到客服人員立即服務，請保持本頁開啟。</p>
<p><b>忙碌：</b>可讓顧客先留下電話或 Email 與需求，後續再回覆。</p>
<p><b>離線：</b>不要承諾立即服務，直接引導留言表單。</p>
<p><a href="/admin/customer-summary">查看今日顧客摘要 →</a></p>
</div></details>
</section>
<div class="wb-signal">
<div class="workbench-alert" id="handoff-live-alert" role="status" aria-live="polite">{(f'目前有 {open_count} 件尚未結案' if open_count else '')}</div>
</div>
{top_controls}
</div>
<input type="checkbox" class="wb-toast-close" id="wb-toast-close">
<aside class="wb-toast" role="note" aria-label="上線接單提示">
<label class="wb-toast-x" for="wb-toast-close" role="button" tabindex="0" aria-label="關閉提示" title="關閉提示">×</label>
<p class="wb-toast-note">請先選擇服務品牌；選好後再決定是否在線接單。</p>
<div class="notice wait" id="claim-precondition" hidden>
<b>要先切成「在線」才能接手顧客</b>
<span class="notice-hint">右上角選好<b>服務品牌</b>、把<b>客服狀態</b>切成<b>在線</b>，下面的「接手」按鈕才會生效。</span>
</div>
</aside>
<div class="wb-split"><section class="wb-list">{body}</section><div class="wb-detail" aria-label="工單內容"><div class="wb-detail-bar"><button type="button" class="wb-collapse-btn" aria-expanded="true">◀ 收起清單</button><div class="wb-current" aria-live="polite"></div></div><div class="wb-detail-body"><p class="muted wb-detail-empty">點選左側任一工單，完整對話會顯示在這裡。</p></div></div></div>
</div>
<script>
(() => {{
  // 輪詢、燈號與提示音都已經搬到 _page() 的全站版型（那裡才是每一頁都會載到的地方），
  // 這段只剩下工作台專屬的兩件事：快捷回覆的貼字，以及那顆啟用提醒音的按鈕。
  document.querySelectorAll('.quick-reply').forEach((btn) => {{
    btn.addEventListener('click', () => {{
      const form = btn.closest('form');
      const box = form ? form.querySelector('textarea[name="message"]') : null;
      if (!box) return;
      const text = btn.getAttribute('data-template') || '';
      box.value = box.value ? (box.value.trimEnd() + '\\n' + text) : text;
      box.focus();
    }});
  }});
  // 這顆按鈕和導覽列的 🔔 是同一個開關、同一個 localStorage 鍵，
  // 只是這裡多一句話把「你現在聽不到」講白。點擊本身就是瀏覽器要的使用者手勢。
  const enable = document.getElementById('enable-voice');
  if (enable) enable.addEventListener('click', () => csbotEnableSound(true));

  // 雙欄主從（2026-10-05）：有 JS 且 ≥1101px 時，左清單＋右工單內容；
  // 窄螢幕或沒有 JS 時完全不介入，退回原生 <details> 行內展開（CSS 已處理斷點）。
  const wbSplit = document.querySelector('.wb-split');
  const wbBody = wbSplit ? wbSplit.querySelector('.wb-detail-body') : null;
  const wbCurrent = wbSplit ? wbSplit.querySelector('.wb-current') : null;
  if (wbSplit && wbBody) {{
    wbSplit.classList.add('wb-js');
    const wbWide = window.matchMedia('(min-width:1101px)');
    let wbSel = null;
    // ⑥ 右欄對話檢視：「完整對話／僅工單訊息／處理歷程」下拉切換、「工單 N」跳處理歷程、
    // 「引用原始問題」把原問題填進回覆框。全部純前端（換顯示／貼字），不動伺服器吐出的內容，
    // 也不新增端點。委派掛在 wbSplit 上，寬螢幕（內容搬到右欄）與窄螢幕（內容行內展開）都生效。
    // 「僅工單訊息」＝濾掉自動客服機器人那幾句閒聊、只留顧客與真人往來（本頁逐字稿是這張工單的
    // 對話快照，沒有別張工單的訊息可分，所以用這個最小視覺切換）。
    const wbViewApply = (view, scope) => {{
      if (!scope) return;
      const log = scope.querySelector('.ticket-log:not(.history)');
      const pre = log ? log.querySelector('.handoff-transcript') : null;
      const hist = scope.querySelector('.wb-hist');
      if (pre && pre._wbFull === undefined) pre._wbFull = pre.textContent;
      if (view === 'hist') {{
        if (log) log.hidden = true;
        if (hist) hist.hidden = false;
      }} else {{
        if (hist) hist.hidden = true;
        if (log) {{ log.hidden = false; log.open = true; }}
        if (pre) pre.textContent = (view === 'ticket')
          ? pre._wbFull.split('\\n')
              .filter((ln) => !/^\\s*(客服機器人|機器人|智能客服|小幫手)/.test(ln)).join('\\n')
          : pre._wbFull;
      }}
    }};
    wbSplit.addEventListener('change', (e) => {{
      const sel = e.target.closest('.wb-view');
      if (sel) wbViewApply(sel.value, sel.closest('.wb-convo-view'));
    }});
    wbSplit.addEventListener('click', (e) => {{
      // ②A（團隊 2026-10-14 ②A）：wb-tcount「工單 N ▸」已砍，對應 click handler 一併移除。
      // 「處理歷程」入口只剩下拉 .wb-view 的 change 事件處理。
      const qp = e.target.closest('.wb-quote');
      if (qp) {{
        e.preventDefault();   // 有 JS 時直接填入、不多此一舉展開 details（無 JS 時那正是降級行為）
        const card = qp.closest('.ticket') || qp.closest('.wb-detail-body')
                  || qp.closest('details.mail-item') || document;
        const ta = card.querySelector('textarea[name="message"]');
        const quote = qp.getAttribute('data-quote') || '';
        if (ta) {{
          ta.value = (quote ? '（引用）' + quote + '\\n\\n' : '') + ta.value;
          ta.focus();
        }}
      }}
    }});
    const wbRestore = (row) => {{
      if (!row || !row._wbMoved) return;
      row._wbMoved.forEach((node) => row.appendChild(node));
      row._wbMoved = null;
      row.classList.remove('mail-selected');
    }};
    const wbPick = (row, sel) => {{
      const el = row.querySelector(sel);
      return el ? el.textContent.replace(/\\s+/g, ' ').trim() : '';
    }};
    const wbSummarise = (row) => {{
      if (!wbCurrent || !row) return;
      wbCurrent.textContent = [wbPick(row, '.mail-time'), wbPick(row, '.mail-name'),
                               wbPick(row, '.mail-state')].filter(Boolean).join('　');
    }};
    const wbSelect = (row) => {{
      if (!row) return;
      if (row === wbSel) {{ wbSummarise(row); return; }}
      wbRestore(wbSel);
      const moved = [];
      Array.from(row.children).forEach((node) => {{
        if (node.tagName && node.tagName.toLowerCase() === 'summary') return;
        moved.push(node);
      }});
      wbBody.innerHTML = '';
      moved.forEach((node) => wbBody.appendChild(node));
      // 右欄先顯示真正的操作底部：完整逐字稿預設收合；需要時再由使用者點開，
      // 或從「切換檢視」明確選擇完整對話。內容沒有刪除，只是不再強迫先捲過整段紀錄。
      const wbLog = wbBody.querySelector('.ticket-log:not(.history)');
      if (wbLog) {{ wbLog.hidden = false; wbLog.open = false; }}
      const wbHistPane = wbBody.querySelector('.wb-hist');
      if (wbHistPane) wbHistPane.hidden = true;
      const wbViewSel = wbBody.querySelector('.wb-view');
      if (wbViewSel) wbViewSel.value = 'full';
      row._wbMoved = moved;
      row.classList.add('mail-selected');
      wbSel = row;
      wbSummarise(row);
    }};
    const wbFirst = () => wbSplit.querySelector('.mail-item:not(.done)')
                       || wbSplit.querySelector('.mail-item');
    const wbSync = () => {{
      if (wbWide.matches) {{
        if (!wbSel || !wbSel.isConnected) wbSelect(wbFirst());
        // 寬螢幕：工單內容只在右欄顯示，左欄清單一律收合成單行——伺服器為窄螢幕/無 JS
        // 預設把前三張未結案標成 open，不收掉的話首屏左欄會擠出兩三張多餘的展開內容（審查殘留）。
        wbSplit.querySelectorAll('.mail-item[open]').forEach((d) => {{ d.open = false; }});
      }} else if (wbSel) {{
        wbRestore(wbSel);
        wbSel = null;
      }}
    }};
    wbSplit.querySelectorAll('summary.mail-row').forEach((summary) => {{
      summary.addEventListener('click', (e) => {{
        if (!wbWide.matches) return;       // 窄螢幕：讓原生 details 行內展開
        e.preventDefault();                // 寬螢幕：改成選取右欄，不開合 details
        wbSelect(summary.closest('details.mail-item'));
      }});
    }});
    wbSplit.querySelectorAll('.mail-act-btn').forEach((btn) => {{
      btn.addEventListener('click', (e) => {{
        e.stopPropagation();               // 不要連帶觸發整列展開/收合
        if (btn.type === 'submit') return; // 接手鈕照常送出接手表單
        const row = btn.closest('details.mail-item');
        if (!row) return;
        if (wbWide.matches) wbSelect(row);
        else row.open = !row.open;         // 窄螢幕沒有右欄，就地展開（不留死按鈕）
      }});
    }});
    const wbCollapse = wbSplit.querySelector('.wb-collapse-btn');
    if (wbCollapse) wbCollapse.addEventListener('click', () => {{
      const collapsed = wbSplit.classList.toggle('wb-collapsed');
      wbCollapse.textContent = collapsed ? '▶ 展開清單' : '◀ 收起清單';
      wbCollapse.setAttribute('aria-expanded', String(!collapsed));
      if (collapsed) wbSummarise(wbSel);
    }});
    if (wbWide.addEventListener) wbWide.addEventListener('change', wbSync);
    wbSync();
  }}
}})();
</script>""", page_class="workbench-page")


def _summary_field(transcript: str, label: str) -> str:
    match = re.search(rf"^{re.escape(label)}：(.+)$", transcript, re.MULTILINE)
    return match.group(1).strip() if match else "—"


# 顧客工作表的時間範圍。用白名單對應到寫死的 SQL 片段，
# 外部字串永遠不會被拼進查詢。
_CUSTOMER_RANGES = {
    "today": ("今天", "date_trunc('day', now() AT TIME ZONE 'Asia/Taipei') AT TIME ZONE 'Asia/Taipei'"),
    "7d": ("近 7 天", "now() - INTERVAL '7 days'"),
    "30d": ("近 30 天", "now() - INTERVAL '30 days'"),
}


CUSTOMER_ROW_LIMIT = 500

# 狀態快篩的定義。鍵是網址上的值，值是 SQL 條件。
# 寫成一份對照表而不是散在查詢裡，是為了讓「畫面上的按鈕」和「資料庫的條件」
# 不可能各說各話——長青業務系統的客戶頁就是靠一排這種快篩讓人一眼找到目標。
_CUSTOMER_STATUS = {
    "waiting": ("待接手", "h.resolved_at IS NULL AND h.assigned_session_id IS NULL"),
    "active": ("處理中", "h.resolved_at IS NULL AND h.assigned_session_id IS NOT NULL"),
    "done": ("已結案", "h.resolved_at IS NOT NULL"),
}


async def _customer_summary_rows(request: Request, allowed_ids: list[int],
                                 range_key: str = "today",
                                 query: str = "", status: str = ""):
    """顧客留言列表。預設今天，讓既有的摘要頁與 CSV 端點行為完全不變。

    搜尋與狀態篩選刻意下推到 SQL，不在 Python 裡對已取回的清單過濾。
    這裡有 LIMIT 500——在記憶體裡篩的話，找的只會是「最近 500 筆裡符合的」，
    而使用者以為自己找的是整個時間範圍。2026-09-01 工作台的統計數字就是
    這樣說了謊（從被 LIMIT 截斷的清單數出來），同樣的錯不該再犯一次。
    """
    since = _CUSTOMER_RANGES.get(range_key, _CUSTOMER_RANGES["today"])[1]
    clauses = [f"h.created_at >= ({since})", "t.id = ANY($1::int[])"]
    params: list = [allowed_ids]
    keyword = query.strip()
    if keyword:
        params.append(f"%{keyword}%")
        # 對話逐字稿裡就含姓名、聯絡方式、問題類型與需求，所以搜它一欄就夠；
        # 品牌另外比對，因為多品牌的人常常是先想到品牌再找人。
        clauses.append(f"(h.transcript ILIKE ${len(params)} OR t.slug ILIKE ${len(params)})")
    if status in _CUSTOMER_STATUS:
        clauses.append(_CUSTOMER_STATUS[status][1])
    where = " AND ".join(clauses)
    async with request.app.state.pool.acquire() as conn:
        return await conn.fetch(f"""
            SELECT h.id, t.slug, h.transcript,
                   h.created_at AT TIME ZONE 'Asia/Taipei' AS local_created_at,
                   h.created_at, h.resolved_at, h.assigned_session_id, h.assigned_agent_name,
                   h.assigned_user_id,
                   m.id AS member_id
              FROM handoffs h
              JOIN conversations cv ON cv.id = h.conversation_id
              JOIN tenants t ON t.id = cv.tenant_id
              -- 同工作台：LEFT JOIN，對不到會員的舊留言不能因此消失。
              -- CSV 端點也吃這支查詢，但它是逐欄指名寫出的，多一欄不影響。
              LEFT JOIN members m ON m.tenant_id = cv.tenant_id
                                 AND m.channel = cv.channel
                                 AND m.external_user_id = cv.external_user_id
             WHERE {where}
             ORDER BY h.created_at DESC
             LIMIT {CUSTOMER_ROW_LIMIT}
        """, *params)


@router.get("/customers", response_class=HTMLResponse)
async def customer_worksheet(request: Request, range: str = "today",
                             q: str = "", status: str = "", reply: str = "",
                             csbot_admin: str | None = Cookie(default=None)):
    """工單查詢：跨時間範圍搜尋歷史工單，並就地接手與回覆。

    2026-09-09 改名。舊名「顧客工作表」與舊 docstring「一頁看完顧客」都是錯的：
    **它查的是 `handoffs`（工單），不是顧客。**近 14 天只有 1 張工單，
    所以它幾乎永遠是空的——團隊 今天兩次問「為何沒資料」，兩次都是這個誤解。
    要看顧客請到「對話紀錄」，那一頁的顧客視圖才是一人一列（查 conversations）。

    與「轉真人工單」（`/admin/handoffs`）的分工（Codex 異質審查後訂）：

        /admin/handoffs   **現在要處理的**：未結案優先、等最久的在前，
                          可接手／回覆／轉派／注記／結案／AI 摘要
        /admin/customers  **回頭查的**：跨時間範圍（今天／7 天／30 天）與
                          關鍵字搜尋，找出某位顧客過去的工單

    兩頁查同一張表，靠「預設看什麼」與「能做什麼」區分，不是靠標題。
    這裡的動作是 handoffs 的子集（claim／reply／resolve），刻意不補齊——
    要轉派或加注記請到工單處理台，同一件事有兩個入口就會有兩種行為。

    清單與回覆本來分在兩頁，客服要先在摘要頁看到需求、再跳去工作台找同一個人。
    這裡把回覆表單直接展開在每一列，寫入仍走既有的 claim／reply 路由。
    """
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _forbidden()
    range_key = range if range in _CUSTOMER_RANGES else "today"
    allowed_ids = [t.id for t in request.app.state.tenants.all() if _allowed(actor, t.id)]
    keyword = q.strip()[:80]
    status_key = status if status in _CUSTOMER_STATUS else ""
    rows = await _customer_summary_rows(request, allowed_ids, range_key,
                                        query=keyword, status=status_key)
    current_session = _agent_session(request.cookies.get(AGENT_COOKIE))
    current_user_id = actor.user_id
    # 按下接手／回覆／結案之後回到**這一頁的這個篩選狀態**，而不是被丟回工作台。
    # 六個 POST 原本都寫死回 /admin/handoffs，所以在這裡搜完再動手，
    # 搜尋字、時間範圍、狀態全部要重打一次。
    back_to = "/admin/customers?" + urlencode(
        {k: v for k, v in (("range", range_key), ("q", keyword), ("status", status_key)) if v})
    return_field = f"<input type='hidden' name='return_to' value='{html.escape(back_to)}'>"

    def render(r) -> str:
        transcript = r["transcript"] or ""
        done = r["resolved_at"] is not None
        mine = _handoff_is_mine(r, current_session, current_user_id)
        status = ("<span class='pill ok'>已處理</span>" if done
                  else "<span class='pill sel'>我正在服務</span>" if mine
                  else f"<span class='pill'>{html.escape(r['assigned_agent_name'])} 處理中</span>"
                  if r["assigned_session_id"] else "<span class='pill warn'>待接手</span>")
        if done:
            actions = "<span class='muted'>已結案</span>"
        elif mine:
            actions = (f"<form method='post' action='/admin/handoffs/{r['id']}/reply'>"
                       f"{return_field}"
                       f"<label><span>回覆這位顧客</span>"
                       f"<textarea name='message' maxlength='1000' required "
                       f"placeholder='直接在這裡回覆，不用跳到工作台。'></textarea></label>"
                       f"<button type='submit'>傳送回覆</button></form>"
                       f"<form method='post' action='/admin/handoffs/{r['id']}/resolve'>"
                       f"{return_field}"
                       f"<select name='resolution_status'><option value='solved'>已解決</option><option value='no_response'>顧客未回應</option><option value='duplicate'>重複單</option><option value='transferred'>轉出處理</option><option value='needs_followup'>待追蹤</option></select><button class='ghost'>結案並切回智能客服</button></form>")
        elif r["assigned_session_id"] is None:
            actions = (f"<form method='post' action='/admin/handoffs/{r['id']}/claim'>"
                       f"{return_field}"
                       f"<button type='submit'>接手這位顧客</button></form>")
        else:
            actions = "<span class='muted'>已由其他客服接手</span>"
        # 姓名連到會員檔案（同工作台）。這一頁的姓名是從逐字稿抓的字串，
        # 不一定有；沒有名字時就讓「顧客檔案」四個字自己當連結，不留一個空的 <a>。
        person = _summary_field(transcript, "姓名")
        if r["member_id"]:
            who = (f"<a href='/admin/members/{int(r['member_id'])}'"
                   f" title='看這位顧客的完整檔案'>"
                   f"{html.escape(person or '顧客檔案')}</a>")
        else:
            who = html.escape(person)
        return (f"<tr><td>{r['local_created_at']:%m-%d %H:%M}</td>"
                f"<td>{html.escape(r['slug'])}</td>"
                f"<td>{who}</td>"
                f"<td>{html.escape(_summary_field(transcript, '聯絡方式'))}</td>"
                f"<td>{html.escape(_summary_field(transcript, '問題類型'))}</td>"
                f"<td>{html.escape(_summary_field(transcript, '問題'))}</td>"
                f"<td>{status}</td></tr>"
                f"<tr><td colspan='7'><details><summary>展開對話與回覆</summary>"
                f"<pre>{html.escape(transcript[:1600])}</pre>"
                f"<div class='actions'>{actions}</div></details></td></tr>")

    # 空狀態要看「為什麼是空的」：沒資料跟「篩到沒東西」是兩件事，
    # 給的下一步也不一樣——後者該告訴人怎麼把條件放寬，而不是叫他去看報表。
    # 2026-09-09：這兩則原本都說「沒有顧客」，而這一頁查的是 **handoffs（工單）**。
    # 我當天把頁名從「顧客工作表」改成「工單查詢」，**卻漏改這裡**——
    # 唯讀分析代理掃全庫空狀態時抓到的，我自己沒發現。
    #
    # 說「沒有顧客」有兩層誤導：它算的不是顧客，而且庫裡有 3600 筆以上對話。
    # 近 14 天只有 1 張工單，所以這一頁**幾乎永遠是空的**——
    # 團隊 兩次問「為何沒資料」都是這個誤解。
    # 空狀態要同時回答三件事：**它算什麼、為什麼可能是空的、去哪裡看真的有的東西**。
    if keyword or status_key:
        empty = ("<tr><td colspan='7'><div class='empty'><b>這些條件下沒有工單</b>"
                 f"<span>目前的條件是"
                 f"{('「' + html.escape(keyword) + '」') if keyword else ''}"
                 f"{('　' + _CUSTOMER_STATUS[status_key][0]) if status_key else ''}"
                 f"　{_CUSTOMER_RANGES[range_key][0]}。"
                 f"這裡搜的是<b>工單的對話逐字稿</b>，不是全部對話。<br>"
                 f"換個關鍵字、或"
                 f"<a href='/admin/customers?range={range_key}'>清除篩選條件</a>看全部；"
                 f"要找<b>所有來過的顧客</b>請到 "
                 f"<a href='/admin/conversations'>對話紀錄</a>。</span>"
                 "</div></td></tr>")
    else:
        empty = ("<tr><td colspan='7'><div class='empty'><b>這段期間沒有轉真人工單</b>"
                 "<span>這一頁查的是<b>工單</b>——顧客按了轉真人、或留完資料送出，"
                 "才會產生一張。工單本來就不多，所以空白是正常的，"
                 "<b>不代表沒有顧客來</b>。<br>"
                 "想看<b>所有來過的顧客</b>："
                 "<a href='/admin/conversations'>對話紀錄</a>的顧客視圖；"
                 "想知道<b>現在有沒有人在等</b>："
                 "<a href='/admin/handoffs'>轉真人工單</a>；"
                 "想換時間範圍，用上面的「近 7 天／近 30 天」。</span></div></td></tr>")
    body = "".join(render(r) for r in rows) or empty
    waiting = sum(1 for r in rows if r["resolved_at"] is None and r["assigned_session_id"] is None)
    pending = sum(1 for r in rows if r["resolved_at"] is None)
    def _link(**over) -> str:
        parts = {"range": range_key, "q": keyword, "status": status_key}
        parts.update(over)
        return "/admin/customers?" + "&".join(
            f"{k}={quote(str(v))}" for k, v in parts.items() if v)

    tabs = "".join(
        f"<a href='{_link(range=key)}'"
        f"{' class=\"pill sel\" aria-current=\"page\"' if key == range_key else ' class=\"pill\"'}>{label}</a>"
        for key, (label, _sql) in _CUSTOMER_RANGES.items()
    )
    # 狀態快篩維持在同一條網址上，所以「今天 + 待接手 + 搜尋鞋墊」是可以貼給同事的連結。
    status_chips = (
        f"<a href='{_link(status='')}'"
        f"{' class=\"pill sel\" aria-current=\"true\"' if not status_key else ' class=\"pill\"'}>全部</a>"
        + "".join(
            f"<a href='{_link(status=key)}'"
            f"{' class=\"pill sel\" aria-current=\"true\"' if key == status_key else ' class=\"pill\"'}>{label}</a>"
            for key, (label, _cond) in _CUSTOMER_STATUS.items())
    )
    # 有篩選就要說清楚「你現在看到的是哪一批」，否則數字對不上會讓人以為資料掉了。
    filtered = bool(keyword or status_key)
    capped = len(rows) >= CUSTOMER_ROW_LIMIT
    result_line = (
        f"符合條件的有 {len(rows)} 位" if filtered else f"共 {len(rows)} 位顧客"
    ) + (f"（一次最多列出 {CUSTOMER_ROW_LIMIT} 位，已經列滿，請縮小時間範圍或加上關鍵字）"
         if capped else "")
    sent_notice = ("<p class='notice ok' role='status'><b>回覆已送出。</b>"
                   " 您可以等待顧客回覆、繼續對話，或確認完成後結案。</p>"
                   if reply == "sent" else "")
    return _page("工單查詢", f"""
{sent_notice}
<div class="stats"><div class="stat"><b>{len(rows)}</b><span>{_CUSTOMER_RANGES[range_key][0]}工單</span></div>
<div class="stat"><b>{waiting}</b><span>還沒有人接手</span></div>
<div class="stat"><b>{pending}</b><span>尚未結案</span></div></div>
<div class="card"><h2>工單查詢</h2>
<p class="muted">這一頁查的是<b>轉真人工單</b>，可以跨時間範圍與關鍵字搜尋；
展開任一列就能直接接手與回覆。<br>
要看<b>所有來過的顧客</b>（不限有沒有開過工單），請到
<a href="/admin/conversations">對話紀錄</a>的顧客視圖；
要處理<b>現在等著的人</b>，請到 <a href="/admin/handoffs">轉真人工單</a>。</p>
<form method="get" action="/admin/customers" class="filters" role="search">
<input type="hidden" name="range" value="{range_key}">
<input type="hidden" name="status" value="{html.escape(status_key)}">
<label class="filter-search"><span class="muted">搜尋顧客</span>
<input type="search" name="q" value="{html.escape(keyword)}"
       placeholder="姓名、電話、Email、問題類型或需求內容（例：定位鞋墊、報價）"
       aria-label="搜尋顧客姓名、聯絡方式或需求"></label>
<button type="submit">搜尋</button>
{f'<a class="ghost" href="/admin/customers?range={range_key}">清除</a>' if (keyword or status_key) else ''}
</form>
<div class="actions">{status_chips}</div>
<div class="actions">{tabs}
<a href="/admin/customer-summary.csv">下載今日 CSV</a>
<a href="/admin/handoffs">前往工作台</a></div>
<p class="muted">{result_line}</p></div>
<div class="card">
<table><tr><th>時間</th><th>品牌</th><th>姓名</th><th>聯絡方式</th><th>問題類型</th><th>詳細需求</th><th>狀態</th></tr>
{body}</table></div>""")


@router.get("/customer-summary", response_class=HTMLResponse)
async def customer_summary(request: Request, csbot_admin: str | None = Cookie(default=None)):
    """今日顧客摘要——團隊 2026-11-05「等於沒功能，請補齊」之後重做。

    舊版只列今日**完成送出的工單**（handoffs.transcript 有 ① 姓名 / ② 聯絡 的那種），
    而這種工單每天多半是 0，看起來像沒功能。重做後這頁以「今日活動」為主軸：

      - 頂部 KPI：今日對話 / 說話顧客 / 顧客訊息 / 轉人工 / 未結案 / 傳圖片
      - 中段：今日所有有活動的顧客列表（不只工單）——按最後互動時間排序
      - 下方：原來的「今日完成送出的工單」收到 <details>（保留原功能、CSV 不動）

    時區固定台北、每日 00:00 起算，和報表／對話頁一致。
    """
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _forbidden()
    tenant_ids = None if actor.role == "admin" else sorted(actor.tenant_ids)
    allowed_ids = [t.id for t in request.app.state.tenants.all() if _allowed(actor, t.id)]
    async with request.app.state.pool.acquire() as conn:
        kpi = await conn.fetchrow(TODAY_SUMMARY_KPI_SQL, tenant_ids)
        active = await conn.fetch(TODAY_ACTIVE_CUSTOMERS_SQL, tenant_ids)
    handoff_rows = await _customer_summary_rows(request, allowed_ids)
    profiles = await customer_profiles.for_conversations(request.app.state.pool, active)
    oa = await customer_profiles.oa_labels(
        request.app.state.pool,
        [p["tenant_id"] for p in active if p["channel"] == "line"])

    # 頂部 KPI 卡（6 格）——缺 pool 或 schema 時 kpi 可能是 None，寫 0 避免 render 500。
    kpi = kpi or {}
    stats_html = (
        f"<div class='stats'>"
        f"<div class='stat'><b>{int(kpi.get('conversations_today') or 0)}</b>"
        f"<span>今日對話</span></div>"
        f"<div class='stat'><b>{int(kpi.get('customers_today') or 0)}</b>"
        f"<span>說話顧客</span></div>"
        f"<div class='stat'><b>{int(kpi.get('customer_messages_today') or 0)}</b>"
        f"<span>顧客訊息</span></div>"
        f"<div class='stat'><b>{int(kpi.get('handoffs_today') or 0)}</b>"
        f"<span>轉人工</span></div>"
        f"<div class='stat'><b>{int(kpi.get('handoffs_pending_today') or 0)}</b>"
        f"<span>未結案</span></div>"
        f"<div class='stat'><b>{int(kpi.get('media_today') or 0)}</b>"
        f"<span>傳圖片</span></div>"
        f"</div>"
    )

    # 中段：今日有活動的顧客列表
    def render_active(p):
        prof = profiles.get((p["tenant_id"], p["channel"], p["external_user_id"]))
        last_text = (p.get("last_user_text") or "").strip()
        if last_text:
            clean = " ".join(last_text.split())
            snippet = clean[:20] + ("…" if len(clean) > 20 else "")
        else:
            snippet = "—"
        if p.get("handoff_pending"):
            badge = "<span class='pill warn'>未結案</span>"
        elif p.get("had_handoff"):
            badge = "<span class='pill idle'>已轉工單</span>"
        else:
            badge = "<span class='pill'>智能客服</span>"
        return (
            f"<tr><td>{_tw_time(p['last_at'])}</td>"
            f"<td>{html.escape(p['slug'])}</td>"
            f"<td>{_channel_badge(p['channel'], oa.get(p['tenant_id'], ''))}</td>"
            f"<td>{_customer_cell(p, prof)}</td>"
            f"<td>{html.escape(snippet)}</td>"
            f"<td>{badge}</td>"
            f"<td><a href='/admin/conversations/{p['latest_conversation_id']}'>查看對話</a></td></tr>"
        )

    active_rows = "".join(render_active(p) for p in active) or (
        "<tr><td colspan=7><div class='empty'><b>今天還沒有顧客活動</b>"
        "<span>以台北時間 00:00 起算，有訊息或轉人工就會出現。<br>"
        "想看<b>最近所有顧客</b>：<a href='/admin/conversations'>對話紀錄</a>；"
        "<b>跨時間查工單</b>：<a href='/admin/customers?range=7d'>工單查詢</a>。</span></div></td></tr>")

    # 下方：原「今日完成送出的工單」摘要（留著舊 CSV 入口與既有 transcript 解析）
    def render_handoff(r):
        transcript = r["transcript"] or ""
        status = "已處理" if r["resolved_at"] else "待處理"
        pill = "ok" if r["resolved_at"] else "warn"
        person = _summary_field(transcript, "姓名")
        who = (f"<a href='/admin/members/{int(r['member_id'])}'>"
               f"{html.escape(person or '顧客檔案')}</a>"
               if r["member_id"] else html.escape(person))
        return (f"<tr><td>{r['local_created_at']:%H:%M}</td><td>{html.escape(r['slug'])}</td>"
                f"<td>{who}</td>"
                f"<td>{html.escape(_summary_field(transcript, '聯絡方式'))}</td>"
                f"<td>{html.escape(_summary_field(transcript, '問題類型'))}</td>"
                f"<td>{html.escape(_summary_field(transcript, '問題'))}</td>"
                f"<td>{html.escape(_summary_field(transcript, '方便聯絡時間'))}</td>"
                f"<td><span class='pill {pill}'>{status}</span></td>"
                f"<td><a href='/admin/handoffs#handoff-{r['id']}'>處理</a></td></tr>")

    handoff_body = "".join(render_handoff(r) for r in handoff_rows) or (
        "<tr><td colspan=9 class='muted'>今天還沒有顧客完成填寫並送出工單。</td></tr>")

    return _page("今日顧客摘要", f"""
{stats_html}
<div class="card"><h2>今日有活動的顧客</h2>
<p class="muted">以台北時間 00:00 起算，有訊息或轉人工就會出現，按最後互動時間排序。</p>
<table><tr><th>最後互動</th><th>品牌</th><th>通道</th><th>顧客</th><th>最近留言</th><th>服務</th><th>操作</th></tr>
{active_rows}</table></div>
<div class="card"><h2>今日已送出的工單摘要（原「今日顧客重要資訊」）</h2>
<p class="muted">只列顧客完成填寫並按下送出的工單，欄位從對話逐字稿抽出；舊 CSV 入口維持。</p>
<p><a class="button" href="/admin/customer-summary.csv">下載今日 CSV</a>　<a href="/admin/handoffs">前往線上客服工作台</a></p>
<details><summary>展開（{len(handoff_rows)} 張）</summary>
<table><tr><th>時間</th><th>品牌</th><th>姓名</th><th>聯絡方式</th><th>問題類型</th><th>詳細需求</th><th>方便時間</th><th>狀態</th><th>處理</th></tr>
{handoff_body}</table></details></div>""")


@router.get("/customer-summary.csv")
async def customer_summary_csv(request: Request, csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    actor = actor_from_token(csbot_admin)
    allowed_ids = [t.id for t in request.app.state.tenants.all() if actor and _allowed(actor, t.id)]
    rows = await _customer_summary_rows(request, allowed_ids)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["時間", "品牌", "姓名", "聯絡方式", "問題類型", "詳細需求", "方便時間", "狀態"])
    for r in rows:
        transcript = r["transcript"] or ""
        writer.writerow([
            f"{r['local_created_at']:%H:%M}",
            r["slug"],
            _summary_field(transcript, "姓名"),
            _summary_field(transcript, "聯絡方式"),
            _summary_field(transcript, "問題類型"),
            _summary_field(transcript, "問題"),
            _summary_field(transcript, "方便聯絡時間"),
            "已處理" if r["resolved_at"] else "待處理",
        ])
    return Response(
        "\ufeff" + output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="customer-summary-today.csv"'},
    )


@router.get("/media", response_class=HTMLResponse)
async def media_page(request: Request, csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    allowed_ids = [t.id for t in request.app.state.tenants.all() if actor and _allowed(actor, t.id)]
    async with request.app.state.pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT mm.id,t.slug,mm.channel,mm.content_type,mm.byte_size,mm.status,
                   mm.error_code,mm.created_at,mm.reviewed_at
              FROM media_messages mm JOIN tenants t ON t.id=mm.tenant_id
             WHERE mm.tenant_id=ANY($1::int[]) ORDER BY mm.created_at DESC LIMIT 200
        """, allowed_ids)
    def render(row):
        state = "已處理" if row["status"] == "reviewed" else ("保存失敗" if row["status"] == "failed" else "待查看")
        preview = (f'<a href="/admin/media/{row["id"]}/content" target="_blank" rel="noopener">查看圖片</a>'
                   if row["status"] in {"stored", "reviewed"} else html.escape(row["error_code"] or "處理中"))
        action = ("" if row["status"] == "reviewed" else
                  f'<form method="post" action="/admin/media/{row["id"]}/review"><button>標記已處理</button></form>')
        return (f'<tr><td>{row["created_at"]:%m-%d %H:%M}</td><td>{html.escape(row["slug"])}</td>'
                f'<td>{html.escape(row["channel"])}</td><td>{preview}</td>'
                f'<td>{(row["byte_size"] or 0) // 1024} KB</td><td>{state}</td><td>{action}</td></tr>')
    body = "".join(render(row) for row in rows) or (
        "<tr><td colspan=\"7\"><div class='empty'><b>目前沒有顧客傳來的圖片</b>"
        "<span>顧客在 LINE 或網頁傳圖時會出現在這裡；智能客服不會辨識圖片，一定要人看過。<br>"
        "有顧客正在等回覆請到 <a href='/admin/handoffs'>客服工作台</a> 接手。</span></div></td></tr>")
    return _page("顧客圖片", f"""<div class="card"><h2>顧客圖片</h2>
<p class="muted">圖片僅供人工客服查看，智能客服不會辨識或送交模型。請依需求處理後標記完成。</p>
<table><tr><th>時間</th><th>品牌</th><th>來源</th><th>圖片</th><th>大小</th><th>狀態</th><th>操作</th></tr>{body}</table></div>""")


def _review_status_label(status: str) -> str:
    return {
        "pending": "待審",
        "approved": "已啟用",
        "rejected": "已駁回",
        "reviewed": "已看過",
    }.get(status, status)


def _adaptive_review_actor(token: str | None):
    """自動學習審核台限定全域 admin。

    2026-09-07 團隊 裁定：快取詞共用是對的——它對應的是罐頭選單與閒聊，
    不是品牌知識，所以資料格式不改。但共用的另一面是這一頁沒有品牌可以比對：
    `app/adaptive_phrases.py` 全檔沒有 tenant 欄位（由
    tests/test_tenant_use_points.py 的反向斷言盯著），而待審清單裡帶著
    去識別化過的顧客原句、來自所有品牌。

    所以這裡不是「漏加品牌牆」，是**加不上去**：單一品牌的 supervisor 一旦進得來，
    就等於看得到別家品牌的顧客怎麼問、還能替別家決定要不要啟用。
    比照 accounts_page 的先例走角色閘門——跨品牌的東西只給跨品牌的人。

    這支同時是 GET 與三個 POST 的唯一判斷點，避免「頁面擋了、動作沒擋」那種
    只差一行的漏洞。
    """
    actor = actor_from_token(token)
    if actor is None or actor.role != "admin":
        return None
    return actor


# 快取詞能接到的答案，給人看的名字。鍵跟 adaptive_phrases.ALLOWLIST 一一對應
# （tests/test_adaptive_alias_edit.py 盯著兩邊不漂移）；畫面上同時印代碼，
# 名字取得不夠準時，人還看得到它實際接到哪一段。
_ALIAS_TARGET_LABELS = {
    "menu": {
        "main_menu": "主選單", "product": "產品介紹", "company": "公司介紹", "spec": "尺寸規格",
        "app": "App 介紹", "app_download": "App 下載連結", "install_clarify": "問哪一種安裝",
        "tracker_install": "定位器安裝", "usage": "啟用步驟", "product_features": "核心特色",
        "battery": "電池續航", "accuracy": "定位準確度", "water_resistance": "防水與清潔",
        "tracker_vs_insole": "定位器和鞋墊的差別", "shoe_fit": "什麼鞋子能用",
        "image_notice": "收到圖片時", "payment": "付款方式", "invoice": "發票",
        "shipping": "配送", "return_policy": "退換貨", "vague_clarify": "問題不明確時追問",
        "where_clarify": "問「在哪裡」時追問", "commerce": "售後分流", "app_help": "App 故障排除",
        "android_help": "Android 設定", "ios_help": "iPhone 設定", "care_fit": "適合哪種長輩",
        "wandering_emergency": "走失緊急處理", "privacy_consent": "隱私與同意",
        "activity_history": "活動軌跡紀錄", "family_shared": "多人共同照護",
        "medical_device": "醫療器材（轉專人）", "institution_detail": "日照／長照導入",
        "logistics_detail": "倉儲物流定位", "plan_discovery": "方案怎麼選",
        "partner": "通路與代理合作", "care_emergency_limit": "緊急時的能力限制",
    },
    "smalltalk": {
        "greeting": "打招呼", "thanks": "道謝", "about_bot": "問你是誰", "sleep": "睡覺",
        "meal": "吃飯", "outing": "出門", "mood": "心情", "compliment": "稱讚", "goodbye": "道別",
        "dream": "做夢", "alien": "外星人", "pizza": "披薩", "fortune": "運勢", "bored": "無聊",
        "tired": "好累", "hungry": "肚子餓", "joke": "講笑話", "shoe_walk": "穿鞋散步",
        "sing": "唱歌", "weather": "天氣", "time": "現在幾點", "weekend": "週末",
        "friend": "朋友", "love": "感情", "dissatisfied": "不滿意", "advice": "要建議",
        "continue_chat": "繼續聊", "availability": "你在嗎", "cat_meeting": "貓咪",
        "coffee": "咖啡", "life_meaning": "人生意義", "lottery": "樂透", "lazy": "懶懶的",
        "boss": "老闆", "midnight": "半夜", "robot_thinking": "機器人會思考嗎",
        "remember_me": "記得我嗎",
    },
}
_ALIAS_TYPE_LABELS = {"menu": "選單答案", "smalltalk": "閒聊"}
_ALIAS_SOURCE_LABELS = {"manual": "人工", "adaptive": "自動學到", "seed": "內建"}
_ALIAS_ERROR_TEXT = {
    "empty_phrase": "問法不能空白。",
    "phrase_too_long": "問法太長了（最多 48 個字）。",
    "contact_like_phrase": "問法裡不能有電話、Email 或長串數字。",
    "handoff_phrase_blocked": "「客服、轉人工」這類問法不能做成快取詞——那要留給真人流程。",
    "simplified_marker": "問法裡有簡體字，請改成繁體。",
    "target_type_not_allowed": "請從清單選要接到哪個答案。",
    "target_kind_not_allowed": "請從清單選要接到哪個答案。",
    "alias_not_found": "找不到這條快取詞，可能剛被別人改過；請重新整理再試。",
    "phrase_already_exists": "這個問法已經有一條了，請直接修改那一條。",
    "alias_already_disabled": "這條已經是停用狀態。",
    "alias_not_disabled": "這條沒有停用，不需要恢復。",
    "review_item_not_pending": "這筆建議已經處理過了。",
    "review_item_not_found": "找不到這筆建議，請重新整理。",
    "review_item_not_alias": "這筆是自由回答，不能做成快取詞；請到「回答修訂」處理。",
    "alias_validation_failed": "這筆建議沒有通過安全檢查，不能啟用。",
    "disabled_list_unreadable": "停用清單檔讀不到（可能損壞）。為了不讓停用的快取詞復活，暫時不能修改；請通知工程人員。",
    "alias_store_busy": "自動學習正在更新快取詞，請幾秒後再按一次。",
}


def _adaptive_write_actor(request: Request, token: str | None):
    """自動學習四個寫入動作的共用關卡：(actor, None) 或 (None, 拒絕回應)。

    角色：只有全域 admin（見 _adaptive_review_actor）。
    來源：必須是後台自己的頁面送的（Codex 異質審查 2026-09-11 Major：這一頁能改顧客
    講什麼會直接接到什麼答案，被同站不同源的頁面冒用 admin 的瀏覽器送出就是改了全品牌）。
    """
    actor = _adaptive_review_actor(token)
    if actor is None:
        return None, _forbidden()
    if not same_origin(request):
        return None, JSONResponse({"code": "ADMIN_ORIGIN_FORBIDDEN"}, status_code=403)
    return actor, None


def _alias_target_label(target_type: str, target_kind: str) -> str:
    name = _ALIAS_TARGET_LABELS.get(target_type, {}).get(target_kind)
    kind = f"{target_type}.{target_kind}"
    return f"{html.escape(name)} <span class='muted'>{html.escape(kind)}</span>" if name else html.escape(kind)


def _alias_target_select(selected: str = "") -> str:
    groups = []
    for target_type, kinds in adaptive_phrases.ALLOWLIST.items():
        options = "".join(
            f"<option value='{target_type}.{kind}'{' selected' if f'{target_type}.{kind}' == selected else ''}>"
            f"{html.escape(_ALIAS_TARGET_LABELS.get(target_type, {}).get(kind, kind))}（{kind}）</option>"
            for kind in sorted(kinds, key=lambda k: _ALIAS_TARGET_LABELS.get(target_type, {}).get(k, k)))
        groups.append(f"<optgroup label='{html.escape(_ALIAS_TYPE_LABELS.get(target_type, target_type))}'>"
                      f"{options}</optgroup>")
    # 佔位選項寫死在標記裡：選項來自寫死的白名單不會是空的，但必填下拉一律要有一個
    # 看得見的起點（tests/test_required_select_always_has_options.py）。
    return (f"<select name='target' required><option value=''{'' if selected else ' selected'} disabled>"
            f"選要接到哪個答案</option>{''.join(groups)}</select>")


def _adaptive_fail(request: Request, exc: ValueError):
    """瀏覽器送表單出錯：回到頁面、用中文講原因；API 呼叫端照舊拿 409＋錯誤碼。"""
    code = str(exc)
    if wants_html(request.headers.get("accept", "")):
        message = _ALIAS_ERROR_TEXT.get(code, "這個動作沒有完成。")
        return RedirectResponse(f"/admin/adaptive-learning?error={quote(message, safe='')}",
                                status_code=303)
    return JSONResponse({"code": code}, status_code=409)


def _adaptive_done(message: str) -> RedirectResponse:
    return RedirectResponse(f"/admin/adaptive-learning?notice={quote(message, safe='')}", status_code=303)


@router.get("/adaptive-learning", response_class=HTMLResponse)
async def adaptive_learning_page(request: Request, notice: str = "", error: str = "",
                                 csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    # 這一頁把**所有品牌**的候選印在同一張表上，含去識別化過的顧客原句，
    # 所以「看得到」本身就是跨品牌動作，和下面四個 POST 用同一道閘門。
    if _adaptive_review_actor(csbot_admin) is None:
        return _forbidden()
    seed_aliases = adaptive_phrases.load_aliases(adaptive_phrases.SEED_ALIASES_PATH)
    learned_aliases = adaptive_phrases.load_aliases(adaptive_phrases.ACTIVE_ALIASES_PATH)
    try:
        disabled = adaptive_phrases.load_disabled()
    except ValueError as exc:
        disabled = {}
        error = error or _ALIAS_ERROR_TEXT.get(str(exc), str(exc))
    items = adaptive_phrases.load_review_items()
    edit_log = adaptive_phrases.load_alias_edit_log(limit=20)

    def render_item(item):
        status = str(item.get("status", "pending"))
        raw_phrase = str(item.get("phrase", ""))
        phrase = html.escape(raw_phrase)
        target_key = f"{item.get('target_type', '')}.{item.get('target_kind', '')}"
        suggested = html.escape(str(item.get("suggested_answer", "")) or "—")
        reason = html.escape(str(item.get("reason", "")) or str(item.get("validation_reason", "")))
        controls = ""
        # 不再判斷 can_review：進得到這一頁的只剩 admin，留一個永遠為真的旗標
        # 會讓下一個人以為這裡還有第二層把關。
        if status == "pending":
            if item.get("can_activate_alias"):
                # 問法與意圖都預先填好，直接按就是照原建議啟用；改了再按就是「改過再啟用」。
                controls += (f"<form method='post' action='/admin/adaptive-learning/{item['id']}/approve' class='kb-row'>"
                             f"<label>問法<input name='phrase' maxlength='48' value='{html.escape(raw_phrase, quote=True)}'></label>"
                             f"<label>接到<br>{_alias_target_select(target_key)}</label>"
                             "<label>備註<input name='note' maxlength='300' placeholder='選填'></label>"
                             "<button>啟用快取詞</button></form>")
            else:
                controls += ("<p class='muted'>這是新回答候選，不會自動上線。"
                             "<a href='/admin/knowledge'>請到回答修訂建立正式提案</a>。</p>")
            controls += (f"<div class='actions'><form method='post' action='/admin/adaptive-learning/{item['id']}/review' class='inline'>"
                         "<input name='note' maxlength='300' placeholder='處理備註（選填）'>"
                         "<button class='ghost'>標記已看過</button></form>"
                         f"<form method='post' action='/admin/adaptive-learning/{item['id']}/reject' class='inline' "
                         "onsubmit=\"return confirm('確定駁回這筆學習候選？駁回後它不會再出現在待審清單，"
                         "但原始紀錄仍保留在台帳中。')\">"
                         "<input name='note' maxlength='300' required placeholder='駁回原因'>"
                         "<button class='danger'>駁回</button></form></div>")
        elif item.get("decision_note"):
            controls = f"<p class='muted'>備註：{html.escape(str(item['decision_note']))}</p>"
        target_html = (_alias_target_label(str(item.get("target_type", "")), str(item.get("target_kind", "")))
                       if item.get("can_activate_alias") else "需人工修訂")
        return (f"<article class='ticket'><div class='ticket-head'><b>{phrase or '未命名建議'}</b>"
                f"<span class='pill'>{html.escape(_review_status_label(status))}</span></div>"
                f"<p><b>系統建議接到：</b>{target_html}</p>"
                + (f"<p><b>建議回答：</b>{suggested}</p>" if suggested != "—" else "")
                + f"<p class='muted'>理由：{reason}　·　ID {html.escape(str(item['id']))}</p>{controls}</article>")

    pending_items = [item for item in items if item.get("status", "pending") == "pending"]
    done_items = [item for item in items if item.get("status", "pending") != "pending"]
    pending_html = "".join(render_item(item) for item in pending_items) or (
        "<div class='empty'><b>目前沒有待審的慢句建議</b>"
        "<span>系統只在「顧客的問句回得慢、而且對得上既有安全意圖」時才會產生建議，所以空白是正常狀態。<br>"
        "沒有待審就不需要動作；想知道顧客實際問了什麼答不出來，看 <a href='/admin/gaps'>知識熱點</a>。</span></div>")
    done_html = (f"<details class='help-fold'><summary>已處理的建議（{len(done_items)} 筆）</summary>"
                 + "".join(render_item(item) for item in done_items) + "</details>") if done_items else ""

    # 使用中＝內建＋學到的（學到的同問法蓋過內建），扣掉停用清單。
    active: dict[str, adaptive_phrases.Alias] = dict(seed_aliases)
    active.update(learned_aliases)

    def alias_row(alias) -> str:
        phrase_attr = html.escape(alias.phrase, quote=True)
        source = _ALIAS_SOURCE_LABELS.get(alias.source, alias.source or "—")
        edit = (f"<details class='help-fold'><summary>修改</summary>"
                "<form method='post' action='/admin/adaptive-learning/aliases' class='kb-row'>"
                "<input type='hidden' name='action' value='save'>"
                f"<input type='hidden' name='old_phrase' value='{phrase_attr}'>"
                f"<label>問法<input name='phrase' maxlength='48' required value='{phrase_attr}'></label>"
                f"<label>接到<br>{_alias_target_select(f'{alias.target_type}.{alias.target_kind}')}</label>"
                "<label>備註<input name='note' maxlength='300' placeholder='為什麼改（選填）'></label>"
                "<button>儲存</button></form></details>")
        stop = ("<form method='post' action='/admin/adaptive-learning/aliases' class='inline' "
                "onsubmit=\"return confirm('停用後顧客講這句就不會直接接到這個答案；之後可以在「已停用」恢復。')\">"
                "<input type='hidden' name='action' value='disable'>"
                f"<input type='hidden' name='phrase' value='{phrase_attr}'>"
                "<button class='ghost'>停用</button></form>")
        return (f"<tr><td><b>{html.escape(alias.phrase)}</b></td>"
                f"<td>{_alias_target_label(alias.target_type, alias.target_kind)}</td>"
                f"<td><span class='pill'>{html.escape(source)}</span></td>"
                f"<td>{stop}{edit}</td></tr>")

    live_rows = "".join(alias_row(alias) for alias in sorted(
        (a for p_, a in active.items() if p_ not in disabled),
        key=lambda a: (a.target_type, a.target_kind, a.phrase)))
    live_table = ("<table><tr><th>顧客這樣講</th><th>直接接到</th><th>來源</th><th>動作</th></tr>"
                  f"{live_rows}</table>") if live_rows else (
        "<div class='empty'><b>還沒有任何快取詞</b>"
        "<span>新的候選會出現在上面的 <a href='#pending-slow-phrases'>待審區</a>，核准之後才會進到這張表；"
        "也可以用頁首的「新增一條快取詞」自己加。</span></div>")

    disabled_rows = "".join(
        f"<tr><td><b>{html.escape(phrase)}</b></td>"
        f"<td>{html.escape(str(row.get('actor', '')))}　{html.escape(str(row.get('note', '')) or '')}</td>"
        "<td><form method='post' action='/admin/adaptive-learning/aliases' class='inline'>"
        "<input type='hidden' name='action' value='enable'>"
        f"<input type='hidden' name='phrase' value='{html.escape(phrase, quote=True)}'>"
        "<button class='ghost'>恢復</button></form></td></tr>"
        for phrase, row in sorted(disabled.items()))
    disabled_card = (f"<div class='card'><h2>已停用（{len(disabled)}）</h2>"
                     "<p class='muted'>停用的問法顧客講了不會直接接答案，自動學習也不會把它加回來。</p>"
                     f"<table><tr><th>問法</th><th>誰停的／原因</th><th></th></tr>{disabled_rows}</table></div>"
                     ) if disabled else ""

    _EDIT_ACTIONS = {"add": "新增", "edit": "修改", "disable": "停用", "enable": "恢復",
                     "approve": "核准", "approve_edited": "改過再核准"}

    def _log_side(side) -> str:
        if not side:
            return "—"
        return f"{html.escape(str(side.get('phrase', '')))} → {html.escape(str(side.get('target_type', '')))}.{html.escape(str(side.get('target_kind', '')))}"

    log_rows = "".join(
        f"<tr><td>{_tw_time(datetime.fromtimestamp(int(entry.get('created_at', 0)), timezone.utc))}</td>"
        f"<td>{html.escape(str(entry.get('actor', '')))}</td>"
        f"<td>{html.escape(_EDIT_ACTIONS.get(str(entry.get('action')), str(entry.get('action'))))}</td>"
        f"<td>{_log_side(entry.get('before'))}</td><td>{_log_side(entry.get('after'))}</td>"
        f"<td>{html.escape(str(entry.get('note', '')))}</td></tr>"
        for entry in edit_log)
    log_card = ("<details class='card help-fold'><summary><b>最近的人工改動</b>（只增不刪）</summary>"
                "<table><tr><th>時間</th><th>誰</th><th>動作</th><th>改之前</th><th>改之後</th><th>備註</th></tr>"
                f"{log_rows}</table></details>") if log_rows else ""

    notice_html = f"<p class='pill ok'>{html.escape(notice)}</p>" if notice else ""
    error_html = f"<p class='pill warn'>{html.escape(error)}</p>" if error else ""
    return _page("自動學習", f"""<div class="card"><h2>自動學習</h2>{notice_html}{error_html}
<p class="muted">把「顧客常講的一句話」直接接到既有的答案（例如「運費多少」→ 配送說明）。
講中了就不必再問 AI，回得快也省錢。每一條都可以改、停用、恢復。</p>
<details class="help-fold"><summary>怎麼運作？我可以改什麼？</summary>
<ul><li>系統每天看一次「回得慢」的顧客問句，對得上既有安全答案的，就自動加進下面的清單（來源顯示「自動學到」）。</li>
<li>你可以改問法、改它要接到哪個答案，也可以停用（隨時可恢復）。人工改過或停用的，之後自動學習<b>不會蓋掉</b>。</li>
<li>這裡只處理「慢句 → 既有安全意圖」的快取詞。新的自由回答不會自動發布，需走 <a href='/admin/knowledge'>回答修訂</a> 審核。</li>
<li>所有審核與修改都留紀錄（append-only），不刪除原始建議，方便日後追查。</li></ul></details>
<details class="help-fold"><summary>新增一條快取詞</summary>
<form method="post" action="/admin/adaptive-learning/aliases" class="kb-row">
<input type="hidden" name="action" value="save"><input type="hidden" name="old_phrase" value="">
<label>顧客這樣講<input name="phrase" maxlength="48" required placeholder="例如：鞋墊可以洗嗎"></label>
<label>直接接到<br>{_alias_target_select()}</label>
<label>備註<input name="note" maxlength="300" placeholder="選填"></label>
<button>新增</button></form></details></div>
<div class="card" id="pending-slow-phrases"><h2>待審慢句建議（{len(pending_items)}）</h2>{pending_html}{done_html}</div>
<div class="card"><h2>使用中的快取詞</h2>{live_table}</div>
{disabled_card}{log_card}""")


@router.post("/adaptive-learning/aliases")
async def edit_adaptive_alias(request: Request, action: str = Form(...), old_phrase: str = Form(""),
                              phrase: str = Form(""), target: str = Form(""), note: str = Form(""),
                              csbot_admin: str | None = Cookie(default=None)):
    """改、停用、恢復一條快取詞。

    跟上面三個審核動作同一道閘門（只有全域 admin）：快取詞全品牌共用，
    沒有品牌可以比對，所以只給跨品牌的人（見 _adaptive_review_actor）。
    這裡沒有物件編號——動的是「一句問法」，而問法本來就是共用的。
    """
    actor, denied = _adaptive_write_actor(request, csbot_admin)
    if denied is not None:
        return denied
    target_type, _, target_kind = target.partition(".")
    try:
        # 下面三個動作都會等 learned 檔的跨程序鎖（同步等待），一律放進執行緒——
        # 排程腳本拿著鎖的那幾秒，事件迴圈上顧客的對話不能跟著停（Codex r6 Major）。
        if action == "save":
            alias = await asyncio.to_thread(adaptive_phrases.set_alias, old_phrase, phrase,
                                            target_type, target_kind, actor.username, note)
            return _adaptive_done(f"已儲存：「{alias.phrase}」→ "
                                  f"{_ALIAS_TARGET_LABELS.get(alias.target_type, {}).get(alias.target_kind, alias.target_kind)}")
        if action == "disable":
            await asyncio.to_thread(adaptive_phrases.disable_alias, phrase, actor.username, note)
            return _adaptive_done(f"已停用：「{phrase}」")
        if action == "enable":
            await asyncio.to_thread(adaptive_phrases.enable_alias, phrase, actor.username, note)
            return _adaptive_done(f"已恢復：「{phrase}」")
    except ValueError as exc:
        return _adaptive_fail(request, exc)
    return JSONResponse({"code": "invalid_alias_action"}, status_code=422)


@router.post("/adaptive-learning/{item_id}/approve")
async def approve_adaptive_learning(item_id: str, request: Request, note: str = Form(""),
                                    phrase: str = Form(""), target: str = Form(""),
                                    csbot_admin: str | None = Cookie(default=None)):
    actor, denied = _adaptive_write_actor(request, csbot_admin)
    if denied is not None:
        return denied
    target_type, _, target_kind = target.partition(".")
    try:
        result = await asyncio.to_thread(
            adaptive_phrases.approve_review_item, item_id, actor.username, note,
            edits={"phrase": phrase, "target_type": target_type, "target_kind": target_kind})
    except ValueError as exc:
        return _adaptive_fail(request, exc)
    return _adaptive_done("已改過並啟用快取詞" if result.get("edited") else "已啟用快取詞")


@router.post("/adaptive-learning/{item_id}/reject")
async def reject_adaptive_learning(item_id: str, request: Request, note: str = Form(...),
                                   csbot_admin: str | None = Cookie(default=None)):
    actor, denied = _adaptive_write_actor(request, csbot_admin)
    if denied is not None:
        return denied
    try:
        await asyncio.to_thread(adaptive_phrases.mark_review_item, item_id, "rejected", actor.username, note)
    except ValueError as exc:
        return _adaptive_fail(request, exc)
    return RedirectResponse("/admin/adaptive-learning?notice=已駁回建議", status_code=303)


@router.post("/adaptive-learning/{item_id}/review")
async def review_adaptive_learning(item_id: str, request: Request, note: str = Form(""),
                                   csbot_admin: str | None = Cookie(default=None)):
    actor, denied = _adaptive_write_actor(request, csbot_admin)
    if denied is not None:
        return denied
    try:
        await asyncio.to_thread(adaptive_phrases.mark_review_item, item_id, "reviewed", actor.username, note)
    except ValueError as exc:
        return _adaptive_fail(request, exc)
    return RedirectResponse("/admin/adaptive-learning?notice=已標記處理", status_code=303)


# 這張表要跟 app/self_learning.py 真正產出的 issue_type 對齊，不是跟規劃文件對齊。
# 2026-09-04 巡查抓到：原本這裡只有六筆、照 Roadmap 的分類寫的，而分析器實際會吐
# 十六種。八成的候選會落到 .get(key, key) 的退路，把英文 key 直接印在客服畫面上。
# 之所以沒人發現，是因為分析器本身壞著（見 scripts/run_self_learning.py 的 $3），
# 這頁從來沒有真的載到過資料。tests/test_self_learning_wiring.py 會擋住下一次漂移。
_SELF_LEARNING_ISSUE_LABELS = {
    "slow_reply": "慢回覆",
    "cold_canned_reply": "冷罐頭",
    "context_break": "上下文斷鏈",
    "premature_handoff": "過早轉人工",
    "dissatisfaction": "顧客不滿",
    "privacy_risk": "個資風險",
    "safety_or_medical_review": "安全／醫療需人工",
    "next_step_unclear": "沒給下一步",
    "human_warmth_low": "語氣太冷",
    "over_questioning": "問太多次",
    "over_polished_no_progress": "話漂亮但沒進展",
    "brand_voice_gap": "不像品牌口吻",
    "after_sales_missing": "售後沒接住",
    "purchase_intent_missed": "錯過購買意願",
    "service_completion_gap": "服務沒收尾",
    "navigation_loss": "顧客迷路了",
}
_SELF_LEARNING_ACTION_LABELS = {"reviewed": "已看過", "rejected": "已駁回", "proposed": "已送回答修訂", "pending": "待審"}


def _self_learning_item_tenant(item_id: str) -> str | None:
    """查出一筆學習草稿屬於哪個品牌，用於授權檢查。

    刻意不重用那個「建立知識提案」的函式——它對 L3／manual_review 會直接 raise，
    而「已看過」「駁回」這兩個動作本來就該能處理 L3 項目。
    查不到品牌時回 None，呼叫端保守處理。
    """
    for item in self_learning.load_draft_review_items():
        if item.get("id") != item_id:
            continue
        candidate_id = str(item.get("candidate_id", ""))
        for candidate in self_learning.load_report().get("candidates", []):
            if isinstance(candidate, dict) and str(candidate.get("id")) == candidate_id:
                return str(candidate.get("tenant")) or None
        return None
    return None


def _self_learning_manual_only(item: dict) -> bool:
    return item.get("status") == "manual_review" or item.get("risk_level") == "L3"


@router.get("/self-learning", response_class=HTMLResponse)
async def self_learning_page(request: Request, notice: str = "",
                             csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    # 2026-09-07：這一頁的**寫入**早就鎖了——下面 review_self_learning 的租戶檢查，
    # 註解裡寫著「2026-09-01 稽核抓到的跨租戶越權」。但**讀取**沒跟著鎖：
    # 在此之前只問「有沒有登入」，然後把所有品牌的候選逐列印出來，
    # 欄位包含品牌代稱與去識別化的顧客訊息。
    #
    # 同一次稽核也修了 /admin/tenants 的寫入，那一頁的讀取同樣留著（今天才補）。
    # 兩次都是同一個形狀：**權限檢查跟著「會不會改到資料」走，
    # 而外洩只需要「印不印得出來」。**
    #
    # 這裡的資料來自 data/ 底下的 JSON 報告檔而不是 SQL，所以三份
    # 「GET 且查庫」的掃描都框不住它——母體本身就漏了它。
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _forbidden()
    report = self_learning.load_report()
    drafts = self_learning.load_draft_review_items()
    notice_html = f"<p class='pill ok'>{html.escape(notice)}</p>" if notice else ""

    # 全域 admin 不過濾（比照總覽 KPI 的 scope=None）；其餘人只看得到自己的品牌。
    allowed_slugs: set[str] | None = None
    if actor.role != "admin":
        allowed_slugs = {t.slug for t in request.app.state.tenants.all()
                         if _allowed(actor, t.id)}

    def _mine(slug) -> bool:
        return allowed_slugs is None or str(slug or "") in allowed_slugs

    all_candidates = [c for c in report.get("candidates", []) if isinstance(c, dict)]
    candidates = [c for c in all_candidates if _mine(c.get("tenant"))]
    # 草稿本身沒帶品牌，要靠 candidate_id 對回候選——所以先建一張表，
    # 不要每一筆都呼叫 _self_learning_item_tenant（那個函式每次都重讀整份報告）。
    tenant_of_candidate = {str(c.get("id")): c.get("tenant") for c in all_candidates}
    drafts = [d for d in drafts
              if _mine(tenant_of_candidate.get(str(d.get("candidate_id", ""))))]

    # 統計數字也要跟著篩。report 裡的 issue_counts 是跨品牌的總和——
    # 它不印問句，所以外洩的形狀比較不明顯，但那幾個數字是把別人的
    # 營運量加進來湊出來的（跟知識缺口頁的原因分佈同一種）。
    issue_counts: dict[str, int] = {}
    for candidate in candidates:
        key = str(candidate.get("issue_type", ""))
        issue_counts[key] = issue_counts.get(key, 0) + 1
    stats = "".join(
        f"<div class='stat'><b>{int(count)}</b><span>{html.escape(_SELF_LEARNING_ISSUE_LABELS.get(key, key))}</span></div>"
        for key, count in sorted(issue_counts.items())
    ) or "<div class='stat'><b>0</b><span>今日候選</span></div>"
    report_note = ("<p class='muted'>尚未產生候選報告：服務會定期自動分析對話；若仍空白，請稍後重新整理本頁。</p>"
                   if report.get("missing") else "")

    def candidate_row(item: dict) -> str:
        issue = html.escape(_SELF_LEARNING_ISSUE_LABELS.get(str(item.get("issue_type")), str(item.get("issue_type"))))
        return (f"<tr><td>{issue}</td><td>{html.escape(str(item.get('risk_level', '')))}</td>"
                f"<td>{html.escape(str(item.get('tenant', '')))}</td>"
                f"<td>{html.escape(str(item.get('redacted_customer_text', ''))[:80])}</td>"
                f"<td>{html.escape(str(item.get('reason', ''))[:80])}</td></tr>")

    # candidates 在上面就篩過了（品牌牆）。這裡原本有一句
    # `candidates = [c for c in report.get("candidates", []) ...]`，
    # 它會把篩好的名單原地換回沒篩的——那種覆蓋不會有任何錯誤訊息，
    # 畫面照常出來，只是牆沒了。
    candidate_table = ("<table><tr><th>類型</th><th>風險</th><th>品牌</th><th>顧客訊息（去識別化）</th><th>原因</th></tr>"
                       + "".join(candidate_row(c) for c in candidates[:50]) + "</table>"
                       if candidates else
                       "<div class='empty'><b>這份報告裡沒有待看的候選</b>"
                       "<span>候選由服務定期掃過實際對話後產生；空白代表這一輪沒抓到待看項目。<br>"
                       "分析一天跑一次，所以新的候選要等下一輪；"
                       "<a href='/admin/self-learning'>重新整理這一頁</a>就會看到最新的一份。"
                       "</span></div>")

    def draft_card(item: dict) -> str:
        status = str(item.get("review_status", "pending"))
        status_label = _SELF_LEARNING_ACTION_LABELS.get(status, status)
        manual_only = _self_learning_manual_only(item)
        controls = ""
        if status == "pending":
            base = f"<form method='post' action='/admin/self-learning/{item['id']}/review' class='inline'>"
            controls = (f"{base}<input type='hidden' name='action' value='reviewed'>"
                        f"<button class='ghost'>已看過</button></form>"
                        f"{base}<input type='hidden' name='action' value='rejected'>"
                        f"<input type='text' name='note' placeholder='駁回原因' maxlength='300'>"
                        f"<button class='ghost'>駁回</button></form>")
            if manual_only:
                controls += "<span class='pill warn'>L3 高風險：僅人工審核，不提供草稿送修訂</span>"
            else:
                controls += (f"{base}<input type='hidden' name='action' value='proposed'>"
                             f"<button>送回答修訂</button></form>")
        return (f"<article class='ticket'><div class='ticket-meta'>"
                f"<span class='pill'>{html.escape(status_label)}</span>"
                f"<span class='pill'>{html.escape(str(item.get('risk_level', '')))}</span>"
                f"<span class='pill'>{html.escape(str(item.get('candidate_id', ''))[:16])}</span></div>"
                f"<pre>{html.escape(str(item.get('revised_answer', ''))[:600])}</pre>"
                f"<p class='muted'>{html.escape(str(item.get('rationale', ''))[:200])}</p>"
                f"<div class='actions'>{controls}</div></article>")

    drafts_html = "".join(draft_card(d) for d in drafts) or ("<div class='empty'><b>目前沒有待審核的修正草稿</b>""<span>草稿是系統從實際對話裡找出的改進建議。<br>""服務會定期自動產生候選，有候選之後才會出現可審核的草稿；""<a href='/admin/self-learning'>重新整理這一頁</a>看最新狀態。</span></div>")
    # 2026-09-11 團隊：「智慧學習是要做啥的 不理解」。頁首先用一句話講它在做什麼，
    # 細節（怎麼操作、跟自動學習差在哪、安全設計）收進下拉，不佔版面。
    return _page("智慧學習", f"""<div class="card"><h2>智慧學習</h2>{notice_html}
<p class="muted">系統每天自動看一次真實對話，找出<b>服務哪裡沒做好</b>——回太慢、罐頭太冷、太早轉真人、
顧客不滿、沒給下一步……——再替它寫一份改進草稿給你審。<b>什麼都不會自動上線。</b></p>
<details class="help-fold"><summary>我要做什麼？跟「自動學習」差在哪？</summary>
<ol><li>看「今日候選」：系統抓到的問題對話，一列一件，顧客訊息已去識別化。</li>
<li>看「修正草稿」：寫得好就按「送回答修訂」，它會變成一筆待審提案；不適用按「駁回」，看過就按「已看過」。</li>
<li>到 <a href="/admin/knowledge">回答修訂</a> 按核准，新回答才會生效。</li></ol>
<p>候選與草稿內容一律先去識別化；草稿「送回答修訂」只會建立待審提案，仍要在
<a href="/admin/knowledge">回答修訂</a> 人工核准後才會生效，沒有任何直接上線的路徑。</p>
<p>跟 <a href="/admin/adaptive-learning">自動學習</a> 的差別：自動學習只是把一句話接到既有的答案（快取詞）；
智慧學習是找出服務品質的問題、提出新的回答草稿。</p></details>
{report_note}<div class='stats'>{stats}</div></div>
<div class="card"><h2>今日候選（最多顯示 50 筆）</h2>{candidate_table}</div>
<div class="card"><h2>修正草稿審核</h2>{drafts_html}</div>""")


@router.post("/self-learning/{item_id}/review")
async def review_self_learning(item_id: str, request: Request, action: str = Form(...),
                               note: str = Form(""),
                               csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _forbidden()
    if action not in {"reviewed", "rejected", "proposed"}:
        return JSONResponse({"code": "invalid_draft_review_action"}, status_code=422)
    # 租戶檢查必須在三個動作之前。原本它被放在 proposed 分支裡面，
    # 於是 reviewed／rejected 完全跳過——任一客服都能駁回別家品牌的草稿。
    # 2026-09-01 稽核抓到的跨租戶越權。
    item_slug = _self_learning_item_tenant(item_id)
    if item_slug is not None:
        item_tenant = request.app.state.tenants.by_slug(item_slug)
        if item_tenant is None or not _allowed(actor, item_tenant.id):
            return _forbidden()
    try:
        if action == "proposed":
            payload = self_learning.build_draft_knowledge_proposal(item_id)
            tenant = request.app.state.tenants.by_slug(payload["tenant"])
            if tenant is None or not _allowed(actor, tenant.id):
                return _forbidden()
            await knowledge_changes.propose(request.app.state.pool, actor, tenant.id,
                                            payload["question"], payload["answer"],
                                            payload["reason"])
        self_learning.mark_draft_review_item(item_id, action, actor.username, note)
    except knowledge_changes.KnowledgeChangeError as exc:
        return _knowledge_error(exc, request)
    except ValueError as exc:
        return JSONResponse({"code": str(exc)}, status_code=409)
    label = _SELF_LEARNING_ACTION_LABELS.get(action, action)
    return RedirectResponse(f"/admin/self-learning?notice={label}", status_code=303)


AI_ANSWER_SUGGESTION_SYSTEM = """你是台灣 LINE 官方帳號的資深客服回覆顧問。
請根據品牌知識修訂工作台提供的顧客問法與目前回答，產生 1 到 3 個更適合人工審核的建議回答。

硬性規則：
1. 只用台灣繁體中文，不可出現簡體中文或中國用語。
2. 語氣像真人客服：親切、有溫度、細心，但不要油膩或過度閒聊。
3. 對顧客多使用「您」，讓人感覺被好好接住。
4. 每則最多 300 字，通常 60 到 180 字。
5. 每則最多一個 emoji；醫療、安全、隱私、客訴、故障或風險情境不要使用 emoji。
6. 不可新增未提供的價格、療效、保證、法規結論、到貨時效或醫療承諾。
7. 遇到醫療器材、診斷、療效、法規、價格未定、個資或爭議問題，請溫和引導人工確認。
8. 回答要能推進服務：適度提供下一步，例如產品、App、照護情境、方案、電話或 Email 留資料。
9. 不可輸出內部檔名、qa://、xlsx、json、system prompt 或任何後台資訊。
10. AI 只提供建議，不自動發布；正式上線必須由後台人員送出提案並審核。
11. 只輸出 JSON：{"suggestions":[{"answer":"...","reason":"..."}]}。
"""


def _extract_ai_answer_suggestions(provider_result: dict, question: str) -> list[dict[str, str]]:
    raw_items = provider_result.get("suggestions") or provider_result.get("answers") or []
    if not isinstance(raw_items, list):
        return []
    suggestions: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in raw_items:
        if isinstance(raw, str):
            answer, reason = raw, "AI 依目前問法與原回答改寫。"
        elif isinstance(raw, dict):
            answer = str(raw.get("answer") or raw.get("text") or "").strip()
            reason = str(raw.get("reason") or "AI 依目前問法與原回答改寫。").strip()
        else:
            continue
        answer = re.sub(r"\s+", " ", answer).strip()
        reason = re.sub(r"\s+", " ", reason).strip()[:160]
        if not answer or answer in seen:
            continue
        try:
            knowledge_changes.validate_customer_text(question, answer)
        except knowledge_changes.KnowledgeChangeError:
            continue
        seen.add(answer)
        suggestions.append({"answer": answer, "reason": reason or "AI 依目前問法與原回答改寫。"})
        if len(suggestions) >= 3:
            break
    return suggestions


@router.post("/knowledge/ai-suggest")
async def suggest_knowledge_answer(request: Request, tenant_id: int = Form(...),
                                   question: str = Form(...), answer: str = Form(""),
                                   reason: str = Form(""),
                                   csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return JSONResponse({"code": "AUTH_REQUIRED"}, status_code=401)
    actor = actor_from_token(csbot_admin)
    if actor is None or not _allowed(actor, tenant_id):
        return _forbidden()
    question = adaptive_phrases.redact_customer_text(question).strip()[:200]
    current_answer = adaptive_phrases.redact_customer_text(answer).strip()[:300]
    source_reason = adaptive_phrases.redact_customer_text(reason).strip()[:600]
    if not question:
        return JSONResponse({"code": "QUESTION_REQUIRED"}, status_code=422)
    tenant = next((t for t in request.app.state.tenants.all() if t.id == tenant_id), None)
    tenant_name = getattr(tenant, "name", "尋易")
    payload = {
        "brand": tenant_name,
        "customer_question": question,
        "current_answer": current_answer,
        "revision_reason": source_reason,
        "workflow": "review_only_no_auto_publish",
    }
    request_id = uuid4()
    try:
        result = await llm.complete_json(
            AI_ANSWER_SUGGESTION_SYSTEM,
            [{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
            model=settings.model_flash,
            max_tokens=1100,
            usage_context=UsageContext(
                request.app.state.pool,
                tenant_id,
                request_id,
                subject_kind="admin_preview",
                subject_id=str(request_id),
            ),
            operation="llm_rewrite",
        )
    except Exception:
        logger.exception("AI answer suggestion failed")
        return JSONResponse({"code": "AI_SUGGEST_FAILED", "suggestions": []}, status_code=503)
    suggestions = _extract_ai_answer_suggestions(result, question)
    if not suggestions:
        return JSONResponse({"code": "AI_SUGGEST_VALIDATION_FAILED", "suggestions": []}, status_code=422)
    return JSONResponse({"suggestions": suggestions, "mode": "review_only_no_auto_publish"})


@router.get("/knowledge", response_class=HTMLResponse)
async def knowledge_page(request: Request, kq: str = "",
                         csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    allowed = [t for t in request.app.state.tenants.all() if actor and _allowed(actor, t.id)]
    allowed_ids = [t.id for t in allowed]
    if not allowed:
        # 一個品牌都沒授權的人，原本會拿到整頁表單：品牌下拉是 required 但一個
        # 選項都沒有，而下面的空狀態還寫著「用上面的表單建立」——指著一張他填不了
        # 的表單。送出也沒用，propose 那一支的 _allowed 會回 403。
        # 2026-09-07 品牌管理頁是同一個形狀（見 1fe9295）；修法照 admin_lottery.py
        # 的 `if not options:`：不渲染那張表單，改渲染空狀態並說出下一步。
        #
        # 擋在查詢之前而不是之後：`allowed_ids` 是空的，那兩句查詢一定回空，
        # 跑它只是白花一次連線。這也讓這一頁對零授權的人不再碰資料庫。
        #
        # 「帳號與稽核」只當敘述不做連結：那一頁 `role != "admin"` 就 403，
        # 做成連結等於在修假出口的地方再造一個。
        return _page("回答修訂", (
            "<div class='card'><div class='empty'><b>你的帳號還沒有被授權任何品牌</b>"
            "<span>回答修訂是綁在品牌底下的，所以這一頁是空的，不是故障。"
            "請管理員在「帳號與稽核」為你授權，授權後這裡就會出現可以修訂的品牌。"
            "</span></div></div>"))
    keyword = kq.strip()[:80]
    hits = []
    async with request.app.state.pool.acquire() as conn:
        rows = await conn.fetch("""SELECT r.*,t.slug FROM knowledge_change_requests r
            JOIN tenants t ON t.id=r.tenant_id WHERE r.tenant_id=ANY($1::int[])
            ORDER BY (r.status='pending') DESC,r.created_at DESC LIMIT 200""", allowed_ids)
        if keyword:
            # 人工介入的入口：先找到那一段。ILIKE 就夠——這是編輯情境的
            # 精確查找（客服記得幾個關鍵字），不是顧客檢索。
            hits = await conn.fetch("""
                SELECT c.id, c.tenant_id, t.name AS tenant_name, c.content
                  FROM kb_chunks c JOIN tenants t ON t.id = c.tenant_id
                 WHERE c.tenant_id = ANY($1::int[]) AND c.content ILIKE $2
                 ORDER BY c.id DESC LIMIT 30
            """, allowed_ids, f"%{keyword}%")
    prefill_tenant = request.query_params.get("tenant_id", "")
    prefill_target = request.query_params.get("target_chunk_id", "")[:12]
    prefill_question = request.query_params.get("question", "")[:200]
    prefill_answer = request.query_params.get("answer", "")[:300]
    prefill_reason = request.query_params.get("reason", "")[:1000]
    options = "".join(
        f'<option value="{t.id}" {"selected" if str(t.id) == prefill_tenant else ""}>{html.escape(t.name)}</option>'
        for t in allowed
    )
    can_review = actor and actor.role in {"admin", "supervisor"}
    labels = {"pending": "待審核", "published": "已發布", "rejected": "已駁回", "rolled_back": "已撤回"}
    def render(row):
        controls = ""
        if can_review and row["status"] == "pending":
            controls = (f'<form method="post" action="/admin/knowledge/{row["id"]}/approve">'
                        '<input name="note" maxlength="1000" placeholder="審核備註（選填）"><button>核准發布</button></form>'
                        f'<form method="post" action="/admin/knowledge/{row["id"]}/reject">'
                        '<input name="note" maxlength="1000" required placeholder="駁回原因"><button class="ghost">駁回</button></form>')
        elif can_review and row["status"] == "published":
            controls = (f'<form method="post" action="/admin/knowledge/{row["id"]}/rollback" '
                        'onsubmit="return confirm(\'確定撤回這一版並恢復上一版？'
                        '顧客之後會看到上一版的回答；這筆撤回會留在知識異動紀錄裡，可以再改回來。\')">'
                        '<input name="note" maxlength="1000" placeholder="撤回原因"><button class="danger">撤回版本</button></form>')
        return (f'<article class="ticket"><div class="ticket-head"><b>{html.escape(row["serial"] or "建立中")}</b>'
                f'<span class="pill">{html.escape(labels[row["status"]])}</span></div>'
                f'<p class="muted">品牌 {html.escape(row["slug"])} · 提案者 {html.escape(row["proposer_username"])} · '
                f'{row["created_at"]:%m-%d %H:%M} · 目標段落 {row["target_chunk_id"] or "新增"}</p>'
                f'<p><b>顧客問：</b>{html.escape(row["question"])}</p>'
                f'<p><b>建議回答：</b>{html.escape(row["proposed_answer"])}</p>'
                f'<p class="muted">理由：{html.escape(row["reason"] or "未填")}</p>{controls}</article>')
    def render_hit(h):
        content = h["content"] or ""
        first, _, rest = content.partition("\n")
        from urllib.parse import urlencode
        prefill = urlencode({"tenant_id": h["tenant_id"], "target_chunk_id": h["id"],
                             "question": first[:200], "answer": rest.strip()[:300],
                             "kq": keyword})
        return (f"<article class='ticket'><div class='ticket-head'><b>段落 {h['id']}</b>"
                f"<span class='pill'>{html.escape(h['tenant_name'])}</span></div>"
                f"<pre style='white-space:pre-wrap'>{html.escape(content[:400])}</pre>"
                f"<p><a class='pill sel' href='/admin/knowledge?{prefill}#propose'>帶入上方表單修改</a></p></article>")

    if not keyword:
        search_results = ""
    elif hits:
        search_results = "".join(render_hit(h) for h in hits)
    else:
        search_results = ("<div class='empty'><b>找不到含這個關鍵字的段落</b>"
                          "<span>換個關鍵字，或到<a href='#propose'>上方表單</a>直接「新增」"
                          "一條答案——留空段落 ID 就是新增。想知道顧客實際怎麼問，"
                          "看 <a href='/admin/gaps'>知識熱點</a>。</span></div>")

    listing = "".join(render(row) for row in rows) or (
        "<div class='empty'><b>目前沒有任何修訂提案</b>"
        "<span>提案不會自動產生，要由客服或管理人用上面的表單建立，核准之後才會改到線上答案。<br>"
        "不知道要先改哪一題，可以看 <a href='/admin/gaps'>知識熱點</a> 裡被問最多次的問題。</span></div>")
    # 2026-09-11 團隊：「這一頁佔的也有點大。」（工作後台要精簡效率）
    # 四段說明收進「流程說明」（權限規則的文字要留著，test_admin_rbac 會檢查）；
    # 品牌／段落 ID／顧客怎麼問並排成一列；建議回答從 5 行降到 3 行。
    # 2026-11-04 團隊：有審核權者（admin / supervisor）送出即直接發布；
    # 無審核權者（agent）仍是建立待審提案，待主管按「核准發布」。
    page_hint = ("填「顧客怎麼問」與「希望怎麼回答」，送出會<b>直接發布</b>到線上並留下稽核紀錄（提案者、審核者、版本都在知識異動紀錄裡）。"
                 if can_review else
                 "填「顧客怎麼問」與「希望怎麼回答」，送出後成為待審提案，主管核准才會上線。")
    flow_hint = ("您具審核權，表單送出即完成「提案＋核准」兩手紀錄並上線。"
                 "若要先讓其他人過目，請改走「建立提案 → 另一位主管核准」流程；本頁預設是當頁生效。"
                 if can_review else
                 "送出只會建立待審提案，不會立即改線上答案。")
    return _page("回答修訂", f"""<div class="card kb-propose"><h2>回答內容管理工作台</h2>
<p class="muted">{page_hint}</p>
<details class="kb-help"><summary>流程說明</summary>
<p>{flow_hint}</p>
<p class="muted">單人全權模式也必須走流程：先建立修訂提案，再由有權限的人按「核准發布」。同一位品牌管理人可以提案並核准，但系統仍會留下提案者、審核者、版本與可撤回紀錄。</p>
<p class="muted">AI 或客服草稿不可靜默上線；agent 可提出修訂，admin / supervisor 才能審核發布。</p>
<p class="muted">若從對話時間軸進來，系統會先帶入上一句顧客問題與智能客服原回答；請人員把回答改成正式可用版本後再送出。</p>
</details>
<form method="post" action="/admin/knowledge/propose" id="propose"><div class="kb-row">
<label><span>品牌</span><select name="tenant_id" required>{options}</select></label>
<label><span>段落 ID（新增可留空）</span><input name="target_chunk_id" inputmode="numeric" placeholder="例如 123" value="{html.escape(prefill_target)}"></label>
<label><span>顧客可能怎麼問</span><input name="question" maxlength="200" required placeholder="例如：鞋墊要怎麼安裝？" value="{html.escape(prefill_question)}"></label>
</div>
<label><span>建議回答（最多 300 字）</span><textarea name="answer" maxlength="300" rows="3" required>{html.escape(prefill_answer)}</textarea></label>
<label><span>修改原因與資料依據（選填）</span><input name="reason" maxlength="1000" placeholder="例如：依產品說明書補上 APP 下載連結（留空時會自動帶入「{html.escape(actor.username if actor else '帳號')} UI 手動修改 時間」）" value="{html.escape(prefill_reason)}"></label>
<div class="actions"><button type="button" class="ghost" onclick="csbotSuggestAnswer(this)">AI 幫我產生建議答案</button><button>{'送出並直接發布' if can_review else '送出待審提案'}</button></div>
<div id="ai-suggestion-results" aria-live="polite"></div></form></div>
<div class="card"><h2>搜尋知識庫（人工介入）</h2>
<p class="muted">找到要改的那一段，一鍵帶入上方表單修改——仍走審核與版本紀錄，隨時可撤回。</p>
<form method="get" action="/admin/knowledge" class="filters" role="search">
<label class="filter-search"><span class="muted">搜尋知識段落</span>
<input name="kq" maxlength="80" value="{html.escape(keyword)}" placeholder="例如：配送、發票、App 下載"></label>
<button type="submit">搜尋</button></form>
{search_results}</div>
<div class="card"><h2>版本紀錄</h2>{listing}</div>""")


# 回答修訂的錯誤碼 → 給人看的話。錯誤碼本身不改（API 與測試都認它），
# 只是瀏覽器送表單時不再把 {"code": "..."} 丟給人。
# 2026-09-11 團隊 回報：按「核准發布」看到一行 REQUEST_NOT_PENDING。
# 查正式庫，那一筆在第一次按下的 20 秒內就發布成功了——跳錯的是第二次送出
# （連點或重新整理），而那行英文讓人以為沒發布。
_KNOWLEDGE_ERROR_TEXT = {
    "REQUEST_NOT_PENDING": "這筆申請已經處理過了，不用再按一次。",
    "REQUEST_NOT_PUBLISHED": "這筆申請目前不是「已發布」，沒有東西可以撤回。",
    "REVIEW_ROLE_REQUIRED": "核准、退回、撤回只有主管或總管理者可以做。",
    "TENANT_FORBIDDEN": "你的帳號沒有這個品牌的權限。",
    "TARGET_TENANT_MISMATCH": "要修改的段落不屬於這個品牌。",
    "TARGET_VERSION_DRIFT": "提案之後，這段知識已經被別人改過；請重新帶入最新內容再提一次。",
    "ROLLBACK_VERSION_CONFLICT": "這段知識在發布後又被改過，不能直接撤回到舊版。",
    "ROLLBACK_COMPENSATION_CONFLICT": "這段知識在發布後又被改過，不能直接撤回到舊版。",
    "COMPENSATION_VERSION_CONFLICT": "這段知識在發布後又被改過，不能直接撤回到舊版。",
    "ROLLBACK_TARGET_MISSING": "要撤回的段落已經不存在。",
    "ROLLBACK_SNAPSHOT_MISSING": "找不到發布前的版本，無法撤回。",
    "INDEX_REFRESH_FAILED_REVERTED": "發布時更新搜尋索引失敗，已自動還原成原本的內容；請稍後再按一次。",
    "ROLLBACK_INDEX_REFRESH_FAILED": "撤回時更新搜尋索引失敗；請稍後再試。",
    "QUESTION_LENGTH_INVALID": "顧客問法的長度不符合規定。",
    "ANSWER_LENGTH_INVALID": "回答的長度不符合規定。",
    "EVIDENCE_REQUIRED": "這類修改需要附上依據（理由欄）。",
    "INTERNAL_REFERENCE_DENIED": "回答裡不能出現內部參考資料。",
    "SIMPLIFIED_CHINESE_DENIED": "回答裡有簡體字，請改成繁體。",
}
_KNOWLEDGE_STATUS_TEXT = {"pending": "待審", "published": "已發布", "rejected": "已退回",
                          "rolled_back": "已撤回"}


def _knowledge_error(exc: knowledge_changes.KnowledgeChangeError,
                     request: Request | None = None, *, current: dict | None = None):
    code = str(exc)
    if code in {"REVIEW_ROLE_REQUIRED", "TENANT_FORBIDDEN", "TARGET_TENANT_MISMATCH"}:
        status = 403
    elif code in {"REQUEST_NOT_PENDING", "REQUEST_NOT_PUBLISHED", "TARGET_VERSION_DRIFT",
                  "ROLLBACK_VERSION_CONFLICT", "ROLLBACK_TARGET_MISSING",
                  "INDEX_REFRESH_FAILED_REVERTED", "ROLLBACK_INDEX_REFRESH_FAILED"}:
        status = 409
    else:
        status = 422
    if request is None or not wants_html(request.headers.get("accept", "")):
        return JSONResponse({"code": code}, status_code=status)
    message = _KNOWLEDGE_ERROR_TEXT.get(code, "這個動作沒有完成。")
    state = ""
    if current:
        who = current.get("reviewer_username") or "—"
        when = current.get("reviewed_at")
        state = (f"<p>這筆（#{int(current['id'])}）目前的狀態：<b>"
                 f"{html.escape(_KNOWLEDGE_STATUS_TEXT.get(current.get('status'), str(current.get('status'))))}</b>"
                 f"　處理人 {html.escape(str(who))}"
                 f"{('　' + _tw_time(when)) if when else ''}</p>")
    return HTMLResponse(_page("回答修訂", f"""<div class="card"><h2>{html.escape(message)}</h2>
{state}<p class="muted">錯誤碼 {html.escape(code)}（回報問題時附上這串就好）</p>
<div class="actions"><a class="ghost" href="/admin/knowledge">回到回答修訂</a></div></div>""").body,
                        status_code=status)


async def _knowledge_request_state(request: Request, request_id: int) -> dict | None:
    """出錯後查一次這筆申請現在長什麼樣，讓人知道「已經發布了」而不是「失敗了」。"""
    try:
        async with request.app.state.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, status, reviewer_username, reviewed_at FROM knowledge_change_requests"
                " WHERE id=$1", request_id)
    except Exception:  # 查不到就只給錯誤說明，不因為補充資訊再出一次錯
        logger.exception("knowledge request state lookup failed id=%s", request_id)
        return None
    return dict(row) if row else None


@router.post("/knowledge/propose")
async def propose_knowledge(request: Request, tenant_id: int = Form(...),
                            question: str = Form(...), answer: str = Form(...),
                            reason: str = Form(""), target_chunk_id: str = Form(""),
                            csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None or not _allowed(actor, tenant_id):
        return _forbidden()
    try:
        target = int(target_chunk_id) if target_chunk_id.strip() else None
        result = await knowledge_changes.propose(
            request.app.state.pool, actor, tenant_id, question, answer, reason, target)
        # 2026-11-04 團隊：admin / supervisor 當頁免審核直接生效。
        # 稽核留痕仍在（knowledge_change_requests 有 proposer 與 reason），
        # 加上 approve 會寫 reviewer_* 欄位；等於一筆有「誰提」「誰審」兩手記錄。
        if actor.role in {"admin", "supervisor"}:
            await knowledge_changes.approve(
                request.app, actor, result.request_id,
                "直接發布（提案者本身具審核權，團隊 2026-11-04 設定）")
    except (ValueError, knowledge_changes.KnowledgeChangeError) as exc:
        return _knowledge_error(knowledge_changes.KnowledgeChangeError(str(exc)), request)
    return RedirectResponse("/admin/knowledge", status_code=303)


async def _knowledge_row_tenant(request: Request, request_id: int) -> int | None:
    async with request.app.state.pool.acquire() as conn:
        return await conn.fetchval("SELECT tenant_id FROM knowledge_change_requests WHERE id=$1", request_id)


def _review_actor(token: str | None, tenant_id: int | None):
    actor = actor_from_token(token)
    if actor is None or actor.role not in {"admin", "supervisor"}:
        return None
    if tenant_id is None or not _allowed(actor, tenant_id):
        return None
    return actor


@router.post("/knowledge/{request_id}/approve")
async def approve_knowledge(request_id: int, request: Request, note: str = Form(""),
                            csbot_admin: str | None = Cookie(default=None)):
    tenant_id = await _knowledge_row_tenant(request, request_id)
    actor = _review_actor(csbot_admin, tenant_id)
    if actor is None:
        return _forbidden()
    try:
        await knowledge_changes.approve(request.app, actor, request_id, note)
    except knowledge_changes.KnowledgeChangeError as exc:
        return _knowledge_error(exc, request, current=await _knowledge_request_state(request, request_id))
    return RedirectResponse("/admin/knowledge", status_code=303)


@router.post("/knowledge/{request_id}/reject")
async def reject_knowledge(request_id: int, request: Request, note: str = Form(...),
                           csbot_admin: str | None = Cookie(default=None)):
    tenant_id = await _knowledge_row_tenant(request, request_id)
    actor = _review_actor(csbot_admin, tenant_id)
    if actor is None:
        return _forbidden()
    try:
        await knowledge_changes.reject(request.app.state.pool, actor, request_id, note)
    except knowledge_changes.KnowledgeChangeError as exc:
        return _knowledge_error(exc, request, current=await _knowledge_request_state(request, request_id))
    return RedirectResponse("/admin/knowledge", status_code=303)


@router.post("/knowledge/{request_id}/rollback")
async def rollback_knowledge(request_id: int, request: Request, note: str = Form(""),
                             csbot_admin: str | None = Cookie(default=None)):
    tenant_id = await _knowledge_row_tenant(request, request_id)
    actor = _review_actor(csbot_admin, tenant_id)
    if actor is None:
        return _forbidden()
    try:
        await knowledge_changes.rollback(request.app, actor, request_id, note)
    except knowledge_changes.KnowledgeChangeError as exc:
        return _knowledge_error(exc, request, current=await _knowledge_request_state(request, request_id))
    return RedirectResponse("/admin/knowledge", status_code=303)


async def _authorized_media(request: Request, media_id: int, token: str | None):
    actor = actor_from_token(token)
    if actor is None:
        raise HTTPException(status_code=401, detail="unauthorized")
    async with request.app.state.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM media_messages WHERE id=$1", media_id)
    if row is None:
        raise HTTPException(status_code=404, detail="找不到圖片")
    if not _allowed(actor, row["tenant_id"]):
        raise HTTPException(status_code=403, detail="ROLE_FORBIDDEN")
    return actor, row


@router.get("/media/{media_id}/content")
async def media_content(media_id: int, request: Request,
                        csbot_admin: str | None = Cookie(default=None)):
    from .media_store import MediaValidationError, resolve_private_image
    _, row = await _authorized_media(request, media_id, csbot_admin)
    if row["status"] not in {"stored", "reviewed"} or not row["storage_key"]:
        raise HTTPException(status_code=404, detail="圖片尚未保存")
    try:
        path = resolve_private_image(row["tenant_id"], row["storage_key"])
    except MediaValidationError:
        raise HTTPException(status_code=404, detail="找不到圖片")
    return FileResponse(path, media_type=row["content_type"] or "application/octet-stream",
                        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.post("/media/{media_id}/review")
async def review_media(media_id: int, request: Request,
                       csbot_admin: str | None = Cookie(default=None)):
    actor, _ = await _authorized_media(request, media_id, csbot_admin)
    async with request.app.state.pool.acquire() as conn:
        await conn.execute("""UPDATE media_messages SET status='reviewed',reviewed_by=$2,
            reviewed_at=NOW() WHERE id=$1 AND status IN ('stored','failed')""", media_id, actor.user_id)
    return RedirectResponse("/admin/media", status_code=303)


@router.get("/handoffs/open-count")
async def handoff_open_count(request: Request, csbot_admin: str | None = Cookie(default=None),
                             csbot_agent_session: str | None = Cookie(default=None),
                             tenant: str = Query(default="")):
    if not _authed(csbot_admin):
        return JSONResponse({"detail": "unauthorized"}, status_code=401)
    actor = actor_from_token(csbot_admin)
    all_tenants = request.app.state.tenants.all()
    allowed_ids = [t.id for t in all_tenants if actor and _allowed(actor, t.id)]
    selected = next((t for t in all_tenants if t.slug == tenant), None) if tenant else None
    if tenant and (selected is None or selected.id not in allowed_ids):
        # 不能用 query string 探測其他品牌工單；維持單一 404 不透露品牌存在與否。
        raise HTTPException(status_code=404, detail="tenant not found")
    selected_id = selected.id if selected else None
    session = _agent_session(csbot_agent_session)
    async with request.app.state.pool.acquire() as conn:
        # 除了總數，也回最新工單編號與最久等待時間。
        # 缺陷 3：只比總數的話，「結掉一張、同時來一張」總數不變，新來的那位
        # 就被靜默漏接。工單編號只增不減，用它比對才抓得到「有新的進來」。
        row = await conn.fetchrow("""
            SELECT EXTRACT(EPOCH FROM NOW()) AS server_now,
                   count(*) AS open_count,
                   COALESCE(max(h.id), 0) AS max_id,
                   COALESCE(EXTRACT(EPOCH FROM (NOW() - min(h.created_at))) / 60, 0) AS oldest_minutes,
                   COALESCE(EXTRACT(EPOCH FROM max(h.created_at)), 0) AS latest_created_at,
                   count(*) FILTER (WHERE c.tenant_id=$2::int) AS tenant_open_count,
                   COALESCE(max(h.id) FILTER (WHERE c.tenant_id=$2::int), 0) AS tenant_max_id,
                   COALESCE(EXTRACT(EPOCH FROM (NOW() - min(h.created_at) FILTER
                       (WHERE c.tenant_id=$2::int))) / 60, 0) AS tenant_oldest_minutes,
                   COALESCE(EXTRACT(EPOCH FROM max(h.created_at) FILTER
                       (WHERE c.tenant_id=$2::int)), 0) AS tenant_latest_created_at
              FROM handoffs h
              JOIN conversations c ON c.id = h.conversation_id
             WHERE h.resolved_at IS NULL AND c.tenant_id=ANY($1::int[])
        """, allowed_ids, selected_id)
    my_assigned_at = 0
    if session is not None:
        # Codex 刀 C 審查（Major）：轉派不會新增工單編號、也不改總數，
        # 被轉者的既有提醒完全不會響。這個欄位讓前端偵測
        # 「有單剛變成我的」——包含同事轉派過來的。
        async with request.app.state.pool.acquire() as conn:
            ts = await conn.fetchval("""
                SELECT COALESCE(EXTRACT(EPOCH FROM max(assigned_at)), 0)
                  FROM handoffs h JOIN conversations c ON c.id=h.conversation_id
                 WHERE h.assigned_session_id = $1 AND h.resolved_at IS NULL
                   AND c.tenant_id=ANY($2::int[])
            """, session, [selected_id] if selected_id else allowed_ids)
        my_assigned_at = int(ts or 0)
    alert_count = row["tenant_open_count"] if selected_id else row["open_count"]
    alert_max_id = row["tenant_max_id"] if selected_id else row["max_id"]
    alert_oldest = row["tenant_oldest_minutes"] if selected_id else row["oldest_minutes"]
    alert_latest = row["tenant_latest_created_at"] if selected_id else row["latest_created_at"]
    return {
        "server_now": int(row["server_now"] or 0),
        "open_count": row["open_count"],
        "max_id": row["max_id"],
        "oldest_minutes": int(row["oldest_minutes"] or 0),
        "alert_open_count": alert_count,
        "alert_max_id": alert_max_id,
        "alert_oldest_minutes": int(alert_oldest or 0),
        "alert_latest_created_at": int(alert_latest or 0),
        "my_assigned_at": my_assigned_at,
    }


async def _handoff_delivery_row(pool, handoff_id: int):
    """取回工單的送達資訊：顧客所在通道、識別碼與該品牌 LINE 憑證。"""
    async with pool.acquire() as conn:
        return await conn.fetchrow("""
            SELECT h.conversation_id, h.resolved_at, c.channel, c.external_user_id,
                   tc.credentials
              FROM handoffs h
              JOIN conversations c ON c.id = h.conversation_id
              LEFT JOIN tenant_channels tc ON tc.tenant_id = c.tenant_id
                    AND tc.kind = 'line' AND tc.is_active
             WHERE h.id = $1
        """, handoff_id)


def _line_token(row) -> str:
    raw = row["credentials"] or {}
    creds = json.loads(raw) if isinstance(raw, str) else dict(raw)
    return creds.get("channel_token", "")


async def _announce_agent_takeover(request: Request, handoff_id: int) -> None:
    """接手後告訴顧客真人已接手，並讓等待倒數停下來。

    倒數迴圈只看 handoff flow 的 step，接手若不改 step，顧客會在真人已經
    在服務的情況下，仍被 30 秒逾時推去填留言表單（規格 §9 的失敗狀況）。
    step 設為 idle 而非自創狀態：line_channel 會把任何非 idle/confirm 的
    step 餵進留言表單狀態機，那會讓顧客卡在表單裡。
    """
    store = request.app.state.store
    row = await _handoff_delivery_row(request.app.state.pool, handoff_id)
    if not row or row["resolved_at"] is not None:
        return
    conversation_id = row["conversation_id"]
    await store.set_handoff_flow(conversation_id, {"step": "idle"})
    assignment = await store.get_handoff_assignment(conversation_id)
    who = assignment.get("agent_name") or "客服人員"
    notice = (f"{who} 已經接手您的問題，接下來由真人為您服務 🙌\n"
              "剛剛的對話我已經整理給客服，您不用重講一次。\n"
              "如果想改回智能客服，隨時輸入「切回智能客服」。")
    if row["channel"] == "line":
        token = _line_token(row)
        # 接手已經成立，推播失敗不該讓客服的接手動作失敗；顧客仍會在客服
        # 首次回覆時收到訊息，所以這裡只記 log。
        if token and not await line_push(row["external_user_id"], notice, token):
            logger.warning("接手通知推播失敗 handoff_id=%s", handoff_id)
    await store.save_message(conversation_id, "assistant", notice,
                             model_used="agent-takeover-notice")


@router.post("/handoffs/{handoff_id}/claim")
async def claim_handoff(handoff_id: int, request: Request,
                        return_to: str = Form(""),
                        csbot_admin: str | None = Cookie(default=None),
                        csbot_agent_session: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    session = _agent_session(csbot_agent_session)
    if session is None:
        raise HTTPException(status_code=401, detail=CLAIM_FAILURE_HELP["AGENT_SESSION_INVALID"])
    await _agent_session_belongs_to_login(request, csbot_admin, session)
    result = await request.app.state.store.claim_handoff(handoff_id, session)
    if result != "CLAIMED":
        # 這些代碼原本直接丟給客服看。上線至今 60 筆工單一次都沒被接手，
        # 而失敗時只吐一個像 AGENT_NOT_ACTIVE 的字串——看到的人不知道自己
        # 該做什麼，也就不會再按第二次。改成講清楚原因與下一步。
        raise HTTPException(status_code=409, detail=CLAIM_FAILURE_HELP.get(
            result, f"接手沒有成功（{result}）。請重新整理頁面再試一次。"))
    await _announce_agent_takeover(request, handoff_id)
    return RedirectResponse(_safe_return_to(return_to), status_code=303)


async def _agent_session_belongs_to_login(request: Request, csbot_admin: str | None, session):
    """工單動作要同時核對兩個 cookie：登入者（csbot_admin）與客服工作階段（csbot_agent_session）。

    工作階段的 UUID 不是祕密（轉派選單就列著同事的），拿別人的 UUID 配自己的登入就能以對方身分
    接手、回覆、結案（Codex 異質審查 2026-09-11 r3）。在線列一旦綁了某個帳號 ID，
    只有那個帳號的登入能用它；還沒綁的（NULL）與救援權杖（登入者沒有 ID）照舊。
    回傳登入者，讓事件的 actor_user_id 用「通過驗證的登入者」而不是在線列。
    """
    login = actor_from_token(csbot_admin)
    # 核對「這個 UUID 在所有品牌綁過的 ID」，而且沒綁過的就當場綁到登入者——跟心跳同一把鎖
    # （Codex r4／r5：只看最新一列或只查不綁，都留窗口）。
    try:
        await request.app.state.store.bind_agent_session(session, login.user_id if login else None)
    except ValueError as exc:
        if str(exc) in CLAIM_FAILURE_HELP:
            # 人話＋括號裡的代碼：客服看得懂該做什麼，測試與日誌仍抓得到代碼。
            raise HTTPException(status_code=409, detail=CLAIM_FAILURE_HELP[str(exc)])
        raise
    return login


@router.post("/handoffs/{handoff_id}/reassign")
async def reassign_handoff(handoff_id: int, request: Request,
                           target_session: str = Form(...),
                           return_to: str = Form(""),
                           csbot_admin: str | None = Cookie(default=None),
                           csbot_agent_session: str | None = Cookie(default=None)):
    """轉派（刀 C）：把我接手的顧客交給在線的同事，動作進事件流。"""
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    session = _agent_session(csbot_agent_session)
    if session is None:
        raise HTTPException(status_code=409, detail="AGENT_NOT_ACTIVE")
    try:
        target = UUID(target_session)
    except ValueError:
        raise HTTPException(status_code=422, detail="TARGET_SESSION_INVALID")
    if target == session:
        raise HTTPException(status_code=422, detail="CANNOT_REASSIGN_TO_SELF")
    login = await _handoff_operator(request, csbot_admin, session, handoff_id)
    result = await request.app.state.store.reassign_handoff(
        handoff_id, session, target, getattr(login, "user_id", None))
    if result != "REASSIGNED":
        raise HTTPException(status_code=409, detail=result)
    return RedirectResponse(_safe_return_to(return_to), status_code=303)


@router.post("/handoffs/{handoff_id}/summarize")
async def resummarize_handoff(handoff_id: int, request: Request,
                              return_to: str = Form(""),
                              csbot_admin: str | None = Cookie(default=None)):
    """單張重跑千問摘要（Codex 審查建議）：摘要錯了或過期，現場就能重產。"""
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    actor_obj = actor_from_token(csbot_admin)
    if actor_obj is None:
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    tenant_id = await _handoff_tenant(request, handoff_id)
    if tenant_id is None:
        raise HTTPException(status_code=404, detail="handoff not found")
    if not _allowed(actor_obj, tenant_id):
        return _forbidden()
    asyncio.create_task(
        ticket_summary.summarize_handoff(request.app.state.pool, handoff_id))
    return RedirectResponse(_safe_return_to(return_to), status_code=303)


@router.post("/handoffs/{handoff_id}/note")
async def add_note(handoff_id: int, request: Request, message: str = Form(...),
                   return_to: str = Form(""),
                   csbot_admin: str | None = Cookie(default=None)):
    """注記（刀 B）：任何登入的同仁都能留一句話——「誰處理過」包含出過主意的人。"""
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    actor_obj = actor_from_token(csbot_admin)
    if actor_obj is None:
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    content = message.strip()
    if not content or len(content) > 500:
        raise HTTPException(status_code=422, detail="注記必須為 1～500 字")
    # Codex 審查（Major）：注記也要過租戶牆——猜得到 id 不等於有權寫入
    # 別家品牌的稽核紀錄；單不存在就 404，別讓吞例外把失敗演成成功。
    tenant_id = await _handoff_tenant(request, handoff_id)
    if tenant_id is None:
        raise HTTPException(status_code=404, detail="handoff not found")
    if not _allowed(actor_obj, tenant_id):
        return _forbidden()
    await request.app.state.store.add_handoff_event(
        handoff_id, actor_obj.display_name or actor_obj.username, "note", content,
        actor_user_id=actor_obj.user_id)
    return RedirectResponse(_safe_return_to(return_to), status_code=303)


async def _handoff_tenant(request: Request, handoff_id: int) -> int | None:
    async with request.app.state.pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT c.tenant_id FROM handoffs h JOIN conversations c"
            " ON c.id = h.conversation_id WHERE h.id = $1", handoff_id)


async def _handoff_operator(request: Request, csbot_admin: str | None,
                            session: UUID, handoff_id: int):
    """先核對品牌權限，再綁定 session，回傳可稽核的登入者。"""
    login = actor_from_token(csbot_admin)
    tenant_id = await _handoff_tenant(request, handoff_id)
    if tenant_id is None:
        raise HTTPException(status_code=404, detail="handoff not found")
    if login is None or not _allowed(login, tenant_id):
        raise HTTPException(status_code=403, detail="ADMIN_FORBIDDEN")
    return await _agent_session_belongs_to_login(request, csbot_admin, session)


@router.post("/handoffs/{handoff_id}/resolve")
async def resolve(handoff_id: int, request: Request,
                  resolution_status: str = Form("solved"),
                  return_to: str = Form(""),
                  csbot_admin: str | None = Cookie(default=None),
                  csbot_agent_session: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    session = _agent_session(csbot_agent_session)
    if session is None:
        raise HTTPException(status_code=409, detail="HANDOFF_NOT_OWNED")
    login = await _handoff_operator(request, csbot_admin, session, handoff_id)
    if not await request.app.state.store.agent_owns_handoff(
            handoff_id, session, getattr(login, "user_id", None)):
        raise HTTPException(status_code=409, detail="HANDOFF_NOT_OWNED")
    # Codex 審查（Minor 採納）：稽核欄位不吃壞值——靜默降級成「已解決」
    # 會把表單錯誤演成假的圓滿結局。
    if resolution_status not in RESOLUTION_LABELS:
        raise HTTPException(status_code=422, detail='RESOLUTION_STATUS_INVALID')
    status_key = resolution_status
    identity = await request.app.state.store.agent_identity(session)
    await request.app.state.store.resolve_handoff_and_resume_bot(
        handoff_id, resolution_status=status_key,
        actor=(identity[0] if identity else None) or "客服",
        actor_user_id=(login.user_id if login else None) or (identity[1] if identity else None))
    # 刀 E：結案後背景補最終摘要（本機千問、零費用）；失敗不影響結案。
    asyncio.create_task(
        ticket_summary.summarize_handoff(request.app.state.pool, handoff_id))
    return RedirectResponse(_safe_return_to(return_to), status_code=303)


async def _ensure_reply_owner(store, handoff_id: int, session: UUID,
                              user_id: int | None, takeover: str) -> bool:
    """確保回覆者是 owner；回傳這次是否真的提交了接手變更。"""
    if await store.agent_owns_handoff(handoff_id, session, user_id):
        return False
    if takeover != "1":
        raise HTTPException(status_code=409, detail="HANDOFF_NOT_OWNED")
    result = await store.takeover_handoff(handoff_id, session)
    if result != "TAKEN_OVER":
        raise HTTPException(status_code=409, detail=result)
    if not await store.agent_owns_handoff(handoff_id, session, user_id):
        raise HTTPException(status_code=409, detail="HANDOFF_NOT_OWNED")
    return True


def _reply_failure_detail(message: str, ownership_changed: bool) -> str:
    if not ownership_changed:
        return message
    return f"{message}；接手已保留，修正後可由你重試"


@router.post("/conversations/{conversation_id}/reply")
async def reply_conversation(conversation_id: int, request: Request,
                             message: str = Form(...),
                             return_to: str = Form(""),
                             takeover: str = Form(""),
                             csbot_admin: str | None = Cookie(default=None),
                             csbot_agent_session: str | None = Cookie(default=None)):
    """2026-10-19 團隊：對話歷史頁隨時可回覆。無 handoff 時自動建；未接手時自動接手；
    已接手時直接回覆。所有情況都走 handoff_events 留紀錄、complex-case 不改所有權。

    2026-10-29 團隊 十三追：原本未知例外會噴 Starlette 500 html，前端只看到
    'Internal Server Error' 不知根因。包 try/except 把 traceback 寫 log、回結構化 JSON。"""
    try:
        return await _reply_conversation_impl(
            conversation_id, request, message, return_to, takeover,
            csbot_admin, csbot_agent_session)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 兜底是刻意的：下游沒加 try 的就靠這一道
        logger.exception("reply_conversation 失敗 conv_id=%s msg_len=%s",
                         conversation_id, len(message or ""))
        return JSONResponse(
            {"code": "REPLY_FAILED",
             "detail": f"回覆處理失敗（{type(exc).__name__}）：{str(exc)[:160]}"},
            status_code=500)


async def _reply_conversation_impl(conversation_id: int, request: Request,
                                   message: str, return_to: str, takeover: str,
                                   csbot_admin: str | None,
                                   csbot_agent_session: str | None):
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    content = message.strip()
    if not content or len(content) > 1000:
        raise HTTPException(status_code=422, detail="回覆必須為 1～1000 字")
    session = _agent_session(csbot_agent_session)
    if session is None:
        raise HTTPException(status_code=401, detail="需要客服 session")
    store = request.app.state.store
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _forbidden()
    pool = request.app.state.pool
    async with pool.acquire() as conn:
        conv_row = await conn.fetchrow(
            "SELECT id, tenant_id FROM conversations WHERE id = $1", conversation_id)
        if not conv_row:
            raise HTTPException(status_code=404, detail="對話不存在")
        if not _allowed(actor, conv_row["tenant_id"]):
            return _forbidden()
        latest = await conn.fetchrow(
            """SELECT id, resolved_at, assigned_session_id, assigned_user_id
                 FROM handoffs WHERE conversation_id = $1
                ORDER BY created_at DESC, id DESC LIMIT 1""",
            conversation_id)
    tenant = request.app.state.tenants.by_id(int(conv_row["tenant_id"]))
    login = await _agent_session_belongs_to_login(request, csbot_admin, session)
    if not latest or latest["resolved_at"] is not None:
        await store.create_handoff(conversation_id, "agent_initiated", "zh",
                                   tenant=tenant, send_notification=False)
        async with pool.acquire() as conn:
            latest = await conn.fetchrow(
                """SELECT id, resolved_at, assigned_session_id, assigned_user_id
                     FROM handoffs WHERE conversation_id = $1
                    ORDER BY created_at DESC, id DESC LIMIT 1""",
                conversation_id)
    if not latest:
        raise HTTPException(status_code=500, detail="建立工單失敗")
    handoff_id = int(latest["id"])
    ownership_changed = False
    if not latest["assigned_session_id"]:
        claimed = await store.claim_handoff(handoff_id, session)
        if claimed != "CLAIMED":
            raise HTTPException(status_code=409, detail=claimed)
        ownership_changed = True
    ownership_changed = (await _ensure_reply_owner(
        store, handoff_id, session, getattr(login, "user_id", None), takeover)
                         or ownership_changed)
    identity = await store.agent_identity(session)
    actor_name = (identity[0] if identity else None) or "客服"
    actor_uid = (login.user_id if login else None) or (identity[1] if identity else None)
    row = await _handoff_delivery_row(request.app.state.pool, handoff_id)
    if not row or row["resolved_at"] is not None:
        raise HTTPException(status_code=409, detail="工單不存在或已結案")
    if row and row["channel"] == "line":
        token = _line_token(row)
        if not token:
            raise HTTPException(
                status_code=503,
                detail=_reply_failure_detail(
                    "LINE Channel access token 未設定", ownership_changed))
        delivered = await line_push(row["external_user_id"], content, token)
        if not delivered:
            await store.add_handoff_event(
                handoff_id, actor_name, "note",
                f"回覆送出失敗（訊息未留存）：{content[:160]}", actor_user_id=actor_uid)
            raise HTTPException(
                status_code=502,
                detail=_reply_failure_detail(
                    "LINE 回覆傳送失敗，訊息尚未留存，請稍後重試", ownership_changed))
    await store.save_human_reply(conversation_id, content)
    await store.add_handoff_event(
        handoff_id, actor_name, "reply", content[:200], actor_user_id=actor_uid)
    return RedirectResponse(
        _reply_sent_return(_safe_return_to(
            return_to, default=f"/admin/conversations/{conversation_id}")),
        status_code=303)


@router.post("/handoffs/{handoff_id}/reply")
async def reply_handoff(handoff_id: int, request: Request, message: str = Form(...),
                        return_to: str = Form(""),
                        takeover: str = Form(""),
                        csbot_admin: str | None = Cookie(default=None),
                        csbot_agent_session: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    content = message.strip()
    if not content or len(content) > 1000:
        raise HTTPException(status_code=422, detail="回覆必須為 1～1000 字")
    session = _agent_session(csbot_agent_session)
    if session is None:
        raise HTTPException(status_code=409, detail="HANDOFF_NOT_OWNED")
    login = await _handoff_operator(request, csbot_admin, session, handoff_id)
    ownership_changed = await _ensure_reply_owner(
        request.app.state.store, handoff_id, session,
        getattr(login, "user_id", None), takeover)
    identity = await request.app.state.store.agent_identity(session)
    actor_name = (identity[0] if identity else None) or "客服"
    actor_uid = (login.user_id if login else None) or (identity[1] if identity else None)
    row = await _handoff_delivery_row(request.app.state.pool, handoff_id)
    if not row or row["resolved_at"] is not None:
        raise HTTPException(status_code=409, detail="工單不存在或已結案")
    if row["channel"] == "line":
        token = _line_token(row)
        if not token:
            raise HTTPException(
                status_code=503,
                detail=_reply_failure_detail(
                    "LINE Channel access token 未設定", ownership_changed))
        delivered = await line_push(row["external_user_id"], content, token)
        if not delivered:
            # 送出失敗：留下一筆「送出失敗」事件，讓客服重整後仍看得到、可自行重送。
            # 不存成已回覆（維持 fail-closed，不製造假的「已送出」紀錄）。
            await request.app.state.store.add_handoff_event(
                handoff_id, actor_name, "note",
                f"回覆送出失敗（訊息未留存）：{content[:160]}", actor_user_id=actor_uid)
            raise HTTPException(
                status_code=502,
                detail=_reply_failure_detail(
                    "LINE 回覆傳送失敗，訊息尚未留存，請稍後重試", ownership_changed))
    await request.app.state.store.save_human_reply(row["conversation_id"], content)
    # 2026-10-28 團隊 #7：客服訊息也 append 到 handoff.transcript，右欄完整對話
    # 才能顯示接手後的回覆、_handoff_bubbles 才能把它判成 agent 靠右藍底。
    await request.app.state.store.append_handoff_reply(
        handoff_id, actor_name, content)
    await request.app.state.store.add_handoff_event(
        handoff_id, actor_name, "reply", content[:200], actor_user_id=actor_uid)
    return RedirectResponse(
        _reply_sent_return(_safe_return_to(return_to)), status_code=303)


@router.get("/accounts", response_class=HTMLResponse)
async def accounts_page(request: Request, csbot_admin: str | None = Cookie(default=None)):
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _login_page()
    if actor.role != "admin":
        return _forbidden()
    async with request.app.state.pool.acquire() as conn:
        users = await conn.fetch("""
            SELECT u.id,u.username,u.display_name,u.role,u.is_active,u.must_change_password,u.last_login_at,
                   coalesce(string_agg(t.name, '、' ORDER BY t.name),'') AS brands
              FROM admin_users u
              LEFT JOIN admin_user_tenants g ON g.user_id=u.id
              LEFT JOIN tenants t ON t.id=g.tenant_id
             GROUP BY u.id ORDER BY u.username
        """)
        logs = await conn.fetch("""SELECT username,role,action,path,status_code,ip_address,created_at
                                      FROM admin_audit_logs ORDER BY created_at DESC LIMIT 100""")
    user_rows = "".join(
        f"<tr><td><b>{html.escape(u['display_name'])}</b><div class='muted'>{html.escape(u['username'])}</div></td>"
        f"<td>{html.escape(u['role'])}{' <span class=\"pill warn\">需改密碼</span>' if u['must_change_password'] else ''}</td><td>{html.escape(u['brands'] or '未授權')}</td>"
        f"<td>{'啟用' if u['is_active'] else '停用'}</td><td>"
        f"<form method='post' action='/admin/accounts/{u['id']}/password' class='inline-form'>"
        f"<input type='password' name='password' minlength='12' required autocomplete='new-password' "
        f"placeholder='新的臨時密碼'><button>重設密碼</button></form>"
        f"<form method='post' action='/admin/accounts/{u['id']}/invite'><button class='ghost'>產生邀請連結</button></form>"
        f"<form method='post' action='/admin/accounts/{u['id']}/disable' "
        f"onsubmit=\"return confirm('確定停用 {html.escape(u['username'])}？"
        f"該帳號會立刻無法登入，已登入的工作階段最慢一分鐘內失效。"
        f"帳號不會被刪除，之後可以重新啟用。')\">"
        f"<button class='danger'>停用</button></form></td></tr>"
        for u in users
    ) or ("<tr><td colspan=5><div class='empty'><b>還沒有建立任何個別帳號</b>"
          "<span>現在只有 .env 裡的緊急管理員能登入，那把權杖撤不掉、也留不下是誰做的稽核紀錄。<br>"
          "用 <a href='#new-account'>新增個別帳號</a> 建立實名帳號，"
          "再按「產生邀請連結」讓本人自己設密碼。</span></div></td></tr>")
    tenant_checks = "".join(
        f"<label><input style='width:auto' type='checkbox' name='tenant_ids' value='{t.id}'> {html.escape(t.name)}</label>"
        for t in request.app.state.tenants.all()
    )
    audit_rows = "".join(
        f"<tr><td>{r['created_at']:%m-%d %H:%M}</td><td>{html.escape(r['username'])}</td>"
        f"<td>{html.escape(r['role'])}</td><td>{html.escape(r['action'])}</td>"
        f"<td>{html.escape(r['path'])}</td><td>{r['status_code']}</td></tr>" for r in logs
    ) or ("<tr><td colspan=6><div class='empty'><b>還沒有任何後台操作紀錄</b>"
          "<span>這裡記錄每一次會改到資料的後台動作，是事後追查「誰在什麼時候改了什麼」的唯一依據。<br>"
          "從 <a href='#new-account'>新增個別帳號</a> 建立第一個帳號之後就會出現第一筆；"
          "若已經做過這些事卻仍是空的，請通知維運確認稽核有沒有寫進資料庫。</span></div></td></tr>")
    return _page("帳號與稽核", f"""
<div class='card' id='new-account'><h2>新增個別帳號</h2>
<p class='muted'>品牌管理人使用 supervisor 角色；可把單一品牌完整授權給同一人。即使同一人全權管理，回答內容仍必須經過「提案 → 核准發布 → 版本紀錄 → 可撤回」流程。</p>
<p class='muted'>admin 可管理全部品牌；supervisor 只能管理授權品牌並可審核發布；agent 只能服務顧客與提出回答修訂，不可發布。密碼只保存雜湊，不保存明文。</p>
<p class='muted'>安全交付提醒：Email 只寄入口、帳號與角色；臨時密碼請用電話、當面或密碼管理器另行提供，不要把密碼明文放進 Email。</p>
<p class='muted'>更安全的做法：建立帳號後按「產生邀請連結」，讓人員自己設定正式密碼。邀請連結只能使用一次，過期或用過就失效。</p>
<form method='post' action='/admin/accounts/create'>
<div class='grid'><label><span>登入帳號</span><input name='username' required pattern='[a-z0-9._-]{{3,40}}'></label>
<label><span>顯示名稱</span><input name='display_name' required></label>
<label><span>角色</span><select name='role'><option value='agent'>客服 agent：可回覆與提案</option><option value='supervisor'>品牌管理人 supervisor：可審核發布</option><option value='admin'>系統管理員 admin：跨品牌管理</option></select></label>
<label><span>初始密碼（至少 12 字）</span><input type='password' name='password' minlength='12' required autocomplete='new-password'></label></div>
<div class='card'><b>可服務品牌</b><div class='grid'>{tenant_checks}</div></div><button>建立帳號</button></form></div>
<div class='card'><h2>帳號</h2><table><tr><th>人員</th><th>角色</th><th>品牌</th><th>狀態</th><th>操作</th></tr>{user_rows}</table></div>
<div class='card'><h2>最近操作稽核</h2><p class='muted'>只記錄動作與結果，不保存密碼或表單內容。</p>
<table><tr><th>時間</th><th>人員</th><th>角色</th><th>動作</th><th>路徑</th><th>結果</th></tr>{audit_rows}</table></div>""")


@router.post("/accounts/create")
async def create_account(request: Request, username: str = Form(...), display_name: str = Form(...),
                         role: str = Form(...), password: str = Form(...),
                         tenant_ids: list[int] = Form(default=[]),
                         csbot_admin: str | None = Cookie(default=None)):
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    if actor.role != "admin":
        return _forbidden()
    try:
        await admin_auth.create_user(request.app.state.pool, username, display_name, role, password, tenant_ids)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        if "unique" in str(exc).lower():
            raise HTTPException(status_code=409, detail="USERNAME_EXISTS")
        raise
    return RedirectResponse("/admin/accounts", status_code=303)


@router.post("/accounts/{user_id}/password")
async def reset_account_password(user_id: int, request: Request, password: str = Form(...),
                                 csbot_admin: str | None = Cookie(default=None)):
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    if actor.role != "admin":
        return _forbidden()
    try:
        await admin_auth.reset_password(request.app.state.pool, user_id, password)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    await admin_auth.revoke_user_sessions(request.app.state.pool, user_id)
    return RedirectResponse("/admin/accounts", status_code=303)


@router.post("/accounts/{user_id}/invite", response_class=HTMLResponse)
async def create_account_invite(user_id: int, request: Request,
                                csbot_admin: str | None = Cookie(default=None)):
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    if actor.role != "admin":
        return _forbidden()
    try:
        token = await admin_auth.create_password_invite(request.app.state.pool, user_id, actor.user_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    link = f"{_admin_base_url(request)}/invite/{quote(token)}"
    return _private_page("一次性邀請連結", f"""
<div class='card' style='max-width:720px'>
<h2>一次性邀請連結已產生</h2>
<p class='muted'>請把這個連結交給指定人員。它只能使用一次；請不要貼到公開群組，也不要和密碼一起寄送。</p>
<pre id='invite-link'>{html.escape(link)}</pre>
<button type='button' onclick="csbotCopy('invite-link', this)">複製邀請連結</button>
<a href='/admin/accounts'>回帳號管理</a>
</div>""")


@router.post("/accounts/{user_id}/disable")
async def disable_account(user_id: int, request: Request,
                          csbot_admin: str | None = Cookie(default=None)):
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    if actor.role != "admin":
        return _forbidden()
    if actor.user_id == user_id:
        raise HTTPException(status_code=409, detail="CANNOT_DISABLE_SELF")
    async with request.app.state.pool.acquire() as conn:
        await conn.execute("UPDATE admin_users SET is_active=FALSE,updated_at=NOW() WHERE id=$1", user_id)
    await admin_auth.revoke_user_sessions(request.app.state.pool, user_id)
    return RedirectResponse("/admin/accounts", status_code=303)


# 2026-09-03 缺口解剖（docs/SYSTEM-HEALTH-CHECK-20260903.md，Codex 複查採納）：
# v_knowledge_gaps 收的是「所有帶 handoff_reason 的助理訊息」，其中大半不是知識缺口——
# 顧客主動要真人(user_request)、流程確認、轉單提議的回聲(offered_not_created，實測 66 列
# 有 44 列與前一則原因訊息雙算同一題)、合規/安全路由、單日 LLM 事故。
# 預設把這些濾掉，量表才回答得了「知識庫到底缺什麼」；raw view 不動，全部樣貌仍可切換。
GAP_NOISE_REASONS = (
    "user_request",          # 顧客主動要真人——照設計轉接，不是答不出來
    "confirmation-response", # 流程確認回覆
    "offered_not_created",   # 轉單提議通知，與原因訊息雙算同一題
    "medical_device",        # 合規路由：依規定不答，非知識缺口
    "high_risk",             # 安全路由
    "contact_start",         # 留資流程
    "llm_error",             # 基礎設施事故（哨兵另管），非知識問題
)

RESOLUTION_LABELS = {
    "solved": "已解決", "no_response": "顧客未回應", "duplicate": "重複單",
    "transferred": "轉出處理", "needs_followup": "待追蹤",
}


def _handled_by(events: list[dict]) -> list[str]:
    """「誰處理過」＝接手/回覆/注記過的人（去重、保序）。刀 B 純函式。"""
    seen: list[str] = []
    for e in events or []:
        if e["kind"] in ("claim", "reply", "note") and e["actor"] not in seen:
            seen.append(e["actor"])
    return seen


GAP_REASON_LABELS = {
    "low_confidence": "檢索低分", "model_declined": "模型拒答", "repeated": "連續低分",
    "self_low_confidence": "自評低信心", "user_request": "顧客要真人",
    "confirmation-response": "流程確認", "offered_not_created": "轉單提議(回聲)",
    "medical_device": "醫材合規", "high_risk": "高風險", "contact_start": "留資流程",
    "llm_error": "LLM 事故",
}


# 知識熱點的排序欄位（網址上的名字 → SQL 欄位）。白名單：ORDER BY 無法參數化。
_HOTSPOT_SORTS = {
    "tenant": "tenant",
    "question": "user_question",
    "times": "times",
    "score": "best_score",
    "last": "last_seen",
}


@router.get("/gaps", response_class=HTMLResponse)
async def gaps(request: Request, view: str = Query(default="focus"),
               q: str = Query(default=""),
               sort: str = Query(default="times"),
               order: str = Query(default="desc"),
               csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    # 2026-09-06：這一頁在此之前只問「有沒有登入」，沒有問「你是誰」——
    # 於是任何一個後台帳號都看得到所有品牌顧客**逐字問的問句**，外加品牌 slug。
    # 缺口頁跟 handoffs 一樣是清單頁，牆的形狀也一樣：先算出這個人管得到哪些品牌，
    # 再把那份名單交給資料庫去篩，不是撈回來之後在 Python 裡挑。
    #
    # 差別只在對得上的欄位：v_knowledge_gaps 給的是 slug（tenant）不是 tenant_id，
    # 所以這裡換算成 slug 清單、用 `tenant = ANY(...)`。改 view 讓它多吐一個
    # tenant_id 是 schema 變更，那要另外走流程，不該夾在一個外洩修補裡。
    #
    # 全域 admin 不套名單，而理由不是「他反正看得到全部」——是**兩個數字不能打架**。
    # 總覽的 gaps7 KPI（本檔 :1444）對 admin 是 `scope = None`，直接 JOIN tenants
    # 算全部；而這裡的名單來自 TenantRegistry，它只載 `is_active` 的品牌。
    # 品牌一停用，KPI 仍數得到它過去的缺口，這一頁卻一筆都不列——同一個後台
    # 兩個數字互相矛盾，而看的人無從判斷哪個才對。缺口頁是稽核用途，
    # 停用品牌的歷史正是稽核最需要看的東西。
    #
    # 空名單（actor 解不出來）仍然是「什麼都看不到」，不是「看到全部」——
    # 分野在 None 與 []，不是在「有沒有東西」。
    actor = actor_from_token(csbot_admin)
    allowed_slugs = None if (actor and actor.role == "admin") else [
        t.slug for t in request.app.state.tenants.all()
        if actor and _allowed(actor, t.id)]
    show_all = view == "all"
    keyword = q.strip()[:80]
    conds = [] if show_all else ["NOT (handoff_reason = ANY($1))"]
    params = [] if show_all else [list(GAP_NOISE_REASONS)]
    if keyword:
        params.append(f"%{keyword}%")
        conds.append(f"user_question ILIKE ${len(params)}")
    # 編號接在最後面算出來，不寫死：前面兩個條件是動態的，
    # 「真缺口/全部」與「有沒有搜尋關鍵字」四種組合下 $n 各不相同。
    params.append(allowed_slugs)
    # 用 KPI 那邊同一個寫法（`$n IS NULL OR ...`）而不是「admin 就不加這個條件」：
    # 兩條路徑同一句 SQL，比較不會有人只改到其中一邊。
    conds.append(f"(${len(params)}::text[] IS NULL"
                 f" OR tenant = ANY(${len(params)}::text[]))")
    where = "WHERE " + " AND ".join(conds)
    # 依欄位排序（2026-09-11 團隊：「改成知識熱點，可以依照不同欄位去找排序」）。
    # 欄位與方向走白名單再拼進 SQL——ORDER BY 不能用參數，白名單是唯一的防線。
    sort_key = sort if sort in _HOTSPOT_SORTS else "times"
    direction = "ASC" if order == "asc" else "DESC"
    order_by = f"{_HOTSPOT_SORTS[sort_key]} {direction} NULLS LAST, times DESC, last_seen DESC"
    async with request.app.state.pool.acquire() as conn:
        rows = await conn.fetch(f"""
            SELECT tenant, user_question, count(*) AS times,
                   max(top_score) AS best_score, max(created_at) AS last_seen
            FROM v_knowledge_gaps
            {where}
            GROUP BY tenant, user_question
            ORDER BY {order_by} LIMIT 100
        """, *params)
        # 原因分佈以前連 WHERE 都沒有。它不印問句，所以外洩的形狀比較不明顯，
        # 但那幾個數字是把別的品牌的轉真人筆數加進來湊出來的——
        # 既是別人的營運量，也會讓自己這一頁的統計對不上下面的表格。
        breakdown = await conn.fetch("""
            SELECT handoff_reason, count(*) AS n FROM v_knowledge_gaps
            WHERE ($1::text[] IS NULL OR tenant = ANY($1::text[]))
            GROUP BY 1 ORDER BY n DESC
        """, allowed_slugs)
    chips = " ".join(
        f"<span class='pill'>{html.escape(GAP_REASON_LABELS.get(b['handoff_reason'], b['handoff_reason']))} {b['n']}</span>"
        for b in breakdown)
    kq = f"&q={quote(keyword)}" if keyword else ""
    tabs = (f"<a class='pill{' sel' if not show_all else ''}' href='/admin/gaps{('?q=' + quote(keyword)) if keyword else ''}'>真缺口</a> "
            f"<a class='pill{' sel' if show_all else ''}' href='/admin/gaps?view=all{kq}'>全部轉真人紀錄</a>")
    search_box = (f"<form method='get' action='/admin/gaps' class='filters' role='search'>"
                  f"<input type='hidden' name='view' value='{'all' if show_all else 'focus'}'>"
                  f"<label class='filter-search'><span class='muted'>搜尋顧客問句</span>"
                  f"<input name='q' maxlength='80' value='{html.escape(keyword)}' "
                  f"placeholder='例如：醫療器材、下載'></label>"
                  f"<button type='submit'>搜尋</button></form>")
    body = "".join(
        f"<tr><td>{html.escape(r['tenant'])}</td>"
        f"<td>{html.escape(r['user_question'][:120])}</td>"
        f"<td>{r['times']}</td>"
        f"<td>{(f'{r['best_score']:.3f}') if r['best_score'] is not None else '—'}</td>"
        f"<td>{r['last_seen']:%m-%d %H:%M}</td></tr>"
        for r in rows
    ) or ("<tr><td colspan=5><div class='empty'><b>目前沒有知識熱點紀錄</b>"
          "<span>缺口只在「顧客問了、但知識庫答不出來」時才會留下，所以空白代表最近沒有答不出來的問題。<br>"
          "想確認顧客實際問了什麼，看 <a href='/admin/conversations'>對話紀錄</a>；"
          "若連對話都是空的，代表入口還沒接上，不是知識庫很完整。</span></div></td></tr>")
    hint = ("這一頁只列「知識庫真的答不出來」的問題（檢索低分、模型拒答、連續低分）。<b>次數多的優先補進 FAQ</b>"
            "——補內容比調參數有效得多。顧客主動要真人、合規轉接等紀錄不在此列，切「全部轉真人紀錄」可見。"
            if not show_all else
            "這是<b>所有</b>轉真人相關紀錄——包含顧客主動要真人、流程確認與合規轉接；"
            "它們是轉接軌跡，不代表知識庫答不出來。要看真缺口請切回「真缺口」。")
    def header(key: str, label: str) -> str:
        """可以點的欄位標題。點目前的欄位＝反轉方向；點別的欄位＝從大到小（問句與品牌從 A 到 Z）。"""
        active = key == sort_key
        if active:
            next_dir = "asc" if direction == "DESC" else "desc"
        else:
            next_dir = "asc" if key in ("tenant", "question") else "desc"
        query = urlencode({k: v for k, v in (("view", "all" if show_all else ""), ("q", keyword),
                                             ("sort", key), ("order", next_dir)) if v})
        arrow = (" ▼" if direction == "DESC" else " ▲") if active else ""
        aria = f" aria-sort='{'descending' if direction == 'DESC' else 'ascending'}'" if active else ""
        return (f"<th{aria}><a href='/admin/gaps?{html.escape(query, quote=True)}' "
                f"title='依{label}排序'>{label}{arrow}</a></th>")
    heads = (header("tenant", "品牌") + header("question", "客戶問句") + header("times", "次數")
             + header("score", "最高分") + header("last", "最近一次"))
    return _page("知識熱點", f"""<div class="card"><h2>知識熱點</h2>
<details class="help-fold"><summary><span class="muted">這一頁在看什麼？</span></summary>
<p class="muted">{hint}</p></details>
<p>{tabs}</p>
{search_box}
<p class="muted">原因分佈：{chips}</p>
<table class="sortable"><tr>{heads}</tr>{body}</table></div>""")


@router.get("/tenants", response_class=HTMLResponse)
async def tenants_page(request: Request, csbot_admin: str | None = Cookie(default=None),
                       brand: str = Query(default="")):
    if not _authed(csbot_admin):
        return _login_page()
    # 2026-09-07：寫入的門在 2026-09-01 就鎖了（save_tenant 下面那道 _allowed，
    # 稽核抓到的 IDOR），但**印出同一份資料的這一頁沒有跟著鎖**。於是「改不了
    # 別家品牌」是真的，「看不到別家品牌」從來不是——而這一頁印的正是設定本身：
    # 轉真人通知收件信箱、允許嵌入的網域、招呼語與快捷按鈕、
    # 以及 LINE 的 Bot User ID（destination，多品牌分流的鑰匙，明文躺在 value 裡）。
    # channel_secret 與 channel_token 只印「已設定／尚未設定」，沒有印出值；
    # 但那兩個狀態燈本身也是別家品牌的接線進度。
    #
    # 鎖了寫入卻沒鎖讀取，是這個 repo 這一週第三次出現的同型缺口
    # （gaps、services，加這一頁）：權限檢查跟著「會不會改到資料」走，
    # 而外洩只需要「印不印得出來」。
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _login_page()
    scope = None if actor.role == "admin" else sorted(actor.tenant_ids)
    async with request.app.state.pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT t.id, t.slug, t.name, t.service_id, t.min_relevance_score, t.allowed_origins,
                   t.settings,
                   (SELECT credentials FROM tenant_channels c
                     WHERE c.tenant_id = t.id AND c.kind='line' LIMIT 1) AS line
            FROM tenants t
            WHERE t.is_active AND ($1::int[] IS NULL OR t.id = ANY($1::int[]))
            ORDER BY t.slug
        """, scope)
        # 服務下拉也要篩，但**不能篩掉自己品牌所屬的那一個**：選項少了它，
        # 表單上的 selected 會落空、變成預設選第一個，然後按下儲存就把品牌
        # 悄悄換到別的服務群組去（save_tenant 收的是 service_id）。
        # 所以條件寫成「這個服務底下有你看得到的品牌」——可見品牌自己的服務
        # 必然滿足，同時服務群組的完整名冊不再外流。
        services = await conn.fetch("""
            SELECT id, name FROM services s
             WHERE s.is_active
               AND ($1::int[] IS NULL OR EXISTS (
                     SELECT 1 FROM tenants t
                      WHERE t.service_id = s.id AND t.is_active
                        AND t.id = ANY($1::int[])))
             ORDER BY name
        """, scope)

    service_options = lambda selected: "".join(
        f'<option value="{s["id"]}" {"selected" if s["id"] == selected else ""}>{html.escape(s["name"])}</option>'
        for s in services)

    # 2026-09-07：`?brand=<slug>` 指名要展開哪一張——總覽的「品牌設定」、上線檢查表的
    # 「去填」都帶著它來，人是為了某一個品牌來的，展開別家（預設第一張）等於沒帶路。
    # 純 `#slug` 錨點只會捲到那張卡，收合的 <details> 不會因為被錨到就打開。
    # 指名的 slug 不在名單上（打錯、或那個品牌看不到）就退回「第一張開」，不變成全收。
    # 網址上叫 brand 而不是 open，理由不是命名品味：`open` 是 Python 內建函式，
    # 拿它當查詢參數名，FastAPI 就會在這支函式裡建一個叫 open 的區域變數，
    # 從此這支函式呼叫不到 open()——而爆炸點會在幾十行以外，看起來完全不像
    # 是網址參數造成的。`tests/test_workbench_layout.py` 那條遮蔽檢查抓到的
    # 就是這件事（2026-09-07）。
    open_slug = brand if any(r["slug"] == brand for r in rows) else ""

    def block(r, index):
        # 2026-09-07 收密度：1320×760 實測每張品牌卡 1072px、一屏只看得到一個品牌。
        is_open = (r["slug"] == open_slug) if open_slug else index == 0
        # 這一頁正是「營運內容」要去填的地方，填四個品牌要捲四屏，人會填到第二個就放棄。
        # 卡頭（代稱、名稱）永遠可見，表單整段收進 <details>；只有第一張預設展開，
        # 讓人一進頁面就看得到「表單長什麼樣」，其餘按一下再展。不靠 JS。
        line = r["line"] or {}
        if isinstance(line, str):
            try:
                line = json.loads(line)
            except ValueError:
                line = {}
        s = r["settings"] or {}
        if isinstance(s, str):
            try:
                s = json.loads(s)
            except ValueError:
                s = {}
        return f"""<div class="card" id="{html.escape(r['slug'])}"><h2>{html.escape(r['slug'])}
<span class="muted">{html.escape(r['name'])}</span></h2>
<details class="ticket-log brand-fold"{' open' if is_open else ''}>
<summary>編輯設定：通知信箱・招呼語與口吻・LINE 接線・網站嵌入碼</summary>
<form method="post" action="/admin/tenants/{r['id']}/save"><div class="grid">
<label><span>所屬服務</span><select name="service_id">{service_options(r['service_id'])}</select></label>
<label><span>顯示名稱</span><input name="name" value="{html.escape(r['name'])}"></label>
<label><span>相關度門檻（留空＝用全域 {settings.min_relevance_score}）</span>
<input name="min_score" value="{r['min_relevance_score'] if r['min_relevance_score'] is not None else ''}"></label>
<label><span>轉真人通知收件信箱</span>
<input name="notify_email" value="{html.escape(str(s.get('notify_email','')))}"
 placeholder="留空則用全域設定">{_notify_email_warning(s)}</label>
<label><span>允許嵌入的網域（逗號分隔）</span>
<input name="origins" value="{html.escape(','.join(r['allowed_origins'] or []))}"
 placeholder="https://www.example.com"></label>
</div>
<h2 style="margin-top:18px">這個品牌怎麼說話</h2>
<p class="muted">留空的話用一句只帶品牌名的通用招呼——通用而正確，好過具體而錯誤。
<b>危機回覆（自傷、暴力、安心專線）不在這裡，也永遠不開放編輯</b>：那不是文案是責任。</p>
<div class="grid">
<label><span>加好友的第一句話</span>
<textarea name="welcome_text" rows="2" style="field-sizing:content;min-height:2.8em"
 placeholder="留空＝「您好，歡迎加入「{html.escape(r['name'])}」👋…」"
>{html.escape(str(s.get('welcome_text','')))}</textarea></label>
<label><span>底下的快捷按鈕（逗號分隔，最多 13 個）</span>
<input name="welcome_options" value="{html.escape(','.join(str(o) for o in (s.get('welcome_options') or [])))}"
 placeholder="留空＝產品介紹,使用方式,購買方案,聯絡客服"></label>
<label><span>「我可以協助…」要接什麼</span>
<input name="help_topics" value="{html.escape(str(s.get('help_topics','')))}"
 placeholder="留空＝產品、使用方式、購買方案與客服流程">
<span class="muted">顧客要求看系統提示時，拒絕的那半句是寫死的，只有這半句跟著品牌走。</span></label>
</div>
<h2 style="margin-top:18px">LINE 官方帳號</h2>
<p class="muted">請將下方的接收通知網址（Webhook URL）貼到 LINE Developers 後台，再填寫頻道密鑰（Channel secret）和存取權杖（access token）。</p>
<div class="actions">
<code id="line-hook-{r['id']}" class="pill">{html.escape(_line_webhook_url(request))}</code>
<button type="button" class="ghost" onclick="csbotCopy('line-hook-{r['id']}',this)">複製接收通知網址</button>
<a href="/admin/tenants/{r['id']}/line-check" target="_blank" rel="noopener">檢查接線狀態</a>
</div>
<div class="actions">{_line_status_lights(line)}</div>
<div class="grid">
<label><span>LINE Bot 使用者 ID（destination）</span>
<input name="line_destination" value="{html.escape(str(line.get('destination','')))}"
 placeholder="U 開頭，多品牌分流的鑰匙"></label>
<label><span>LINE 頻道密鑰（Channel secret）</span>
<input name="line_secret" type="password" placeholder="{'已設定，留空則不變更' if line.get('channel_secret') else '尚未設定'}"></label>
<label><span>LINE 頻道存取權杖（Channel access token）</span>
<input name="line_token" type="password" placeholder="{'已設定，留空則不變更' if line.get('channel_token') else '尚未設定'}"></label>
</div>
<div class="actions"><button>儲存</button><a href="/admin/tenants/{r['id']}/content">管理知識內容</a></div></form>
<h2 style="margin-top:20px">網站嵌入碼</h2>
<p class="muted">把這一行貼進客戶網站的 &lt;/body&gt; 之前，右下角就會出現客服氣泡。
不需要改客戶的伺服器設定。</p>
<pre id="snip-{r['id']}">{html.escape(_embed_snippet(r['slug']))}</pre>
<div class="actions" style="margin-top:8px">
<button type="button" class="ghost" onclick="csbotCopy('snip-{r['id']}',this)">複製</button>
<a href="/widget?tenant={html.escape(r['slug'])}" target="_blank">預覽聊天視窗</a>
</div>
<p class="muted" style="margin-top:8px">可加參數：<code>&amp;color=%23ff6600</code> 換氣泡顏色、
<code>&amp;side=left</code> 移到左下角、<code>&amp;label=聯絡我們</code> 改按鈕說明。<br>
建議把上面「允許嵌入的網域」填成客戶的網址，方便日後盤點誰在用。
（更正：這個欄位不影響嵌入能不能用——embed.js 是塞一個 iframe 進去，
視窗內的請求走同源、不經 CORS。留空不會讓聊天視窗失效。）</p>
</details></div>"""

    # 建立品牌是 admin 專屬（create_tenant 開頭就是 `role != "admin"` -> 403）。
    #
    # 2026-09-07：這張表單原本無條件印給每一個登入者。今天早上之前那不是問題——
    # 因為 create_tenant 當時**根本沒有角色檢查**，任何客服都建得了品牌。
    # 今早補上檢查之後，洞變成了假出口：非管理員填完整張表單、按下建立，拿到 403。
    # 後端拒絕得對、前端印的東西也沒壞，兩邊各自都「正確」，所以沒有任何測試會紅。
    # 修一半比不修更難發現——權限在後端補、畫面留在原地。
    is_admin = actor.role == "admin"

    listing = "".join(block(r, i) for i, r in enumerate(rows))
    if not rows:
        # 兩種人「為什麼是空的」原因不同，共用一句話會讓其中一種人去做他做不到的事。
        #
        # 非管理員那句裡的「帳號與稽核」**刻意只是敘述、不做成連結**：
        # accounts_page 開頭就是 `if actor.role != "admin": return _forbidden()`，
        # 指過去就是在修假出口的同一段程式裡造一個新的假出口。
        # 前例與理由見 tests/test_empty_state_can_create.py 的開頭註解。
        listing = ("<div class='card'><div class='empty'><b>還沒有任何品牌</b>"
                   "<span>品牌是知識庫、網域白名單與 LINE 接線的單位。"
                   "用<a href='#new-tenant'>下面的表單</a>建立第一個。</span></div></div>"
                   ) if is_admin else (
                  "<div class='card'><div class='empty'><b>你的帳號還沒有被授權任何品牌</b>"
                  "<span>這一頁是空的，不是故障——它只列出授權給你的品牌。"
                  "請管理員在「帳號與稽核」為你授權。</span></div></div>")

    create_card = f"""
<div class="card" id="new-tenant"><h2>新增品牌</h2>
<form method="post" action="/admin/tenants/create"><div class="grid">
<label><span>品牌代稱（英數與連字號，網站嵌入時要用）</span>
<input name="slug" required placeholder="fit-notes"></label>
<label><span>顯示名稱</span><input name="name" required placeholder="Fit-Notes®"></label>
<label><span>所屬服務</span><select name="service_id" required>{service_options(None)}</select></label>
</div><button>建立</button></form>
<p class="muted" style="margin-top:10px">建立後用匯入器灌內容：<br>
<code>python scripts/ingest_wordpress.py https://網址 --tenant 品牌代稱</code></p></div>""" if is_admin else (
        "<div class='card'><h2>新增品牌</h2><div class='empty'><b>只有管理員能建立品牌</b>"
        "<span>這一頁不提供建立表單給非管理員，因為送出必定被拒——"
        "看得到卻按不動的入口，比沒有入口更難查。"
        "需要新的品牌時請管理員建立。</span></div></div>")

    return _page("品牌管理", listing + create_card)


@router.post("/tenants/create")
async def create_tenant(request: Request, slug: str = Form(...), name: str = Form(...), service_id: int = Form(...),
                        csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    # 2026-09-07：這裡本來只有上面那行。`tests/test_admin_tenant_authorization.py`
    # 的 AUTHZ_EXEMPT 白名單把這條列為豁免，理由寫著「由 admin 角色檢查把關」——
    # **而那個檢查當時並不存在**。豁免的理由是假的，所以掃描器放它過去，
    # 而任何一個登入的客服都能建立新品牌。
    #
    # 現在把那句話變成真的。建品牌是全域動作（它決定誰之後管得到什麼），
    # 比照 accounts_page 的先例走角色閘門，不是品牌閘門——建之前還沒有品牌可以比對。
    actor = actor_from_token(csbot_admin)
    if actor is None or actor.role != "admin":
        return _forbidden()
    slug = slug.strip().lower()
    if not _valid_slug(slug) or not name.strip():
        raise HTTPException(status_code=422, detail="品牌代稱或名稱格式錯誤")
    async with request.app.state.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO tenants (slug, name, service_id) VALUES ($1, $2, $3) ON CONFLICT (slug) DO NOTHING",
            slug, name.strip(), service_id)
    await request.app.state.tenants.load()
    return RedirectResponse("/admin/tenants", status_code=303)


@router.post("/tenants/{tenant_id}/save")
async def save_tenant(
    tenant_id: int, request: Request,
    name: str = Form(""), service_id: int = Form(...), min_score: str = Form(""), notify_email: str = Form(""),
    origins: str = Form(""), line_destination: str = Form(""),
    line_secret: str = Form(""), line_token: str = Form(""),
    welcome_text: str = Form(""), welcome_options: str = Form(""),
    help_topics: str = Form(""),
    csbot_admin: str | None = Cookie(default=None),
):
    if not _authed(csbot_admin):
        return _login_page()
    # 只檢查「有沒有登入」不夠：沒有這一關，任何登入者都能改別家品牌的設定，
    # 包含 LINE 憑證。2026-09-01 安全稽核抓到的越權寫入（IDOR）。
    actor = actor_from_token(csbot_admin)
    if actor is None or not _allowed(actor, tenant_id):
        return _forbidden()

    try:
        score = float(min_score) if min_score.strip() else None
    except ValueError:
        score = None
    origin_list = _normalize_origins(origins)

    async with request.app.state.pool.acquire() as conn:
        await conn.execute("""
            UPDATE tenants
               SET name = $2,
                   service_id = $3,
                   min_relevance_score = $4,
                   allowed_origins = $5,
                   settings = settings || $6::jsonb
             WHERE id = $1
        """, tenant_id, name.strip(), service_id, score, origin_list,
             json.dumps({
                 "notify_email": notify_email.strip(),
                 # 三個欄位都存，即使是空字串——空字串的意思是「這個品牌
                 # 沒有自己的說法，用通用的」，那跟「這個鍵不存在」是同一件事，
                 # 但**存進去才刪得掉**：如果只在有值時寫入，填過一次的品牌
                 # 就再也清不回通用版，只能改成別的字。
                 "welcome_text": welcome_text.strip(),
                 "welcome_options": [o.strip() for o in welcome_options.split(",")
                                     if o.strip()],
                 "help_topics": help_topics.strip(),
             }))

        if line_destination.strip() or line_secret or line_token:
            # 取 id 一起回來：sql/026 為了多官方帳號把 (tenant_id, kind) 的唯一約束
            # 拿掉了，所以一個品牌可以有好幾列 line。少了那個約束，原本的
            # `ON CONFLICT (tenant_id, kind)` 會直接拋
            # 「no unique or exclusion constraint matching」——也就是說 026 上線之後
            # 這個表單一次都存不進去。這裡改成「查到就更新那一列，查不到才新增」。
            #
            # 這一頁只管一個帳號（第一列）。多帳號的維護是另一個介面的事，
            # 但這裡至少要保證：既有的那一個改得動、還沒有的那一個建得起來。
            existing = await conn.fetchrow(
                "SELECT id, credentials FROM tenant_channels"
                " WHERE tenant_id=$1 AND kind='line' ORDER BY id LIMIT 1",
                tenant_id)
            raw = existing["credentials"] if existing else None
            creds = raw if isinstance(raw, dict) else (
                json.loads(raw) if isinstance(raw, str) and raw else {})
            if line_destination.strip():
                creds["destination"] = line_destination.strip()
            # 密碼欄留空＝不變更，避免每次存檔都要重打
            if line_secret:
                creds["channel_secret"] = line_secret
            if line_token:
                creds["channel_token"] = line_token
            if existing:
                await conn.execute(
                    "UPDATE tenant_channels SET credentials = $2::jsonb WHERE id = $1",
                    existing["id"], json.dumps(creds))
            else:
                await conn.execute(
                    "INSERT INTO tenant_channels (tenant_id, kind, credentials)"
                    " VALUES ($1, 'line', $2::jsonb)",
                    tenant_id, json.dumps(creds))

    await request.app.state.tenants.load()
    return RedirectResponse("/admin/tenants", status_code=303)


@router.get("/tenants/{tenant_id}/line-check")
async def line_check(tenant_id: int, request: Request,
                     csbot_admin: str | None = Cookie(default=None)):
    """本機接線自檢。刻意不呼叫 LINE 官方 API——那會產生對外請求與計費，
    也會把憑證帶出這台機器。這裡只回布林，永遠不回憑證值。"""
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    actor = actor_from_token(csbot_admin)
    if actor is None or not _allowed(actor, tenant_id):
        return _forbidden()
    tenant = next((t for t in request.app.state.tenants.all() if t.id == tenant_id), None)
    if tenant is None:
        return JSONResponse({"code": "TENANT_NOT_FOUND"}, status_code=404)
    async with request.app.state.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT credentials FROM tenant_channels WHERE tenant_id=$1 AND kind='line' AND is_active",
            tenant_id,
        )
    raw = (row["credentials"] if row else None) or {}
    creds = json.loads(raw) if isinstance(raw, str) else dict(raw)
    destination = str(creds.get("destination", ""))
    resolved = request.app.state.tenants.by_line_destination(destination) if destination else None
    checks = {
        "destination": bool(destination),
        "channel_secret": bool(creds.get("channel_secret")),
        "channel_token": bool(creds.get("channel_token")),
        # destination 要能反查回自己，否則訊息會被分流到別的品牌
        "destination_resolves_to_this_tenant": bool(resolved and resolved[0].id == tenant_id),
        "public_base_url_configured": bool(settings.public_base_url),
    }
    return JSONResponse({
        "ok": all(checks.values()),
        "checks": checks,
        "webhook_url": _line_webhook_url(request),
        "note": ("" if settings.public_base_url else
                 "尚未設定 PUBLIC_BASE_URL，畫面上顯示的網址可能不是對外網址，請確認後再貼到 LINE 後台。"),
    })


# ---------------- 服務時段（人工客服班表） ----------------
# 班表模型 2026-09-02 就已經全 JSONB 可設定（service_hours.py），但一直只能
# 改程式或手改資料庫——對 團隊 來說等於不存在。這頁補上「產品」那一半。

_WEEKDAY_LABELS = [(1, "一"), (2, "二"), (3, "三"), (4, "四"), (5, "五"), (6, "六"), (7, "日")]


def parse_service_hours_form(weekdays: list[str], open_at: str, close_at: str,
                             break_start: str, break_end: str, closed_dates: str,
                             respect_holidays: bool) -> dict:
    """表單 → settings.service_hours。壞輸入丟 ValueError（帶顧客看得懂的訊息），
    絕不靜默落庫——resolve_service_hours 的「壞一格退一格」是給舊資料的寬容，
    新輸入應該當場退件。"""
    days = sorted({int(d) for d in weekdays if str(d).strip().isdigit() and 1 <= int(d) <= 7})
    if not days:
        raise ValueError("至少要勾一個工作日；全休想表達「暫停人工服務」請改用公休日。")

    def _t(raw: str, label: str) -> str:
        raw = raw.strip()
        parts = raw.split(":")
        if len(parts) == 2 and all(p.isdigit() for p in parts) \
                and 0 <= int(parts[0]) <= 23 and 0 <= int(parts[1]) <= 59:
            return f"{int(parts[0]):02d}:{int(parts[1]):02d}"
        raise ValueError(f"{label}要是 HH:MM（例如 09:00），收到的是「{raw or '空白'}」。")

    open_s, close_s = _t(open_at, "上班時間"), _t(close_at, "下班時間")
    if close_s <= open_s:
        raise ValueError(f"下班（{close_s}）要晚於上班（{open_s}）；跨夜班表目前不支援。")

    breaks: list[list[str]] = []
    if break_start.strip() or break_end.strip():
        if not (break_start.strip() and break_end.strip()):
            raise ValueError("午休要同時填開始與結束，只填一半我不知道另一半是幾點。")
        bs, be = _t(break_start, "午休開始"), _t(break_end, "午休結束")
        if be <= bs:
            raise ValueError(f"午休結束（{be}）要晚於開始（{bs}）。")
        if bs < open_s or be > close_s:
            raise ValueError("午休要落在上班時間內，不然那段本來就沒人。")
        breaks = [[bs, be]]

    closed: list[str] = []
    for line in closed_dates.splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            closed.append(date.fromisoformat(raw).isoformat())
        except ValueError:
            raise ValueError(f"公休日「{raw}」不是 YYYY-MM-DD 格式的日期。")

    return {
        "weekdays": days, "open": open_s, "close": close_s, "breaks": breaks,
        "closed_dates": sorted(set(closed)),
        "respect_public_holidays": bool(respect_holidays),
        "utc_offset_hours": 8,
    }


@router.get("/service-hours", response_class=HTMLResponse)
async def service_hours_page(request: Request, notice: str = Query(default=""),
                             error: str = Query(default=""),
                             csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _forbidden()
    tenants = [t for t in request.app.state.tenants.all() if _allowed(actor, t.id)]

    def block(t):
        hours = service_hours_model.resolve_service_hours(t)
        raw = (t.settings or {}).get("service_hours", {}) if isinstance(t.settings, dict) else {}
        brk = hours.breaks[0] if hours.breaks else None
        day_boxes = "".join(
            f"<label class='pill' style='cursor:pointer'><input type='checkbox' name='weekdays' value='{n}'"
            f"{' checked' if n in hours.weekdays else ''}> {label}</label> "
            for n, label in _WEEKDAY_LABELS)
        open_now = hours.is_open()
        status = "🟢 此刻在服務時間內" if open_now else \
            f"⚪ 此刻非服務時間（下次：{hours.next_open_text() or '未排定'}）"
        extra = ""
        if isinstance(raw.get("breaks"), list) and len(raw["breaks"]) > 1:
            extra = ("<p class='muted'>⚠️ 這個品牌目前設了多段休息，本表單只編輯第一段；"
                     "儲存後其餘段落會被移除。</p>")
        return f"""<div class="card"><h2>{html.escape(t.name)}</h2>
<p class="muted">顧客現在看到的說法：「{html.escape(hours.describe())}」 · {status}</p>{extra}
<form method="post" action="/admin/service-hours/{t.id}/save"><div class="grid">
<label><span>工作日</span><span>{day_boxes}</span></label>
<label><span>上班</span><input name="open_at" value="{service_hours_model._hhmm(hours.open_at)}" size="5"></label>
<label><span>下班</span><input name="close_at" value="{service_hours_model._hhmm(hours.close_at)}" size="5"></label>
<label><span>午休開始（留空＝不午休）</span>
<input name="break_start" value="{service_hours_model._hhmm(brk[0]) if brk else ''}" size="5"></label>
<label><span>午休結束</span>
<input name="break_end" value="{service_hours_model._hhmm(brk[1]) if brk else ''}" size="5"></label>
<label><span>品牌公休日（一行一個，YYYY-MM-DD）</span>
<textarea name="closed_dates" rows="3">{html.escape(chr(10).join(sorted(hours.closed_dates)))}</textarea></label>
<label><span>國定假日</span><label><input type="checkbox" name="respect_holidays" value="1"
{' checked' if hours.respect_public_holidays else ''}> 依行政院行事曆休假</label></label>
</div><div class="actions"><button>儲存班表</button></div></form></div>"""

    flash = ""
    if error:
        flash = f"<div class='card' style='border-color:var(--st-err)'><b>沒有存進去：</b>{html.escape(error)}</div>"
    elif notice:
        flash = f"<div class='card'><b>{html.escape(notice)}</b></div>"
    intro = ("<div class='card'><h2>服務時段</h2><p class='muted'>"
             "這裡改的是「顧客聽到的實話」：非服務時間機器人會改口、告知下一個上班時刻，"
             "轉真人提議與工單回覆承諾也跟著這張班表。存檔立即生效，不需要重啟。</p></div>")
    return _page("服務時段", intro + flash + "".join(block(t) for t in tenants))


@router.post("/service-hours/{tenant_id}/save")
async def save_service_hours(tenant_id: int, request: Request,
                             open_at: str = Form(""), close_at: str = Form(""),
                             break_start: str = Form(""), break_end: str = Form(""),
                             closed_dates: str = Form(""), respect_holidays: str = Form(""),
                             weekdays: list[str] = Form(default=[]),
                             csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    # 比照 tenants/save：沒有這一關，任何登入者都能改別家品牌的班表（IDOR）。
    actor = actor_from_token(csbot_admin)
    if actor is None or not _allowed(actor, tenant_id):
        return _forbidden()
    try:
        payload = parse_service_hours_form(weekdays, open_at, close_at,
                                           break_start, break_end, closed_dates,
                                           bool(respect_holidays))
    except ValueError as exc:
        return RedirectResponse(f"/admin/service-hours?error={quote(str(exc))}", status_code=303)
    async with request.app.state.pool.acquire() as conn:
        await conn.execute(
            "UPDATE tenants SET settings = settings || $2::jsonb WHERE id = $1",
            tenant_id, json.dumps({service_hours_model.TENANT_SETTINGS_KEY: payload}))
    await request.app.state.tenants.load()
    return RedirectResponse(f"/admin/service-hours?notice={quote('班表已儲存，立即生效。')}",
                            status_code=303)


@router.get("/tenants/{tenant_id}/content", response_class=HTMLResponse)
async def tenant_content(tenant_id: int, request: Request,
                         csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    # 同上：沒有這一關，登入者可讀取任何品牌的知識庫內容（越權讀取）。
    actor = actor_from_token(csbot_admin)
    if actor is None or not _allowed(actor, tenant_id):
        return _forbidden()
    async with request.app.state.pool.acquire() as conn:
        tenant = await conn.fetchrow("SELECT id,slug,name,allowed_origins FROM tenants WHERE id=$1", tenant_id)
        if tenant is None:
            raise HTTPException(status_code=404, detail="找不到品牌")
        docs = await conn.fetch("""SELECT d.id,d.title,d.source_url,d.category,d.updated_at,count(c.id) chunks
            FROM kb_documents d LEFT JOIN kb_chunks c ON c.document_id=d.id
            WHERE d.tenant_id=$1 GROUP BY d.id ORDER BY d.updated_at DESC""", tenant_id)
    origins = "".join(f"<span class='pill'>{html.escape(o)}</span> " for o in tenant['allowed_origins']) or "<span class='pill warn'>未限制（僅適合開發）</span>"
    def document_row(r):
        source = (f'<a href="{html.escape(r["source_url"])}" target="_blank" '
                  f'rel="noopener">來源</a>') if r["source_url"] else "手動文件"
        return (
            f"<tr><td><b>{html.escape(r['title'])}</b>"
            f"<div class='muted'>{html.escape(r['category'] or '未分類')}</div></td>"
            f"<td>{source}</td><td>{r['chunks']}</td>"
            f"<td>{r['updated_at']:%Y-%m-%d %H:%M}</td>"
            f"<td><form method='post' action='/admin/tenants/{tenant_id}/content/{r['id']}/delete' "
            f"onsubmit=\"return confirm('確定刪除此文件與全部段落？此操作無法由介面復原。')\">"
            f"<button class='danger'>刪除</button></form></td></tr>"
        )

    rows = "".join(document_row(r) for r in docs) or (
        "<tr><td colspan=5><div class='empty'><b>這個品牌還沒有任何知識文件</b>"
        "<span>沒有文件，智能客服就答不出這個品牌的任何問題，只會一律轉真人客服。<br>"
        "到 <a href='#import-knowledge'>匯入知識內容</a> 貼上網址或上傳檔案，建立第一份文件。</span></div></td></tr>")
    return _page(f"{tenant['name']}內容", f"""<div class="card"><h2>{html.escape(tenant['name'])}｜網域與知識內容</h2>
<p>{origins}</p><p class="muted">網域白名單請到
<a href="/admin/tenants">品牌管理</a>修改。</p></div>
{_import_panel(tenant_id, tenant['slug'])}
<div class="card"><h2>知識文件（{len(docs)}）</h2><table><tr><th>文件</th><th>來源</th><th>段落</th><th>更新</th><th>操作</th></tr>{rows}</table></div>""")


def _import_panel(tenant_id: int, slug: str) -> str:
    """匯入知識庫的介面。

    WordPress 匯入要跑幾十次 embedding，同步做瀏覽器會等到逾時，
    所以丟背景並顯示上一次的結果，使用者重新整理就看得到進度。
    """
    job = importer.status_of(tenant_id)
    if job is None:
        state = ""
    else:
        cls = {"running": "pill", "done": "pill ok", "failed": "pill warn"}[job.status]
        label = {"running": "匯入中", "done": "完成", "failed": "失敗"}[job.status]
        extra = f"（已跑 {job.elapsed} 秒，重新整理看最新進度）" if job.status == "running" else ""
        state = (f'<p><span class="{cls}">{label}</span> '
                 f'{html.escape(job.source)}　{html.escape(job.message)}{extra}</p>')

    return f"""<div class="card" id="import-knowledge"><h2>匯入知識內容</h2>{state}
<div class="grid">
<form method="post" action="/admin/tenants/{tenant_id}/import/wordpress">
<label><span>從 WordPress 網站匯入</span>
<input name="site" required placeholder="https://www.example.com"></label>
<label><span>要抓的內容</span><select name="types">
<option value="pages">只抓頁面（建議）</option>
<option value="pages,posts">頁面＋文章</option>
</select></label>
<button>開始匯入</button>
<p class="muted" style="margin-top:8px">走公開的 REST API，不需要金鑰。
購物車、結帳、會員中心等功能頁會自動略過。<br>
同一個網站重複匯入會先刪舊資料，不會累積重複段落。</p>
</form>
<form method="post" action="/admin/tenants/{tenant_id}/import/text">
<label><span>直接貼上內容（Markdown）</span>
<input name="title" placeholder="文件標題，例如：退換貨政策"></label>
<label><textarea name="text" rows="7" required
 placeholder="## 運費怎麼計算&#10;本店標準運費為 60 元，滿 1000 元免運。&#10;&#10;## 出貨時間&#10;訂單成立後 1-2 個工作天出貨。"></textarea></label>
<button>匯入</button>
<p class="muted" style="margin-top:8px">用 <code>##</code> 分題，<b>一個標題一個問題</b>效果最好——
切塊器就是照標題切的。</p>
</form>
</div></div>"""


@router.post("/tenants/{tenant_id}/import/wordpress")
async def import_wordpress_route(
    tenant_id: int, request: Request, site: str = Form(...),
    types: str = Form("pages"), csbot_admin: str | None = Cookie(default=None),
):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None or not _allowed(actor, tenant_id):
        return _forbidden()
    # 丟背景：抓幾十頁 + 每段算 embedding，同步做瀏覽器會等到逾時
    asyncio.create_task(
        importer.run_wordpress_job(request.app, tenant_id, site, types)
    )
    return RedirectResponse(f"/admin/tenants/{tenant_id}/content", status_code=303)


@router.post("/tenants/{tenant_id}/import/text")
async def import_text_route(
    tenant_id: int, request: Request, text: str = Form(...),
    title: str = Form(""), csbot_admin: str | None = Cookie(default=None),
):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None or not _allowed(actor, tenant_id):
        return _forbidden()
    # 貼上的內容通常只有幾段，同步做即可，使用者馬上看得到結果
    await importer.import_markdown(
        request.app.state.pool, tenant_id, title.strip(), text
    )
    await importer.finish(request.app, tenant_id)
    return RedirectResponse(f"/admin/tenants/{tenant_id}/content", status_code=303)


@router.post("/tenants/{tenant_id}/content/{document_id}/delete")
async def delete_tenant_content(tenant_id: int, document_id: int, request: Request,
                                csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None or not _allowed(actor, tenant_id):
        return _forbidden()
    async with request.app.state.pool.acquire() as conn:
        result = await conn.execute("DELETE FROM kb_documents WHERE id=$1 AND tenant_id=$2", document_id, tenant_id)
    if result != "DELETE 1":
        raise HTTPException(status_code=404, detail="文件不存在或不屬於此品牌")
    await request.app.state.retriever.build_bm25_index()
    # 內容變了，該品牌的舊快取一律失效。
    # 漏掉這行的後果特別陰險：客戶拿到的是**過期但附了出處**的答案，
    # 看起來比一般錯誤更可信，也更難被發現。
    await cache.bump_version(request.app.state.pool, tenant_id)
    return RedirectResponse(f"/admin/tenants/{tenant_id}/content", status_code=303)


@router.post("/test-mail")
async def test_mail(request: Request, csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    from .notify import notify_handoff

    class _Probe:
        name = "測試"
        slug = "test"
        settings: dict = {}

    # 內容刻意寫成一則像樣的顧客詢問，而不是「這是一封測試信」。
    # 注意：2026-09-01 的 550 SPAM 事故**不是**內容造成的（真兇是 Reply-To 標頭，
    # 詳見 app/notify.py 的實測紀錄）。這裡換掉純粹是為了讓測試信更貼近真實通知，
    # 收到的人一眼就知道正式通知長什麼樣——不要以為改內容能解決過濾器問題。
    ok = await notify_handoff(
        _Probe(), "user_request", "想確認定位鞋墊的尺寸與配戴方式",
        "顧客：想確認定位鞋墊的尺寸與配戴方式，家中長輩穿 24.5\n"
        "客服機器人：我已將您的需求整理給客服人員接續確認。\n"
        "\n（這是後台「寄一封測試信」按鈕送出的檢查信，內容為範例，非真實顧客。）")
    return _page("測試信", f"""<div class="card"><h2>測試信</h2>
<p class="pill {'ok' if ok else 'warn'}">{'已寄出，請查收' if ok else '寄送失敗，請看服務 log'}</p>
<p><a href="/admin">回總覽</a></p></div>""")


@router.post("/reindex")
async def admin_reindex(request: Request,
                        csbot_admin: str | None = Cookie(default=None),
                        x_admin_token: str | None = Header(default=None)):
    """後台按鈕與命令列都會用到，所以 cookie 與 header 兩種驗證都收。

    匯入知識庫後從命令列呼叫：
        curl -X POST -H "X-Admin-Token: <token>" http://127.0.0.1:8000/admin/reindex
    """
    if not (_authed(csbot_admin) or _authed(x_admin_token)):
        if x_admin_token is not None:
            raise HTTPException(status_code=403, detail="invalid admin token")
        return _login_page()
    await request.app.state.tenants.load()
    await request.app.state.retriever.build_bm25_index()
    # 重建索引代表知識庫可能已經變了——所有品牌的快取一併失效。
    # 這裡寧可過度失效（多花幾次重算）也不要漏失效（客戶拿到過期答案）。
    for t in request.app.state.tenants.all():
        await cache.bump_version(request.app.state.pool, t.id)
    if x_admin_token:
        return {"status": "reindexed",
                "tenants": [t.slug for t in request.app.state.tenants.all()],
                "cache": "invalidated"}
    return RedirectResponse("/admin", status_code=303)


# ========== Wave 8 (團隊 2026-11-11): /admin/canned-suggestions ==========
# miss log 分群後、AI 建議新罐頭的審核頁。
# 顯示：未 review 的 cluster + 該群問句樣本 + AI 建議；三顆按鈕 Accept/Reject/Merge。
# 「接受」只標記 log 狀態、實際 CANNED 寫入仍由工程師在 line_menu.py 手改。

@router.get("/canned-suggestions", response_class=HTMLResponse)
async def canned_suggestions_page(request: Request,
                                  csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return _login_page()
    actor = actor_from_token(csbot_admin)
    if actor is None:
        return _login_page()
    scope = None if actor.role == "admin" else sorted(actor.tenant_ids)
    async with request.app.state.pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT ml.id, ml.tenant_id, t.name AS tenant_name, ml.cluster_id,
                      ml.question, ml.flag_reason, ml.top_score, ml.created_at,
                      ml.suggested_intent_code, ml.suggested_canned_text,
                      ml.suggested_keywords
                 FROM chatbot_miss_log ml
                 JOIN tenants t ON t.id = ml.tenant_id
                WHERE ml.reviewed = FALSE
                  AND ($1::int[] IS NULL OR ml.tenant_id = ANY($1::int[]))
                ORDER BY ml.tenant_id, ml.cluster_id NULLS LAST, ml.created_at DESC
                LIMIT 300""",
            scope,
        )

    # 以 (tenant_id, cluster_id) 分組
    from collections import defaultdict
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        groups[(r["tenant_id"], r["tenant_name"], r["cluster_id"])].append(dict(r))

    def _reason_label(reason: str) -> str:
        return {
            "low_score": "信心不足",
            "empty_recall": "KB 零命中",
            "handoff": "轉人工",
            "user_negated": "顧客說錯",
        }.get(reason, reason)

    sections: list[str] = []
    for (tenant_id, tenant_name, cluster_id), items in groups.items():
        head = items[0]
        cluster_label = f"群 #{cluster_id}" if cluster_id is not None else "未分群"
        suggestion_block = ""
        if head.get("suggested_intent_code"):
            keywords = head.get("suggested_keywords") or []
            suggestion_block = (
                f"<div class='suggestion'>"
                f"<p><b>AI 建議新罐頭：</b>{html.escape(head['suggested_intent_code'])}</p>"
                f"<p class='muted'>關鍵字：{html.escape('、'.join(keywords))}</p>"
                f"<blockquote>{html.escape(head.get('suggested_canned_text') or '')}</blockquote>"
                f"</div>"
            )
        sample_lines = "".join(
            f"<li>[{_reason_label(item['flag_reason'])}] {html.escape(item['question'][:200])}</li>"
            for item in items[:5]
        )
        accept_id = items[0]["id"]
        buttons = (
            f"<form method='post' action='/admin/canned-suggestions/{accept_id}/accept' style='display:inline'>"
            f"<button type='submit'>接受建議</button></form> "
            f"<form method='post' action='/admin/canned-suggestions/{accept_id}/reject' style='display:inline'>"
            f"<button type='submit'>拒絕</button></form> "
            f"<form method='post' action='/admin/canned-suggestions/{accept_id}/merge' style='display:inline'>"
            f"<input name='intent_code' placeholder='併入現有 intent' size='18' required> "
            f"<button type='submit'>併入</button></form>"
        )
        sections.append(
            f"<div class='card'><h3>{html.escape(tenant_name)} · {cluster_label} "
            f"<span class='muted'>（{len(items)} 筆）</span></h3>"
            f"{suggestion_block}"
            f"<p class='muted'>樣本問句：</p><ul>{sample_lines}</ul>"
            f"<p>{buttons}</p></div>"
        )

    body = ("".join(sections) if sections else
            "<div class='card empty'><b>目前沒有待審的 miss</b><br>"
            "<span class='muted'>bot 近期答得不錯、或者 miss 還沒跑 cluster_misses。</span></div>")
    return _page("未解答建議審核", body)


@router.post("/canned-suggestions/{miss_id}/accept")
async def canned_suggestions_accept(miss_id: int, request: Request,
                                    csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    await miss_log.accept_suggestion(request.app.state.pool, miss_id=miss_id)
    return RedirectResponse("/admin/canned-suggestions", status_code=303)


@router.post("/canned-suggestions/{miss_id}/reject")
async def canned_suggestions_reject(miss_id: int, request: Request,
                                    csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    await miss_log.reject_suggestion(request.app.state.pool, miss_id=miss_id)
    return RedirectResponse("/admin/canned-suggestions", status_code=303)


@router.post("/canned-suggestions/{miss_id}/merge")
async def canned_suggestions_merge(miss_id: int, request: Request,
                                   csbot_admin: str | None = Cookie(default=None)):
    if not _authed(csbot_admin):
        return JSONResponse({"code": "ADMIN_UNAUTHORIZED"}, status_code=401)
    form = await request.form()
    intent_code = (form.get("intent_code") or "").strip()
    if not intent_code:
        return RedirectResponse("/admin/canned-suggestions", status_code=303)
    await miss_log.merge_into(request.app.state.pool, miss_id=miss_id,
                              existing_intent_code=intent_code)
    return RedirectResponse("/admin/canned-suggestions", status_code=303)
