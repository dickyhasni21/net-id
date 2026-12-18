# FILEM — HLS Video Player (Stream-Copy + Mode Upload Turbo Multi-Repo)

Player video HLS sederhana dengan toolkit Python: potong video super cepat (`-c copy`), upload **Mode Turbo** biner langsung tanpa membengkakkan hardisk lokal, dan auto-resume jika di-Ctrl+C.

## Cara Pakai (1 Perintah)

```powershell
python manage.py "video.mp4" -f "nama folder"
```

Yang terjadi otomatis:
1. **Stream-Copy cepat (`-c copy`)**: memotong video H.264/AAC langsung tanpa re-encode dengan target ukuran **~3 MB per `.ts`** (ubah lewat `--chunk-mb` atau `--segment-time`; gunakan `--reencode` / `--crf` / `--max-height` jika ingin kompres ulang).
2. **Mode Upload Turbo (default)**: upload biner langsung lewat shallow blobless `git push` (`compression=0`, tanpa +33% base64, reset temp otomatis tiap 3 batch) dengan batas aman **≤ 50 file & ≤ 150 MB per batch**, lengkap dengan kecepatan `MB/s` dan **ETA**.
   *(Gunakan `--upload-mode api` jika ingin fallback ke REST API blobs.)*
3. **Multi-Repo Otomatis (`filem-data-1`, `filem-data-2`, ...)**: **selalu otomatis membuat repo `filem-data-N` baru untuk setiap film baru** (1 film baru = 1 repo baru), update `clips.json` di `dickyhasni21/net-id`, lalu **menghapus folder HLS lokal** agar PC tetap kosong (`--keep-local` untuk mempertahankan salinan lokal, `--repo <nama>` jika ingin override manual).
4. **Aman Ctrl+C & Resume**: baik saat FFmpeg maupun saat upload batch, jalankan ulang perintah yang sama atau `python manage.py resume -f "nama folder"` — file yang sudah selesai otomatis dilewati.

## Perintah Tambahan

```powershell
python manage.py resume -f "nama"      # Lanjutkan upload yang dijeda (Ctrl+C)
python manage.py preview -f "nama"     # Publikasikan preview live saat upload masih berjalan
python manage.py serve                 # Preview player di lokal (otomatis lokal/repo)
python manage.py list                  # Daftar semua video & repo penyimpanannya
python manage.py status                # Cek kapasitas repo filem-data-* & disk lokal
python manage.py delete -f "nama"      # Hapus video dari repo GitHub & clips.json
python manage.py push-player -m "msg"  # Push HANYA kode player/script (0 file video)
```
