# Voice Gateway 中立邊界契約（DRTS-VOICE-REUSE-01）

本目錄存放固定參考 DRTS `5dc60feff7d3b0c087433b3a985906cf35c091de` 的中立 Voice Gateway 機器可讀契約與上游缺口清單。此交付僅定義 Travel 可呼叫的獨立版本化 Gateway API 邊界與離線驗證，未抽取或修改 DRTS 實碼，也不代表正式電話、SIP 或 WebRTC 媒體已連通。

## 檔案索引

- [gateway-boundary.schema.json](gateway-boundary.schema.json)：`CatalogManifest`、`SessionAdmission`、`TrustedExecutionContext`、`ToolExecutionRequest`、`ToolExecutionResult`、`RecordingConsentState`、`TransferEvent`、`CallbackEnvelope` 之 JSON Schema（Draft 2020-12）。
- [media-event.schema.json](media-event.schema.json)：供應商中立的 native duplex 媒體事件信封（`event_version: "1.0"`）、`PlaybackTimingEvidence` 及 PBX／SIP／WebRTC 傳輸 payload 結構。
- [upstream-gaps.json](upstream-gaps.json)：DRTS `5dc60fef` 授權盤點、傳輸能力矩陣與 7 項上游缺口（`UPSTREAM-GAP-01`～`UPSTREAM-GAP-07`）。

## 關聯文件與實作

- 架構與邊界說明：[voice-gateway-boundary.md](../../../../docs/sd/voice-gateway-boundary.md)
- 中立邊界 connector 實作：[boundary.py](../../../../connectors/voice_gateway/boundary.py)
- 雙 catalog 與媒體契約測試：[test_gateway_boundary.py](../../../../tests/full_v1/voice/gateway_contract/test_gateway_boundary.py)
