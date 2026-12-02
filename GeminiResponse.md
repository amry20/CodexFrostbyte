Berdasarkan literatur resmi OpenAI Responses API, repositori `openai/codex` (`codex-rs`), serta diskusi teknis komunitas terkait arsitektur server & klien Codex, berikut adalah peta arsitektur dan celah penghematan token yang bisa dimanfaatkan:

 *

### **1\. Arsitektur WebSocket State (`previous_response_id` \+ `store: false`)**

*   **Mekanisme Server (dari dokumentasi Responses API WebSocket):**
    *   Dengan `store: false`, server tidak menyimpan riwayat secara persisten ke disk, melainkan menyimpannya di **memori lokal per koneksi WebSocket** (`connection-local in-memory cache`).
    *   Jika koneksi WebSocket idle (~5 menit), terputus, atau proxy restart, state `previous_response_id` di memori server hilang (`Previous response with id ... not found`) dan klien mengirim ulang histori penuh.
    *   Server juga menyediakan mode **`generate: false`** pada WebSocket untuk *warmup* / persiapan state (`instructions`, `tools`) tanpa memicu inferensi output token.
*   **Celah untuk `CodexFrostbyte`:**
    *   Pastikan jalur `ws-reset-compacted` di mitm\_addon.py selalu aktif saat terjadi reconnect/full-history resend, termasuk memakai fallback `instructions`/`tools` global di `state_dir` agar tidak jatuh ke `delta-batch-condensed`.

 *

### **2\. Sticky Routing (`x-codex-turn-state`) & Prompt Cache (`prompt_cache_key`, `prompt_cache_retention`)**

*   **Mekanisme Server (dari `openai/codex` & dokumentasi Prompt Caching):**
    *   Header **`x-codex-turn-state`** dipakai untuk *sticky routing* agar request dalam satu turn logis selalu mendarat di worker/KV-cache yang sama. Mengubah atau menghilangkan header ini dapat memecah routing dan memicu cache miss.
    *   **`prompt_cache_key`** menentukan partisi KV-cache lintas turn. Jika key ini berubah-ubah saat reconnect/restart, server menganggapnya partisi baru (`0%` cache hit).
    *   OpenAI Responses API juga mendokumentasikan **`prompt_cache_retention: "24h"`** (pada model/tier non-ZDR yang mendukung) untuk memperpanjang TTL cache dari ~5–30 menit menjadi 24 jam.
*   **Celah untuk `CodexFrostbyte`:**
    *   Aktifkan `stable_prompt_cache_key = True` di config.py agar `prompt_cache_key` tetap konsisten lintas reconnect.
    *   Pertahankan header `x-codex-turn-state` apa adanya saat proxying.
    *   Uji apakah `prompt_cache_retention: "24h"` diterima oleh endpoint `chatgpt.com/backend-api/codex/responses` untuk mengurangi cache miss setelah sesi idle \>30 menit.

 *

### **3\. Compaction Native Server (`context_management` & `/responses/compact`)**

*   **Mekanisme Server (dari dokumentasi OpenAI Context Management):**
    *   Responses API mendukung parameter **`context_management`** (`compact_threshold`) dan endpoint **`/responses/compact`**, yang merangkum histori lama menjadi item `compaction` terenkripsi (`encrypted_content`) **langsung di sisi server tanpa memutus rantai `previous_response_id`**.
    *   Di sisi klien (`~/.codex/config.toml`), Codex memakai `model_auto_compact_token_limit` (default tinggi, sering ~90% context window) sebelum memicu compaction.
*   **Celah untuk `CodexFrostbyte` & Config Codex:**
    *   Di `Config.from_env()`, `server_compact_threshold` masih `0` (nonaktif). Menguji pengaktifan `server_compact_threshold` (misalnya `45000–55000`) pada `_with_server_compaction()` (mitm\_addon.py) atau menurunkan `model_auto_compact_token_limit` di `~/.codex/config.toml` (misal dari `80000` ke `50000`) dapat memangkas akumulasi puluhan ribu cached token per turn lebih awal.

 *

### **4\. Overhead Tool Schema & Context Awal (`tool_search`, `defer_loading`, MCP, `AGENTS.md`, `SKILL.md`)**

*   **Mekanisme & Temuan Literatur:**
    *   Definisi tool (terutama server MCP) dan instruksi awal (`AGENTS.md`, `SKILL.md`) sering menyumbang **14K–50K+ token pada turn 0** sebelum satu baris kode diproses (pada sesi live Anda terlihat baseline ~19K–23.3K token).
    *   Pada Responses API (`gpt-5.4`+), OpenAI memperkenalkan **`{"type": "tool_search"}`** \+ **`defer_loading: true`** pada definisi tool/MCP/namespace: schema parameter berat ditunda dan baru dimuat ke **akhir context** saat model benar-benar memanggilnya, sehingga **prefix cache tetap utuh**.
*   **Celah untuk `CodexFrostbyte` & Workspace:**
    *   Nonaktifkan server MCP yang tidak dipakai dan jaga `AGENTS.md` tetap ringkas (pola *progressive disclosure*).
    *   **Peluang di Proxy (perlu uji kompatibilitas endpoint Codex):** menyuntikkan `{"type": "tool_search"}` dan memberi `defer_loading: true` pada tool sekunder/MCP di payload `tools` berpotensi memangkas ribuan token baseline di setiap sesi baru.

 *

### **5\. Kontrol Biaya Output & Reasoning (`reasoning.effort` & `verbosity`)**

*   **Mekanisme & Temuan Literatur:**
    *   Parameter `reasoning.effort` (`low`, `medium`, `high`) dan `text.verbosity` (`low`) di `config.toml` (`model_reasoning_effort`, `model_verbosity`) mengendalikan langsung jumlah token output & *hidden reasoning tokens* (yang bobot biayanya jauh lebih tinggi daripada cached input).
    *   Literatur menyebutkan perubahan parameter konfigurasi di tengah sesi pada versi API lama dapat mem-flush prefix cache, meski model/API terbaru mulai mendukungnya tanpa reset cache.
*   **Celah:**
    *   Jika endpoint Codex menjaga prefix cache saat `reasoning.effort` berubah: proxy bisa menurunkan `reasoning.effort` ke `"low"`/`"medium"` pada turn delta tool-loop (`function_call_output`).
    *   Jika mengubahnya di tengah sesi memutus cache: lebih aman menyetel `model_reasoning_effort = "medium"` dan `model_verbosity = "low"` secara statis di `~/.codex/config.toml`.