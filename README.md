# basic-utils

Small, local-only utilities. Plain Python + one HTML file each, no accounts, no logins, **no security**. Run them on your own machine or home network only, never expose them to the internet.

| App | What it does | Port |
| --- | --- | --- |
| `mplayer/` | Music player: queue, playlists, favorites, most played, import/export backup | 8000 |
| `gallery/` | Photo and video gallery: folders, sorting, recycle bin, video downloads | 8100 |

## Run

```bash
python run.py                  # both
python run.py gallery          # just one (or: mplayer)
python run.py --host 0.0.0.0   # reachable from your phone on the same Wi-Fi
python run.py --open           # also open the browser
```

Ctrl+C stops everything. Then paste your folder paths into the page and you're set.

## Optional extras

- `pip install pillow`: gallery thumbnails and EXIF dates
- `ffmpeg`: video thumbnails
- `yt-dlp`: the gallery's video download button
- `pip install mutagen`: embedded cover art in the music player

## Notes

- The gallery never deletes files. "Delete" moves them to `gallery/RecycleBin/`; empty it yourself from the terminal.
- Your data stays in each app's folder (`gallery/gallery_data/`, `mplayer/player_data.json`) and is git-ignored.
