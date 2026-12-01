# Notes for Codex — Pemulihan Tools, Uji Regresi & Audit Token

> **Penting:** Baca catatan ini di **sesi Codex baru** (bukan di sesi lama yang kehilangan tools).

---

## 1. Ringkasan Insiden (Kenapa Sesi Sebelumnya Kehilangan Tools)

- Sesi sebelumnya (`rollout-2026-12-01T10-05-03-01a22f90-1d8a-7542-9c1a-8d21d16f2692.jsonl`) kehilangan akses `exec_command`, `sqz_read_file`, dan `codebase_invoke_tool` **bukan** karena masalah izin/permission, melainkan bug pada fitur Auto-Compact di `src/codex_frostbyte/responses_summarizer.py`.
- Pada payload real Codex Responses API, item indeks `0` bertipe `additional_tools` (`role="developer"`, berisi deklarasi tool), sedangkan di tengah riwayat juga terdapat item `role="developer"` (`<tools>`, aturan) dan `type="compaction"`.
- Logika Auto-Compact sebelumnya hanya melindungi prefix awal bertipe `message` dengan `role` `system`/`developer` (`sys_end = 0` ketika item pertama adalah `additional_tools`), lalu melipat `items[:split_k]` ke satu pesan `[FROSTBYTE_AUTO_COMPACT]` dan menyimpannya ke cache `:epoch`.
- Karena rantai `previous_response_id` pada sesi lama sudah mewarisi konteks tanpa tool di server, **lanjutkan semua pekerjaan dari sesi Codex baru** setelah proxy di-restart.

---

## 2. Status Perubahan di `D:\REPO\Github\CodexFrostbyte`

- **Commit terakhir (`51d5cb3`)** — `feat: implement core proxy, condenser, CLI commands, dashboard, and A/B tracking framework`:
  - `src/codex_frostbyte/content_filters.py`: filter output berbasis konten (`log`, `file`, `search`, `diff`), tanpa TF-IDF/template-dedup untuk file kode, lengkap dengan struktur simbol dan penanda range baris yang dihilangkan.
  - `src/codex_frostbyte/responses_summarizer.py`: `ToolCallTracker` + Auto-Compact berkala (ambang `40` pesan / `140.000` chars untuk 1x cache break agar `prompt_tokens` kembali kecil).
  - Telemetri `reread_count`, CLI `handoff` / `ab record|report|clear` / `native-compact`, serta tab **Session & A/B** di dashboard.
- **Perubahan uncommitted (perbaikan bug hilang-tools)**:
  - `src/codex_frostbyte/responses_summarizer.py`: menambahkan `_is_protected_protocol_item()` untuk mempertahankan seluruh item non-percakapan (`additional_tools`, `compaction`, dll.), seluruh pesan `system`/`developer` di posisi mana pun, dan scaffolding user (`# agents.md instructions`, `<instructions>`, `<environment_context>`, `<permissions instructions>`, `<tools>`), serta mengganti key cache frozen-prefix dari `:epoch` menjadi `:epoch2`.
  - `tests/test_content_filters_and_autocompact.py`: menambahkan `test_auto_compact_preserves_additional_tools_developer_and_compaction_items`.
- **Cache lama dibersihkan**: 2 entri `:epoch` rusak di `C:\Users\Formulatrix\.codex\frostbyte\cache\frozen-prefixes.json` telah dihapus.

---

## 3. Prasyarat Sebelum Mulai

1. Pastikan `Start-CodexFrostByte.bat` sudah **di-restart** agar `mitmdump` memuat `src/codex_frostbyte/responses_summarizer.py` terbaru.
2. Buka **sesi Codex baru** yang melewati proxy `:8083`, lalu verifikasi bahwa `exec_command` dan pembaca file aktif kembali.
3. Jalankan pemeriksaan cepat:
   ```powershell
   codex-frostbyte status
   codex-frostbyte doctor
   ```

---

## 4. Checklist Pengujian yang Harus Dijalankan

