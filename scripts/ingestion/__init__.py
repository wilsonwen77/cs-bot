# -*- coding: utf-8 -*-
"""切片2：文件匯入 worker（Docling）。

此套件依賴 docling / torch 等重量套件，刻意與正式服務隔離：
只用獨立虛擬環境 D:/cs-bot-docling-worker/.venv 執行，
正式 app 絕不 import 本套件（避免把 ML 依賴帶進前線服務）。
"""
