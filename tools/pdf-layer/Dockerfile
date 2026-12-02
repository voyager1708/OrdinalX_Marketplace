# PDF サムネイルのための **差分レイヤ**（documents/Specification.md §7.5）。
#
# 既存の ordinalx-market-web:local をそのまま土台にする。app/Dockerfile を
# 頭から通すと、固定していない依存（bsv-sdk ↔ requests）の解決が 2 週間前と
# 変わって落ちるため — それは別件なので、ここでは踏まない。
#
# pypdfium2 は PDFium 同梱の wheel で、システムパッケージを足さない。
ARG BASE=ordinalx-market-web:local
FROM ${BASE}
USER root
RUN pip install --no-cache-dir pypdfium2==4.30.0
USER app
