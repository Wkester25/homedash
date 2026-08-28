# Tools

Standalone utilities that don't belong to the HomeDash package itself.

## canon_disk_reader.py

A Tkinter GUI for exporting chapters off Canon camcorder DVDs (DVD-Video /
VIDEO_TS) and AVCHD (BDMV) discs as individual MP4/MKV files via ffmpeg.

Runs on Linux, macOS, and Windows. Requires:

- Python 3.9+ with Tkinter (`python3-tk` on Debian/Ubuntu; bundled with the
  standard installer on Windows/macOS)
- [ffmpeg](https://ffmpeg.org/download.html) on `PATH` (or installed to one
  of the common locations the script also checks — `C:\ffmpeg\bin`, a
  winget/scoop/Chocolatey install on Windows, `/usr/local/bin` on Linux/macOS)

```bash
python3 tools/canon_disk_reader.py
```

On Windows:

```powershell
py tools\canon_disk_reader.py
```

Point "Source" at the disk's mount point (e.g. `D:\` on Windows, `/media/disc`
on Linux) or directly at its `VIDEO_TS`/`BDMV` folder, click **Scan**, pick
the chapters/clips to export, and choose an output format.