### A. Unit & Regression Tests
Jalankan di `D:\REPO\Github\CodexFrostbyte`:
```powershell
$env:PYTHONPATH="D:\REPO\Github\CodexFrostbyte\src"
python -m unittest discover -s tests -v
```
Pastikan seluruh tes pada `test_codex_frostbyte.py`, `test_content_filters_and_autocompact.py`, `test_handoff_ab_caps.py`, dan `test_native_compaction.py` lulus tanpa skip atau error.

### B. Verifikasi Fix Anti-Hilang-Tools (Live & Replay Rollout)
1. Inspeksi seluruh kombinasi `(type, role)` unik dari file rollout asli di `C:\Users\Formulatrix\.codex\sessions\` dan pastikan tidak ada tipe item protokol/tool lain yang terlewat oleh `_is_protected_protocol_item()` di `src/codex_frostbyte/responses_summarizer.py`.
2. Uji skenario Auto-Compact aktif (`>= 40` pesan atau `>= 140.000` chars) secara live maupun lewat replay payload:
   - Pastikan seluruh tools (`exec_command`, file reader, MCP/codebase tools) tetap tersedia pada turn-turn berikutnya (`previous_response_id`).
   - Pastikan `C:\Users\Formulatrix\.codex\frostbyte\cache\frozen-prefixes.json` hanya menulis key `:epoch2` yang tetap memuat item protokol terlindungi.
   - Pastikan tidak ada error skema / HTTP 400 dari endpoint `/responses`.

### C. Audit Penghematan Token Nyata (Lanjutan Audit yang Sempat Tertunda)
Lanjutkan audit yang tertunda dengan membandingkan **token API aktual**, bukan hanya pengurangan byte payload (catatan audit sebelumnya: payload turun 29,8% pada 46 request dengan 91,3% input cached belum membuktikan penurunan kuota):
1. **Baseline** (`FROSTBYTE_BYPASS=1`): jalankan task representatif lalu rekam:
   ```powershell
   codex-frostbyte ab record --label baseline --task <nama-task>
   ```
2. **Treatment** (FrostByte aktif + fix terbaru): jalankan task yang identik/setara lalu rekam:
   ```powershell
   codex-frostbyte ab record --label treatment --task <nama-task>
   ```
3. Bandingkan lewat:
   ```powershell
   codex-frostbyte ab report --json
   ```
   serta periksa data mentah di `C:\Users\Formulatrix\.codex\frostbyte\ledger.jsonl`, `C:\Users\Formulatrix\.codex\frostbyte\mitm_activity.json`, dan rollout JSONL sesi terkait.

**Metrik wajib diaudit:**
- `input_tokens`, `cached_tokens` (`cache_hit_percent`), dan **`uncached_input_tokens`**
- `output_tokens` dan `reasoning_tokens`
- Frekuensi **re-read file** (`reread_count`) untuk menilai efektivitas filter `file` di `src/codex_frostbyte/content_filters.py`
- Dampak 1x cache-break Auto-Compact: apakah penurunan `prompt_tokens` setelah compact sebanding dengan lonjakan `uncached_input_tokens` pada turn cache-break
- `quota_delta` (kuota 5-jam), jumlah request, dan kualitas respons.

---

## 5. Pekerjaan Lanjutan (Action Items)

1. Audit diff uncommitted:
   ```powershell
   git diff src/codex_frostbyte/responses_summarizer.py tests/test_content_filters_and_autocompact.py
   ```
   Tambahkan tes tambahan bila ditemukan tipe item protokol/scaffolding baru pada rollout riil.
2. Jika hasil audit A/B menunjukkan ambang Auto-Compact (`auto_compact_min_items=40`, `auto_compact_min_chars=140_000`, `auto_compact_tail_keep=8`) atau budget filter delta (`delta_file_threshold=8000`, `delta_file_budget=6000`) memicu cache-miss berlebihan atau re-read file, lakukan tuning berbasis data pengukuran.
3. Susun laporan hasil audit & pengujian; setelah semua verifikasi aman, commit perubahan di `src/codex_frostbyte/responses_summarizer.py` dan `tests/test_content_filters_and_autocompact.py` (**kecualikan `NotesForCodex.md`** dari commit kecuali diminta user).
